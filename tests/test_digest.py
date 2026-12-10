"""Unit tests for notify.digest (deterministic post-close card + webhook integration)."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from core.ledger import Ledger
from core.matcher import MatchResult, OrderRequest
from data.resilience import DataAudit, FailClosedGate
from notify import digest


class TestDigest(unittest.TestCase):
    def test_build_digest_deterministic_and_complete(self) -> None:
        audit = DataAudit.from_batch(
            trade_date="2026-12-10",
            primary_source="tdx",
            actual_sources=["tencent"],
            expected=10,
            ok=9,
            degrade_reason="fallback_from_tdx",
            gate=FailClosedGate(fail_ratio=0.5, min_samples=2),
        )
        title, body = digest.build_digest(
            trade_date="2026-12-10",
            account_id="main",
            cash=89_995.0,
            equity=100_195.0,
            initial_cash=100_000.0,
            daily_return=0.002,
            max_drawdown=-0.015,
            positions=[
                {"code": "600519", "name": "贵州茅台", "shares": 100, "sellable_shares": 100, "avg_cost": 100.0}
            ],
            trades=[
                {"side": "BUY", "code": "600519", "name": "贵州茅台", "shares": 100, "price": 100.0, "reason": "breakout"}
            ],
            blocked_signals=["000001 触及单日开仓上限"],
            reconcile_ok=True,
            data_audit=audit,
        )
        self.assertIn("✅ 盘后复盘 | 2026-12-10", title)
        self.assertIn("tdx→tencent(降级)", body)
        self.assertIn("双账对账：一致 ✅", body)
        self.assertIn("贵州茅台", body)
        self.assertIn("风控拦截（1 条）", body)

        # Dry-run integration with notify.webhook
        res = digest.send_digest(title, body, dry_run=True, fmt="feishu")
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["format"], "feishu")
        self.assertEqual(res["payload"]["msg_type"], "post")

    def test_build_digest_warns_when_reconcile_failed(self) -> None:
        title, body = digest.build_digest(
            trade_date="2026-12-10",
            cash=50_000.0,
            reconcile_ok=False,
        )
        self.assertTrue(title.startswith("⚠️"))
        self.assertIn("发现差异 ❌", body)

    def test_build_digest_from_db_and_cli_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "paper.db"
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
                rule_reason="demo",
            )
            ledger.apply_trade("main", match, order, trade_date="2026-12-10")
            ledger.record_daily_snapshot("2026-12-10", "main")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = digest.main(["--db", str(db_path), "--account", "main", "--preview"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("盘后复盘 | 2026-12-10", out)
            self.assertIn("600519", out)
            self.assertIn("双账对账：一致 ✅", out)


if __name__ == "__main__":
    unittest.main()
