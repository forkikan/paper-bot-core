"""End-to-end checks for the multi-asset rebalance demo (T10).

Uses the engine's real match/ledger/reconcile path with synthetic bars in a temp
directory. Four engine behaviours are pinned down with *scheduled* intents so the
tests do not depend on random price movement: sell-before-buy ordering, intent
carry-over across a suspension, the 30% single-name cap and the 5% cash floor.
Standard library only; no network, no real runtime/ database.
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from core.engine import run_backtest
from core.strategy_api import DayContext, OrderIntent, Strategy
from examples import run_multi_asset_demo as demo
from examples.rebalance_strategy import EqualWeightRebalanceStrategy
from ops.reconcile import reconcile


class ScheduledStrategy(Strategy):
    """Emit caller-supplied intents on named dates; no internal position memory."""

    name = "scheduled_test"

    def __init__(self, universe, schedule: dict[str, list[OrderIntent]]) -> None:
        super().__init__(universe)
        self.schedule = schedule

    def on_day(self, ctx: DayContext) -> list[OrderIntent]:
        return list(self.schedule.get(ctx.trade_date, []))


class _MultiAssetBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.dates = demo.trading_days(__import__("datetime").date(2025, 1, 2), 80)
        self.bars = demo.synth_universe(self.dates, seed=7)
        self.all_dates = sorted({b.date for code in demo.CODES for b in self.bars[code]})
        held = {b.date for b in self.bars[demo.SUSPENDED]}
        self.suspended = [d for d in self.all_dates if d not in held]

    def _db(self, name: str = "case.db") -> Path:
        return self.root / name

    def _run(self, schedule: dict[str, list[OrderIntent]], cash: float = 500_000.0):
        strategy = ScheduledStrategy(list(demo.CODES), schedule)
        return run_backtest(strategy, self.bars, db_path=self._db(), names=demo.NAMES,
                            slippage_bps=0.0, initial_cash=cash)


class TestEngineOrdering(_MultiAssetBase):
    def test_sells_are_executed_before_buys_on_same_day(self) -> None:
        a, b = demo.CODES[0], demo.CODES[1]
        schedule = {
            self.all_dates[1]: [OrderIntent(a, "BUY", 5_000, reason="建仓A"),
                                OrderIntent(b, "BUY", 5_000, reason="建仓B")],
            self.all_dates[3]: [OrderIntent(b, "BUY", 500, reason="同日买"),
                                OrderIntent(a, "SELL", 500, reason="同日卖")],
        }
        result = self._run(schedule)
        same_day = [f for f in result.fills if f["trade_date"] == self.all_dates[4]]
        sides = [f["side"] for f in same_day]
        self.assertEqual(sides, ["SELL", "BUY"], msg=f"fills={same_day}")
        self.assertEqual(same_day[0]["code"], a)


class TestSuspensionCarry(_MultiAssetBase):
    def test_intent_for_suspended_stock_is_carried_to_resume_day(self) -> None:
        code = demo.SUSPENDED
        first_susp = self.suspended[0]
        idx = self.all_dates.index(first_susp)
        self.assertGreater(idx, 3, "停牌窗口应留出建仓与 T+1 解锁时间")
        resume = self.all_dates[self.all_dates.index(self.suspended[-1]) + 1]

        schedule = {
            self.all_dates[1]: [OrderIntent(code, "BUY", 2_000, reason="建仓停牌股")],
            self.all_dates[idx - 1]: [OrderIntent(code, "SELL", 1_000, reason="停牌前卖出")],
        }
        result = self._run(schedule)
        sells = [f for f in result.fills if f["code"] == code and f["side"] == "SELL"]
        self.assertEqual(len(sells), 1, msg=f"卖出意图不应丢失：fills={result.fills}")
        self.assertEqual(sells[0]["trade_date"], resume)
        self.assertEqual(sells[0]["shares"], 1_000)


class TestMatcherHardLimits(_MultiAssetBase):
    def test_single_name_weight_cap_rejects_oversized_buy(self) -> None:
        # 40% 权益的单笔买单：现金仍剩 60%（不触 5% 底线），但超 30% 单票上限。
        code = demo.CODES[0]
        shares = int(500_000 * 0.40 / 16.0)
        result = self._run({self.all_dates[1]: [OrderIntent(code, "BUY", shares, reason="超限买入")]})
        self.assertEqual(result.fills, [])
        self.assertEqual(len(result.rejected), 1)
        self.assertIn("单票占比", result.rejected[0]["reason"])

    def test_cash_floor_rejects_near_full_allocation(self) -> None:
        # 按实际撮合价（dates[1] 开盘价）反推股数，让金额贴近 99% 权益：
        # 现金只剩 ~1%，先于单票上限触发 5% 现金底线。
        code = demo.CODES[0]
        px = self.bars[code][1].open
        shares = int(500_000 * 0.99 / px / 100) * 100
        result = self._run({self.all_dates[1]: [OrderIntent(code, "BUY", shares, reason="近乎满仓")]})
        self.assertEqual(result.fills, [])
        self.assertEqual(len(result.rejected), 1)
        self.assertIn("现金底线", result.rejected[0]["reason"])


class TestRebalanceEndToEnd(_MultiAssetBase):
    def test_all_four_names_get_initial_positions(self) -> None:
        strategy = EqualWeightRebalanceStrategy(list(demo.CODES), target_weight=0.13, rebalance_every=10)
        result = run_backtest(strategy, self.bars, db_path=self._db("rebalance.db"),
                              names=demo.NAMES, initial_cash=500_000.0)
        first_buys = {f["code"] for f in result.fills if f["side"] == "BUY"}
        self.assertEqual(first_buys, set(demo.CODES))
        self.assertEqual(result.rejected, [], msg=f"13%×4 不应触任何硬约束：{result.rejected}")
        self.assertEqual(result.non_trading_dates, [])

    def test_three_books_are_consistent(self) -> None:
        strategy = EqualWeightRebalanceStrategy(list(demo.CODES), target_weight=0.13, rebalance_every=10)
        db = self._db("books.db")
        result = run_backtest(strategy, self.bars, db_path=db, names=demo.NAMES, initial_cash=500_000.0)
        report = reconcile(db, result.account_id)
        self.assertTrue(report.ok, msg=f"diffs={report.diffs}")
        self.assertEqual(report.diffs, [])
        self.assertEqual(result.mirror, demo._book_positions(db, result.account_id))

    def test_suspended_stock_has_no_new_intent_on_its_absent_days(self) -> None:
        # 策略侧跳过停牌代码：直接构造当日缺键的 ctx，断言不为它下单。
        strategy = EqualWeightRebalanceStrategy(list(demo.CODES), target_weight=0.13, rebalance_every=1)
        date0 = demo.SUSPENDED
        other = demo.CODES[0]
        ctx = DayContext(
            trade_date=self.suspended[0],
            bars={other: self.bars[other][:3]},
            prices={other: self.bars[other][2].close},
            account={"cash": 400_000.0, "equity": 500_000.0, "positions": {}},
        )
        intents = strategy.on_day(ctx)
        self.assertTrue(all(i.code != date0 for i in intents))

    def test_strategy_rejects_invalid_parameters(self) -> None:
        with self.assertRaises(ValueError):
            EqualWeightRebalanceStrategy(list(demo.CODES), target_weight=0.0)
        with self.assertRaises(ValueError):
            EqualWeightRebalanceStrategy(list(demo.CODES), rebalance_every=0)
        with self.assertRaises(ValueError):
            EqualWeightRebalanceStrategy(list(demo.CODES), lot_size=0)


class TestDemoScript(unittest.TestCase):
    def test_main_runs_offline_and_returns_zero(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = demo.config.DATA_DIR
        demo.config.DATA_DIR = Path(tmp.name)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = demo.main(["--days", "60", "--seed", "11"])
            self.assertEqual(code, 0)
            text = out.getvalue()
            self.assertIn("三本账对账", text)
            self.assertIn("一致 ✅", text)
            self.assertIn("300413", text)  # 停牌标的在摘要里
        finally:
            demo.config.DATA_DIR = old


if __name__ == "__main__":
    unittest.main()
