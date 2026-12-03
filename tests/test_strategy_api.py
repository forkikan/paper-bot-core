"""策略接口契约测试：这些是「别人写策略时必须能依赖」的保证。

重点不在覆盖率，而在**把接口的隐藏假设写成断言**——比如「策略不能自己记账」、
「引擎拒绝非法意图但不崩」、「鸭子类型也被接受」。这些一旦被改动，外部策略会
以很难排查的方式坏掉，所以必须由测试兜住。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.engine import _validate, run_backtest
from core.strategy_api import DayContext, OrderIntent, Strategy, StrategyProtocol
from tdx.protocol import Bar


def make_bars(n: int = 40, start: str = "2025-03-03") -> list[Bar]:
    """连续的合成日线（日期不必是真实交易日——这里只测接口，不测日历）。"""
    from datetime import date, timedelta

    d = date.fromisoformat(start)
    out = []
    for i in range(n):
        px = 10.0 + (i % 7) * 0.1
        out.append(Bar(date=(d + timedelta(days=i)).isoformat(),
                       open=px, high=px * 1.02, low=px * 0.98, close=px,
                       volume=1_000_000, amount=px * 1_000_000))
    return out


class DummyStrategy(Strategy):
    name = "dummy"

    def on_day(self, ctx: DayContext) -> list[OrderIntent]:
        return []


class TestIntentValidation(unittest.TestCase):
    def test_valid_intent_passes(self) -> None:
        self.assertEqual(_validate(OrderIntent("600000", "BUY", 100)), "")

    def test_side_is_case_insensitive(self) -> None:
        self.assertEqual(_validate(OrderIntent("600000", "sell", 100)), "")

    def test_rejects_non_intent_object(self) -> None:
        class Fake:
            code = "600000"
            side = "BUY"
            shares = 100

        self.assertIn("类型", _validate(Fake()))

    def test_rejects_bad_shares(self) -> None:
        for bad in (0, -100, 1.5, True, "100"):
            with self.subTest(shares=bad):
                why = _validate(OrderIntent("600000", "BUY", bad))  # type: ignore[arg-type]
                self.assertTrue(why, f"shares={bad!r} 应当被拒绝")

    def test_rejects_bad_side_and_empty_code(self) -> None:
        self.assertTrue(_validate(OrderIntent("600000", "HOLD", 100)))
        self.assertTrue(_validate(OrderIntent("", "BUY", 100)))


class TestStrategyProtocol(unittest.TestCase):
    def test_base_class_satisfies_protocol(self) -> None:
        s = DummyStrategy(["600000"])
        self.assertIsInstance(s, StrategyProtocol)
        self.assertEqual(list(s.universe()), ["600000"])
        self.assertEqual(s.on_day(DayContext(trade_date="2025-03-03")), [])

    def test_universe_dedupes_and_keeps_order(self) -> None:
        s = DummyStrategy(["600000", "000001", "600000"])
        self.assertEqual(list(s.universe()), ["600000", "000001"])

    def test_deduck_typed_strategy_is_accepted(self) -> None:
        """不继承基类、只满足三个成员的对象也应当被协议接受。"""

        class Duck:
            name = "duck"

            def universe(self):
                return ["600000"]

            def on_day(self, ctx):
                return []

        self.assertIsInstance(Duck(), StrategyProtocol)

    def test_object_missing_on_day_is_rejected(self) -> None:
        class Half:
            name = "half"

            def universe(self):
                return []

        self.assertFalse(isinstance(Half(), StrategyProtocol))


class TestEngineContract(unittest.TestCase):
    def test_rejects_non_strategy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TypeError):
                run_backtest(object(), {"600000": make_bars()}, db_path=Path(tmp) / "t.db")

    def test_rejects_empty_universe_with_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                run_backtest(DummyStrategy(["999999"]), {"600000": make_bars()},
                             db_path=Path(tmp) / "t.db")

    def test_bad_intent_is_recorded_not_raised(self) -> None:
        """策略返回垃圾不该让引擎崩：进 rejected，进程继续。"""

        class Bad(DummyStrategy):
            name = "bad"

            def on_day(self, ctx):
                return [OrderIntent("600000", "BUY", -5), "不是意图"]

        with tempfile.TemporaryDirectory() as tmp:
            res = run_backtest(Bad(["600000"]), {"600000": make_bars()},
                               names={"600000": "示例"}, db_path=Path(tmp) / "t.db")
            self.assertGreaterEqual(len(res.rejected), 1)
            self.assertEqual(res.fills, [])

    def test_missing_names_blocks_stock_buy(self) -> None:
        """不给名称的个股买入必须被拒——撮合器靠名称识别 ST 的 5% 档。"""

        class Buyer(DummyStrategy):
            name = "buyer"

            def on_day(self, ctx):
                if not ctx.account.get("positions") and ctx.trade_date.endswith("-03-10"):
                    return [OrderIntent("600000", "BUY", 100, "测试")]
                return []

        with tempfile.TemporaryDirectory() as tmp:
            res = run_backtest(Buyer(["600000"]), {"600000": make_bars()}, db_path=Path(tmp) / "t.db")
            self.assertEqual(res.fills, [])
            self.assertTrue(any("名称" in r["reason"] for r in res.rejected))


if __name__ == "__main__":
    unittest.main()
