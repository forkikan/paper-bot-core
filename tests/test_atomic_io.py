"""S1：统一原子落盘原语单测。

仅用 Python 3.10+ 标准库；所有文件都在临时目录，绝不触碰 runtime/。
除原语自身的契约外，还锁定三处调用点（trading_calendar / guard / adjust）
确实迁移到了 atomic_write_json。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import atomic_io


class _TempDirMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def leftovers(self, parent: Path) -> list[Path]:
        return sorted(p for p in parent.iterdir() if p.name.endswith(".tmp"))


class TestAtomicWriteBytes(_TempDirMixin, unittest.TestCase):
    def test_first_create_includes_parent_dirs(self) -> None:
        target = self.root / "deep" / "nested" / "blob.bin"
        ret = atomic_io.atomic_write_bytes(target, b"\x00\xffhello")
        self.assertEqual(ret, target)
        self.assertEqual(target.read_bytes(), b"\x00\xffhello")
        self.assertEqual(self.leftovers(target.parent), [])

    def test_str_path_is_accepted(self) -> None:
        target = self.root / "str.bin"
        ret = atomic_io.atomic_write_bytes(str(target), b"ok")
        self.assertEqual(ret, target)
        self.assertEqual(target.read_bytes(), b"ok")

    def test_default_fsync_is_invoked(self) -> None:
        target = self.root / "fsync.bin"
        with mock.patch.object(atomic_io.os, "fsync", wraps=os.fsync) as fs:
            atomic_io.atomic_write_bytes(target, b"x")
        fs.assert_called_once()
        self.assertEqual(target.read_bytes(), b"x")

    def test_fsync_false_skips_fsync(self) -> None:
        target = self.root / "nofsync.bin"
        with mock.patch.object(
            atomic_io.os, "fsync", side_effect=AssertionError("must not fsync")
        ) as fs:
            atomic_io.atomic_write_bytes(target, b"x", fsync=False)
        fs.assert_not_called()
        self.assertEqual(target.read_bytes(), b"x")

    def test_overwrite_uses_same_dir_temp_then_replace(self) -> None:
        target = self.root / "v.bin"
        atomic_io.atomic_write_bytes(target, b"OLD")
        with mock.patch.object(atomic_io.os, "replace", wraps=os.replace) as rep:
            atomic_io.atomic_write_bytes(target, b"NEW-AND-LONGER")
        rep.assert_called_once()
        tmp = Path(rep.call_args.args[0])
        self.assertEqual(tmp.parent, target.parent)   # 同目录，保证 replace 不跨文件系统
        self.assertTrue(tmp.name.startswith("."))
        self.assertTrue(tmp.name.endswith(".tmp"))
        self.assertFalse(tmp.exists())                # 已 rename，无残留
        self.assertEqual(target.read_bytes(), b"NEW-AND-LONGER")
        self.assertEqual(self.leftovers(target.parent), [])

    def test_fsync_failure_keeps_old_file_and_cleans_tmp(self) -> None:
        target = self.root / "keep.bin"
        atomic_io.atomic_write_bytes(target, b"OLD")
        with mock.patch.object(
            atomic_io.os, "fsync", side_effect=OSError("fsync failed")
        ):
            with self.assertRaisesRegex(OSError, "fsync failed"):
                atomic_io.atomic_write_bytes(target, b"NEW-CONTENT")
        self.assertEqual(target.read_bytes(), b"OLD")
        self.assertEqual(self.leftovers(target.parent), [])

    def test_replace_failure_keeps_old_file_and_cleans_tmp(self) -> None:
        target = self.root / "keep2.bin"
        atomic_io.atomic_write_bytes(target, b"OLD")
        with mock.patch.object(
            atomic_io.os, "replace", side_effect=OSError("rename failed")
        ):
            with self.assertRaisesRegex(OSError, "rename failed"):
                atomic_io.atomic_write_bytes(target, b"NEW")
        self.assertEqual(target.read_bytes(), b"OLD")
        self.assertEqual(self.leftovers(target.parent), [])


class TestAtomicWriteText(_TempDirMixin, unittest.TestCase):
    def test_default_utf8(self) -> None:
        target = self.root / "中文.txt"
        ret = atomic_io.atomic_write_text(target, "你好，世界")
        self.assertEqual(ret, target)
        self.assertEqual(target.read_text(encoding="utf-8"), "你好，世界")

    def test_custom_encoding(self) -> None:
        target = self.root / "utf16.txt"
        atomic_io.atomic_write_text(target, "中文", encoding="utf-16")
        self.assertEqual(target.read_text(encoding="utf-16"), "中文")

    def test_encode_error_happens_before_tmp_creation(self) -> None:
        target = self.root / "ascii.txt"
        with self.assertRaises(UnicodeEncodeError):
            atomic_io.atomic_write_text(target, "中文", encoding="ascii")
        self.assertFalse(target.exists())
        self.assertEqual(self.leftovers(self.root), [])


class TestAtomicWriteJson(_TempDirMixin, unittest.TestCase):
    def test_roundtrip_with_indent_and_ensure_ascii_false(self) -> None:
        target = self.root / "cfg" / "data.json"
        obj = {"名称": "示例", "n": 2, "items": [1, 2]}
        ret = atomic_io.atomic_write_json(target, obj, indent=2)
        self.assertEqual(ret, target)
        raw = target.read_text(encoding="utf-8")
        self.assertIn("名称", raw)            # ensure_ascii=False 生效
        self.assertIn("\n", raw)              # indent 生效
        self.assertEqual(json.loads(raw), obj)

    def test_scalar_and_empty_payloads(self) -> None:
        for name, obj in (("null.json", None), ("list.json", []), ("num.json", 3)):
            target = self.root / name
            atomic_io.atomic_write_json(target, obj)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), obj)

    def test_unserializable_object_leaves_old_file_untouched(self) -> None:
        target = self.root / "state.json"
        atomic_io.atomic_write_json(target, {"old": 1})
        with self.assertRaises(TypeError):
            atomic_io.atomic_write_json(target, {"bad": object()})
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8")), {"old": 1}
        )
        self.assertEqual(self.leftovers(self.root), [])

    def test_fsync_flag_is_propagated(self) -> None:
        target = self.root / "flag.json"
        with mock.patch.object(
            atomic_io.os, "fsync", side_effect=AssertionError("must not fsync")
        ) as fs:
            atomic_io.atomic_write_json(target, {"a": 1}, fsync=False)
        fs.assert_not_called()
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1})


class TestPureModule(unittest.TestCase):
    def test_import_does_no_io(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(__file__).resolve().parents[1]
            env = dict(os.environ)
            env["PYTHONPATH"] = str(root)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [sys.executable, "-c", "import core.atomic_io"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(list(Path(tmp).iterdir()), [])


class TestCallSitesMigrated(_TempDirMixin, unittest.TestCase):
    def test_calendar_probe_cache_uses_atomic_write_json(self) -> None:
        from core import trading_calendar as cal

        target = self.root / "live" / "calendar_probe.json"
        with mock.patch.object(cal, "probe_cache_path", return_value=target), \
             mock.patch.object(
                 cal, "atomic_write_json", wraps=atomic_io.atomic_write_json
             ) as write:
            cal._write_probe_cache("20261206", True, "20261206", "unit")
        write.assert_called_once()
        self.assertEqual(Path(write.call_args.args[0]), target)
        self.assertIn("20261206", json.loads(target.read_text(encoding="utf-8")))

    def test_guard_bump_counter_uses_atomic_write_json(self) -> None:
        from ops import guard

        target = self.root / "state" / "guard.json"
        with mock.patch.object(
            guard, "atomic_write_json", wraps=atomic_io.atomic_write_json
        ) as write:
            n = guard.bump_counter(target, "20261206")
        self.assertEqual(n, 1)
        write.assert_called_once()
        self.assertEqual(Path(write.call_args.args[0]), target)
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8")),
            {"date": "20261206", "n": 1},
        )

    def test_adjust_save_xdxr_uses_atomic_write_json(self) -> None:
        from tdx import adjust
        from tdx.protocol import XdxrEvent

        target = self.root / "xdxr" / "600000.json"
        events = [XdxrEvent("2025-06-01", 1, fenhong=10.0)]
        with mock.patch.object(adjust, "xdxr_cache_path", return_value=target), \
             mock.patch.object(
                 adjust, "atomic_write_json", wraps=atomic_io.atomic_write_json
             ) as write:
            adjust.save_xdxr("600000", events, market=1)
        write.assert_called_once()
        self.assertEqual(Path(write.call_args.args[0]), target)
        self.assertEqual(write.call_args.kwargs["indent"], 2)
        self.assertFalse(write.call_args.kwargs["ensure_ascii"])
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(payload[0]["date"], "2025-06-01")
        self.assertEqual(payload[0]["fenhong"], 10.0)


if __name__ == "__main__":
    unittest.main()
