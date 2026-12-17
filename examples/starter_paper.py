#!/usr/bin/env python3
"""新手起步模板：锁 → 交易日历 → 行情/熔断 → 自定义策略 → 撮合入账 → 对账 → 通知。

设计目的：把 `paper-bot-core` 的核心工程积木串成一条可直接挂进 crontab 的单日模拟盘闭环。
你只需要改下面的 `decide_orders()`，无需改动 `core/`、`data/` 或 `ops/`。

默认完全离线（内置示例盘口 + dry-run 通知），克隆后可直接运行体验：

    python3 examples/starter_paper.py
    python3 examples/starter_paper.py --online --codes 600000,510300
    python3 examples/starter_paper.py --online --codes 600000 --notify

退出码：0 = 跑通且对账一致；1 = 对账失败；2 = 行情门禁熔断（Fail-Closed）。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from core.ledger import ACCOUNT_MAIN, Ledger  # noqa: E402
from core.matcher import AccountState, OrderRequest, match_order  # noqa: E402
from core.trading_calendar import is_trading_day  # noqa: E402
from data.quote import Quote, fetch_quotes_with_audit  # noqa: E402
from data.resilience import DataAudit, FailClosedGate  # noqa: E402
from notify.webhook import send_text  # noqa: E402
from ops.guard import FileLockGuard  # noqa: E402
from ops.reconcile import reconcile  # noqa: E402

_CN_TZ = timezone(timedelta(hours=8))


def _cn_now() -> datetime:
    return datetime.now(_CN_TZ)


def _sample_quotes(codes: list[str], now_iso: str) -> tuple[dict[str, Quote], DataAudit]:
    """离线演示用的静态五档盘口（不联网）。"""
    quotes: dict[str, Quote] = {}
    for idx, code in enumerate(codes):
        px = round(10.0 + idx * 2.5, 2)
        quotes[code] = Quote(
            code=code,
            name=f"示例标的{idx + 1}",
            market=1 if code.startswith(("5", "6")) else 0,
            asset_type="etf" if code.startswith(("51", "58", "15")) else "stock",
            t_plus_0=False,
            price=px,
            last_close=round(px * 0.99, 2),
            open=round(px * 0.995, 2),
            high=round(px * 1.01, 2),
            low=round(px * 0.985, 2),
            volume=150_000,
            amount=px * 150_000 * 100,
            bids=[round(px - 0.01 * i, 2) for i in range(5)],
            asks=[round(px + 0.01 * i, 2) for i in range(5)],
            bid_vols=[50_000] * 5,
            ask_vols=[50_000] * 5,
            ts=now_iso,
            source="offline_sample",
        )
    audit = DataAudit.from_batch(
        trade_date=now_iso[:10],
        primary_source="offline_sample",
        actual_sources=["offline_sample"] * len(quotes),
        expected=len(codes),
        ok=len(quotes),
    )
    return quotes, audit


# =====================================================================
# 把这里替换成你自己的策略逻辑（仅产出 OrderRequest 意图，不直接改账本）
# =====================================================================
def decide_orders(state: AccountState, quotes: dict[str, Quote]) -> list[OrderRequest]:
    """示例占位策略：空仓时试买第一只标的 100 股，已有持仓则不动。"""
    if state.positions or not quotes:
        return []
    first_code = next(iter(quotes))
    return [
        OrderRequest(
            code=first_code,
            side="BUY",
            shares=100,
            strategy_tag="starter_demo",
            rule_reason="空仓试买一手（请替换为你自己的规则）",
        )
    ]


def run_once(
    *,
    codes: list[str],
    db_path: Path,
    online: bool = False,
    force: bool = False,
    do_notify: bool = False,
    now: datetime | None = None,
) -> int:
    cn_now = now or _cn_now()
    trade_date = cn_now.strftime("%Y-%m-%d")
    now_str = cn_now.strftime("%Y-%m-%d %H:%M:%S")

    # 1. 非阻塞文件锁：防 cron 定时任务重入双跑
    lock_path = Path(config.DATA_DIR) / "state" / "starter_paper.lock"
    with FileLockGuard(lock_path, tag="starter_paper") as lock:
        if not lock.acquired:
            print("[starter] 另一轮任务正在运行，本轮安全跳过")
            return 0

        # 2. 交易日历检查（默认跳过周末与法定节假日）
        if not force and not is_trading_day(trade_date, allow_probe=online):
            print(f"[starter] {trade_date} 非交易日，跳过（加 --force 可强制演练）")
            return 0

        # 3. 加载账本并执行幂等 T+1 解锁
        ledger = Ledger(db_path=db_path)
        ledger.rollover_t1(trade_date)
        state = ledger.load_account_state(ACCOUNT_MAIN)

        # 4. 获取行情 + Fail-Closed 数据门禁
        gate = FailClosedGate(fail_ratio=0.5)
        if online:
            quotes, audit = fetch_quotes_with_audit(codes, trade_date=trade_date, gate=gate)
        else:
            quotes, audit = _sample_quotes(codes, cn_now.isoformat(timespec="seconds"))
            # 离线演练默认使用合法交易时段时间戳，避免非盘中运行被撮合时段闸门拦截
            now_str = f"{trade_date} 14:50:00"

        print(f"[starter] 行情审计：{audit.badge()}")
        if not audit.healthy:
            print(f"[starter] 行情门禁触发 Fail-Closed（{audit.degrade_reason}），本轮中止决策")
            return 2

        # 5. 运行策略 → 撮合器硬风控裁决 → 原子入账
        intents = decide_orders(state, quotes)
        filled_lines: list[str] = []
        for order in intents:
            m = match_order(order, quotes.get(order.code), state, now_str, quotes_map=quotes)
            if m.ok:
                pnl = ledger.apply_trade(ACCOUNT_MAIN, m, order, trade_date=trade_date)
                state = ledger.load_account_state(ACCOUNT_MAIN)
                filled_lines.append(
                    f"{m.side} {m.code}({m.name}) {m.shares}股 @ {m.fill_price:.2f} "
                    f"费用={m.fee + m.tax:.2f} 盈亏={pnl:+.2f}"
                )
            else:
                print(f"[starter] 拒单 {order.side} {order.code} {order.shares}股：{m.reason}")

        # 6. 落当日净值快照 + 只读双账本对账
        snap = ledger.record_daily_snapshot(trade_date, ACCOUNT_MAIN, quotes)
        rep = reconcile(db_path, account_id=ACCOUNT_MAIN)

        summary = (
            f"starter_paper | {trade_date} | 净值 ¥{snap['equity']:,.2f} "
            f"(现金 ¥{snap['cash']:,.2f} / 持仓 {len(state.positions)}只) | "
            f"成交 {len(filled_lines)}笔 | 对账 {'OK' if rep.ok else 'DIFF'}"
        )
        print(f"[starter] {summary}")
        for line in filled_lines:
            print(f"  - {line}")

        # 7. 可选 Webhook 通知（默认尊重 PBC_DRY_RUN=true，不外发）
        if do_notify:
            body = "\n".join([summary, *filled_lines]) if filled_lines else summary
            res = send_text(body, title=f"模拟盘日报 {trade_date}")
            print(f"[starter] 通知结果：{res}")

        if not rep.ok:
            print(f"[starter] 对账存在差异：{[d.detail for d in rep.diffs]}", file=sys.stderr)
            return 1
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="paper-bot-core 新手起步模板（单日模拟盘闭环）")
    ap.add_argument("--codes", default="600000,510300", help="逗号分隔的股票/ETF 代码")
    ap.add_argument("--db", default=None, help="账本 SQLite 路径（默认 runtime/starter_paper.db）")
    ap.add_argument("--online", action="store_true", help="联网拉取实时行情（默认离线示例盘口）")
    ap.add_argument("--force", action="store_true", help="忽略非交易日检查，强制跑一轮")
    ap.add_argument("--notify", action="store_true", help="调用 notify.webhook（受 PBC_DRY_RUN 控制）")
    args = ap.parse_args(argv)

    codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    db_path = Path(args.db) if args.db else Path(config.DATA_DIR) / "starter_paper.db"
    return run_once(
        codes=codes,
        db_path=db_path,
        online=args.online,
        force=args.force,
        do_notify=args.notify,
    )


if __name__ == "__main__":
    sys.exit(main())
