"""脱敏门禁测试：把「仓库里不能出现的词」变成一条会红的测试。

`ops/privacy_scan.py` 是可执行的检查，这里把它挂进单测，于是
`python3 -m unittest discover -s tests -t .` 这一个命令就同时验证了功能正确性和
「没有泄露私有环境信息、策略专名、真实凭据」。

另外用几个**故意构造的样本**验证扫描器自己有效——否则它可能一直返回「通过」，
而没人发现规则写错了。样本里的敏感词是拼接出来的，避免本文件自己命中。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ops.privacy_scan import scan  # noqa: E402


class TestRepoIsClean(unittest.TestCase):
    def test_repository_has_no_private_tokens(self) -> None:
        rep = scan(ROOT)
        if not rep["ok"]:
            detail = "\n".join(
                f"  {h['file']}:{h['line']} [{h['rule']}] {h['match']}" for h in rep["hits"]
            )
            self.fail(f"脱敏扫描命中 {len(rep['hits'])} 处：\n{detail}")

    def test_scan_covers_reasonable_number_of_files(self) -> None:
        # 防「扫描器扫了个空目录就宣布通过」
        self.assertGreater(scan(ROOT)["files_scanned"], 15)


class TestScannerItself(unittest.TestCase):
    """用临时目录构造样本，确认每类规则真的会命中。"""

    def _scan_text(self, text: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample.py").write_text(text, encoding="utf-8")
            return scan(root)

    def test_detects_private_network_address(self) -> None:
        ip = "192" + ".168." + "1.10"
        rep = self._scan_text(f"HOST = {ip!r}\n")
        self.assertFalse(rep["ok"])
        self.assertTrue(any(h["rule"] == "identity.private_host" for h in rep["hits"]))

    def test_detects_home_directory_path(self) -> None:
        p = "/Us" + "ers/" + "somebody/data"
        rep = self._scan_text(f'DATA = "{p}"\n')
        self.assertFalse(rep["ok"])

    def test_detects_block_device(self) -> None:
        dev = "/dev/mmc" + "blk0p4"
        rep = self._scan_text(f'DEV = "{dev}"\n')
        self.assertFalse(rep["ok"])

    def test_clean_file_passes(self) -> None:
        rep = self._scan_text("VALUE = 42  # 正常代码\n")
        self.assertTrue(rep["ok"])

    def test_allow_marker_whitelists_line(self) -> None:
        ip = "10" + ".0.0.1"
        rep = self._scan_text(f"HOST = {ip!r}  # privacy-ok: 文档示例\n")
        self.assertTrue(rep["ok"])
        self.assertEqual(len(rep["allowed"]), 1)

    def test_skips_runtime_and_git_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "runtime").mkdir()
            ip = "192" + ".168." + "9.9"
            (root / "runtime" / "x.py").write_text(f"H = {ip!r}\n", encoding="utf-8")
            rep = scan(root)
            self.assertTrue(rep["ok"], "runtime/ 是运行时产物，不该被扫")


if __name__ == "__main__":
    unittest.main()
