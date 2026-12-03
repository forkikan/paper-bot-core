#!/usr/bin/env python3
"""端到端 Demo：合成 K 线 → 日历 → 指标 → 策略 → 撮合 → 双账本 → 对账。

**不联网、不读真实行情、不写仓库外的文件**。所有数据在内存里合成，账本落在
`runtime/demo.db`（每次运行先删后建，结果可复现）。

跑通这条链意味着这些环节都对得上：

    core.trading_calendar  日期轴是真实交易日（不是「连续 N 天」）
    core.indicators        均线算得出来
    examples.ma_cross_*    策略只产出意图
    core.matcher           T+1、涨跌停、费用、现金底线都过了
    core.ledger            流水 → 汇总，两本账同时更新
    ops.reconcile          回放流水能重建出同样的现金与持仓

    python3 examples/run_demo_backtest.py
    python3 examples/run_demo_backtest.py --days 120 --seed 7

退出码：0 = 跑通且对账一致；1 = 对账不一致（数据链路有问题）。
"""

from __future__ import annotations

import argparse
import math
import random
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:            # 支持在任意目录下 `python3 examples/xxx.py`
    sys.path.insert(0, str(ROOT))

import config                                                     # noqa: E402
from core.engine import run_backtest                              # noqa: E402
from core.trading_calendar import is_trading_day                   # noqa: E402
from examples.ma_cross_strategy import MaCrossStrategy             # noqa: E402
from tdx.protocol import Bar                                       # noqa: E402

CODE = "600000"
NAME = "示例股份"


def trading_days(start: date, n: int) -> list[str]:
    """从 start 往后取 n 个真实交易日（跳过周末与法定节假日）。"""
    out: list[str] = []
    d = start
    guard = 0
    while len(out) < n and guard < n * 3:
        if is_trading_day(d.isoformat(), allow_probe=False):
            out.append(d.isoformat())
        d += timedelta(days=1)
        guard += 1
    return out


def synth_bars(dates: list[str], seed: int = 42, start_px: float = 10.0, period: int = 34) -> list[Bar]:
    """合成日线：正弦趋势 + 随机噪声。

    为什么是正弦而不是随机游走：纯随机游走里双均线几乎不产生信号，Demo 会退化成
    「什么都没发生」。周期取 34 个交易日，80 天的样本里正好有 2 个完整涨跌循环，
    于是必然出现 2 次金叉和 2 次死叉——既够验证「买入 → 持有 → 卖出」整条链，
    又不至于把演示变成高频交易。
    """
    rng = random.Random(seed)
    bars: list[Bar] = []
    for i, d in enumerate(dates):
        wave = 1.0 + 0.14 * math.sin(2 * math.pi * i / period)
        close = start_px * wave * (1 + rng.gauss(0, 0.004))
        close = max(close, 0.5)
        o = close * (1 + rng.gauss(0, 0.003))
        h = max(o, close) * (1 + abs(rng.gauss(0, 0.004)))
        low = min(o, close) * (1 - abs(rng.gauss(0, 0.004)))
        vol = 2_000_000 + rng.randint(0, 800_000)
        bars.append(Bar(
            date=d,
            open=round(o, 2),
            high=round(h, 2),
            low=round(low, 2),
            close=round(close, 2),
            volume=vol,
            amount=round(vol * close, 2),
        ))
    return bars


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="离线端到端回测 Demo（不联网）")
    ap.add_argument("--days", type=int, default=80, help="合成的交易日数量（默认 80）")
    ap.add_argument("--seed", type=int, default=42, help="随机种子，同种子结果可复现")
    ap.add_argument("--start", default="2025-01-02", help="起始日期 YYYY-MM-DD（会顺延到下一个交易日）")
    ap.add_argument("--keep-db", action="store_true", help="保留已有账本，不先删（用于反复观察）")
    args = ap.parse_args(argv)

    db_path = Path(config.DATA_DIR) / "demo.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists() and not args.keep_db:
        db_path.unlink()
    for suffix in ("-wal", "-shm"):                 # sqlite WAL 残留，不删会带进上次的数据
        side = db_path.with_name(db_path.name + suffix)
        if side.exists() and not args.keep_db:
            side.unlink()

    dates = trading_days(date.fromisoformat(args.start), args.days)
    if len(dates) < 30:
        print(f"交易日不足（{len(dates)} 个），无法演示双均线", file=sys.stderr)
        return 2
    bars = synth_bars(dates, seed=args.seed)

    strategy = MaCrossStrategy([CODE], fast=5, slow=20)
    result = run_backtest(
        strategy,
        {CODE: bars},
        db_path=db_path,
        names={CODE: NAME},
        slippage_bps=5.0,
    )

    # ---------------------------------------------------------------- 摘要
    print("=" * 62)
    print(f"回测区间  {result.start_date} → {result.end_date}（{result.trading_days} 个交易日）")
    print(f"策略      {strategy.name}  MA{strategy.fast}/MA{strategy.slow}   标的 {CODE} {NAME}")
    print(f"初始资金  {result.initial_equity:,.2f}")
    print(f"期末权益  {result.final_equity:,.2f}   累计收益 {result.total_return:+.2%}"
          f"   最大回撤 {result.max_drawdown:.2%}")
    print(f"成交 {len(result.fills)} 笔   被拒 {len(result.rejected)} 笔"
          f"   费用 + 税 {result.total_cost:,.2f}   已实现盈亏 {result.realized_pnl:,.2f}")
    if result.non_trading_dates:
        print(f"⚠️  数据里有非交易日 bar：{result.non_trading_dates[:5]}")

    if result.fills:
        print("-" * 62)
        print(f"{'交易日':<12}{'方向':<6}{'股数':>8}{'成交价':>9}{'金额':>12}{'费用':>9}  原因")
        for f in result.fills:
            print(f"{f['trade_date']:<12}{f['side']:<6}{f['shares']:>8}{f['price']:>9.2f}"
                  f"{f['amount']:>12,.2f}{f['fee'] + f['tax']:>9,.2f}  {f['reason']}")
    else:
        print("-" * 62)
        print("整段区间没有产生成交（均线未交叉，或全部被撮合器拒绝）")

    if result.rejected:
        print("-" * 62)
        print("被拒意图（撮合器判定，不入账）：")
        for r in result.rejected[:5]:
            print(f"  {r['trade_date']} {r['side'] or '-'} {r['code']} {r['shares']}：{r['reason']}")
        if len(result.rejected) > 5:
            print(f"  …… 另有 {len(result.rejected) - 5} 笔")

    # ---------------------------------------------------------------- 双账对账
    from ops.reconcile import reconcile

    rep = reconcile(db_path, account_id=result.account_id)

    print("=" * 62)
    print("双账对账（trades 回放 vs accounts/positions 汇总）")
    print(f"  现金   汇总 {rep.cash_book:,.2f}   回放 {rep.cash_replay:,.2f}")
    print(f"  持仓   汇总 {rep.positions_book or '{}'}   回放 {rep.positions_replay or '{}'}")
    mirror_ok = dict(result.mirror) == rep.positions_book
    print(f"  引擎内存账 vs 账本持仓：{'一致' if mirror_ok else f'不一致 {result.mirror}'}")
    if rep.ok and mirror_ok:
        print("  结论：三本账（流水回放 / 汇总 / 引擎内存）全部一致 ✅")
    else:
        print(f"  结论：存在差异 ❌  {[d.detail for d in rep.diffs]}")
    print("=" * 62)
    print(f"账本文件：{db_path}")

    return 0 if (rep.ok and mirror_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
