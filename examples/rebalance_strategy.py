"""教学策略：等权定期再平衡（零私有策略，只用来证明接口够用）。

规则刻意朴素，每 `rebalance_every` 个交易日收盘后做一次：

    目标股数 = 权益 × target_weight / 现价，向下取整到整手
    目标 < 持仓 → 卖；目标 > 持仓 → 买

它**不**是「能赚钱的策略」。默认值 13% × 4 只 = 52%，三层约束都要让开：

* 单票 30% 硬上限（`config.MAX_SINGLE_WEIGHT`）——13% 远在限内；
* 总仓位体制上限 60%（`AccountState.regime_cap`）——52% 留 8% 缓冲，否则后买的
  标的会被「买后总仓位 > 体制上限」拒掉，名义 4 只实际只成交 2 只；
* 5% 现金底线（`config.CASH_FLOOR_RATIO`）——同样要求不能满仓。

两个值得抄走的写法（与 `ma_cross_strategy.py` 一致）：

1. **不记自己的持仓**。要看持仓读 `ctx.account["positions"]`，那是账本的真相。
   策略内部的 `_counter` 只是调仓节奏，不是持仓记忆。
2. **容忍停牌缺键**。当日无 bar 的代码不在 `ctx.prices` / `ctx.bars` 里，
   本轮不为它产生新意图；已有持仓原样保留，等复牌后的下一个调仓日再处理。

   注意：这不等于「引擎不会顺延旧意图」——T 日产生的意图若 T+1 遇到停牌，
   引擎会把它带到下一个有 bar 的交易日（见 `core/engine.py`）。策略侧跳过和
   引擎侧顺延是两回事，测试里分别验证。
"""

from __future__ import annotations

from collections.abc import Iterable

from core.strategy_api import DayContext, OrderIntent, Strategy

__all__ = ["EqualWeightRebalanceStrategy"]


class EqualWeightRebalanceStrategy(Strategy):
    """等权定期再平衡。所有参数都是显式的，方便在测试里构造边界场景。"""

    name = "equal_weight_rebalance"

    def __init__(
        self,
        universe: Iterable[str],
        *,
        target_weight: float = 0.13,
        rebalance_every: int = 10,
        lot_size: int = 100,
    ) -> None:
        super().__init__(universe)
        if not 0 < target_weight <= 1:
            raise ValueError("target_weight 必须在 (0, 1] 之间")
        if rebalance_every <= 0:
            raise ValueError("rebalance_every 必须是正整数")
        if lot_size <= 0:
            raise ValueError("lot_size 必须是正整数")
        self.target_weight = target_weight
        self.rebalance_every = rebalance_every
        self.lot_size = lot_size
        self._counter = 0

    def on_day(self, ctx: DayContext) -> list[OrderIntent]:
        self._counter += 1
        if self._counter % self.rebalance_every != 0:
            return []

        equity = float(ctx.account.get("equity", 0.0))
        positions = ctx.account.get("positions", {})
        if equity <= 0:
            return []

        # 先算目标，再先卖后买：同日调仓先回笼现金，避免买入先触现金底线。
        targets: dict[str, int] = {}
        for code in self.universe():
            if code not in ctx.prices:          # 停牌：本轮不动它
                continue
            price = float(ctx.prices[code])
            if price <= 0:
                continue
            raw = equity * self.target_weight / price
            targets[code] = int(raw // self.lot_size) * self.lot_size

        sells: list[OrderIntent] = []
        buys: list[OrderIntent] = []
        for code, target in targets.items():
            held = int(positions.get(code, 0))
            if held > target:
                sells.append(OrderIntent(code, "SELL", held - target, reason=f"再平衡减仓 {code}"))
            elif held < target:
                buys.append(OrderIntent(code, "BUY", target - held, reason=f"再平衡加仓 {code}"))
        return sells + buys
