#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""data.resilience + fetch_quotes 快切回归（Batch 2B）。

零真网络：所有取数函数都被 mock，只验证「失败分类 → 冷却 → 快切 → 不重复撞墙」这条链。
"""

from __future__ import annotations

import threading
import unittest
from dataclasses import FrozenInstanceError
from unittest import mock

from data import quote as q
from data.resilience import (
    ChainBudget,
    FailClosedGate,
    SourceCircuit,
    SourceRateLimited,
    TokenBucket,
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


class TestTokenBucket(unittest.TestCase):
    """S2：令牌桶——注入 clock / sleep，零真实等待。"""

    def setUp(self):
        self.clk = _FakeClock(1000.0)
        self.sleeps: list[float] = []

        def _sleep(sec: float) -> None:
            self.sleeps.append(sec)
            self.clk.advance(sec)       # 假睡：直接把注入时钟推进

        self.sleep = _sleep

    def _bucket(self, qps: float = 1.0, burst: float | None = 1.0) -> TokenBucket:
        return TokenBucket(qps=qps, burst=burst, clock=self.clk, sleep=self.sleep)

    def test_burst_drains_then_refills_at_qps(self):
        b = self._bucket(qps=2.0, burst=2.0)
        self.assertTrue(b.try_acquire())
        self.assertTrue(b.try_acquire())
        self.assertFalse(b.try_acquire(), "突发耗尽后不该还能取")
        self.clk.advance(0.5)
        self.assertTrue(b.try_acquire(), "2 qps × 0.5s 应补 1 个令牌")
        self.assertFalse(b.try_acquire())
        self.clk.advance(1.0)
        self.assertTrue(b.try_acquire())
        self.assertTrue(b.try_acquire(), "补充不会超过 burst 上限")

    def test_default_burst_allows_single_token(self):
        # qps<1 时默认容量仍至少 1，否则单次 acquire 永远拿不到
        b = self._bucket(qps=0.5, burst=None)
        self.assertTrue(b.try_acquire())
        self.assertFalse(b.try_acquire())

    def test_non_blocking_failure_does_not_sleep(self):
        b = self._bucket(qps=1.0, burst=1.0)
        self.assertTrue(b.try_acquire())
        self.assertFalse(b.acquire(blocking=False))
        self.assertFalse(b.try_acquire())
        self.assertEqual(self.sleeps, [])

    def test_blocking_sleeps_exactly_deficit_over_qps(self):
        b = self._bucket(qps=2.0, burst=1.0)
        self.assertTrue(b.try_acquire())
        self.assertTrue(b.acquire())
        self.assertEqual(self.sleeps, [0.5])

    def test_blocking_multi_token_request(self):
        b = self._bucket(qps=4.0, burst=2.0)
        self.assertTrue(b.acquire(tokens=2.0))
        self.assertTrue(b.acquire(tokens=2.0))
        self.assertAlmostEqual(self.sleeps[0], 0.5)

    def test_invalid_parameters(self):
        for qps in (0, -1.0):
            with self.assertRaises(ValueError):
                TokenBucket(qps=qps, clock=self.clk, sleep=self.sleep)
        with self.assertRaises(ValueError):
            self._bucket(qps=1.0, burst=0)
        b = self._bucket()
        with self.assertRaises(ValueError):
            b.acquire(tokens=0)
        with self.assertRaises(ValueError):
            b.acquire(tokens=10.0)     # 超过容量，永远等不到

    def test_clock_going_backwards_does_not_mint_tokens(self):
        b = self._bucket(qps=1.0, burst=1.0)
        self.assertTrue(b.try_acquire())
        self.clk.advance(-10.0)
        self.assertFalse(b.try_acquire())

    def test_thread_safe_burst_limit(self):
        """16 线程同时抢 5 个令牌：只能成功 5 次，绝不超发。"""
        b = TokenBucket(qps=1.0, burst=5, clock=lambda: 1000.0, sleep=lambda _: None)
        barrier = threading.Barrier(16)
        results: list[bool] = []
        results_lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            got = b.try_acquire()
            with results_lock:
                results.append(got)

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 16)
        self.assertEqual(sum(results), 5)


class TestFailClosedGate(unittest.TestCase):
    """S2：Fail-Closed 熔断——按一轮批量取数的成败比保守判定。"""

    def test_failure_rate_equal_to_threshold_trips(self):
        d = FailClosedGate(fail_ratio=0.5).evaluate(1, 1)
        self.assertTrue(d.tripped)
        self.assertAlmostEqual(d.failure_rate, 0.5)
        self.assertEqual(d.reason, "failure_rate")

    def test_below_threshold_does_not_trip(self):
        d = FailClosedGate().evaluate(2, 1)
        self.assertFalse(d.tripped)
        self.assertAlmostEqual(d.failure_rate, 1 / 3)
        self.assertEqual(d.reason, "ok")

    def test_above_threshold_trips(self):
        d = FailClosedGate().evaluate(1, 3)
        self.assertTrue(d.tripped)
        self.assertAlmostEqual(d.failure_rate, 0.75)

    def test_all_failed_trips(self):
        d = FailClosedGate().evaluate(0, 3)
        self.assertTrue(d.tripped)
        self.assertEqual(d.failure_rate, 1.0)

    def test_zero_samples_trips_conservatively(self):
        d = FailClosedGate().evaluate(0, 0)
        self.assertTrue(d.tripped, "零行情不可做决策")
        self.assertEqual(d.failure_rate, 1.0)
        self.assertEqual(d.reason, "no_samples")

    def test_min_samples_guard_but_zero_samples_still_trips(self):
        g = FailClosedGate(min_samples=4)
        d = g.evaluate(1, 1)
        self.assertFalse(d.tripped, "样本不足时不下结论")
        self.assertEqual(d.reason, "insufficient_samples")
        self.assertTrue(g.evaluate(0, 0).tripped)

    def test_disabled_never_trips(self):
        g = FailClosedGate(enabled=False)
        for ok, failed in ((0, 0), (0, 5), (1, 1)):
            d = g.evaluate(ok, failed)
            self.assertFalse(d.tripped)
            self.assertEqual(d.reason, "disabled")

    def test_decision_is_immutable(self):
        d = FailClosedGate().evaluate(1, 1)
        with self.assertRaises(FrozenInstanceError):
            d.tripped = False

    def test_invalid_parameters(self):
        for ratio in (0, -0.1, 1.1):
            with self.assertRaises(ValueError):
                FailClosedGate(fail_ratio=ratio)
        with self.assertRaises(ValueError):
            FailClosedGate(min_samples=-1)
        g = FailClosedGate()
        with self.assertRaises(ValueError):
            g.evaluate(-1, 0)
        with self.assertRaises(ValueError):
            g.evaluate(1, -1)


if __name__ == "__main__":
    unittest.main()
