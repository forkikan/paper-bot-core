from __future__ import annotations

import unittest

from core.lots import Lot, LotBook, TwoStageEntry


class TestLotBook(unittest.TestCase):
    def test_fifo_sell_and_t_plus_1_lock(self) -> None:
        book = LotBook(t_plus=1)
        book.add_lot("sh600000", 500, 10.0, "2026-01-05", tag="stage1")
        book.add_lot("sh600000", 500, 11.0, "2026-01-06", tag="stage2")

        self.assertEqual(book.total_shares("sh600000"), 1000)
        self.assertEqual(book.sellable_shares("sh600000", "2026-01-06"), 500)
        self.assertEqual(book.locked_shares("sh600000", "2026-01-06"), 500)
        self.assertAlmostEqual(book.avg_cost("sh600000"), 10.5)

        with self.assertRaises(ValueError):
            book.sell_fifo("sh600000", 600, 12.0, "2026-01-06")

        fill = book.sell_fifo("sh600000", 300, 12.0, "2026-01-06")
        self.assertEqual(fill.shares_sold, 300)
        self.assertAlmostEqual(fill.cost_basis, 3000.0)
        self.assertAlmostEqual(fill.realized_pnl, 600.0)
        self.assertEqual(book.sellable_shares("sh600000", "2026-01-06"), 200)
        self.assertEqual(book.total_shares("sh600000"), 700)

        self.assertEqual(book.sellable_shares("sh600000", "2026-01-07"), 700)
        fill2 = book.sell_fifo("sh600000", 700, 12.0, "2026-01-07")
        self.assertEqual(fill2.lots_consumed, 2)
        self.assertAlmostEqual(fill2.cost_basis, 200 * 10.0 + 500 * 11.0)
        self.assertEqual(book.total_shares("sh600000"), 0)
        self.assertEqual(book.codes(), [])

    def test_roundtrip_serialization(self) -> None:
        book = LotBook(t_plus=1)
        book.add_lot("sz000001", 400, 15.5, "2026-01-08", tag="init")
        restored = LotBook.from_dict(book.to_dict())
        self.assertEqual(restored.total_shares("sz000001"), 400)
        self.assertAlmostEqual(restored.avg_cost("sz000001"), 15.5)

    def test_two_stage_entry_confirm_and_expire(self) -> None:
        e1 = TwoStageEntry(code="sz000001", target_budget=20000.0, stage1_ratio=0.5, max_confirm_bars=3)
        self.assertAlmostEqual(e1.stage1_budget, 10000.0)
        self.assertAlmostEqual(e1.stage2_budget, 10000.0)
        self.assertEqual(e1.step_bar(False), "noop")
        e1.mark_stage1_filled()
        self.assertEqual(e1.step_bar(False), "wait")
        self.assertEqual(e1.step_bar(True), "add_stage2")
        self.assertFalse(e1.is_pending_stage2)

        e2 = TwoStageEntry(code="sz000002", target_budget=10000.0, max_confirm_bars=2)
        e2.mark_stage1_filled()
        self.assertEqual(e2.step_bar(False), "wait")
        self.assertEqual(e2.step_bar(False), "expired")
        self.assertTrue(e2.cancelled)
        restored = TwoStageEntry.from_dict(e2.to_dict())
        self.assertEqual(restored.bars_elapsed, 2)
        self.assertTrue(restored.cancelled)


if __name__ == "__main__":
    unittest.main()
