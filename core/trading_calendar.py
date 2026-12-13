#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中国 A 股交易日历（纯标准库，零第三方依赖）。

为什么需要它：crontab 只按 `1-5` 触发，没有法定节假日感知。后果不是「多跑几次」而是
**错跑**——定时任务在节假日 09:00 照常日切、清状态，09:30 采到的是上一交易日的
假数据；盘后脚本在节假日则空跑刷屏。休市判定做错的方向不对称：误判「开市」
多跑一轮无害，误判「休市」会让整个交易日静默空转。

判定分三层，从严到宽：

  1. **周末**（`weekday() >= 5`）恒非交易日 —— A 股没有周末调休补班开市这回事；
  2. **静态法定节假日表**（2025 / 2026 / 2027，按国务院办公厅节假日通知及沪深交易所休市公告录入，见 `_HOLIDAY_RANGES`）；
     另支持外部覆盖 `config.DATA_DIR/cn_holidays.json`（`{"holidays": [...], "extra_open": [...]}`），
     跨年不必改代码：文件不存在 / 解析失败 / 结构不对一律安全忽略，绝不抛给上层；
  3. **09:33 盘中自证** —— 静态表说过是交易日，再用 `sh000001` 的最新行情日期反证今天
     到底开不开市。这是防静态表过时的兜底（新增法定假日、临时休市）。**接口失败 ≠ 休市**：
     超时 / HTTP 异常 / 解析失败一律返回「交易日 + uncertain」，不写休市缓存、允许后续
     轮次重试，让主流程继续跑并由原有数据源告警兜底。

缓存：`config.DATA_DIR/live/calendar_probe.json`，按 `YYYYMMDD` 键，经 `core.atomic_io`
原子写（同目录临时文件 + `fsync` + `os.replace`）。当天一旦自证成功，后续每分钟的调用零网络请求。

典型用法（定时任务入口）::

    from core.trading_calendar import is_cn_trading_day, skip_if_closed

    if skip_if_closed(force=args.force):   # 非交易日打印一行 [CAL] 并返回 True
        return 0
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from core.atomic_io import atomic_write_json

try:                       # 仓库根在 sys.path 时正常导入；单测/独立脚本下退化到默认值
    import config
except Exception:          # noqa: BLE001
    config = None          # type: ignore[assignment]

__all__ = [
    "is_cn_trading_day",
    "is_trading_day",
    "skip_if_closed",
    "in_change_freeze",
    "today8",
    "now_hhmm",
    "holiday_reason",
    "probe_cache_path",
    "override_path",
    "PROBE_HHMM",
    "FREEZE_EXIT_CODE",
]

# 09:33 之后才自证：开盘 3 分钟足够让行情接口把「今日」的日期刷出来；
# 之前只能用静态表（此时探针多半还返回上一交易日，会把正常交易日误判成休市）。
PROBE_HHMM = "0933"

# 交易所休市公告 / 国务院办公厅节假日通知录入（2025 上证公告〔2024〕38 号；2027 国办发明电〔2026〕10 号）。
# 每项 = (名称, 起始日, 结束日)，含区间内的周末（周末本就被第 1 层挡掉，写全只为可读）。
_HOLIDAY_RANGES: dict[str, tuple[tuple[str, str, str], ...]] = {
    "2025": (
        ("元旦", "2025-01-01", "2025-01-01"),
        ("春节", "2025-01-28", "2025-02-04"),
        ("清明", "2025-04-04", "2025-04-06"),
        ("劳动节", "2025-05-01", "2025-05-05"),
        ("端午", "2025-05-31", "2025-06-02"),
        ("国庆中秋", "2025-10-01", "2025-10-08"),
    ),
    "2026": (
        ("元旦", "2026-01-01", "2026-01-03"),
        ("春节", "2026-02-15", "2026-02-23"),
        ("清明", "2026-04-04", "2026-04-06"),
        ("劳动节", "2026-05-01", "2026-05-05"),
        ("端午", "2026-06-19", "2026-06-21"),
        ("中秋", "2026-09-25", "2026-09-27"),
        ("国庆", "2026-10-01", "2026-10-07"),
    ),
    "2027": (
        ("元旦", "2027-01-01", "2027-01-03"),
        ("春节", "2027-02-05", "2027-02-13"),
        ("清明", "2027-04-03", "2027-04-05"),
        ("劳动节", "2027-05-01", "2027-05-05"),
        ("端午", "2027-06-09", "2027-06-09"),
        ("中秋", "2027-09-15", "2027-09-15"),
        ("国庆", "2027-10-01", "2027-10-07"),
    ),
}


def _expand(ranges: dict[str, tuple[tuple[str, str, str], ...]]) -> dict[str, str]:
    """(名称, 起, 止) → {YYYYMMDD: 名称}。"""
    out: dict[str, str] = {}
    for rows in ranges.values():
        for name, start, end in rows:
            d0 = datetime.strptime(start, "%Y-%m-%d").date()
            d1 = datetime.strptime(end, "%Y-%m-%d").date()
            cur = d0
            while cur <= d1:
                out[cur.strftime("%Y%m%d")] = name
                cur = cur.fromordinal(cur.toordinal() + 1)
    return out


_HOLIDAY: dict[str, str] = _expand(_HOLIDAY_RANGES)

_UA = {"User-Agent": "Mozilla/5.0"}
_OVERRIDE_CACHE: tuple[tuple[str, float], tuple[set[str], set[str]]] | None = None


# ---------------------------------------------------------------- 路径与时间


def _data_dir() -> Path:
    if config is not None:
        return Path(getattr(config, "DATA_DIR", Path.cwd() / "data"))
    return Path.cwd() / "data"


def override_path() -> Path:
    """外部覆盖文件位置（`config.DATA_DIR/cn_holidays.json`）。"""
    return _data_dir() / "cn_holidays.json"


def probe_cache_path() -> Path:
    """09:33 自证缓存位置（`config.DATA_DIR/live/calendar_probe.json`）。"""
    return _data_dir() / "live" / "calendar_probe.json"


try:
    from zoneinfo import ZoneInfo

    _CN_TZ = ZoneInfo("Asia/Shanghai")
except Exception:          # noqa: BLE001 —— 极简容器缺 tzdata 时退化到固定 UTC+8
    _CN_TZ = timezone(timedelta(hours=8))


def _now_cn() -> datetime:
    """显式返回北京时间（Asia/Shanghai），避免宿主机/容器为 UTC 或海外时区导致错位。"""
    return datetime.now(_CN_TZ)


def today8() -> str:
    return _now_cn().strftime("%Y%m%d")


def now_hhmm() -> str:
    return _now_cn().strftime("%H%M")


def _norm_day(day) -> str | None:
    """date / datetime / "YYYY-MM-DD" / "YYYYMMDD" → "YYYYMMDD"；认不出返回 None。"""
    if day is None:
        return today8()
    if isinstance(day, datetime):
        return day.strftime("%Y%m%d")
    if isinstance(day, date):
        return day.strftime("%Y%m%d")
    s = re.sub(r"\D", "", str(day))
    return s[:8] if len(s) >= 8 else None


# ---------------------------------------------------------------- 外部覆盖


def _load_override() -> tuple[set[str], set[str]]:
    """读 cn_holidays.json → (holidays, extra_open)。任何异常都退化成空集，绝不抛。"""
    global _OVERRIDE_CACHE
    p = override_path()
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return set(), set()
    key = (str(p), mtime)
    if _OVERRIDE_CACHE is not None and _OVERRIDE_CACHE[0] == key:
        return _OVERRIDE_CACHE[1]
    holidays: set[str] = set()
    extra_open: set[str] = set()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for x in raw.get("holidays") or []:
                d = _norm_day(x)
                if d:
                    holidays.add(d)
            for x in raw.get("extra_open") or []:
                d = _norm_day(x)
                if d:
                    extra_open.add(d)
    except Exception:      # noqa: BLE001 —— 损坏/半截文件：当作没有覆盖，不阻断主流程
        holidays, extra_open = set(), set()
    _OVERRIDE_CACHE = (key, (holidays, extra_open))
    return holidays, extra_open


def holiday_reason(day=None) -> str | None:
    """该日休市原因（`"春节"` / `"weekend"` / `"holiday:external"`）；交易日返回 None。"""
    day8 = _norm_day(day)
    if not day8:
        return None
    holidays, extra_open = _load_override()
    if day8 in extra_open:
        return None
    try:
        wd = datetime.strptime(day8, "%Y%m%d").weekday()
    except ValueError:
        return None
    if wd >= 5:
        return "weekend"
    if day8 in holidays:
        return "holiday:external"
    return _HOLIDAY.get(day8)


# ---------------------------------------------------------------- 自证缓存


def _read_probe_cache() -> dict:
    try:
        raw = json.loads(probe_cache_path().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:      # noqa: BLE001
        return {}


def _write_probe_cache(day8: str, is_trading: bool, probe_date: str, source: str) -> None:
    """原子写（core.atomic_io：同目录临时文件 + fsync + os.replace）。

    写失败只影响缓存命中率，不影响判定。
    """
    p = probe_cache_path()
    try:
        data = _read_probe_cache()
        data[day8] = {
            "date": day8,
            "is_trading_day": bool(is_trading),
            "source": source,
            "probe_date": probe_date,
            "ts": _now_cn().isoformat(timespec="seconds"),
        }
        # 只留最近 30 天，防文件无限长
        if len(data) > 30:
            for k in sorted(data)[:-30]:
                data.pop(k, None)
        atomic_write_json(p, data)
    except Exception:      # noqa: BLE001 —— 缓存写不进去就算了，不能拖垮判定
        pass


# ---------------------------------------------------------------- 盘中探针


def _digits8(field: str) -> str | None:
    """从 "20261203150003" / "2026-12-03" 里抠出 YYYYMMDD。"""
    d = re.sub(r"\D", "", field or "")
    if len(d) < 8:
        return None
    d = d[:8]
    try:
        datetime.strptime(d, "%Y%m%d")
    except ValueError:
        return None
    return d


def _probe_tencent(timeout: float = 4.0) -> str | None:
    """主源：qt.gtimg.cn 的 sh000001，字段 [30] = 行情时间戳。"""
    url = "https://qt.gtimg.cn/q=sh000001"
    req = urllib.request.Request(url, headers=_UA)
    raw = urllib.request.urlopen(req, timeout=timeout).read().decode("gbk", "replace")
    for line in raw.splitlines():
        if '="' not in line:
            continue
        parts = line.split('="', 1)[1].rstrip('";').split("~")
        if len(parts) > 30:
            d = _digits8(parts[30])
            if d:
                return d
    return None


def _probe_sina(timeout: float = 4.0) -> str | None:
    """备源：hq.sinajs.cn 的 sh000001，字段 [30] = 日期（"2026-12-03"）。"""
    url = "https://hq.sinajs.cn/list=sh000001"
    req = urllib.request.Request(
        url, headers={**_UA, "Referer": "https://finance.sina.com.cn"}
    )
    raw = urllib.request.urlopen(req, timeout=timeout).read().decode("gbk", "replace")
    m = re.search(r'hq_str_sh000001="(.*)"', raw)
    if not m:
        return None
    parts = m.group(1).split(",")
    if len(parts) > 30:
        return _digits8(parts[30])
    return None


def _probe_market_date(timeout: float = 4.0) -> str | None:
    """两源依次试；全失败返回 None（调用方据此判「不确定」，绝不判休市）。"""
    for fn in (_probe_tencent, _probe_sina):
        try:
            d = fn(timeout)
            if d:
                return d
        except Exception:  # noqa: BLE001 —— 超时/HTTP/解析，逐个降级
            continue
    return None


# ---------------------------------------------------------------- 对外 API


def is_cn_trading_day(
    day=None,
    *,
    hhmm: str | None = None,
    allow_probe: bool = True,
    probe_fn=None,
) -> tuple[bool, str]:
    """判断是否中国 A 股交易日。

    Args:
        day: 目标日；None=今天。接受 `date` / `datetime` / `"2026-12-03"` / `"20261203"`。
        hhmm: "HHMM" 时间点；None=当前时刻。早于 09:33 不走探针。
        allow_probe: False 时只用静态判定，不发任何网络请求。
        probe_fn: 探针注入点（单测用），签名 `() -> "YYYYMMDD" | None`；不传走真实两源。

    Returns:
        `(is_trading_day, reason)`。reason 是给人看的原因标签，日志里直接用。

    红线：网络失败返回 `(True, "uncertain(...)")`，不写休市缓存。宁可多跑一轮，
    不可误判休市——误判休市会让整个交易日静默空转。
    """
    day8 = _norm_day(day)
    if not day8:
        return True, "uncertain(bad_date)"
    try:
        wd = datetime.strptime(day8, "%Y%m%d").weekday()
    except ValueError:
        return True, "uncertain(bad_date)"

    holidays, extra_open = _load_override()
    if day8 in extra_open:                       # 覆盖表显式开市，优先级最高
        return True, "extra_open"
    if wd >= 5:
        return False, "weekend"
    if day8 in holidays:
        return False, "holiday:external"
    name = _HOLIDAY.get(day8)
    if name:
        return False, f"holiday:{name}"

    # ---- 静态表判为交易日，下面开始自证 ----
    if not allow_probe:
        return True, "static"
    if day8 != today8():                         # 自证只对「今天」有意义
        return True, "static(not_today)"
    hh = hhmm or now_hhmm()
    if hh < PROBE_HHMM:
        return True, "static(before_0933)"

    cached = _read_probe_cache().get(day8)
    if isinstance(cached, dict) and "is_trading_day" in cached:
        return bool(cached["is_trading_day"]), f"probe_cache:{cached.get('source', '')}"

    fn = probe_fn or _probe_market_date
    try:
        probe_date = fn()
    except Exception:                            # noqa: BLE001 —— 注入的探针也可能抛
        probe_date = None
    if not probe_date:
        return True, "uncertain(probe_failed)"   # 关键红线：失败不判休市、不写缓存

    if probe_date == day8:
        _write_probe_cache(day8, True, probe_date, "intraday_self_proof")
        return True, "self_proof_open"
    if probe_date < day8:
        _write_probe_cache(day8, False, probe_date, "intraday_self_proof")
        return False, f"self_proof_closed(probe={probe_date})"
    # 探针给出未来日期 = 数据异常，按不确定处理
    return True, "uncertain(probe_future)"


def is_trading_day(day=None, **kw) -> bool:
    """只关心布尔值的简写。"""
    return is_cn_trading_day(day, **kw)[0]


def skip_if_closed(force: bool = False, *, hhmm: str | None = None, allow_probe: bool = True) -> bool:
    """定时任务入口用：休市日打印一行 `[CAL] holiday ...` 并返回 True（调用方应 `return 0`）。

    完全静默：只写 stdout 一行，不发任何通知、不写任何业务状态。
    `force=True`（对应各脚本的 `--force`）绕过检查，用于手工回补。
    """
    if force:
        return False
    ok, why = is_cn_trading_day(hhmm=hhmm, allow_probe=allow_probe)
    if ok:
        return False
    print(f"[CAL] holiday {today8()} (reason={why})", flush=True)
    return True


# ---------------------------------------------------------------- 变更冻结窗口
FREEZE_EXIT_CODE = 3
_DEFAULT_FREEZE_WINDOW = ("0915", "1505")


def in_change_freeze(
    hhmm: str | None = None,
    *,
    day=None,
    allow_probe: bool = False,
) -> tuple[bool, str]:
    """是否处于「变更冻结窗口」：交易日的 `config.FREEZE_WINDOW`（默认 09:15–15:05）。

    冻结窗口内不改任何影响撮合 / 账本 / 回放的代码与配置：盘中进程随时可能加载到
    半新半旧的代码，而回放类引擎一旦参数变了，上午已产出的意图会和已入账的对不上。

    返回 `(冻结中, 原因)`。代价是不对称的——多冻一会儿无害，盘中误改却可能留下
    撤不回来的账——所以默认只做静态日历判定且**拿不准一律按交易日冻结**：
    `allow_probe=False` 不发网络请求；即便开了探针，网络失败也会判成「交易日」。
    """
    hh = hhmm or now_hhmm()
    ok, why = is_cn_trading_day(day, allow_probe=allow_probe)
    if not ok:
        return False, f"休市（{why}），可改"
    start, end = getattr(config, "FREEZE_WINDOW", _DEFAULT_FREEZE_WINDOW) or _DEFAULT_FREEZE_WINDOW
    if start <= hh <= end:
        return True, f"交易日 {start}-{end} 变更冻结中（日历判定：{why}）"
    return False, f"交易日但不在冻结窗口 {start}-{end}（日历判定：{why}），可改"


if __name__ == "__main__":
    # 手工查某日是否交易日：python3 -m core.trading_calendar [YYYY-MM-DD]
    # 改代码前的冻结检查：python3 -m core.trading_calendar --freeze
    #   退出码 0 = 可改；3 = 冻结中（交易日 09:15-15:05），影响撮合/账本的改动留到收盘后。
    if len(sys.argv) > 1 and sys.argv[1] == "--freeze":
        _frozen, _why = in_change_freeze(allow_probe=True)
        print(f"[CAL] {'FROZEN' if _frozen else 'OPEN'} {_why}", flush=True)
        sys.exit(FREEZE_EXIT_CODE if _frozen else 0)
    _d = sys.argv[1] if len(sys.argv) > 1 else None
    _ok, _why = is_cn_trading_day(_d)
    print(f"{_norm_day(_d)} trading={_ok} reason={_why}")
