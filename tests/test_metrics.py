"""Unit tests for core.metrics and BacktestResult performance exports (T9).

Covers the five pure metrics with hand-computed reference values, the "insufficient
sample returns None" rule, backward compatibility of existing BacktestResult
properties, and to_dict()/export_json() round-tripping. Standard library only.
"""

from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from core import metrics
from core.engine import BacktestResult


class TestPureMetrics(unittest.TestCase):
    def test_annualized_return_normal_and_invalid_inputs(self) -> None:
        # (1.1)^2 = 1.21 -> 10% per year
        self.assertAlmostEqual(metrics.annualized_return(100.0, 121.0, 2.0), 0.1, places=9)
        # one year, doubled
        self.assertAlmostEqual(metrics.annualized_return(100.0, 200.0, 1.0), 1.0, places=9)
        for args in ((0.0, 121.0, 2.0), (100.0, 0.0, 2.0), (100.0, 121.0, 0.0), (100.0, 121.0, -1.0)):
            self.assertIsNone(metrics.annualized_return(*args), msg=f"args={args}")

    def test_sharpe_ratio_hand_computed(self) -> None:
        rets = [0.01, 0.03, -0.01, 0.02]
        mean = sum(rets) / len(rets)                      # 0.0125
        var = sum((x - mean) ** 2 for x in rets) / len(rets)
        expected = mean / math.sqrt(var) * math.sqrt(252)
        self.assertAlmostEqual(metrics.sharpe_ratio(rets), expected, places=9)

    def test_sharpe_ratio_insufficient_and_zero_vol(self) -> None:
        self.assertIsNone(metrics.sharpe_ratio([]))
        self.assertIsNone(metrics.sharpe_ratio([0.01]))
        self.assertIsNone(metrics.sharpe_ratio([0.01, 0.01, 0.01]))  # std == 0

    def test_sharpe_ratio_risk_free_adjustment(self) -> None:
        rets = [0.01, 0.03, -0.01, 0.02]
        self.assertLess(metrics.sharpe_ratio(rets, risk_free_rate=0.05), metrics.sharpe_ratio(rets))

    def test_calmar_ratio(self) -> None:
        self.assertAlmostEqual(metrics.calmar_ratio(0.2, -0.1), 2.0, places=9)
        self.assertAlmostEqual(metrics.calmar_ratio(0.2, 0.1), 2.0, places=9)  # abs drawdown
        self.assertIsNone(metrics.calmar_ratio(None, -0.1))
        self.assertIsNone(metrics.calmar_ratio(0.2, None))
        self.assertIsNone(metrics.calmar_ratio(0.2, 0.0))  # no drawdown -> undefined

    def test_win_rate(self) -> None:
        self.assertAlmostEqual(metrics.win_rate([10.0, -5.0, 3.0, -2.0]), 0.5, places=9)
        self.assertEqual(metrics.win_rate([-1.0, -2.0]), 0.0)  # sample exists, zero wins
        self.assertIsNone(metrics.win_rate([]))                # no sample -> None

    def test_profit_factor(self) -> None:
        self.assertAlmostEqual(metrics.profit_factor([10.0, -5.0, 5.0, -2.0]), 15.0 / 7.0, places=9)
        self.assertIsNone(metrics.profit_factor([]))
        self.assertIsNone(metrics.profit_factor([10.0, 5.0]))     # no losing trade
        self.assertIsNone(metrics.profit_factor([-1.0, -2.0]))    # no winning trade

    def test_input_sequences_are_not_mutated(self) -> None:
        rets = [0.01, 0.03, -0.01, 0.02]
        pnls = [10.0, -5.0]
        metrics.sharpe_ratio(rets)
        metrics.win_rate(pnls)
        metrics.profit_factor(pnls)
        self.assertEqual(rets, [0.01, 0.03, -0.01, 0.02])
        self.assertEqual(pnls, [10.0, -5.0])


class _ResultFactory:
    """Build a BacktestResult with deterministic nav / fills; no ledger needed."""

    @staticmethod
    def make() -> BacktestResult:
        nav = [
            {"date": "2026-01-02", "equity": 100_000.0, "cum_return": 0.0},
            {"date": "2026-01-05", "equity": 110_000.0, "cum_return": 0.10},
            {"date": "2026-01-06", "equity": 99_000.0, "cum_return": -0.01},
            {"date": "2026-01-07", "equity": 121_000.0, "cum_return": 0.21},
        ]
        fills = [
            {"trade_date": "2026-01-05", "code": "600000", "side": "SELL", "shares": 100,
             "fee": 5.0, "tax": 0.0, "realized_pnl": 1_000.0},
            {"trade_date": "2026-01-06", "code": "000001", "side": "SELL", "shares": 100,
             "fee": 5.0, "tax": 0.0, "realized_pnl": -500.0},
        ]
        return BacktestResult(
            account_id="main",
            start_date="2026-01-02",
            end_date="2026-01-07",
            trading_days=4,
            initial_equity=100_000.0,
            fills=fills,
            nav=nav,
        )


class TestBacktestResultMetrics(unittest.TestCase):
    def setUp(self) -> None:
        self.res = _ResultFactory.make()

    def test_existing_properties_unchanged(self) -> None:
        self.assertEqual(self.res.final_equity, 121_000.0)
        self.assertEqual(self.res.total_return, 0.21)
        self.assertAlmostEqual(self.res.max_drawdown, -0.1, places=9)  # peak 110k -> 99k
        self.assertEqual(self.res.total_cost, 10.0)
        self.assertEqual(self.res.realized_pnl, 500.0)

    def test_new_performance_properties(self) -> None:
        expected_cagr = metrics.annualized_return(100_000.0, 121_000.0, 4 / 252)
        self.assertAlmostEqual(self.res.annualized_return, expected_cagr, places=9)
        self.assertIsNotNone(self.res.sharpe_ratio)
        self.assertAlmostEqual(self.res.calmar_ratio, expected_cagr / 0.1, places=9)
        self.assertEqual(self.res.win_rate, 0.5)
        self.assertAlmostEqual(self.res.profit_factor, 2.0, places=9)

    def test_daily_returns_skip_first_nav_point(self) -> None:
        dr = self.res.daily_returns
        self.assertEqual(len(dr), 3)
        self.assertAlmostEqual(dr[0], 0.1, places=9)
        self.assertAlmostEqual(dr[1], -0.1, places=9)

    def test_win_rate_counts_breakeven_sell_and_ignores_buy(self) -> None:
        fills = [
            {"trade_date": "2026-01-02", "code": "600000", "side": "BUY", "shares": 100,
             "fee": 5.0, "tax": 0.0, "realized_pnl": 0.0},
            {"trade_date": "2026-01-05", "code": "600000", "side": "SELL", "shares": 100,
             "fee": 5.0, "tax": 0.0, "realized_pnl": 100.0},
            {"trade_date": "2026-01-06", "code": "000001", "side": "SELL", "shares": 100,
             "fee": 5.0, "tax": 0.0, "realized_pnl": 0.0},
        ]
        res = BacktestResult(
            account_id="main", start_date="2026-01-02", end_date="2026-01-06",
            trading_days=3, initial_equity=100_000.0, fills=fills,
        )
        # 2 closed SELL trades (1 win, 1 breakeven) -> 0.5; BUY is excluded.
        self.assertEqual(res.win_rate, 0.5)
        self.assertIsNone(res.profit_factor)

    def test_insufficient_sample_returns_none(self) -> None:
        empty = BacktestResult(
            account_id="main", start_date="2026-01-02", end_date="2026-01-02",
            trading_days=1, initial_equity=100_000.0,
        )
        self.assertIsNone(empty.annualized_return)
        self.assertIsNone(empty.sharpe_ratio)
        self.assertIsNone(empty.calmar_ratio)
        self.assertIsNone(empty.win_rate)
        self.assertIsNone(empty.profit_factor)

    def test_to_dict_has_old_and_new_keys(self) -> None:
        d = self.res.to_dict()
        for key in (
            "account_id", "start_date", "end_date", "trading_days",
            "initial_equity", "final_equity", "total_return", "max_drawdown",
            "total_cost", "realized_pnl", "annualized_return", "sharpe_ratio",
            "calmar_ratio", "win_rate", "profit_factor",
            "fills", "rejected", "nav", "mirror", "non_trading_dates",
        ):
            self.assertIn(key, d, msg=f"missing key {key}")
        self.assertEqual(d["final_equity"], 121_000.0)
        self.assertEqual(len(d["nav"]), 4)

    def test_to_dict_does_not_alias_mutable_fields(self) -> None:
        d = self.res.to_dict()
        d["nav"].append({})
        d["fills"].clear()
        self.assertEqual(len(self.res.nav), 4)
        self.assertEqual(len(self.res.fills), 2)

    def test_export_json_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "nested" / "report.json"
            written = self.res.export_json(dest)
            self.assertEqual(written, dest)
            payload = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual(payload["account_id"], "main")
            self.assertEqual(payload["final_equity"], 121_000.0)
            self.assertIn("sharpe_ratio", payload)
            self.assertEqual(len(payload["nav"]), 4)


if __name__ == "__main__":
    unittest.main()
