"""通达信本地数据存储（vipdoc 兼容）。

通达信日线文件 ``.day`` 是固定 32 字节记录::

    <I  date        YYYYMMDD
    <I  open        价格 × 10**decimal_point
    <I  high
    <I  low
    <I  close
    <f  amount      成交额（元）
    <I  volume      成交量（股）；reserved==1 时单位为手（超大成交量兜底）
    <I  reserved    0 普通 / 1 成交量按手存储（u32 溢出时）

价格小数位由证券类型决定：股票/指数 2 位，基金/ETF 3 位。
写出这种格式的好处是：同步出的数据既能被本工具箱读取，也能直接放进
通达信安装目录被客户端识别。
"""

from __future__ import annotations

import csv
import math
import os
import struct
import tempfile
from pathlib import Path

import config
from .protocol import Bar

DAY = struct.Struct("<IIIIIfII")
DAY_SIZE = DAY.size
UINT32_MAX = 0xFFFFFFFF

#: 基金/ETF 用 3 位小数
THREE_DECIMAL_PREFIXES = ("1", "5")


# ---------------------------------------------------------------- 代码 → 市场


def market_id(code: str) -> int:
    """6 位代码 → 通达信 market id（0 深、1 沪、2 北）。

    注意：ETF 里 5 开头在沪市、1 开头在深市；指数 000001/000300/000905
    等是沪市代码，与深市股票代码重名，需要调用方显式传 market。
    """
    if code.startswith(("60", "68", "69", "5", "9")):
        if code.startswith("92"):
            return 2
        return 1
    if code.startswith(("4", "8")):
        return 2
    return 0


def market_dir(code: str) -> str:
    return {0: "sz", 1: "sh", 2: "bj"}[market_id(code)]


def decimal_point(code: str, meta: dict | None = None) -> int:
    if meta and meta.get("decimal_point"):
        try:
            return int(meta["decimal_point"])
        except (TypeError, ValueError):
            pass
    return 3 if code.startswith(THREE_DECIMAL_PREFIXES) else 2


def day_path(code: str, vipdoc_dir: Path | str | None = None, market: int | None = None) -> Path:
    root = Path(vipdoc_dir or config.VIPDOC_DIR)
    market_id_ = market_id(code) if market is None else market
    market = {0: "sz", 1: "sh", 2: "bj"}[market_id_]
    return root / market / "lday" / f"{market}{code}.day"


def is_index(code: str, market: int | None = None) -> bool:
    """是否为指数代码（决定 K 线解析格式与存储目录）。"""
    market = market_id(code) if market is None else market
    if market == 1:
        return code.startswith(("000", "880", "881", "932", "950", "999"))
    if market == 0:
        return code.startswith(("395", "399"))
    return False


def security_type(code: str, market: int | None = None) -> str:
    """粗略分类：stock / etf / index / other。

    注意 000001 既是深市平安银行，也是沪市上证指数，必须结合 market 判断。
    """
    market = market_id(code) if market is None else market
    if is_index(code, market):
        return "index"
    if code.startswith(("51", "52", "56", "58", "59", "15", "16", "18")):
        return "etf"
    if code.startswith(("600", "601", "603", "605", "688", "689", "000", "001", "002", "003", "300", "301", "302", "43", "83", "87", "92")):
        return "stock"
    return "other"


# ---------------------------------------------------------------- 读写 .day


def last_bar_date(path: Path | str) -> str | None:
    """只读文件最后 32 字节，返回最后一根 K 线的日期（避免解析整个文件）。"""
    path = Path(path)
    try:
        size = path.stat().st_size
        if size < DAY_SIZE:
            return None
        with path.open("rb") as handle:
            handle.seek(-DAY_SIZE, os.SEEK_END)
            raw = handle.read(DAY_SIZE)
        (date_value,) = struct.unpack("<I", raw[:4])
        if date_value < 19900101:
            return None
        year, month, day = date_value // 10000, date_value // 100 % 100, date_value % 100
        return f"{year:04d}-{month:02d}-{day:02d}"
    except OSError:
        return None


def _parse_day_raw(raw: bytes, dp: int) -> list[Bar]:
    """把 .day 原始字节解析成 Bar 列表。`dp` 是价格小数位（股票/指数 2，ETF 3）。"""
    usable = len(raw) - len(raw) % DAY_SIZE
    bars: list[Bar] = []
    for offset in range(0, usable, DAY_SIZE):
        date, open_, high, low, close, amount, volume, reserved = DAY.unpack_from(raw, offset)
        if date < 19900101:
            continue
        years, month, day = date // 10000, date // 100 % 100, date % 100
        shares = volume if reserved == 1 else volume / 100.0  # 手
        bars.append(
            Bar(
                date=f"{years:04d}-{month:02d}-{day:02d}",
                open=open_ / (10**dp),
                high=high / (10**dp),
                low=low / (10**dp),
                close=close / (10**dp),
                volume=shares,
                amount=float(amount),
            )
        )
    return bars


def read_day_file(path: Path | str, code: str | None = None) -> list[Bar]:
    path = Path(path)
    if not path.is_file():
        return []
    return _parse_day_raw(path.read_bytes(), decimal_point(code or path.stem[2:]))


def read_tail_file(path: Path | str, code: str | None = None, max_bars: int = 200) -> list[Bar]:
    """只解析文件末尾 max_bars 根 K 线。

    全市场扫一遍时这点差别决定是几秒还是几分钟：9656 个 .day 里不少是几 MB 的历史，
    `read_day_file` 每次都整文件读进来。相关性、量比、5 日均额这些只要尾部的计算
    都该走这里（200 根 = 6.4KB）。解析与 `read_day_file` 共用 `_parse_day_raw`，
    两条路径不会漂移。
    """
    path = Path(path)
    if not path.is_file() or max_bars <= 0:
        return []
    try:
        size = path.stat().st_size
        if size < DAY_SIZE:
            return []
        take = min(max_bars, size // DAY_SIZE)
        with path.open("rb") as handle:
            handle.seek(-take * DAY_SIZE, os.SEEK_END)
            raw = handle.read(take * DAY_SIZE)
    except OSError:
        return []
    return _parse_day_raw(raw, decimal_point(code or path.stem[2:]))


def write_day_file(path: Path | str, bars: list[Bar], dp: int = 2) -> None:
    """原子写入（先写临时文件再替换），避免同步中断留下半个文件。

    自动跳过上游畸形记录（非有限值、负价或超出 uint32 上限的异常价/日期），
    防止单条脏数据把整只标的的 `.day` 同步炸掉。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    scale = 10**dp
    fd, tmp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            for bar in bars:
                try:
                    date = int(bar.date.replace("-", ""))
                except (AttributeError, ValueError):
                    continue
                if date < 19900101 or date > UINT32_MAX:
                    continue
                if not all(math.isfinite(v) for v in (bar.open, bar.high, bar.low, bar.close, bar.volume)):
                    continue
                o = int(round(bar.open * scale))
                h = int(round(bar.high * scale))
                l = int(round(bar.low * scale))
                c = int(round(bar.close * scale))
                if min(o, h, l, c) < 0 or max(o, h, l, c) > UINT32_MAX:
                    continue
                vol_raw = max(0.0, float(bar.volume))
                volume_shares = int(round(vol_raw * 100))
                reserved = 0
                if volume_shares > UINT32_MAX:
                    # 极少数巨量 ETF 的“股”会超过 u32：退化为手存储并打标记
                    volume_shares = min(UINT32_MAX, int(round(vol_raw)))
                    reserved = 1
                amt = float(bar.amount) if math.isfinite(bar.amount) else 0.0
                handle.write(DAY.pack(date, o, h, l, c, amt, volume_shares, reserved))
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def merge_bars(existing: list[Bar], fresh: list[Bar]) -> list[Bar]:
    """按日期合并；新数据覆盖旧数据，结果升序。"""
    if not fresh:
        return existing
    mapping = {bar.date: bar for bar in existing}
    mapping.update({bar.date: bar for bar in fresh})
    return [mapping[key] for key in sorted(mapping)]


def trim_since(bars: list[Bar], since: str | None) -> list[Bar]:
    if not since:
        return bars
    return [bar for bar in bars if bar.date >= since]


# ---------------------------------------------------------------- 标的元数据

_SYMBOL_FIELDS = (
    "symbol",
    "code",
    "name",
    "market",
    "decimal_point",
    "volunit",
    "type",
    "first_date",
    "last_date",
    "rows",
    "updated_at",
)


def symbol_key(code: str, market: int | None = None) -> str:
    """带市场前缀的键：sh600519 / sz000001 / bj830799。"""
    market = market_id(code) if market is None else market
    prefix = {0: "sz", 1: "sh", 2: "bj"}[market]
    return f"{prefix}{code}"


def load_symbols(path: Path | None = None) -> dict[str, dict]:
    """读取 symbols.csv，键为带市场前缀的 symbol。"""
    path = Path(path or config.SYMBOLS_FILE)
    if not path.is_file():
        return {}
    out: dict[str, dict] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            code = (row.get("code") or "").strip()
            if not code:
                continue
            key = (row.get("symbol") or "").strip() or symbol_key(code, int(row.get("market") or market_id(code)))
            out[key] = row
    return out


def save_symbols(rows: dict[str, dict], path: Path | None = None) -> None:
    path = Path(path or config.SYMBOLS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = [rows[key] for key in sorted(rows)]
    fd, tmp = tempfile.mkstemp(prefix="symbols", suffix=".csv", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=_SYMBOL_FIELDS)
            writer.writeheader()
            for row in ordered:
                writer.writerow({key: row.get(key, "") for key in _SYMBOL_FIELDS})
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def local_codes(vipdoc_dir: Path | str | None = None) -> list[str]:
    """扫描本地已下载的代码（不依赖 symbols.csv）。"""
    return sorted({code for _, code in local_securities(vipdoc_dir)})


def local_securities(vipdoc_dir: Path | str | None = None) -> list[tuple[int, str]]:
    """返回 (market, code)，用于区分 000001 这类股票/指数同码的情况。"""
    root = Path(vipdoc_dir or config.VIPDOC_DIR)
    out: list[tuple[int, str]] = []
    for market, prefix in (("sh", 1), ("sz", 0), ("bj", 2)):
        folder = root / market / "lday"
        if not folder.is_dir():
            continue
        for item in folder.glob(f"{market}*.day"):
            code = item.stem[2:]
            if len(code) == 6:
                out.append((prefix, code))
    return sorted(set(out), key=lambda pair: (pair[1], pair[0]))


def stats(vipdoc_dir: Path | str | None = None) -> dict:
    root = Path(vipdoc_dir or config.VIPDOC_DIR)
    codes = local_codes(root)
    files = list(root.glob("*/lday/*.day"))
    size = sum(item.stat().st_size for item in files if item.is_file())
    return {
        "root": str(root),
        "codes": len(codes),
        "files": len(files),
        "size_mb": round(size / 1024 / 1024, 1),
    }
