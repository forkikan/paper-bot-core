"""ops/watchdog.py 单元测试（纯离线、确定性）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from ops.watchdog import (
    DEFAULT_M15_SLOTS,
    check_progress,
    is_lock_held,
    last_expected_slot,
    main as watchdog_main,
    ping_heartbeat,
    run_watchdog,
)

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


class _FakeResp:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args) -> None:
        return None


class TestWatchdog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "runner_state.json"
        self.mark = self.root / "watchdog.date"
        self.lock = self.root / "runner.lock"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_state(self, payload: dict) -> None:
        self.state.write_text(json.dumps(payload), encoding="utf-8")

    # ------------------------------------------------------------ 刻度计算

    def test_last_expected_slot(self) -> None:
        self.assertIsNone(last_expected_slot("0930", DEFAULT_M15_SLOTS))
        self.assertEqual(last_expected_slot("0945", DEFAULT_M15_SLOTS), "0945")
        self.assertEqual(last_expected_slot("1022", DEFAULT_M15_SLOTS), "1015")
        self.assertEqual(last_expected_slot("1510", DEFAULT_M15_SLOTS), "1500")

    # ------------------------------------------------------------ 进度判定

    def test_skip_before_first_slot(self) -> None:
        res = check_progress(self.state, today="20260506", expected_slot=None)
        self.assertEqual(res.verdict, "skip")
        self.assertEqual(res.reason, "before_first_slot")

    def test_missing_and_corrupt_state(self) -> None:
        res = check_progress(self.state, today="20260506", expected_slot="1030")
        self.assertEqual(res.verdict, "alert")
        self.assertEqual(res.reason, "missing_state")

        self.state.write_text("{broken json", encoding="utf-8")
        res2 = check_progress(self.state, today="20260506", expected_slot="1030")
        self.assertEqual(res2.verdict, "alert")
        self.assertEqual(res2.reason, "missing_state")

    def test_stale_date_and_empty_slot(self) -> None:
        self._write_state({"date": "20260505", "last_cutoff": "1500"})
        res = check_progress(self.state, today="20260506", expected_slot="1030")
        self.assertEqual(res.verdict, "alert")
        self.assertEqual(res.reason, "stale_date")

        self._write_state({"date": "20260506", "last_cutoff": ""})
        res2 = check_progress(self.state, today="20260506", expected_slot="1030")
        self.assertEqual(res2.verdict, "alert")
        self.assertEqual(res2.reason, "empty_progress")

    def test_unknown_slot(self) -> None:
        self._write_state({"date": "20260506", "last_cutoff": "9999"})
        res = check_progress(self.state, today="20260506", expected_slot="1030")
        self.assertEqual(res.verdict, "alert")
        self.assertEqual(res.reason, "unknown_slot")

    def test_lag_boundary(self) -> None:
        self._write_state({"date": "20260506", "last_cutoff": "1015"})
        ok0 = check_progress(self.state, today="20260506", expected_slot="1015", max_lag=1)
        self.assertEqual(ok0.verdict, "ok")
        self.assertEqual(ok0.lag, 0)

        ok1 = check_progress(self.state, today="20260506", expected_slot="1030", max_lag=1)
        self.assertEqual(ok1.verdict, "ok")
        self.assertEqual(ok1.lag, 1)

        alert2 = check_progress(self.state, today="20260506", expected_slot="1045", max_lag=1)
        self.assertEqual(alert2.verdict, "alert")
        self.assertEqual(alert2.reason, "lag_exceeded")
        self.assertEqual(alert2.lag, 2)

        with self.assertRaises(ValueError):
            check_progress(self.state, today="20260506", expected_slot="1030", max_lag=-1)

    def test_in_flight_lock_skips_and_missing_lock_not_created(self) -> None:
        self.assertFalse(is_lock_held(self.lock))
        self.assertFalse(self.lock.exists())

        if fcntl is None:
            self.skipTest("fcntl unavailable")
        self.lock.write_text("", encoding="utf-8")
        fd = os.open(str(self.lock), os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(is_lock_held(self.lock))
            res = check_progress(
                self.state, today="20260506", expected_slot="1045", lock_path=self.lock
            )
            self.assertEqual(res.verdict, "skip")
            self.assertEqual(res.reason, "in_flight")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertFalse(is_lock_held(self.lock))

    # ------------------------------------------------------------ 去重与回调

    def test_run_watchdog_dedup_and_dry_run(self) -> None:
        self._write_state({"date": "20260506", "last_cutoff": "1000"})
        seen: list[str] = []

        # dry_run 不推送、不写标记
        res_dry, alerted_dry = run_watchdog(
            self.state,
            today="20260506",
            expected_slot="1045",
            mark_path=self.mark,
            alert_fn=lambda r: seen.append(r.reason),
            dry_run=True,
        )
        self.assertEqual(res_dry.verdict, "alert")
        self.assertFalse(alerted_dry)
        self.assertFalse(self.mark.exists())
        self.assertEqual(seen, [])

        # 首次正式命中：推送并写标记
        res1, alerted1 = run_watchdog(
            self.state,
            today="20260506",
            expected_slot="1045",
            mark_path=self.mark,
            alert_fn=lambda r: seen.append(r.reason),
        )
        self.assertEqual(res1.verdict, "alert")
        self.assertTrue(alerted1)
        self.assertEqual(seen, ["lag_exceeded"])

        # 同日重复命中：仍返回 alert，但不再推送
        res2, alerted2 = run_watchdog(
            self.state,
            today="20260506",
            expected_slot="1100",
            mark_path=self.mark,
            alert_fn=lambda r: seen.append(r.reason),
        )
        self.assertEqual(res2.verdict, "alert")
        self.assertFalse(alerted2)
        self.assertEqual(len(seen), 1)

        # 次日可重新推送
        self._write_state({"date": "20260507", "last_cutoff": "1000"})
        res3, alerted3 = run_watchdog(
            self.state,
            today="20260507",
            expected_slot="1045",
            mark_path=self.mark,
            alert_fn=lambda r: seen.append(r.reason),
        )
        self.assertEqual(res3.verdict, "alert")
        self.assertTrue(alerted3)
        self.assertEqual(len(seen), 2)

    def test_alert_fn_failure_does_not_mask_verdict(self) -> None:
        self._write_state({"date": "20260506", "last_cutoff": "1000"})
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            res, alerted = run_watchdog(
                self.state,
                today="20260506",
                expected_slot="1045",
                alert_fn=lambda _: (_ for _ in ()).throw(RuntimeError("webhook down")),
            )
        self.assertEqual(res.verdict, "alert")
        self.assertFalse(alerted)
        self.assertIn("alert_fn failed", stderr.getvalue())

    # ------------------------------------------------------------ 外部心跳

    def test_ping_heartbeat_variants_and_errors(self) -> None:
        called: list[str] = []

        def fake_open(req, timeout=5.0):
            called.append(req.full_url)
            return _FakeResp(200)

        self.assertFalse(ping_heartbeat("", opener=fake_open))
        self.assertFalse(ping_heartbeat(None, opener=fake_open))
        self.assertEqual(called, [])

        base = "https://hc.example.invalid/ping/abc/"
        self.assertTrue(ping_heartbeat(base, kind="start", opener=fake_open))
        self.assertTrue(ping_heartbeat(base, kind="ok", opener=fake_open))
        self.assertTrue(ping_heartbeat(base, kind="fail", opener=fake_open))
        self.assertEqual(
            called,
            [
                "https://hc.example.invalid/ping/abc/start",
                "https://hc.example.invalid/ping/abc",
                "https://hc.example.invalid/ping/abc/fail",
            ],
        )

        with self.assertRaises(ValueError):
            ping_heartbeat(base, kind="unknown", opener=fake_open)

        self.assertFalse(
            ping_heartbeat(base, opener=lambda req, timeout=5.0: _FakeResp(503))
        )
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ok = ping_heartbeat(
                base,
                opener=lambda req, timeout=5.0: (_ for _ in ()).throw(TimeoutError("timed out")),
            )
        self.assertFalse(ok)
        self.assertIn("TimeoutError", stderr.getvalue())

    # ------------------------------------------------------------ CLI

    def test_cli_json_and_exit_codes(self) -> None:
        self._write_state({"date": "20260506", "last_cutoff": "1015"})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_ok = watchdog_main([
                "--state", str(self.state),
                "--today", "20260506",
                "--hhmm", "1030",
                "--json",
                "--dry-run",
            ])
        self.assertEqual(rc_ok, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["verdict"], "ok")
        self.assertEqual(data["lag"], 1)

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc_alert = watchdog_main([
                "--state", str(self.state),
                "--today", "20260506",
                "--hhmm", "1045",
                "--json",
                "--dry-run",
            ])
        self.assertEqual(rc_alert, 1)
        data2 = json.loads(buf2.getvalue())
        self.assertEqual(data2["verdict"], "alert")
        self.assertEqual(data2["reason"], "lag_exceeded")


if __name__ == "__main__":
    unittest.main()
