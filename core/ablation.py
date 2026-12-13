"""多 Regime 离线消融与降杠杆证伪评估器（纯标准库、零第三方依赖）。

解决量化策略迭代中最常见的两类过拟合陷阱：
1. **单行情过拟合**：只在牛市窗口有效，换到熊市/震荡市收益与回撤双崩；
2. **伪降波动幻觉**：看似回撤变小，实则只是仓位变轻（纯降杠杆），收益回撤比（Calmar）并未真正击败同仓位基线。

本模块只关心客观指标矩阵与统计判据，与具体交易策略完全解耦。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "RegimeMetrics",
    "VariantResult",
    "AblationVerdict",
    "evaluate_variant",
    "format_ablation_markdown",
]


@dataclass(frozen=True)
class RegimeMetrics:
    """单个行情窗口（Regime）的标准化回测指标。"""

    regime: str
    total_return_pct: float
    max_drawdown_pct: float  # 负值或 0，例如 -7.51 表示回撤 7.51%
    calmar: float
    win_rate_pct: float
    profit_factor: float
    trades: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "total_return_pct": round(self.total_return_pct, 4),
            "max_drawdown_pct": round(self.max_drawdown_pct, 4),
            "calmar": round(self.calmar, 4),
            "win_rate_pct": round(self.win_rate_pct, 2),
            "profit_factor": round(self.profit_factor, 4),
            "trades": int(self.trades),
        }


@dataclass(frozen=True)
class VariantResult:
    """单个候选变体在多个 Regime 下的完整表现。"""

    name: str
    regimes: dict[str, RegimeMetrics]
    note: str = ""


@dataclass(frozen=True)
class AblationVerdict:
    """候选变体相对于 Baseline（与可选纯降杠杆对照组）的严格判定。"""

    variant: str
    passed: bool
    reasons: list[str] = field(default_factory=list)
    deltas_vs_base: dict[str, dict[str, float]] = field(default_factory=dict)


def evaluate_variant(
    candidate: VariantResult,
    baseline: VariantResult,
    *,
    deleveraged_control: VariantResult | None = None,
    required_regimes: list[str] | None = None,
    min_calmar_gain: float = 0.0,
    max_return_sacrifice_pct: float = 1.0,
) -> AblationVerdict:
    """按多 Regime 硬判据评估候选变体是否通过消融检验。

    通过条件（在全部 ``required_regimes`` 上同时满足）：
    1. ``candidate.calmar >= baseline.calmar + min_calmar_gain``；
    2. 回撤不恶化超过 0.5pct（``candidate.max_drawdown_pct >= baseline.max_drawdown_pct - 0.5``）；
    3. 收益回吐不超过 ``max_return_sacrifice_pct``；
    4. 若提供 ``deleveraged_control``（纯降杠杆对照组），在共同 Regime 上至少有一个窗口
       ``candidate.calmar > deleveraged_control.calmar`` 且所有共同窗口不劣于对照组 Calmar - 0.01。
    """
    regimes = required_regimes or sorted(set(baseline.regimes) & set(candidate.regimes))
    if not regimes:
        return AblationVerdict(variant=candidate.name, passed=False, reasons=["缺少共同 Regime 无法评估"])

    reasons: list[str] = []
    deltas: dict[str, dict[str, float]] = {}
    ok = True

    for rg in regimes:
        if rg not in candidate.regimes or rg not in baseline.regimes:
            ok = False
            reasons.append(f"[{rg}] 缺少指标数据")
            continue
        c = candidate.regimes[rg]
        b = baseline.regimes[rg]
        if not all(
            math.isfinite(v)
            for v in (
                c.total_return_pct,
                c.max_drawdown_pct,
                c.calmar,
                b.total_return_pct,
                b.max_drawdown_pct,
                b.calmar,
            )
        ):
            ok = False
            reasons.append(f"[{rg}] 存在非有限数值 (NaN/Inf)")
            continue
        d_ret = c.total_return_pct - b.total_return_pct
        d_dd = c.max_drawdown_pct - b.max_drawdown_pct  # 正数表示回撤收窄
        d_cal = c.calmar - b.calmar
        deltas[rg] = {
            "return_delta_pct": round(d_ret, 4),
            "maxdd_delta_pct": round(d_dd, 4),
            "calmar_delta": round(d_cal, 4),
        }
        if d_cal < min_calmar_gain:
            ok = False
            reasons.append(f"[{rg}] Calmar 未达标 ({c.calmar:.2f} vs base {b.calmar:.2f})")
        if d_dd < -0.5:
            ok = False
            reasons.append(f"[{rg}] MaxDD 恶化 ({c.max_drawdown_pct:.2f}% vs base {b.max_drawdown_pct:.2f}%)")
        if d_ret < -max_return_sacrifice_pct:
            ok = False
            reasons.append(
                f"[{rg}] 收益回吐超限 ({c.total_return_pct:+.2f}% vs base {b.total_return_pct:+.2f}%)"
            )

    if deleveraged_control is not None:
        common = [rg for rg in regimes if rg in deleveraged_control.regimes and rg in candidate.regimes]
        beat_any = False
        for rg in common:
            c_cal = candidate.regimes[rg].calmar
            d_cal = deleveraged_control.regimes[rg].calmar
            if c_cal > d_cal:
                beat_any = True
            if c_cal < d_cal - 0.01:
                ok = False
                reasons.append(f"[{rg}] 未击败纯降杠杆对照组 ({c_cal:.2f} vs ctrl {d_cal:.2f})")
        if common and not beat_any:
            ok = False
            reasons.append("未在任意 Regime 击败纯降杠杆对照组的 Calmar")

    if ok and not reasons:
        reasons.append("全部 Regime 通过 Calmar / MaxDD / 降杠杆证伪检验")
    return AblationVerdict(variant=candidate.name, passed=ok, reasons=reasons, deltas_vs_base=deltas)


def format_ablation_markdown(
    baseline: VariantResult,
    variants: list[VariantResult],
    verdicts: dict[str, AblationVerdict],
    regimes: list[str] | None = None,
) -> str:
    """渲染多 Regime 消融对比 Markdown 表格。"""
    rgs = regimes or sorted(baseline.regimes.keys())
    cols = ["变体"]
    for rg in rgs:
        cols.extend([f"{rg} 收益", f"{rg} MaxDD", f"{rg} Calmar"])
    cols.append("结论")

    lines = [
        "| " + " | ".join(cols) + " |",
        "| " + " | ".join(["---"] * len(cols)) + " |",
    ]

    all_rows = [baseline] + list(variants)
    for v in all_rows:
        row = [f"**{v.name}**" if v.name == baseline.name else v.name]
        for rg in rgs:
            m = v.regimes.get(rg)
            if m is None:
                row.extend(["—", "—", "—"])
            else:
                row.extend([
                    f"{m.total_return_pct:+.2f}%",
                    f"{m.max_drawdown_pct:.2f}%",
                    f"{m.calmar:.2f}",
                ])
        if v.name == baseline.name:
            row.append("Baseline")
        else:
            vd = verdicts.get(v.name)
            if vd is None:
                row.append("—")
            elif vd.passed:
                row.append("PASS")
            else:
                row.append("REJECT: " + "; ".join(vd.reasons[:2]))
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)
