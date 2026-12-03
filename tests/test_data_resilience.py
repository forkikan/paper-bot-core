#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""data.resilience + fetch_quotes 快切回归（Batch 2B）。

零真网络：所有取数函数都被 mock，只验证「失败分类 → 冷却 → 快切 → 不重复撞墙」这条链。
"""

from __future__ import annotations

import unittest
from unittest import mock

from data import quote as q
from data.resilience import (
    ChainBudget,
    SourceCircuit,
    SourceRateLimited,
    is_rate_limited,
)


class _FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class TestIsRateLimited(unittest.TestCase):
    def test_status_codes(self):
        for code in (403, 429, 456, 503):
            self.assertTrue(is_rate_limited(status_code=code), code)
        for code in (200, 404, 500):
            self.assertFalse(is_rate_limited(status_code=code), code)

    def test_body_markers(self):
        self.assertTrue(is_rate_limited(body="<html><!DOCTYPE html>..."))
        self.assertTrue(is_rate_limited(body='{"code":-400016,"msg":"频繁"}'))
        self.assertTrue(is_rate_limited(body="<script>window.btoa(x)</script>"))
        self.assertTrue(is_rate_limited(body="Too Many Requests"))

    def test_plain_failure_is_not_rate_limited(self):
        self.assertFalse(is_rate_limited(body='{"data":[]}'))
        self.assertFalse(is_rate_limited(exc=TimeoutError("timed out")))

    def test_exc_carrying_code(self):
        class _HTTPErr(Exception):
            code = 429
        self.assertTrue(is_rate_limited(exc=_HTTPErr("nope")))

    def test_source_rate_limited_exc(self):
        self.assertTrue(is_rate_limited(exc=SourceRateLimited("tencent")))


class TestSourceCircuit(unittest.TestCase):
    def setUp(self):
        self.clk = _FakeClock()
        self.c = SourceCircuit(short=5.0, limited=20.0, clock=self.clk)

    def test_short_cooldown_on_timeout(self):
        self.assertEqual(self.c.note_failure("tdx"), 5.0)
        self.assertTrue(self.c.cooling("tdx"))
        self.clk.advance(4.9)
        self.assertTrue(self.c.cooling("tdx"))
        self.clk.advance(0.2)
        self.assertFalse(self.c.cooling("tdx"))

    def test_rate_limit_cooldown_is_longer(self):
        self.assertEqual(self.c.note_failure("tencent", rate_limited=True), 20.0)
        self.clk.advance(6.0)
        self.assertTrue(self.c.cooling("tencent"), "限流冷却应长于普通超时")

    def test_success_clears(self):
        self.c.note_failure("sina", rate_limited=True)
        self.assertTrue(self.c.cooling("sina"))
        self.c.note_success("sina")
        self.assertFalse(self.c.cooling("sina"))
        self.assertEqual(self.c.snapshot(), {})

    def test_order_prefers_healthy_sources(self):
        self.c.note_failure("tdx")                    # 冷却 5s
        self.clk.advance(1.0)
        self.c.note_failure("tencent", rate_limited=True)   # 冷却 20s
        self.assertEqual(self.c.order(["tdx", "tencent", "sina"]),
                         ["sina", "tdx", "tencent"])

    def test_all_cooling_still_yields_earliest(self):
        """全源冷却必须兜底放行最早到期的那个——宁可撞一次墙，不能全盲。"""
        self.c.note_failure("tdx", rate_limited=True)     # 20s
        self.clk.advance(1.0)
        self.c.note_failure("tencent")                    # 5s
        self.clk.advance(1.0)
        self.c.note_failure("sina")                       # 5s
        ordered = self.c.order(["tdx", "tencent", "sina"])
        self.assertEqual(len(ordered), 3)
        self.assertIn(self.c.pick(["tdx", "tencent", "sina"]), ("tencent", "sina"))

    def test_snapshot_only_lists_cooling(self):
        self.c.note_failure("tdx")
        snap = self.c.snapshot()
        self.assertIn("tdx", snap)
        self.assertNotIn("sina", snap)


class TestChainBudget(unittest.TestCase):
    def setUp(self):
        self.clk = _FakeClock()
        self.b = ChainBudget(10.0, clock=self.clk)

    def test_remaining_decreases(self):
        self.assertAlmostEqual(self.b.remaining(), 10.0)
        self.clk.advance(3.0)
        self.assertAlmostEqual(self.b.remaining(), 7.0)
        self.assertAlmostEqual(self.b.elapsed(), 3.0)

    def test_slice_takes_min_of_cap_and_remaining(self):
        self.assertAlmostEqual(self.b.slice(6.0), 6.0)
        self.clk.advance(5.0)                 # 剩 5s
        self.assertAlmostEqual(self.b.slice(6.0), 5.0)
        self.assertAlmostEqual(self.b.slice(2.0), 2.0)

    def test_exhaustion_stops_further_hops(self):
        self.clk.advance(10.5)
        self.assertTrue(self.b.exhausted())
        self.assertEqual(self.b.slice(6.0), 0.0)
        self.assertEqual(self.b.remaining(), 0.0)

    def test_floor_guard(self):
        self.clk.advance(9.5)                 # 剩 0.5s
        self.assertEqual(self.b.slice(6.0, floor=1.0), 0.0, "不足最小可用时长就别试了")
        self.assertAlmostEqual(self.b.slice(6.0, floor=0.2), 0.5)


class TestFetchQuotesFailover(unittest.TestCase):
    """TDX 挂 → 腾讯限流 → 新浪成功；且第二轮不再重复撞腾讯。"""

    SINA_MAP = {
        "600519": {
            "name": "贵州茅台", "price": 1500.0, "last_close": 1490.0, "open": 1495.0,
            "high": 1510.0, "low": 1488.0, "volume": 100.0, "amount": 1.5e8,
            "bids": [1499.9] * 5, "asks": [1500.1] * 5,
            "bid_vols": [100] * 5, "ask_vols": [100] * 5,
        }
    }

    def setUp(self):
        q._CIRCUIT.clear()

    def tearDown(self):
        q._CIRCUIT.clear()

    def test_failover_and_no_repeat_collision(self):
        tx_calls: list[int] = []

        def _tx(pairs, timeout=6.0):
            tx_calls.append(len(pairs))
            raise SourceRateLimited("tencent", "-400016")

        with mock.patch.object(q, "_load_symbol_names", return_value={}), \
             mock.patch.object(q, "_fetch_tencent_raw", side_effect=_tx), \
             mock.patch.object(q, "_fetch_sina_raw", return_value=self.SINA_MAP) as sina:
            res = q.fetch_quotes(["600519"], use_tdx=False, fetch_iopv=False)

        self.assertIn("600519", res)
        self.assertEqual(res["600519"].source, "sina")
        self.assertEqual(len(tx_calls), 1)
        self.assertEqual(sina.call_count, 1)
        self.assertTrue(q._CIRCUIT.cooling("tencent"), "限流后应记冷却")

        # 第二轮：腾讯仍在冷却 → 一次都不该再撞
        tx_calls.clear()
        with mock.patch.object(q, "_load_symbol_names", return_value={}), \
             mock.patch.object(q, "_fetch_tencent_raw", side_effect=_tx), \
             mock.patch.object(q, "_fetch_sina_raw", return_value=self.SINA_MAP):
            res2 = q.fetch_quotes(["600519"], use_tdx=False, fetch_iopv=False)
        self.assertEqual(tx_calls, [], "冷却中的源不该被重复撞墙")
        self.assertIn("600519", res2)

    def test_tdx_timeout_records_short_cooldown(self):
        class _Boom:
            def __init__(self, *a, **k):
                raise q.TdxConnectionError("connect refused")
        with mock.patch.object(q, "_load_symbol_names", return_value={}), \
             mock.patch.object(q, "TdxClient", _Boom), \
             mock.patch.object(q, "_fetch_tencent_raw", return_value={}), \
             mock.patch.object(q, "_fetch_sina_raw", return_value=self.SINA_MAP):
            q.fetch_quotes(["600519"], use_tdx=True, fetch_iopv=False)
        self.assertTrue(q._CIRCUIT.cooling("tdx"))
        self.assertLessEqual(q._CIRCUIT.remaining("tdx"), 5.0)
        self.assertFalse(q._CIRCUIT.cooling("tencent"), "腾讯成功不该被记冷却")

    def test_success_clears_circuit(self):
        q._CIRCUIT.note_failure("sina")
        self.assertTrue(q._CIRCUIT.cooling("sina"))
        with mock.patch.object(q, "_load_symbol_names", return_value={}), \
             mock.patch.object(q, "_fetch_tencent_raw", return_value={}), \
             mock.patch.object(q, "_fetch_sina_raw", return_value=self.SINA_MAP):
            q.fetch_quotes(["600519"], use_tdx=False, fetch_iopv=False)
        self.assertFalse(q._CIRCUIT.cooling("sina"))

    def test_chain_deadline_zero_means_no_budget(self):
        """chain_deadline<=0 完全退回旧行为（逐跳用满单源 timeout）。"""
        with mock.patch.object(q, "_load_symbol_names", return_value={}), \
             mock.patch.object(q, "_fetch_tencent_raw", return_value={}) as tx, \
             mock.patch.object(q, "_fetch_sina_raw", return_value=self.SINA_MAP):
            q.fetch_quotes(["600519"], use_tdx=False, fetch_iopv=False, chain_deadline=0)
        # 腾讯那次应拿到满额 6.0s，而不是被预算削减
        self.assertEqual(tx.call_args.kwargs.get("timeout"), 6.0)

    def test_budget_shrinks_hop_timeout(self):
        """预算 1s 时，腾讯那一跳的 timeout 必须 <= 1s。"""
        with mock.patch.object(q, "_load_symbol_names", return_value={}), \
             mock.patch.object(q, "_fetch_tencent_raw", return_value={}) as tx, \
             mock.patch.object(q, "_fetch_sina_raw", return_value=self.SINA_MAP):
            q.fetch_quotes(["600519"], use_tdx=False, fetch_iopv=False, chain_deadline=1.0)
        self.assertLessEqual(tx.call_args.kwargs.get("timeout"), 1.0)

    def test_challenge_body_raises_rate_limited(self):
        """腾讯挑战页返回 200 也要被判成限流，而不是静默解析成空。"""
        body = '<!DOCTYPE html><html><script>window.btoa("x")</script></html>'

        class _Resp:
            def __init__(self, text):
                self._t = text.encode("gbk")

            def read(self):
                return self._t

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch.object(q.urllib.request, "urlopen", return_value=_Resp(body)):
            with self.assertRaises(SourceRateLimited):
                q._fetch_tencent_raw([(1, "600519")], timeout=2.0)


if __name__ == "__main__":
    unittest.main()
