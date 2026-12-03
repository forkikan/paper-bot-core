"""端到端回归：Demo 回测必须跑通，且三本账必须对得上。

这是整个仓库唯一一个「跨全部模块」的测试。它刻意不 mock 任何东西——日历、指标、
撮合、账本、对账全部走真实现，只有行情是合成的。哪天有人动了账本事务语义或撮合
费用口径，这里会最先红。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.engine import run_backtest                      # noqa: E402
from examples.ma_cross_strategy import MaCrossStrategy    # noqa: E402
from examples.run_demo_backtest import CODE, NAME, synth_bars, trading_days  # noqa: E402
from ops.reconcile import reconcile                       # noqa: E402


class TestDemoEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from datetime import date

        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "e2e.db"
        cls.dates = trading_days(date(2025, 1, 2), 80)
        cls.bars = synth_bars(cls.dates, seed=42)
        cls.result = run_backtest(
            MaCrossStrategy([CODE], fast=5, slow=20),
            {CODE: cls.bars},
            db_path=cls.db,
            names={CODE: NAME},
            slippage_bps=5.0,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_dates_are_real_trading_days(self) -> None:
        """合成的日期轴必须全是交易日，否则引擎会把它们记进 non_trading_dates。"""
        self.assertEqual(self.result.non_trading_dates, [])
        from core.trading_calendar import is_trading_day

        for d in self.dates[:5]:
            self.assertTrue(is_trading_day(d, allow_probe=False), d)

    def test_strategy_actually_trades(self) -> None:
        """合成数据必须能产生成交——否则这个测试什么也没验证。"""
        self.assertGreaterEqual(len(self.result.fills), 2)
        sides = {f["side"] for f in self.result.fills}
        self.assertIn("BUY", sides)

    def test_nav_length_matches_trading_days(self) -> None:
        # 引擎从第 2 天开始跑，净值快照数 = 交易日数 - 1
        self.assertEqual(len(self.result.nav), len(self.dates) - 1)

    def test_three_ledgers_agree(self) -> None:
        rep = reconcile(self.db, account_id=self.result.account_id)
        self.assertTrue(rep.ok, [d.detail for d in rep.diffs])
        self.assertEqual(rep.positions_book, dict(self.result.mirror))
        self.assertAlmostEqual(rep.cash_book, rep.cash_replay, places=2)

    def test_costs_and_pnl_are_consistent(self) -> None:
        total_cost = sum(f["fee"] + f["tax"] for f in self.result.fills)
        self.assertAlmostEqual(self.result.total_cost, total_cost, places=2)
        # 卖出必须产生印花税（股票），买入不该有
        for f in self.result.fills:
            if f["side"] == "SELL":
                self.assertGreater(f["tax"], 0.0)
            else:
                self.assertEqual(f["tax"], 0.0)

    def test_demo_runs_as_script_and_exits_zero(self) -> None:
        """验收口径：`python3 examples/run_demo_backtest.py` 退出码 0 且打印对账结论。"""
        with tempfile.TemporaryDirectory() as tmp:
            # 只给最小环境：确认 Demo 不偷偷依赖本机已有的 .env / 缓存目录
            env = {
                "PBC_DATA_DIR": tmp,
                "PATH": "/usr/bin:/bin:/usr/local/bin",
                "HOME": tmp,
            }
            proc = subprocess.run(
                [sys.executable, "examples/run_demo_backtest.py"],
                cwd=ROOT, capture_output=True, text=True, timeout=120, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("三本账", proc.stdout)


if __name__ == "__main__":
    unittest.main()
