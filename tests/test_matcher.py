"""Unit tests for asset-aware matcher and dual ledger."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.ledger import ACCOUNT_MAIN, Ledger

# 双账本测试用：主账本 + 一个额外建账的辅账本（引擎运行时由配置决定，不在 core 里写死）
ACCOUNT_A = ACCOUNT_MAIN
ACCOUNT_B = "aux"
from core.matcher import AccountState, OrderRequest, PositionState, classify_asset, match_order
from data.quote import Quote


def make_quote(
    code: str = "600519",
    name: str = "贵州茅台",
    price: float = 100.0,
    last_close: float = 100.0,
    bid1: float | None = None,
    ask1: float | None = None,
    bid_vol: int = 10000,
    ask_vol: int = 10000,
    premium_rate: float | None = None,
) -> Quote:
    bid1 = round(price - 0.02, 3) if bid1 is None else bid1
    ask1 = price if ask1 is None else ask1
    asset_type = "lof" if code.startswith(("16", "501")) else ("etf" if code.startswith(("51", "58", "159")) else "stock")
    t0 = code in {"518880", "501018", "511090"}
    return Quote(
        code=code,
        name=name,
        market=1,
        asset_type=asset_type,
        t_plus_0=t0,
        price=price,
        last_close=last_close,
        open=last_close,
        high=price,
        low=price,
        volume=1000,
        amount=10000000,
        bids=[bid1, bid1 - 0.01, bid1 - 0.02, bid1 - 0.03, bid1 - 0.04],
        asks=[ask1, ask1 + 0.01, ask1 + 0.02, ask1 + 0.03, ask1 + 0.04],
        bid_vols=[bid_vol] * 5,
        ask_vols=[ask_vol] * 5,
        premium_rate=premium_rate,
    )


class TestMatcherAndLedger(unittest.TestCase):
    def test_stock_missing_name_rejected(self) -> None:
        acc = AccountState("swing_only", cash=200_000.0)
        q = make_quote(code="000001", name="", price=10.0, last_close=10.0, bid1=9.99, ask1=10.0)
        res = match_order(OrderRequest("000001", "BUY", 1000), q, acc, "2026-11-26 14:00:00")
        self.assertFalse(res.ok)
        self.assertIn("名称缺失", res.reason)

    def test_st_limit_and_20cm_classification(self) -> None:
        self.assertEqual(classify_asset("000001", "*ST某某")[2], 0.05)
        self.assertEqual(classify_asset("300308", "中际旭创")[2], 0.20)
        self.assertEqual(classify_asset("588200", "科创芯片ETF"), ("etf", False, 0.20))
        self.assertEqual(classify_asset("518880", "黄金ETF"), ("etf", True, 0.10))

    def test_orderbook_pricing_and_fees(self) -> None:
        acc = AccountState("swing_only", cash=200_000.0)
        # Stock fee: max(amount * 0.00025, 5.0)
        q_stk = make_quote(code="600000", name="浦发银行", price=10.0, last_close=10.0, bid1=9.99, ask1=10.02)
        res_b = match_order(OrderRequest("600000", "BUY", 1000), q_stk, acc, "2026-11-26 14:10:00")
        self.assertTrue(res_b.ok)
        self.assertEqual(res_b.fill_price, 10.02)  # must use ask1
        self.assertEqual(res_b.fee, 5.0)  # 10020 * 0.00025 = 2.505 -> min 5.0

        # ETF fee: amount * 0.0001, no min 5, no stamp tax
        q_etf = make_quote(code="518880", name="黄金ETF", price=7.20, last_close=7.20, bid1=7.199, ask1=7.201)
        res_etf = match_order(OrderRequest("518880", "BUY", 1000), q_etf, acc, "2026-11-26 14:10:00")
        self.assertTrue(res_etf.ok)
        self.assertEqual(res_etf.fill_price, 7.201)
        self.assertEqual(res_etf.fee, 0.72)
        self.assertEqual(res_etf.tax, 0.0)

    def test_liquidity_50_percent_cap(self) -> None:
        acc = AccountState("swing_only", cash=200_000.0)
        q = make_quote(code="600000", name="浦发银行", price=10.0, last_close=10.0, ask_vol=200)
        # Total ask depth = 200 * 5 = 1000 shares -> 50% cap = 500 shares
        res_fail = match_order(OrderRequest("600000", "BUY", 600), q, acc, "2026-11-26 14:10:00")
        self.assertFalse(res_fail.ok)
        self.assertIn("50%", res_fail.reason)
        res_ok = match_order(OrderRequest("600000", "BUY", 500), q, acc, "2026-11-26 14:10:00")
        self.assertTrue(res_ok.ok)

    def test_lof_premium_gate(self) -> None:
        acc = AccountState("swing_only", cash=200_000.0)
        q_none = make_quote(code="501018", name="南方原油LOF", price=1.92, last_close=1.90, bid1=1.919, ask1=1.92, premium_rate=None)
        self.assertFalse(match_order(OrderRequest("501018", "BUY", 1000), q_none, acc, "2026-11-26 14:00:00").ok)

        q_high = make_quote(code="501018", name="南方原油LOF", price=1.92, last_close=1.90, bid1=1.919, ask1=1.92, premium_rate=0.045)
        self.assertFalse(match_order(OrderRequest("501018", "BUY", 1000), q_high, acc, "2026-11-26 14:00:00").ok)

        q_ok = make_quote(code="501018", name="南方原油LOF", price=1.92, last_close=1.90, bid1=1.919, ask1=1.92, premium_rate=0.015)
        self.assertTrue(match_order(OrderRequest("501018", "BUY", 1000), q_ok, acc, "2026-11-26 14:00:00").ok)

    def test_t_plus_1_vs_t_plus_0_and_cash_floor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "test.db", accounts=[(ACCOUNT_B, "辅账本")])
            acc = ledger.load_account_state(ACCOUNT_A)
            # Buy T+1 stock
            q_stk = make_quote(code="600000", name="浦发银行", price=10.0, last_close=10.0, bid1=9.99, ask1=10.0)
            ord_b = OrderRequest("600000", "BUY", 2000, "core_swing", "test")
            m_b = match_order(ord_b, q_stk, acc, "2026-11-26 14:00:00")
            self.assertTrue(m_b.ok)
            ledger.apply_trade(ACCOUNT_A, m_b, ord_b, "2026-11-26")

            # Same-day sell must fail for T+1
            acc2 = ledger.load_account_state(ACCOUNT_A)
            self.assertEqual(acc2.positions["600000"].sellable_shares, 0)
            m_s_fail = match_order(OrderRequest("600000", "SELL", 1000), q_stk, acc2, "2026-11-26 14:30:00")
            self.assertFalse(m_s_fail.ok)
            self.assertIn("T+1", m_s_fail.reason)

            # After rollover, sell succeeds and incurs stamp tax
            ledger.rollover_t1("2026-11-27")
            acc3 = ledger.load_account_state(ACCOUNT_A)
            q_up = make_quote(code="600000", name="浦发银行", price=11.0, last_close=10.0, bid1=10.98, ask1=11.0)
            ord_s = OrderRequest("600000", "SELL", 2000, "core_swing", "take_profit")
            m_s_ok = match_order(ord_s, q_up, acc3, "2026-11-27 10:00:00")
            self.assertTrue(m_s_ok.ok)
            self.assertGreater(m_s_ok.tax, 0.0)
            pnl = ledger.apply_trade(ACCOUNT_A, m_s_ok, ord_s, "2026-11-27")
            self.assertGreater(pnl, 1900.0)
            self.assertGreater(ledger.calc_profit_cushion(ACCOUNT_A, "2026-11-27"), 1900.0)

            # T+0 ETF allows same-day buy & sell in Account B while Account A stays untouched
            acc_b = ledger.load_account_state(ACCOUNT_B)
            q_gold = make_quote(code="518880", name="黄金ETF", price=7.20, last_close=7.20, bid1=7.198, ask1=7.20)
            m_gb = match_order(OrderRequest("518880", "BUY", 2000, "t_trade"), q_gold, acc_b, "2026-11-26 09:50:00")
            self.assertTrue(m_gb.ok)
            ledger.apply_trade(ACCOUNT_B, m_gb, OrderRequest("518880", "BUY", 2000, "t_trade"), "2026-11-26")
            acc_b2 = ledger.load_account_state(ACCOUNT_B)
            m_gs = match_order(OrderRequest("518880", "SELL", 2000, "t_trade"), q_gold, acc_b2, "2026-11-26 14:15:00")
            self.assertTrue(m_gs.ok)

    def test_single_weight_and_cash_floor_and_non_trading(self) -> None:
        acc = AccountState("swing_only", cash=200_000.0, regime="OFFENSE", regime_cap=0.90)
        q = make_quote(code="600000", name="浦发银行", price=10.0, last_close=10.0, bid1=9.99, ask1=10.0, ask_vol=100000)
        # Non-trading time rejected
        self.assertFalse(match_order(OrderRequest("600000", "BUY", 1000), q, acc, "2026-11-26 12:00:00").ok)
        # > 30% single weight (60,000 yuan = 6000 shares; 7000 shares = 70,000 > 30%)
        res_w = match_order(OrderRequest("600000", "BUY", 7000), q, acc, "2026-11-26 14:00:00")
        self.assertFalse(res_w.ok)
        self.assertIn("30%", res_w.reason)


if __name__ == "__main__":
    unittest.main()
