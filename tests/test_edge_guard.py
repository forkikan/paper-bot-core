"""Unit tests for ops.guard.check_resources (offline, deterministic)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ops.guard import check_resources


class TestEdgeResourceGuard(unittest.TestCase):
    def test_ok_when_disk_and_mem_above_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meminfo = Path(tmp) / "meminfo"
            meminfo.write_text("MemTotal:        987436 kB\nMemAvailable:    424464 kB\n", encoding="utf-8")
            res = check_resources(tmp, min_disk_mb=1.0, min_mem_mb=128.0, meminfo_path=meminfo)
            self.assertTrue(res["ok"])
            self.assertEqual(res["reasons"], [])
            self.assertAlmostEqual(res["mem_avail_mb"], 414.5, places=1)

    def test_flags_low_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meminfo = Path(tmp) / "meminfo"
            meminfo.write_text("MemAvailable:    65536 kB\n", encoding="utf-8")
            res = check_resources(tmp, min_disk_mb=1.0, min_mem_mb=128.0, meminfo_path=meminfo)
            self.assertFalse(res["ok"])
            self.assertTrue(any(r.startswith("mem_low(") for r in res["reasons"]))

    def test_flags_low_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meminfo = Path(tmp) / "missing_meminfo"
            res = check_resources(tmp, min_disk_mb=1e12, min_mem_mb=128.0, meminfo_path=meminfo)
            self.assertFalse(res["ok"])
            self.assertIsNone(res["mem_avail_mb"])
            self.assertTrue(any(r.startswith("disk_low(") for r in res["reasons"]))


if __name__ == "__main__":
    unittest.main()
