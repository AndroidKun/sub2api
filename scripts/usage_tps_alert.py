#!/usr/bin/env python3
"""Usage TPS alert: watch a set of groups and alert on abnormally high output TPS.

Every poll (default 5 minutes) the script looks at usage_logs rows written since
the previous watermark, keeps those whose
`output_tokens * 1000.0 / duration_ms` (the dashboard TPS formula,
docs/core-tables-schema.md §3.2) exceeds the configured threshold, and pushes a
single Lark card per cycle when anything matches. Only rows above the threshold
are reported; nothing is written back to the database.

Watermark semantics
-------------------
State (last seen usage_logs.id + last run time) lives in a small JSON file.
Rows are queried with `id > last_id` AND `created_at >= last_run_at` (capped by
lookback_minutes), so a delayed or restarted process resumes where it stopped
without re-alerting the same record. If alert delivery fails the watermark is
deliberately not advanced, so the next cycle retries the same batch.

Usage:
    pip install "psycopg[binary]" pyyaml httpx
    python usage_tps_alert.py --config usage_tps_alert.yaml                 # daemon, 5 min
    python usage_tps_alert.py --config usage_tps_alert.yaml --once          # one cycle (cron)
    python usage_tps_alert.py --config usage_tps_alert.yaml --dry-run       # print matches only
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from typing import Any, Iterable

try:
    import yaml
except ImportError:  # tests import pure helpers without PyYAML
    yaml = None


ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

DEFAULT_GROUPS = [
    "CCMAX",
    "SVIP-CCMAX",
    "GPT PRO",
    "GPT Pool",
    "GPT Discount",
]

DEFAULT_TPS_THRESHOLD = 250.0
LARK_MAX_ITEMS = 30

# ---------------------------------------------------------------------------
# Pure helpers (unit-testable, no third-party imports)
# ---------------------------------------------------------------------------


def expand_env(value: Any) -> Any:
    """Recursively expand ${VAR} references using the current environment."""
    if isinstance(value, str):
        return ENV_VAR_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


def normalize_group_names(names: Iterable[Any] | None) -> list[str]:
    """Trim, drop empties, dedupe; group names are case-sensitive in `groups`."""
    out: list[str] = []
    for name in names or []:
        if not isinstance(name, str):
            continue
        cleaned = name.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def output_tps(output_tokens: Any, duration_ms: Any) -> float | None:
    """tok/s per docs/core-tables-schema.md: output_tokens * 1000 / duration_ms."""
    if not isinstance(output_tokens, (int, float)) or output_tokens <= 0:
        return None
    if not isinstance(duration_ms, (int, float)) or duration_ms <= 0:
        return None
    return float(output_tokens) * 1000.0 / float(duration_ms)


def is_over_tps_threshold(output_tokens: Any, duration_ms: Any, threshold: float) -> bool:
    tps = output_tps(output_tokens, duration_ms)
    return tps is not None and tps > threshold


def select_alert_rows(rows: Iterable[dict[str, Any]], threshold: float) -> list[dict[str, Any]]:
    """Re-apply the threshold in Python so a SQL float rounding can't alert at == threshold."""
    alerts: list[dict[str, Any]] = []
    for row in rows:
        tps = output_tps(row.get("output_tokens"), row.get("duration_ms"))
        if tps is None or tps <= threshold:
            continue
        kept = dict(row)
        kept["output_tps"] = tps
        alerts.append(kept)
    return alerts


def query_interval(
    now: datetime,
    window_minutes: int,
    last_run_at: datetime | None = None,
    lookback_minutes: int = 60,
) -> tuple[datetime, datetime]:
    """Pick [start, end) so a late/restarted cycle neither misses nor replays much."""
    end = now
    floor = end - timedelta(minutes=lookback_minutes)
    if last_run_at is None or last_run_at >= end:
        start = end - timedelta(minutes=window_minutes)
    else:
        start = last_run_at
    if start < floor:
        start = floor
    return start, end


def empty_state() -> dict[str, Any]:
    return {"last_id": 0, "last_run_at": None}


def parse_state(raw: Any) -> dict[str, Any]:
    state = empty_state()
    if not isinstance(raw, dict):
        return state
    try:
        state["last_id"] = max(0, int(raw.get("last_id") or 0))
    except (TypeError, ValueError):
        pass
    ts = raw.get("last_run_at")
    if isinstance(ts, str) and ts:
        try:
            parsed = datetime.fromisoformat(ts)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt_timezone.utc)
            state["last_run_at"] = parsed
        except ValueError:
            pass
    return state


def load_state(path: Path) -> dict[str, Any]:
    try:
        return parse_state(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return empty_state()


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    last_run = state.get("last_run_at")
    payload = {
        "last_id": int(state.get("last_id") or 0),
        "last_run_at": last_run.isoformat() if isinstance(last_run, datetime) else None,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def next_state(prev: dict[str, Any], rows: Iterable[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Advance the watermark over every fetched row, even ones filtered out in Python."""
    last_id = int(prev.get("last_id") or 0)
    for row in rows:
        try:
            last_id = max(last_id, int(row.get("id") or 0))
        except (TypeError, ValueError):
            continue
    return {"last_id": last_id, "last_run_at": now}


def _fmt_time(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    return str(value or "-")


PER_GROUP_MAX_ITEMS = 3


def _row_block(r: dict[str, Any]) -> str:
    model = r.get("model") or "-"
    requested = r.get("requested_model") or ""
    headline = model
    if requested and requested != model:
        headline += f"（请求 {requested}）"
    who = f"user {r.get('user_id')}"
    if r.get("user_email"):
        who += f"（{r['user_email']}）"
    key = f"key {r.get('api_key_id')}"
    if r.get("api_key_name"):
        key += f"（{r['api_key_name']}）"
    account = f"账号 {r.get('account_id')}"
    if r.get("account_name"):
        account += f"（{r['account_name']}）"
    return "\n".join([
        f"{headline} · TPS **{float(r['output_tps']):.1f}** · {r.get('output_tokens')} tok / {r.get('duration_ms')} ms",
        f"{who} · {key} · {account} · #{r.get('id')} · {_fmt_time(r.get('created_at'))}",
    ])


def build_lark_card(
    rows: list[dict[str, Any]],
    *,
    threshold: float,
    window_minutes: int,
    now_iso: str,
    per_group_max: int = PER_GROUP_MAX_ITEMS,
) -> dict[str, Any]:
    """Lark interactive card: one section per group, up to per_group_max rows each."""
    counts = Counter(str(r.get("group_name") or "unknown") for r in rows)
    peak = max((float(r.get("output_tps") or 0.0) for r in rows), default=0.0)

    # Group rows by group_name, highest TPS first within each group.
    by_group: dict[str, list[dict[str, Any]]] = {}
    for r in sorted(rows, key=lambda r: float(r.get("output_tps") or 0.0), reverse=True):
        name = str(r.get("group_name") or f"group#{r.get('group_id')}")
        by_group.setdefault(name, []).append(r)

    summary = "\n".join([
        f"最近 **{window_minutes}** 分钟命中 **{len(rows)}** 条使用记录，输出 TPS > {threshold:g} tok/s",
        f"峰值 **{peak:.1f} tok/s**",
        "分组：" + " · ".join(f"{name} {n}" for name, n in counts.most_common()),
    ])
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": summary}},
        {"tag": "hr"},
    ]

    for group_name, group_rows in by_group.items():
        shown = group_rows[:per_group_max]
        hidden = len(group_rows) - len(shown)
        header = f"**{group_name}**（{len(group_rows)} 条）"
        body_lines = [header] + [_row_block(r) for r in shown]
        if hidden:
            body_lines.append(f"另有 **{hidden}** 条未展开")
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n\n".join(body_lines)}})
        elements.append({"tag": "hr"})

    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": f"threshold={threshold:g} tok/s · window={window_minutes}m · {now_iso}",
                }
            ],
        }
    )
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "red",
                "title": {"tag": "plain_text", "content": f"输出 TPS 告警（>{threshold:g} tok/s）"},
            },
            "elements": elements,
        },
    }


def build_lark_text(text: str) -> dict[str, Any]:
    return {"msg_type": "text", "content": {"text": text}}


async def post_lark(webhook_url: str, payload: dict[str, Any], log: Any) -> bool:
    """POST to the Lark bot webhook with retries; returns True on success."""
    if not webhook_url:
        return False
    try:
        import httpx
    except ImportError:  # pragma: no cover - env dependent
        log('[warn] pip install httpx to send Lark alerts')
        return False
    backoff = 1.0
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(webhook_url, json=payload)
            body: dict[str, Any] = {}
            try:
                body = resp.json()
            except ValueError:
                pass
            if resp.status_code == 200 and int(body.get("code", 0)) == 0:
                return True
            log(
                f"[warn] lark notify failed (attempt {attempt + 1}): "
                f"status={resp.status_code} body={body or resp.text[:200]}"
            )
        except Exception as exc:  # noqa: BLE001 - alerting must never crash the loop
            log(f"[warn] lark notify error (attempt {attempt + 1}): {exc}")
        await asyncio.sleep(backoff)
        backoff *= 2
    return False


async def notify(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]],
    log: Any,
    poster: Any = None,
) -> bool:
    poster = poster or post_lark
    alert_cfg = cfg.get("alert") or {}
    url = str(alert_cfg.get("lark_webhook_url") or "")
    if not url:
        log("[warn] alert.lark_webhook_url is empty; cannot send the Lark alert")
        return False
    now_iso = datetime.now(dt_timezone.utc).isoformat(timespec="seconds")
    payload = build_lark_card(
        rows,
        threshold=float(cfg["tps_threshold"]),
        window_minutes=int(cfg["window_minutes"]),
        now_iso=now_iso,
        per_group_max=int(alert_cfg.get("per_group_max", PER_GROUP_MAX_ITEMS)),
    )
    return bool(await poster(url, payload, log))


async def notify_clear(cfg: dict[str, Any], log: Any, poster: Any = None) -> bool:
    poster = poster or post_lark
    url = str((cfg.get("alert") or {}).get("lark_webhook_url") or "")
    if not url:
        return False
    now_iso = datetime.now(dt_timezone.utc).isoformat(timespec="seconds")
    return bool(await poster(url, build_lark_text(f"上游 TPS 巡检：本轮无超阈值记录 · {now_iso}"), log))


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

GROUPS_SQL = """
SELECT id, BTRIM(name) AS name
FROM groups
WHERE BTRIM(name) = ANY(%(names)s)
  AND deleted_at IS NULL
"""

USAGE_SQL = """
SELECT ul.id, ul.created_at, ul.group_id, ul.model, ul.requested_model,
       ul.user_id, ul.api_key_id, ul.account_id, ul.output_tokens, ul.duration_ms,
       (ul.output_tokens * 1000.0 / ul.duration_ms)::float8 AS output_tps,
       u.email  AS user_email,
       ak.name  AS api_key_name,
       a.name   AS account_name
FROM usage_logs ul
LEFT JOIN users    u  ON u.id  = ul.user_id
LEFT JOIN api_keys ak ON ak.id = ul.api_key_id
LEFT JOIN accounts a  ON a.id  = ul.account_id
WHERE ul.group_id = ANY(%(group_ids)s)
  AND ul.created_at >= %(start)s
  AND ul.created_at <  %(end)s
  AND ul.id > %(after_id)s
  AND ul.output_tokens > 0
  AND ul.duration_ms > 0
  AND (ul.output_tokens * 1000.0 / ul.duration_ms) > %(threshold)s
ORDER BY ul.id
LIMIT %(limit)s
"""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DEFAULTS: dict[str, Any] = {
    "database": {"dsn": ""},
    "groups": list(DEFAULT_GROUPS),
    "tps_threshold": DEFAULT_TPS_THRESHOLD,
    "window_minutes": 5,
    "poll_interval_minutes": 5,
    "lookback_minutes": 60,
    "query_limit": 500,
    "state_file": ".usage_tps_alert_state.json",
    "alert": {
        "lark_webhook_url": "",
        "per_group_max": PER_GROUP_MAX_ITEMS,
        "notify_when_clear": False,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _validate_and_coerce(cfg: dict[str, Any]) -> dict[str, Any]:
    if not str((cfg.get("database") or {}).get("dsn") or "").strip():
        raise ValueError("config.database.dsn is required")
    groups = normalize_group_names(cfg.get("groups"))
    if not groups:
        raise ValueError("config.groups must contain at least one group name")
    cfg["groups"] = groups

    numeric = {
        "tps_threshold": (float, 0),
        "window_minutes": (int, 0),
        "poll_interval_minutes": (int, 0),
        "lookback_minutes": (int, 0),
        "query_limit": (int, 0),
    }
    for key, (cast, minimum) in numeric.items():
        try:
            value = cast(cfg.get(key))
        except (TypeError, ValueError):
            raise ValueError(f"config.{key} must be a number") from None
        if value <= minimum:
            raise ValueError(f"config.{key} must be > {minimum}")
        cfg[key] = value
    return cfg


def load_config(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise RuntimeError("pip install pyyaml to use a YAML config file")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw = expand_env(raw)
    if not isinstance(raw, dict):
        raise ValueError(f"config {path} must be a mapping")
    return _validate_and_coerce(_deep_merge(DEFAULTS, raw))


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------


@dataclass
class Database:
    def __init__(self, dsn: str):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover - env dependent
            raise RuntimeError('pip install "psycopg[binary]"') from exc
        self._conn = psycopg.connect(dsn, row_factory=dict_row, autocommit=True)

    def query(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())

    def close(self) -> None:
        self._conn.close()


async def check_once(
    db: Any,
    cfg: dict[str, Any],
    state: dict[str, Any],
    log: Any,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch new usage rows, return (rows over threshold, advanced state)."""
    now = now or datetime.now(dt_timezone.utc)
    names = normalize_group_names(cfg["groups"])
    group_rows = db.query(GROUPS_SQL, {"names": names})
    found = {str(r["name"]): int(r["id"]) for r in group_rows}
    missing = [name for name in names if name not in found]
    if missing:
        log(f"[warn] group(s) not found in groups table, skipped: {', '.join(missing)}")
    if not found:
        return [], next_state(state, [], now)

    start, end = query_interval(
        now,
        int(cfg["window_minutes"]),
        state.get("last_run_at"),
        int(cfg["lookback_minutes"]),
    )
    rows = db.query(
        USAGE_SQL,
        {
            "group_ids": sorted(found.values()),
            "start": start,
            "end": end,
            "after_id": int(state.get("last_id") or 0),
            "threshold": float(cfg["tps_threshold"]),
            "limit": int(cfg["query_limit"]),
        },
    )
    id_to_name = {group_id: name for name, group_id in found.items()}
    for row in rows:
        row["group_name"] = id_to_name.get(int(row["group_id"]), "")
    alerts = select_alert_rows(rows, float(cfg["tps_threshold"]))
    return alerts, next_state(state, rows, now)


async def run_cycle(
    db: Any,
    cfg: dict[str, Any],
    state: dict[str, Any],
    log: Any,
    poster: Any = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
    """One poll. Returns (alerts, new_state, advance_watermark).

    advance_watermark stays False when an alert could not be delivered, so the
    next cycle re-queries the same batch instead of silently dropping it.
    """
    rows, new_state = await check_once(db, cfg, state, log, now=now)
    if rows:
        delivered = await notify(cfg, rows, log, poster=poster)
        if not delivered:
            log("[warn] alert delivery failed; keeping watermark so the next cycle retries")
        return rows, new_state, delivered
    if (cfg.get("alert") or {}).get("notify_when_clear"):
        await notify_clear(cfg, log, poster=poster)
    return rows, new_state, True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def print_rows(rows: list[dict[str, Any]]) -> None:
    for row in rows:
        user = str(row.get("user_id") or "-")
        if row.get("user_email"):
            user += f"({row['user_email']})"
        key = str(row.get("api_key_id") or "-")
        if row.get("api_key_name"):
            key += f"({row['api_key_name']})"
        account = str(row.get("account_id") or "-")
        if row.get("account_name"):
            account += f"({row['account_name']})"
        print(
            json.dumps(
                {
                    "ts": _fmt_time(datetime.now(dt_timezone.utc)),
                    "group": row.get("group_name"),
                    "model": row.get("model"),
                    "output_tokens": row.get("output_tokens"),
                    "duration_ms": row.get("duration_ms"),
                    "output_tps": round(float(row.get("output_tps") or 0.0), 2),
                    "user": user,
                    "api_key": key,
                    "account": account,
                    "usage_log_id": row.get("id"),
                    "created_at": _fmt_time(row.get("created_at")),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Alert when upstream output TPS exceeds a threshold")
    parser.add_argument("--config", required=True, help="YAML config path")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit (cron mode)")
    parser.add_argument(
        "--interval-minutes",
        type=int,
        default=0,
        help="daemon poll interval; 0 uses config.poll_interval_minutes",
    )
    parser.add_argument("--state-file", default="", help="override config.state_file")
    parser.add_argument("--dry-run", action="store_true", help="print matches without sending or saving state")
    parser.add_argument("--log-file", default="", help="append cycle records here")
    return parser.parse_args(argv)


async def main_async(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))

    log_fh = Path(args.log_file).open("a", encoding="utf-8") if args.log_file else None

    def log(message: str) -> None:
        print(message, flush=True)
        if log_fh:
            log_fh.write(message + "\n")
            log_fh.flush()

    state_path = Path(args.state_file or cfg["state_file"])
    state = load_state(state_path)
    db = Database(cfg["database"]["dsn"])

    if args.dry_run:
        rows, _ = await check_once(db, cfg, state, log)
        print(json.dumps({"alerts": rows}, ensure_ascii=False, indent=2, default=str))
        db.close()
        if log_fh:
            log_fh.close()
        return 0

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, AttributeError):
            pass  # Windows

    interval = args.interval_minutes or int(cfg["poll_interval_minutes"])
    try:
        while not stop_event.is_set():
            rows, new_state, advance = await run_cycle(db, cfg, state, log)
            print_rows(rows)
            if advance:
                state = new_state
                save_state(state_path, state)
            if args.once or interval <= 0:
                break
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval * 60)
            except asyncio.TimeoutError:
                pass
    finally:
        if log_fh:
            log_fh.close()
        db.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main_async(parse_args())))
    except KeyboardInterrupt:
        pass