from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ops.obs_analyzer import analyze_buckets, format_markdown, load_jsonl


class TestObsAnalyzer(unittest.TestCase):
    def test_load_analyze_and_markdown(self) -> None:
        rows = [
            {"kind": "obs", "bucket": "A", "ret": 2.0},
            {"kind": "obs", "bucket": "A", "ret": -1.0},
            {"kind": "obs", "bucket": "A", "ret": 3.0},
            {"kind": "obs", "bucket": "B", "ret": -2.0},
            {"kind": "obs", "bucket": "B", "ret": None},
            {"kind": "other", "bucket": "C", "ret": 10.0},
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sample.jsonl"
            p.write_text("\n".join(json.dumps(r) for r in rows) + "\n{bad json\n", encoding="utf-8")
            loaded = load_jsonl(p, kind="obs")
            self.assertEqual(len(loaded), 5)

            stats = analyze_buckets(loaded, group_by="bucket", metric="ret", min_samples=3)
            by_b = {s.bucket: s for s in stats}
            self.assertTrue(by_b["A"].sample_ready)
            self.assertEqual(by_b["A"].valued_rows, 3)
            self.assertAlmostEqual(by_b["A"].profit_factor, 5.0)
            self.assertFalse(by_b["B"].sample_ready)
            self.assertEqual(by_b["B"].valued_rows, 1)

            md = format_markdown(stats, title="Sample", min_samples=3)
            self.assertIn("达标", md)
            self.assertIn("样本不足(<3)", md)


if __name__ == "__main__":
    unittest.main()
