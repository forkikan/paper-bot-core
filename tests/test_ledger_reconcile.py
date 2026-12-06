"""Unit tests for Ledger, StateLedger and ops.reconcile (T3).

Every SQLite database and JSONL ledger lives in a TemporaryDirectory; the
repository's runtime/demo.db is never opened.
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import state_ledger
from core.ledger import ACCOUNT_MAIN, Ledger
from core.matcher import MatchResult, OrderRequest
from notify import kook
from ops import reconcile as reconcile_mod


def _match(
    side: str,
    price: float,
    shares: int,
    *,
    code: str = "600000",
    name: str = "示例股份",
    fee: float = 0.0,
    tax: float = 0.0,
    t_plus_0: bool = False,
) -> MatchResult:
    return MatchResult(
        ok=True,
        reason="ok",
        code=code,
        name=name,
        side=side,
        asset_type="stock",
        t_plus_0=t_plus_0,
        fill_price=price,
        shares=shares,
        amount=round(price * shares, 2),
        fee=fee,
        tax=tax,
    )


def _order(match: MatchResult) -> OrderRequest:
    return OrderRequest(match.code, match.side, match.shares, "unit-test", "T3")


class _LedgerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "paper.db"
        self.ledger = Ledger(self.db, initial_cash=100_000.0)

    def mutate(self, sql: str, args: tuple = ()) -> None:
        """Direct UPDATE for tamper tests — deliberately bypasses the Ledger API.

        sqlite3's context manager commits but does not close the connection,
        so close it explicitly to avoid ResourceWarnings in the full suite.
        """
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute(sql, args)
            conn.commit()
        finally:
            conn.close()


class TestLedgerTradingLifecycle(_LedgerTestCase):
    """Buy -> T+1 lock -> rollover -> partial sell -> full close."""

    def test_full_lifecycle_with_weighted_average_cost(self) -> None:
        ledger = self.ledger
        day1, day2, day3 = "2026-11-25", "2026-11-26", "2026-11-27"

        # Buy 1000 @ 10, fee 5 -> cash 89995, avg_cost (10000+5)/1000 = 10.005.
        ledger.apply_trade(ACCOUNT_MAIN, _match("BUY", 10.0, 1000, fee=5.0), _order(_match("BUY", 10.0, 1000)), day1)
        st = ledger.load_account_state(ACCOUNT_MAIN)
        self.assertEqual(st.cash, 89_995.0)
        pos = st.positions["600000"]
        self.assertEqual((pos.shares, pos.sellable_shares), (1000, 0))
        self.assertAlmostEqual(pos.avg_cost, 10.005, places=4)

        # Same-day sell must be rejected; nothing changes.
        with self.assertRaisesRegex(ValueError, r"违反 T\+1"):
            ledger.apply_trade(ACCOUNT_MAIN, _match("SELL", 11.0, 500), _order(_match("SELL", 11.0, 500)), day1)
        st = ledger.load_account_state(ACCOUNT_MAIN)
        self.assertEqual(st.cash, 89_995.0)
        self.assertEqual(st.positions["600000"].shares, 1000)

        # Next-day rollover unlocks all shares.
        ledger.rollover_t1(day2)
        self.assertEqual(ledger.load_account_state(ACCOUNT_MAIN).positions["600000"].sellable_shares, 1000)

        # Partial sell 400 @ 12, fee 4, tax 2.
        sell = _match("SELL", 12.0, 400, fee=4.0, tax=2.0)
        pnl1 = ledger.apply_trade(ACCOUNT_MAIN, sell, _order(sell), day2)
        self.assertAlmostEqual(pnl1, 792.0, places=2)  # (12-10.005)*400 - 4 - 2
        st = ledger.load_account_state(ACCOUNT_MAIN)
        self.assertEqual(st.cash, 94_789.0)
        self.assertEqual((st.positions["600000"].shares, st.positions["600000"].sellable_shares), (600, 600))

        # Add 200 @ 8, fee 2 -> moving average (600*10.005 + 1600+2)/800 = 9.50625.
        add = _match("BUY", 8.0, 200, fee=2.0)
        ledger.apply_trade(ACCOUNT_MAIN, add, _order(add), day2)
        pos = ledger.load_account_state(ACCOUNT_MAIN).positions["600000"]
        self.assertEqual(pos.shares, 800)
        self.assertAlmostEqual(pos.avg_cost, 9.5063, places=4)
        self.assertEqual(pos.sellable_shares, 600)  # newly bought shares are locked again

        # Same rollover date is a no-op; a newer date unlocks all.
        ledger.rollover_t1(day2)
        self.assertEqual(ledger.load_account_state(ACCOUNT_MAIN).positions["600000"].sellable_shares, 600)
        ledger.rollover_t1(day3)
        self.assertEqual(ledger.load_account_state(ACCOUNT_MAIN).positions["600000"].sellable_shares, 800)

        # Close the whole position @ 9, fee 8.
        close = _match("SELL", 9.0, 800, fee=8.0)
        pnl2 = ledger.apply_trade(ACCOUNT_MAIN, close, _order(close), day3)
        self.assertAlmostEqual(pnl2, -413.04, places=2)
        st = ledger.load_account_state(ACCOUNT_MAIN)
        self.assertEqual(st.cash, 100_379.0)
        self.assertNotIn("600000", st.positions)
        self.assertTrue(reconcile_mod.reconcile(self.db).ok)

    def test_oversell_and_missing_position_are_rejected(self) -> None:
        ledger = self.ledger
        ledger.rollover_t1("2026-11-25")
        with self.assertRaisesRegex(ValueError, "Missing position for SELL"):
            ledger.apply_trade(ACCOUNT_MAIN, _match("SELL", 10.0, 100), _order(_match("SELL", 10.0, 100)), "2026-11-25")

        buy = _match("BUY", 10.0, 100)
        ledger.apply_trade(ACCOUNT_MAIN, buy, _order(buy), "2026-11-25")
        ledger.rollover_t1("2026-11-26")
        with self.assertRaisesRegex(ValueError, "SELL 超卖拒绝"):
            ledger.apply_trade(ACCOUNT_MAIN, _match("SELL", 10.0, 101), _order(_match("SELL", 10.0, 101)), "2026-11-26")
        self.assertEqual(ledger.load_account_state(ACCOUNT_MAIN).positions["600000"].shares, 100)

    def test_insufficient_cash_is_rejected_atomic(self) -> None:
        buy = _match("BUY", 10.0, 20_000)  # 200,000 > 100,000
        with self.assertRaisesRegex(ValueError, "现金不足拒绝"):
            self.ledger.apply_trade(ACCOUNT_MAIN, buy, _order(buy), "2026-11-25")
        st = self.ledger.load_account_state(ACCOUNT_MAIN)
        self.assertEqual(st.cash, 100_000.0)
        self.assertEqual(st.positions, {})
        self.assertEqual(self.ledger.list_trades(ACCOUNT_MAIN), [])

    def test_failed_match_is_never_written(self) -> None:
        failed = MatchResult(ok=False, reason="limit-up", side="BUY", code="600000")
        with self.assertRaisesRegex(ValueError, "Cannot apply failed match"):
            self.ledger.apply_trade(ACCOUNT_MAIN, failed, _order(failed), "2026-11-25")
        self.assertEqual(self.ledger.list_trades(ACCOUNT_MAIN), [])


class TestLedgerAccountsAndSnapshots(_LedgerTestCase):
    def test_accounts_are_isolated(self) -> None:
        db = self.root / "multi.db"  # fresh file so initial_cash applies to both accounts
        ledger = Ledger(db, accounts=[("sub", "子账本")], initial_cash=50_000.0)
        buy = _match("BUY", 10.0, 1000)
        ledger.apply_trade(ACCOUNT_MAIN, buy, _order(buy), "2026-11-25")

        main = ledger.load_account_state(ACCOUNT_MAIN)
        sub = ledger.load_account_state("sub")
        self.assertEqual(main.cash, 40_000.0)
        self.assertEqual(sub.cash, 50_000.0)
        self.assertIn("600000", main.positions)
        self.assertEqual(sub.positions, {})
        self.assertEqual(len(ledger.list_trades(ACCOUNT_MAIN)), 1)
        self.assertEqual(ledger.list_trades("sub"), [])
        self.assertEqual({a["account_id"] for a in ledger.list_accounts()}, {ACCOUNT_MAIN, "sub"})

    def test_daily_snapshot_is_idempotent_and_account_scoped(self) -> None:
        db = self.root / "snapshot.db"
        ledger = Ledger(db, accounts=[("sub", "子账本")], initial_cash=100_000.0)
        buy = _match("BUY", 10.0, 1000, fee=5.0)
        ledger.apply_trade(ACCOUNT_MAIN, buy, _order(buy), "2026-11-25")

        first = ledger.record_daily_snapshot("2026-11-25", ACCOUNT_MAIN)
        self.assertEqual(first["cash"], 89_995.0)
        self.assertAlmostEqual(first["market_value"], 10_005.0, places=2)
        self.assertAlmostEqual(first["equity"], 100_000.0, places=2)

        again = ledger.record_daily_snapshot("2026-11-25", ACCOUNT_MAIN)
        self.assertEqual(again["equity"], first["equity"])
        self.assertEqual(len(ledger.list_snapshots(ACCOUNT_MAIN)), 1)

        ledger.record_daily_snapshot("2026-11-26", ACCOUNT_MAIN)
        snapshots = ledger.list_snapshots(ACCOUNT_MAIN)
        self.assertEqual([s["trade_date"] for s in snapshots], ["2026-11-25", "2026-11-26"])
        self.assertEqual(ledger.get_latest_snapshot(ACCOUNT_MAIN)["trade_date"], "2026-11-26")
        self.assertEqual(ledger.list_snapshots("sub"), [])

    def test_unknown_account_raises(self) -> None:
        with self.assertRaises(KeyError):
            self.ledger.load_account_state("nope")


class TestReconcile(_LedgerTestCase):
    def _seed(self) -> None:
        buy = _match("BUY", 10.0, 1000, fee=5.0)
        self.ledger.apply_trade(ACCOUNT_MAIN, buy, _order(buy), "2026-11-25")
        self.ledger.rollover_t1("2026-11-26")
        sell = _match("SELL", 12.0, 400, fee=4.0, tax=2.0)
        self.ledger.apply_trade(ACCOUNT_MAIN, sell, _order(sell), "2026-11-26")

    def test_clean_book_is_ok(self) -> None:
        self._seed()
        rep = reconcile_mod.reconcile(self.db)
        self.assertTrue(rep.ok)
        self.assertEqual(rep.diffs, [])
        self.assertEqual(rep.trades, 2)
        self.assertEqual(rep.cash_book, rep.cash_replay)
        self.assertEqual(rep.positions_book, {"600000": 600})

    def test_tampered_cash_is_detected(self) -> None:
        self._seed()
        self.mutate("UPDATE accounts SET cash=cash+100 WHERE account_id=?", (ACCOUNT_MAIN,))
        rep = reconcile_mod.reconcile(self.db)
        self.assertFalse(rep.ok)
        cash_diffs = [d for d in rep.diffs if d.kind == "cash"]
        self.assertEqual(len(cash_diffs), 1)
        self.assertAlmostEqual(cash_diffs[0].delta, 100.0, places=2)
        self.assertFalse(any(d.kind == "shares" for d in rep.diffs))

    def test_tampered_shares_is_detected(self) -> None:
        self._seed()
        self.mutate("UPDATE positions SET shares=shares+1 WHERE account_id=?", (ACCOUNT_MAIN,))
        rep = reconcile_mod.reconcile(self.db)
        self.assertFalse(rep.ok)
        share_diffs = [d for d in rep.diffs if d.kind == "shares"]
        self.assertEqual(len(share_diffs), 1)
        self.assertEqual(share_diffs[0].delta, 1)

    def test_cli_exit_codes(self) -> None:
        self._seed()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = reconcile_mod.main(["--db", str(self.db), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])

        self.mutate("UPDATE accounts SET cash=cash+0.5 WHERE account_id=?", (ACCOUNT_MAIN,))
        with contextlib.redirect_stdout(io.StringIO()):
            code = reconcile_mod.main(["--db", str(self.db)])
        self.assertEqual(code, 1)

    def test_cli_missing_db_returns_2(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            code = reconcile_mod.main(["--db", str(self.root / "missing.db")])
        self.assertEqual(code, 2)

    def test_reconcile_is_read_only(self) -> None:
        self._seed()
        before = self.db.read_bytes()
        reconcile_mod.reconcile(self.db)
        self.assertEqual(self.db.read_bytes(), before)


class TestStateLedger(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state" / "history.jsonl"

    def test_write_load_and_same_day_overwrite(self) -> None:
        state_ledger.write_state("2026-11-25", {"key": "above|GREEN", "regime": "a"}, path=self.path)
        state_ledger.write_state("2026-11-25", {"key": "below|RED", "decision": "b"}, path=self.path)
        recs = state_ledger.load(self.path)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs["2026-11-25"]["key"], "below|RED")
        self.assertEqual(recs["2026-11-25"]["regime"], "a")  # shallow merge keeps the other half
        self.assertEqual(recs["2026-11-25"]["decision"], "b")
        self.assertEqual(recs["2026-11-25"]["v"], state_ledger.SCHEMA_VERSION)

    def test_patch_without_base_is_noop(self) -> None:
        self.assertFalse(state_ledger.patch_state("2026-11-25", {"x": 1}, path=self.path))
        self.assertFalse(self.path.exists())

        state_ledger.write_state("2026-11-26", {"key": "k"}, path=self.path)
        self.assertTrue(state_ledger.patch_state("2026-11-26", {"y": 2}, path=self.path))
        self.assertEqual(state_ledger.load(self.path)["2026-11-26"]["y"], 2)

    def test_none_in_patch_does_not_erase_existing_value(self) -> None:
        state_ledger.write_state("2026-11-25", {"a": 1, "nested": {"x": 1, "y": 2}}, path=self.path)
        state_ledger.patch_state(
            "2026-11-25", {"a": None, "nested": {"x": 99}}, path=self.path
        )
        rec = state_ledger.load(self.path)["2026-11-25"]
        self.assertEqual(rec["a"], 1)
        self.assertEqual(rec["nested"], {"x": 99, "y": 2})

    def test_invalid_inputs_do_not_write(self) -> None:
        with self.assertRaisesRegex(ValueError, "needs trade_date"):
            state_ledger.write_state("", {"a": 1}, path=self.path)
        self.assertFalse(state_ledger.patch_state("", {"a": 1}, path=self.path))
        self.assertFalse(self.path.exists())

    def test_corrupt_line_is_skipped_and_reported(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            'not json\n{"trade_date": "2026-11-26", "key": "ok"}\n{"trade_date": "2026-11-25", "key": "a"}\n',
            encoding="utf-8",
        )
        recs = state_ledger.load(self.path)
        self.assertEqual(set(recs), {"2026-11-25", "2026-11-26"})
        rep = state_ledger.check_integrity(self.path)
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["bad_lines"], [1])
        self.assertTrue(rep["unsorted"])

    def test_missing_file_is_fine(self) -> None:
        self.assertEqual(state_ledger.load(self.path), {})
        rep = state_ledger.check_integrity(self.path)
        self.assertTrue(rep["ok"])
        self.assertFalse(rep["exists"])

    def test_make_key_and_summarize(self) -> None:
        self.assertEqual(state_ledger.make_key("above", "GREEN", "normal"), "above|GREEN|normal")
        self.assertEqual(state_ledger.make_key(None, "RED", ""), "unknown|RED|unknown")
        state_ledger.write_state("2026-11-25", {"key": "k1", "decision": True}, path=self.path)
        state_ledger.write_state("2026-11-26", {"key": "k1"}, path=self.path)
        state_ledger.write_state("2026-11-27", {"key": "k2"}, path=self.path)
        summary = state_ledger.summarize(
            path=self.path, count_if={"decision": lambda r: bool(r.get("decision"))}
        )
        self.assertEqual(summary["k1"], {"days": 2, "first": "2026-11-25", "last": "2026-11-26", "with_decision": 1})
        self.assertEqual(summary["k2"]["days"], 1)
        self.assertTrue(state_ledger.check_integrity(self.path)["ok"])


class TestReconcileAlert(_LedgerTestCase):
    """S7：收盘对账告警钩子与当日去重（临时库 + 注入 today，零网络）。"""

    def _seed(self) -> None:
        buy = _match("BUY", 10.0, 1000, fee=5.0)
        self.ledger.apply_trade(ACCOUNT_MAIN, buy, _order(buy), "2026-11-25")
        self.ledger.rollover_t1("2026-11-26")
        sell = _match("SELL", 12.0, 400, fee=4.0, tax=2.0)
        self.ledger.apply_trade(ACCOUNT_MAIN, sell, _order(sell), "2026-11-26")

    def _tamper(self) -> None:
        self.mutate("UPDATE accounts SET cash=cash+100 WHERE account_id=?", (ACCOUNT_MAIN,))

    def test_clean_book_is_silent(self) -> None:
        self._seed()
        notify = mock.Mock()
        state = self.root / "alert_state.json"
        rep = reconcile_mod.reconcile_and_alert(
            self.db, ACCOUNT_MAIN, notify=notify, state_path=state, today="2026-11-30"
        )
        self.assertTrue(rep["ok"])
        self.assertFalse(rep["alerted"])
        notify.assert_not_called()
        self.assertFalse(state.exists())

    def test_first_diff_alerts_once(self) -> None:
        self._seed()
        self._tamper()
        notify = mock.Mock()
        state = self.root / "alert_state.json"
        rep = reconcile_mod.reconcile_and_alert(
            self.db, ACCOUNT_MAIN, notify=notify, state_path=state, today="2026-11-30"
        )
        self.assertFalse(rep["ok"])
        self.assertTrue(rep["alerted"])
        notify.assert_called_once()
        self.assertIn("账户=main", notify.call_args.args[0])
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["date"], "2026-11-30")
        self.assertEqual(saved["sent"], [ACCOUNT_MAIN])

    def test_same_day_repeat_is_deduped(self) -> None:
        self._seed()
        self._tamper()
        notify = mock.Mock()
        state = self.root / "alert_state.json"
        kwargs = dict(
            notify=notify, state_path=state, today="2026-11-30"
        )
        reconcile_mod.reconcile_and_alert(self.db, ACCOUNT_MAIN, **kwargs)
        second = reconcile_mod.reconcile_and_alert(self.db, ACCOUNT_MAIN, **kwargs)
        self.assertFalse(second["alerted"])
        notify.assert_called_once()

    def test_next_day_alerts_again(self) -> None:
        self._seed()
        self._tamper()
        notify = mock.Mock()
        state = self.root / "alert_state.json"
        reconcile_mod.reconcile_and_alert(
            self.db, ACCOUNT_MAIN, notify=notify, state_path=state, today="2026-11-30"
        )
        rep = reconcile_mod.reconcile_and_alert(
            self.db, ACCOUNT_MAIN, notify=notify, state_path=state, today="2026-12-01"
        )
        self.assertTrue(rep["alerted"])
        self.assertEqual(notify.call_count, 2)

    def test_no_notify_is_safe(self) -> None:
        self._seed()
        self._tamper()
        rep = reconcile_mod.reconcile_and_alert(self.db, ACCOUNT_MAIN)
        self.assertFalse(rep["ok"])
        self.assertFalse(rep["alerted"])

    def test_corrupt_state_degrades_to_alert(self) -> None:
        self._seed()
        self._tamper()
        state = self.root / "alert_state.json"
        state.write_text("{broken", encoding="utf-8")
        notify = mock.Mock()
        rep = reconcile_mod.reconcile_and_alert(
            self.db, ACCOUNT_MAIN, notify=notify, state_path=state, today="2026-11-30"
        )
        self.assertTrue(rep["alerted"])
        notify.assert_called_once()

    def test_cli_notify_and_alert_state(self) -> None:
        self._seed()
        state = self.root / "alert_state.json"
        with mock.patch.object(kook, "send_text", return_value={"ok": True}) as send:
            with contextlib.redirect_stdout(io.StringIO()):
                clean = reconcile_mod.main([
                    "--db", str(self.db), "--notify", "--alert-state", str(state)
                ])
            self.assertEqual(clean, 0)
            send.assert_not_called()

            self._tamper()
            with contextlib.redirect_stdout(io.StringIO()):
                bad = reconcile_mod.main([
                    "--db", str(self.db), "--notify", "--alert-state", str(state)
                ])
            self.assertEqual(bad, 1)
            send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
