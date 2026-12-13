"""回测绩效纯函数：从收益序列 / 已实现盈亏里算比率，样本不足一律返回 `None`。

纯模块约定（AGENTS §2.4）：不读环境、不联网、不在 import 时做 IO，也不修改入参。
所有比例都用**总体标准差**（除以 n 而非 n-1）——回测里的收益序列是完整总体，
不是从更大母本里抽的样本；用 n-1 会在短序列上系统性放大波动。

`None` 的语义是「算不出来」，与 0.0（算得出来，结果为零）严格区分：
胜率全亏是 0.0，但没有平仓记录就是 None。调用方据此决定显示「—」还是「0%」。
"""

from __future__ import annotations

from collections.abc import Sequence
from math import isfinite, sqrt

TRADING_DAYS_PER_YEAR = 252

__all__ = [
    "TRADING_DAYS_PER_YEAR",
    "annualized_return",
    "calmar_ratio",
    "profit_factor",
    "sharpe_ratio",
    "win_rate",
]


def annualized_return(initial: float, final: float, years: float) -> float | None:
    """年化收益率（CAGR）：`(final / initial) ** (1 / years) - 1`。

    本金、期末值必须为正（亏光或负权益下 CAGR 无定义），`years` 必须为正。
    """
    try:
        i, f, y = float(initial), float(final), float(years)
    except (TypeError, ValueError):
        return None
    if not (isfinite(i) and isfinite(f) and isfinite(y)):
        return None
    if i <= 0 or f <= 0 or y <= 0:
        return None
    return (f / i) ** (1.0 / y) - 1.0


def sharpe_ratio(
    returns: Sequence[float],
    risk_free_rate: float = 0.0,
    periods_per_year: int = TRADING_DAYS_PER_YEAR,
) -> float | None:
    """年化夏普：超额收益均值 / 总体标准差 × sqrt(年化周期数)。

    少于 2 个样本、无风险利率非法、波动为 0 时返回 None（避免除零）。
    """
    if returns is None or len(returns) < 2 or periods_per_year <= 0:
        return None
    try:
        xs = [float(x) for x in returns]
        rf = float(risk_free_rate)
    except (TypeError, ValueError):
        return None
    if not all(isfinite(x) for x in xs) or not isfinite(rf):
        return None
    mean = sum(xs) / len(xs)
    var = sum((x - mean) ** 2 for x in xs) / len(xs)
    sd = sqrt(var)
    if sd == 0.0:
        return None
    return (mean - rf / periods_per_year) / sd * sqrt(periods_per_year)


def calmar_ratio(annual_return: float | None, max_drawdown: float | None) -> float | None:
    """卡玛比率：年化收益 / |最大回撤|。回撤取绝对值，故 0 回撤反而无定义。"""
    if annual_return is None or max_drawdown is None:
        return None
    try:
        ret, dd = float(annual_return), abs(float(max_drawdown))
    except (TypeError, ValueError):
        return None
    if not (isfinite(ret) and isfinite(dd)) or dd == 0.0:
        return None
    return ret / dd


def win_rate(realized_pnls: Sequence[float]) -> float | None:
    """胜率：已平仓交易中盈利笔数占比。没有平仓记录或含非法数值返回 None。"""
    if not realized_pnls:
        return None
    try:
        xs = [float(x) for x in realized_pnls]
    except (TypeError, ValueError):
        return None
    if not all(isfinite(x) for x in xs):
        return None
    wins = sum(1 for x in xs if x > 0)
    return wins / len(xs)


def profit_factor(realized_pnls: Sequence[float]) -> float | None:
    """盈亏比：总盈利 / 总亏损绝对值。缺任一侧或含非法数值则比率无定义，返回 None。"""
    if not realized_pnls:
        return None
    try:
        xs = [float(v) for v in realized_pnls]
    except (TypeError, ValueError):
        return None
    if not all(isfinite(x) for x in xs):
        return None
    gains = sum(x for x in xs if x > 0)
    losses = -sum(x for x in xs if x < 0)
    if gains <= 0 or losses <= 0:
        return None
    return gains / losses
