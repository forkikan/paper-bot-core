"""Multi-source real-time quote fetcher and normalizer.

Priority:
1. TDX TCP binary protocol (batch 80, <100ms, 5-level book)
2. Tencent qt.gtimg.cn (5-level book + name + turnover + mcap)
3. Sina hq.sinajs.cn (5-level book fallback)

All orderbook volumes (`bid_vols`, `ask_vols`) are normalized to **shares** (hands * 100).
LOF IOPV/NAV is fetched via fundgz / Eastmoney lsjz with process cache.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import re
import time
import urllib.request

import config
from core.trading_calendar import is_cn_trading_day
from data.resilience import (
    ChainBudget,
    DataAudit,
    FailClosedGate,
    SourceCircuit,
    SourceRateLimited,
    is_rate_limited,
)
from tdx.client import TdxClient, TdxConnectionError
from tdx import store as tdx_store

# 源级短失败冷却（进程内共享）。三源各自的「此刻是否已知挂起」都记在这里，
# 下一轮 fetch_quotes 直接跳过刚挂过的源，而不是从头再死等一次 timeout。
_CIRCUIT = SourceCircuit()


@dataclass
class Quote:
    code: str
    name: str
    market: int
    asset_type: str  # stock / etf / lof / index
    t_plus_0: bool
    price: float
    last_close: float
    open: float
    high: float
    low: float
    volume: float  # hands
    amount: float  # yuan
    bids: list[float] = field(default_factory=list)
    asks: list[float] = field(default_factory=list)
    bid_vols: list[int] = field(default_factory=list)  # shares
    ask_vols: list[int] = field(default_factory=list)  # shares
    turnover_rate: float | None = None
    market_cap: float | None = None  # 100M yuan (亿)
    # 估值字段（腾讯 52 = 动态 PE，39 = TTM；ETF/指数通常为空），可选富化。
    pe_dyn: float | None = None
    pb: float | None = None
    iopv: float | None = None
    premium_rate: float | None = None
    ts: str = ""          # 本地抓取时刻（fetch_ts）
    quote_ts: str = ""    # 上游交易所报价时刻（北京时间 ISO 串；TDX 无此字段时由 enrich_meta 顺带从腾讯补齐）
    stale: bool = False   # 仅连续竞价时段且 volume>0、quote_ts 滞后超阈值时置 True
    source: str = ""

    @property
    def change_pct(self) -> float:
        if self.last_close <= 0:
            return 0.0
        return (self.price - self.last_close) / self.last_close


DEFAULT_QUOTE_MAX_AGE_SEC = 180.0

try:
    from zoneinfo import ZoneInfo

    _CN_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # noqa: BLE001 —— 极简容器缺 tzdata 时退化到固定 UTC+8
    _CN_TZ = timezone(timedelta(hours=8))


def _to_cn_datetime(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(_CN_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=_CN_TZ)
    return now.astimezone(_CN_TZ)


def _parse_tencent_ts(raw: str) -> str:
    """解析腾讯 parts[30]（如 '20261219101530'）为北京时间 ISO 串；非法返回空串。"""
    s = (raw or "").strip()
    for fmt in ("%Y%m%d%H%M%S", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=_CN_TZ)
            return dt.isoformat(timespec="seconds")
        except ValueError:
            continue
    return ""


def _parse_sina_ts(date_str: str, time_str: str) -> str:
    """解析新浪 parts[30]（日期）+ parts[31]（时间）为北京时间 ISO 串；非法返回空串。"""
    d = (date_str or "").strip()
    t = (time_str or "").strip()
    if not d or not t:
        return ""
    try:
        dt = datetime.strptime(f"{d} {t}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=_CN_TZ)
        return dt.isoformat(timespec="seconds")
    except ValueError:
        return ""


def is_quote_stale(
    quote_ts: str,
    *,
    volume: float = 1.0,
    now: datetime | None = None,
    max_age_sec: float = DEFAULT_QUOTE_MAX_AGE_SEC,
) -> bool:
    """判断报价是否在连续竞价时段异常滞后。

    保守豁免：无 ``quote_ts``（如 TDX 未经富化）、停牌/未成交（``volume <= 0``）、
    非交易日或盘前/午休/收盘后一律返回 ``False``。
    """
    if not quote_ts or volume <= 0:
        return False
    cn_now = _to_cn_datetime(now)
    trading, _ = is_cn_trading_day(cn_now.date(), allow_probe=False)
    if not trading:
        return False
    hhmm = cn_now.strftime("%H%M")
    if not ("0930" <= hhmm <= "1130" or "1300" <= hhmm <= "1500"):
        return False
    try:
        qdt = datetime.fromisoformat(quote_ts)
    except ValueError:
        return False
    if qdt.tzinfo is None:
        qdt = qdt.replace(tzinfo=_CN_TZ)
    else:
        qdt = qdt.astimezone(_CN_TZ)
    return (cn_now - qdt).total_seconds() > max_age_sec


_SYMBOL_NAME_CACHE: dict[str, str] | None = None
_LOF_NAV_CACHE: dict[str, tuple[float, float | None]] = {}
_LOF_NAV_TTL = 300.0


def clean_code(raw: str) -> str:
    s = raw.strip().lower()
    if s.startswith(("sh", "sz", "bj")) and len(s) == 8:
        return s[2:]
    return s


def classify_basic(code: str) -> tuple[str, bool]:
    """Return (asset_type, t_plus_0)."""
    c = clean_code(code)
    if c.startswith(config.LOF_PREFIXES):
        asset_type = "lof"
    elif c.startswith(config.ETF_PREFIXES):
        asset_type = "etf"
    else:
        asset_type = "stock"
    t_plus_0 = (c in config.T0_CODES) or (
        asset_type in ("etf", "lof") and c.startswith(config.T0_PREFIXES)
    )
    return asset_type, t_plus_0


def _load_symbol_names() -> dict[str, str]:
    global _SYMBOL_NAME_CACHE
    if _SYMBOL_NAME_CACHE is not None:
        return _SYMBOL_NAME_CACHE
    names: dict[str, str] = {}
    try:
        rows = tdx_store.load_symbols()
        for row in rows.values():
            c = (row.get("code") or "").strip()
            n = (row.get("name") or "").strip()
            if c and n:
                names[c] = n
    except Exception:
        pass
    _SYMBOL_NAME_CACHE = names
    return names


def _tx_symbol(code: str, market: int | None = None) -> str:
    m = tdx_store.market_id(code) if market is None else market
    prefix = {0: "sz", 1: "sh", 2: "bj"}[m]
    return f"{prefix}{code}"


# 指数住在哪个市场。只有和深市股票同号的才必须列在这里——`000300`/`000852`/`000905`
# 前缀都是 0，`market_id()` 会把它们发去深市。`399006` 本身就在深市，不需要覆盖。
_INDEX_MARKET: dict[str, int] = {
    "000001": 1,  # 上证指数（同号 000001 是深市平安银行，所以只能显式声明）
    "000016": 1,  # 上证50
    "000300": 1,  # 沪深300
    "000905": 1,  # 中证500
    "000852": 1,  # 中证1000（同号 000852 是深市石化机械）
}


def _guard_challenge(source: str, text: str) -> None:
    """腾讯/新浪把挑战页或限流错误当 200 返回。命中特征就抛 SourceRateLimited。

    原来这类响应会被静默解析成空 dict，看起来和「网络没通」一样；分开之后上层才能
    记「限流冷却」而不是「普通超时冷却」——两者该给的惩罚不一样（20s vs 5s）。
    """
    head = text[:300]
    if is_rate_limited(body=head):
        raise SourceRateLimited(source, head[:80].replace("\n", " "))


def _fetch_tencent_raw(pairs: list[tuple[int, str]], timeout: float = 6.0) -> dict[str, dict]:
    if not pairs:
        return {}
    syms = ",".join(_tx_symbol(c, m) for m, c in pairs)
    url = f"https://qt.gtimg.cn/q={syms}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    text = urllib.request.urlopen(req, timeout=timeout).read().decode("gbk", "replace")
    _guard_challenge("tencent", text)
    out: dict[str, dict] = {}
    for line in text.splitlines():
        if '="' not in line:
            continue
        parts = line.split('="', 1)[1].rstrip('";').split("~")
        if len(parts) < 38:
            continue
        code = parts[2].strip()
        if not code:
            continue

        def _f(idx: int) -> float:
            try:
                return float(parts[idx]) if idx < len(parts) and parts[idx] else 0.0
            except ValueError:
                return 0.0

        def _i(idx: int) -> int:
            try:
                return int(float(parts[idx])) * 100 if idx < len(parts) and parts[idx] else 0
            except ValueError:
                return 0

        bids = [_f(9), _f(11), _f(13), _f(15), _f(17)]
        bid_vols = [_i(10), _i(12), _i(14), _i(16), _i(18)]
        asks = [_f(19), _f(21), _f(23), _f(25), _f(27)]
        ask_vols = [_i(20), _i(22), _i(24), _i(26), _i(28)]
        vol_hands = _f(36)
        amt_wan = _f(37)
        turn = _f(38) if len(parts) > 38 and parts[38] else None
        mcap = _f(45) if len(parts) > 45 and parts[45] else None
        pe_dyn = (_f(52) or _f(39)) if len(parts) > 39 else 0.0
        pb = _f(46) if len(parts) > 46 and parts[46] else None
        out[code] = {
            "name": parts[1].strip(),
            "price": _f(3),
            "last_close": _f(4),
            "open": _f(5),
            "high": _f(33),
            "low": _f(34),
            "volume": vol_hands,
            "amount": amt_wan * 10000.0,
            "bids": bids,
            "asks": asks,
            "bid_vols": bid_vols,
            "ask_vols": ask_vols,
            "turnover_rate": turn,
            "market_cap": mcap,
            "pe_dyn": pe_dyn or None,
            "pb": pb,
            "quote_ts": _parse_tencent_ts(parts[30]) if len(parts) > 30 else "",
        }
    return out


def _fetch_sina_raw(pairs: list[tuple[int, str]], timeout: float = 6.0) -> dict[str, dict]:
    if not pairs:
        return {}
    syms = ",".join(_tx_symbol(c, m) for m, c in pairs)
    url = f"https://hq.sinajs.cn/list={syms}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://finance.sina.com.cn",
        },
    )
    text = urllib.request.urlopen(req, timeout=timeout).read().decode("gbk", "replace")
    _guard_challenge("sina", text)
    out: dict[str, dict] = {}
    for line in text.splitlines():
        m = re.match(r"var hq_str_(?:sh|sz|bj)(\d{6})=\"(.*)\";", line.strip())
        if not m:
            continue
        code = m.group(1)
        parts = m.group(2).split(",")
        if len(parts) < 30:
            continue

        def _f(idx: int) -> float:
            try:
                return float(parts[idx]) if parts[idx] else 0.0
            except ValueError:
                return 0.0

        def _i(idx: int) -> int:
            try:
                return int(round(float(parts[idx]))) if parts[idx] else 0
            except ValueError:
                return 0

        bids = [_f(11), _f(13), _f(15), _f(17), _f(19)]
        bid_vols = [_i(10), _i(12), _i(14), _i(16), _i(18)]
        asks = [_f(21), _f(23), _f(25), _f(27), _f(29)]
        ask_vols = [_i(20), _i(22), _i(24), _i(26), _i(28)]
        out[code] = {
            "name": parts[0].strip(),
            "open": _f(1),
            "last_close": _f(2),
            "price": _f(3),
            "high": _f(4),
            "low": _f(5),
            "volume": _f(8) / 100.0,
            "amount": _f(9),
            "bids": bids,
            "asks": asks,
            "bid_vols": bid_vols,
            "ask_vols": ask_vols,
            "turnover_rate": None,
            "market_cap": None,
            "quote_ts": _parse_sina_ts(parts[30], parts[31]) if len(parts) > 31 else "",
        }
    return out


def fetch_lof_nav(code: str) -> float | None:
    """Fetch LOF IOPV / latest official DWJZ with 5-min cache."""
    now = time.time()
    cached = _LOF_NAV_CACHE.get(code)
    if cached and (now - cached[0]) < _LOF_NAV_TTL:
        return cached[1]

    nav: float | None = None
    # 1. Try fundgz (works for many domestic LOFs)
    try:
        url = f"https://fundgz.1234567.com.cn/js/{code}.js"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        body = urllib.request.urlopen(req, timeout=4).read().decode("utf-8", "replace")
        m = re.search(r"jsonpgz\((\{.*?\})\)", body)
        if m:
            payload = json.loads(m.group(1))
            val = float(payload.get("gsz") or payload.get("dwjz") or 0)
            if val > 0:
                nav = val
    except Exception:
        pass

    # 2. Fallback to Eastmoney official NAV history (covers QDII oil LOFs)
    if nav is None:
        try:
            url = f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex=1&pageSize=2"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"},
            )
            data = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
            rows = (data.get("Data") or {}).get("LSJZList") or []
            if rows:
                val = float(rows[0].get("DWJZ") or 0)
                if val > 0:
                    nav = val
        except Exception:
            pass

    _LOF_NAV_CACHE[code] = (now, nav)
    return nav


_SOURCES = ("tdx", "tencent", "sina")


def _source_allowed(source: str) -> bool:
    """该源此刻是否该试：未冷却 → 试；三源全在冷却 → 兜底放行最早到期的那个。"""
    if not _CIRCUIT.cooling(source):
        return True
    if all(_CIRCUIT.cooling(s) for s in _SOURCES):
        return _CIRCUIT.pick(_SOURCES) == source
    return False


def _note_failure(source: str, exc: BaseException) -> None:
    """把一次失败记进源冷却：限流/挑战 20s，普通超时/连接失败 5s。"""
    rl = is_rate_limited(status_code=getattr(exc, "code", None), exc=exc)
    _CIRCUIT.note_failure(source, rate_limited=rl)


def fetch_quotes(
    codes: list[str],
    use_tdx: bool = True,
    enrich_meta: bool = True,
    fetch_iopv: bool = True,
    index_codes: set[str] | None = None,
    chain_deadline: float = 10.0,
    max_age_sec: float = DEFAULT_QUOTE_MAX_AGE_SEC,
) -> dict[str, Quote]:
    """Fetch real-time quotes for up to N codes with TDX -> Tencent -> Sina fallback.

    ``index_codes`` 用来声明这批代码里哪些是**指数**。必要，不是保险：
    `000300`（沪深300）、`000852`（中证1000）、`000905`（中证500）这些沪市
    指数与深市股票同号，`tdx_store.market_id()` 只按前缀推断，会把它们当成
    深市查询——`000300` 查不到东西、`000852` 直接查成深市股票「石化机械」。

    ``chain_deadline`` 是整条链的总时间预算（秒，默认 10s）。每一跳的 timeout 取
    `min(单源上限, 剩余预算)`，预算耗尽即止损返回已取到的结果，不再死等后续源。
    传 0 或负数表示不设预算（完全退回旧行为，逐跳各自用满单源 timeout）。
    """
    cleaned = [clean_code(c) for c in dict.fromkeys(codes) if clean_code(c)]
    if not cleaned:
        return {}

    idx = set(index_codes or ())
    pairs = [(_INDEX_MARKET.get(c, tdx_store.market_id(c)) if c in idx else tdx_store.market_id(c), c)
             for c in cleaned]
    now_dt = datetime.now(timezone.utc).astimezone()
    now_iso = now_dt.isoformat(timespec="seconds")
    names_cache = _load_symbol_names()
    result: dict[str, Quote] = {}

    budget = ChainBudget(chain_deadline) if chain_deadline and chain_deadline > 0 else None

    def _tmo(cap: float) -> float:
        """本跳可用 timeout；<=0 表示预算已耗尽，别再试。"""
        if budget is None:
            return cap
        return budget.slice(cap)

    # 1. TDX primary
    tdx_tmo = _tmo(config.TDX_TIMEOUT)
    if use_tdx and _source_allowed("tdx") and tdx_tmo > 0:
        try:
            with TdxClient(timeout=tdx_tmo, candidates=config.TDX_SERVERS) as client:
                for start in range(0, len(pairs), 80):
                    batch = pairs[start : start + 80]
                    for raw in client.quotes(batch):
                        code = raw["code"]
                        asset_type, t_plus_0 = classify_basic(code)
                        result[code] = Quote(
                            code=code,
                            name=names_cache.get(code, ""),
                            market=int(raw["market"]),
                            asset_type=asset_type,
                            t_plus_0=t_plus_0,
                            price=float(raw["price"]),
                            last_close=float(raw["last_close"]),
                            open=float(raw["open"]),
                            high=float(raw["high"]),
                            low=float(raw["low"]),
                            volume=float(raw["volume"]),
                            amount=float(raw["amount"]),
                            bids=[float(x) for x in raw["bid"]],
                            asks=[float(x) for x in raw["ask"]],
                            bid_vols=[int(v) * 100 for v in raw["bid_volume"]],
                            ask_vols=[int(v) * 100 for v in raw["ask_volume"]],
                            ts=now_iso,
                            source="tdx",
                        )
            _CIRCUIT.note_success("tdx")
        except (TdxConnectionError, OSError, ValueError, KeyError) as e:
            _note_failure("tdx", e)

    # 2. Enrich missing names/turnover/mcap OR fallback for missing codes via Tencent
    need_tx = [
        (m, c)
        for m, c in pairs
        if c not in result
        or (enrich_meta and (not result[c].name or result[c].turnover_rate is None))
    ]
    if need_tx:
        tx_tmo = _tmo(6.0)
        if tx_tmo > 0 and _source_allowed("tencent"):
            try:
                tx_map = _fetch_tencent_raw(need_tx, timeout=tx_tmo)
                _CIRCUIT.note_success("tencent")
            except Exception as e:      # noqa: BLE001 —— 含 SourceRateLimited
                _note_failure("tencent", e)
                tx_map = {}
            for m, c in need_tx:
                tx = tx_map.get(c)
                if not tx:
                    continue
                if c in result:
                    q = result[c]
                    if not q.name and tx["name"]:
                        q.name = tx["name"]
                    q.turnover_rate = tx["turnover_rate"]
                    q.market_cap = tx["market_cap"]
                    if q.pe_dyn is None:
                        q.pe_dyn = tx.get("pe_dyn")
                    if q.pb is None:
                        q.pb = tx.get("pb")
                    if not q.quote_ts and tx.get("quote_ts"):
                        q.quote_ts = tx["quote_ts"]
                else:
                    asset_type, t_plus_0 = classify_basic(c)
                    result[c] = Quote(
                        code=c,
                        name=tx["name"] or names_cache.get(c, ""),
                        market=m,
                        asset_type=asset_type,
                        t_plus_0=t_plus_0,
                        price=tx["price"],
                        last_close=tx["last_close"],
                        open=tx["open"],
                        high=tx["high"],
                        low=tx["low"],
                        volume=tx["volume"],
                        amount=tx["amount"],
                        bids=tx["bids"],
                        asks=tx["asks"],
                        bid_vols=tx["bid_vols"],
                        ask_vols=tx["ask_vols"],
                        turnover_rate=tx["turnover_rate"],
                        market_cap=tx["market_cap"],
                        pe_dyn=tx.get("pe_dyn"),
                        pb=tx.get("pb"),
                        ts=now_iso,
                        quote_ts=tx.get("quote_ts", ""),
                        source="tencent",
                    )

    # 3. Sina fallback for any still-missing codes
    still_missing = [(m, c) for m, c in pairs if c not in result]
    sina_tmo = _tmo(6.0)
    # 最后一跳不看冷却：冷却只是「别浪费预算反复撞」，而这里是本轮唯一还没试过、
    # 且已有代码一条报价都没拿到时的最后机会——全盲比多撞一次墙糟得多。
    if still_missing and sina_tmo > 0 and (_source_allowed("sina") or not result):
        try:
            sina_map = _fetch_sina_raw(still_missing, timeout=sina_tmo)
            _CIRCUIT.note_success("sina")
        except Exception as e:          # noqa: BLE001 —— 含 SourceRateLimited
            _note_failure("sina", e)
            sina_map = {}
        for m, c in still_missing:
            sn = sina_map.get(c)
            if not sn:
                continue
            asset_type, t_plus_0 = classify_basic(c)
            result[c] = Quote(
                code=c,
                name=sn["name"] or names_cache.get(c, ""),
                market=m,
                asset_type=asset_type,
                t_plus_0=t_plus_0,
                price=sn["price"],
                last_close=sn["last_close"],
                open=sn["open"],
                high=sn["high"],
                low=sn["low"],
                volume=sn["volume"],
                amount=sn["amount"],
                bids=sn["bids"],
                asks=sn["asks"],
                bid_vols=sn["bid_vols"],
                ask_vols=sn["ask_vols"],
                ts=now_iso,
                quote_ts=sn.get("quote_ts", ""),
                source="sina",
            )

    # 4. LOF IOPV & premium rate
    if fetch_iopv:
        for q in result.values():
            if q.asset_type == "lof" and q.price > 0:
                iopv = fetch_lof_nav(q.code)
                if iopv and iopv > 0:
                    q.iopv = iopv
                    q.premium_rate = (q.price - iopv) / iopv

    # 5. Evaluate continuous-session quote freshness (non-destructive)
    for q in result.values():
        q.stale = is_quote_stale(q.quote_ts, volume=q.volume, now=now_dt, max_age_sec=max_age_sec)

    return result


def fetch_quotes_with_audit(
    codes: list[str],
    *,
    use_tdx: bool = True,
    enrich_meta: bool = True,
    fetch_iopv: bool = True,
    index_codes: set[str] | None = None,
    chain_deadline: float = 10.0,
    trade_date: str | None = None,
    gate: FailClosedGate | None = None,
) -> tuple[dict[str, Quote], DataAudit]:
    """带显式 `DataAudit` 的批量取数入口，不破坏 `fetch_quotes()` 原签名。

    返回 `(quotes, audit)`；调用方可直接把 `audit.badge()` 贴进盘后复盘卡片，
    或依据 `audit.healthy` 决定是否放行后续选股/风控动作。
    """
    cleaned = [clean_code(c) for c in dict.fromkeys(codes) if clean_code(c)]
    started = time.perf_counter()
    quotes = fetch_quotes(
        cleaned,
        use_tdx=use_tdx,
        enrich_meta=enrich_meta,
        fetch_iopv=fetch_iopv,
        index_codes=index_codes,
        chain_deadline=chain_deadline,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    day = trade_date or datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    primary = "tdx" if use_tdx else "tencent"
    actual_sources = [q.source for q in quotes.values() if q.source]
    stale_count = sum(1 for q in quotes.values() if q.stale)
    reason = ""
    if cleaned and not quotes:
        reason = "all_sources_failed"
    elif primary not in actual_sources and actual_sources:
        reason = f"fallback_from_{primary}"
    elif len(quotes) < len(cleaned):
        reason = f"partial_missing_{len(cleaned) - len(quotes)}"
    elif stale_count > 0:
        reason = f"stale_quotes_{stale_count}"
    audit = DataAudit.from_batch(
        trade_date=day,
        primary_source=primary,
        actual_sources=actual_sources,
        expected=len(cleaned),
        ok=len(quotes),
        degrade_reason=reason,
        gate=gate,
        elapsed_ms=elapsed_ms,
        stale_count=stale_count,
    )
    return quotes, audit
