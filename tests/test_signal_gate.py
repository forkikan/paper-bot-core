"""core.signal_gate 日线收盘口径闸门与滚动去重原语单元测试。"""

from __future__ import annotations

import math
import unittest

from core.signal_gate import align_daily_closes, prune_rolling_keys


class TestAlignDailyCloses(unittest.TestCase):
    def setUp(self) -> None:
        self.prev_bars = [
            ("2026-12-11", 10.0),
            ("2026-12-14", 9.5),
        ]

    def test_intraday_before_eval_window_is_blocked(self) -> None:
        res = align_daily_closes(
            self.prev_bars,
            trade_date="2026-12-15",
            hhmm="1444",
            live_price=9.4,
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.reason, "before_eval_window")
        self.assertEqual(res.closes, ())

    def test_yesterday_bar_without_live_price_fails_closed(self) -> None:
        res = align_daily_closes(
            self.prev_bars,
            trade_date="2026-12-15",
            hhmm="1450",
            live_price=None,
        )
        self.assertFalse(res.ready)
        self.assertEqual(res.reason, "stale_bar_no_live_price")

    def test_yesterday_bar_with_live_price_synthesizes_today_close(self) -> None:
        res = align_daily_closes(
            self.prev_bars,
            trade_date="2026-12-15",
            hhmm="14:45",
            live_price=9.8,
        )
        self.assertTrue(res.ready)
        self.assertTrue(res.synthesized)
        self.assertEqual(res.reason, "synthesized_from_live_price")
        # 昨日收盘保留在 [-2]，今日合成收盘在 [-1]
        self.assertEqual(res.closes, (10.0, 9.5, 9.8))

    def test_same_day_bar_overlays_live_price(self) -> None:
        bars = self.prev_bars + [("20261215", 9.6)]
        res = align_daily_closes(
            bars,
            trade_date="2026-12-15",
            hhmm="1455",
            live_price=9.9,
        )
        self.assertTrue(res.ready)
        self.assertFalse(res.synthesized)
        self.assertEqual(res.reason, "same_day_bar")
        self.assertEqual(res.closes, (10.0, 9.5, 9.9))

    def test_same_day_bar_without_live_price_uses_bar_close(self) -> None:
        bars = self.prev_bars + [("2026-12-15", 9.6)]
        res = align_daily_closes(bars, trade_date="2026-12-15", hhmm="1505")
        self.assertTrue(res.ready)
        self.assertEqual(res.closes, (10.0, 9.5, 9.6))

    def test_invalid_live_price_rejected_on_stale_bar(self) -> None:
        for bad in (0.0, -1.0, math.nan, math.inf, -math.inf):
            res = align_daily_closes(
                self.prev_bars,
                trade_date="2026-12-15",
                hhmm="1450",
                live_price=bad,
            )
            self.assertFalse(res.ready, f"expected reject for live_price={bad!r}")

    def test_future_bar_and_unsorted_bars_rejected(self) -> None:
        future = self.prev_bars + [("2026-12-16", 10.2)]
        res_f = align_daily_closes(future, trade_date="2026-12-15", hhmm="1450", live_price=10.1)
        self.assertFalse(res_f.ready)
        self.assertEqual(res_f.reason, "future_bar_date")

        unsorted = [("2026-12-14", 9.5), ("2026-12-11", 10.0)]
        res_u = align_daily_closes(unsorted, trade_date="2026-12-15", hhmm="1450", live_price=10.1)
        self.assertFalse(res_u.ready)
        self.assertEqual(res_u.reason, "unsorted_bars")


class TestPruneRollingKeys(unittest.TestCase):
    def test_keeps_exact_n_calendar_days_within_month(self) -> None:
        keys = [
            "20261210:600000:BUY",  # 6 天前 → 清理
            "20261211:600000:BUY",  # 第 5 天 → 保留
            "20261215:600000:SELL", # 今日 → 保留
            "20261215:600000:SELL", # 重复 → 去重
            "20261216:600000:BUY",  # 未来异常键 → 清理
            "bad-key",              # 非法键 → 清理
        ]
        self.assertEqual(
            prune_rolling_keys(keys, today="2026-12-15", keep_days=5),
            ["20261211:600000:BUY", "20261215:600000:SELL"],
        )

    def test_cross_month_and_cross_year_boundaries(self) -> None:
        keys = [
            "2026-12-28|600000|BUY",  # 6 天前 → 清理
            "2026-12-29|600000|BUY",  # 跨年保留边界
            "2027-01-01|600000|SELL",
            "20270102:600000:BUY",
        ]
        self.assertEqual(
            prune_rolling_keys(keys, today="20270102", keep_days=5),
            [
                "2026-12-29|600000|BUY",
                "2027-01-01|600000|SELL",
                "20270102:600000:BUY",
            ],
        )

    def test_leap_year_feb_29(self) -> None:
        keys = [
            "20280227:600000:A",  # 5 天前 (03-02 - 4 = 02-27) → 保留
            "20280226:600000:A",  # 6 天前 → 清理
            "20280229:600000:B",  # 闰日 → 保留
            "20280302:600000:C",
        ]
        self.assertEqual(
            prune_rolling_keys(keys, today="2028-03-02", keep_days=5),
            ["20280227:600000:A", "20280229:600000:B", "20280302:600000:C"],
        )


if __name__ == "__main__":
    unittest.main()
