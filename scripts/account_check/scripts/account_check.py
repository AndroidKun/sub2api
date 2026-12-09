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
        # 仅选取最近 N 小时内使用过的账号进行检测；0 表示不限制
        "last_used_within_hours": 12,
        # 检测失败（error/failed/cancelled/timeout）后延迟多少分钟补偿检测一次；0 表示不补偿
        "retry_delay_minutes": 10,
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
    try:
        last_used_hours = int(cfg["scheduler"].get("last_used_within_hours") or 0)
        retry_delay = int(cfg["scheduler"].get("retry_delay_minutes") or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("config.scheduler.last_used_within_hours/retry_delay_minutes must be integers") from exc
    if last_used_hours < 0:
        raise ValueError("config.scheduler.last_used_within_hours must be >= 0")
    if retry_delay < 0:
        raise ValueError("config.scheduler.retry_delay_minutes must be >= 0")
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


CLAUDE_SCORE_LABELS = {
    "tag_check": "标签校验",
    "stream_structure": "流结构",
    "non_stream": "非流结构",
    "websearch": "WebSearch",
    "signature_proto": "签名校验",
    "output_config": "结构化输出",
    "server_tool": "工具调用",
    "knowledge": "知识库",
    "model_attribution": "模型归因",
    "doc_recognition": "文档识别",
    "image_recognition": "图片识别",
}


def extract_score(checker: str, detail: dict[str, Any]) -> tuple[int | float | None, int | None]:
    """提取检测分数；返回值第二位为满分，未知时返回 None。"""
    if checker == CHECKER_CLAUDE:
        total = detail.get("total")
        if isinstance(total, (int, float)) and not isinstance(total, bool):
            return total, 100
        return None, None
    for container_key in ("candy", "assessment"):
        container = detail.get(container_key)
        if not isinstance(container, dict):
            continue
        for score_key in ("score", "total"):
            value = container.get(score_key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value, None
    return None, None


def extract_verdict_reason(checker: str, detail: dict[str, Any]) -> str | None:
    """把 cctest.ai 的扣分明细拼成可读原因（仅 Claude 检测提供）。"""
    if checker != CHECKER_CLAUDE:
        return None
    parts: list[str] = []
    scores = detail.get("scores")
    if isinstance(scores, dict):
        lost = [
            f"{CLAUDE_SCORE_LABELS.get(key, key)} {value}/10"
            for key, value in scores.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 10
        ]
        if lost:
            parts.append("扣分项：" + "、".join(lost))
    attribution = detail.get("attribution")
    if isinstance(attribution, dict):
        prediction = attribution.get("prediction")
        probability = attribution.get("probability")
        if prediction:
            suffix = f"（{probability}%）" if probability is not None else ""
            parts.append(f"指纹归因：{prediction}{suffix}")
        if attribution.get("swapSuspected"):
            parts.append("疑似模型替换")
    return "；".join(parts) or None


GPT_CANDY_STATUS_LABELS = {
    "incorrect": "糖果答案不符",
    "error": "糖果检测异常",
    "passed": "糖果检测通过",
}

GPT_QUALITY_LABELS = {
    "degraded": "疑似降智",
    "unknown": "无法判定",
    "normal": "正常",
}


def _text_snippet(value: Any, limit: int = 80) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.replace("**", "").split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1] + "…"


def extract_gpt_detail_reason(checker: str, detail: dict[str, Any]) -> str | None:
    """manxue 不返回失败原因，用糖果状态 + 回答节选 + 耗时/推理量拼出可读原因。"""
    if checker != CHECKER_GPT:
        return None
    candy = detail.get("candy")
    if isinstance(candy, dict) and candy.get("status"):
        status = str(candy["status"])
        parts = [GPT_CANDY_STATUS_LABELS.get(status, f"糖果检测 {status}")]
        duration = candy.get("duration_ms")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool):
            parts.append(f"耗时 {duration / 1000:.1f}s")
        reasoning = candy.get("reasoning_tokens")
        if isinstance(reasoning, (int, float)) and not isinstance(reasoning, bool):
            parts.append(f"推理 {int(reasoning)} tokens")
        snippet = _text_snippet(candy.get("answer"))
        if snippet:
            parts.append(f"回答节选：{snippet}")
        return "，".join(parts)
    assessment = detail.get("assessment")
    if isinstance(assessment, dict) and assessment.get("quality"):
        quality = str(assessment["quality"])
        return f"模型评估：{GPT_QUALITY_LABELS.get(quality, quality)}"
    return None


def extract_failure_reason(checker: str, detail: dict[str, Any]) -> str | None:
    """从第三方检测返回中提取失败原因，便于通知中直接定位问题。"""
    error = detail.get("error")
    if error:
        return str(error)[:400]
    if checker == CHECKER_GPT:
        candy = detail.get("candy")
        if isinstance(candy, dict) and candy.get("error"):
            return str(candy["error"])[:400]
        assessment = detail.get("assessment")
        if isinstance(assessment, dict) and assessment.get("reason"):
            return str(assessment["reason"])[:400]
    return None


FAILED_STATUSES = ("error", "failed", "cancelled", "timeout")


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
                        AND (%(last_used_within_hours)s <= 0
                             OR a.last_used_at > now() - make_interval(hours => %(last_used_within_hours)s))
                        AND a.status = 'active'
                        AND a.schedulable = true
                        AND a.deleted_at IS NULL
                      ORDER BY a.id \
                      """

SOURCE_ACCOUNT_FULL_SQL = """
                         SELECT * FROM accounts WHERE name = %(name)s AND deleted_at IS NULL LIMIT 1 \
                         """

FIND_ACCOUNT_BY_NAME_SQL = """
                           SELECT id, name, platform, status, schedulable,
                                  credentials -> 'model_mapping' AS model_mapping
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

    def columns(self, table: str) -> set[str]:
        rows = self.query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %(table)s",
            {"table": table},
        )
        return {str(r["column_name"]) for r in rows}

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


@dataclass
class UnavailableAccount:
    """隔离库中存在同名账号，但状态不可用或不可调度。"""
    account_name: str
    reason: str


class Provisioner:
    """在隔离检测库（target_db）中按需创建检测分组 / Key，并挂账号。

    隔离库缺少同名账号时，从生产库（source_db）同步插入一行后再继续。
    """

    def __init__(self, target_db: Database, cfg: dict[str, Any], log: Any,
                 source_db: Database | None = None):
        self.db = target_db
        self.cfg = cfg
        self.log = log
        self.source_db = source_db

    def sync_account(self, account_name: str) -> bool:
        """从生产库复制账号行到隔离库（列取交集，跨库外键置空）。"""
        if self.source_db is None:
            return False
        rows = self.source_db.query(SOURCE_ACCOUNT_FULL_SQL, {"name": account_name})
        if not rows:
            return False
        source_row = rows[0]
        target_columns = self.db.columns("accounts")
        if not target_columns:
            return False

        # 主键由隔离库自增生成，不能携带生产库的 id；
        # 跨库外键在本库可能不存在，统一置空避免外键约束失败。
        exclude = {"id"}
        null_out = {"proxy_id", "proxy_fallback_origin_id", "parent_account_id"}
        data: dict[str, Any] = {}
        json_values: dict[str, Any] = {}
        try:
            from psycopg.types.json import Jsonb
        except ImportError:  # pragma: no cover
            Jsonb = None  # type: ignore[assignment]
        for key, value in source_row.items():
            if key not in target_columns or key in exclude:
                continue
            if key in null_out:
                data[key] = None
            elif isinstance(value, (dict, list)) and Jsonb is not None:
                json_values[key] = Jsonb(value)
            else:
                data[key] = value
        data.update(json_values)
        if not data:
            return False

        columns = list(data.keys())
        placeholders = ", ".join(f"%({c})s" for c in columns)
        sql = f'INSERT INTO accounts ({", ".join(columns)}) VALUES ({placeholders}) RETURNING id'
        new_id = self.db.insert_returning_id(sql, data)
        self.log(f"[sync] 已从生产库同步账号 '{account_name}' 到隔离库 (id={new_id})")
        return True

    def ensure(self, account_name: str, platform: str) -> ProvisionResult | UnavailableAccount | None:
        account_row = self.db.query(FIND_ACCOUNT_BY_NAME_SQL, {"name": account_name})
        if not account_row:
            # 隔离库缺失时自动从生产库同步，避免反复出现"未找到同名账号"
            if self.sync_account(account_name):
                account_row = self.db.query(FIND_ACCOUNT_BY_NAME_SQL, {"name": account_name})
            if not account_row:
                return None
        row = account_row[0]
        target_account_id = int(row["id"])

        # 隔离库账号必须处于可调度状态才能用于检测，否则请求会在网关调度阶段被拒（503），
        # 白白消耗第三方检测额度且结果会被误判为检测失败。
        status = str(row.get("status") or "")
        if status != "active":
            return UnavailableAccount(account_name, f"账号状态不可用（status={status or 'unknown'}）")
        schedulable = row.get("schedulable")
        if schedulable is not True:
            return UnavailableAccount(account_name, f"账号不可调度（schedulable={schedulable}）")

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
        report: dict[str, Any] = {
            "account_id": self.account_id,
            "account_name": self.account_name,
            "model": self.model,
            "checker": self.checker,
            "status": self.status,
            "verdict": self.verdict,
            "abnormal": self.abnormal(),
            "error": self.error,
        }
        # cctest.ai 的诊断字段：实际响应模型、数字指纹归因、总分，便于事后追溯
        detail = self.detail or {}
        if self.checker == CHECKER_CLAUDE:
            if detail.get("responseModel"):
                report["response_model"] = detail["responseModel"]
            attribution = detail.get("attribution")
            if isinstance(attribution, dict):
                if attribution.get("prediction"):
                    report["attribution_prediction"] = attribution["prediction"]
                if attribution.get("probability") is not None:
                    report["attribution_probability"] = attribution["probability"]
                if attribution.get("swapSuspected") is not None:
                    report["swap_suspected"] = attribution["swapSuspected"]
            if detail.get("total") is not None:
                report["total_score"] = detail["total"]
        score, score_max = extract_score(self.checker, detail)
        if score is not None:
            report["score"] = score
            if score_max is not None:
                report["score_max"] = score_max
        if self.abnormal():
            fallback = "检测服务未返回扣分明细" if self.checker == CHECKER_CLAUDE else "检测服务未返回判定明细"
            report["reason"] = (
                self.error
                or extract_failure_reason(self.checker, detail)
                or extract_verdict_reason(self.checker, detail)
                or extract_gpt_detail_reason(self.checker, detail)
                or fallback
            )
        return report

    def as_log_record(self) -> dict[str, Any]:
        """日志/JSONL 记录：在报告基础上附加第三方原始返回，供事后复盘。"""
        record = self.as_report()
        # manxue 任务仅保留 1 小时，必须落盘才能事后追踪（含 candy.answer/耗时/token 统计）。
        # 该字段只进日志，不进 Lark 通知。
        if self.checker == CHECKER_GPT and self.detail:
            record["manxue_raw"] = self.detail
        return record


async def check_account_model(
        cfg: dict[str, Any], target: ProvisionResult, model: str
) -> CheckOutcome:
    """对单个（账号, 模型）执行一次检测；失败返回 status=error 的结果而不是抛异常。"""
    checker = resolve_checker(model)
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
        # 失败状态统一填 error：既能在通知中展示第三方返回的失败原因，
        # 也让 CheckOutcome.abnormal() 将其计入异常（避免 status=error 却漏报）。
        failure_reason = extract_failure_reason(checker, detail)
        if failure_reason is None and status in FAILED_STATUSES:
            failure_reason = f"检测未成功完成（status={status}）"
        return CheckOutcome(
            account_id=target.account_id,
            account_name=target.account_name,
            model=model,
            checker=checker,
            status=status,
            verdict=extract_verdict(checker, detail),
            detail=detail,
            error=failure_reason,
        )
    except Exception as exc:  # noqa: BLE001 - 单个检测失败不影响其他账号/模型
        return CheckOutcome(
            account_id=target.account_id,
            account_name=target.account_name,
            model=model,
            checker=checker,
            status="error",
            verdict=None,
            error=f"{type(exc).__name__}: {exc}"[:400],
        )


async def run_once(
        cfg: dict[str, Any],
        source_db: Database,
        provisioner: Provisioner,
        log: Any,
        dry_run: bool = False,
) -> tuple[list[CheckOutcome], list[str], list[UnavailableAccount]]:
    rows = source_db.query(
        SOURCE_ACCOUNTS_SQL,
        {
            "group_names": list(cfg["scheduler"]["source_groups"]),
            "last_used_within_hours": int(cfg["scheduler"].get("last_used_within_hours") or 0),
        },
    )
    if not rows:
        log("[warn] 未查到满足条件的待检测账号（分组/最近使用时间/可调度状态）")
        return [], [], []

    missing_accounts: list[str] = []
    unavailable_accounts: list[UnavailableAccount] = []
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
        if isinstance(result, UnavailableAccount):
            unavailable_accounts.append(result)
            log(f"[skip] 隔离库账号 '{result.account_name}' {result.reason}，跳过并通知")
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
        return [], [], []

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
            outcome = await check_account_model(cfg, target, model)
        outcomes.append(outcome)
        log(
            json.dumps(
                {
                    "ts": datetime.now(dt_timezone.utc).isoformat(timespec="seconds"),
                    **outcome.as_log_record(),
                },
                ensure_ascii=False,
            )
        )

    await asyncio.gather(
        *(run_one(target, model) for target in provisioned for model in all_models)
    )
    return outcomes, missing_accounts, unavailable_accounts


async def retry_failed_checks(
        cfg: dict[str, Any],
        provisioner: Provisioner,
        failed: list[CheckOutcome],
        log: Any,
        stop_event: asyncio.Event,
) -> list[CheckOutcome]:
    """对检测失败的（账号, 模型）组合延迟后补偿检测一次。"""
    delay_minutes = int(cfg["scheduler"].get("retry_delay_minutes") or 0)
    if delay_minutes <= 0 or not failed:
        return []
    log(f"[retry] 本轮 {len(failed)} 条检测失败，{delay_minutes} 分钟后执行补偿检测")
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay_minutes * 60)
        return []  # 补偿等待期间收到停止信号，放弃补偿
    except asyncio.TimeoutError:
        pass

    retried: list[CheckOutcome] = []
    for previous in failed:
        if stop_event.is_set():
            break
        target = provisioner.ensure(previous.account_name, "")
        if not isinstance(target, ProvisionResult):
            log(f"[retry] 账号 '{previous.account_name}' 当前不可用，跳过补偿")
            continue
        outcome = await check_account_model(cfg, target, previous.model)
        retried.append(outcome)
        log(
            json.dumps(
                {
                    "ts": datetime.now(dt_timezone.utc).isoformat(timespec="seconds"),
                    "retry": True,
                    **outcome.as_log_record(),
                },
                ensure_ascii=False,
            )
        )
    return retried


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


def _format_score(report: dict[str, Any]) -> str | None:
    score = report.get("score")
    if score is None:
        return None
    text = f"{score:g}"
    max_score = report.get("score_max")
    return f"{text}/{max_score}" if max_score is not None else text


def build_lark_card(
        outcomes: list[dict[str, Any]],
        missing_accounts: list[str],
        unavailable_accounts: list[dict[str, str]],
        *,
        now_iso: str,
        title_prefix: str = "",
) -> dict[str, Any]:
    abnormal = [o for o in outcomes if o.get("abnormal")]
    if abnormal or missing_accounts or unavailable_accounts:
        template, title = "red", f"上游渠道模型检测{title_prefix}：发现异常"
    else:
        template, title = "green", f"上游渠道模型检测{title_prefix}：全部正常"

    summary = (
        f"共 **{len(outcomes)}** 条检测结果 · 异常 **{len(abnormal)}** · "
        f"未匹配到账号 **{len(missing_accounts)}** · 不可用账号 **{len(unavailable_accounts)}**"
    )
    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": summary}},
        {"tag": "hr"},
    ]

    for o in sorted(outcomes, key=lambda x: (not x.get("abnormal"), x.get("account_name") or "")):
        status_line = (
            f"状态：{_label(STATUS_LABELS, o.get('status'))}"
            f" · 判定：{_label(VERDICT_LABELS, o.get('verdict'))}"
        )
        score_text = _format_score(o)
        if score_text:
            status_line += f" · 分数：{score_text}"
        lines = [
            f"**{o.get('account_name')}** · {o.get('model')} · {_label(CHECKER_LABELS, o.get('checker'))}",
            status_line,
        ]
        if o.get("reason"):
            lines.append(f"原因：{o['reason']}")
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}})
        elements.append({"tag": "hr"})

    if unavailable_accounts:
        elements.append(
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "隔离库中存在同名账号，但不可用/不可调度，已跳过：\n"
                               + "\n".join(
                                   f"- {u['account_name']}：{u['reason']}" for u in unavailable_accounts
                               ),
                },
            }
        )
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
        cfg: dict[str, Any],
        outcomes: list[CheckOutcome],
        missing_accounts: list[str],
        unavailable_accounts: list[UnavailableAccount],
        log: Any,
        title_prefix: str = "",
) -> None:
    alert = cfg.get("alert", {}) or {}
    webhook_url = str(alert.get("lark_webhook_url") or "")
    if not webhook_url:
        return
    now_iso = datetime.now(dt_timezone.utc).astimezone().isoformat(timespec="seconds")
    reports = [o.as_report() for o in outcomes]
    unavailable_payload = [
        {"account_name": u.account_name, "reason": u.reason} for u in unavailable_accounts
    ]
    if reports or missing_accounts or unavailable_payload:
        await post_lark(
            webhook_url,
            build_lark_card(reports, missing_accounts, unavailable_payload, now_iso=now_iso),
            log,
        )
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
            fh.write(json.dumps(outcome.as_log_record(), ensure_ascii=False) + "\n")


def print_summary(
        outcomes: list[CheckOutcome],
        missing_accounts: list[str],
        unavailable_accounts: list[UnavailableAccount],
) -> None:
    if not outcomes and not missing_accounts and not unavailable_accounts:
        print("no results")
        return
    for o in outcomes:
        flag = "异常" if o.abnormal() else "正常"
        print(
            f"[{flag}] {o.account_name} {o.model} {_label(CHECKER_LABELS, o.checker)}"
            f" · 状态：{_label(STATUS_LABELS, o.status)} · 判定：{_label(VERDICT_LABELS, o.verdict)}"
        )
        if o.error:
            print(f"    原因：{o.error}")
    for u in unavailable_accounts:
        print(f"[不可用] {u.account_name}: {u.reason}，已跳过")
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
    provisioner = Provisioner(target_db, cfg, log, source_db) if target_db else None

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, AttributeError):
            pass

    interval_minutes = args.interval_minutes or int(cfg["scheduler"]["interval_minutes"])
    cron_expr = str(cfg["scheduler"].get("cron") or "").strip()
    # --once / --dry-run 为手动即时执行，忽略 cron 调度等待
    cron_scheduled = bool(cron_expr) and not (args.once or args.dry_run)
    last_run_minute = ""
    if cron_scheduled:
        log(f"[scheduler] 使用 cron 表达式调度：{cron_expr}")
    try:
        while not stop_event.is_set():
            if cron_scheduled:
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
                outcomes, missing, unavailable = await run_once(cfg, source_db, None, log, dry_run=True)  # type: ignore[arg-type]
            else:
                outcomes, missing, unavailable = await run_once(cfg, source_db, provisioner, log)  # type: ignore[arg-type]
            print_summary(outcomes, missing, unavailable)
            write_jsonl(args.jsonl or None, outcomes)
            if not args.dry_run:
                await notify(cfg, outcomes, missing, unavailable, log)
                failed = [o for o in outcomes if o.status in FAILED_STATUSES]
                if failed:
                    retried = await retry_failed_checks(cfg, provisioner, failed, log, stop_event)  # type: ignore[arg-type]
                    if retried:
                        print_summary(retried, [], [])
                        await notify(cfg, retried, [], [], log, title_prefix="（补偿检测）")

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

