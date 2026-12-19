"""Unit tests for tdx.store and tdx.adjust (T4).

All .day files and xdxr caches live in a TemporaryDirectory; no TDX server is
contacted (load_xdxr cache hits are asserted not to create a client).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config
from tdx import adjust, store
from tdx.protocol import Bar, XdxrEvent


def _bar(date: str, close: float, *, open_: float | None = None, volume: float = 10_000.0) -> Bar:
    px = open_ if open_ is not None else close
    return Bar(
        date=date,
        open=px,
        high=px + 0.5,
        low=px - 0.5,
        close=close,
        volume=volume,
        amount=close * volume,
    )


class TestDayFile(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "sh600000.day"

    def test_write_read_round_trip(self) -> None:
        bars = [
            _bar("2026-03-09", 10.0, open_=9.8, volume=12_345.0),
            _bar("2026-03-10", 10.5, volume=8_000.0),
            _bar("2026-03-11", 11.0, volume=6_000.0),
        ]
        store.write_day_file(self.path, bars, dp=2)
        self.assertEqual(self.path.stat().st_size, store.DAY_SIZE * 3)

        got = store.read_day_file(self.path, code="600000")
        self.assertEqual(len(got), 3)
        for original, parsed in zip(bars, got):
            self.assertEqual(parsed.date, original.date)
            self.assertAlmostEqual(parsed.open, original.open, places=2)
            self.assertAlmostEqual(parsed.close, original.close, places=2)
            self.assertAlmostEqual(parsed.volume, original.volume, places=2)
            self.assertAlmostEqual(parsed.amount, original.amount, places=1)

        self.assertEqual(store.last_bar_date(self.path), "2026-03-11")
        self.assertEqual([b.date for b in store.read_tail_file(self.path, code="600000", max_bars=2)],
                         ["2026-03-10", "2026-03-11"])

    def test_etf_three_decimal_prices(self) -> None:
        bars = [_bar("2026-03-09", 1.234, open_=1.2, volume=1_000.0)]
        store.write_day_file(self.path, bars, dp=3)
        got = store.read_day_file(self.path, code="510300")
        self.assertEqual(got[0].close, 1.234)
        self.assertEqual(store.decimal_point("510300"), 3)
        self.assertEqual(store.decimal_point("600000"), 2)

    def test_huge_volume_uses_reserved_flag(self) -> None:
        huge = 50_000_000.0  # *100 would overflow u32
        store.write_day_file(self.path, [_bar("2026-03-09", 10.0, volume=huge)], dp=2)
        (volume, reserved) = store.DAY.unpack_from(self.path.read_bytes(), 0)[6:8]
        self.assertEqual(reserved, 1)
        self.assertEqual(volume, 50_000_000)
        self.assertAlmostEqual(store.read_day_file(self.path, code="600000")[0].volume, huge)

    def test_malformed_and_overflow_bars_are_sanitized(self) -> None:
        bars = [
            _bar("2026-03-09", 10.0, volume=100.0),
            Bar("2026-03-10", -1.0, 2.0, -2.0, 1.5, 100.0, 100.0),           # 负价跳过
            Bar("2026-03-11", 5e9, 5e9, 5e9, 5e9, 100.0, 100.0),             # 超 u32 价格跳过
            Bar("2026-03-12", 10.0, 10.5, 9.5, 10.2, -50.0, float("nan")),   # 负量/NaN 额钳制为 0
        ]
        store.write_day_file(self.path, bars, dp=2)
        got = store.read_day_file(self.path, code="600000")
        self.assertEqual([b.date for b in got], ["2026-03-09", "2026-03-12"])
        self.assertEqual(got[1].volume, 0.0)
        self.assertEqual(got[1].amount, 0.0)

    def test_missing_and_truncated_files(self) -> None:
        self.assertEqual(store.read_day_file(self.path), [])
        self.assertEqual(store.read_tail_file(self.path), [])
        self.assertIsNone(store.last_bar_date(self.path))

        bars = [_bar("2026-03-09", 10.0), _bar("2026-03-10", 11.0)]
        store.write_day_file(self.path, bars, dp=2)
        with self.path.open("ab") as handle:
            handle.write(b"\x01\x02\x03\x04\x05")  # partial trailing record
        self.assertEqual(len(store.read_day_file(self.path, code="600000")), 2)
        self.assertEqual(len(store.read_tail_file(self.path, code="600000", max_bars=1)), 1)

        self.path.write_bytes(b"\x00" * 10)
        self.assertEqual(store.read_day_file(self.path, code="600000"), [])
        self.assertIsNone(store.last_bar_date(self.path))

    def test_merge_bars_dedup_and_trim(self) -> None:
        old = [_bar("2026-03-09", 10.0), _bar("2026-03-10", 11.0)]
        fresh = [_bar("2026-03-10", 12.0), _bar("2026-03-11", 13.0)]
        merged = store.merge_bars(old, fresh)
        self.assertEqual([b.date for b in merged], ["2026-03-09", "2026-03-10", "2026-03-11"])
        self.assertEqual(merged[1].close, 12.0)  # fresh wins
        self.assertEqual([b.date for b in store.trim_since(merged, "2026-03-11")], ["2026-03-11"])
        self.assertIs(store.merge_bars(old, []), old)

    def test_code_to_market_and_symbol_key(self) -> None:
        self.assertEqual(store.market_id("600000"), 1)
        self.assertEqual(store.market_id("000001"), 0)
        self.assertEqual(store.market_id("830799"), 2)
        self.assertEqual(store.symbol_key("600000"), "sh600000")
        self.assertEqual(
            store.day_path("600000", vipdoc_dir=self.root),
            self.root / "sh" / "lday" / "sh600000.day",
        )


class TestQfqBars(unittest.TestCase):
    EVENT_DATE = "2026-03-10"

    def setUp(self) -> None:
        self.bars = [
            _bar("2026-03-09", 10.0, open_=10.0, volume=900.0),
            _bar("2026-03-10", 9.0, open_=9.0, volume=1_000.0),
            _bar("2026-03-11", 9.5, open_=9.5, volume=1_100.0),
        ]

    def test_empty_inputs_return_copy_without_mutation(self) -> None:
        self.assertEqual(adjust.qfq_bars([], [XdxrEvent(self.EVENT_DATE, 1)]), [])
        empty_events = adjust.qfq_bars(self.bars, [])
        self.assertEqual(empty_events, self.bars)
        self.assertIsNot(empty_events, self.bars)

    def test_pure_cash_dividend(self) -> None:
        # fenhong=10 -> 1 yuan/share, prev close 10 -> ex 9, ratio 0.9
        out = adjust.qfq_bars(self.bars, [XdxrEvent(self.EVENT_DATE, 1, fenhong=10.0)])
        self.assertAlmostEqual(out[0].close, 9.0, places=4)
        self.assertAlmostEqual(out[0].open, 9.0, places=4)
        self.assertAlmostEqual(out[0].volume, 1000.0, places=6)  # 900 / 0.9
        self.assertEqual(out[1].close, 9.0)  # ex-date onwards untouched
        self.assertEqual(out[2].close, 9.5)
        self.assertEqual(self.bars[0].close, 10.0)  # input untouched
        self.assertEqual(self.bars[0].volume, 900.0)

    def test_pure_ten_for_ten_stock_dividend(self) -> None:
        # songzhuangu=10 -> 1 share/share, denominator 2, ratio 0.5
        out = adjust.qfq_bars(self.bars, [XdxrEvent(self.EVENT_DATE, 1, songzhuangu=10.0)])
        self.assertAlmostEqual(out[0].close, 5.0, places=4)
        self.assertAlmostEqual(out[0].volume, 1800.0, places=6)  # 900 / 0.5
        self.assertEqual(out[1].close, 9.0)

    def test_dividend_plus_rights_issue(self) -> None:
        # fenhong=5 (0.5), peigu=2 (0.2), peigujia=8
        # ex = (10 - 0.5 + 0.2*8) / 1.2 = 9.25, ratio = 0.925
        event = XdxrEvent(
            self.EVENT_DATE, 1, fenhong=5.0, peigujia=8.0, peigu=2.0
        )
        out = adjust.qfq_bars(self.bars, [event])
        self.assertAlmostEqual(out[0].close, 9.25, places=4)
        self.assertAlmostEqual(out[0].volume, 900.0 / 0.925, places=4)
        self.assertEqual(out[2].close, 9.5)

    def test_non_dividend_category_is_ignored(self) -> None:
        out = adjust.qfq_bars(self.bars, [XdxrEvent(self.EVENT_DATE, 2, fenhong=10.0)])
        self.assertEqual([b.close for b in out], [b.close for b in self.bars])
        self.assertIsNot(out, self.bars)

    def test_abnormal_ratios_are_skipped(self) -> None:
        for event in (
            XdxrEvent(self.EVENT_DATE, 1, fenhong=-100.0),  # ratio == 2.0
            XdxrEvent(self.EVENT_DATE, 1, fenhong=95.0),    # ratio == 0.05
        ):
            with self.subTest(event=event):
                out = adjust.qfq_bars(self.bars, [event])
                self.assertEqual([b.close for b in out], [b.close for b in self.bars])

    def test_event_outside_bar_range_is_skipped(self) -> None:
        for date in ("2026-01-01", "2026-12-01"):
            with self.subTest(date=date):
                out = adjust.qfq_bars(self.bars, [XdxrEvent(date, 1, songzhuangu=10.0)])
                self.assertEqual([b.close for b in out], [b.close for b in self.bars])

    def test_multiple_events_compound(self) -> None:
        bars = [
            _bar("2026-03-09", 10.0, open_=10.0, volume=900.0),
            _bar("2026-03-10", 9.0, open_=9.0, volume=1_000.0),
            _bar("2026-04-09", 9.0, open_=9.0, volume=1_000.0),
            _bar("2026-04-10", 8.0, open_=8.0, volume=1_000.0),
        ]
        events = [
            XdxrEvent("2026-04-10", 1, songzhuangu=10.0),  # ratio 0.5
            XdxrEvent("2026-03-10", 1, fenhong=10.0),      # ratio 0.9
        ]
        out = adjust.qfq_bars(bars, events)
        # First bar is before both ex-dates: 10 * 0.9 * 0.5 = 4.5
        self.assertAlmostEqual(out[0].close, 4.5, places=4)
        # Third bar is before the April event only: 9 * 0.5 = 4.5
        self.assertAlmostEqual(out[2].close, 4.5, places=4)
        self.assertAlmostEqual(out[3].close, 8.0, places=4)


class TestXdxrCache(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = mock.patch.object(config, "META_DIR", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_save_and_load_round_trip(self) -> None:
        events = [
            XdxrEvent("2026-03-10", 1, fenhong=10.0, songzhuangu=0.0, peigu=0.0),
            XdxrEvent("2026-04-10", 2),
        ]
        adjust.save_xdxr("600000", events)
        cache = adjust.xdxr_cache_path("600000")
        self.assertEqual(cache, self.root / "xdxr" / "sh600000.json")
        self.assertEqual(json.loads(cache.read_text(encoding="utf-8"))[0]["fenhong"], 10.0)

        client = mock.Mock()
        loaded = adjust.load_xdxr("600000", client=client)
        self.assertEqual(loaded, events)
        client.xdxr.assert_not_called()  # cache hit never touches the network

    def test_corrupt_cache_falls_back_to_injected_client(self) -> None:
        cache = adjust.xdxr_cache_path("600000")
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text("{broken", encoding="utf-8")
        fresh = [XdxrEvent("2026-05-10", 1, fenhong=2.0)]
        client = mock.Mock()
        client.xdxr.return_value = fresh
        self.assertEqual(adjust.load_xdxr("600000", client=client), fresh)
        client.xdxr.assert_called_once_with("600000", 1)
        self.assertEqual(adjust.load_xdxr("600000", client=client), fresh)
        self.assertEqual(client.xdxr.call_count, 1)  # refreshed cache is reused

    def test_missing_cache_uses_injected_client(self) -> None:
        client = mock.Mock()
        client.xdxr.return_value = []
        self.assertEqual(adjust.load_xdxr("510300", client=client, market=1), [])
        client.xdxr.assert_called_once_with("510300", 1)


if __name__ == "__main__":
    unittest.main()
