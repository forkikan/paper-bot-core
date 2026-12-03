"""插件化策略接口（极简）。

目标：让任何策略（哪怕只有 30 行的双均线 Demo）都能插进同一个引擎闭环
「行情 → 指标 → 策略意图 → 撮合 → 账本 → 对账」，而不需要策略作者理解
账本与撮合的任何细节。

约定：
  * 策略只产出**意图**（`OrderIntent`），从不直接碰钱、账本或撮合器；
  * 引擎每个交易日收盘后调用一次 `Strategy.on_day`，传入截至当日的行情；
  * 意图在**下一交易日开盘**由 `core.matcher.match_order` 校验（涨跌停、流动性、
    仓位上限、费用），通过后才由 `core.ledger.Ledger.apply_trade` 入账——
    策略被拒绝是常态，拒绝原因会原样带回给引擎记录，不抛异常。

实现方式二选一：继承 `Strategy` 基类，或满足 `StrategyProtocol` 的鸭子类型。
策略应当是**无内部持仓状态**的：要知道自己持有什么，读 `ctx.account["positions"]`，
那是账本的真相，而不是策略自己的记忆。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Protocol, runtime_checkable

from tdx.protocol import Bar


@dataclass(frozen=True)
class OrderIntent:
    """策略产出的一笔交易意图。shares 必须是正整数（引擎负责整手取整）。"""

    code: str
    side: str            # BUY / SELL
    shares: int
    reason: str = ""     # 为什么下单，随流水入账，事后可追溯


@dataclass
class DayContext:
    """引擎传给策略的单日上下文（只读视图）。

    当日没有行情（停牌）的代码**不会出现**在 `bars` / `prices` 里——策略要容忍
    缺键，不要假设 `universe()` 里的每个代码每天都在。
    """

    trade_date: str                                        # YYYY-MM-DD（当日已收盘）
    bars: dict[str, list[Bar]] = field(default_factory=dict)      # 各代码截至当日（含）的日线，升序
    prices: dict[str, float] = field(default_factory=dict)        # 各代码当日收盘价，用于估算目标股数
    account: dict = field(default_factory=dict)  # {cash, equity, positions: {code: 股数}}


@runtime_checkable
class StrategyProtocol(Protocol):
    """策略需要满足的最小接口（鸭子类型）。"""

    name: str

    def universe(self) -> Iterable[str]:
        """关注池。引擎只为池内代码准备行情。"""
        ...

    def on_day(self, ctx: DayContext) -> list[OrderIntent]:
        """每个交易日收盘后调用一次，返回次日待执行的意图列表（可为空）。"""
        ...


class Strategy:
    """继承式基类。子类通常只覆写 `on_day`（必要时覆写 `universe`）。"""

    name: str = "unnamed"

    def __init__(self, universe: Iterable[str] | None = None) -> None:
        self._universe: list[str] = list(dict.fromkeys(universe or []))

    def universe(self) -> Iterable[str]:
        return tuple(self._universe)

    def on_day(self, ctx: DayContext) -> list[OrderIntent]:
        return []
