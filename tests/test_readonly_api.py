"""Unit tests for ops.readonly_api (snapshot CLI + pure-function GET-only router)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from core.ledger import Ledger
from core.matcher import MatchResult, OrderRequest
from data.resilience import DataAudit
from ops import readonly_api


def _seed_ledger(db_path: Path) -> None:
    ledger = Ledger(db_path, initial_cash=100_000.0)
    match = MatchResult(
        ok=True,
        reason="ok",
        code="600519",
        name="贵州茅台",
        side="BUY",
        asset_type="stock",
        t_plus_0=False,
        shares=100,
        fill_price=100.0,
        amount=10_000.0,
        fee=5.0,
        tax=0.0,
        slippage_bps=0.0,
    )
    order = OrderRequest(
        code="600519",
        side="BUY",
        shares=100,
        strategy_tag="demo",
        rule_reason="demo_buy",
    )
    ledger.apply_trade("main", match, order, trade_date="2026-12-09")
    ledger.record_daily_snapshot("2026-12-09", "main")


class TestReadOnlyApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "paper.db"
        _seed_ledger(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_build_snapshot_and_once_cli(self) -> None:
        audit = DataAudit.from_batch(
            trade_date="2026-12-09",
            primary_source="tdx",
            actual_sources=["tdx"],
            expected=1,
            ok=1,
        )
        snap = readonly_api.build_snapshot(
            self.db_path,
            "main",
            include_health=False,
            include_reconcile=True,
            data_audit=audit,
        )
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["schema"], "paper-bot-core.readonly.v1")
        self.assertEqual(snap["account"]["positions_count"], 1)
        self.assertEqual(snap["account"]["positions"][0]["code"], "600519")
        self.assertTrue(snap["reconcile"]["ok"])
        self.assertEqual(snap["data_audit"]["primary_source"], "tdx")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = readonly_api.main(["--db", str(self.db_path), "--account", "main", "--once"])
        self.assertIn(rc, (0, 1))
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["account"]["account_id"], "main")
        self.assertTrue(parsed["reconcile"]["ok"])

    def test_non_loopback_rejected_by_default(self) -> None:
        self.assertTrue(readonly_api.is_loopback_host("localhost"))
        self.assertTrue(readonly_api.is_loopback_host("::1"))
        self.assertFalse(readonly_api.is_loopback_host("example.invalid"))
        with self.assertRaises(ValueError):
            readonly_api.create_server(self.db_path, host="example.invalid", port=0)

    def test_dispatch_routes_and_readonly_enforcement(self) -> None:
        for route in ("/", "/api/snapshot", "/api/positions", "/api/health", "/api/reconcile"):
            status, data = readonly_api.dispatch_request(self.db_path, "GET", route)
            self.assertEqual(status, 200, f"GET {route} failed: {data}")
            self.assertIsInstance(data, dict)

        status404, data404 = readonly_api.dispatch_request(self.db_path, "GET", "/api/unknown")
        self.assertEqual(status404, 404)
        self.assertFalse(data404["ok"])

        for write_method in ("POST", "PUT", "PATCH", "DELETE"):
            status405, data405 = readonly_api.dispatch_request(
                self.db_path, write_method, "/api/snapshot"
            )
            self.assertEqual(status405, 405)
            self.assertFalse(data405["ok"])


if __name__ == "__main__":
    unittest.main()
