#!/usr/bin/env python3
"""端到端 Demo：多标的等权再平衡（含停牌）→ 撮合 → 双账本 → 三本账对账。

**不联网、不读真实行情、不写仓库外的文件**。数据在内存里合成，账本落在
`runtime/multi_asset.db`（每次运行先删后建，结果可复现）。

这只 Demo 想证明四件引擎行为：

  1. 同日调仓「先卖后买」——回笼现金后再买，不会误触现金底线；
  2. 停牌顺延——T 日的意图遇到 T+1 停牌会带到复牌日，不丢单；
  3. 单票 30% 上限 / 5% 现金底线——由 `core.matcher` 执行，策略不越权；
  4. 三本账一致——流水回放 / 汇总 / 引擎内存账在期末对得上。

用法：

    python3 examples/run_multi_asset_demo.py
    python3 examples/run_multi_asset_demo.py --days 90 --seed 11

退出码：0 = 跑通且对账一致；1 = 对账不一致；2 = 参数错误。
"""

from __future__ import annotations

import argparse
import math
import random
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:            # 支持在任意目录下 `python3 examples/xxx.py`
    sys.path.insert(0, str(ROOT))

import config                                                     # noqa: E402
from core.engine import run_backtest                              # noqa: E402
from core.trading_calendar import is_trading_day                   # noqa: E402
from examples.rebalance_strategy import EqualWeightRebalanceStrategy  # noqa: E402
from ops.reconcile import reconcile                               # noqa: E402
from tdx.protocol import Bar                                      # noqa: E402

CODES = ("600000", "000001", "600519", "300413")
NAMES = {
    "600000": "示例银行",
    "000001": "示例发展",
    "600519": "示例酒业",
    "300413": "示例传媒",
}
SUSPENDED = "300413"
DEFAULT_CASH = 500_000.0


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


def synth_bars(
    dates: list[str],
    *,
    seed: int = 7,
    start_px: float = 20.0,
    phase: float = 0.0,
) -> list[Bar]:
    """合成日线：正弦趋势 + 小噪声。不同标的用不同 seed / phase，制造再平衡机会。"""
    rng = random.Random(seed)
    bars: list[Bar] = []
    for i, d in enumerate(dates):
        wave = 1.0 + 0.12 * math.sin(2 * math.pi * i / 28.0 + phase)
        close = max(start_px * wave * (1 + rng.gauss(0, 0.003)), 0.5)
        o = close * (1 + rng.gauss(0, 0.002))
        h = max(o, close) * (1 + abs(rng.gauss(0, 0.003)))
        low = min(o, close) * (1 - abs(rng.gauss(0, 0.003)))
        vol = 1_500_000 + rng.randint(0, 500_000)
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


def synth_universe(
    dates: list[str],
    *,
    seed: int = 7,
    suspend_from: int = 22,
    suspend_to: int = 32,
) -> dict[str, list[Bar]]:
    """4 只标的；`SUSPENDED` 在 [suspend_from, suspend_to) 区间没有 bar（停牌）。"""
    out: dict[str, list[Bar]] = {}
    for i, code in enumerate(CODES):
        active = dates if code != SUSPENDED else [d for j, d in enumerate(dates)
                                                  if not (suspend_from <= j < suspend_to)]
        out[code] = synth_bars(active, seed=seed + i, phase=i * 0.7, start_px=15.0 + 3.0 * i)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="多标的等权再平衡回测 Demo（不联网）")
    ap.add_argument("--days", type=int, default=80, help="合成交易日数量（默认 80）")
    ap.add_argument("--seed", type=int, default=7, help="随机种子，同种子结果可复现")
    ap.add_argument("--start", default="2025-01-02", help="起始日期 YYYY-MM-DD")
    ap.add_argument("--cash", type=float, default=DEFAULT_CASH, help="初始资金")
    args = ap.parse_args(argv)

    dates = trading_days(date.fromisoformat(args.start), args.days)
    if len(dates) < 40:
        print("交易日不足 40 个，无法演示定期再平衡与停牌顺延", file=sys.stderr)
        return 2
    bars = synth_universe(dates, seed=args.seed)

    db_path = Path(config.DATA_DIR) / "multi_asset.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            side.unlink()

    # 13% × 4 = 52%：让开单票 30% 上限、总仓位 60% 体制上限与 5% 现金底线
    strategy = EqualWeightRebalanceStrategy(list(CODES), target_weight=0.13, rebalance_every=10)
    result = run_backtest(strategy, bars, db_path=db_path, names=NAMES,
                          slippage_bps=5.0, initial_cash=args.cash)
    report = reconcile(db_path, result.account_id)

    print("=" * 66)
    print(f"回测区间  {result.start_date} → {result.end_date}（{result.trading_days} 个交易日）")
    print(f"策略      {strategy.name}  等权 {strategy.target_weight:.0%} × {len(CODES)} 只"
          f"  每 {strategy.rebalance_every} 日调仓")
    print(f"停牌标的  {SUSPENDED}（合成数据第 22–31 个交易日无 bar）")
    print(f"初始资金  {result.initial_equity:,.2f}")
    print(f"期末权益  {result.final_equity:,.2f}   累计收益 {result.total_return:+.2%}"
          f"   最大回撤 {result.max_drawdown:.2%}")
    print(f"成交 {len(result.fills)} 笔   被拒 {len(result.rejected)} 笔"
          f"   费用 + 税 {result.total_cost:,.2f}   已实现盈亏 {result.realized_pnl:,.2f}")
    print("-" * 66)
    print(f"{'交易日':<12}{'方向':<6}{'代码':<8}{'股数':>8}{'成交价':>9}  原因")
    for f in result.fills[:12]:
        print(f"{f['trade_date']:<12}{f['side']:<6}{f['code']:<8}{f['shares']:>8}"
              f"{f['price']:>9.2f}  {f['reason']}")
    if len(result.fills) > 12:
        print(f"... 其余 {len(result.fills) - 12} 笔省略")
    if result.rejected:
        print("-" * 66)
        for r in result.rejected[:5]:
            print(f"被拒 {r['trade_date']} {r['code']} {r['side']} {r['shares']}：{r['reason']}")
    mirror_ok = result.mirror == _book_positions(db_path, result.account_id)
    print("=" * 66)
    print("三本账对账（trades 回放 vs accounts/positions 汇总）")
    print(f"  流水 {report.trades} 笔｜差异 {len(report.diffs)} 处｜结论：{'一致 ✅' if report.ok else '不一致 ❌'}")
    print(f"  引擎内存账 vs 账本持仓：{'一致 ✅' if mirror_ok else '不一致 ❌'}")
    print("=" * 66)
    return 0 if (report.ok and mirror_ok) else 1


def _book_positions(db_path: Path, account_id: str) -> dict[str, int]:
    """只读查账本持仓，用来和引擎 mirror 对照。"""
    import sqlite3

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {
            r[0]: int(r[1])
            for r in conn.execute(
                "SELECT code, shares FROM positions WHERE account_id=? AND shares>0 ORDER BY code",
                (account_id,),
            )
        }
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
