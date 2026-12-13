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


if __name__ == "__main__":
    unittest.main()
