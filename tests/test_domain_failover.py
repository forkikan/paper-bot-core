"""DomainFailover 多域名自适应故障切换器单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from data.resilience import DomainFailover, SharedCircuit


class TestDomainFailover(unittest.TestCase):
    def test_init_requires_at_least_two_domains(self) -> None:
        with self.assertRaises(ValueError):
            DomainFailover(["only-one-host"])
        with self.assertRaises(ValueError):
            DomainFailover(["dup-host", "dup-host"])

    def test_primary_success_keeps_preferred(self) -> None:
        seen: list[tuple[str, float]] = []
        df = DomainFailover(["host-a", "host-b"])

        def _fn(dom: str, tmo: float) -> str:
            seen.append((dom, round(tmo, 2)))
            return f"ok:{dom}"

        res = df.call(_fn, timeout=5.0, first_share=0.6, min_slice=1.5)
        self.assertEqual(res, "ok:host-a")
        self.assertEqual(seen, [("host-a", 3.0)])
        self.assertEqual(df.preferred(), "host-a")

    def test_failover_flips_preferred_and_slices_budget(self) -> None:
        t = [100.0]

        def _clock() -> float:
            return t[0]

        df = DomainFailover(["primary-host", "backup-host"], clock=_clock)
        calls: list[tuple[str, float]] = []

        def _fn(dom: str, slice_tmo: float) -> str:
            calls.append((dom, round(slice_tmo, 2)))
            if dom == "primary-host":
                t[0] += 2.2
                raise TimeoutError("primary timed out")
            return f"ok:{dom}"

        res1 = df.call(_fn, timeout=5.0, first_share=0.6, min_slice=1.5)
        self.assertEqual(res1, "ok:backup-host")
        self.assertEqual(calls[0], ("primary-host", 3.0))
        self.assertEqual(calls[1], ("backup-host", 2.8))
        # 下一次调用应直接首选 backup-host
        self.assertEqual(df.preferred(), "backup-host")

        calls.clear()
        res2 = df.call(lambda d, s: (calls.append((d, round(s, 2))) or f"ok:{d}"), timeout=5.0)
        self.assertEqual(res2, "ok:backup-host")
        self.assertEqual(calls, [("backup-host", 3.0)])

        df.reset()
        self.assertEqual(df.preferred(), "primary-host")

    def test_shared_circuit_short_circuits_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sc = SharedCircuit(Path(tmp) / "sc.json", cooldown=60.0, clock=lambda: 1_700_000_000.0)
            sc.record_failure("host-a", "rate_limited")
            df = DomainFailover(["host-a", "host-b"])
            invoked = []
            with self.assertRaises(RuntimeError) as ctx:
                df.call(lambda d, s: invoked.append(d), shared_circuit=sc)
            self.assertIn("shared_circuit open", str(ctx.exception))
            self.assertEqual(invoked, [])

    def test_invalid_timeout_params_raise(self) -> None:
        df = DomainFailover(["host-a", "host-b"])
        for kwargs in (
            {"timeout": 0.0},
            {"timeout": float("nan")},
            {"first_share": 0.0},
            {"first_share": 1.5},
            {"min_slice": -1.0},
        ):
            with self.assertRaises(ValueError):
                df.call(lambda d, s: d, **kwargs)


if __name__ == "__main__":
    unittest.main()
