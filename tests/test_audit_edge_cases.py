"""边界审计回归测试：覆盖 ablation / lots / metrics 的 NaN/Inf 与 T+N 边界。"""

from __future__ import annotations

import math
import unittest

from core.ablation import RegimeMetrics, VariantResult, evaluate_variant
from core.lots import Lot, LotBook
from core.metrics import profit_factor, win_rate


class TestAuditEdgeCases(unittest.TestCase):
    def test_ablation_rejects_nan_and_inf(self) -> None:
        base = VariantResult(
            name="base",
            regimes={"bear": RegimeMetrics("bear", 8.68, -9.73, 0.23, 33.0, 1.12, 273)},
        )
        nan_cand = VariantResult(
            name="nan_cand",
            regimes={"bear": RegimeMetrics("bear", float("nan"), -5.0, float("nan"), 50.0, 1.5, 10)},
        )
        inf_cand = VariantResult(
            name="inf_cand",
            regimes={"bear": RegimeMetrics("bear", 10.0, -5.0, float("inf"), 50.0, 1.5, 10)},
        )
        v_nan = evaluate_variant(nan_cand, base)
        v_inf = evaluate_variant(inf_cand, base)
        self.assertFalse(v_nan.passed)
        self.assertFalse(v_inf.passed)
        self.assertTrue(any("NaN/Inf" in r for r in v_nan.reasons))
        self.assertTrue(any("NaN/Inf" in r for r in v_inf.reasons))

    def test_lot_t_plus_n_and_finite_prices(self) -> None:
        lot = Lot(code="600312", shares=100, cost_price=25.0, buy_date="2026-12-10")
        self.assertFalse(lot.is_sellable("2026-12-10", t_plus=1))
        self.assertTrue(lot.is_sellable("2026-12-11", t_plus=1))
        self.assertFalse(lot.is_sellable("2026-12-11", t_plus=2))
        self.assertTrue(lot.is_sellable("2026-12-12", t_plus=2))

        with self.assertRaises(ValueError):
            Lot(code="600312", shares=100, cost_price=float("nan"), buy_date="2026-12-10")
        with self.assertRaises(ValueError):
            Lot(code="600312", shares=100, cost_price=float("inf"), buy_date="2026-12-10")

        book = LotBook(t_plus=1)
        book.add_lot("600312", 100, 25.0, "2026-12-10")
        with self.assertRaises(ValueError):
            book.sell_fifo("600312", 100, 0.0, "2026-12-11")
        with self.assertRaises(ValueError):
            book.sell_fifo("600312", 100, float("nan"), "2026-12-11")
        fill = book.sell_fifo("600312", 100, 26.5, "2026-12-11")
        self.assertTrue(math.isclose(fill.realized_pnl, 150.0))

    def test_metrics_reject_nan_and_inf(self) -> None:
        self.assertIsNone(win_rate([10.0, float("nan")]))
        self.assertIsNone(win_rate([10.0, float("inf")]))
        self.assertIsNone(profit_factor([10.0, -5.0, float("nan")]))
        self.assertIsNone(profit_factor([10.0, -5.0, float("-inf")]))
        self.assertAlmostEqual(win_rate([10.0, -5.0]), 0.5)
        self.assertAlmostEqual(profit_factor([10.0, -5.0]), 2.0)

    def test_engine_bar_to_quote_rejects_bad_price(self) -> None:
        from core.engine import bar_to_quote
        from tdx.protocol import Bar

        bad_bar = Bar("2026-12-11", 10.0, 10.5, 9.8, float("nan"), 1000, 10000.0)
        with self.assertRaises(ValueError):
            bar_to_quote("600312", "平高电气", bad_bar, 10.0)
        zero_bar = Bar("2026-12-11", 10.0, 10.5, 9.8, 0.0, 1000, 10000.0)
        with self.assertRaises(ValueError):
            bar_to_quote("600312", "平高电气", zero_bar, 10.0)


    def test_matcher_rejects_nan_prices_and_lof_nan_premium(self) -> None:
        from core.matcher import AccountState, OrderRequest, match_order
        from data.quote import Quote

        acc = AccountState("main", cash=200_000.0)
        q_nan = Quote(
            code="600312", name="平高电气", market=1, asset_type="stock", t_plus_0=False,
            price=float("nan"), last_close=23.0, open=23.0, high=23.2, low=22.9, volume=1000.0, amount=2300000.0,
            asks=[23.1], ask_vols=[10000], bids=[23.0], bid_vols=[10000],
        )
        res = match_order(OrderRequest("600312", "BUY", 100), q_nan, acc, "2026-12-11 10:00:00")
        self.assertFalse(res.ok)

        q_lof = Quote(
            code="161125", name="标普LOF", market=0, asset_type="lof", t_plus_0=True,
            price=2.0, last_close=2.0, open=2.0, high=2.02, low=1.99, volume=1000.0, amount=200000.0,
            asks=[2.01], ask_vols=[10000], bids=[2.0], bid_vols=[10000],
            premium_rate=float("nan"),
        )
        res_lof = match_order(OrderRequest("161125", "BUY", 100), q_lof, acc, "2026-12-11 10:00:00")
        self.assertFalse(res_lof.ok)
        self.assertIn("溢价率", res_lof.reason)

    def test_ledger_apply_trade_rejects_invalid_shares_and_nan(self) -> None:
        import tempfile
        from pathlib import Path
        from core.ledger import ACCOUNT_MAIN, Ledger
        from core.matcher import MatchResult, OrderRequest

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "p.db", initial_cash=100_000.0)
            bad_zero = MatchResult(True, "ok", "600312", "平高电气", "BUY", "stock", False, 20.0, 0, 0.0, 5.0, 0.0)
            with self.assertRaises(ValueError):
                ledger.apply_trade(ACCOUNT_MAIN, bad_zero, OrderRequest("600312", "BUY", 0), "2026-12-11")
            bad_nan = MatchResult(True, "ok", "600312", "平高电气", "BUY", "stock", False, float("nan"), 100, 2000.0, 5.0, 0.0)
            with self.assertRaises(ValueError):
                ledger.apply_trade(ACCOUNT_MAIN, bad_nan, OrderRequest("600312", "BUY", 100), "2026-12-11")

    def test_tdx_adjust_skips_nan_xdxr(self) -> None:
        from tdx.adjust import qfq_bars
        from tdx.protocol import Bar, XdxrEvent

        bars = [
            Bar("2026-12-10", 10.0, 10.5, 9.8, 10.0, 1000, 10000.0),
            Bar("2026-12-11", 10.0, 10.5, 9.8, 10.2, 1000, 10200.0),
        ]
        ev = XdxrEvent("2026-12-11", 1, float("nan"), 0.0, 0.0, 0.0, 0.0)
        out = qfq_bars(bars, [ev])
        self.assertEqual(out[0].close, 10.0)
        self.assertEqual(out[1].close, 10.2)

    def test_resilience_rejects_nan_and_inf(self) -> None:
        from data.resilience import ChainBudget, SourceCircuit

        with self.assertRaises(ValueError):
            SourceCircuit(short=float("nan"))
        with self.assertRaises(ValueError):
            SourceCircuit(limited=float("inf"))
        with self.assertRaises(ValueError):
            SourceCircuit(short=-1.0)

        with self.assertRaises(ValueError):
            ChainBudget(total=float("nan"))
        with self.assertRaises(ValueError):
            ChainBudget(total=float("inf"))

        budget = ChainBudget(total=10.0, clock=lambda: 100.0)
        with self.assertRaises(ValueError):
            budget.slice(float("nan"))
        with self.assertRaises(ValueError):
            budget.slice(5.0, floor=float("inf"))
        self.assertEqual(budget.slice(0.0), 0.0)
        self.assertEqual(budget.slice(-2.0), 0.0)
        self.assertEqual(budget.slice(6.0), 6.0)

    def test_reconcile_uses_cn_timezone_default(self) -> None:
        import json
        import tempfile
        from datetime import datetime
        from pathlib import Path
        from unittest import mock
        from core.ledger import ACCOUNT_MAIN, Ledger
        from ops import reconcile as reconcile_mod

        fixed_cn = datetime(2026, 12, 14, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "runner_state.json"
            state.write_text(json.dumps({"date": "20261214", "last_cutoff": "1500"}), encoding="utf-8")
            with mock.patch.object(reconcile_mod, "_now_cn", return_value=fixed_cn):
                done, basis = reconcile_mod.eod_rollover_done(state)
                self.assertTrue(done)
                self.assertEqual(basis, "state:cut=1500")

                db = root / "paper.db"
                Ledger(db, initial_cash=100_000.0)
                out = reconcile_mod.reconcile_and_alert(db, ACCOUNT_MAIN)
                self.assertEqual(out["date"], "2026-12-14")


if __name__ == "__main__":
    unittest.main()
