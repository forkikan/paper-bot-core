"""盘中报价流水：只负责把当时的价格留下来，不判断、不采样。"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import config
from core import ticklog


def _q(price=10.0, chg=0.01, bv=1000, av=2000, tr=3.5):
    return SimpleNamespace(price=price, change_pct=chg, bid_vols=[bv], ask_vols=[av], turnover_rate=tr)


class TestTickLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_dir = config.TICKS_DIR
        self._old_on = config.TICK_LOG
        config.TICKS_DIR = Path(self._tmp.name)
        config.TICK_LOG = True

    def tearDown(self) -> None:
        config.TICKS_DIR = self._old_dir
        config.TICK_LOG = self._old_on
        self._tmp.cleanup()

    def _lines(self, day="2026-11-30"):
        p = config.TICKS_DIR / f"ticks_{day}.jsonl"
        if not p.exists():
            return []
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_appends_one_line_per_tick(self) -> None:
        quotes = {"300413": _q(28.0, 0.02), "000300": _q(4100.0, -0.01, tr=None)}
        self.assertTrue(ticklog.record("2026-11-30", "2026-11-30 10:00:03", quotes))
        self.assertTrue(ticklog.record("2026-11-30", "2026-11-30 10:01:03", quotes))
        rows = self._lines()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["ts"], "10:00:03")
        self.assertEqual(rows[0]["q"]["300413"][0], 28.0)
        self.assertIsNone(rows[0]["q"]["000300"][4])

    def test_keeps_which_account_holds_what(self) -> None:
        ticklog.record(
            "2026-11-30", "2026-11-30 10:00:03", {"300413": _q()},
            held={"swing_only": ["300413"], "swing_plus_t": []},
        )
        row = self._lines()[0]
        self.assertEqual(row["hold"], {"swing_only": ["300413"]})

    def test_switch_off_writes_nothing(self) -> None:
        config.TICK_LOG = False
        self.assertFalse(ticklog.record("2026-11-30", "2026-11-30 10:00:03", {"300413": _q()}))
        self.assertEqual(self._lines(), [])

    def test_quotes_without_price_are_dropped_not_written_as_zero(self) -> None:
        """`informal` 的 0 价会被当成真实价格算进回撤，宁可整行不写。"""
        self.assertFalse(ticklog.record("2026-11-30", "2026-11-30 10:00:03", {"300413": _q(0.0)}))
        self.assertEqual(self._lines(), [])

    def test_never_raises_when_the_disk_is_gone(self) -> None:
        # 临时目录内的普通文件挡住路径：mkdir 必然 NotADirectoryError。
        # 比 chmod 只读更可靠（root 下 chmod 可被绕过），也不依赖 /proc。
        blocker = Path(self._tmp.name) / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        config.TICKS_DIR = blocker / "ticks"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            written = ticklog.record("2026-11-30", "2026-11-30 10:00:03", {"300413": _q()})
        self.assertFalse(written)
        # 吞异常但留一行提示——正是 ticklog.py 顶部承诺的契约，故断言而非静默吞掉。
        self.assertIn("[paper-bot-core] ticklog skip:", out.getvalue())

    def test_prune_drops_only_old_files(self) -> None:
        for day in ("2026-06-01", "2026-07-01", "2026-11-30"):
            (config.TICKS_DIR / f"ticks_{day}.jsonl").write_text("{}\n", encoding="utf-8")
        old = config.TICK_LOG_KEEP_DAYS
        try:
            config.TICK_LOG_KEEP_DAYS = 120
            self.assertEqual(ticklog.prune("2026-11-30"), 2)
        finally:
            config.TICK_LOG_KEEP_DAYS = old
        left = sorted(p.stem for p in config.TICKS_DIR.glob("ticks_*.jsonl"))
        self.assertEqual(left, ["ticks_2026-11-30"])

    def test_stats_counts_lines(self) -> None:
        ticklog.record("2026-11-30", "2026-11-30 10:00:03", {"300413": _q()})
        ticklog.record("2026-11-30", "2026-11-30 10:01:03", {"300413": _q()})
        self.assertEqual(ticklog.stats("2026-11-30")["lines"], 2)


if __name__ == "__main__":
    unittest.main()
