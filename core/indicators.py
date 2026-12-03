"""通用技术指标（纯标准库实现）。

全部函数只依赖 Python 内置类型与 `tdx.protocol.Bar`，无 numpy/pandas。
输入序列按时间**升序**（最旧在前、最新在最后），返回值统一带 None 语义：
样本不足时返回 None / 空值，绝不抛异常、绝不返回 0 冒充「没有信号」。

约定：
  * `sma` / `ema` / `rsi` 等接收 `list[float]`（收盘价序列）；
  * `atr` 接收 `list[Bar]`（需要最高/最低价）；
  * 所有均值类窗口参数 `n` 都要求 `len(values) >= n`。
"""

from __future__ import annotations

import math

from tdx.protocol import Bar

__all__ = [
    "sma",
    "ema",
    "ema_series",
    "ma_bundle",
    "macd",
    "rsi",
    "boll",
    "atr",
    "annualized_volatility",
    "max_drawdown",
]


def sma(values: list[float], n: int) -> float | None:
    """简单移动平均（最后一根 bar 的值）。"""
    if n <= 0 or len(values) < n:
        return None
    return sum(values[-n:]) / n


def ema(values: list[float], n: int) -> float | None:
    """指数移动平均，标准系数 k = 2 / (n + 1)，全程递推。"""
    if n <= 0 or len(values) < n:
        return None
    k = 2.0 / (n + 1.0)
    e = sum(values[:n]) / n  # 种子：前 n 个的 SMA
    for x in values[n:]:
        e = x * k + e * (1.0 - k)
    return e


def ema_series(values: list[float], n: int) -> list[float]:
    """完整 EMA 序列（与 `ema` 同一种子与系数），长度与输入一致。

    前 n-1 个位置用首个种子的 SMA 填充，保证下标对齐。
    """
    if n <= 0 or len(values) < n:
        return []
    k = 2.0 / (n + 1.0)
    seed = sum(values[:n]) / n
    out = [seed] * n
    e = seed
    for x in values[n:]:
        e = x * k + e * (1.0 - k)
        out.append(e)
    return out


def ma_bundle(closes: list[float], periods: tuple[int, ...] = (5, 13, 34, 60, 144)) -> dict[str, float | None]:
    """常用均线组，键为 `ma{n}`。周期可通过参数定制。"""
    return {f"ma{n}": sma(closes, n) for n in periods}


def macd(closes: list[float], fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[float | None, float | None, float | None]:
    """返回 (DIF, DEA, HIST)。样本不足时整体返回 (None, None, None)。"""
    if len(closes) < slow + signal:
        return (None, None, None)
    ema_fast = ema_series(closes, fast)
    ema_slow = ema_series(closes, slow)
    dif = [f - s for f, s in zip(ema_fast, ema_slow)]
    dea = ema_series(dif, signal)
    hist = 2.0 * (dif[-1] - dea[-1])
    return (round(dif[-1], 6), round(dea[-1], 6), round(hist, 6))


def rsi(values: list[float], n: int = 14) -> float | None:
    """Wilder RSI。返回 0~100；样本不足返回 None。"""
    if n <= 0 or len(values) < n + 1:
        return None
    gains = losses = 0.0
    # 种子：前 n 个变差的简单平均
    for i in range(1, n + 1):
        diff = values[i] - values[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / n
    avg_loss = losses / n
    # 之后 Wilder 平滑
    for i in range(n + 1, len(values)):
        diff = values[i] - values[i - 1]
        avg_gain = (avg_gain * (n - 1) + max(diff, 0.0)) / n
        avg_loss = (avg_loss * (n - 1) + max(-diff, 0.0)) / n
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - 100.0 / (1.0 + rs), 2)


def boll(closes: list[float], n: int = 20, k: float = 2.0) -> tuple[float, float, float] | None:
    """布林带，返回 (mid, upper, lower)。"""
    if len(closes) < n or n <= 1:
        return None
    win = closes[-n:]
    mid = sum(win) / n
    var = sum((x - mid) ** 2 for x in win) / n
    std = math.sqrt(var)
    return (round(mid, 4), round(mid + k * std, 4), round(mid - k * std, 4))


def atr(bars: list[Bar], n: int = 14) -> float | None:
    """Wilder ATR。样本不足（< n+1 根）返回 None。"""
    if n <= 0 or len(bars) < n + 1:
        return None
    trs: list[float] = []
    prev_close = bars[0].close
    for b in bars[1:]:
        tr = max(b.high - b.low, abs(b.high - prev_close), abs(b.low - prev_close))
        trs.append(tr)
        prev_close = b.close
    a = sum(trs[:n]) / n
    for tr in trs[n:]:
        a = (a * (n - 1) + tr) / n
    return round(a, 4)


def annualized_volatility(closes: list[float], window: int = 60) -> float | None:
    """日收益率样本标准差 × sqrt(252)。"""
    if len(closes) < window + 1:
        return None
    slice_ = closes[-(window + 1) :]
    rets = []
    for i in range(1, len(slice_)):
        if slice_[i - 1] > 0:
            rets.append((slice_[i] - slice_[i - 1]) / slice_[i - 1])
    if len(rets) < 10:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return round(math.sqrt(var) * math.sqrt(252.0), 4)


def max_drawdown(nav: list[float]) -> float | None:
    """最大回撤（负数，如 -0.12 表示 -12%）。样本 < 2 返回 None。"""
    if len(nav) < 2:
        return None
    peak = nav[0]
    mdd = 0.0
    for x in nav:
        if x > peak:
            peak = x
        elif peak > 0:
            mdd = min(mdd, (x - peak) / peak)
    return round(mdd, 4)
