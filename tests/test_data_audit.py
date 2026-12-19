"""Unit tests for DataAudit and fetch_quotes_with_audit (offline, deterministic)."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from data import quote as quote_mod
from data.resilience import DataAudit, FailClosedGate


class TestDataAudit(unittest.TestCase):
    def test_healthy_primary_batch(self) -> None:
        gate = FailClosedGate(fail_ratio=0.5, min_samples=1)
        audit = DataAudit.from_batch(
            trade_date="2026-12-10",
            primary_source="tdx",
            actual_sources=["tdx", "tdx"],
            expected=10,
            ok=10,
            gate=gate,
            elapsed_ms=42.34,
        )
        self.assertTrue(audit.healthy)
        self.assertFalse(audit.degraded)
        self.assertEqual(audit.failed, 0)
        self.assertAlmostEqual(audit.coverage_ratio, 1.0)
        self.assertEqual(audit.actual_sources, ("tdx",))
        badge = audit.badge()
        self.assertIn("2026-12-10", badge)
        self.assertIn("tdx", badge)
        self.assertIn("100.0% (10/10)", badge)
        self.assertIn("| OK]", badge)
        d = audit.to_dict()
        self.assertTrue(d["healthy"])
        self.assertEqual(d["elapsed_ms"], 42.3)
        self.assertFalse(d["fail_closed"]["tripped"])

    def test_degraded_fallback_and_partial_missing(self) -> None:
        gate = FailClosedGate(fail_ratio=0.5, min_samples=2)
        audit = DataAudit.from_batch(
            trade_date="2026-12-10",
            primary_source="tdx",
            actual_sources=["tencent"],
            expected=10,
            ok=8,
            degrade_reason="fallback_from_tdx",
            gate=gate,
        )
        self.assertTrue(audit.healthy)
        self.assertTrue(audit.degraded)
        self.assertEqual(audit.failed, 2)
        self.assertAlmostEqual(audit.coverage_ratio, 0.8)
        badge = audit.badge()
        self.assertIn("tdx→tencent(降级)", badge)
        self.assertIn("80.0% (8/10)", badge)
        self.assertIn("| DEGRADED]", badge)

    def test_fail_closed_tripped(self) -> None:
        gate = FailClosedGate(fail_ratio=0.5, min_samples=2)
        audit = DataAudit.from_batch(
            trade_date="2026-12-10",
            primary_source="tdx",
            actual_sources=["sina"],
            expected=10,
            ok=4,
            gate=gate,
        )
        self.assertFalse(audit.healthy)
        self.assertTrue(audit.fail_closed.tripped)
        self.assertIn("FAIL-CLOSED(failure_rate)", audit.badge())

    def test_empty_batch_marks_unhealthy(self) -> None:
        audit = DataAudit.from_batch(
            trade_date="2026-12-10",
            primary_source="tdx",
            actual_sources=[],
            expected=5,
            ok=0,
        )
        self.assertFalse(audit.healthy)
        self.assertTrue(audit.degraded)
        self.assertEqual(audit.coverage_ratio, 0.0)
        self.assertIn("tdx(无数据)", audit.badge())
        self.assertIn("| EMPTY]", audit.badge())

    def test_fetch_quotes_with_audit_uses_mocked_fetch_quotes(self) -> None:
        fake_q = quote_mod.Quote(
            code="600519",
            name="贵州茅台",
            market=1,
            asset_type="stock",
            t_plus_0=False,
            price=1500.0,
            last_close=1480.0,
            open=1485.0,
            high=1510.0,
            low=1480.0,
            volume=1000.0,
            amount=1.5e8,
            source="tencent",
        )
        with patch.object(quote_mod, "fetch_quotes", return_value={"600519": fake_q}):
            quotes, audit = quote_mod.fetch_quotes_with_audit(
                ["600519", "000001"],
                use_tdx=True,
                trade_date="2026-12-10",
                gate=FailClosedGate(fail_ratio=0.6, min_samples=2),
            )
        self.assertEqual(list(quotes.keys()), ["600519"])
        self.assertEqual(audit.expected, 2)
        self.assertEqual(audit.ok, 1)
        self.assertEqual(audit.failed, 1)
        self.assertTrue(audit.degraded)
        self.assertEqual(audit.degrade_reason, "fallback_from_tdx")
        self.assertTrue(audit.healthy)

    def test_quote_timestamp_parsing_and_staleness(self) -> None:
        from datetime import datetime, timedelta, timezone

        cn_tz = timezone(timedelta(hours=8))
        self.assertEqual(
            quote_mod._parse_tencent_ts("20261218101530"),
            "2026-12-18T10:15:30+08:00",
        )
        self.assertEqual(quote_mod._parse_tencent_ts("bad"), "")
        self.assertEqual(
            quote_mod._parse_sina_ts("2026-12-18", "10:15:30"),
            "2026-12-18T10:15:30+08:00",
        )
        self.assertEqual(quote_mod._parse_sina_ts("", "10:15:30"), "")

        now_trading = datetime(2026, 12, 18, 10, 20, 0, tzinfo=cn_tz)
        self.assertFalse(
            quote_mod.is_quote_stale("2026-12-18T10:18:00+08:00", volume=100, now=now_trading)
        )
        self.assertTrue(
            quote_mod.is_quote_stale("2026-12-18T10:10:00+08:00", volume=100, now=now_trading)
        )
        self.assertFalse(
            quote_mod.is_quote_stale("2026-12-18T09:25:00+08:00", volume=0, now=now_trading)
        )
        self.assertFalse(quote_mod.is_quote_stale("", volume=100, now=now_trading))
        now_lunch = datetime(2026, 12, 18, 12, 0, 0, tzinfo=cn_tz)
        self.assertFalse(
            quote_mod.is_quote_stale("2026-12-18T11:29:00+08:00", volume=100, now=now_lunch)
        )
        now_sat = datetime(2026, 12, 19, 10, 20, 0, tzinfo=cn_tz)
        self.assertFalse(
            quote_mod.is_quote_stale("2026-12-18T15:00:00+08:00", volume=100, now=now_sat)
        )

    def test_data_audit_stale_count_and_badge(self) -> None:
        audit = DataAudit.from_batch(
            trade_date="2026-12-18",
            primary_source="tdx",
            actual_sources=["tdx"],
            expected=4,
            ok=4,
            degrade_reason="stale_quotes_2",
            stale_count=2,
        )
        self.assertTrue(audit.degraded)
        self.assertEqual(audit.stale_count, 2)
        self.assertEqual(audit.to_dict()["stale_count"], 2)
        self.assertIn("| 过期 2]", audit.badge())

        fake_q = quote_mod.Quote(
            code="600519",
            name="贵州茅台",
            market=1,
            asset_type="stock",
            t_plus_0=False,
            price=1500.0,
            last_close=1480.0,
            open=1485.0,
            high=1510.0,
            low=1480.0,
            volume=1000.0,
            amount=1.5e8,
            quote_ts="2026-12-18T10:00:00+08:00",
            stale=True,
            source="tdx",
        )
        with patch.object(quote_mod, "fetch_quotes", return_value={"600519": fake_q}):
            _, res_audit = quote_mod.fetch_quotes_with_audit(
                ["600519"], use_tdx=True, trade_date="2026-12-18"
            )
        self.assertEqual(res_audit.stale_count, 1)
        self.assertTrue(res_audit.degraded)
        self.assertEqual(res_audit.degrade_reason, "stale_quotes_1")
        self.assertIn("| 过期 1]", res_audit.badge())


if __name__ == "__main__":
    unittest.main()
