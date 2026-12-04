"""Regression tests for code review fixes (reconcile, ledger, engine, tdx, ops, notify, state_ledger)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config
from core import state_ledger
from core.engine import run_backtest
from core.ledger import ACCOUNT_MAIN, Ledger
from core.matcher import MatchResult, OrderRequest, match_order
from core.strategy_api import DayContext, OrderIntent, Strategy
from notify import kook
from ops import check_doc_sync, health_check, reconcile as reconcile_mod
from tdx import store as tdx_store, sync as tdx_sync
from tdx.protocol import Bar


def _bar(date: str, px: float) -> Bar:
    return Bar(date=date, open=px, high=px * 1.01, low=px * 0.99, close=px, volume=1_000_000, amount=px * 1_000_000)


class TestReconcileFixes(unittest.TestCase):
    def test_as_of_does_not_false_positive_when_later_trades_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "paper.db"
            ledger = Ledger(db, initial_cash=100_000.0)
            m1 = MatchResult(True, "ok", "600000", "示例", "BUY", "stock", False, 10.0, 1000, 10_000.0, 5.0, 0.0, 0.0)
            ledger.apply_trade(ACCOUNT_MAIN, m1, OrderRequest("600000", "BUY", 1000), "2026-11-26")
            ledger.record_daily_snapshot("2026-11-26", ACCOUNT_MAIN)

            m2 = MatchResult(True, "ok", "600000", "示例", "BUY", "stock", False, 10.0, 1000, 10_000.0, 5.0, 0.0, 0.0)
            ledger.apply_trade(ACCOUNT_MAIN, m2, OrderRequest("600000", "BUY", 1000), "2026-11-27")
            ledger.record_daily_snapshot("2026-11-27", ACCOUNT_MAIN)

            rep = reconcile_mod.reconcile(db, account_id=ACCOUNT_MAIN, as_of="2026-11-26")
            self.assertTrue(rep.ok, [d.detail for d in rep.diffs])
            self.assertEqual(rep.trades, 1)
            self.assertAlmostEqual(rep.cash_replay, 89_995.0, places=2)
            self.assertEqual(rep.positions_replay, {"600000": 1000})

    def test_oversell_in_trades_is_detected_not_swallowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "paper.db"
            ledger = Ledger(db, initial_cash=100_000.0)
            # 模拟历史流水被污染：未买入或买入 100 股却卖出 200 股
            conn = sqlite3.connect(str(db))
            conn.execute(
                """
                INSERT INTO trades (
                    account_id, ts, trade_date, code, name, side, shares, price, amount,
                    fee, tax, slippage_bps, strategy_tag, rule_reason, realized_pnl
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ACCOUNT_MAIN, "2026-11-26T10:00:00", "2026-11-26", "600000", "示例", "SELL", 200, 10.0, 2000.0, 5.0, 1.0, 0.0, "", "", 0.0),
            )
            conn.execute("UPDATE accounts SET cash=? WHERE account_id=?", (101_994.0, ACCOUNT_MAIN))
            conn.commit()
            conn.close()

            rep = reconcile_mod.reconcile(db, account_id=ACCOUNT_MAIN)
            self.assertFalse(rep.ok)
            self.assertTrue(any(d.kind == "trade_unbalanced" for d in rep.diffs))


class TestLedgerFixes(unittest.TestCase):
    def test_rollover_t1_is_idempotent_same_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "paper.db", initial_cash=100_000.0)
            ledger.rollover_t1("2026-11-26")
            m = MatchResult(True, "ok", "600000", "示例", "BUY", "stock", False, 10.0, 1000, 10_000.0, 5.0, 0.0, 0.0)
            ledger.apply_trade(ACCOUNT_MAIN, m, OrderRequest("600000", "BUY", 1000), "2026-11-26")
            # 同日重复调用 rollover_t1 不应解锁当天刚买的 T+1 持仓
            ledger.rollover_t1("2026-11-26")
            state = ledger.load_account_state(ACCOUNT_MAIN)
            self.assertEqual(state.positions["600000"].sellable_shares, 0)

            # 次日 rollover_t1 正常解锁
            ledger.rollover_t1("2026-11-27")
            state2 = ledger.load_account_state(ACCOUNT_MAIN)
            self.assertEqual(state2.positions["600000"].sellable_shares, 1000)

    def test_apply_trade_buy_rejects_negative_cash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "paper.db", initial_cash=5_000.0)
            m = MatchResult(True, "ok", "600000", "示例", "BUY", "stock", False, 10.0, 1000, 10_000.0, 5.0, 0.0, 0.0)
            with self.assertRaises(ValueError):
                ledger.apply_trade(ACCOUNT_MAIN, m, OrderRequest("600000", "BUY", 1000), "2026-11-26")
            self.assertEqual(ledger.load_account_state(ACCOUNT_MAIN).cash, 5_000.0)
            self.assertEqual(ledger.list_trades(ACCOUNT_MAIN), [])


class TestEngineFixes(unittest.TestCase):
    def test_sell_executes_before_buy_on_same_open(self) -> None:
        """同日调仓（买 B 排在卖 A 前面），应先卖 A 腾出仓位上限，再买 B 成功。"""
        dates = ["2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06"]
        bars = {
            "600000": [_bar(d, 10.0) for d in dates],
            "600001": [_bar(d, 10.0) for d in dates],
            "600002": [_bar(d, 10.0) for d in dates],
        }

        class RebalanceStrat(Strategy):
            name = "rebal"

            def on_day(self, ctx: DayContext) -> list[OrderIntent]:
                if ctx.trade_date == "2025-03-04":
                    # 先买满两只（合计约 58%，接近 NEUTRAL 60% 上限）
                    return [
                        OrderIntent("600000", "BUY", 5800, "建仓A"),
                        OrderIntent("600001", "BUY", 5800, "建仓B"),
                    ]
                if ctx.trade_date == "2025-03-05":
                    # 故意把 BUY 放在 SELL 前面
                    return [
                        OrderIntent("600002", "BUY", 5800, "换入C"),
                        OrderIntent("600000", "SELL", 5800, "卖出A"),
                    ]
                return []

        with tempfile.TemporaryDirectory() as tmp:
            res = run_backtest(
                RebalanceStrat(["600000", "600001", "600002"]),
                bars,
                db_path=Path(tmp) / "rebal.db",
                names={"600000": "甲股", "600001": "乙股", "600002": "丙股"},
                slippage_bps=0.0,
                initial_cash=200_000.0,
            )
            self.assertEqual(res.rejected, [], res.rejected)
            self.assertIn("600002", res.mirror)
            self.assertNotIn("600000", res.mirror)

    def test_open_match_uses_quotes_map_for_existing_positions(self) -> None:
        """持有 A 且 A 大涨后，次日开盘买 B 时应按 A 当日开盘价估值而非成本价。"""
        dates = ["2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06"]
        bars = {
            "600000": [_bar("2025-03-03", 10.0), _bar("2025-03-04", 10.0), _bar("2025-03-05", 10.0), _bar("2025-03-06", 20.0)],
            "600001": [_bar(d, 10.0) for d in dates],
        }

        class BuyTwo(Strategy):
            name = "buytwo"

            def on_day(self, ctx: DayContext) -> list[OrderIntent]:
                if ctx.trade_date == "2025-03-04":
                    return [OrderIntent("600000", "BUY", 5000, "买A")]  # 50,000
                if ctx.trade_date == "2025-03-05":
                    # 2025-03-06 开盘 A 涨到 20（市值 100,000），总权益 250,000，NEUTRAL 60% = 150,000；
                    # 若按成本价算总权益只有 200,000（60% = 120,000），买 60,000 的 B 会失败（50k+60k=110k<=120k）；
                    # 用 65,000 的 B：按开盘价估值总仓位 = (100k+65k)/250k = 66% > 60% 应拒；
                    # 但若按成本价算 (50k+65k)/200k = 57.5% <= 60% 会误放行！
                    return [OrderIntent("600001", "BUY", 6500, "买B")]
                return []

        with tempfile.TemporaryDirectory() as tmp:
            res = run_backtest(
                BuyTwo(["600000", "600001"]),
                bars,
                db_path=Path(tmp) / "qmap.db",
                names={"600000": "甲股", "600001": "乙股"},
                slippage_bps=0.0,
                initial_cash=200_000.0,
            )
            self.assertNotIn("600001", res.mirror)
            self.assertTrue(any("体制上限" in r["reason"] for r in res.rejected), res.rejected)


class TestTdxSyncFixes(unittest.TestCase):
    def test_full_sync_overwrites_existing_bars_even_when_added_is_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vipdoc = Path(tmp) / "vipdoc"
            old_bars = [_bar("2026-11-25", 10.0), _bar("2026-11-26", 10.0)]
            day_file = tdx_store.day_path("600000", vipdoc, market=1)
            tdx_store.write_day_file(day_file, old_bars, dp=2)

            fixed_bars = [_bar("2026-11-25", 10.0), _bar("2026-11-26", 12.34)]
            fake_client = mock.MagicMock()
            fake_client.bars.return_value = fixed_bars

            job = tdx_sync.SymbolJob(code="600000", name="示例", market=1, decimal_point=2)
            res = tdx_sync.sync_symbol(fake_client, job, full=True, vipdoc_dir=vipdoc)
            self.assertTrue(res.ok)
            reloaded = tdx_store.read_day_file(day_file, "600000")
            self.assertAlmostEqual(reloaded[-1].close, 12.34, places=2)


class TestOpsAndNotifyFixes(unittest.TestCase):
    def test_kook_send_image_respects_dry_run(self) -> None:
        with mock.patch.object(config, "PAPER_DRY_RUN", True), \
             mock.patch.object(kook, "upload_asset") as m_up:
            res = kook.send_image("/tmp/not_even_exists.png")
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            m_up.assert_not_called()

    def test_check_doc_sync_rewrite_block_only_lists_required_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "core").mkdir()
            (root / "ops").mkdir()
            (root / "core" / "a.py").write_text("", encoding="utf-8")
            (root / "ops" / "b.py").write_text("", encoding="utf-8")
            (root / "config.py").write_text("", encoding="utf-8")
            (root / "README.md").write_text("<!-- MODULES:BEGIN -->\n<!-- MODULES:END -->\n", encoding="utf-8")
            rewritten = check_doc_sync.rewrite_block(root)
            self.assertIn("`core/a.py`", rewritten)
            self.assertNotIn("`ops/b.py`", rewritten)
            self.assertNotIn("`config.py`", rewritten)

    def test_health_check_disk_uses_config_disk_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(config, "DISK_PATHS", [tmp]):
                rep = health_check.check_disk()
                self.assertTrue(any(tmp in line for line in rep["lines"]), rep["lines"])

    def test_health_check_reconcile_checks_all_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "paper.db"
            Ledger(db, accounts=[("aux", "辅账本")], initial_cash=100_000.0)
            # 篡改 aux 账户现金，保持 main 干净
            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE accounts SET cash=999999 WHERE account_id='aux'")
            conn.commit()
            conn.close()

            rep = health_check.check_reconcile(db)
            self.assertEqual(rep["level"], "fail", rep)

    def test_state_ledger_write_uses_atomic_unique_temp_and_preserves_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "history.jsonl"
            state_ledger.write_state("2026-11-26", {"key": "A", "part1": 1}, path=p)
            ok = state_ledger.patch_state("2026-11-26", {"part2": 2}, path=p)
            self.assertTrue(ok)
            rec = state_ledger.load(p)["2026-11-26"]
            self.assertEqual(rec["part1"], 1)
            self.assertEqual(rec["part2"], 2)
            self.assertTrue(state_ledger.check_integrity(p)["ok"])


if __name__ == "__main__":
    unittest.main()
