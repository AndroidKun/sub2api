"""Unit tests for usage_tps_alert.py.

Run with: python3 -m unittest scripts/test_usage_tps_alert.py
Pure helpers need no third-party packages; FakeDB emulates the two SQL queries.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_MODULE_PATH = Path(__file__).with_name("usage_tps_alert.py")
_spec = importlib.util.spec_from_file_location("utps", _MODULE_PATH)
utps = importlib.util.module_from_spec(_spec)
sys.modules["utps"] = utps
_spec.loader.exec_module(utps)  # type: ignore[union-attr]

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


def row(
    *,
    row_id=1,
    group_id=1,
    group_name="CCMAX",
    output_tokens=1000,
    duration_ms=2000,
    created_at=None,
    model="claude-sonnet-5",
    requested_model=None,
    user_id=7,
    api_key_id=8,
    account_id=9,
):
    return {
        "id": row_id,
        "group_id": group_id,
        "group_name": group_name,
        "output_tokens": output_tokens,
        "duration_ms": duration_ms,
        "created_at": created_at or NOW - timedelta(minutes=2),
        "model": model,
        "requested_model": requested_model if requested_model is not None else model,
        "user_id": user_id,
        "api_key_id": api_key_id,
        "account_id": account_id,
    }


def cfg(**overrides):
    base = {
        "groups": ["CCMAX", "SIVP-CCMAX", "SVIP-CCMAX", "GPT Pro", "GPT Pool", "GPT Discount"],
        "tps_threshold": 250,
        "window_minutes": 5,
        "poll_interval_minutes": 5,
        "lookback_minutes": 60,
        "query_limit": 500,
        "alert": {"lark_webhook_url": "https://example.invalid/hook", "max_items": 30, "notify_when_clear": False},
    }
    base.update(overrides)
    return base


class FakeDB:
    """Emulates GROUPS_SQL and USAGE_SQL against in-memory rows."""

    def __init__(self, groups, rows):
        self.groups = groups
        self.rows = rows
        self.calls = []

    def query(self, sql, params):
        self.calls.append((sql, params))
        if "FROM groups" in sql:
            return [dict(g) for g in self.groups if g["name"] in params["names"]]
        out = []
        for r in self.rows:
            if r["group_id"] not in params["group_ids"]:
                continue
            if not (params["start"] <= r["created_at"] < params["end"]):
                continue
            if r["id"] <= params["after_id"]:
                continue
            tps = utps.output_tps(r["output_tokens"], r["duration_ms"])
            if tps is None or tps <= params["threshold"]:
                continue
            out.append(dict(r))
        return out[: params["limit"]]


class TpsMathTests(unittest.TestCase):
    def test_matches_documented_formula(self):
        self.assertEqual(utps.output_tps(1000, 4000), 250.0)
        self.assertAlmostEqual(utps.output_tps(50, 100), 500.0)

    def test_returns_none_without_tokens_or_duration(self):
        self.assertIsNone(utps.output_tps(0, 1000))
        self.assertIsNone(utps.output_tps(100, 0))
        self.assertIsNone(utps.output_tps(None, 1000))
        self.assertIsNone(utps.output_tps(100, None))
        self.assertIsNone(utps.output_tps(-5, 1000))

    def test_threshold_is_strictly_greater(self):
        # Exactly 250 tok/s must NOT alert; 250.25 must.
        self.assertFalse(utps.is_over_tps_threshold(1000, 4000, 250))
        self.assertTrue(utps.is_over_tps_threshold(1001, 4000, 250))
        self.assertFalse(utps.is_over_tps_threshold(0, 1000, 250))
        self.assertFalse(utps.is_over_tps_threshold(100, 0, 250))

    def test_select_alert_rows_reapplies_threshold(self):
        rows = [
            row(row_id=1, output_tokens=1000, duration_ms=4000),  # 250.0 -> out
            row(row_id=2, output_tokens=1001, duration_ms=4000),  # 250.25 -> in
            row(row_id=3, output_tokens=10, duration_ms=0),  # invalid -> out
        ]
        kept = utps.select_alert_rows(rows, 250)
        self.assertEqual([r["id"] for r in kept], [2])
        self.assertAlmostEqual(kept[0]["output_tps"], 250.25)


class GroupAndWindowTests(unittest.TestCase):
    def test_group_names_are_trimmed_deduped_and_order_preserved(self):
        got = utps.normalize_group_names([" CCMAX ", "", "GPT Pro", "CCMAX", None, "  "])
        self.assertEqual(got, ["CCMAX", "GPT Pro"])

    def test_window_without_state_uses_configured_window(self):
        start, end = utps.query_interval(NOW, 5, None, 60)
        self.assertEqual(end, NOW)
        self.assertEqual(start, NOW - timedelta(minutes=5))

    def test_window_resumes_from_last_run(self):
        start, end = utps.query_interval(NOW, 5, NOW - timedelta(minutes=8), 60)
        self.assertEqual(start, NOW - timedelta(minutes=8))

    def test_window_is_capped_by_lookback(self):
        start, _ = utps.query_interval(NOW, 5, NOW - timedelta(hours=10), 60)
        self.assertEqual(start, NOW - timedelta(minutes=60))

    def test_future_last_run_falls_back_to_window(self):
        start, _ = utps.query_interval(NOW, 5, NOW + timedelta(minutes=3), 60)
        self.assertEqual(start, NOW - timedelta(minutes=5))


class StateTests(unittest.TestCase):
    def test_next_state_advances_watermark_and_keeps_it_without_rows(self):
        prev = {"last_id": 10, "last_run_at": NOW - timedelta(minutes=5)}
        advanced = utps.next_state(prev, [row(row_id=12), row(row_id=11)], NOW)
        self.assertEqual(advanced["last_id"], 12)
        self.assertEqual(advanced["last_run_at"], NOW)
        kept = utps.next_state(advanced, [], NOW + timedelta(minutes=5))
        self.assertEqual(kept["last_id"], 12)

    def test_parse_state_tolerates_junk(self):
        self.assertEqual(utps.parse_state(None)["last_id"], 0)
        self.assertEqual(utps.parse_state("not a dict")["last_id"], 0)
        parsed = utps.parse_state({"last_id": "42", "last_run_at": NOW.isoformat()})
        self.assertEqual(parsed["last_id"], 42)
        self.assertEqual(parsed["last_run_at"], NOW)

    def test_state_file_roundtrip_and_corruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            missing = utps.load_state(path)
            self.assertEqual(missing["last_id"], 0)
            self.assertIsNone(missing["last_run_at"])

            utps.save_state(path, {"last_id": 99, "last_run_at": NOW})
            loaded = utps.load_state(path)
            self.assertEqual(loaded["last_id"], 99)
            self.assertEqual(loaded["last_run_at"], NOW)

            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(utps.load_state(path)["last_id"], 0)


class CheckOnceTests(unittest.TestCase):
    def test_alerts_only_rows_above_threshold_inside_window(self):
        groups = [
            {"id": 1, "name": "CCMAX"},
            {"id": 2, "name": "GPT Pro"},
            {"id": 3, "name": "GPT Pool"},
        ]
        db = FakeDB(groups, [
            row(row_id=5, group_id=1, output_tokens=1001, duration_ms=4000),  # 250.25 in
            row(row_id=6, group_id=2, output_tokens=1000, duration_ms=4000),  # exactly 250 out
        ])
        alerts, state = asyncio.run(utps.check_once(db, cfg(), utps.empty_state(), print, now=NOW))
        self.assertEqual([r["id"] for r in alerts], [5])
        self.assertEqual(alerts[0]["group_name"], "CCMAX")
        # Row 6 sits exactly on the threshold and is never fetched; the
        # watermark only needs to pass over the rows the query actually returned.
        self.assertEqual(state["last_id"], 5)

    def test_missing_groups_are_reported_not_fatal(self):
        messages = []
        db = FakeDB([{"id": 1, "name": "CCMAX"}], [row(row_id=1)])
        alerts, _ = asyncio.run(
            utps.check_once(db, cfg(), utps.empty_state(), messages.append, now=NOW)
        )
        self.assertEqual(len(alerts), 1)
        self.assertTrue(any("SIVP-CCMAX" in m for m in messages))

    def test_watermark_prevents_realerting_same_row(self):
        db = FakeDB([{"id": 1, "name": "CCMAX"}], [row(row_id=7)])
        first, state = asyncio.run(utps.check_once(db, cfg(), utps.empty_state(), print, now=NOW))
        self.assertEqual(len(first), 1)
        later = NOW + timedelta(minutes=5)
        second, _ = asyncio.run(utps.check_once(db, cfg(), state, print, now=later))
        self.assertEqual(second, [])

    def test_resume_after_downtime_uses_last_run_time(self):
        old_row = row(row_id=3, created_at=NOW - timedelta(minutes=8))
        db = FakeDB([{"id": 1, "name": "CCMAX"}], [old_row])
        fresh_alerts, _ = asyncio.run(utps.check_once(db, cfg(), utps.empty_state(), print, now=NOW))
        self.assertEqual(fresh_alerts, [])
        resumed = utps.parse_state({"last_id": 2, "last_run_at": (NOW - timedelta(minutes=9)).isoformat()})
        resumed_alerts, _ = asyncio.run(utps.check_once(db, cfg(), resumed, print, now=NOW))
        self.assertEqual([r["id"] for r in resumed_alerts], [3])


class LarkCardTests(unittest.TestCase):
    def test_card_lists_rows_sorted_by_tps(self):
        rows = [
            row(row_id=1, group_name="CCMAX", output_tokens=500, duration_ms=1000),   # 500
            row(row_id=2, group_name="GPT Pool", output_tokens=900, duration_ms=2000),  # 450
        ]
        alerts = utps.select_alert_rows(rows, 250)
        card = utps.build_lark_card(alerts, threshold=250, window_minutes=5, now_iso="2026-11-30T12:00:00Z")
        self.assertEqual(card["msg_type"], "interactive")
        self.assertEqual(card["card"]["header"]["template"], "red")
        self.assertIn("250", card["card"]["header"]["title"]["content"])
        blob = json.dumps(card, ensure_ascii=False)
        self.assertIn("CCMAX", blob)
        self.assertIn("GPT Pool", blob)
        self.assertIn("500.0", blob)
        self.assertLess(blob.index("500.0"), blob.index("450.0"))

    def test_card_truncates_and_notes_remaining(self):
        rows = [row(row_id=i, output_tokens=1000 + i, duration_ms=1000) for i in range(1, 4)]
        card = utps.build_lark_card(
            utps.select_alert_rows(rows, 250), threshold=250, window_minutes=5,
            now_iso="2026-11-30T12:00:00Z", per_group_max=2,
        )
        blob = json.dumps(card, ensure_ascii=False)
        self.assertIn("另有", blob)
        self.assertIn("1", blob)


class NotifyTests(unittest.TestCase):
    def test_notify_calls_poster_and_reports_result(self):
        sent = {}

        async def poster(url, payload, log):
            sent["url"] = url
            sent["payload"] = payload
            return True

        rows = utps.select_alert_rows([row(row_id=1)], 250)
        ok = asyncio.run(utps.notify(cfg(), rows, print, poster=poster))
        self.assertTrue(ok)
        self.assertEqual(sent["url"], "https://example.invalid/hook")
        self.assertEqual(sent["payload"]["msg_type"], "interactive")

    def test_notify_without_webhook_fails(self):
        rows = utps.select_alert_rows([row(row_id=1)], 250)
        ok = asyncio.run(utps.notify(cfg(alert={"lark_webhook_url": ""}), rows, print))
        self.assertFalse(ok)

    def test_run_cycle_advances_state_only_when_delivered(self):
        ok_rows = utps.select_alert_rows([row(row_id=3)], 250)

        async def good(url, payload, log):
            return True

        async def bad(url, payload, log):
            return False

        db = FakeDB([{"id": 1, "name": "CCMAX"}], [row(row_id=3)])
        rows, state, advance = asyncio.run(
            utps.run_cycle(db, cfg(), utps.empty_state(), print, poster=bad, now=NOW)
        )
        self.assertEqual(len(rows), 1)
        self.assertFalse(advance)
        self.assertEqual(state["last_id"], 3)

        db2 = FakeDB([{"id": 1, "name": "CCMAX"}], [dict(ok_rows[0])])
        _, _, advance2 = asyncio.run(
            utps.run_cycle(db2, cfg(), utps.empty_state(), print, poster=good, now=NOW)
        )
        self.assertTrue(advance2)


class SqlAndDefaultsTests(unittest.TestCase):
    def test_defaults_watch_the_requested_groups_every_five_minutes(self):
        for name in ("CCMAX", "SVIP-CCMAX", "GPT PRO", "GPT Pool", "GPT Discount"):
            self.assertIn(name, utps.DEFAULTS["groups"])
        self.assertEqual(utps.DEFAULTS["poll_interval_minutes"], 5)
        self.assertEqual(utps.DEFAULTS["window_minutes"], 5)
        self.assertEqual(utps.DEFAULTS["tps_threshold"], 250)

    def test_usage_sql_uses_the_documented_tps_formula(self):
        sql = utps.USAGE_SQL
        self.assertIn("output_tokens * 1000.0 / ul.duration_ms", sql)
        self.assertIn("> %(threshold)s", sql)
        self.assertIn("ul.id > %(after_id)s", sql)
        self.assertIn("ul.created_at >= %(start)s", sql)

    def test_example_config_loads(self):
        example = Path(__file__).with_name("usage_tps_alert.example.yaml")
        try:
            loaded = utps.load_config(example)
        except RuntimeError as exc:
            self.skipTest(f"PyYAML not installed: {exc}")
        self.assertEqual(loaded["tps_threshold"], 250.0)
        self.assertEqual(loaded["poll_interval_minutes"], 5)
        self.assertIn("CCMAX", loaded["groups"])
        self.assertTrue(loaded["alert"]["lark_webhook_url"].startswith("https://open.larksuite.com/"))


class ConfigTests(unittest.TestCase):
    def _write(self, tmp, body):
        path = Path(tmp) / "cfg.yaml"
        path.write_text(body, encoding="utf-8")
        return path

    def test_load_config_merges_defaults_and_expands_env(self):
        os.environ["TPS_TEST_DSN"] = "postgres://u:p@localhost/db"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = self._write(tmp, """
database:
  dsn: "${TPS_TEST_DSN}"
groups: ["CCMAX", " GPT Pro "]
""")
                try:
                    loaded = utps.load_config(path)
                except RuntimeError as exc:
                    self.skipTest(f"PyYAML not installed: {exc}")
                self.assertEqual(loaded["database"]["dsn"], "postgres://u:p@localhost/db")
                self.assertEqual(loaded["groups"], ["CCMAX", "GPT Pro"])
                self.assertEqual(loaded["window_minutes"], 5)
                self.assertEqual(loaded["tps_threshold"], 250)
        finally:
            os.environ.pop("TPS_TEST_DSN", None)

    def test_load_config_requires_dsn_and_sane_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            try:
                utps.load_config(self._write(tmp, "groups: [CCMAX]\n"))
            except RuntimeError as exc:
                self.skipTest(f"PyYAML not installed: {exc}")
            except ValueError:
                pass
            else:
                self.fail("missing dsn should raise ValueError")
            with self.assertRaises(ValueError):
                utps.load_config(self._write(tmp, "database: {dsn: x}\nwindow_minutes: 0\n"))
            with self.assertRaises(ValueError):
                utps.load_config(self._write(tmp, "database: {dsn: x}\ntps_threshold: 0\n"))


if __name__ == "__main__":
    unittest.main()