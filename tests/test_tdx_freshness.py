"""tdx.freshness 双锚点日线新鲜度守卫单元测试。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tdx.freshness import (
    EXIT_FRESH,
    EXIT_STALE,
    check_freshness,
    expected_trade_date,
)
from tdx.protocol import Bar
from tdx.store import day_path, write_day_file


def _write_anchor(vipdoc: Path, market: int, code: str, date_str: str) -> Path:
    path = day_path(code, vipdoc_dir=vipdoc, market=market)
    write_day_file(
        path,
        [Bar(date=date_str, open=3000.0, high=3050.0, low=2980.0, close=3020.0, volume=1000.0, amount=1e8)],
    )
    return path


class TestExpectedTradeDate(unittest.TestCase):
    def test_trading_day_after_cutoff_expects_today(self) -> None:
        # 2026-12-15 周二 15:30 北京时间 → 期望今日 2026-12-15
        dt = datetime(2026, 12, 15, 15, 30, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(expected_trade_date(dt), "2026-12-15")

    def test_trading_day_before_cutoff_expects_previous_trading_day(self) -> None:
        # 2026-12-15 周二 15:29 北京时间 → 期望昨日 2026-12-14
        dt = datetime(2026, 12, 15, 15, 29, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(expected_trade_date(dt), "2026-12-14")

    def test_utc_timestamp_converts_to_shanghai_correctly(self) -> None:
        # 2026-12-15 07:35 UTC == 2026-12-15 15:35 CST → 期望今日
        dt_utc = datetime(2026, 12, 15, 7, 35, tzinfo=timezone.utc)
        self.assertEqual(expected_trade_date(dt_utc), "2026-12-15")
        # 2026-12-15 07:20 UTC == 2026-12-15 15:20 CST → 期望昨日
        dt_utc_early = datetime(2026, 12, 15, 7, 20, tzinfo=timezone.utc)
        self.assertEqual(expected_trade_date(dt_utc_early), "2026-12-14")

    def test_weekend_rolls_back_to_friday(self) -> None:
        # 2026-12-13 周日 18:00 CST → 期望周五 2026-12-11
        dt = datetime(2026, 12, 13, 18, 0, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(expected_trade_date(dt), "2026-12-11")

    def test_statutory_holiday_rolls_back_across_holiday(self) -> None:
        # 2026-10-05 国庆休市 → 回退到 2026-09-30（周三）
        dt = datetime(2026, 10, 5, 20, 0, tzinfo=timezone(timedelta(hours=8)))
        self.assertEqual(expected_trade_date(dt), "2026-09-30")

    def test_invalid_cutoff_raises(self) -> None:
        with self.assertRaises(ValueError):
            expected_trade_date(cutoff_hhmm="2599")


class TestCheckFreshness(unittest.TestCase):
    def test_both_anchors_up_to_date_is_fresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vipdoc = Path(td)
            _write_anchor(vipdoc, 1, "000001", "2026-12-15")
            _write_anchor(vipdoc, 0, "399001", "2026-12-15")
            dt = datetime(2026, 12, 15, 16, 38, tzinfo=timezone(timedelta(hours=8)))
            rep = check_freshness(vipdoc, now=dt)
            self.assertTrue(rep.ok)
            self.assertEqual(rep.status, "FRESH")
            self.assertEqual(rep.exit_code, EXIT_FRESH)
            self.assertEqual(rep.stale_anchors, [])
            self.assertIn("TDX FRESH", rep.badge())

    def test_post_close_yesterday_bar_is_stale_not_up_to_date(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vipdoc = Path(td)
            _write_anchor(vipdoc, 1, "000001", "2026-12-14")
            _write_anchor(vipdoc, 0, "399001", "2026-12-14")
            dt = datetime(2026, 12, 15, 16, 38, tzinfo=timezone(timedelta(hours=8)))
            rep = check_freshness(vipdoc, now=dt)
            self.assertFalse(rep.ok)
            self.assertEqual(rep.status, "STALE")
            self.assertEqual(rep.exit_code, EXIT_STALE)
            self.assertEqual(len(rep.stale_anchors), 2)
            self.assertIn("expected=2026-12-15", rep.stale_anchors[0].reason)

    def test_sh_sz_half_sync_is_partial_stale(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vipdoc = Path(td)
            _write_anchor(vipdoc, 1, "000001", "2026-12-15")
            _write_anchor(vipdoc, 0, "399001", "2026-12-14")
            dt = datetime(2026, 12, 15, 16, 38, tzinfo=timezone(timedelta(hours=8)))
            rep = check_freshness(vipdoc, now=dt)
            self.assertFalse(rep.ok)
            self.assertEqual(rep.status, "PARTIAL_STALE")
            self.assertEqual(rep.exit_code, EXIT_STALE)
            self.assertEqual([a.symbol for a in rep.stale_anchors], ["sz399001"])

    def test_missing_files_reports_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dt = datetime(2026, 12, 15, 16, 38, tzinfo=timezone(timedelta(hours=8)))
            rep = check_freshness(Path(td), now=dt)
            self.assertFalse(rep.ok)
            self.assertEqual(rep.status, "MISSING")
            self.assertEqual(rep.exit_code, EXIT_STALE)

    def test_cli_json_and_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [sys.executable, "-m", "tdx.freshness", "--dir", td, "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, EXIT_STALE)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["status"], "MISSING")
            self.assertEqual(len(payload["anchors"]), 2)


if __name__ == "__main__":
    unittest.main()
