"""End-to-end checks for the .day → qfq → backtest demo (T11).

All files live in a temp directory; no network and no real runtime/ database.
Pins down the binary round-trip, the 10-for-10 forward-adjustment ratio, input
immutability, and the observable difference between adjusted / unadjusted
backtests (both of which must still reconcile).
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from examples import run_qfq_demo as demo
from ops.reconcile import reconcile
from tdx.adjust import qfq_bars
from tdx.protocol import XdxrEvent
from tdx.store import read_day_file, write_day_file


class TestQfqDemo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dates = demo.trading_days(__import__("datetime").date(2025, 1, 2), 70)
        self.raw = demo.synth_split_bars(self.dates)
        self.ex_date = self.dates[demo.EX_INDEX]
        self.event = XdxrEvent(self.ex_date, 1, songzhuangu=10.0)

    def test_synth_bars_have_ten_for_ten_gap(self) -> None:
        before = self.raw[demo.EX_INDEX - 1].close
        after = self.raw[demo.EX_INDEX].close
        self.assertLess(after / before - 1.0, -0.45)
        self.assertGreater(before, 19.0)
        self.assertLess(after, 11.0)

    def test_synth_bars_rejects_bad_ex_index(self) -> None:
        with self.assertRaises(ValueError):
            demo.synth_split_bars(self.dates, ex_index=1)
        with self.assertRaises(ValueError):
            demo.synth_split_bars(self.dates, ex_index=len(self.dates) - 1)

    def test_day_file_round_trip(self) -> None:
        path = self.root / "vipdoc" / "sh" / "lday" / f"sh{demo.CODE}.day"
        write_day_file(path, self.raw, dp=2)
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_size, len(self.raw) * 32)
        loaded = read_day_file(path, code=demo.CODE)
        self.assertEqual(len(loaded), len(self.raw))
        self.assertEqual([b.date for b in loaded], self.dates)
        self.assertEqual(loaded[0].close, self.raw[0].close)
        self.assertEqual(loaded[-1].volume, self.raw[-1].volume)

    def test_qfq_scales_history_only_and_keeps_inputs(self) -> None:
        out = qfq_bars(self.raw, [self.event])
        self.assertIsNot(out, self.raw)
        self.assertEqual(len(out), len(self.raw))
        # 除权日之前价格 ×0.5；除权日及之后不变
        self.assertAlmostEqual(out[0].close, self.raw[0].close * 0.5, places=2)
        self.assertAlmostEqual(out[demo.EX_INDEX].close, self.raw[demo.EX_INDEX].close, places=4)
        self.assertAlmostEqual(out[demo.EX_INDEX - 1].close,
                               self.raw[demo.EX_INDEX - 1].close * 0.5, places=2)
        # 入参未被修改
        self.assertEqual(self.raw[0].close, demo.synth_split_bars(self.dates)[0].close)

    def test_backtests_both_reconcile_and_differ(self) -> None:
        from core.engine import run_backtest
        from examples.ma_cross_strategy import MaCrossStrategy

        adjusted = qfq_bars(self.raw, [self.event])
        results = {}
        for label, series in (("raw", self.raw), ("qfq", adjusted)):
            result = run_backtest(
                MaCrossStrategy([demo.CODE], fast=3, slow=8), {demo.CODE: series},
                db_path=self.root / f"{label}.db", names={demo.CODE: demo.NAME},
                slippage_bps=0.0, initial_cash=200_000.0,
            )
            results[label] = result
            self.assertTrue(reconcile(self.root / f"{label}.db", result.account_id).ok)
            self.assertEqual(result.rejected, [])
            self.assertEqual(result.non_trading_dates, [])

        self.assertNotEqual(results["raw"].total_return, results["qfq"].total_return)
        # 不复权数据里除权跳空被当成暴跌，收益应明显更差
        self.assertLess(results["raw"].total_return, results["qfq"].total_return)

    def test_main_runs_offline_and_returns_zero(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = demo.main(["--days", "60"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("10 送 10", text)
        self.assertIn("前复权", text)
        self.assertIn("对账 ✅", text)
        self.assertEqual(text.count("对账 ✅"), 2)  # 两次回测都对账一致


if __name__ == "__main__":
    unittest.main()
