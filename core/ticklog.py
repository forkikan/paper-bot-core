"""盘中报价流水：把「当时看得到的价格」留下来。

回测只能看到日线（甚至只有收盘价），而任何盘中触发的规则——止损、止盈、
回撤保护——都发生在 tick 层。日线回答不了「触发点在哪、触发后有没有被打回」。

所以这里只做一件事：每个 tick 把关注代码的现价/涨跌/盘口/换手写一行 JSONL。
不判断、不采样、不聚合——留原始数据，怎么用等有样本了再说。

三条硬约束：
  1. 落在 `config.DATA_DIR`（数据盘），绝不写系统盘；
  2. 任何异常都吞掉并只打印一行——记流水失败绝不能影响下单；
  3. 只记交易时段，收盘后进程还在跑但那时候的价格没有信息。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Mapping

import config


def _path(trade_date: str) -> Path:
    return config.TICKS_DIR / f"ticks_{trade_date}.jsonl"


def _row(code: str, q: Any) -> list:
    """一行一只：[现价, 涨跌幅, 买一量, 卖一量, 换手]。"""
    return [
        round(float(getattr(q, "price", 0.0) or 0.0), 3),
        round(float(getattr(q, "change_pct", 0.0) or 0.0), 4),
        int((getattr(q, "bid_vols", None) or [0])[0] or 0),
        int((getattr(q, "ask_vols", None) or [0])[0] or 0),
        None if getattr(q, "turnover_rate", None) is None else round(float(q.turnover_rate), 2),
    ]


def record(
    trade_date: str,
    now_str: str,
    quotes: Mapping[str, Any],
    held: Mapping[str, list[str]] | None = None,
) -> bool:
    """写一行。返回是否写入，异常一律吞掉。"""
    if not config.TICK_LOG or not quotes:
        return False
    try:
        payload = {
            "ts": now_str[11:19] if len(now_str) >= 19 else now_str,
            "q": {code: _row(code, q) for code, q in quotes.items() if getattr(q, "price", 0) > 0},
            "hold": {k: sorted(v) for k, v in (held or {}).items() if v},
        }
        if not payload["q"]:
            return False
        config.TICKS_DIR.mkdir(parents=True, exist_ok=True)
        with _path(trade_date).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        return True
    except Exception as exc:  # noqa: BLE001 - 记流水失败不能影响下单
        print(f"[paper-bot-core] ticklog skip: {exc}")
        return False


def prune(today: str | None = None) -> int:
    """删掉超过 TICK_LOG_KEEP_DAYS 的流水，返回删除个数。只在 EOD 调一次。"""
    keep = int(config.TICK_LOG_KEEP_DAYS)
    if keep <= 0 or not config.TICKS_DIR.exists():
        return 0
    try:
        cutoff = (date.fromisoformat(today) if today else date.today()) - timedelta(days=keep)
    except ValueError:
        return 0
    removed = 0
    for p in config.TICKS_DIR.glob("ticks_*.jsonl"):
        stamp = p.stem.replace("ticks_", "")
        try:
            if date.fromisoformat(stamp) < cutoff:
                p.unlink()
                removed += 1
        except ValueError:
            continue
    return removed


def stats(trade_date: str) -> dict:
    """一次行数与字节数，用来确认落盘真的在工作（运维用）。"""
    p = _path(trade_date)
    if not p.exists():
        return {"date": trade_date, "lines": 0, "kb": 0}
    lines = 0
    with p.open("rb") as fh:
        for _ in fh:
            lines += 1
    return {"date": trade_date, "lines": lines, "kb": round(p.stat().st_size / 1024, 1)}
