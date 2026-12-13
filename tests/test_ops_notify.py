"""Unit tests for ops/guard, ops/health_check, ops/check_doc_sync, notify/kook (T5).

No real subprocess is spawned, no network request is made, and no repository
file is written. Filesystem effects are confined to TemporaryDirectory.
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import config
from core import trading_calendar as cal
from core.ledger import ACCOUNT_MAIN, Ledger
from core.matcher import MatchResult, OrderRequest
from notify import delivery, kook
from ops import check_doc_sync as doc_sync
from ops import guard, health_check


class TestGuardCounter(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state" / "guard.json"

    def test_same_day_increments_and_cross_day_resets(self) -> None:
        self.assertEqual(guard.bump_counter(self.path, "20261201"), 1)
        self.assertEqual(guard.bump_counter(self.path, "20261201"), 2)
        self.assertEqual(guard.bump_counter(self.path, "20261202"), 1)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"date": "20261202", "n": 1})
        self.assertFalse(self.path.with_suffix(".tmp").exists())

    def test_corrupt_state_starts_fresh(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(guard.bump_counter(self.path, "20261201"), 1)

    def test_write_failure_does_not_raise(self) -> None:
        with mock.patch.object(Path, "write_text", side_effect=OSError("read-only")):
            self.assertEqual(guard.bump_counter(self.path, "20261201"), 1)


class TestGuardOnce(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "guard.json"

    def _run(self, **kwargs) -> tuple[dict, mock.Mock]:
        notify = mock.Mock()
        base = dict(
            pattern="run_bot.py",
            cmd="python3 run_bot.py",
            state_path=self.state,
            notify=notify,
        )
        base.update(kwargs)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = guard.guard_once(**base)
        return res, notify

    def test_alive_is_silent(self) -> None:
        with mock.patch.object(guard, "alive", return_value=True), mock.patch.object(guard, "spawn") as spawn:
            res, notify = self._run(state_path=self.state)
        self.assertEqual(res["status"], "alive")
        self.assertFalse(res["spawned"])
        self.assertFalse(res["alerted"])
        spawn.assert_not_called()
        notify.assert_not_called()

    def test_down_process_is_spawned_and_notified(self) -> None:
        with mock.patch.object(guard, "alive", return_value=False), mock.patch.object(guard, "spawn", return_value=True) as spawn:
            res, notify = self._run(state_path=self.state)
        self.assertEqual(res["status"], "spawned")
        self.assertEqual(res["count"], 1)
        self.assertTrue(res["spawned"])
        self.assertTrue(res["alerted"])
        spawn.assert_called_once()
        notify.assert_called_once()
        self.assertIn("自动拉起", notify.call_args.args[0])

    def test_failed_spawn_still_notifies(self) -> None:
        with mock.patch.object(guard, "alive", return_value=False), mock.patch.object(guard, "spawn", return_value=False):
            res, notify = self._run(state_path=self.state)
        self.assertEqual(res["status"], "failed")
        self.assertFalse(res["spawned"])
        self.assertTrue(res["alerted"])
        self.assertIn("拉起失败", notify.call_args.args[0])

    def test_over_daily_cap_logs_without_notifying(self) -> None:
        today = guard.time.strftime("%Y%m%d")
        self.state.write_text(json.dumps({"date": today, "n": 1}), encoding="utf-8")
        with mock.patch.object(guard, "alive", return_value=False), mock.patch.object(guard, "spawn", return_value=True) as spawn:
            res, notify = self._run(state_path=self.state, daily_cap=1)
        self.assertEqual(res["count"], 2)
        self.assertFalse(res["alerted"])
        notify.assert_not_called()
        spawn.assert_called_once()

    def test_dry_run_does_not_spawn_or_notify(self) -> None:
        with mock.patch.object(guard, "alive", return_value=False), mock.patch.object(guard, "spawn") as spawn:
            res, notify = self._run(state_path=self.state, dry_run=True)
        spawn.assert_not_called()
        notify.assert_not_called()
        self.assertFalse(self.state.exists())  # counter not bumped
        self.assertFalse(res["spawned"])
        self.assertEqual(res["status"], "spawned")

    def test_notify_exception_does_not_break_guard(self) -> None:
        notify = mock.Mock(side_effect=RuntimeError("kook down"))
        with mock.patch.object(guard, "alive", return_value=False), mock.patch.object(guard, "spawn", return_value=True):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                res = guard.guard_once(
                    pattern="x.py", cmd="true", state_path=self.state, notify=notify
                )
        self.assertEqual(res["status"], "spawned")
        self.assertFalse(res["alerted"])
        self.assertIn("告警推送失败", out.getvalue())


class TestHealthCheck(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "paper.db"

    @staticmethod
    def _item(key: str, level: str) -> dict:
        return {"key": key, "title": key, "level": level, "lines": []}

    def test_offline_json_structure_and_exit_code(self) -> None:
        patchers = [
            mock.patch.object(health_check, "check_disk", return_value=self._item("disk", "ok")),
            mock.patch.object(health_check, "check_db", return_value=self._item("db", "ok")),
            mock.patch.object(health_check, "check_reconcile", return_value=self._item("reconcile", "ok")),
            mock.patch.object(health_check, "check_calendar", return_value=self._item("calendar", "ok")),
            mock.patch.object(health_check, "check_processes", return_value=self._item("process", "ok")),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = health_check.main(["--json"])
        self.assertEqual(code, 0)
        rep = json.loads(out.getvalue())
        self.assertEqual(rep["level"], "ok")
        self.assertTrue(rep["ok"])
        self.assertEqual([i["key"] for i in rep["items"]], ["disk", "db", "reconcile", "calendar", "process"])

    def test_missing_db_is_warn(self) -> None:
        rep = health_check.check_db(self.root / "missing.db")
        self.assertEqual(rep["level"], "warn")

    def test_tampered_book_is_fail(self) -> None:
        ledger = Ledger(self.db, initial_cash=100_000.0)
        match = MatchResult(
            ok=True, reason="ok", code="600000", name="示例", side="BUY",
            asset_type="stock", t_plus_0=False, fill_price=10.0,
            shares=1000, amount=10_000.0, fee=5.0, tax=0.0,
        )
        ledger.apply_trade(ACCOUNT_MAIN, match, OrderRequest("600000", "BUY", 1000), "2026-11-25")
        self.assertEqual(health_check.check_reconcile(self.db, account=ACCOUNT_MAIN)["level"], "ok")

        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute("UPDATE accounts SET cash=cash+100 WHERE account_id=?", (ACCOUNT_MAIN,))
            conn.commit()
        finally:
            conn.close()
        rep = health_check.check_reconcile(self.db, account=ACCOUNT_MAIN)
        self.assertEqual(rep["level"], "fail")
        self.assertIn("账户 main", rep["lines"][0])

    def test_stale_static_calendar_is_fail(self) -> None:
        ov = self.root / "cn_holidays.json"
        with mock.patch.object(cal, "today8", return_value="20300101"), mock.patch.object(cal, "override_path", return_value=ov):
            rep = health_check.check_calendar()
        self.assertEqual(rep["level"], "fail")
        self.assertTrue(any("静态表未覆盖今年" in line for line in rep["lines"]))

    def test_current_calendar_is_ok(self) -> None:
        # 06-15 距 2026 年底远超 30 天，属于正常年内，不应触发跨年预警。
        with mock.patch.object(cal, "today8", return_value="20260615"), mock.patch.object(cal, "override_path", return_value=self.root / "cn_holidays.json"):
            rep = health_check.check_calendar()
        self.assertEqual(rep["level"], "ok")

    def test_cross_year_window_is_warn(self) -> None:
        # 静态表覆盖到 max_year；该年 12-05 距年底仅 26 天，应提前 warn 而非等元旦 fail。
        max_year = max(int(y) for y in cal._HOLIDAY_RANGES)
        with mock.patch.object(cal, "today8", return_value=f"{max_year}1205"), mock.patch.object(cal, "override_path", return_value=self.root / "cn_holidays.json"):
            rep = health_check.check_calendar()
        self.assertEqual(rep["level"], "warn")
        self.assertTrue(any("仅剩" in line for line in rep["lines"]))
        self.assertTrue(any("cn_holidays.json" in line for line in rep["lines"]))

    def test_cross_year_window_boundary(self) -> None:
        # 「不足 30 天」严格小于：末年 12-01 距年底正好 30 天仍 ok，12-02 剩 29 天转 warn。
        max_year = max(int(y) for y in cal._HOLIDAY_RANGES)
        ov = self.root / "cn_holidays.json"
        with mock.patch.object(cal, "today8", return_value=f"{max_year}1201"), mock.patch.object(cal, "override_path", return_value=ov):
            self.assertEqual(health_check.check_calendar()["level"], "ok")
        with mock.patch.object(cal, "today8", return_value=f"{max_year}1202"), mock.patch.object(cal, "override_path", return_value=ov):
            self.assertEqual(health_check.check_calendar()["level"], "warn")


class TestCheckDocSync(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for rel in ("core/a.py", "core/b.py", "data/c.py", "tdx/d.py", "ops/e.py", "tests/f.py"):
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# stub\n", encoding="utf-8")

    def _write_readme(self, declared: list[str]) -> None:
        body = "\n".join(f"- `{p}` — 说明" for p in declared)
        (self.root / "README.md").write_text(
            f"# Test\n\n{doc_sync.BEGIN}\n{body}\n{doc_sync.END}\n\nfooter\n",
            encoding="utf-8",
        )

    def test_detects_missing_and_unlisted(self) -> None:
        self._write_readme(["core/a.py", "core/missing.py"])
        rep = doc_sync.check(self.root)
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["missing"], ["core/missing.py"])
        self.assertEqual(rep["unlisted"], ["core/b.py", "data/c.py", "tdx/d.py"])
        self.assertNotIn("ops/e.py", rep["unlisted"])
        self.assertNotIn("tests/f.py", rep["unlisted"])

    def test_clean_repo_is_ok(self) -> None:
        self._write_readme(["core/a.py", "core/b.py", "data/c.py", "tdx/d.py"])
        rep = doc_sync.check(self.root)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["declared"], ["core/a.py", "core/b.py", "data/c.py", "tdx/d.py"])

    def test_missing_markers_and_rewrite(self) -> None:
        (self.root / "README.md").write_text("# no markers\n", encoding="utf-8")
        self.assertEqual(doc_sync.parse_readme(self.root / "README.md"), [])
        self.assertFalse(doc_sync.check(self.root)["ok"])

        self._write_readme(["core/a.py"])
        new_text = doc_sync.rewrite_block(self.root)
        self.assertIn("core/b.py", new_text)
        self.assertNotIn("core/missing.py", new_text)
        self.assertIn("footer", new_text)  # outside the block is preserved

    def test_collect_files_skips_tests_and_cache(self) -> None:
        cache = self.root / "core" / "__pycache__"
        cache.mkdir()
        (cache / "x.py").write_text("# stub\n", encoding="utf-8")
        collected = doc_sync.collect_files(self.root)
        self.assertIn("core/a.py", collected)
        self.assertNotIn("tests/f.py", collected)
        self.assertNotIn("core/__pycache__/x.py", collected)


class TestKookSafety(unittest.TestCase):
    def setUp(self) -> None:
        # Any accidental network access fails loudly.
        patcher = mock.patch.object(
            kook.urllib.request, "urlopen", side_effect=AssertionError("network must not be used")
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_dry_run_text_card_image_do_not_send(self) -> None:
        text = kook.send_text("hello", dry_run=True)
        self.assertEqual(text, {"ok": True, "dry_run": True, "preview": "hello"})
        card = kook.build_card(title="t", fields=[("k", "v")])
        card_res = kook.send_card(card, dry_run=True)
        self.assertTrue(card_res["ok"])
        self.assertTrue(card_res["dry_run"])
        image = kook.send_image("/tmp/x.png", dry_run=True)
        self.assertEqual(image, {"ok": True, "dry_run": True, "preview": "/tmp/x.png"})
        self.assertEqual(kook.send_markdown("hi", dry_run=True), {"ok": True, "dry_run": True, "preview": "hi"})

    def test_missing_credentials_return_structured_error(self) -> None:
        for res in (
            kook.send_text("hello", dry_run=False, token="", channel_id=""),
            kook.send_card([], dry_run=False, token="", channel_id=""),
            kook.verify_channel(token="", channel_id=""),
            kook.get_bot_info(token=""),
        ):
            self.assertFalse(res["ok"])
            self.assertIn("未配置", res.get("error", ""))

    def test_default_config_dry_run_is_respected(self) -> None:
        with mock.patch.object(config, "PAPER_DRY_RUN", True):
            res = kook.send_text("hello")
        self.assertTrue(res.get("dry_run"))

    def test_build_card_structure(self) -> None:
        card = kook.build_card(title="告警", text="正文", fields=[("账户", "main")])
        self.assertEqual(card[0]["theme"], kook.DEFAULT_THEME)
        self.assertEqual(card[0]["modules"][0]["text"]["content"], "**告警**")
        self.assertEqual(card[0]["modules"][2]["text"]["content"], "**账户**\nmain")


class TestReliableSender(unittest.TestCase):
    """S3：退避重试 + 有界 pending 补发队列（零睡眠、零网络）。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state" / "pending.json"
        self.sleeps: list[float] = []
        self.sleep = lambda sec: self.sleeps.append(sec)
        self.today = "20261206"

    def _sender(self, send_fn, **kwargs) -> delivery.ReliableSender:
        kwargs.setdefault("sleep_fn", self.sleep)
        kwargs.setdefault("date_fn", lambda: self.today)
        return delivery.ReliableSender(send_fn, self.path, **kwargs)

    def _state(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_first_send_success_does_not_sleep(self) -> None:
        send = mock.Mock(return_value={"ok": True})
        r = self._sender(send).send("hello")
        self.assertTrue(r["ok"])
        self.assertEqual(r["attempts"], 1)
        self.assertEqual(self.sleeps, [])
        send.assert_called_once_with("hello")
        self.assertFalse(self.path.exists(), "成功且无待补发时不该写状态文件")

    def test_second_attempt_success_sleeps_one_backoff(self) -> None:
        send = mock.Mock(side_effect=[{"ok": False}, {"ok": True}])
        r = self._sender(send).send("hello")
        self.assertTrue(r["ok"])
        self.assertEqual(r["attempts"], 2)
        self.assertEqual(self.sleeps, [1.0])
        self.assertFalse(self.path.exists())

    def test_exhausted_retries_enqueue_message(self) -> None:
        send = mock.Mock(return_value={"ok": False})
        s = self._sender(send, backoffs=(0.0, 0.0))
        r = s.send("failed-text")
        self.assertFalse(r["ok"])
        self.assertTrue(r["queued"])
        self.assertEqual(r["attempts"], 3)
        self.assertEqual(send.call_count, 3)
        state = self._state()
        self.assertEqual(state["date"], "20261206")
        self.assertEqual(state["pending"], ["failed-text"])

    def test_queue_cap_evicts_oldest_and_records_count(self) -> None:
        send = mock.Mock(return_value={"ok": False})
        s = self._sender(send, backoffs=(), max_pending=2)
        for i in range(3):
            r = s.send(f"m{i}")
        self.assertEqual(r["evicted"], 1)
        state = self._state()
        self.assertEqual(state["pending"], ["m1", "m2"])
        self.assertEqual(state["dropped"], 1)

    def test_flush_pending_after_recovery_clears_queue(self) -> None:
        send = mock.Mock(return_value={"ok": False})
        s = self._sender(send, backoffs=())
        s.send("old")
        send.reset_mock()
        send.return_value = {"ok": True}
        rep = s.flush_pending()
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["delivered"], 1)
        self.assertEqual(rep["remaining"], 0)
        send.assert_called_once_with("old")
        self.assertEqual(self._state()["pending"], [])

    def test_send_flushes_pending_before_new_message(self) -> None:
        send = mock.Mock(return_value={"ok": False})
        s = self._sender(send, backoffs=())
        s.send("old")
        send.reset_mock()
        send.return_value = {"ok": True}
        r = s.send("new")
        self.assertTrue(r["ok"])
        self.assertEqual([call.args[0] for call in send.call_args_list], ["old", "new"])
        self.assertEqual(self._state()["pending"], [])

    def test_cross_day_clears_stale_pending(self) -> None:
        send = mock.Mock(return_value={"ok": False})
        s = self._sender(send, backoffs=())
        s.send("yesterday")
        self.today = "20261207"
        send.reset_mock()
        send.return_value = {"ok": True}
        rep = s.flush_pending()
        self.assertEqual(rep["delivered"], 0)
        self.assertEqual(rep["remaining"], 0)
        send.assert_not_called(), "隔日不该补发昨日交易卡"
        state = self._state()
        self.assertEqual(state["date"], "20261207")
        self.assertEqual(state["pending"], [])

    def test_send_exception_is_failure_and_enqueues(self) -> None:
        send = mock.Mock(side_effect=RuntimeError("network down"))
        s = self._sender(send, backoffs=())
        r = s.send("x")
        self.assertFalse(r["ok"])
        self.assertTrue(r["queued"])
        self.assertEqual(self._state()["pending"], ["x"])

    def test_corrupt_state_degrades_to_empty_queue(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{broken", encoding="utf-8")
        send = mock.Mock(return_value={"ok": True})
        rep = self._sender(send, backoffs=()).flush_pending()
        self.assertEqual(rep["delivered"], 0)
        self.assertEqual(rep["remaining"], 0)


class TestHealthHardening(unittest.TestCase):
    """S6：三项通用硬检（注入路径 / fetch_fn，不碰 runtime/、不联网）。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_disk_write_ok_and_fails_on_blocker(self) -> None:
        rep = health_check.check_disk_write(self.root)
        self.assertEqual(rep["level"], "ok")
        self.assertEqual(list(self.root.glob(".health-probe.*")), [])
        blocker = self.root / "blocker"
        blocker.write_text("x", encoding="utf-8")
        self.assertEqual(health_check.check_disk_write(blocker)["level"], "fail")

    def test_db_integrity_ok_missing_and_corrupt(self) -> None:
        good = self.root / "good.db"
        conn = sqlite3.connect(str(good))
        conn.close()
        self.assertEqual(health_check.check_db_integrity(good)["level"], "ok")
        self.assertEqual(
            health_check.check_db_integrity(self.root / "missing.db")["level"], "warn"
        )
        bad = self.root / "bad.db"
        bad.write_bytes(b"not a sqlite database")
        self.assertEqual(health_check.check_db_integrity(bad)["level"], "fail")

    def test_clock_drift_ok_and_warn(self) -> None:
        rep_ok = health_check.check_clock_drift(
            fetch_fn=lambda: datetime.now(timezone.utc)
        )
        self.assertEqual(rep_ok["level"], "ok")
        rep_warn = health_check.check_clock_drift(
            fetch_fn=lambda: datetime.now(timezone.utc) + timedelta(minutes=5)
        )
        self.assertEqual(rep_warn["level"], "warn")

    def test_clock_drift_fetch_failure_is_warn(self) -> None:
        def boom():
            raise RuntimeError("offline")

        rep = health_check.check_clock_drift(fetch_fn=boom)
        self.assertEqual(rep["level"], "warn")

    @staticmethod
    def _stub(key: str) -> dict:
        return TestHealthCheck._item(key, "ok")

    def test_hardening_opt_in_and_clock_online_only(self) -> None:
        clock = mock.Mock(return_value=self._stub("clock"))
        patchers = [
            mock.patch.object(health_check, "check_disk_write", return_value=self._stub("disk_write")),
            mock.patch.object(health_check, "check_db_integrity", return_value=self._stub("db_integrity")),
            mock.patch.object(health_check, "check_clock_drift", clock),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

        rep = health_check.run_health_check(hardening=True, online=False)
        keys = [i["key"] for i in rep["items"]]
        self.assertIn("disk_write", keys)
        self.assertIn("db_integrity", keys)
        self.assertNotIn("clock", keys)
        clock.assert_not_called()

        rep_online = health_check.run_health_check(hardening=True, online=True)
        self.assertIn("clock", [i["key"] for i in rep_online["items"]])
        clock.assert_called_once()

    def test_default_run_is_byte_for_byte_unchanged(self) -> None:
        rep = health_check.run_health_check(db=self.root / "missing.db")
        self.assertEqual(
            [i["key"] for i in rep["items"]],
            ["disk", "db", "reconcile", "calendar", "process"],
        )


if __name__ == "__main__":
    unittest.main()
