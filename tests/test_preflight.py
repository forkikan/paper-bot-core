"""ops.preflight 的离线单测：门禁清单、失败判定、超时、参数与环境校验。

刻意**不真的跑那 5 项门禁**（那等于在单测里再跑一遍全量套件，慢且互相嵌套）：
除了少量「用真实子进程验证 run_gate 行为」的用例，其余都注入假 runner。
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from ops import preflight


def _fake_runner(status: str = preflight.PASS, seconds: float = 0.5, detail: str = "ok"):
    calls: list[str] = []

    def runner(gate, root=None, timeout=preflight.DEFAULT_TIMEOUT):
        calls.append(gate.name)
        return preflight.GateResult(gate.name, gate.title, status, seconds, detail,
                                   0 if status == preflight.PASS else 1)

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


class TestGateList(unittest.TestCase):
    def test_five_gates_in_documented_order(self) -> None:
        names = [g.name for g in preflight.gates()]
        self.assertEqual(
            names,
            ["unittest", "privacy_scan", "doc_sync", "demo_backtest", "reliability_demo"],
        )

    def test_commands_match_agents_and_ci(self) -> None:
        """门禁命令必须与 AGENTS.md §4 / ci.yml 逐条对得上，否则「同款」是假的。"""
        by_name = {g.name: g.argv for g in preflight.gates()}
        self.assertEqual(by_name["unittest"][1:], ("-m", "unittest", "discover", "-s", "tests", "-t", "."))
        self.assertEqual(by_name["privacy_scan"][1:], ("-m", "ops.privacy_scan", "--strict"))
        self.assertEqual(by_name["doc_sync"][1:], ("-m", "ops.check_doc_sync"))
        self.assertEqual(by_name["demo_backtest"][1:], ("examples/run_demo_backtest.py",))
        self.assertEqual(by_name["reliability_demo"][1:], ("examples/run_reliability_demo.py",))

    def test_every_command_uses_current_interpreter(self) -> None:
        for gate in preflight.gates():
            self.assertEqual(gate.argv[0], sys.executable)

    def test_gate_as_dict_is_json_safe(self) -> None:
        payload = json.dumps([g.as_dict() for g in preflight.gates()], ensure_ascii=False)
        self.assertIn("privacy_scan", payload)


class TestEnvironment(unittest.TestCase):
    def test_repo_root_is_accepted(self) -> None:
        self.assertEqual(preflight.check_environment(), "")

    def test_missing_files_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            msg = preflight.check_environment(Path(tmp))
        self.assertIn("不像本仓库根目录", msg)
        self.assertIn("AGENTS.md", msg)
        self.assertIn(".github/workflows/ci.yml", msg)


class TestSummarize(unittest.TestCase):
    def test_pass_takes_last_line(self) -> None:
        out = "....\n----------------------------------------------------------------------\nRan 343 tests\n\nOK\n"
        self.assertEqual(preflight._summarize(out, 0), "OK")

    def test_pass_prefers_verdict_line_over_trailing_noise(self) -> None:
        """示例脚本末行常是「账本文件：…」，结论在上一行——别把收尾信息当结论。"""
        out = "结论：三本账全部一致 ✅\n账本文件：/tmp/demo.db\n"
        self.assertIn("全部一致", preflight._summarize(out, 0))

    def test_failure_prefers_error_lines(self) -> None:
        out = "noise\nFAIL: test_x (tests.test_x.TestX)\nTraceback (most recent call last):\n..."
        brief = preflight._summarize(out, 1)
        self.assertIn("FAIL: test_x", brief)
        self.assertNotIn("noise", brief)

    def test_empty_output_falls_back_to_returncode(self) -> None:
        self.assertEqual(preflight._summarize("", 7), "rc=7")


class TestRunGate(unittest.TestCase):
    """用真实子进程验证 run_gate 的三种结局，命令都在 1 秒内结束。"""

    def test_success_is_pass(self) -> None:
        gate = preflight.Gate("probe", "探针", (sys.executable, "-c", "print('ok')"))
        res = preflight.run_gate(gate, timeout=30)
        self.assertEqual(res.status, preflight.PASS)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.detail, "ok")
        self.assertGreaterEqual(res.seconds, 0.0)

    def test_nonzero_exit_is_fail(self) -> None:
        gate = preflight.Gate("probe", "探针", (sys.executable, "-c", "raise SystemExit(3)"))
        res = preflight.run_gate(gate, timeout=30)
        self.assertEqual(res.status, preflight.FAIL)
        self.assertEqual(res.returncode, 3)
        self.assertFalse(res.ok)

    def test_timeout_is_fail_not_pass(self) -> None:
        gate = preflight.Gate(
            "probe", "探针", (sys.executable, "-c", "import time; time.sleep(5)")
        )
        res = preflight.run_gate(gate, timeout=0.2)
        self.assertEqual(res.status, preflight.FAIL)
        self.assertIn("超时", res.detail)
        self.assertIsNone(res.returncode)

    def test_unexecutable_command_is_fail(self) -> None:
        gate = preflight.Gate("probe", "探针", ("definitely-not-a-real-binary-preflight",))
        res = preflight.run_gate(gate, timeout=5)
        self.assertEqual(res.status, preflight.FAIL)
        self.assertIn("无法执行", res.detail)

    def test_runs_in_requested_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gate = preflight.Gate(
                "probe", "探针",
                (sys.executable, "-c", "import os; print(os.getcwd())"),
            )
            res = preflight.run_gate(gate, root=Path(tmp), timeout=30)
        self.assertEqual(res.status, preflight.PASS)
        self.assertEqual(Path(res.detail).resolve(), Path(tmp).resolve())


class TestRunAll(unittest.TestCase):
    def test_runs_every_gate_in_order(self) -> None:
        runner = _fake_runner()
        results = preflight.run_all(runner=runner)
        self.assertEqual(runner.calls, [g.name for g in preflight.gates()])
        self.assertEqual(len(results), 5)
        self.assertTrue(all(r.ok for r in results))

    def test_only_selects_subset_but_keeps_documented_order(self) -> None:
        runner = _fake_runner()
        results = preflight.run_all(only=["doc_sync", "unittest"], runner=runner)
        self.assertEqual([r.name for r in results], ["unittest", "doc_sync"])

    def test_unknown_only_raises(self) -> None:
        with self.assertRaises(ValueError):
            preflight.run_all(only=["nope"], runner=_fake_runner())

    def test_failure_does_not_stop_remaining_gates(self) -> None:
        """不 fail-fast：一次看到全部红项，比逐个重跑快。"""
        runner = _fake_runner(status=preflight.FAIL)
        results = preflight.run_all(runner=runner)
        self.assertEqual(len(runner.calls), 5)
        self.assertTrue(all(not r.ok for r in results))


class TestFormatSummary(unittest.TestCase):
    def test_pass_summary(self) -> None:
        results = [
            preflight.GateResult("unittest", "全量单测", preflight.PASS, 6.2, "OK", 0),
            preflight.GateResult("doc_sync", "文档同步", preflight.PASS, 0.3, "✅ 一致", 0),
        ]
        text = preflight.format_summary(results)
        self.assertIn("1/2 unittest", text)
        self.assertIn("6.2s", text)
        self.assertIn("合计 6.5s", text)
        self.assertIn("PREFLIGHT PASS", text)
        self.assertNotIn("失败项", text)

    def test_fail_summary_names_the_failing_gate(self) -> None:
        results = [
            preflight.GateResult("unittest", "全量单测", preflight.FAIL, 1.0, "FAIL: x", 1),
            preflight.GateResult("doc_sync", "文档同步", preflight.PASS, 0.3, "ok", 0),
        ]
        text = preflight.format_summary(results)
        self.assertIn("PREFLIGHT FAIL", text)
        self.assertIn("失败项：unittest", text)
        self.assertIn("--only unittest", text)


class TestMain(unittest.TestCase):
    def _run(self, argv, runner):
        buf = io.StringIO()
        with mock.patch.object(preflight, "run_gate", runner), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            rc = preflight.main(argv)
        return rc, buf.getvalue()

    def test_all_pass_exit_zero_and_json_shape(self) -> None:
        rc, out = self._run(["--json"], _fake_runner())
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["gates"]), 5)
        self.assertEqual(payload["gates"][0]["name"], "unittest")
        self.assertIn("seconds", payload["gates"][0])
        self.assertIn("total_seconds", payload)

    def test_any_failure_exit_one(self) -> None:
        rc, out = self._run(["--json"], _fake_runner(status=preflight.FAIL))
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out)["ok"])

    def test_text_mode_prints_summary(self) -> None:
        rc, out = self._run([], _fake_runner())
        self.assertEqual(rc, 0)
        self.assertIn("PREFLIGHT PASS", out)

    def test_unknown_only_exits_two(self) -> None:
        rc, _ = self._run(["--only", "nope"], _fake_runner())
        self.assertEqual(rc, 2)

    def test_bad_timeout_exits_two(self) -> None:
        rc, _ = self._run(["--timeout", "0"], _fake_runner())
        self.assertEqual(rc, 2)

    def test_bad_root_exits_two(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, _ = self._run(["--root", tmp], _fake_runner())
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
