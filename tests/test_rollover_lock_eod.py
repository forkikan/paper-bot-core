"""T+1 开盘解锁护栏、收盘轮事件推断与文件锁冲突归因。

三块被测原语都围绕同一个问题：**无人值守时，「该不该解锁 / 该不该认为已完成 /
该不该跑」这三个判断，靠猜时刻或靠一行 stdout 都不够**。

* `Ledger.rollover_t1` 必须只在「昨日及更早买入」的范围内解锁，盘中误调不得把
  当日买入变成可卖（T+1 穿成 T+0），且同日重复调用天然幂等、能自愈漏解锁；
* `ops.reconcile.eod_rollover_done` 优先看收盘轮有没有落库（状态文件事件），
  墙钟只做兜底，且判定依据要写进报告；
* `ops.guard.FileLockGuard` 抢不到锁时不能截断持锁者自述，还要把「已跑多久、
  是否 >= 60s」追加成结构化 JSONL。

所有 SQLite 库与状态文件都落在 TemporaryDirectory，不碰仓库内 runtime/。
"""

from __future__ import annotations

import contextlib
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from core.ledger import ACCOUNT_MAIN, Ledger
from core.matcher import MatchResult, OrderRequest
from core.trading_calendar import _now_cn
from ops import guard as guard_mod
from ops import reconcile as reconcile_mod


def _match(
    side: str,
    price: float,
    shares: int,
    *,
    code: str = "600000",
    name: str = "示例股份",
    t_plus_0: bool = False,
    fee: float = 0.0,
) -> MatchResult:
    return MatchResult(
        ok=True,
        reason="ok",
        code=code,
        name=name,
        side=side,
        asset_type="fund" if t_plus_0 else "stock",
        t_plus_0=t_plus_0,
        fill_price=price,
        shares=shares,
        amount=round(price * shares, 2),
        fee=fee,
        tax=0.0,
    )


def _buy(ledger: Ledger, day: str, shares: int, price: float = 10.0,
         *, code: str = "600000", t_plus_0: bool = False) -> None:
    m = _match("BUY", price, shares, code=code, t_plus_0=t_plus_0)
    ledger.apply_trade(ACCOUNT_MAIN, m, OrderRequest(code, "BUY", shares), day)


def _sellable(ledger: Ledger, code: str = "600000") -> int:
    return ledger.load_account_state(ACCOUNT_MAIN).positions[code].sellable_shares


def _shares(ledger: Ledger, code: str = "600000") -> int:
    return ledger.load_account_state(ACCOUNT_MAIN).positions[code].shares


def _acquire_quietly(g: "guard_mod.FileLockGuard") -> bool:
    """抢锁；把冲突时的结构化 stdout 行收进缓冲，保持测试输出干净。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ok = g.acquire()
    return ok


class TestStrictRolloverGuard(unittest.TestCase):
    """rollover_t1 只解锁「trade_date 之前」买入的 T+1 持仓。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = Ledger(self.root / "paper.db", initial_cash=500_000.0)

    def test_same_day_buy_stays_locked_when_rollover_called_midday(self) -> None:
        """盘中误调 rollover_t1(当日) 不得解锁当日买入——这是 T+0 穿仓的直接来源。"""
        _buy(self.ledger, "2026-11-26", 1000)
        self.ledger.rollover_t1("2026-11-26")
        self.assertEqual(_sellable(self.ledger), 0)

        # 误调后仍必须拒绝当日卖出（账本是最后一道防线）
        sell = _match("SELL", 11.0, 1000)
        with self.assertRaises(ValueError):
            self.ledger.apply_trade(ACCOUNT_MAIN, sell, OrderRequest("600000", "SELL", 1000), "2026-11-26")

    def test_same_day_addon_unlocks_only_the_older_shares(self) -> None:
        """昨日持仓 1000 股 + 今日加仓 500 股 → 只解锁 1000 股，加仓部分仍锁定。"""
        _buy(self.ledger, "2026-11-25", 1000)
        _buy(self.ledger, "2026-11-26", 500, price=9.0)

        self.ledger.rollover_t1("2026-11-26")
        self.assertEqual(_shares(self.ledger), 1500)
        self.assertEqual(_sellable(self.ledger), 1000)

        # 卖 1200 股（> 可卖 1000）必须被拒
        sell = _match("SELL", 10.0, 1200)
        with self.assertRaises(ValueError):
            self.ledger.apply_trade(ACCOUNT_MAIN, sell, OrderRequest("600000", "SELL", 1200), "2026-11-26")

    def test_next_day_rollover_unlocks_everything(self) -> None:
        _buy(self.ledger, "2026-11-25", 1000)
        _buy(self.ledger, "2026-11-26", 500, price=9.0)
        self.ledger.rollover_t1("2026-11-27")
        self.assertEqual(_sellable(self.ledger), 1500)

    def test_t_plus_0_is_fully_unlocked_regardless_of_date(self) -> None:
        """T+0 品种不受 T+1 约束：买入即可卖，rollover 不该把它当成「待解锁」。"""
        _buy(self.ledger, "2026-11-26", 1000, t_plus_0=True)
        self.assertEqual(_sellable(self.ledger), 1000)

        _buy(self.ledger, "2026-11-26", 1000, code="510300", t_plus_0=True)
        self.ledger.rollover_t1("2026-11-26")
        self.assertEqual(_sellable(self.ledger, "510300"), 1000)

    def test_repeated_rollover_is_idempotent_and_monotonic(self) -> None:
        """同日反复调用只增不减；也不会因为重复调用把当日买入解锁。"""
        _buy(self.ledger, "2026-11-25", 800)
        for _ in range(3):
            self.ledger.rollover_t1("2026-11-26")
        self.assertEqual(_sellable(self.ledger), 800)

        _buy(self.ledger, "2026-11-26", 200)
        for _ in range(3):
            self.ledger.rollover_t1("2026-11-26")
        self.assertEqual(_sellable(self.ledger), 800)

    def test_earlier_trade_date_never_over_unlocks(self) -> None:
        """传入更早的 trade_date（补跑历史）时，只能少解锁，不能多解锁。"""
        _buy(self.ledger, "2026-11-25", 1000)
        _buy(self.ledger, "2026-11-26", 1000, price=9.0)

        self.ledger.rollover_t1("2026-11-25")
        self.assertEqual(_sellable(self.ledger), 0)     # 两笔买入都不早于 11-25

        self.ledger.rollover_t1("2026-11-26")
        self.assertEqual(_sellable(self.ledger), 1000)  # 只有 11-25 那笔解锁

    def test_rollover_repairs_missed_unlock_without_watermark(self) -> None:
        """历史漏解锁能自愈：不再依赖 last_rollover_date 水位，按流水重算即可补上。"""
        _buy(self.ledger, "2026-11-25", 1000)
        # 模拟「水位写过、解锁没落全」的坏状态
        conn = sqlite3.connect(str(self.root / "paper.db"))
        try:
            conn.execute("UPDATE positions SET sellable_shares=0 WHERE account_id=?", (ACCOUNT_MAIN,))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(_sellable(self.ledger), 0)

        self.ledger.rollover_t1("2026-11-26")
        self.assertEqual(_sellable(self.ledger), 1000)

    def test_rollover_on_empty_book_is_noop(self) -> None:
        self.ledger.rollover_t1("2026-11-26")
        self.assertEqual(self.ledger.load_account_state(ACCOUNT_MAIN).positions, {})


class TestEodRolloverDone(unittest.TestCase):
    """收盘轮推断：事件优先，墙钟兜底，依据必须可归因。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "runner_state.json"

    def _write_state(self, payload) -> None:
        self.state.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def _today8(self) -> str:
        return _now_cn().strftime("%Y%m%d")

    def _today_at(self, hour: int, minute: int = 0) -> datetime:
        """今天（上海时区）但把时刻钉死，避免单测结果随跑测试的时间漂移。"""
        return _now_cn().replace(hour=hour, minute=minute, second=0, microsecond=0)

    def test_close_cutoff_in_state_means_done(self) -> None:
        self._write_state({"date": self._today8(), "last_cutoff": "1500"})
        done, basis = reconcile_mod.eod_rollover_done(self.state)
        self.assertTrue(done)
        self.assertEqual(basis, "state:cut=1500")

    def test_earlier_cutoff_is_not_done_even_after_wall_clock_fallback(self) -> None:
        """核心回归：状态停在 1445 时，哪怕墙钟 16:00 也不许判「已完成」。"""
        self._write_state({"date": self._today8(), "last_cutoff": "1445"})
        done, basis = reconcile_mod.eod_rollover_done(self.state, now=self._today_at(16, 0))
        self.assertFalse(done)
        self.assertEqual(basis, "state:cut=1445")

    def test_missing_state_falls_back_to_clock(self) -> None:
        done, basis = reconcile_mod.eod_rollover_done(self.state, now=self._today_at(15, 30))
        self.assertTrue(done)
        self.assertEqual(basis, "clock")

        done2, basis2 = reconcile_mod.eod_rollover_done(self.state, now=self._today_at(14, 0))
        self.assertFalse(done2)
        self.assertEqual(basis2, "clock")

    def test_stale_or_corrupt_state_falls_back_to_clock(self) -> None:
        self._write_state({"date": "20260101", "last_cutoff": "1500"})   # 不是今天
        done, basis = reconcile_mod.eod_rollover_done(self.state, now=self._today_at(9, 20))
        self.assertFalse(done)
        self.assertEqual(basis, "clock")

        self.state.write_text("{not json", encoding="utf-8")
        done2, basis2 = reconcile_mod.eod_rollover_done(self.state, now=self._today_at(9, 20))
        self.assertFalse(done2)
        self.assertEqual(basis2, "clock")

    def test_state_without_cutoff_falls_back_to_clock(self) -> None:
        self._write_state({"date": self._today8()})
        done, basis = reconcile_mod.eod_rollover_done(self.state, now=self._today_at(16, 0))
        self.assertTrue(done)
        self.assertEqual(basis, "clock")

    def test_custom_cutoff_and_fallback_are_respected(self) -> None:
        self._write_state({"date": self._today8(), "last_cutoff": "1130"})
        done, basis = reconcile_mod.eod_rollover_done(self.state, close_cutoff="1130")
        self.assertTrue(done)
        self.assertEqual(basis, "state:cut=1130")

        done2, basis2 = reconcile_mod.eod_rollover_done(
            self.root / "nope.json", fallback_hhmm="09:00", now=datetime(2026, 11, 26, 9, 1, 0)
        )
        self.assertTrue(done2)
        self.assertEqual(basis2, "clock")

    def test_invalid_hhmm_raises(self) -> None:
        for bad in ("", "15", "abc", "2460", "99:99"):
            with self.assertRaises(ValueError, msg=bad):
                reconcile_mod.eod_rollover_done(self.root / "nope.json", fallback_hhmm=bad)

    def test_state_file_is_not_created(self) -> None:
        reconcile_mod.eod_rollover_done(self.state, now=datetime(2026, 11, 26, 16, 0, 0))
        self.assertFalse(self.state.exists())


class TestReportCarriesEodAttribution(unittest.TestCase):
    """Report / as_dict / format_report 三处都要能看到收盘轮判定与依据。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "paper.db"
        self.ledger = Ledger(self.db, initial_cash=100_000.0)
        _buy(self.ledger, "2026-11-25", 1000)

    def test_explicit_flag_is_labelled_explicit(self) -> None:
        rep = reconcile_mod.reconcile(self.db, ACCOUNT_MAIN, eod_done=True)
        self.assertTrue(rep.ok)
        self.assertIs(rep.eod_done, True)
        self.assertEqual(rep.eod_basis, "explicit")
        self.assertEqual(rep.as_dict()["eod"], {"done": True, "basis": "explicit"})
        self.assertIn("收盘轮 已完成（依据 explicit）", reconcile_mod.format_report(rep))

    def test_state_event_is_used_by_default(self) -> None:
        state = self.root / "runner_state.json"
        state.write_text(
            json.dumps({"date": _now_cn().strftime("%Y%m%d"), "last_cutoff": "1500"}),
            encoding="utf-8",
        )
        rep = reconcile_mod.reconcile(self.db, ACCOUNT_MAIN, state_path=state)
        self.assertTrue(rep.eod_done)
        self.assertEqual(rep.eod_basis, "state:cut=1500")
        self.assertIn("依据 state:cut=1500", reconcile_mod.format_report(rep))

    def test_eod_does_not_change_ok_verdict(self) -> None:
        """收盘轮没跑完不是对账差异，退出码不能因此变红。"""
        rep = reconcile_mod.reconcile(self.db, ACCOUNT_MAIN, eod_done=False)
        self.assertTrue(rep.ok)
        self.assertIs(rep.eod_done, False)
        state = self.root / "runner_state.json"
        state.write_text(
            json.dumps({"date": _now_cn().strftime("%Y%m%d"), "last_cutoff": "1445"}),
            encoding="utf-8",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = reconcile_mod.main(["--db", str(self.db), "--eod-state", str(state), "--json"])
        self.assertEqual(rc, 0)
        self.assertFalse(json.loads(buf.getvalue())["eod"]["done"])


class TestFileLockGuard(unittest.TestCase):
    """非阻塞文件锁：互斥、自述不被截断、冲突有结构化归因。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lock_path = self.root / "runner.lock"
        self.skip_path = self.root / "lock_skip.jsonl"

    def _guard(self, tag: str = "unit") -> guard_mod.FileLockGuard:
        return guard_mod.FileLockGuard(self.lock_path, tag=tag)

    def test_acquire_writes_self_description_and_release_clears(self) -> None:
        g = self._guard("round")
        self.assertTrue(g.acquire())
        self.assertTrue(g.acquired)
        info = g.holder()
        self.assertEqual(info["pid"], os.getpid())
        self.assertEqual(info["tag"], "round")
        self.assertIsInstance(info["start"], float)

        g.release()
        self.assertFalse(g.acquired)
        self.assertEqual(self.lock_path.read_text(encoding="utf-8"), "")

    def test_second_guard_is_blocked_and_logs_skip(self) -> None:
        first = self._guard("first")
        self.assertTrue(first.acquire())
        second = self._guard("second")
        try:
            self.assertFalse(_acquire_quietly(second))
            self.assertFalse(second.acquired)
            rec = second.last_skip
            self.assertIsNotNone(rec)
            self.assertEqual(rec["reason"], "lock_busy")
            self.assertEqual(rec["tag"], "second")
            self.assertIn("long", rec)
            lines = self.skip_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["tag"], "second")
        finally:
            first.release()

        # 释放后同一路径可以重新抢到
        third = self._guard("third")
        self.assertTrue(third.acquire())
        third.release()

    def test_failed_acquire_does_not_truncate_holder_description(self) -> None:
        """核心回归：抢锁失败不能把持锁者自述抹掉，否则归因永远拿不到持锁时长。"""
        first = self._guard("holder")
        self.assertTrue(first.acquire())
        try:
            before = self.lock_path.read_text(encoding="utf-8")
            blocked = self._guard("blocked")
            self.assertFalse(_acquire_quietly(blocked))
            self.assertEqual(self.lock_path.read_text(encoding="utf-8"), before)
        finally:
            first.release()

    def test_long_flag_marks_holder_over_threshold(self) -> None:
        first = self._guard("slow")
        self.assertTrue(first.acquire())
        try:
            # 持锁者自述里的 start 往前挪 120s（flock 仍由 first 的 fd 持有）
            stale = {"pid": os.getpid(), "start": guard_mod.time.time() - 120.0, "tag": "slow"}
            self.lock_path.write_text(json.dumps(stale), encoding="utf-8")
            blocked = self._guard("blocked")
            self.assertFalse(_acquire_quietly(blocked))
            self.assertTrue(blocked.last_skip["long"])
            self.assertGreaterEqual(blocked.last_skip["held_s"], 100.0)
        finally:
            first.release()

    def test_short_holder_is_not_marked_long(self) -> None:
        first = self._guard("fast")
        self.assertTrue(first.acquire())
        try:
            blocked = self._guard("blocked")
            self.assertFalse(_acquire_quietly(blocked))
            self.assertFalse(blocked.last_skip["long"])
        finally:
            first.release()

    def test_holder_age_falls_back_to_mtime(self) -> None:
        self.lock_path.write_text("", encoding="utf-8")
        old = guard_mod.time.time() - 90.0
        os.utime(self.lock_path, (old, old))
        g = self._guard()
        age = g.holder_age()
        self.assertIsNotNone(age)
        self.assertGreaterEqual(age, 80.0)

    def test_context_manager_releases(self) -> None:
        with self._guard("ctx") as g:
            self.assertTrue(g.acquired)
        self.assertFalse(g.acquired)
        self.assertEqual(self.lock_path.read_text(encoding="utf-8"), "")

    def test_open_error_is_treated_as_skip(self) -> None:
        """运行目录不可用（这里用目录冒充锁文件）时判为抢锁失败并记 open_error。"""
        g = guard_mod.FileLockGuard(self.root, tag="broken")
        self.assertFalse(_acquire_quietly(g))
        self.assertEqual(g.last_skip["reason"].split(":")[0], "open_error")
        self.assertIsNone(g.last_skip["held_s"])
        self.assertFalse(g.last_skip["long"])

    def test_missing_fcntl_degrades_to_passthrough(self) -> None:
        with mock.patch.object(guard_mod, "fcntl", None):
            g = self._guard("degraded")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(g.acquire())
            self.assertTrue(g.degraded)
            g.release()

    def test_skip_log_appends_across_rounds(self) -> None:
        first = self._guard("first")
        self.assertTrue(first.acquire())
        try:
            for i in range(3):
                _acquire_quietly(self._guard(f"skip{i}"))
        finally:
            first.release()
        lines = self.skip_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual([json.loads(x)["tag"] for x in lines], ["skip0", "skip1", "skip2"])


if __name__ == "__main__":
    unittest.main()
