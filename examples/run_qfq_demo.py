#!/usr/bin/env python3
"""端到端 Demo：合成 `.day` → 前复权 → 回测，对比不复权 / 前复权结果。

**不联网、不读真实行情**。全部在临时目录完成：先合成一根带 10 送 10 除权跳空的
日线并写成通达信 32 字节 `.day` 文件，读回后用 `XdxrEvent` 做前复权，再分别把
「原始日线」和「前复权日线」喂给同一个双均线策略跑回测。

链路：

    tdx.store.write_day_file  →  tdx.store.read_day_file
    →  tdx.adjust.qfq_bars  →  core.engine.run_backtest

为什么值得对比：10 送 10 让股价从 ~20 直接跳到 ~10，不复权数据里这是一次 -50%
的「暴跌」，均线会误判成死叉；前复权把除权日之前的价格按 0.5 缩放，跳空消失，
信号才反映真实的供需变化。**除权不是跌停**——这是散户最容易踩的坑之一。

用法：

    python3 examples/run_qfq_demo.py
    python3 examples/run_qfq_demo.py --days 70

退出码：0 = 链路跑通且两次回测对账均一致；1 = 对账失败；2 = 参数错误。
"""

from __future__ import annotations

import argparse
import math
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.engine import run_backtest                              # noqa: E402
from examples.ma_cross_strategy import MaCrossStrategy             # noqa: E402
from examples.run_multi_asset_demo import trading_days            # noqa: E402
from ops.reconcile import reconcile                               # noqa: E402
from tdx.adjust import qfq_bars                                   # noqa: E402
from tdx.protocol import Bar, XdxrEvent                           # noqa: E402
from tdx.store import read_day_file, write_day_file               # noqa: E402

CODE = "600000"
NAME = "示例股份"
EX_INDEX = 30          # 除权发生在第 30 个交易日（0 基）


def synth_split_bars(dates: list[str], *, ex_index: int = EX_INDEX) -> list[Bar]:
    """合成带 10 送 10 跳空的日线：除权前 ~20，除权日起 ~10。"""
    if not 2 <= ex_index < len(dates) - 5:
        raise ValueError("ex_index 必须留出除权前后的样本")
    bars: list[Bar] = []
    for i, d in enumerate(dates):
        wave = 0.6 * math.sin(2 * math.pi * i / 12.0)
        if i < ex_index:
            close = 20.0 + 0.04 * i + wave          # 除权前：20 上下缓慢走高
        else:
            close = 10.0 + 0.04 * (i - ex_index) + wave   # 除权后：腰斩后再缓慢走高
        close = max(round(close, 2), 0.5)
        o = round(max(close * (1 + 0.004 * math.sin(i)), 0.5), 2)
        high = round(max(o, close) * 1.006, 2)
        low = round(min(o, close) * 0.994, 2)
        vol = 1_000_000 + i * 5_000
        bars.append(Bar(date=d, open=o, high=high, low=low, close=close,
                        volume=float(vol), amount=round(vol * close, 2)))
    return bars


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="本地合成 .day + 前复权回测 Demo（不联网）")
    ap.add_argument("--days", type=int, default=70, help="合成交易日数量（默认 70）")
    ap.add_argument("--start", default="2025-01-02", help="起始日期 YYYY-MM-DD")
    args = ap.parse_args(argv)

    dates = trading_days(date.fromisoformat(args.start), args.days)
    if len(dates) < args.days or args.days < 40:
        print("交易日不足，无法演示除权前后各 5 根以上的样本", file=sys.stderr)
        return 2

    raw_bars = synth_split_bars(dates)
    ex_date = dates[EX_INDEX]
    event = XdxrEvent(ex_date, 1, songzhuangu=10.0)   # 每 10 股送 10 → ratio 0.5

    with tempfile.TemporaryDirectory(prefix="paper-bot-qfq-") as td:
        root = Path(td)
        day_file = root / "vipdoc" / "sh" / "lday" / f"sh{CODE}.day"
        write_day_file(day_file, raw_bars, dp=2)       # 原子落盘 + 自建目录
        loaded = read_day_file(day_file, code=CODE)    # 从二进制读回，不是内存透传
        adjusted = qfq_bars(loaded, [event])

        if len(loaded) != len(raw_bars) or len(adjusted) != len(raw_bars):
            print(".day round-trip 或复权结果长度异常", file=sys.stderr)
            return 1

        results = {}
        for label, series in (("不复权", loaded), ("前复权", adjusted)):
            strategy = MaCrossStrategy([CODE], fast=3, slow=8)
            result = run_backtest(
                strategy, {CODE: series},
                db_path=root / f"{label}.db",
                names={CODE: NAME},
                slippage_bps=0.0,
                initial_cash=200_000.0,
            )
            report = reconcile(root / f"{label}.db", result.account_id)
            results[label] = (result, report.ok)

    raw_result, raw_ok = results["不复权"]
    adj_result, adj_ok = results["前复权"]

    before = loaded[EX_INDEX - 1].close
    after = loaded[EX_INDEX].close
    adj_before = adjusted[EX_INDEX - 1].close
    adj_after = adjusted[EX_INDEX].close

    print("=" * 68)
    print(f"本地合成 .day + 前复权回测闭环   标的 {CODE} {NAME}")
    print(f"交易日 {len(loaded)} 根｜除权日 {ex_date}（10 送 10，ratio=0.5）")
    print("-" * 68)
    print(f"{'':<10}{'除权前':>12}{'除权日':>12}{'跳空':>12}")
    print(f"{'不复权':<10}{before:>12.2f}{after:>12.2f}{(after / before - 1):>11.1%}")
    print(f"{'前复权':<10}{adj_before:>12.2f}{adj_after:>12.2f}{(adj_after / adj_before - 1):>11.1%}")
    print("-" * 68)
    for label in ("不复权", "前复权"):
        result, ok = results[label]
        print(f"{label}  成交 {len(result.fills):>2} 笔｜被拒 {len(result.rejected):>2} 笔"
              f"｜期末权益 {result.final_equity:>12,.2f}"
              f"｜累计收益 {result.total_return:>+7.2%}｜对账 {'✅' if ok else '❌'}")
    print("=" * 68)
    print("注：跳空是股本变化，不是价格暴跌；前复权把历史价按同一比例缩放后再算信号。")
    return 0 if raw_ok and adj_ok else 1


if __name__ == "__main__":
    sys.exit(main())
