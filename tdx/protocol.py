"""通达信行情协议（2026-09 之后的版本）。

通达信 2026-09 起拒绝了旧版 pytdx / mootdx 的请求：服务端要求新的版本标识
(``18 7b 00 01``)、新的握手包（``tdxlevel``），并且 K 线响应中的成交量/成交额
从 u32 改成了 f32。本模块只实现本工具箱需要的 5 个命令，避免依赖第三方库：

===============  ==========================================================
命令              用途
===============  ==========================================================
``security_count`` 某市场证券总数
``security_list``  分页证券列表（代码/名称/小数位）
``bars``           日/周/月/分钟 K 线（每页最多 800 根）
``xdxr``           除权除息（用于复权）
``quotes``         实时五档行情
===============  ==========================================================

报文结构：16 字节响应头 ``<IIIHH``，其中最后两个字段是压缩后/解压后的长度；
两者不等时 body 是 zlib 流。
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass

# 2026-09 新协议要求的版本标识（旧版为 0x01016408）
VERSION = 0x01007B18
HEADER = struct.Struct("<IIIHH")
HEADER_SIZE = HEADER.size

# 握手：0c02 探测 + 0c03 tdxlevel 认证
SETUP_PROBE = bytes.fromhex("0c0218940001030003000d0001")
SETUP_AUTH = bytes.fromhex(
    "0c031899000120002000db0f7464786c6576656c"
    "000000295cf740110000000000000000000000000005"
)

MARKET_SZ = 0
MARKET_SH = 1
MARKET_BJ = 2

#: category → 名称。0/1/2/3 为分钟线，4/9 为日线，5 周，6 月，7 年，8 1分钟
CATEGORY_NAMES = {
    0: "5min",
    1: "15min",
    2: "30min",
    3: "60min",
    4: "day",
    5: "week",
    6: "month",
    7: "year",
    8: "1min",
    9: "day",
}

MAX_PAGE = 800


class TdxProtocolError(RuntimeError):
    """协议层错误（连接失败、响应截断等）。"""


@dataclass(frozen=True)
class Bar:
    date: str          # YYYY-MM-DD（分钟线 YYYYMMDDHHMM）
    open: float
    high: float
    low: float
    close: float
    volume: float      # 股
    amount: float      # 元


@dataclass(frozen=True)
class Security:
    code: str
    name: str
    market: int
    decimal_point: int = 2
    volunit: int = 100
    pre_close: float = 0.0


@dataclass(frozen=True)
class XdxrEvent:
    date: str
    category: int
    fenhong: float = 0.0       # 每 10 股分红（元）
    peigujia: float = 0.0      # 配股价
    songzhuangu: float = 0.0   # 每 10 股送转股
    peigu: float = 0.0         # 每 10 股配股数
    suogu: float = 0.0         # 缩股比例


# ---------------------------------------------------------------- 变长解码


def get_volume(raw: int) -> float:
    """解码通达信的“浮点体积”整数（pytdx 同款算法）。"""
    logpoint = raw >> 24
    hleax = (raw >> 16) & 0xFF
    lheax = (raw >> 8) & 0xFF
    lleax = raw & 0xFF

    dw_ecx = logpoint * 2 - 0x7F
    dw_edx = logpoint * 2 - 0x86
    dw_esi = logpoint * 2 - 0x8E
    dw_eax = logpoint * 2 - 0x96

    tmp_eax = abs(dw_ecx)
    dbl_xmm6 = 2.0 ** tmp_eax
    if dw_ecx < 0:
        dbl_xmm6 = 1.0 / dbl_xmm6

    if hleax > 0x80:
        tmpdbl_xmm3 = 2.0 ** (dw_edx + 1)
        dbl_xmm0 = 2.0 ** dw_edx * 128.0
        dbl_xmm0 += (hleax & 0x7F) * tmpdbl_xmm3
        dbl_xmm4 = dbl_xmm0
    else:
        dbl_xmm0 = (2.0 ** dw_edx) * hleax if dw_edx >= 0 else (1 / (2.0 ** dw_edx)) * hleax
        dbl_xmm4 = dbl_xmm0

    dbl_xmm3 = (2.0 ** dw_esi) * lheax
    dbl_xmm1 = (2.0 ** dw_eax) * lleax
    if hleax & 0x80:
        dbl_xmm3 *= 2.0
        dbl_xmm1 *= 2.0

    return dbl_xmm6 + dbl_xmm4 + dbl_xmm3 + dbl_xmm1


def get_price(data: bytes, pos: int) -> tuple[int, int]:
    """解码带符号的变长整数价格差分。返回 (value, new_pos)。"""
    pos_byte = 6
    bdata = data[pos]
    intdata = bdata & 0x3F
    sign = bool(bdata & 0x40)
    while bdata & 0x80:
        pos += 1
        bdata = data[pos]
        intdata += (bdata & 0x7F) << pos_byte
        pos_byte += 7
    pos += 1
    return (-intdata if sign else intdata), pos


# ---------------------------------------------------------------- 请求构造


def build_count_request(market: int) -> bytes:
    return (
        bytes.fromhex("0c0c186c0001080008004e04")
        + struct.pack("<H", market)
        + bytes.fromhex("75c73301")
    )


def build_list_request(market: int, start: int) -> bytes:
    return (
        bytes.fromhex("0c0118640101060006005004")
        + struct.pack("<HH", market, start)
    )


def build_bars_request(
    category: int, market: int, code: str, start: int = 0, count: int = MAX_PAGE
) -> bytes:
    count = max(1, min(int(count), MAX_PAGE))
    values = (
        0x10C,
        VERSION,
        0x1C,
        0x1C,
        0x052D,
        market,
        code.encode("ascii"),
        category,
        1,
        start,
        count,
        0,
        0,
        0,
    )
    return struct.pack("<HIHHHH6sHHHHIIH", *values)


def build_xdxr_request(market: int, code: str) -> bytes:
    return (
        bytes.fromhex("0c1f187600010b000b000f000100")
        + struct.pack("<B6s", market, code.encode("ascii"))
    )


def build_quotes_request(items: list[tuple[int, str]]) -> bytes:
    count = len(items)
    pkg_len = count * 7 + 12
    head = struct.pack("<HIHHIIHH", 0x10C, 0x02006320, pkg_len, pkg_len, 0x5053E, 0, 0, count)
    body = b"".join(struct.pack("<B6s", market, code.encode("ascii")) for market, code in items)
    return head + body


# ---------------------------------------------------------------- 响应解析

_ZLIB_MAGIC = b"\x78\x9c"


def parse_header(raw: bytes) -> tuple[int, int]:
    """返回 (压缩长度, 解压长度)。"""
    if len(raw) != HEADER_SIZE:
        raise TdxProtocolError(f"响应头长度异常: {len(raw)} != {HEADER_SIZE}")
    _, _, _, zip_size, unzip_size = HEADER.unpack(raw)
    return zip_size, unzip_size


def decompress_body(body: bytes, zip_size: int, unzip_size: int) -> bytes:
    if zip_size == unzip_size:
        return body
    try:
        return zlib.decompress(body)
    except zlib.error:
        # 少数节点会直接返回带有 78 9c 前缀的明文，做一次兜底
        index = body.find(_ZLIB_MAGIC)
        if index >= 0:
            try:
                return body[:index] + zlib.decompress(body[index:])
            except zlib.error:
                pass
        raise


def parse_count(body: bytes) -> int:
    if len(body) < 2:
        return 0
    return struct.unpack("<H", body[:2])[0]


def parse_list(body: bytes, market: int) -> list[Security]:
    if len(body) < 2:
        return []
    (count,) = struct.unpack("<H", body[:2])
    pos = 2
    out: list[Security] = []
    for _ in range(count):
        chunk = body[pos : pos + 29]
        if len(chunk) < 29:
            break
        code, volunit, name_bytes, _r1, decimal_point, pre_close_raw, _r2 = struct.unpack(
            "<6sH8s4sBI4s", chunk
        )
        out.append(
            Security(
                code=code.decode("utf-8", "ignore"),
                name=name_bytes.decode("gbk", "ignore").strip("\x00 "),
                market=market,
                decimal_point=decimal_point or 2,
                volunit=volunit or 100,
                pre_close=get_volume(pre_close_raw),
            )
        )
        pos += 29
    return out


def parse_bars(body: bytes, category: int, is_index: bool = False) -> list[Bar]:
    """解析 K 线。

    指数 K 线比个股多 4 字节（上涨/下跌家数），其余结构相同；由调用方根据
    (market, code) 判断是否为指数。
    """
    if len(body) < 2:
        return []
    (count,) = struct.unpack("<H", body[:2])
    pos = 2
    prev = 0
    out: list[Bar] = []
    for _ in range(count):
        if category < 4 or category in (7, 8):
            zip_day, minutes = struct.unpack("<HH", body[pos : pos + 4])
            pos += 4
            year = (zip_day >> 11) + 2004
            month = (zip_day % 2048) // 100
            day = (zip_day % 2048) % 100
            if category < 4 or category == 8:
                date_str = f"{year:04d}{month:02d}{day:02d}{minutes // 60:02d}{minutes % 60:02d}"
            else:
                date_str = f"{year:04d}-{month:02d}-{day:02d}"
        else:
            (zip_day,) = struct.unpack("<I", body[pos : pos + 4])
            pos += 4
            year, month, day = zip_day // 10000, zip_day // 100 % 100, zip_day % 100
            date_str = f"{year:04d}-{month:02d}-{day:02d}"

        open_diff, pos = get_price(body, pos)
        close_diff, pos = get_price(body, pos)
        high_diff, pos = get_price(body, pos)
        low_diff, pos = get_price(body, pos)
        # 2026-09 起为 f32；旧版是 u32（此处按新协议解码）
        volume, amount = struct.unpack("<ff", body[pos : pos + 8])
        pos += 8
        if is_index:
            pos += 4  # up_count + down_count

        open_price = (open_diff + prev) / 1000
        close_price = (open_diff + prev + close_diff) / 1000
        high_price = (open_diff + prev + high_diff) / 1000
        low_price = (open_diff + prev + low_diff) / 1000
        prev = open_diff + prev + close_diff

        out.append(
            Bar(
                date=date_str,
                open=round(open_price, 4),
                high=round(high_price, 4),
                low=round(low_price, 4),
                close=round(close_price, 4),
                volume=float(volume),
                amount=float(amount),
            )
        )
    return out


def parse_xdxr(body: bytes) -> list[XdxrEvent]:
    if len(body) < 11:
        return []
    pos = 9
    (count,) = struct.unpack("<H", body[pos : pos + 2])
    pos += 2
    out: list[XdxrEvent] = []
    for _ in range(count):
        pos += 7
        pos += 1
        zip_day = struct.unpack("<I", body[pos : pos + 4])[0]
        pos += 4
        (category,) = struct.unpack("<B", body[pos : pos + 1])
        pos += 1
        year, month, day = zip_day // 10000, zip_day // 100 % 100, zip_day % 100

        fenhong = peigujia = songzhuangu = peigu = suogu = 0.0
        if category == 1:
            fenhong, peigujia, songzhuangu, peigu = struct.unpack("<ffff", body[pos : pos + 16])
        elif category in (11, 12):
            _, _, suogu, _ = struct.unpack("<IIfI", body[pos : pos + 16])
        elif category in (13, 14):
            # 期权/权证，跳过
            pass
        pos += 16
        out.append(
            XdxrEvent(
                date=f"{year:04d}-{month:02d}-{day:02d}",
                category=category,
                fenhong=float(fenhong or 0),
                peigujia=float(peigujia or 0),
                songzhuangu=float(songzhuangu or 0),
                peigu=float(peigu or 0),
                suogu=float(suogu or 0),
            )
        )
    return out


def parse_quotes(body: bytes) -> list[dict]:
    """解析盘口报价。返回字段：code/market/price/last_close/open/high/low/volume/amount/bid/ask。

    报价响应比 K 线多 2 字节前缀（``01 65``），先定位 count 再解析。
    """
    if len(body) < 6:
        return []
    out: list[dict] = []
    # 前缀偏移：正常为 2；兼容无前缀的节点
    offset = 2
    (probe,) = struct.unpack("<H", body[offset : offset + 2])
    if probe > 80:
        (probe,) = struct.unpack("<H", body[:2])
        offset = 0
    (count,) = struct.unpack("<H", body[offset : offset + 2])
    pos = offset + 2
    for _ in range(count):
        if pos + 9 > len(body):
            break
        market, code, _active1 = struct.unpack("<B6sH", body[pos : pos + 9])
        code_text = code.decode("ascii", "ignore")
        # 基金/ETF 报价以 0.001 元为单位，其余 0.01 元
        scale = 1000.0 if code_text.startswith(("1", "5")) else 100.0
        pos += 9
        base, pos = get_price(body, pos)
        last_close_diff, pos = get_price(body, pos)
        open_diff, pos = get_price(body, pos)
        high_diff, pos = get_price(body, pos)
        low_diff, pos = get_price(body, pos)
        _, pos = get_price(body, pos)  # reversed
        _, pos = get_price(body, pos)  # reversed
        volume, pos = get_price(body, pos)
        cur_volume, pos = get_price(body, pos)
        (amount,) = struct.unpack("<f", body[pos : pos + 4])
        pos += 4
        sell_volume, pos = get_price(body, pos)
        buy_volume, pos = get_price(body, pos)
        _, pos = get_price(body, pos)
        _, pos = get_price(body, pos)

        bids, asks, bid_vols, ask_vols = [], [], [], []
        for _ in range(5):
            bid, pos = get_price(body, pos)
            ask, pos = get_price(body, pos)
            bid_vol, pos = get_price(body, pos)
            ask_vol, pos = get_price(body, pos)
            bids.append((base + bid) / scale)
            asks.append((base + ask) / scale)
            bid_vols.append(bid_vol)
            ask_vols.append(ask_vol)

        # 单只记录尾部字段，保持后续记录对齐
        pos += 2
        for _ in range(4):
            _, pos = get_price(body, pos)
        pos += 4

        out.append(
            {
                "code": code_text,
                "market": market,
                "price": base / scale,
                "last_close": (base + last_close_diff) / scale,
                "open": (base + open_diff) / scale,
                "high": (base + high_diff) / scale,
                "low": (base + low_diff) / scale,
                "volume": float(volume),
                "cur_volume": float(cur_volume),
                "amount": float(amount),
                "bid": bids,
                "ask": asks,
                "bid_volume": bid_vols,
                "ask_volume": ask_vols,
                "sell_volume": float(sell_volume),
                "buy_volume": float(buy_volume),
            }
        )
    return out
