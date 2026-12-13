"""多 Regime 消融与降杠杆证伪评估离线示例（零外部依赖）。"""

from __future__ import annotations

from core.ablation import RegimeMetrics, VariantResult, evaluate_variant, format_ablation_markdown


def main() -> None:
    baseline = VariantResult(
        name="Baseline",
        regimes={
            "Bear": RegimeMetrics("Bear", +4.2, -10.5, 0.20, 48.0, 1.25, 42),
            "Bull": RegimeMetrics("Bull", +12.0, -4.0, 1.50, 56.0, 2.40, 28),
        },
    )
    delev = VariantResult(
        name="HalfSize_Control",
        regimes={
            "Bear": RegimeMetrics("Bear", +2.1, -5.2, 0.20, 48.0, 1.25, 42),
            "Bull": RegimeMetrics("Bull", +6.0, -2.0, 1.50, 56.0, 2.40, 28),
        },
    )
    candidate_good = VariantResult(
        name="TwoStage_Confirm",
        regimes={
            "Bear": RegimeMetrics("Bear", +6.8, -7.2, 0.47, 55.0, 1.78, 39),
            "Bull": RegimeMetrics("Bull", +11.6, -2.8, 2.07, 62.0, 3.10, 26),
        },
    )
    candidate_overfit = VariantResult(
        name="BullOnly_Overfit",
        regimes={
            "Bear": RegimeMetrics("Bear", -1.5, -12.4, -0.06, 41.0, 0.88, 35),
            "Bull": RegimeMetrics("Bull", +15.8, -3.5, 2.25, 64.0, 3.40, 29),
        },
    )

    variants = [delev, candidate_good, candidate_overfit]
    verdicts = {
        v.name: evaluate_variant(v, baseline, deleveraged_control=delev if v.name != delev.name else None)
        for v in variants
    }
    print(format_ablation_markdown(baseline, variants, verdicts, regimes=["Bear", "Bull"]))


if __name__ == "__main__":
    main()
