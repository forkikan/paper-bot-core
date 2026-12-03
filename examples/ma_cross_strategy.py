"""Demo 策略：双均线交叉（`examples/` 里唯一的策略，用来证明接口够用）。

规则刻意做得很朴素：

    MA_fast 上穿 MA_slow  → 次一交易日开盘全仓买入
    MA_fast 下穿 MA_slow  → 次一交易日开盘清仓

它**不**是「一个能赚钱的策略」，而是一份**可读的接口示例**：策略只描述「我想
做什么」，剩下的（能不能成交、成交多少、记到哪本账）全部由引擎和撮合器决定。

三个值得抄走的写法：

1. **不记自己有多少仓位**。要看持仓就读 `ctx.account["positions"]`——那是账本
   的真相。策略内部记账和账本一旦分叉，你会在回测里得到永远正确、实盘里永远
   错位的结果。
2. **容忍缺键**。停牌当日该代码不在 `ctx.bars` 里；`bars.get(code)` 拿不到就跳过。
3. **只产出意图，不判断能不能成交**。涨跌停、流动性、仓位上限都由 `core.matcher`
   负责；被拒是常态，引擎会把拒绝原因记进 `rejected`。

直接跑单测或 Demo：

    python3 examples/run_demo_backtest.py
"""

from __future__ import annotations

from core.indicators import sma
from core.strategy_api import DayContext, OrderIntent, Strategy

__all__ = ["MaCrossStrategy"]


class MaCrossStrategy(Strategy):
    """双均线交叉。`fast` / `slow` 是收盘价均线窗口长度。"""

    name = "ma_cross"

    def __init__(self, universe, fast: int = 5, slow: int = 20, position_pct: float = 0.28) -> None:
        super().__init__(universe)
        if fast >= slow:
            raise ValueError(f"fast({fast}) 必须小于 slow({slow})，否则两条线永远同向")
        if not 0 < position_pct <= 1:
            raise ValueError("position_pct 必须在 (0, 1] 之间")
        self.fast = fast
        self.slow = slow
        # 默认 28%，不是 100%：撮合器有单票 30% 的硬上限（config.MAX_SINGLE_WEIGHT）。
        # 策略不能假设「我出多少就能成交多少」——这是本 Demo 最想教的一件事。
        self.position_pct = position_pct

    def on_day(self, ctx: DayContext) -> list[OrderIntent]:
        intents: list[OrderIntent] = []
        for code in self.universe():
            bars = ctx.bars.get(code)
            if not bars or len(bars) < self.slow + 1:
                continue                      # 停牌或样本不足：这一轮没有意见

            closes = [b.close for b in bars]
            fast_now, slow_now = sma(closes, self.fast), sma(closes, self.slow)
            fast_prev, slow_prev = sma(closes[:-1], self.fast), sma(closes[:-1], self.slow)
            if None in (fast_now, slow_now, fast_prev, slow_prev):
                continue

            held = int(ctx.account.get("positions", {}).get(code, 0))
            price = ctx.prices.get(code, bars[-1].close)
            if price <= 0:
                continue

            golden = fast_prev <= slow_prev and fast_now > slow_now     # 金叉
            death = fast_prev >= slow_prev and fast_now < slow_now      # 死叉

            if golden and held == 0:
                cash = float(ctx.account.get("cash", 0.0))
                # 留 5% 现金缓冲：手续费/滑点会让「刚好全买」在撮合时额度不足
                budget = cash * self.position_pct
                lots = int(budget // (price * 100)) * 100
                if lots > 0:
                    intents.append(OrderIntent(code, "BUY", lots, reason=f"金叉 MA{self.fast}/MA{self.slow}"))
            elif death and held > 0:
                intents.append(OrderIntent(code, "SELL", held, reason=f"死叉 MA{self.fast}/MA{self.slow}"))
        return intents
