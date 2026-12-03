"""A 股涨跌停价计算工具（纯数据，不动决策）。

三件事：

1. `limit_pct_of(code, name, asset_type)` —— 6 位代码 + 证券名称 → 该品种的
   涨跌幅档位（主板 10% / 创业板·科创板 20% / 北交所 30% / ST 5% / 20cm ETF 20%）。
   `core/matcher.classify_asset` 的涨跌幅部分委托到这里，保证全库只有一张表。
2. `limit_up_price` / `limit_down_price` —— A 股官方口径：昨收 × (1 ± 档位) 后按
   分四舍五入到厘（Decimal ROUND_HALF_UP）。用 float 的 round 会在 0.005 边界
   上偶尔差一分钱，这里统一走 Decimal。
3. `near_limit_up` / `near_limit_down` —— 撮合用的「贴板」判定：价格进入
   档位的 98% 即视为贴板（封死板时买一/卖一为 0，但仍有极端行情下贴板价的
   挂单，98% 是留出最小价格变动余量的工程口径）。

本模块不发起任何网络请求。
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

import config

__all__ = [
    "limit_pct_of",
    "limit_up_price",
    "limit_down_price",
    "near_limit_up",
    "near_limit_down",
]

#: 价格步长（元）。A 股普通证券报价 0.01 元。
TICK_SIZE = "0.01"

#: 涨跌幅档位。北交所 30% 档对无涨跌幅限制的新股不适用，由调用方自行排除。
PCT_MAIN_BOARD = 0.10
PCT_GROWTH = 0.20      # 创业板 300/301/302、科创板 688/689
PCT_BSE = 0.30         # 北交所 43/83/87/92
PCT_ST = 0.05


def limit_pct_of(code: str, name: str | None, asset_type: str = "stock") -> float:
    """按代码与名称判定涨跌幅档位。

    与 `core.matcher` 共享同一套前缀表；ETF/LOF 默认 10%，科创板基准
    （588/589、配置里的 20cm 名单）或名称含「科创/创业」的 20%。
    """
    c = code.strip()
    n = (name or "").upper()
    if asset_type in ("etf", "lof"):
        if c.startswith(("588", "589")) or c in config.TWENTY_CM_ETF_CODES or "科创" in (name or "") or "创业" in (name or ""):
            return PCT_GROWTH
        return PCT_MAIN_BOARD
    if "ST" in n:
        return PCT_ST
    if c.startswith(("300", "301", "302", "688", "689")):
        return PCT_GROWTH
    if c.startswith(("43", "83", "87", "92")):
        return PCT_BSE
    return PCT_MAIN_BOARD


def _round_tick(price: Decimal) -> Decimal:
    return price.quantize(Decimal(TICK_SIZE), rounding=ROUND_HALF_UP)


def limit_up_price(last_close: float, limit_pct: float) -> float:
    """涨停价 = 昨收 × (1 + 档位)，按分四舍五入。昨收 <=0 返回 0。"""
    if last_close <= 0:
        return 0.0
    return float(_round_tick(Decimal(str(last_close)) * (1 + Decimal(str(limit_pct)))))


def limit_down_price(last_close: float, limit_pct: float) -> float:
    """跌停价 = 昨收 × (1 - 档位)，按分四舍五入。昨收 <=0 返回 0。"""
    if last_close <= 0:
        return 0.0
    return float(_round_tick(Decimal(str(last_close)) * (1 - Decimal(str(limit_pct)))))


def near_limit_up(price: float, last_close: float, limit_pct: float, eps: float = 0.98) -> bool:
    """是否贴涨停板（买一被吃光前的保守拦截口径）。昨收缺失时保守放行。"""
    if last_close <= 0 or price <= 0:
        return False
    return price >= last_close * (1.0 + limit_pct * eps)


def near_limit_down(price: float, last_close: float, limit_pct: float, eps: float = 0.98) -> bool:
    """是否贴跌停板（卖单拦截口径）。昨收缺失时保守放行。"""
    if last_close <= 0 or price <= 0:
        return False
    return price <= last_close * (1.0 - limit_pct * eps)
