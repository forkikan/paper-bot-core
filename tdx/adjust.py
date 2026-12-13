"""复权。

``.day`` 文件里是**不复权**价格。做回测时如果不复权，除权日会出现
虚假的巨幅跳空（例如 10 送 10 会让价格腰斩）。

本模块用通达信的除权除息数据计算前复权（qfq）：

    P_ex = (P_prev - 每股分红 + 每股配股数 × 配股价) / (1 + 每股送转 + 每股配股数)
    k    = P_ex / P_prev

把所有除权日之前的价格乘以 ``k``（可累计），即得到前复权序列。
注意：这里不处理红利税，也不还原现金分红再投资的收益，因此前复权
收益率与“持有并再投资分红”的真实收益仍有细微差别。
"""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path

import config
from core.atomic_io import atomic_write_json
from .client import TdxClient
from .protocol import Bar, XdxrEvent
from .store import market_id, symbol_key


def xdxr_cache_path(code: str, market: int | None = None) -> Path:
    return config.META_DIR / "xdxr" / f"{symbol_key(code, market)}.json"


def save_xdxr(code: str, events: list[XdxrEvent], market: int | None = None) -> None:
    path = xdxr_cache_path(code, market)
    payload = [
        {
            "date": event.date,
            "category": event.category,
            "fenhong": event.fenhong,
            "peigujia": event.peigujia,
            "songzhuangu": event.songzhuangu,
            "peigu": event.peigu,
            "suogu": event.suogu,
        }
        for event in events
    ]
    atomic_write_json(path, payload, ensure_ascii=False, indent=2)


def load_xdxr(
    code: str,
    client: TdxClient | None = None,
    market: int | None = None,
) -> list[XdxrEvent]:
    market = market_id(code) if market is None else market
    path = xdxr_cache_path(code, market)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return [XdxrEvent(**item) for item in raw]
        except (OSError, ValueError, TypeError):
            pass

    owns = client is None
    client = client or TdxClient(timeout=config.TDX_TIMEOUT)
    try:
        events = client.xdxr(code, market)
    finally:
        if owns:
            client.close()
    save_xdxr(code, events, market)
    return events


def qfq_bars(bars: list[Bar], events: list[XdxrEvent]) -> list[Bar]:
    """返回前复权后的新列表（不修改入参）。"""
    if not bars or not events:
        return list(bars)

    adjusted = [replace(bar) for bar in bars]
    dates = [bar.date for bar in bars]
    for event in sorted(events, key=lambda item: item.date):
        if event.category != 1:
            continue
        # 找到除权日（含）之后的第一根 K 线
        index = 0
        while index < len(dates) and dates[index] < event.date:
            index += 1
        if index <= 0 or index >= len(dates):
            continue

        previous_close = bars[index - 1].close
        if not math.isfinite(previous_close) or previous_close <= 0:
            continue

        if not all(
            math.isfinite(v)
            for v in (event.fenhong, event.songzhuangu, event.peigu, event.peigujia)
        ):
            continue
        dividend = event.fenhong / 10.0
        send = event.songzhuangu / 10.0
        rights = event.peigu / 10.0
        rights_price = event.peigujia

        denominator = 1 + send + rights
        if denominator <= 0:
            continue
        ex_price = (previous_close - dividend + rights * rights_price) / denominator
        ratio = ex_price / previous_close
        if not (0.05 < ratio < 2.0):  # 明显异常的除权数据直接跳过
            continue

        for offset in range(index):
            bar = adjusted[offset]
            adjusted[offset] = replace(
                bar,
                open=round(bar.open * ratio, 4),
                high=round(bar.high * ratio, 4),
                low=round(bar.low * ratio, 4),
                close=round(bar.close * ratio, 4),
                # 成交量按比例放大，保持“成交额 ≈ 价格 × 成交量”的一致性
                volume=bar.volume / ratio,
            )
    return adjusted
