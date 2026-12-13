"""Lot 级 T+1 分批仓位与两段式建仓原语（纯标准库、零第三方依赖）。

用于需要按买入批次独立跟踪可卖股数的 A 股 / T+1 模拟场景：
- 同一标的跨日分批买入（例如首仓试探 + 次日确认加仓），旧批次次日可卖，新批次当日锁定；
- 卖出按 FIFO（先进先出）优先核销最早可卖批次，严格防止 T+0 穿仓；
- 提供 ``TwoStageOrder`` 状态机，跟踪「首段试探仓 -> 观察窗口内触发加仓或超时撤销」；
- 全结构支持 ``to_dict()`` / ``from_dict()`` 无损序列化回放。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date as _date
from typing import Any

__all__ = [
    "Lot",
    "SellFill",
    "LotBook",
    "TwoStageEntry",
]


@dataclass
class Lot:
    """单笔买入批次。"""

    code: str
    shares: int
    cost_price: float
    buy_date: str  # YYYY-MM-DD
    tag: str = ""

    def __post_init__(self) -> None:
        if self.shares <= 0:
            raise ValueError(f"Lot.shares 必须为正整数，收到 {self.shares}")
        if not math.isfinite(self.cost_price) or self.cost_price <= 0:
            raise ValueError(f"Lot.cost_price 必须为有限正数，收到 {self.cost_price}")
        if not self.buy_date:
            raise ValueError("Lot.buy_date 不能为空")

    def is_sellable(self, current_date: str, t_plus: int = 1) -> bool:
        """按日期判定该批次是否已过 T+N 锁定期。"""
        if t_plus <= 0:
            return True
        if t_plus == 1:
            return current_date > self.buy_date
        try:
            d_cur = _date.fromisoformat(current_date[:10])
            d_buy = _date.fromisoformat(self.buy_date[:10])
            return (d_cur - d_buy).days >= t_plus
        except ValueError:
            return current_date > self.buy_date

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "shares": int(self.shares),
            "cost_price": float(self.cost_price),
            "buy_date": self.buy_date,
            "tag": self.tag,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Lot":
        return cls(
            code=str(d["code"]),
            shares=int(d["shares"]),
            cost_price=float(d["cost_price"]),
            buy_date=str(d["buy_date"]),
            tag=str(d.get("tag", "")),
        )


@dataclass(frozen=True)
class SellFill:
    """FIFO 核销明细结果。"""

    code: str
    shares_sold: int
    sell_price: float
    cost_basis: float
    realized_pnl: float
    lots_consumed: int


class LotBook:
    """按标的维护的 Lot 级 T+1 仓位簿。"""

    def __init__(self, t_plus: int = 1) -> None:
        self.t_plus = int(t_plus)
        self._lots: dict[str, list[Lot]] = {}

    def add_lot(
        self,
        code: str,
        shares: int,
        cost_price: float,
        buy_date: str,
        tag: str = "",
    ) -> Lot:
        lot = Lot(code=code, shares=int(shares), cost_price=float(cost_price), buy_date=buy_date, tag=tag)
        self._lots.setdefault(code, []).append(lot)
        return lot

    def lots_of(self, code: str) -> list[Lot]:
        return list(self._lots.get(code, ()))

    def total_shares(self, code: str) -> int:
        return sum(lot.shares for lot in self._lots.get(code, ()))

    def sellable_shares(self, code: str, current_date: str) -> int:
        return sum(
            lot.shares
            for lot in self._lots.get(code, ())
            if lot.is_sellable(current_date, self.t_plus)
        )

    def locked_shares(self, code: str, current_date: str) -> int:
        return self.total_shares(code) - self.sellable_shares(code, current_date)

    def avg_cost(self, code: str) -> float:
        lots = self._lots.get(code, ())
        tot = sum(lot.shares for lot in lots)
        if tot <= 0:
            return 0.0
        return sum(lot.shares * lot.cost_price for lot in lots) / tot

    def codes(self) -> list[str]:
        return [c for c, ls in self._lots.items() if ls]

    def sell_fifo(
        self,
        code: str,
        shares: int,
        sell_price: float,
        current_date: str,
    ) -> SellFill:
        """按 FIFO 卖出已解锁批次；若请求股数超过可卖股数则抛 ValueError。"""
        req = int(shares)
        if req <= 0:
            raise ValueError(f"卖出股数必须为正整数，收到 {shares}")
        price = float(sell_price)
        if not math.isfinite(price) or price <= 0:
            raise ValueError(f"卖出价格必须为有限正数，收到 {sell_price}")
        avail = self.sellable_shares(code, current_date)
        if req > avail:
            raise ValueError(
                f"{code} 在 {current_date} 可卖 {avail} 股，请求卖出 {req} 股（T+{self.t_plus} 拦截）"
            )

        remaining = req
        cost_basis = 0.0
        consumed = 0
        kept: list[Lot] = []

        for lot in self._lots.get(code, ()):
            if remaining <= 0 or not lot.is_sellable(current_date, self.t_plus):
                kept.append(lot)
                continue
            take = min(remaining, lot.shares)
            cost_basis += take * lot.cost_price
            remaining -= take
            consumed += 1
            if take < lot.shares:
                kept.append(
                    Lot(
                        code=lot.code,
                        shares=lot.shares - take,
                        cost_price=lot.cost_price,
                        buy_date=lot.buy_date,
                        tag=lot.tag,
                    )
                )

        if kept:
            self._lots[code] = kept
        else:
            self._lots.pop(code, None)

        proceeds = req * float(sell_price)
        return SellFill(
            code=code,
            shares_sold=req,
            sell_price=float(sell_price),
            cost_basis=cost_basis,
            realized_pnl=proceeds - cost_basis,
            lots_consumed=consumed,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "t_plus": self.t_plus,
            "lots": {c: [lot.to_dict() for lot in ls] for c, ls in self._lots.items() if ls},
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LotBook":
        book = cls(t_plus=int(d.get("t_plus", 1)))
        for code, items in (d.get("lots") or {}).items():
            for item in items:
                lot = Lot.from_dict(item)
                book._lots.setdefault(code, []).append(lot)
        return book


@dataclass
class TwoStageEntry:
    """通用两段式建仓状态机（首段试探仓 -> 窗口内确认加仓或超时撤单）。"""

    code: str
    target_budget: float
    stage1_ratio: float = 0.5
    max_confirm_bars: int = 6
    bars_elapsed: int = 0
    stage1_filled: bool = False
    stage2_filled: bool = False
    cancelled: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def stage1_budget(self) -> float:
        return self.target_budget * self.stage1_ratio

    @property
    def stage2_budget(self) -> float:
        return self.target_budget * (1.0 - self.stage1_ratio)

    @property
    def is_pending_stage2(self) -> bool:
        return self.stage1_filled and not self.stage2_filled and not self.cancelled

    def mark_stage1_filled(self) -> None:
        self.stage1_filled = True

    def step_bar(self, confirmed: bool) -> str:
        """推进一根观察 K 线，返回动作：``add_stage2`` / ``wait`` / ``expired`` / ``noop``。"""
        if not self.is_pending_stage2:
            return "noop"
        self.bars_elapsed += 1
        if confirmed:
            self.stage2_filled = True
            return "add_stage2"
        if self.bars_elapsed >= self.max_confirm_bars:
            self.cancelled = True
            return "expired"
        return "wait"

    def cancel(self) -> None:
        self.cancelled = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "target_budget": float(self.target_budget),
            "stage1_ratio": float(self.stage1_ratio),
            "max_confirm_bars": int(self.max_confirm_bars),
            "bars_elapsed": int(self.bars_elapsed),
            "stage1_filled": bool(self.stage1_filled),
            "stage2_filled": bool(self.stage2_filled),
            "cancelled": bool(self.cancelled),
            "meta": dict(self.meta),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TwoStageEntry":
        return cls(
            code=str(d["code"]),
            target_budget=float(d["target_budget"]),
            stage1_ratio=float(d.get("stage1_ratio", 0.5)),
            max_confirm_bars=int(d.get("max_confirm_bars", 6)),
            bars_elapsed=int(d.get("bars_elapsed", 0)),
            stage1_filled=bool(d.get("stage1_filled", False)),
            stage2_filled=bool(d.get("stage2_filled", False)),
            cancelled=bool(d.get("cancelled", False)),
            meta=dict(d.get("meta") or {}),
        )
