"""跨周期日线收盘口径闸门与滚动自然日去重原语（纯函数、零 IO、零依赖）。

解决盘中监控与多周期信号扫描中两类高频工程隐患：
1. **日线信号盘中口径污染**：
   - 盘中（默认 ``< 14:45``）用未收盘实时价评判日线破位/形态，极易被盘中毛刺误触发；
   - 行情接口在当日盘中/尾盘仍返回昨日收盘日线时，直接拿末根日线判信号会导致昨日事件在今日重复报警。
   ``align_daily_closes()`` 统一收口为 Fail-Closed 闸门：早于评估窗一律拒绝；进入尾盘/收盘窗后，
   同日 bar 用有效 ``live_price`` 覆盖收盘，昨日 bar 仅在存在有限正 ``live_price`` 时向后追加合成当日收盘
   （保留昨日收盘在倒数第二根，天然避免昨日破位今日重报），缺实时价或出现未来日期一律拒评。
2. **信号去重键按月截断缺陷**：
   - 用 ``key >= date8[:6]`` 清理去重表会按自然月粗暴保留（月初 1 号全清、月末留 30 天）。
   ``prune_rolling_keys()`` 严格按前导日期保留最近 ``keep_days`` 个自然日，天然跨越月末、年末与闰年边界。

本模块位于 ``core/``，import 时不做 IO、不读环境变量、不联网，与具体策略完全解耦。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Sequence

__all__ = [
    "DEFAULT_DAILY_EVAL_HHMM",
    "DailyEvalResult",
    "align_daily_closes",
    "prune_rolling_keys",
]

DEFAULT_DAILY_EVAL_HHMM = "1445"

_LEADING_DATE_RE = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})(?:$|[^0-9])")


def _norm_date8(value: str) -> str | None:
    """将 'YYYY-MM-DD' 或 'YYYYMMDD' 归一化为 8 位 'YYYYMMDD'，并验证日历合法性。"""
    m = _LEADING_DATE_RE.match(str(value or "").strip())
    if not m:
        return None
    d8 = "".join(m.groups())
    try:
        datetime.strptime(d8, "%Y%m%d")
    except ValueError:
        return None
    return d8


def _norm_hhmm(value: str) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if len(digits) != 4:
        raise ValueError(f"非法时间格式: {value!r}，期望 'HHMM' 或 'HH:MM'")
    hh, mm = int(digits[:2]), int(digits[2:])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"非法时间格式: {value!r}，超出 00:00–23:59")
    return digits


def _valid_price(value: float | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        px = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(px) or px <= 0.0:
        return None
    return px


@dataclass(frozen=True)
class DailyEvalResult:
    """日线收盘口径对齐结果。"""

    ready: bool
    reason: str
    eval_date: str
    closes: tuple[float, ...] = ()
    synthesized: bool = False


def align_daily_closes(
    bars: Sequence[tuple[str, float]],
    *,
    trade_date: str,
    hhmm: str,
    live_price: float | None = None,
    eval_hhmm: str = DEFAULT_DAILY_EVAL_HHMM,
) -> DailyEvalResult:
    """按尾盘/收盘口径安全对齐日线收盘序列（Fail-Closed）。

    Args:
        bars: 升序 ``(date_str, close)`` 序列，日期支持 ``YYYY-MM-DD`` 或 ``YYYYMMDD``。
        trade_date: 当前交易日（``YYYY-MM-DD`` 或 ``YYYYMMDD``）。
        hhmm: 当前北京时间（``HHMM`` 或 ``HH:MM``）。
        live_price: 当前实时价（可选）；若为 ``NaN`` / ``Inf`` / ``<= 0`` 按无效处理。
        eval_hhmm: 允许评估日线信号的最早时刻（默认 ``"1445"``）。

    Returns:
        ``DailyEvalResult``：只有 ``ready=True`` 时上游才应继续计算日线级别信号。
    """
    td8 = _norm_date8(trade_date)
    if td8 is None:
        return DailyEvalResult(ready=False, reason="invalid_trade_date", eval_date=str(trade_date))

    now_hm = _norm_hhmm(hhmm)
    gate_hm = _norm_hhmm(eval_hhmm)
    if now_hm < gate_hm:
        return DailyEvalResult(ready=False, reason="before_eval_window", eval_date=td8)

    if not bars:
        return DailyEvalResult(ready=False, reason="empty_bars", eval_date=td8)

    cleaned_closes: list[float] = []
    last_d8: str | None = None
    for raw_date, raw_close in bars:
        d8 = _norm_date8(raw_date)
        px = _valid_price(raw_close)
        if d8 is None or px is None:
            return DailyEvalResult(ready=False, reason="invalid_bar_data", eval_date=td8)
        if last_d8 is not None and d8 < last_d8:
            return DailyEvalResult(ready=False, reason="unsorted_bars", eval_date=td8)
        cleaned_closes.append(px)
        last_d8 = d8

    assert last_d8 is not None
    live = _valid_price(live_price)

    if last_d8 > td8:
        return DailyEvalResult(ready=False, reason="future_bar_date", eval_date=td8)

    if last_d8 == td8:
        if live is not None:
            cleaned_closes[-1] = live
        return DailyEvalResult(
            ready=True,
            reason="same_day_bar",
            eval_date=td8,
            closes=tuple(cleaned_closes),
            synthesized=False,
        )

    # last_d8 < td8：接口仍停在上一交易日收盘 bar，绝不拿昨日收盘冒充今日收盘
    if live is None:
        return DailyEvalResult(ready=False, reason="stale_bar_no_live_price", eval_date=td8)

    cleaned_closes.append(live)
    return DailyEvalResult(
        ready=True,
        reason="synthesized_from_live_price",
        eval_date=td8,
        closes=tuple(cleaned_closes),
        synthesized=True,
    )


def prune_rolling_keys(
    keys: Iterable[str],
    *,
    today: str,
    keep_days: int = 5,
) -> list[str]:
    """按前导日期严格保留最近 ``keep_days`` 个自然日的去重键（含今日）。

    支持以 ``YYYYMMDD`` 或 ``YYYY-MM-DD`` 开头的键（如 ``"20261215:600000:BUY"`` 或
    ``"2026-12-15|600000|SELL"``）。无法解析出合法日期、早于窗口起点或晚于 ``today``
    的异常键会被安全剔除，返回去重且升序排列的列表。
    """
    td8 = _norm_date8(today)
    if td8 is None:
        raise ValueError(f"非法 today 日期: {today!r}")
    if keep_days <= 0:
        return []

    today_dt = datetime.strptime(td8, "%Y%m%d").date()
    cutoff8 = (today_dt - timedelta(days=keep_days - 1)).strftime("%Y%m%d")

    kept: set[str] = set()
    for key in keys:
        text = str(key or "")
        d8 = _norm_date8(text)
        if d8 is None:
            continue
        if cutoff8 <= d8 <= td8:
            kept.add(text)
    return sorted(kept)
