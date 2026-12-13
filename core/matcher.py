"""Pure-function asset-aware order matcher with hard risk and liquidity gates."""

from __future__ import annotations

from dataclasses import dataclass, field
import math

import config
from data.limit_pool import limit_pct_of, near_limit_down, near_limit_up
from data.quote import Quote


@dataclass(frozen=True)
class OrderRequest:
    code: str
    side: str  # BUY / SELL
    shares: int
    strategy_tag: str = ""
    rule_reason: str = ""


@dataclass
class PositionState:
    code: str
    name: str
    asset_type: str
    t_plus_0: bool
    shares: int
    sellable_shares: int
    avg_cost: float
    stop_loss: float = 0.0      # 调用方维护的风险线，撮合器不读，只随持仓存取
    memory_high: float = 0.0    # 持仓期间最高价（移动止盈类规则的输入）
    entry_date: str = ""


@dataclass
class AccountState:
    account_id: str
    cash: float
    initial_cash: float = config.INITIAL_CASH
    positions: dict[str, PositionState] = field(default_factory=dict)
    regime: str = "NEUTRAL"
    regime_cap: float = 0.60

    def total_equity(self, quotes: dict[str, Quote] | None = None) -> float:
        mv = 0.0
        quotes = quotes or {}
        for code, pos in self.positions.items():
            q = quotes.get(code)
            px = q.price if (q and math.isfinite(q.price) and q.price > 0) else pos.avg_cost
            mv += pos.shares * px
        return self.cash + mv

    def market_value(self, quotes: dict[str, Quote] | None = None) -> float:
        return self.total_equity(quotes) - self.cash


@dataclass(frozen=True)
class MatchResult:
    ok: bool
    reason: str
    code: str = ""
    name: str = ""
    side: str = ""
    asset_type: str = ""
    t_plus_0: bool = False
    fill_price: float = 0.0
    shares: int = 0
    amount: float = 0.0
    fee: float = 0.0
    tax: float = 0.0
    slippage_bps: float = 0.0


def classify_asset(code: str, name: str | None) -> tuple[str, bool, float]:
    """Return (asset_type, t_plus_0, limit_pct)."""
    c = code.strip()
    if c.startswith(config.LOF_PREFIXES):
        asset_type = "lof"
    elif c.startswith(config.ETF_PREFIXES):
        asset_type = "etf"
    else:
        asset_type = "stock"

    t_plus_0 = (c in config.T0_CODES) or (
        asset_type in ("etf", "lof") and c.startswith(config.T0_PREFIXES)
    )

    limit_pct = limit_pct_of(c, name, asset_type)
    return asset_type, t_plus_0, limit_pct


def is_trading_time(now_str: str) -> bool:
    """Accept 'YYYY-MM-DD HH:MM:SS', 'YYYY-MM-DDTHH:MM:SS', or 'HH:MM'."""
    s = now_str.strip()
    if "T" in s:
        s = s.split("T", 1)[1]
    elif " " in s:
        s = s.split(" ", 1)[1]
    hhmm = s[:5]
    if len(hhmm) != 5 or hhmm[2] != ":":
        return False
    return ("09:30" <= hhmm <= "11:30") or ("13:00" <= hhmm <= "15:00")


def calc_fee(asset_type: str, amount: float) -> float:
    if asset_type in ("etf", "lof"):
        return round(amount * config.ETF_FEE_RATE, 2)
    return round(max(amount * config.STOCK_FEE_RATE, config.STOCK_FEE_MIN), 2)


def calc_tax(asset_type: str, side: str, amount: float) -> float:
    if side.upper() == "SELL" and asset_type == "stock":
        return round(amount * config.STOCK_STAMP_TAX, 2)
    return 0.0


def cap_shares_by_liquidity(target_shares: int, depth_vols: list[int]) -> int:
    """Floor target shares to lots (100) and <= 50% of 5-level book depth."""
    total_depth = sum(v for v in depth_vols if v > 0)
    max_liq = int(total_depth * 0.5)
    capped = min(target_shares, max_liq)
    return (capped // 100) * 100


def match_order(
    order: OrderRequest,
    quote: Quote | None,
    account: AccountState,
    now_str: str,
    quotes_map: dict[str, Quote] | None = None,
) -> MatchResult:
    """Validate and match a BUY or SELL order against live 5-level orderbook."""
    side = order.side.upper()
    if side not in ("BUY", "SELL"):
        return MatchResult(False, f"非法买卖方向: {order.side}")

    if not is_trading_time(now_str):
        return MatchResult(False, f"非交易时段拒绝撮合: {now_str}")

    if (
        quote is None
        or not math.isfinite(quote.price)
        or quote.price <= 0
        or not math.isfinite(quote.last_close)
        or quote.last_close <= 0
    ):
        return MatchResult(False, "实时行情缺失或无效，拒绝撮合")

    asset_type, t_plus_0, limit_pct = classify_asset(quote.code, quote.name)

    if asset_type == "stock" and not (quote.name or "").strip():
        return MatchResult(False, "个股证券名称缺失，拒绝撮合以防ST误判")

    all_quotes = dict(quotes_map or {})
    all_quotes[quote.code] = quote
    equity = account.total_equity(all_quotes)

    if side == "BUY":
        ask1 = quote.asks[0] if quote.asks else 0.0
        ask1_vol = quote.ask_vols[0] if quote.ask_vols else 0
        if not math.isfinite(ask1) or ask1 <= 0 or ask1_vol <= 0:
            return MatchResult(False, "卖一无挂单(涨停封死或盘口缺失)，拒买")

        if near_limit_up(ask1, quote.last_close, limit_pct):
            return MatchResult(False, f"卖一价 {ask1:.3f} 触及涨停板附近，拒绝追买")

        if asset_type == "lof":
            if quote.premium_rate is None or not math.isfinite(quote.premium_rate):
                return MatchResult(False, "LOF 缺少可靠 IOPV 溢价率，保守拒买")
            if quote.premium_rate > config.LOF_MAX_BUY_PREMIUM:
                return MatchResult(
                    False,
                    f"LOF 溢价率 {quote.premium_rate:.2%} > {config.LOF_MAX_BUY_PREMIUM:.0%}，触发溢价硬闸拒买",
                )

        shares = (order.shares // 100) * 100
        if shares < 100:
            return MatchResult(False, "委托股数不足一手(100股)")

        total_ask_depth = sum(v for v in quote.ask_vols if v > 0)
        if shares > total_ask_depth * 0.5:
            return MatchResult(
                False,
                f"买入股数 {shares} 超过卖方五档挂单量50%上限({int(total_ask_depth * 0.5)})",
            )

        amount = round(ask1 * shares, 2)
        fee = calc_fee(asset_type, amount)
        total_cost = amount + fee

        if account.cash - total_cost < equity * config.CASH_FLOOR_RATIO:
            return MatchResult(False, "现金不足或触及 5% 现金底线")

        if quote.code not in account.positions and len(account.positions) >= config.MAX_POSITIONS:
            return MatchResult(False, f"持仓数已达上限({config.MAX_POSITIONS}只)")

        existing_mv = (
            account.positions[quote.code].shares * ask1
            if quote.code in account.positions
            else 0.0
        )
        if equity > 0 and (existing_mv + amount) > equity * config.MAX_SINGLE_WEIGHT + 1e-6:
            return MatchResult(
                False,
                f"买后单票占比 {(existing_mv + amount) / equity:.1%} > {config.MAX_SINGLE_WEIGHT:.0%} 上限",
            )

        current_mv = account.market_value(all_quotes)
        if equity > 0 and (current_mv + amount) > equity * account.regime_cap + 1e-6:
            return MatchResult(
                False,
                f"买后总仓位 {(current_mv + amount) / equity:.1%} > 体制上限 {account.regime_cap:.0%}",
            )

        slippage_bps = round((ask1 - quote.price) / quote.price * 10000.0, 2)
        return MatchResult(
            ok=True,
            reason="买入撮合成功",
            code=quote.code,
            name=quote.name,
            side="BUY",
            asset_type=asset_type,
            t_plus_0=t_plus_0,
            fill_price=ask1,
            shares=shares,
            amount=amount,
            fee=fee,
            tax=0.0,
            slippage_bps=slippage_bps,
        )

    # SELL
    pos = account.positions.get(quote.code)
    if pos is None or pos.shares <= 0:
        return MatchResult(False, "无该标的持仓")

    bid1 = quote.bids[0] if quote.bids else 0.0
    bid1_vol = quote.bid_vols[0] if quote.bid_vols else 0
    if not math.isfinite(bid1) or bid1 <= 0 or bid1_vol <= 0:
        return MatchResult(False, "买一无挂单(跌停封死或盘口缺失)，无法卖出")
    # 与买入侧对称：贴跌停板不主动卖出——封死时成交概率极低，硬记一笔「卖在跌停价」
    # 是把最坏价格当成可成交价格。延到打开再卖，持仓保留给下一轮。
    if near_limit_down(bid1, quote.last_close, limit_pct):
        return MatchResult(False, f"买一价 {bid1:.3f} 触及跌停板附近，延卖")

    avail = pos.shares if t_plus_0 else pos.sellable_shares
    if avail <= 0 or order.shares <= 0:
        return MatchResult(False, "T+1 可卖股数为 0")
    if order.shares > avail:
        return MatchResult(False, f"卖出股数 {order.shares} 超过可卖股数 {avail}")

    if order.shares == pos.shares == avail and pos.shares < 100:
        shares = pos.shares
    else:
        shares = (order.shares // 100) * 100
        if shares < 100:
            return MatchResult(False, "卖出股数不足一手(100股)")

    total_bid_depth = sum(v for v in quote.bid_vols if v > 0)
    if shares > total_bid_depth * 0.5:
        return MatchResult(
            False,
            f"卖出股数 {shares} 超过买方五档挂单量50%上限({int(total_bid_depth * 0.5)})",
        )

    amount = round(bid1 * shares, 2)
    fee = calc_fee(asset_type, amount)
    tax = calc_tax(asset_type, "SELL", amount)
    slippage_bps = round((quote.price - bid1) / quote.price * 10000.0, 2)
    return MatchResult(
        ok=True,
        reason="卖出撮合成功",
        code=quote.code,
        name=quote.name,
        side="SELL",
        asset_type=asset_type,
        t_plus_0=t_plus_0,
        fill_price=bid1,
        shares=shares,
        amount=amount,
        fee=fee,
        tax=tax,
        slippage_bps=slippage_bps,
    )
