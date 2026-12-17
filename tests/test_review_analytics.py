"""core/review_analytics.py 单元测试（持仓周期、四态标记与双模式盈亏热力图）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.ledger import ACCOUNT_MAIN, Ledger
from core.matcher import MatchResult, OrderRequest
from core.review_analytics import (
    build_daily_pnl_heatmap,
    build_holding_spans,
    group_bar_marks,
    load_heatmap_from_db,
)


class TestReviewAnalytics(unittest.TestCase):
    def test_holding_spans_open_add_reduce_close_and_second_cycle(self) -> None:
        trades = [
            {"trade_date": "2026-11-02", "side": "BUY", "shares": 100, "price": 10.0, "amount": 1000.0, "fee": 5.0, "tax": 0.0, "reason": "open1"},
            {"trade_date": "2026-11-04", "side": "BUY", "shares": 100, "price": 12.0, "amount": 1200.0, "fee": 5.0, "tax": 0.0, "reason": "add1"},
            {"trade_date": "2026-11-06", "side": "SELL", "shares": 100, "price": 13.0, "amount": 1300.0, "fee": 5.0, "tax": 1.3, "reason": "reduce1"},
            {"trade_date": "2026-11-10", "side": "SELL", "shares": 100, "price": 14.0, "amount": 1400.0, "fee": 5.0, "tax": 1.4, "reason": "close1"},
            # 第二轮开仓仍持仓
            {"trade_date": "2026-11-15", "side": "BUY", "shares": 200, "price": 11.0, "amount": 2200.0, "fee": 5.0, "tax": 0.0, "reason": "open2"},
            # 非法脏流水应被忽略
            {"trade_date": "2026-11-16", "side": "BUY", "shares": 0, "price": 10.0},
            {"trade_date": "2026-11-16", "side": "BUY", "shares": 100, "price": float("nan")},
        ]
        annotated, spans = build_holding_spans(trades, latest_price=12.0, today_iso="2026-11-20")
        self.assertEqual([t["action"] for t in annotated], ["open", "add", "reduce", "close", "open"])
        self.assertEqual(len(spans), 2)

        # 最新周期在前（open）
        s2 = spans[0]
        self.assertEqual(s2["state"], "open")
        self.assertEqual(s2["open_date"], "2026-11-15")
        self.assertEqual(s2["hold_days"], 5)
        self.assertEqual(s2["rem_shares"], 200)
        self.assertAlmostEqual(s2["pnl"], 200 * 12.0 - 2205.0, places=2)

        # 第一轮周期（closed）
        s1 = spans[1]
        self.assertEqual(s1["state"], "closed")
        self.assertEqual(s1["buy_count"], 2)
        self.assertEqual(s1["sell_count"], 2)
        self.assertEqual(s1["peak_shares"], 200)
        self.assertEqual(s1["hold_days"], 8)
        expected_pnl = (1300.0 - 5.0 - 1.3 + 1400.0 - 5.0 - 1.4) - (1005.0 + 1205.0)
        self.assertAlmostEqual(s1["pnl"], expected_pnl, places=2)

    def test_group_bar_marks_merges_same_bar_and_preserves_open_priority(self) -> None:
        bars = [
            {"date": "2026-11-02", "dt": "2026-11-02"},
            {"date": "2026-11-03", "dt": "2026-11-03"},
            {"date": "2026-11-04", "dt": "2026-11-04"},
        ]
        trades = [
            {"trade_date": "2026-11-02", "ts": "2026-11-02 10:00:00", "side": "BUY", "action": "open", "shares": 100, "price": 10.0, "reason": "r1"},
            {"trade_date": "2026-11-02", "ts": "2026-11-02 14:30:00", "side": "BUY", "action": "add", "shares": 100, "price": 12.0, "reason": "r2"},
            {"trade_date": "2026-11-04", "ts": "2026-11-04 14:50:00", "side": "SELL", "action": "close", "shares": 200, "price": 13.0, "reason": "r3"},
        ]
        marks = group_bar_marks(trades, bars, period="daily")
        self.assertEqual(len(marks), 2)
        self.assertEqual(marks[0]["index"], 0)
        self.assertEqual(marks[0]["action"], "open")
        self.assertEqual(marks[0]["shares"], 200)
        self.assertEqual(marks[0]["avg_price"], 11.0)
        self.assertEqual(marks[0]["count"], 2)
        self.assertEqual(marks[1]["index"], 2)
        self.assertEqual(marks[1]["action"], "close")

    def test_daily_pnl_heatmap_dual_mode_and_db_loader(self) -> None:
        snaps = [
            {"trade_date": "2026-11-02", "equity": 100000.0, "day_return": 0.0},
            {"trade_date": "2026-11-03", "equity": 102000.0, "day_return": 0.02},
            {"trade_date": "2026-11-04", "equity": 101000.0, "day_return": -0.0098},
        ]
        trades = [
            {"trade_date": "2026-11-03", "side": "SELL", "realized_pnl": 500.0},
            {"trade_date": "2026-11-03", "side": "SELL", "realized_pnl": 300.0},
            {"trade_date": "2026-11-04", "side": "SELL", "realized_pnl": -200.0},
            {"trade_date": "2026-11-04", "side": "BUY", "realized_pnl": 0.0},
        ]
        hm = build_daily_pnl_heatmap(snaps, trades, since="2026-11-03")
        self.assertEqual(len(hm["equity"]["days"]), 2)
        self.assertEqual(hm["equity"]["days"][0]["pnl"], 2000.0)
        self.assertEqual(hm["equity"]["summary"]["win_day_rate_pct"], 50.0)
        self.assertEqual(hm["equity"]["summary"]["max_win_day"]["date"], "2026-11-03")
        self.assertEqual(hm["equity"]["summary"]["max_loss_day"]["date"], "2026-11-04")

        self.assertEqual(len(hm["realized"]["days"]), 2)
        self.assertEqual(hm["realized"]["days"][0]["pnl"], 800.0)
        self.assertEqual(hm["realized"]["days"][0]["sell_count"], 2)
        self.assertEqual(hm["realized"]["days"][1]["pnl"], -200.0)

        # 验证只读 DB 加载路径
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "paper.db"
            ledger = Ledger(db_path=db, initial_cash=100000.0)
            m_buy = MatchResult(True, "ok", "600000", "示例", "BUY", "stock", True, 10.0, 100, 1000.0, 5.0, 0.0, 0.0)
            ledger.apply_trade(ACCOUNT_MAIN, m_buy, OrderRequest("600000", "BUY", 100), "2026-11-03")
            m_sell = MatchResult(True, "ok", "600000", "示例", "SELL", "stock", True, 12.0, 100, 1200.0, 5.0, 1.2, 0.0)
            ledger.apply_trade(ACCOUNT_MAIN, m_sell, OrderRequest("600000", "SELL", 100), "2026-11-03")
            ledger.record_daily_snapshot("2026-11-03", ACCOUNT_MAIN)

            db_hm = load_heatmap_from_db(db)
            self.assertEqual(len(db_hm["equity"]["days"]), 1)
            self.assertEqual(len(db_hm["realized"]["days"]), 1)
            self.assertGreater(db_hm["realized"]["days"][0]["pnl"], 0.0)


if __name__ == "__main__":
    unittest.main()
