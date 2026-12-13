"""离线日频回测引擎：把策略接到「撮合 → 账本」上的最小闭环。

时序（防未来函数）：T 日收盘后，策略看到截至 T 日的日线并产出意图 →
**T+1 日开盘**撮合。成交价用的是下一根 bar 的开盘价加减滑点，而不是信号所在
那根 bar 的收盘价——后者等于「看着收盘价决定、又按收盘价成交」，回测会系统性偏乐观。

每个交易日的流程：

  1. `rollover_t1`：昨日及之前买入的股票今日可卖；
  2. 执行上一日收盘产出的意图：由 `core.matcher.match_order` 校验（贴板、流动性、
     仓位上限、现金底线），通过的才 `Ledger.apply_trade` 入账；被拒的只记录、不入账；
     当日没有 bar（停牌）的代码，意图顺延到下一个有 bar 的交易日；
  3. 按收盘价估值，落一条日净值快照；
  4. 把截至当日的行情交给策略，拿到明日待执行的意图。

引擎另外记一份**内存账**（`mirror`：{code: 股数}），和 SQLite 账本相互独立地
从成交结果累计。回测结束后拿它去做双账对账（`ops/reconcile.py`）：两边都对得上，
才说明「意图 → 撮合 → 入账」这条链没有漏笔、重复或分叉。

引擎不联网、不读真实行情：`bars_by_code` 由调用方给（`examples/run_demo_backtest.py`
里是合成的随机序列，实盘场景则来自 `tdx/` 同步下来的日线）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from core.indicators import max_drawdown
from core.ledger import ACCOUNT_MAIN, Ledger
from core.metrics import (
    TRADING_DAYS_PER_YEAR,
    annualized_return as _cagr,
    calmar_ratio as _calmar,
    profit_factor as _profit_factor,
    sharpe_ratio as _sharpe,
    win_rate as _win_rate,
)
from core.matcher import OrderRequest, match_order
from core.strategy_api import DayContext, OrderIntent, StrategyProtocol
from core.trading_calendar import is_trading_day
from data.quote import Quote, classify_basic
from tdx.protocol import Bar
from tdx.store import decimal_point, market_id

__all__ = ["BacktestResult", "bar_to_quote", "run_backtest"]


def bar_to_quote(
    code: str,
    name: str,
    bar: Bar,
    prev_close: float,
    *,
    price: float | None = None,
    slippage_bps: float = 0.0,
    depth_shares: int = 1_000_000,
) -> Quote:
    """把一根日线摊成五档报价，喂给需要盘口的撮合器。

    现价取 `price`（缺省为收盘价）；买卖各档按 `slippage_bps` 对称展开，再按
    该品种的价格步长（股票 0.01、基金 0.001）取整。五档深度给足——流动性约束
    该在真实盘口路径上测，回测里不应被一个拍脑袋的深度数字误伤。
    """
    asset_type, t_plus_0 = classify_basic(code)
    px = float(bar.close if price is None else price)
    if not (px > 0 and px == px and px != float("inf")):
        raise ValueError(f"bar_to_quote({code}) 收到非法价格: {px!r}")
    tick = 10.0 ** -decimal_point(code)
    half = px * slippage_bps / 10000.0

    def _levels(base: float, step: float) -> list[float]:
        out = []
        for i in range(5):
            v = round((base + step * i) / tick) * tick
            out.append(max(v, tick))
        return out

    return Quote(
        code=code,
        name=name,
        market=market_id(code),
        asset_type=asset_type,
        t_plus_0=t_plus_0,
        price=round(px / tick) * tick,
        last_close=prev_close,
        open=bar.open,
        high=bar.high,
        low=bar.low,
        volume=bar.volume,
        amount=bar.amount,
        bids=_levels(px - half, -tick),
        asks=_levels(px + half, tick),
        bid_vols=[depth_shares] * 5,
        ask_vols=[depth_shares] * 5,
        ts=f"{bar.date}T00:00:00",
        source="backtest",
    )


@dataclass
class BacktestResult:
    account_id: str
    start_date: str
    end_date: str
    trading_days: int
    initial_equity: float = 0.0
    fills: list[dict] = field(default_factory=list)          # 成交流水（按时间）
    rejected: list[dict] = field(default_factory=list)       # 被撮合器拒绝的意图，不入账
    nav: list[dict] = field(default_factory=list)            # 日净值快照序列
    mirror: dict[str, int] = field(default_factory=dict)     # 引擎内存账：{code: 股数}
    non_trading_dates: list[str] = field(default_factory=list)  # 落在休市日的 bar（数据异常）

    @property
    def final_equity(self) -> float:
        return float(self.nav[-1]["equity"]) if self.nav else 0.0

    @property
    def total_return(self) -> float:
        return float(self.nav[-1]["cum_return"]) if self.nav else 0.0

    @property
    def max_drawdown(self) -> float:
        return max_drawdown([n["equity"] for n in self.nav]) or 0.0

    @property
    def total_cost(self) -> float:
        """手续费 + 印花税合计。"""
        return round(sum(f["fee"] + f["tax"] for f in self.fills), 2)

    @property
    def realized_pnl(self) -> float:
        return round(sum(f["realized_pnl"] for f in self.fills), 2)

    @property
    def daily_returns(self) -> list[float]:
        """相邻两日净值算简单收益；首个净值无前值，跳过。"""
        out: list[float] = []
        prev: float | None = None
        for point in self.nav:
            equity = float(point["equity"])
            if prev is not None and prev > 0:
                out.append(equity / prev - 1.0)
            prev = equity
        return out

    @property
    def annualized_return(self) -> float | None:
        """年化收益：回测交易日数折算成年数（252 交易日 / 年）。"""
        return _cagr(self.initial_equity, self.final_equity, self.trading_days / TRADING_DAYS_PER_YEAR)

    @property
    def sharpe_ratio(self) -> float | None:
        return _sharpe(self.daily_returns)

    @property
    def calmar_ratio(self) -> float | None:
        return _calmar(self.annualized_return, self.max_drawdown)

    @property
    def win_rate(self) -> float | None:
        return _win_rate([
            f["realized_pnl"] for f in self.fills
            if str(f.get("side", "")).upper() == "SELL"
        ])

    @property
    def profit_factor(self) -> float | None:
        return _profit_factor([
            f["realized_pnl"] for f in self.fills
            if str(f.get("side", "")).upper() == "SELL"
        ])

    def to_dict(self) -> dict:
        """快照成可 JSON 序列化的字典；旧字段全保留，新指标附加在后。

        列表 / 字典一律复制，调用方改动返回值不会污染结果对象。
        """
        return {
            "account_id": self.account_id,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "trading_days": self.trading_days,
            "initial_equity": self.initial_equity,
            "final_equity": self.final_equity,
            "total_return": self.total_return,
            "max_drawdown": self.max_drawdown,
            "total_cost": self.total_cost,
            "realized_pnl": self.realized_pnl,
            "annualized_return": self.annualized_return,
            "sharpe_ratio": self.sharpe_ratio,
            "calmar_ratio": self.calmar_ratio,
            "win_rate": self.win_rate,
            "profit_factor": self.profit_factor,
            "fills": [dict(f) for f in self.fills],
            "rejected": [dict(r) for r in self.rejected],
            "nav": [dict(n) for n in self.nav],
            "mirror": dict(self.mirror),
            "non_trading_dates": list(self.non_trading_dates),
        }

    def export_json(self, path: Path | str) -> Path:
        """导出 JSON 报告（自动建父目录），返回实际写入路径。"""
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return dest


def _validate(intent: object) -> str:
    """意图不合法时返回原因；合法返回空串。策略出错不该让引擎崩掉。"""
    if not isinstance(intent, OrderIntent):
        return f"意图类型错误：{type(intent).__name__}（应为 OrderIntent）"
    if not intent.code:
        return "意图缺代码"
    if str(intent.side).upper() not in ("BUY", "SELL"):
        return f"意图买卖方向非法：{intent.side}"
    if not isinstance(intent.shares, int) or isinstance(intent.shares, bool) or intent.shares <= 0:
        return f"意图股数非法：{intent.shares!r}（应为正整数）"
    return ""


def run_backtest(
    strategy,
    bars_by_code: dict[str, list[Bar]],
    *,
    db_path: Path | str,
    names: dict[str, str] | None = None,
    slippage_bps: float = 5.0,
    initial_cash: float | None = None,
    account_id: str = ACCOUNT_MAIN,
) -> BacktestResult:
    """在给定的日线上跑一个策略，账本落到 `db_path`（调用方负责放在临时目录或数据盘）。

    `bars_by_code`：{code: 升序日线列表}；各代码的日期轴可以不完全一致（停牌），
    但每个日期都必须是交易日——落在周末 / 休市日的 bar 会被记进
    `non_trading_dates`，这是数据源出了问题，不该悄悄当成正常一天。
    当日没有 bar 的代码不会出现在 `DayContext.bars` / `prices` 里，策略要容忍缺键。

    `names`：{code: 证券名称}。撮合器对**股票**强制要求非空名称（用来识别 ST 的
    5% 涨跌幅档），所以不给名字的股票买入会被拒绝——这是有意的保守，不是 bug。
    """
    if not isinstance(strategy, StrategyProtocol):
        raise TypeError("策略必须满足 core.strategy_api.StrategyProtocol（name / universe / on_day）")
    universe = [c for c in dict.fromkeys(strategy.universe()) if bars_by_code.get(c)]
    if not universe:
        raise ValueError("策略关注池里没有任何代码有行情")
    names = names or {}
    dates = sorted({b.date for c in universe for b in bars_by_code[c]})
    non_trading = [d for d in dates if not is_trading_day(d, allow_probe=False)]

    ledger = Ledger(db_path, initial_cash=initial_cash)
    index = {c: {b.date: i for i, b in enumerate(bars_by_code[c])} for c in universe}

    pending: list[OrderIntent] = []
    mirror: dict[str, int] = {}
    fills: list[dict] = []
    rejected: list[dict] = []

    for day in dates[1:]:
        # 1. T+1 解锁
        ledger.rollover_t1(day)

        # 2. 开盘执行昨日意图（先卖后买，避免同日调仓误触仓位/现金底线）
        open_quotes: dict[str, Quote] = {}
        for c in universe:
            ci = index[c].get(day)
            if ci:
                cbars = bars_by_code[c]
                open_quotes[c] = bar_to_quote(
                    c, names.get(c, ""), cbars[ci], cbars[ci - 1].close,
                    price=cbars[ci].open, slippage_bps=slippage_bps,
                )

        carried: list[OrderIntent] = []
        ordered_pending = sorted(pending, key=lambda x: 0 if str(x.side).upper() == "SELL" else 1)
        for intent in ordered_pending:
            quote = open_quotes.get(intent.code)
            if quote is None:              # 当日无 bar（停牌）或没有昨收可参照：顺延
                carried.append(intent)
                continue
            order = OrderRequest(intent.code, str(intent.side).upper(), int(intent.shares),
                                 strategy_tag=strategy.name, rule_reason=intent.reason)
            res = match_order(
                order, quote, ledger.load_account_state(account_id),
                f"{day} 09:30:00", quotes_map=open_quotes,
            )
            if res.ok:
                pnl = ledger.apply_trade(account_id, res, order, day)
                delta = res.shares if res.side == "BUY" else -res.shares
                mirror[intent.code] = mirror.get(intent.code, 0) + delta
                if mirror[intent.code] <= 0:
                    mirror.pop(intent.code, None)
                fills.append({
                    "trade_date": day, "code": res.code, "name": res.name, "side": res.side,
                    "shares": res.shares, "price": res.fill_price, "amount": res.amount,
                    "fee": res.fee, "tax": res.tax, "slippage_bps": res.slippage_bps,
                    "reason": intent.reason, "realized_pnl": pnl,
                })
            else:
                rejected.append({"trade_date": day, "code": intent.code, "side": order.side,
                                 "shares": order.shares, "reason": res.reason})

        # 3. 收盘估值
        close_quotes: dict[str, Quote] = {}
        for c in universe:
            i = index[c].get(day)
            if i:
                bars = bars_by_code[c]
                close_quotes[c] = bar_to_quote(c, names.get(c, ""), bars[i], bars[i - 1].close)
        ledger.record_daily_snapshot(day, account_id, close_quotes)

        # 4. 收盘后让策略出明日的意图
        state = ledger.load_account_state(account_id)
        ctx = DayContext(
            trade_date=day,
            bars={c: bars_by_code[c][: index[c][day] + 1] for c in close_quotes},
            prices={c: q.price for c, q in close_quotes.items()},
            account={
                "cash": state.cash,
                "equity": state.total_equity(close_quotes),
                "positions": {code: pos.shares for code, pos in state.positions.items()},
            },
        )
        fresh: list[OrderIntent] = []
        for item in strategy.on_day(ctx):
            why = _validate(item)
            if why:
                rejected.append({"trade_date": day, "code": getattr(item, "code", ""), "side": "",
                                 "shares": 0, "reason": why})
            else:
                fresh.append(item)
        # 同一代码只保留最新意图：策略改主意了，顺延的旧意图作废
        fresh_codes = {x.code for x in fresh}
        pending = fresh + [x for x in carried if x.code not in fresh_codes]

    nav = ledger.list_snapshots(account_id)
    return BacktestResult(
        account_id=account_id,
        start_date=dates[0],
        end_date=dates[-1],
        trading_days=len(dates),
        initial_equity=ledger.load_account_state(account_id).initial_cash,
        fills=fills,
        rejected=rejected,
        nav=nav,
        mirror=mirror,
        non_trading_dates=non_trading,
    )
