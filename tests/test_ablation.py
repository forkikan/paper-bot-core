from __future__ import annotations

import unittest

from core.ablation import RegimeMetrics, VariantResult, evaluate_variant, format_ablation_markdown


class TestAblation(unittest.TestCase):
    def setUp(self) -> None:
        self.base = VariantResult(
            name="Baseline",
            regimes={
                "Bear": RegimeMetrics("Bear", +5.0, -10.0, 0.25, 50.0, 1.30, 30),
                "Bull": RegimeMetrics("Bull", +10.0, -4.0, 1.25, 55.0, 2.10, 20),
            },
        )
        self.ctrl = VariantResult(
            name="HalfSize",
            regimes={
                "Bear": RegimeMetrics("Bear", +2.5, -5.0, 0.25, 50.0, 1.30, 30),
                "Bull": RegimeMetrics("Bull", +5.0, -2.0, 1.25, 55.0, 2.10, 20),
            },
        )

    def test_pass_when_beating_base_and_control(self) -> None:
        cand = VariantResult(
            name="GoodVariant",
            regimes={
                "Bear": RegimeMetrics("Bear", +8.0, -7.0, 0.57, 56.0, 1.85, 28),
                "Bull": RegimeMetrics("Bull", +9.6, -2.5, 1.92, 60.0, 2.80, 19),
            },
        )
        v = evaluate_variant(cand, self.base, deleveraged_control=self.ctrl)
        self.assertTrue(v.passed)
        md = format_ablation_markdown(self.base, [cand], {cand.name: v}, regimes=["Bear", "Bull"])
        self.assertIn("PASS", md)

    def test_reject_bull_only_overfit(self) -> None:
        overfit = VariantResult(
            name="BullOverfit",
            regimes={
                "Bear": RegimeMetrics("Bear", -1.0, -12.0, -0.04, 40.0, 0.90, 25),
                "Bull": RegimeMetrics("Bull", +14.0, -3.0, 2.33, 65.0, 3.20, 22),
            },
        )
        v = evaluate_variant(overfit, self.base, deleveraged_control=self.ctrl)
        self.assertFalse(v.passed)
        self.assertTrue(any("Bear" in r for r in v.reasons))

    def test_reject_pure_deleverage_illusion(self) -> None:
        illusion = VariantResult(
            name="DelevOnly",
            regimes={
                "Bear": RegimeMetrics("Bear", +4.5, -9.0, 0.25, 50.0, 1.30, 30),
                "Bull": RegimeMetrics("Bull", +9.5, -3.8, 1.25, 55.0, 2.10, 20),
            },
        )
        v = evaluate_variant(illusion, self.base, deleveraged_control=self.ctrl)
        self.assertFalse(v.passed)


if __name__ == "__main__":
    unittest.main()
