"""Unit tests for core.indicators (T1).

Covers every public indicator with hand-computed reference values, insufficient /
invalid sample handling, and the boundary cases listed in ROADMAP.md T1.
Standard library only; no network, no filesystem side effects.
"""

from __future__ import annotations

import math
import unittest

from core import indicators as ind
from tdx.protocol import Bar


def _bars(closes: list[float], spread: float = 1.0) -> list[Bar]:
    """Build synthetic bars with deterministic high/low around the close."""
    bars = []
    for i, close in enumerate(closes):
        bars.append(
            Bar(
                date=f"2026-01-{i + 1:02d}",
                open=close,
                high=close + spread,
                low=close - spread,
                close=close,
                volume=1_000_000,
                amount=close * 1_000_000,
            )
        )
    return bars


class TestSma(unittest.TestCase):
    def test_last_window_average_matches_hand_calculation(self) -> None:
        values = [1.0, 2.0, 3.0, 4.0, 5.0]
        self.assertEqual(ind.sma(values, 3), 4.0)  # (3+4+5)/3

    def test_window_one_returns_last_value(self) -> None:
        self.assertEqual(ind.sma([10.0, 20.0, 30.0], 1), 30.0)

    def test_invalid_window_and_short_sample_return_none(self) -> None:
        for n in (0, -1, -5):
            with self.subTest(n=n):
                self.assertIsNone(ind.sma([1.0, 2.0], n))
        self.assertIsNone(ind.sma([1.0, 2.0], 3))
        self.assertIsNone(ind.sma([], 1))


class TestEma(unittest.TestCase):
    def test_recursive_value_matches_hand_calculation(self) -> None:
        # seed = (10+20+30)/3 = 20; k = 2/(3+1) = 0.5
        # e = 40*0.5 + 20*0.5 = 30; e = 30*0.5 + 30*0.5 = 30
        self.assertAlmostEqual(ind.ema([10.0, 20.0, 30.0, 40.0, 30.0], 3), 30.0)

    def test_invalid_window_and_short_sample_return_none(self) -> None:
        for n in (0, -2):
            with self.subTest(n=n):
                self.assertIsNone(ind.ema([1.0, 2.0], n))
        self.assertIsNone(ind.ema([1.0, 2.0], 3))
        self.assertIsNone(ind.ema([], 1))


class TestEmaSeries(unittest.TestCase):
    def test_seed_padding_and_recursive_values(self) -> None:
        values = [10.0, 20.0, 30.0, 40.0, 30.0]
        # n=3: first three positions carry seed SMA=20; k=0.5 from then on.
        expected = [20.0, 20.0, 20.0, 30.0, 30.0]
        got = ind.ema_series(values, 3)
        self.assertEqual(len(got), len(values))
        for actual, ref in zip(got, expected):
            self.assertAlmostEqual(actual, ref)

    def test_last_value_strictly_equals_ema(self) -> None:
        for values, n in (
            ([1.0, 2.0, 3.0, 4.0, 5.0], 2),
            ([3.0, 3.0, 3.0, 7.0, 7.0, 7.0], 4),
            ([5.0, 1.0, 9.0, 2.0, 8.0, 4.0, 6.0], 3),
        ):
            with self.subTest(values=values, n=n):
                self.assertEqual(ind.ema_series(values, n)[-1], ind.ema(values, n))

    def test_invalid_window_and_short_sample_return_empty_list(self) -> None:
        for n in (0, -1):
            with self.subTest(n=n):
                self.assertEqual(ind.ema_series([1.0, 2.0], n), [])
        self.assertEqual(ind.ema_series([1.0, 2.0], 3), [])
        self.assertEqual(ind.ema_series([], 1), [])


class TestMaBundle(unittest.TestCase):
    def test_default_periods_and_custom_periods(self) -> None:
        closes = [float(i) for i in range(1, 11)]  # 1..10
        got = ind.ma_bundle(closes)
        self.assertEqual(got["ma5"], 8.0)  # (6+7+8+9+10)/5
        self.assertEqual(got["ma13"], None)
        self.assertEqual(got["ma60"], None)
        self.assertEqual(ind.ma_bundle(closes, periods=(2, 3)), {"ma2": 9.5, "ma3": 9.0})

    def test_invalid_period_returns_none(self) -> None:
        self.assertEqual(ind.ma_bundle([1.0, 2.0], periods=(0, -1, 3)), {"ma0": None, "ma-1": None, "ma3": None})


class TestMacd(unittest.TestCase):
    def test_constant_series_gives_zero_dif_dea_hist(self) -> None:
        dif, dea, hist = ind.macd([10.0] * 40)
        self.assertEqual((dif, dea, hist), (0.0, 0.0, 0.0))

    def test_hand_computed_small_parameters(self) -> None:
        closes = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
        # fast=2, slow=3, signal=2; len=6 >= slow+signal=5.
        # ema_series pads the first n slots with the seed SMA:
        # ema2 (seed=1.5, k=2/3): 1.5, 1.5, 2.5, 3.5, 4.5, 5.5
        # ema3 (seed=2.0, k=0.5): 2.0, 2.0, 2.0, 3.0, 4.0, 5.0
        # dif: -0.5, -0.5, 0.5, 0.5, 0.5, 0.5
        # dea (seed=(-0.5-0.5)/2=-0.5, k=2/3): -0.5, -0.5, 0.166667, 0.388889, 0.462963, 0.487654
        dif, dea, hist = ind.macd(closes, fast=2, slow=3, signal=2)
        self.assertAlmostEqual(dif, 0.5, places=6)
        self.assertAlmostEqual(dea, 0.487654, places=6)
        self.assertAlmostEqual(hist, 2.0 * (0.5 - 0.487654), places=5)

    def test_insufficient_sample_returns_triple_none(self) -> None:
        self.assertEqual(ind.macd([1.0] * 34), (None, None, None))
        self.assertEqual(ind.macd([], 12, 26, 9), (None, None, None))
        self.assertEqual(ind.macd([1.0] * 4, fast=2, slow=3, signal=2), (None, None, None))


class TestRsi(unittest.TestCase):
    def test_all_up_gives_100(self) -> None:
        values = [float(i) for i in range(1, 20)]
        self.assertEqual(ind.rsi(values, 14), 100.0)

    def test_all_down_gives_zero(self) -> None:
        values = [float(i) for i in range(20, 0, -1)]
        self.assertEqual(ind.rsi(values, 14), 0.0)

    def test_hand_computed_wilder_rsi(self) -> None:
        # n=2, values=[1,3,2,4]: seed gains=(2+0)/2=1, losses=(0+1)/2=0.5
        # next diff=+2: avg_gain=(1*1+2)/2=1.5, avg_loss=(0.5*1+0)/2=0.25
        # rs=6, RSI=100-100/7=85.71
        self.assertEqual(ind.rsi([1.0, 3.0, 2.0, 4.0], 2), 85.71)

    def test_equal_prices_gives_100_when_no_loss(self) -> None:
        self.assertEqual(ind.rsi([5.0] * 20, 14), 100.0)

    def test_invalid_window_and_short_sample_return_none(self) -> None:
        for n in (0, -1):
            with self.subTest(n=n):
                self.assertIsNone(ind.rsi([1.0, 2.0, 3.0], n))
        self.assertIsNone(ind.rsi([1.0] * 14, 14))  # needs n+1 changes
        self.assertIsNone(ind.rsi([], 14))


class TestBoll(unittest.TestCase):
    def test_hand_computed_population_std(self) -> None:
        closes = [1.0, 2.0, 3.0, 4.0, 5.0]
        # mid=3, var=2, std=sqrt(2)=1.4142, k=2
        mid, upper, lower = ind.boll(closes, n=5, k=2.0)
        self.assertEqual(mid, 3.0)
        self.assertAlmostEqual(upper, 3.0 + 2.0 * math.sqrt(2.0), places=4)
        self.assertAlmostEqual(lower, 3.0 - 2.0 * math.sqrt(2.0), places=4)

    def test_constant_prices_give_zero_band_width(self) -> None:
        self.assertEqual(ind.boll([7.0] * 20, n=20, k=2.0), (7.0, 7.0, 7.0))

    def test_invalid_window_and_short_sample_return_none(self) -> None:
        for n in (0, 1, -1):
            with self.subTest(n=n):
                self.assertIsNone(ind.boll([1.0, 2.0, 3.0], n=n))
        self.assertIsNone(ind.boll([1.0, 2.0], n=3))
        self.assertIsNone(ind.boll([], n=20))


class TestAtr(unittest.TestCase):
    def test_hand_computed_wilder_atr(self) -> None:
        bars = _bars([10.0, 11.0, 12.0, 13.0], spread=1.0)
        # TRs: bar2=max(2,|11-10|,|9-10|)=2; bar3=2; bar4=2
        # n=2: seed=(2+2)/2=2; next=(2*1+2)/2=2
        self.assertEqual(ind.atr(bars, n=2), 2.0)

    def test_true_range_uses_prev_close_gap(self) -> None:
        bars = [
            Bar("2026-01-01", 10.0, 10.0, 10.0, 10.0, 1.0, 10.0),
            Bar("2026-01-02", 20.0, 20.0, 20.0, 20.0, 1.0, 20.0),
        ]
        # TR = max(high-low=0, |high-prev_close|=10, |low-prev_close|=10) = 10
        self.assertEqual(ind.atr(bars, n=1), 10.0)

    def test_invalid_window_and_short_sample_return_none(self) -> None:
        bars = _bars([10.0, 11.0, 12.0])
        for n in (0, -1):
            with self.subTest(n=n):
                self.assertIsNone(ind.atr(bars, n))
        self.assertIsNone(ind.atr(bars, n=3))  # needs n+1 bars
        self.assertIsNone(ind.atr([], n=1))


class TestAnnualizedVolatility(unittest.TestCase):
    def test_hand_computed_returns(self) -> None:
        # 11 closes -> 10 returns; window=10 -> sample sd * sqrt(252)
        closes = [100.0, 101.0, 100.0, 102.0, 101.0, 103.0, 102.0, 104.0, 103.0, 105.0, 104.0]
        rets = [(closes[i] - closes[i - 1]) / closes[i - 1] for i in range(1, len(closes))]
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        expected = round(sd * math.sqrt(252.0), 4)
        self.assertEqual(ind.annualized_volatility(closes, window=10), expected)

    def test_constant_prices_give_zero_volatility(self) -> None:
        self.assertEqual(ind.annualized_volatility([100.0] * 11, window=10), 0.0)

    def test_non_positive_prices_are_skipped_and_return_none(self) -> None:
        closes = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
        # price 0.0 -> no return; 9 valid returns < 10 threshold -> None
        self.assertIsNone(ind.annualized_volatility(closes, window=10))
        # Non-positive prices outside the window are ignored; enough valid returns inside.
        mixed = [0.0, -1.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0, 19.0, 20.0]
        result = ind.annualized_volatility(mixed, window=10)
        self.assertIsNotNone(result)
        self.assertGreaterEqual(result, 0.0)
        self.assertTrue(math.isfinite(result))

    def test_insufficient_sample_returns_none(self) -> None:
        self.assertIsNone(ind.annualized_volatility([100.0] * 10, window=10))
        self.assertIsNone(ind.annualized_volatility([], window=60))
        self.assertIsNone(ind.annualized_volatility([100.0] * 20, window=0))


class TestMaxDrawdown(unittest.TestCase):
    def test_hand_computed_drawdown(self) -> None:
        # peak=110, trough=80 -> -27.27% (deeper than peak=120, trough=90 -> -25%)
        self.assertEqual(ind.max_drawdown([100.0, 110.0, 80.0, 90.0, 120.0, 90.0]), -0.2727)

    def test_monotonic_or_constant_prices_give_zero(self) -> None:
        self.assertEqual(ind.max_drawdown([100.0, 100.0, 100.0]), 0.0)
        self.assertEqual(ind.max_drawdown([1.0, 2.0, 3.0, 4.0]), 0.0)

    def test_insufficient_sample_returns_none(self) -> None:
        self.assertIsNone(ind.max_drawdown([]))
        self.assertIsNone(ind.max_drawdown([1.0]))


if __name__ == "__main__":
    unittest.main()
