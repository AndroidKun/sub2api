#!/usr/bin/env python3
"""上游渠道账号模型检测（需求见 doc/需求介绍.txt）。

流程：
1. 从 sub2api_latest（生产库，只读）按分组 + priority + 可调度状态挑选待检测账号。
2. 按账号名称在 sub2api（隔离检测库，读写）中查找同名账号；找不到则跳过并通知 Lark。
3. 为该账号确保存在检测分组「{name}模型检测分组」与检测 Key「{name}模型检测Key」
   （Key 关联用户可配置，默认 user_id=1），并把账号加入分组（account_groups）。
4. 用隔离系统对外 base_url + 刚创建/复用的 Key，对配置的每个模型调用第三方检测 API：
   claude* 系列走 cctest.ai /api/v1/check；其余（gpt* 等）走 manxue.ai /api/v1/tests。
5. 汇总结果，推送 Lark 通知。

不改动 sub2api 任何代码/表结构（account_groups 列名假设为标准的
account_id/group_id，落地前请用 \\d account_groups 核对）。

用法：
    pip install "httpx[http2]" "psycopg[binary]" pyyaml
    python3 account_check.py --config account_check.yaml --dry-run
    python3 account_check.py --config account_check.yaml --once
    python3 account_check.py --config account_check.yaml --interval-minutes 60
"""

from __future__ import annotations

import argparse
import asyncio
import fnmatch
import json
import os
import re
import secrets
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # 纯函数单测时可不装 pyyaml
    yaml = None


ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

GROUP_SUFFIX = "模型检测分组"
KEY_SUFFIX = "模型检测Key"

CHECKER_CLAUDE = "claude"
CHECKER_GPT = "gpt"


# ---------------------------------------------------------------------------
# 纯函数（无第三方依赖，便于单测）
# ---------------------------------------------------------------------------


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return ENV_VAR_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


DEFAULTS: dict[str, Any] = {
    "scheduler": {
        "interval_minutes": 60,
        # 标准 5 段 cron（分 时 日 月 周），非空时优先于 interval_minutes，
        # 例如 "0 * * * *"（每小时整点）、"0 2 * * *"（每天 02:00）、"*/30 * * * *"（每 30 分钟）
        "cron": "",
        "source_groups": [],
        "priority_lt": 3,
        "models": [],
    },
    "target": {
        "user_id": 1,
        "api_key_prefix": "sk-",
        "base_url": "https://api-check.openllm.shop",
    },
    "checkers": {
        "claude": {
            "base_url": "https://cctest.ai",
            "api_key": "",
            "provider": "claude",
            "check_token_usage": False,
            "attribution_only": False,
            "concurrency": 1,
            "poll_interval_seconds": 3,
            "poll_timeout_seconds": 600,
        },
        "gpt": {
            "base_url": "https://manxue.ai",
            "benchmark": "candy",
            "reasoning_effort": "low",
            "poll_interval_seconds": 3,
            "poll_timeout_seconds": 600,
        },
    },
    "limits": {"concurrency": 2},
    "alert": {"lark_webhook_url": "", "notify_when_empty": True},
}


def load_config(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise RuntimeError("pip install pyyaml to use a YAML config file")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    raw = expand_env(raw)
    if not isinstance(raw, dict):
        raise ValueError(f"config {path} must be a mapping")
    cfg = _deep_merge(DEFAULTS, raw)
    if not cfg.get("source_db", {}).get("dsn"):
        raise ValueError("config.source_db.dsn is required")
    if not cfg.get("target_db", {}).get("dsn"):
        raise ValueError("config.target_db.dsn is required")
    if not cfg["scheduler"]["source_groups"]:
        raise ValueError("config.scheduler.source_groups must not be empty")
    if not cfg["scheduler"]["models"]:
        raise ValueError("config.scheduler.models must not be empty")
    cron_expr = str(cfg["scheduler"].get("cron") or "").strip()
    if cron_expr:
        try:
            validate_cron(cron_expr)
        except ValueError as exc:
            raise ValueError(f"config.scheduler.cron invalid: {exc}") from exc
    return cfg


def detection_group_name(account_name: str) -> str:
    return f"{account_name}{GROUP_SUFFIX}"


def detection_key_name(account_name: str) -> str:
    return f"{account_name}{KEY_SUFFIX}"


def generate_api_key(prefix: str = "sk-") -> str:
    """与 api_key_service.go:GenerateKey 保持同格式：prefix + 32字节随机数的hex。"""
    return (prefix or "sk-") + secrets.token_hex(32)


def resolve_checker(model: str) -> str:
    """claude* 系列用 cctest.ai；其余（gpt*/o*/codex* 等）用 manxue.ai。"""
    m = (model or "").strip().lower()
    if m.startswith("claude"):
        return CHECKER_CLAUDE
    return CHECKER_GPT


def model_matches_mapping(mapping: dict[str, Any] | None, model: str) -> bool:
    """账号 model_mapping 为空视为支持全部模型（与系统语义一致）；
    非空时按精确或通配符模式匹配请求的模型名。"""
    if not mapping:
        return True
    if model in mapping:
        return True
    return any(fnmatch.fnmatchcase(model, str(pattern)) for pattern in mapping)


def _cron_field_values(field: str, lo: int, hi: int) -> set[int]:
    """解析单个 cron 字段：支持 *、数字、a-b、*/n、a-b/n、逗号列表。"""
    values: set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"invalid cron field: '{field}'")
        step = 1
        if "/" in part:
            part, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"invalid cron step: '{field}'")
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            start_str, end_str = part.split("-", 1)
            start, end = int(start_str), int(end_str)
        else:
            start = int(part)
            end = hi if step != 1 else start
        if start < lo or end > hi or start > end:
            raise ValueError(f"cron field out of range: '{field}'")
        values.update(range(start, end + 1, step))
    return values


def validate_cron(expr: str) -> None:
    """校验 5 段 cron 表达式，非法时抛 ValueError。"""
    fields = (expr or "").split()
    if len(fields) != 5:
        raise ValueError(f"cron expression must have 5 fields: '{expr}'")
    _cron_field_values(fields[0], 0, 59)
    _cron_field_values(fields[1], 0, 23)
    _cron_field_values(fields[2], 1, 31)
    _cron_field_values(fields[3], 1, 12)
    _cron_field_values(fields[4], 0, 7)


def cron_matches(expr: str, dt: datetime) -> bool:
    """判断给定时刻是否命中 cron 表达式（分钟精度，vixie cron 语义：
    日与周同时受限时按 OR 匹配，否则按 AND）。"""
    fields = (expr or "").split()
    if len(fields) != 5:
        raise ValueError(f"cron expression must have 5 fields: '{expr}'")
    minute_f, hour_f, dom_f, month_f, dow_f = fields
    if dt.minute not in _cron_field_values(minute_f, 0, 59):
        return False
    if dt.hour not in _cron_field_values(hour_f, 0, 23):
        return False
    if dt.month not in _cron_field_values(month_f, 1, 12):
        return False
    dom_values = _cron_field_values(dom_f, 1, 31)
    dow_values = _cron_field_values(dow_f, 0, 7)
    if 7 in dow_values:
        dow_values.add(0)
    cron_dow = dt.isoweekday() % 7  # cron: 0=周日, 1=周一 ... 6=周六
    dom_restricted = dom_f.strip() != "*"
    dow_restricted = dow_f.strip() != "*"
    if dom_restricted and dow_restricted:
        return dt.day in dom_values or cron_dow in dow_values
    return dt.day in dom_values and cron_dow in dow_values


def extract_verdict(checker: str, detail: dict[str, Any]) -> str | None:
    if checker == CHECKER_CLAUDE:
        return detail.get("verdictKey")
    # manxue.ai：糖果检测看 candy.status；鹈鹕/自由创作/HTML 分类看 assessment.quality
    candy = detail.get("candy")
    if isinstance(candy, dict) and candy.get("status"):
        return str(candy["status"])
    assessment = detail.get("assessment")
    if isinstance(assessment, dict) and assessment.get("quality"):
        return str(assessment["quality"])
    return None


def is_abnormal_verdict(checker: str, verdict: str | None) -> bool:
    if verdict is None:
        return False
    if checker == CHECKER_CLAUDE:
        return verdict not in ("official",)
    return verdict in ("incorrect", "error", "degraded")


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

SOURCE_ACCOUNTS_SQL = """
                      SELECT DISTINCT a.id, a.name, a.platform
                      FROM accounts a
                               JOIN account_groups ag ON ag.account_id = a.id
                               JOIN groups g ON g.id = ag.group_id
                      WHERE g.name = ANY(%(group_names)s)
                        AND g.deleted_at IS NULL
                        AND a.priority < %(priority_lt)s
                        AND a.status = 'active'
                        AND a.schedulable = true
                        AND a.deleted_at IS NULL
                      ORDER BY a.id \
                      """

FIND_ACCOUNT_BY_NAME_SQL = """
                           SELECT id, name, platform, credentials -> 'model_mapping' AS model_mapping
                           FROM accounts WHERE name = %(name)s AND deleted_at IS NULL LIMIT 1 \
                           """

FIND_GROUP_BY_NAME_SQL = """
                         SELECT id, name FROM groups WHERE name = %(name)s AND deleted_at IS NULL LIMIT 1 \
                         """

INSERT_GROUP_SQL = """
                   INSERT INTO groups (name, platform, is_exclusive, status, created_at, updated_at)
                   VALUES (%(name)s, %(platform)s, true, 'active', now(), now())
                       RETURNING id \
                   """

# is_exclusive=true：保证该检测分组只会调度到这一个被测账号，
# 避免第三方检测流量被路由到分组里的其他账号而失去针对性。

FIND_ACCOUNT_GROUP_SQL = """
                         SELECT 1 FROM account_groups WHERE account_id = %(account_id)s AND group_id = %(group_id)s LIMIT 1 \
                         """

INSERT_ACCOUNT_GROUP_SQL = """
                           INSERT INTO account_groups (account_id, group_id) VALUES (%(account_id)s, %(group_id)s)
                               ON CONFLICT DO NOTHING \
                           """

FIND_API_KEY_BY_NAME_SQL = """
                           SELECT id, key, group_id FROM api_keys
                           WHERE name = %(name)s AND user_id = %(user_id)s AND deleted_at IS NULL
                               LIMIT 1 \
                           """

INSERT_API_KEY_SQL = """
                     INSERT INTO api_keys (user_id, key, name, group_id, status, created_at, updated_at)
                     VALUES (%(user_id)s, %(key)s, %(name)s, %(group_id)s, 'active', now(), now())
                         RETURNING id \
                     """


# ---------------------------------------------------------------------------
# I/O：数据库
# ---------------------------------------------------------------------------


class Database:
    def __init__(self, dsn: str):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError('pip install "psycopg[binary]"') from exc
        self._conn = psycopg.connect(dsn, row_factory=dict_row, autocommit=True)

    def query(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)

    def insert_returning_id(self, sql: str, params: dict[str, Any]) -> int:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            return int(row["id"])

    def close(self) -> None:
        self._conn.close()


@dataclass
class ProvisionResult:
    account_id: int
    account_name: str
    platform: str
    group_id: int
    group_name: str
    api_key: str
    key_created: bool
    group_created: bool
    model_mapping: dict[str, Any] = field(default_factory=dict)


class Provisioner:
    """在隔离检测库（target_db）中按需创建检测分组 / Key，并挂账号。"""

    def __init__(self, target_db: Database, cfg: dict[str, Any], log: Any):
        self.db = target_db
        self.cfg = cfg
        self.log = log

    def ensure(self, account_name: str, platform: str) -> ProvisionResult | None:
        account_row = self.db.query(FIND_ACCOUNT_BY_NAME_SQL, {"name": account_name})
        if not account_row:
            return None
        target_account_id = int(account_row[0]["id"])

        group_name = detection_group_name(account_name)
        group_row = self.db.query(FIND_GROUP_BY_NAME_SQL, {"name": group_name})
        group_created = False
        if group_row:
            group_id = int(group_row[0]["id"])
        else:
            group_id = self.db.insert_returning_id(
                INSERT_GROUP_SQL, {"name": group_name, "platform": platform or "anthropic"}
            )
            group_created = True
            self.log(f"[create] group '{group_name}' id={group_id}")

        if not self.db.query(
                FIND_ACCOUNT_GROUP_SQL, {"account_id": target_account_id, "group_id": group_id}
        ):
            self.db.execute(
                INSERT_ACCOUNT_GROUP_SQL, {"account_id": target_account_id, "group_id": group_id}
            )
            self.log(f"[link] account '{account_name}'(id={target_account_id}) -> group '{group_name}'")

        key_name = detection_key_name(account_name)
        user_id = int(self.cfg["target"]["user_id"])
        key_row = self.db.query(FIND_API_KEY_BY_NAME_SQL, {"name": key_name, "user_id": user_id})
        key_created = False
        if key_row:
            api_key_value = str(key_row[0]["key"])
            if int(key_row[0]["group_id"] or 0) != group_id:
                self.log(
                    f"[warn] key '{key_name}' 当前绑定的 group_id={key_row[0]['group_id']} "
                    f"与预期的 {group_id} 不一致，请人工核对"
                )
        else:
            api_key_value = generate_api_key(self.cfg["target"]["api_key_prefix"])
            self.db.insert_returning_id(
                INSERT_API_KEY_SQL,
                {"user_id": user_id, "key": api_key_value, "name": key_name, "group_id": group_id},
            )
            key_created = True
            self.log(f"[create] api key '{key_name}' for group id={group_id}")

        raw_mapping = account_row[0].get("model_mapping")
        model_mapping = raw_mapping if isinstance(raw_mapping, dict) else {}

        return ProvisionResult(
            account_id=target_account_id,
            account_name=account_name,
            platform=platform,
            group_id=group_id,
            group_name=group_name,
            api_key=api_key_value,
            key_created=key_created,
            group_created=group_created,
            model_mapping=model_mapping,
        )


# ---------------------------------------------------------------------------
# 第三方检测适配
# ---------------------------------------------------------------------------


async def run_claude_checker(
        cfg: dict[str, Any], base_url: str, api_key: str, model: str
) -> dict[str, Any]:
    import httpx

    checker_cfg = cfg["checkers"]["claude"]
    checker_base = str(checker_cfg["base_url"]).rstrip("/")
    token = str(checker_cfg.get("api_key") or "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    payload: dict[str, Any] = {
        "url": base_url,
        "apiKey": api_key,
        "model": model,
        "provider": checker_cfg.get("provider", "claude"),
    }
    if checker_cfg.get("check_token_usage"):
        payload["checkTokenUsage"] = True
    if checker_cfg.get("attribution_only"):
        payload["attributionOnly"] = True

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(f"{checker_base}/api/v1/check", json=payload, headers=headers)
        resp.raise_for_status()
        task_id = resp.json()["taskId"]

        interval = float(checker_cfg["poll_interval_seconds"])
        deadline = time.monotonic() + float(checker_cfg["poll_timeout_seconds"])
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            poll = await client.get(f"{checker_base}/api/v1/check/{task_id}", headers=headers)
            poll.raise_for_status()
            data = poll.json()
            if data.get("status") in ("done", "error"):
                return data
        return {"status": "timeout", "taskId": task_id}


async def run_gpt_checker(
        cfg: dict[str, Any], base_url: str, api_key: str, model: str
) -> dict[str, Any]:
    import httpx

    checker_cfg = cfg["checkers"]["gpt"]
    checker_base = str(checker_cfg["base_url"]).rstrip("/")

    payload: dict[str, Any] = {
        "benchmark": checker_cfg.get("benchmark", "candy"),
        "base_url": base_url,
        "api_key": api_key,
    }
    if model:
        payload["model"] = model
    if checker_cfg.get("reasoning_effort"):
        payload["reasoning_effort"] = checker_cfg["reasoning_effort"]

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(f"{checker_base}/api/v1/tests", json=payload)
        resp.raise_for_status()
        task_id = resp.json()["id"]

        interval = float(checker_cfg["poll_interval_seconds"])
        deadline = time.monotonic() + float(checker_cfg["poll_timeout_seconds"])
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            poll = await client.get(f"{checker_base}/api/v1/tests/{task_id}")
            poll.raise_for_status()
            data = poll.json()
            if data.get("status") in ("succeeded", "failed", "cancelled"):
                return data
        return {"status": "timeout", "id": task_id}


# ---------------------------------------------------------------------------
# 编排
# ---------------------------------------------------------------------------


@dataclass
class CheckOutcome:
    account_id: int
    account_name: str
    model: str
    checker: str
    status: str
    verdict: str | None
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def abnormal(self) -> bool:
        return self.error is not None or is_abnormal_verdict(self.checker, self.verdict)

    def as_report(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "account_name": self.account_name,
            "model": self.model,
            "checker": self.checker,
            "status": self.status,
            "verdict": self.verdict,
            "abnormal": self.abnormal(),
            "error": self.error,
        }


async def run_once(
        cfg: dict[str, Any],
        source_db: Database,
        provisioner: Provisioner,
        log: Any,
        dry_run: bool = False,
) -> tuple[list[CheckOutcome], list[str]]:
    rows = source_db.query(
        SOURCE_ACCOUNTS_SQL,
        {
            "group_names": list(cfg["scheduler"]["source_groups"]),
            "priority_lt": int(cfg["scheduler"]["priority_lt"]),
        },
    )
    if not rows:
        log("[warn] 未查到满足条件的待检测账号（分组/优先级/可调度状态）")
        return [], []

    missing_accounts: list[str] = []
    provisioned: list[ProvisionResult] = []
    for row in rows:
        if dry_run:
            log(f"[dry-run] would ensure group/key for account '{row['name']}' (id={row['id']})")
            continue
        result = provisioner.ensure(str(row["name"]), str(row["platform"] or ""))
        if result is None:
            missing_accounts.append(str(row["name"]))
            log(f"[skip] 隔离库 sub2api 中未找到同名账号 '{row['name']}'，跳过并通知")
            continue
        provisioned.append(result)

    if dry_run:
        log(
            json.dumps(
                {
                    "selected_accounts": [{"id": r["id"], "name": r["name"]} for r in rows],
                    "models": cfg["scheduler"]["models"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return [], []

    all_models = list(cfg["scheduler"]["models"])
    concurrency = int(cfg["limits"]["concurrency"])
    semaphore = asyncio.Semaphore(max(1, concurrency))
    outcomes: list[CheckOutcome] = []

    async def run_one(target: ProvisionResult, model: str) -> None:
        checker = resolve_checker(model)
        # 按账号 platform 过滤：anthropic 账号只测 claude 模型，openai 账号只测 gpt 模型
        expected_checker = CHECKER_CLAUDE if (target.platform or "").lower() == "anthropic" else CHECKER_GPT
        if checker != expected_checker:
            return
        # 按账号 model_mapping 过滤：空映射视为支持全部；非空时只测映射中列出的模型
        if not model_matches_mapping(target.model_mapping, model):
            log(f"[skip] {target.account_name} 不支持模型 {model}（model_mapping 未匹配），跳过")
            return
        async with semaphore:
            try:
                if checker == CHECKER_CLAUDE:
                    detail = await run_claude_checker(
                        cfg, cfg["target"]["base_url"], target.api_key, model
                    )
                else:
                    detail = await run_gpt_checker(
                        cfg, cfg["target"]["base_url"], target.api_key, model
                    )
                status = str(detail.get("status") or "unknown")
                outcome = CheckOutcome(
                    account_id=target.account_id,
                    account_name=target.account_name,
                    model=model,
                    checker=checker,
                    status=status,
                    verdict=extract_verdict(checker, detail),
                    detail=detail,
                )
            except Exception as exc:  # noqa: BLE001 - 单个检测失败不影响其他账号/模型
                outcome = CheckOutcome(
                    account_id=target.account_id,
                    account_name=target.account_name,
                    model=model,
                    checker=checker,
                    status="error",
                    verdict=None,
                    error=f"{type(exc).__name__}: {exc}"[:400],
                )
        outcomes.append(outcome)
        log(
            json.dumps(
                {
                    "ts": datetime.now(dt_timezone.utc).isoformat(timespec="seconds"),
                    **outcome.as_report(),
                },
                ensure_ascii=False,
            )
        )

    await asyncio.gather(
        *(run_one(target, model) for target in provisioned for model in all_models)
    )
    return outcomes, missing_accounts


# ---------------------------------------------------------------------------
# Lark 通知
# ---------------------------------------------------------------------------


STATUS_LABELS = {
    "done": "检测完成",
    "succeeded": "检测完成",
    "running": "进行中",
    "pending": "排队中",
    "error": "检测失败",
    "failed": "检测失败",
    "cancelled": "已取消",
    "timeout": "检测超时",
}

VERDICT_LABELS = {
    # cctest.ai
    "official": "官方直连",
    "official_flawed": "官方直连（有瑕疵）",
    "unofficial": "非官方渠道",
    "reversed": "疑似反向渠道",
    "not_claude": "非 Claude 模型",
    # manxue.ai
    "passed": "通过",
    "incorrect": "未通过",
    "error": "检测异常",
    "normal": "正常",
    "degraded": "疑似降智",
    "unknown": "无法判定",
}

CHECKER_LABELS = {
    "claude": "Claude 检测",
    "gpt": "GPT 检测",
}


def _label(mapping: dict[str, str], value: Any, default: str = "—") -> str:
    if value is None:
        return default
    return mapping.get(str(value), str(value))


def build_lark_card(
        outcomes: list[dict[str, Any]], missing_accounts: list[str], *, now_iso: str
) -> dict[str, Any]:
    abnormal = [o for o in outcomes if o.get("abnormal")]
    if abnormal or missing_accounts:
        template, title = "red", "上游渠道模型检测：发现异常"
    else:
        template, title = "green", "上游渠道模型检测：全部正常"

    summary = (
        f"共 **{len(outcomes)}** 条检测结果 · 异常 **{len(abnormal)}** · "
        f"未匹配到账号 **{len(missing_accounts)}**"
    )
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": summary}},
        {"tag": "hr"},
    ]

    for o in sorted(outcomes, key=lambda x: (not x.get("abnormal"), x.get("account_name") or "")):
        lines = [
            f"**{o.get('account_name')}** · {o.get('model')} · {_label(CHECKER_LABELS, o.get('checker'))}",
            f"状态：{_label(STATUS_LABELS, o.get('status'))} · 判定：{_label(VERDICT_LABELS, o.get('verdict'))}",
        ]
        if o.get("error"):
            lines.append(f"error: {o['error']}")
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}})
        elements.append({"tag": "hr"})

    if missing_accounts:
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "隔离检测库(sub2api)中未找到同名账号，已跳过：\n"
                               + "\n".join(f"- {name}" for name in missing_accounts),
                },
            }
        )

    elements.append(
        {
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": now_iso}],
        }
    )
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
            "elements": elements,
        },
    }


def build_lark_text(text: str) -> dict[str, Any]:
    return {"msg_type": "text", "content": {"text": text}}


async def post_lark(webhook_url: str, payload: dict[str, Any], log: Any) -> bool:
    if not webhook_url:
        return False
    import httpx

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
        except Exception as exc:  # noqa: BLE001
            log(f"[warn] lark notify error (attempt {attempt + 1}): {exc}")
        await asyncio.sleep(backoff)
        backoff *= 2
    return False


async def notify(
        cfg: dict[str, Any], outcomes: list[CheckOutcome], missing_accounts: list[str], log: Any
) -> None:
    alert = cfg.get("alert", {}) or {}
    webhook_url = str(alert.get("lark_webhook_url") or "")
    if not webhook_url:
        return
    now_iso = datetime.now(dt_timezone.utc).astimezone().isoformat(timespec="seconds")
    reports = [o.as_report() for o in outcomes]
    if reports or missing_accounts:
        await post_lark(webhook_url, build_lark_card(reports, missing_accounts, now_iso=now_iso), log)
    elif alert.get("notify_when_empty", True):
        await post_lark(webhook_url, build_lark_text(f"上游渠道模型检测：本轮无候选账号 · {now_iso}"), log)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="上游渠道账号模型检测")
    parser.add_argument("--config", required=True, help="YAML 配置路径")
    parser.add_argument("--once", action="store_true", help="只跑一轮后退出（默认行为）")
    parser.add_argument("--interval-minutes", type=int, default=0, help="守护模式轮询间隔")
    parser.add_argument("--jsonl", default="", help="追加写入检测结果 JSONL")
    parser.add_argument("--dry-run", action="store_true", help="只打印将选中的账号，不创建分组/Key/发请求")
    parser.add_argument("--log-file", default="", help="追加写入运行日志")
    return parser.parse_args(argv)


def write_jsonl(path: str | None, outcomes: list[CheckOutcome]) -> None:
    if not path:
        return
    with Path(path).open("a", encoding="utf-8") as fh:
        for outcome in outcomes:
            fh.write(json.dumps(outcome.as_report(), ensure_ascii=False) + "\n")


def print_summary(outcomes: list[CheckOutcome], missing_accounts: list[str]) -> None:
    if not outcomes and not missing_accounts:
        print("no results")
        return
    for o in outcomes:
        flag = "异常" if o.abnormal() else "正常"
        print(
            f"[{flag}] {o.account_name} {o.model} {_label(CHECKER_LABELS, o.checker)}"
            f" · 状态：{_label(STATUS_LABELS, o.status)} · 判定：{_label(VERDICT_LABELS, o.verdict)}"
        )
    for name in missing_accounts:
        print(f"[缺失] {name}: 隔离库 sub2api 中未找到同名账号")


async def main_async(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    log_fh = Path(args.log_file).open("a", encoding="utf-8") if args.log_file else None

    def log(message: str) -> None:
        print(message, flush=True)
        if log_fh:
            log_fh.write(message + "\n")
            log_fh.flush()

    source_db = Database(cfg["source_db"]["dsn"])
    target_db = Database(cfg["target_db"]["dsn"]) if not args.dry_run else None
    provisioner = Provisioner(target_db, cfg, log) if target_db else None

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, AttributeError):
            pass

    interval_minutes = args.interval_minutes or int(cfg["scheduler"]["interval_minutes"])
    cron_expr = str(cfg["scheduler"].get("cron") or "").strip()
    last_run_minute = ""
    if cron_expr:
        log(f"[scheduler] 使用 cron 表达式调度：{cron_expr}")
    try:
        while not stop_event.is_set():
            if cron_expr:
                now = datetime.now().astimezone()
                minute_key = now.strftime("%Y%m%d%H%M")
                if minute_key == last_run_minute or not cron_matches(cron_expr, now):
                    # 未命中的分钟：睡到下一分钟边界后继续检查
                    sleep_seconds = 60 - now.second - now.microsecond / 1_000_000
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=max(1.0, sleep_seconds))
                    except asyncio.TimeoutError:
                        pass
                    continue
                last_run_minute = minute_key

            if args.dry_run:
                outcomes, missing = await run_once(cfg, source_db, None, log, dry_run=True)  # type: ignore[arg-type]
            else:
                outcomes, missing = await run_once(cfg, source_db, provisioner, log)  # type: ignore[arg-type]
            print_summary(outcomes, missing)
            write_jsonl(args.jsonl or None, outcomes)
            if not args.dry_run:
                await notify(cfg, outcomes, missing, log)

            if args.once or args.dry_run:
                break
            if not cron_expr:
                if interval_minutes <= 0:
                    break
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval_minutes * 60)
                except asyncio.TimeoutError:
                    pass
    finally:
        if log_fh:
            log_fh.close()
        source_db.close()
        if target_db:
            target_db.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main_async(parse_args())))
    except KeyboardInterrupt:
        pass

