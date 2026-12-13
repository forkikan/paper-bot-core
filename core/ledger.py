"""SQLite 模拟盘账本。

两本账里的「表侧」：`accounts` / `positions` 是**汇总**，`trades` 是 append-only 的
**流水**。流水是唯一真相源——汇总表可以按流水重建（见 `ops/reconcile.py`），流水
本身绝不修改、绝不删除。

写库走 SQLite WAL + 每笔成交一个事务：进程被杀最多丢「正在写的那一笔」，不会出现
「现金扣了、持仓没加」的半笔账。

T+1 约束：A 股股票 / 场内基金当日买入次日才可卖，体现在 `positions.sellable_shares`
上——买入时只有 T+0 品种才把新股数计入可卖，其余等 `rollover_t1()`（每个交易日
开盘前调一次）按流水解锁「`trade_date` 之前」买入的部分，当日新买与当日加仓仍锁定。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
from typing import Iterator

import config
from core.matcher import AccountState, MatchResult, OrderRequest, PositionState
from data.quote import Quote

ACCOUNT_MAIN = "main"
DEFAULT_ACCOUNTS: tuple[tuple[str, str], ...] = (
    (ACCOUNT_MAIN, "主账本"),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Ledger:
    def __init__(
        self,
        db_path: Path | str | None = None,
        accounts: list[tuple[str, str]] | None = None,
        initial_cash: float | None = None,
    ) -> None:
        """`accounts` 为 (account_id, 名称) 列表，缺省只有主账本；传了就追加建账。
        `initial_cash` 缺省取 `config.INITIAL_CASH`。"""
        self.initial_cash = float(config.INITIAL_CASH if initial_cash is None else initial_cash)
        self.db_path = Path(db_path or config.DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._accounts = list(DEFAULT_ACCOUNTS) + [a for a in (accounts or []) if a not in DEFAULT_ACCOUNTS]
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """一次操作一个连接，用完必然关闭。

        这里不能用 `with sqlite3.connect(...) as conn:`：sqlite3 连接的上下文管理器
        只提交/回滚事务，**不关闭连接**。在长跑进程里那等于每次读账都漏一个 fd，
        几天后就会撞上 `Too many open files`——而且报错点在文件句柄，跟账本毫无
        关系，极难定位。所以包一层，finally 里显式 close。

        语义与 `with conn` 一致：正常退出提交，异常回滚。`with` 内部 `return` 触发
        的是 GeneratorExit，此时不该回滚（只读查询本来也没事务），直接关闭即可。
        """
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        try:
            yield conn
        except GeneratorExit:
            raise
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    initial_cash REAL NOT NULL,
                    cash REAL NOT NULL,
                    high_water_mark REAL NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS positions (
                    account_id TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    asset_type TEXT NOT NULL,
                    t_plus_0 INTEGER NOT NULL DEFAULT 0,
                    shares INTEGER NOT NULL,
                    sellable_shares INTEGER NOT NULL,
                    avg_cost REAL NOT NULL,
                    stop_loss REAL NOT NULL DEFAULT 0,
                    memory_high REAL NOT NULL DEFAULT 0,
                    entry_date TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account_id, code)
                );
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    side TEXT NOT NULL,
                    shares INTEGER NOT NULL,
                    price REAL NOT NULL,
                    amount REAL NOT NULL,
                    fee REAL NOT NULL,
                    tax REAL NOT NULL,
                    slippage_bps REAL NOT NULL,
                    strategy_tag TEXT NOT NULL DEFAULT '',
                    rule_reason TEXT NOT NULL DEFAULT '',
                    realized_pnl REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS daily_snapshots (
                    trade_date TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    equity REAL NOT NULL,
                    cash REAL NOT NULL,
                    market_value REAL NOT NULL,
                    day_return REAL NOT NULL DEFAULT 0,
                    cum_return REAL NOT NULL DEFAULT 0,
                    drawdown REAL NOT NULL DEFAULT 0,
                    profit_cushion_30d REAL NOT NULL DEFAULT 0,
                    benchmark_nav REAL NOT NULL DEFAULT 1.0,
                    PRIMARY KEY (trade_date, account_id)
                );
                CREATE TABLE IF NOT EXISTS regime_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    regime TEXT NOT NULL,
                    max_exposure REAL NOT NULL,
                    severity INTEGER NOT NULL DEFAULT 1,
                    confirmed INTEGER NOT NULL DEFAULT 1,
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    source TEXT NOT NULL DEFAULT 'rule',
                    raw_output TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS ledger_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            for acc_id, acc_name in self._accounts:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO accounts (account_id, name, initial_cash, cash, high_water_mark, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (acc_id, acc_name, self.initial_cash, self.initial_cash, self.initial_cash, now),
                )

    # ------------------------------------------------------------ 仓位体制
    # 「体制」= 当前允许的总仓位上限。由上层引擎判定后写入，撮合器在买入时读取；
    # 账本只存不算，默认 NEUTRAL。

    def get_latest_regime(self) -> tuple[str, float]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT regime, max_exposure FROM regime_history WHERE confirmed=1 ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row:
                return str(row["regime"]), float(row["max_exposure"])
        return "NEUTRAL", config.REGIME_CAP["NEUTRAL"]

    def record_regime(
        self,
        trade_date: str,
        regime: str,
        max_exposure: float,
        severity: int = 1,
        confirmed: bool = True,
        evidence: list | None = None,
        source: str = "rule",
        raw_output: str = "",
        ts: str | None = None,
    ) -> None:
        now = ts or _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO regime_history (ts, trade_date, regime, max_exposure, severity, confirmed, evidence_json, source, raw_output)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    trade_date,
                    regime,
                    max_exposure,
                    int(severity),
                    1 if confirmed else 0,
                    json.dumps(evidence or [], ensure_ascii=False),
                    source,
                    raw_output,
                ),
            )

    # ------------------------------------------------------------ 读

    def list_accounts(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM accounts ORDER BY account_id").fetchall()
        return [dict(r) for r in rows]

    def list_trades(self, account_id: str, side: str | None = None) -> list[dict]:
        """按入账顺序（id 升序）返回成交流水。报表 / 对账 / 回放都用这一份。"""
        sql = "SELECT * FROM trades WHERE account_id=?"
        args: list = [account_id]
        if side:
            sql += " AND side=?"
            args.append(side.upper())
        with self._connect() as conn:
            rows = conn.execute(sql + " ORDER BY id", args).fetchall()
        return [dict(r) for r in rows]

    def load_account_state(self, account_id: str) -> AccountState:
        regime, regime_cap = self.get_latest_regime()
        with self._connect() as conn:
            acc = conn.execute(
                "SELECT * FROM accounts WHERE account_id=?", (account_id,)
            ).fetchone()
            if not acc:
                raise KeyError(f"Unknown account: {account_id}")
            rows = conn.execute(
                "SELECT * FROM positions WHERE account_id=? AND shares > 0", (account_id,)
            ).fetchall()
        positions: dict[str, PositionState] = {}
        for r in rows:
            positions[r["code"]] = PositionState(
                code=r["code"],
                name=r["name"],
                asset_type=r["asset_type"],
                t_plus_0=bool(r["t_plus_0"]),
                shares=int(r["shares"]),
                sellable_shares=int(r["sellable_shares"]),
                avg_cost=float(r["avg_cost"]),
                stop_loss=float(r["stop_loss"]),
                memory_high=float(r["memory_high"]),
                entry_date=r["entry_date"],
            )
        return AccountState(
            account_id=account_id,
            cash=float(acc["cash"]),
            initial_cash=float(acc["initial_cash"]),
            positions=positions,
            regime=regime,
            regime_cap=regime_cap,
        )

    # ------------------------------------------------------------ 写

    def apply_trade(
        self,
        account_id: str,
        match: MatchResult,
        order: OrderRequest,
        trade_date: str,
        ts: str | None = None,
        stop_loss: float = 0.0,
    ) -> float:
        """Persist a matched trade atomically. Returns realized_pnl."""
        if not match.ok:
            raise ValueError(f"Cannot apply failed match: {match.reason}")
        if match.side not in ("BUY", "SELL"):
            raise ValueError(f"Invalid match side: {match.side!r}")
        if int(match.shares) <= 0:
            raise ValueError(f"Invalid match shares: {match.shares}")
        for fname, fval in (
            ("fill_price", match.fill_price),
            ("amount", match.amount),
            ("fee", match.fee),
            ("tax", match.tax),
        ):
            if not math.isfinite(fval) or fval < 0:
                raise ValueError(f"Invalid {fname}: {fval!r}")
        if match.fill_price <= 0:
            raise ValueError(f"Invalid fill_price: {match.fill_price!r}")
        now = ts or _now_iso()
        realized_pnl = 0.0

        with self._connect() as conn:
            acc = conn.execute(
                "SELECT cash FROM accounts WHERE account_id=?", (account_id,)
            ).fetchone()
            if not acc:
                raise KeyError(f"Unknown account: {account_id}")
            cash = float(acc["cash"])
            pos = conn.execute(
                "SELECT * FROM positions WHERE account_id=? AND code=?",
                (account_id, match.code),
            ).fetchone()

            if match.side == "BUY":
                new_cash = round(cash - match.amount - match.fee, 2)
                if new_cash < 0:
                    raise ValueError(
                        f"BUY 现金不足拒绝：{match.code} 需要 {match.amount + match.fee:.2f} > 可用现金 {cash:.2f}"
                        f"（调用方与账本已分叉，本笔不入账，请对账）"
                    )
                add_sellable = match.shares if match.t_plus_0 else 0
                if pos:
                    old_shares = int(pos["shares"])
                    old_cost = float(pos["avg_cost"])
                    new_shares = old_shares + match.shares
                    new_avg = (old_shares * old_cost + match.amount + match.fee) / new_shares
                    new_sellable = int(pos["sellable_shares"]) + add_sellable
                    new_sl = stop_loss if stop_loss > 0 else float(pos["stop_loss"])
                    new_mem = max(float(pos["memory_high"]), match.fill_price)
                    conn.execute(
                        """
                        UPDATE positions SET
                            name=?, asset_type=?, t_plus_0=?, shares=?, sellable_shares=?,
                            avg_cost=?, stop_loss=?, memory_high=?, updated_at=?
                        WHERE account_id=? AND code=?
                        """,
                        (
                            match.name,
                            match.asset_type,
                            1 if match.t_plus_0 else 0,
                            new_shares,
                            new_sellable,
                            round(new_avg, 4),
                            new_sl,
                            new_mem,
                            now,
                            account_id,
                            match.code,
                        ),
                    )
                else:
                    avg_cost = (match.amount + match.fee) / match.shares
                    conn.execute(
                        """
                        INSERT INTO positions (
                            account_id, code, name, asset_type, t_plus_0, shares, sellable_shares,
                            avg_cost, stop_loss, memory_high, entry_date, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            account_id,
                            match.code,
                            match.name,
                            match.asset_type,
                            1 if match.t_plus_0 else 0,
                            match.shares,
                            add_sellable,
                            round(avg_cost, 4),
                            stop_loss,
                            match.fill_price,
                            trade_date,
                            now,
                        ),
                    )
            else:
                if not pos:
                    raise ValueError(f"Missing position for SELL: {match.code}")
                old_shares = int(pos["shares"])
                old_cost = float(pos["avg_cost"])
                # 账本是最后一道防线。调用方可能绕过撮合器、直接构造 MatchResult(ok=True)
                # 按收盘价入账，撮合器里的可卖 / 持仓校验在那条路径上不起作用；这里不拦，
                # 「卖 1000 股而只持 100 股」就会按 1000 股记现金、再把持仓整条删掉——
                # 账本凭空多出现金，权益虚高，而权益正是仓位上限的输入。
                if match.shares > old_shares:
                    raise ValueError(
                        f"SELL 超卖拒绝：{match.code} 卖出 {match.shares} 股 > 持仓 {old_shares} 股"
                        f"（调用方与账本已分叉，本笔不入账，请对账）"
                    )
                old_sellable = int(pos["sellable_shares"])
                if not match.t_plus_0 and match.shares > old_sellable:
                    raise ValueError(
                        f"SELL 违反 T+1 拒绝：{match.code} 卖出 {match.shares} 股 > 可卖 {old_sellable} 股"
                        f"（t_plus_0=False）"
                    )
                new_shares = old_shares - match.shares
                new_sellable = max(0, old_sellable - match.shares)
                new_cash = round(cash + match.amount - match.fee - match.tax, 2)
                realized_pnl = round((match.fill_price - old_cost) * match.shares - match.fee - match.tax, 2)
                if new_shares <= 0:
                    conn.execute(
                        "DELETE FROM positions WHERE account_id=? AND code=?",
                        (account_id, match.code),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE positions SET shares=?, sellable_shares=?, updated_at=?
                        WHERE account_id=? AND code=?
                        """,
                        (new_shares, new_sellable, now, account_id, match.code),
                    )

            conn.execute("UPDATE accounts SET cash=? WHERE account_id=?", (new_cash, account_id))
            conn.execute(
                """
                INSERT INTO trades (
                    account_id, ts, trade_date, code, name, side, shares, price, amount,
                    fee, tax, slippage_bps, strategy_tag, rule_reason, realized_pnl
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    now,
                    trade_date,
                    match.code,
                    match.name,
                    match.side,
                    match.shares,
                    match.fill_price,
                    match.amount,
                    match.fee,
                    match.tax,
                    match.slippage_bps,
                    order.strategy_tag,
                    order.rule_reason,
                    realized_pnl,
                ),
            )
        return realized_pnl

    def update_position_stops(self, account_id: str, code: str, stop_loss: float, memory_high: float) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE positions SET stop_loss=?, memory_high=?, updated_at=? WHERE account_id=? AND code=?",
                (stop_loss, memory_high, now, account_id, code),
            )

    def rollover_t1(self, trade_date: str) -> None:
        """开盘前（SOD）解锁 `trade_date` **之前**买入的 T+1 持仓，当日新买与当日加仓保持锁定。

        旧实现是 `UPDATE positions SET sellable_shares=shares`，两个洞：

        1. **盘中误调即穿仓**：只要有人在交易时段（或补跑脚本里）调一次，当日刚买的
           T+1 持仓立刻变成可卖——T+1 被穿成 T+0，且不报错；
        2. **幂等只靠水位**：靠 `ledger_meta.last_rollover_date` 拦住同日重复调用。
           水位与解锁不在同一个可自愈的判据里，一旦「水位写进去了、解锁没落全」，
           之后同日的任何一次调用都会直接 return，漏解锁永远补不回来。

        新实现不再猜「今天该不该解锁」，而是**按流水算可解锁量**：

            可解锁量 = shares - 当日及以后买入的股数（该账户该标的 BUY 流水求和）

        再与现有 `sellable_shares` 取大（只增不减），因此：

        * 当日新开仓（`entry_date == trade_date`）与当日加仓部分天然保持锁定；
        * 同日重复调用天然幂等，且能自愈历史上的漏解锁（不需要水位）；
        * `t_plus_0=1` 的品种不受 T+1 约束，仍一次性全解锁。

        宁可少解锁也不要多解锁：早解锁会让账本允许一笔本该被拒的卖出，晚解锁只是
        少一次可卖机会，第二天自然恢复。
        """
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE positions
                SET sellable_shares = MAX(
                        sellable_shares,
                        MAX(0, shares - COALESCE(
                            (SELECT SUM(t.shares) FROM trades t
                              WHERE t.account_id = positions.account_id
                                AND t.code = positions.code
                                AND t.side = 'BUY'
                                AND t.trade_date >= ?), 0))
                    ),
                    updated_at = ?
                WHERE t_plus_0 = 0
                  AND entry_date < ?
                  AND sellable_shares < MAX(0, shares - COALESCE(
                        (SELECT SUM(t.shares) FROM trades t
                          WHERE t.account_id = positions.account_id
                            AND t.code = positions.code
                            AND t.side = 'BUY'
                            AND t.trade_date >= ?), 0))
                """,
                (trade_date, now, trade_date, trade_date),
            )
            conn.execute(
                "UPDATE positions SET sellable_shares=shares, updated_at=? "
                "WHERE t_plus_0=1 AND sellable_shares < shares",
                (now,),
            )

    # ------------------------------------------------------------ 统计

    def calc_profit_cushion(
        self,
        account_id: str,
        as_of_date: str,
        days: int = 30,
        quotes: dict[str, Quote] | None = None,
    ) -> float:
        """30-day realized PnL + current unrealized PnL."""
        dt = datetime.strptime(as_of_date, "%Y-%m-%d").date() - timedelta(days=days)
        cutoff = dt.isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(realized_pnl), 0) AS s FROM trades WHERE account_id=? AND side='SELL' AND trade_date>=?",
                (account_id, cutoff),
            ).fetchone()
            realized = float(row["s"]) if row else 0.0
            pos_rows = conn.execute(
                "SELECT code, shares, avg_cost FROM positions WHERE account_id=? AND shares > 0",
                (account_id,),
            ).fetchall()
        unrealized = 0.0
        quotes = quotes or {}
        for r in pos_rows:
            q = quotes.get(r["code"])
            px = q.price if (q and q.price > 0) else float(r["avg_cost"])
            unrealized += (px - float(r["avg_cost"])) * int(r["shares"])
        return round(realized + unrealized, 2)

    def get_drawdown_stats(self, account_id: str, as_of_date: str, current_equity: float) -> tuple[float, float]:
        """Return (month_drawdown, total_drawdown) as negative ratios (e.g. -0.05)."""
        month_prefix = as_of_date[:7]
        with self._connect() as conn:
            acc = conn.execute("SELECT high_water_mark, initial_cash FROM accounts WHERE account_id=?", (account_id,)).fetchone()
            hwm = max(float(acc["high_water_mark"]), current_equity) if acc else current_equity
            mrow = conn.execute(
                "SELECT MAX(equity) AS mpeak FROM daily_snapshots WHERE account_id=? AND trade_date LIKE ?",
                (account_id, f"{month_prefix}%"),
            ).fetchone()
            month_peak = max(float(mrow["mpeak"] or current_equity), current_equity)
        total_dd = (current_equity - hwm) / hwm if hwm > 0 else 0.0
        month_dd = (current_equity - month_peak) / month_peak if month_peak > 0 else 0.0
        return round(month_dd, 4), round(total_dd, 4)

    def record_daily_snapshot(
        self,
        trade_date: str,
        account_id: str,
        quotes: dict[str, Quote] | None = None,
        benchmark_nav: float = 1.0,
    ) -> dict:
        """落当日净值快照（同日幂等：INSERT OR REPLACE）。行情缺失的持仓按成本价估值。"""
        state = self.load_account_state(account_id)
        equity = round(state.total_equity(quotes), 2)
        mv = round(equity - state.cash, 2)
        cushion = self.calc_profit_cushion(account_id, trade_date, 30, quotes)

        with self._connect() as conn:
            acc = conn.execute("SELECT initial_cash, high_water_mark FROM accounts WHERE account_id=?", (account_id,)).fetchone()
            init_cash = float(acc["initial_cash"])
            hwm = max(float(acc["high_water_mark"]), equity)
            conn.execute("UPDATE accounts SET high_water_mark=? WHERE account_id=?", (hwm, account_id))

            prev = conn.execute(
                "SELECT equity FROM daily_snapshots WHERE account_id=? AND trade_date<? ORDER BY trade_date DESC LIMIT 1",
                (account_id, trade_date),
            ).fetchone()
            prev_eq = float(prev["equity"]) if prev else init_cash
            day_ret = (equity - prev_eq) / prev_eq if prev_eq > 0 else 0.0
            cum_ret = (equity - init_cash) / init_cash if init_cash > 0 else 0.0
            dd = (equity - hwm) / hwm if hwm > 0 else 0.0

            conn.execute(
                """
                INSERT OR REPLACE INTO daily_snapshots (
                    trade_date, account_id, equity, cash, market_value,
                    day_return, cum_return, drawdown, profit_cushion_30d, benchmark_nav
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade_date, account_id, equity, round(state.cash, 2), mv,
                    round(day_ret, 6), round(cum_ret, 6), round(dd, 6), cushion,
                    benchmark_nav,
                ),
            )
        return {
            "trade_date": trade_date,
            "account_id": account_id,
            "equity": equity,
            "cash": round(state.cash, 2),
            "market_value": mv,
            "day_return": day_ret,
            "cum_return": cum_ret,
            "drawdown": dd,
            "profit_cushion_30d": cushion,
        }

    def get_latest_snapshot(self, account_id: str) -> dict | None:
        """最近一条日净值快照（只读；无记录返回 None）。

        实时权益算不出「账本级」历史回撤口径，/status 与巡检都该读这里，
        而不是拿持仓现价临时拼一个数。
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM daily_snapshots WHERE account_id=? ORDER BY trade_date DESC LIMIT 1",
                (account_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "trade_date": row["trade_date"],
            "equity": float(row["equity"]),
            "cash": float(row["cash"]),
            "market_value": float(row["market_value"]),
            "day_return": float(row["day_return"]),
            "cum_return": float(row["cum_return"]),
            "drawdown": float(row["drawdown"]),
        }

    def list_snapshots(self, account_id: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM daily_snapshots WHERE account_id=? ORDER BY trade_date", (account_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def count_zero_trade_days(self, as_of_date: str, account_id: str = ACCOUNT_MAIN) -> int:
        """自最后一笔成交以来，已经过去了多少个「有净值快照但零成交」的交易日。"""
        with self._connect() as conn:
            r = conn.execute(
                "SELECT MAX(trade_date) AS last_td FROM trades WHERE account_id=? AND trade_date<=?",
                (account_id, as_of_date),
            ).fetchone()
            last_td = r["last_td"] if r and r["last_td"] else ""
            if last_td:
                cnt = conn.execute(
                    "SELECT COUNT(DISTINCT trade_date) FROM daily_snapshots WHERE account_id=? AND trade_date>? AND trade_date<=?",
                    (account_id, last_td, as_of_date),
                ).fetchone()[0]
            else:
                cnt = conn.execute(
                    "SELECT COUNT(DISTINCT trade_date) FROM daily_snapshots WHERE account_id=? AND trade_date<=?",
                    (account_id, as_of_date),
                ).fetchone()[0]
            return int(cnt or 0)

    def get_strategy_stats(self, account_id: str) -> list[dict]:
        """按 strategy_tag 分组的卖出统计（笔数 / 胜率 / 净盈亏）。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT strategy_tag,
                       COUNT(*) AS n,
                       SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                       COALESCE(SUM(realized_pnl), 0) AS total_pnl
                FROM trades
                WHERE account_id=? AND side='SELL'
                GROUP BY strategy_tag
                """,
                (account_id,),
            ).fetchall()
        return [
            {
                "strategy_tag": r["strategy_tag"] or "未标注",
                "trades": int(r["n"]),
                "win_rate": round(int(r["wins"]) / int(r["n"]), 3) if r["n"] else 0.0,
                "total_pnl": round(float(r["total_pnl"]), 2),
            }
            for r in rows
        ]

    def build_daily_report(self, trade_date: str, quotes: dict[str, Quote] | None = None) -> str:
        """收盘日报（KMarkdown）。逐账户一行净值，再附子策略归因。"""
        regime, cap = self.get_latest_regime()
        lines = [f"**📊 模拟盘收盘日报 · {trade_date}**",
                 f"仓位体制：`{regime}`（总仓位上限 {cap:.0%}）"]
        for acc in self.list_accounts():
            snap = self.record_daily_snapshot(trade_date, acc["account_id"], quotes)
            lines.append(
                f"- **{acc['name']}**（`{acc['account_id']}`）：净值 `¥{snap['equity']:,.2f}`"
                f"（当日 {snap['day_return']:+.2%} / 累计 {snap['cum_return']:+.2%} / 回撤 {snap['drawdown']:.2%}）"
            )
            zero_days = self.count_zero_trade_days(trade_date, acc["account_id"])
            if zero_days >= 5:
                lines.append(
                    f"  - ⚠️ **空转监测**：已连续 `{zero_days}` 个交易日零成交，"
                    f"请确认是主动空仓还是链路异常。"
                )
            stats = self.get_strategy_stats(acc["account_id"])
            for st in stats:
                lines.append(
                    f"  - `{st['strategy_tag']}`: {st['trades']}笔 胜率 {st['win_rate']:.0%} 净盈亏 `{st['total_pnl']:+.2f}`"
                )
        return "\n".join(lines)
