"""双账对账：把 `trades` 流水**独立回放**一遍，与 `accounts` / `positions` 的汇总比对。

为什么需要它：账本里同时存在两种真相——

* `trades`：append-only 的流水，每一笔都不可改（改了就是篡改历史）；
* `accounts.cash` / `positions.shares`：为了查询快而维护的**汇总缓存**。

汇总只在 `Ledger.apply_trade` 里更新。一旦某次写入中途异常、手工修过库、或有人
绕过 API 直接 UPDATE，汇总就和流水分叉了——此后所有净值、回撤、收益统计都建立在
一个错误的基数上，而且**不会报错**，只会慢慢偏。

本模块只做一件事：从 `initial_cash` 出发把流水加一遍，和汇总比。
**默认只读**，不修任何东西；确认差异后由人来决定怎么补。

用法：

    python3 -m ops.reconcile --db runtime/paper.db
    python3 -m ops.reconcile --db runtime/paper.db --account main --json
    python3 -m ops.reconcile --db runtime/paper.db --as-of 2026-11-27   # 只回放到该日
    python3 -m ops.reconcile --db runtime/paper.db --notify --alert-state runtime/state/alert.json

`--notify` / `--alert-state` 是可选告警钩子：仅在有差异时推送，同一自然日同一账户
只推一次；不传时 CLI 行为逐字不变。退出码：0 = 一致；1 = 有差异；2 = 库/表不可读。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from core.atomic_io import atomic_write_json

__all__ = ["Diff", "Report", "reconcile", "reconcile_and_alert"]

CASH_TOL = 0.01      # 分位以下的浮点误差不算差异
SHARE_TOL = 0        # 股数必须是整数精确相等


@dataclass
class Diff:
    kind: str                 # cash / shares / position_missing / trade_unbalanced / snapshot
    detail: str
    book: float | None = None     # 汇总侧的值
    replay: float | None = None   # 回放侧的值
    delta: float | None = None

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "detail": self.detail,
            "book": self.book,
            "replay": self.replay,
            "delta": self.delta,
        }


@dataclass
class Report:
    ok: bool
    db_path: str
    account_id: str
    as_of: str | None
    trades: int = 0
    diffs: list[Diff] = field(default_factory=list)
    cash_book: float = 0.0
    cash_replay: float = 0.0
    positions_book: dict[str, int] = field(default_factory=dict)
    positions_replay: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "db_path": self.db_path,
            "account_id": self.account_id,
            "as_of": self.as_of,
            "trades": self.trades,
            "cash": {"book": self.cash_book, "replay": self.cash_replay},
            "positions": {"book": self.positions_book, "replay": self.positions_replay},
            "diffs": [d.as_dict() for d in self.diffs],
        }


def _connect(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FileNotFoundError(f"账本不存在：{db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def reconcile(db_path: Path | str, account_id: str = "main", as_of: str | None = None) -> Report:
    """回放流水并与汇总比对。纯只读，不会写库。"""
    path = Path(db_path).expanduser()
    conn = _connect(path)
    try:
        for need in ("accounts", "positions", "trades"):
            if not _has_table(conn, need):
                raise RuntimeError(f"缺少表：{need}（这不像一个账本库）")

        acc = conn.execute(
            "SELECT initial_cash, cash FROM accounts WHERE account_id=?", (account_id,)
        ).fetchone()
        if acc is None:
            raise RuntimeError(f"账本里没有账户 {account_id!r}")

        sql = "SELECT * FROM trades WHERE account_id=?"
        args: list = [account_id]
        if as_of:
            sql += " AND trade_date<=?"
            args.append(as_of)
        sql += " ORDER BY id"
        trades = conn.execute(sql, args).fetchall()

        cash = float(acc["initial_cash"])
        replay: dict[str, int] = {}
        rep = Report(
            ok=True,
            db_path=str(path),
            account_id=account_id,
            as_of=as_of,
            trades=len(trades),
            cash_book=float(acc["cash"]),
        )

        for t in trades:
            shares = int(t["shares"])
            amount = float(t["amount"])
            fee = float(t["fee"])
            tax = float(t["tax"])
            side = str(t["side"]).upper()
            code = str(t["code"])

            # 单笔自洽性：amount 应当 ≈ price * shares（滑点后仍成立）
            expect = round(float(t["price"]) * shares, 2)
            if abs(expect - amount) > max(CASH_TOL, expect * 1e-4):
                rep.diffs.append(Diff(
                    kind="trade_unbalanced",
                    detail=f"trade#{t['id']} {side} {code} amount={amount} 与 price*shares={expect} 不符",
                    book=amount, replay=expect, delta=round(amount - expect, 2),
                ))

            if side == "BUY":
                cash -= amount + fee + tax
                replay[code] = replay.get(code, 0) + shares
            elif side == "SELL":
                cash += amount - fee - tax
                new_qty = replay.get(code, 0) - shares
                if new_qty < 0:
                    rep.diffs.append(Diff(
                        kind="trade_unbalanced",
                        detail=f"trade#{t['id']} SELL {code} 超卖：卖出 {shares} 股但回放持仓仅 {replay.get(code, 0)} 股",
                        book=0, replay=new_qty, delta=new_qty,
                    ))
                    replay[code] = new_qty
                elif new_qty == 0:
                    replay.pop(code, None)
                else:
                    replay[code] = new_qty
            else:
                rep.diffs.append(Diff(
                    kind="trade_unbalanced",
                    detail=f"trade#{t['id']} 未知买卖方向 {side!r}",
                ))

        cash = round(cash, 2)
        rep.cash_replay = cash
        rep.positions_replay = dict(sorted(replay.items()))

        has_later_trades = False
        if as_of:
            later = conn.execute(
                "SELECT 1 FROM trades WHERE account_id=? AND trade_date>? LIMIT 1",
                (account_id, as_of),
            ).fetchone()
            has_later_trades = later is not None

        if has_later_trades:
            # 存在 as_of 之后的成交：accounts/positions 已是最新态，不能拿来硬比历史截面。
            # 若当日存在净值快照，则校验快照现金与回放现金一致。
            if _has_table(conn, "daily_snapshots"):
                snap = conn.execute(
                    "SELECT cash FROM daily_snapshots WHERE account_id=? AND trade_date=?",
                    (account_id, as_of),
                ).fetchone()
                if snap is not None:
                    rep.cash_book = float(snap["cash"])
                    if abs(cash - rep.cash_book) > CASH_TOL:
                        rep.diffs.append(Diff(
                            kind="snapshot",
                            detail=f"as_of={as_of} 快照现金 {rep.cash_book:.2f} vs 回放 {cash:.2f}",
                            book=rep.cash_book, replay=cash, delta=round(rep.cash_book - cash, 2),
                        ))
        else:
            rows = conn.execute(
                "SELECT code, shares FROM positions WHERE account_id=? AND shares>0", (account_id,)
            ).fetchall()
            book_pos = {str(r["code"]): int(r["shares"]) for r in rows}
            rep.positions_book = dict(sorted(book_pos.items()))

            if abs(cash - rep.cash_book) > CASH_TOL:
                rep.diffs.append(Diff(
                    kind="cash",
                    detail=f"现金：汇总 {rep.cash_book:.2f} vs 回放 {cash:.2f}",
                    book=rep.cash_book, replay=cash, delta=round(rep.cash_book - cash, 2),
                ))

            for code in sorted(set(book_pos) | set(replay)):
                b, r = book_pos.get(code, 0), replay.get(code, 0)
                if abs(b - r) > SHARE_TOL:
                    rep.diffs.append(Diff(
                        kind="shares",
                        detail=f"{code} 股数：汇总 {b} vs 回放 {r}",
                        book=b, replay=r, delta=b - r,
                    ))
    finally:
        conn.close()

    rep.ok = not rep.diffs
    return rep


# ---------------------------------------------------------------- 告警钩子（可选）


def reconcile_and_alert(
    db_path: Path | str,
    account_id: str,
    *,
    notify=None,
    state_path: Path | str | None = None,
    today: str | None = None,
) -> dict:
    """对账 + 可选告警。仅差异时推送；同一自然日同一账户只推一次。

    `state_path` 用 `core.atomic_io.atomic_write_json` 落盘，状态损坏时按「没推过」
    处理——多推一条好过永远静音。不传 `notify` 时纯对账，行为与原 `reconcile` 一致。
    """
    rep = reconcile(db_path, account_id)
    day = str(today) if today is not None else time.strftime("%Y-%m-%d")
    out = {
        "ok": rep.ok,
        "account_id": account_id,
        "date": day,
        "alerted": False,
        "diffs": len(rep.diffs),
        "error": "",
    }
    if rep.ok or notify is None:
        return out

    state_file = Path(state_path) if state_path is not None else None
    sent: list[str] = []
    if state_file is not None:
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and str(raw.get("date") or "") == day:
                stored = raw.get("sent")
                sent = [str(x) for x in stored] if isinstance(stored, list) else []
        except (OSError, ValueError, TypeError):
            sent = []                    # 状态坏了按未推过处理
    if account_id in sent:
        return out

    try:
        notify(format_report(rep))
    except Exception as exc:  # noqa: BLE001 —— 通知失败不能把对账结果变成异常
        out["error"] = f"通知失败：{type(exc).__name__}: {exc}"
        return out
    out["alerted"] = True

    if state_file is not None:
        if account_id not in sent:
            sent.append(account_id)
        atomic_write_json(state_file, {"date": day, "sent": sent})
    return out


# ---------------------------------------------------------------- 展示


def format_report(rep: Report) -> str:
    lines = [
        f"对账报告  账户={rep.account_id}  库={rep.db_path}"
        + (f"  as_of={rep.as_of}" if rep.as_of else ""),
        f"  流水 {rep.trades} 笔｜现金 汇总 {rep.cash_book:.2f} / 回放 {rep.cash_replay:.2f}",
        f"  持仓 汇总 {len(rep.positions_book)} 只 / 回放 {len(rep.positions_replay)} 只",
    ]
    if rep.ok:
        lines.append("  结论：一致 ✅")
        return "\n".join(lines)

    lines.append(f"  结论：发现 {len(rep.diffs)} 处差异 ❌")
    for d in rep.diffs:
        delta = "" if d.delta is None else f"（差 {d.delta:+.2f}）" if isinstance(d.delta, float) else f"（差 {d.delta:+d}）"
        lines.append(f"    · [{d.kind}] {d.detail}{delta}")
    lines.append("  提示：本命令只读。确认差异来源后再决定补流水还是重建汇总。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="双账只读对账：trades 回放 vs accounts/positions 汇总")
    ap.add_argument("--db", required=True, help="账本 sqlite 路径")
    ap.add_argument("--account", default="main", help="账户 id（默认 main）")
    ap.add_argument("--as-of", default=None, help="只回放该交易日（含）之前的流水，YYYY-MM-DD")
    ap.add_argument("--json", action="store_true", help="输出 JSON 而不是文本报告")
    ap.add_argument("--notify", action="store_true", help="有差异时推送告警（默认不推送）")
    ap.add_argument("--alert-state", default=None, help="告警去重状态文件（配 --notify 使用）")
    args = ap.parse_args(argv)

    try:
        if args.notify:
            from notify import kook

            def _notify(text: str) -> dict:
                return kook.send_text(text, dry_run=False)

            outcome = reconcile_and_alert(
                args.db, args.account,
                notify=_notify, state_path=args.alert_state,
            )
            print(json.dumps(outcome, ensure_ascii=False, indent=2) if args.json
                  else f"对账 {'一致' if outcome['ok'] else '有差异'}｜告警 {'已推送' if outcome['alerted'] else '未推送'}")
            return 0 if outcome["ok"] else 1

        rep = reconcile(args.db, args.account, args.as_of)
    except (FileNotFoundError, RuntimeError, sqlite3.Error) as exc:
        print(f"对账无法执行：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(rep.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_report(rep))
    return 0 if rep.ok else 1


if __name__ == "__main__":
    sys.exit(main())
