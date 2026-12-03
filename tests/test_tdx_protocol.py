"""Unit tests for tdx.protocol.parse_bars (minute timestamp & daily/index parity)."""

from __future__ import annotations

import struct
import unittest

from tdx import protocol as p


def _encode_price(val: int) -> bytes:
    """Encode signed integer using TDX variable-length price encoding."""
    sign = 0x40 if val < 0 else 0
    mag = abs(val)
    first = (mag & 0x3F) | sign
    mag >>= 6
    out = bytearray()
    if mag:
        out.append(first | 0x80)
        while mag:
            nxt = mag & 0x7F
            mag >>= 7
            out.append(nxt | (0x80 if mag else 0))
    else:
        out.append(first)
    return bytes(out)


def _zip_day(year: int, month: int, day: int) -> int:
    return ((year - 2004) << 11) + month * 100 + day


def _build_minute_body(rows: list[tuple[int, int, int, int, int, int, int, int, float, float]], is_index: bool = False) -> bytes:
    """Build raw TDX bar response body for minute categories (category < 4 or 8).

    Each row: (year, month, day, hour, minute, open_milli, close_milli, high_milli, low_milli, volume, amount).
    """
    buf = bytearray(struct.pack("<H", len(rows)))
    prev = 0
    for y, m, d, hh, mm, o, c, h, l, vol, amt in rows:
        buf.extend(struct.pack("<HH", _zip_day(y, m, d), hh * 60 + mm))
        open_diff = o - prev
        close_diff = c - o
        high_diff = h - o
        low_diff = l - o
        buf.extend(_encode_price(open_diff))
        buf.extend(_encode_price(close_diff))
        buf.extend(_encode_price(high_diff))
        buf.extend(_encode_price(low_diff))
        buf.extend(struct.pack("<ff", vol, amt))
        if is_index:
            buf.extend(struct.pack("<HH", 1200, 800))
        prev = c
    return bytes(buf)


def _build_daily_body(rows: list[tuple[int, int, int, int, int, int, int, float, float]]) -> bytes:
    buf = bytearray(struct.pack("<H", len(rows)))
    prev = 0
    for y, m, d, o, c, h, l, vol, amt in rows:
        buf.extend(struct.pack("<I", y * 10000 + m * 100 + d))
        buf.extend(_encode_price(o - prev))
        buf.extend(_encode_price(c - o))
        buf.extend(_encode_price(h - o))
        buf.extend(_encode_price(l - o))
        buf.extend(struct.pack("<ff", vol, amt))
        prev = c
    return bytes(buf)


class TestTdxProtocolParseBars(unittest.TestCase):
    def test_minute_bars_same_day_preserve_hhmm(self) -> None:
        body = _build_minute_body([
            (2026, 11, 30, 9, 45, 10000, 10120, 10150, 9980, 1234500.0, 12450000.0),
            (2026, 11, 30, 10, 0, 10120, 10160, 10200, 10100, 2345600.0, 23800000.0),
            (2026, 11, 30, 14, 45, 10150, 10160, 10180, 10140, 3456700.0, 35100000.0),
            (2026, 11, 30, 15, 0, 10160, 10230, 10230, 10150, 14234600.0, 145000000.0),
        ])
        bars = p.parse_bars(body, category=1, is_index=False)
        self.assertEqual(len(bars), 4)
        self.assertEqual(
            [b.date for b in bars],
            ["202611300945", "202611301000", "202611301445", "202611301500"],
        )
        self.assertAlmostEqual(bars[0].open, 10.0)
        self.assertAlmostEqual(bars[-1].close, 10.23)
        self.assertAlmostEqual(bars[-1].volume, 14234600.0)

    def test_minute_index_bars_skip_up_down_counts(self) -> None:
        body = _build_minute_body([
            (2026, 11, 30, 14, 45, 3300000, 3305000, 3308000, 3299000, 5000000.0, 1.0e9),
            (2026, 11, 30, 15, 0, 3305000, 3312000, 3315000, 3304000, 6000000.0, 1.2e9),
        ], is_index=True)
        bars = p.parse_bars(body, category=1, is_index=True)
        self.assertEqual([b.date for b in bars], ["202611301445", "202611301500"])
        self.assertAlmostEqual(bars[0].close, 3305.0)
        self.assertAlmostEqual(bars[1].close, 3312.0)

    def test_daily_bars_unchanged_format(self) -> None:
        body = _build_daily_body([
            (2026, 11, 27, 10000, 10100, 10200, 9950, 5000000.0, 50500000.0),
            (2026, 11, 30, 10120, 10230, 10250, 10100, 6000000.0, 61000000.0),
        ])
        bars = p.parse_bars(body, category=9, is_index=False)
        self.assertEqual([b.date for b in bars], ["2026-11-27", "2026-11-30"])
        self.assertAlmostEqual(bars[1].close, 10.23)


if __name__ == "__main__":
    unittest.main()
