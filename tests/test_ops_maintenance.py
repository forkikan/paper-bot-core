"""S5：WAL 在线热备与 copytruncate 日志轮转单测（全在临时目录，零网络）。"""

from __future__ import annotations

import contextlib
import gzip
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from ops import backup_db, rotate_logs


class TestBackupDb(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "paper.db"
        self.dest = self.root / "backup" / "paper.db"

    def _make_source_with_wal(self) -> sqlite3.Connection:
        """留一个打开的连接，确保 -wal 里有未 checkpoint 的数据。"""
        conn = sqlite3.connect(str(self.src))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO t(v) VALUES ('wal-uncheckpointed')")
        conn.commit()
        return conn

    def test_wal_uncheckpointed_data_is_backed_up(self) -> None:
        conn = self._make_source_with_wal()
        try:
            self.assertTrue(Path(str(self.src) + "-wal").exists())
            rep = backup_db.backup_db(self.src, self.dest)
            self.assertEqual(rep["code"], 0)
            self.assertTrue(rep["ok"])
            check = sqlite3.connect(str(self.dest))
            try:
                self.assertEqual(check.execute("SELECT v FROM t").fetchone()[0], "wal-uncheckpointed")
                self.assertEqual(check.execute("PRAGMA quick_check").fetchone()[0], "ok")
            finally:
                check.close()
        finally:
            conn.close()

    def test_missing_source_returns_code_2(self) -> None:
        rep = backup_db.backup_db(self.src, self.dest)
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["code"], 2)
        self.assertFalse(self.dest.exists())

    def test_quick_check_failure_keeps_old_backup_and_cleans_tmp(self) -> None:
        conn = self._make_source_with_wal()
        conn.close()
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(b"OLD-BACKUP")
        with mock.patch.object(
            backup_db, "_quick_check", return_value="database disk image is malformed"
        ):
            rep = backup_db.backup_db(self.src, self.dest)
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["code"], 1)
        self.assertEqual(self.dest.read_bytes(), b"OLD-BACKUP")
        self.assertEqual(list(self.dest.parent.glob("*.tmp")), [])

    def test_cli_exit_codes(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(
                backup_db.main(["--src", str(self.src), "--dest", str(self.dest)]), 2
            )
        conn = self._make_source_with_wal()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.assertEqual(
                    backup_db.main(["--src", str(self.src), "--dest", str(self.dest)]), 0
                )
        finally:
            conn.close()


class TestRotateLogs(unittest.TestCase):
    NOW = datetime(2026, 12, 6, 21, 0, 0)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "bot.log"

    def _write_log(self, size: int) -> int:
        self.log.write_bytes(b"x" * size)
        return os.stat(self.log).st_ino

    def test_large_log_archived_and_truncated_in_place(self) -> None:
        inode = self._write_log(2048)
        rep = rotate_logs.rotate_logs(self.root, max_bytes=1024, now=self.NOW)
        self.assertEqual(rep["rotated"], 1)
        self.assertEqual(os.stat(self.log).st_ino, inode, "copytruncate 必须保留 inode")
        self.assertEqual(self.log.read_bytes(), b"")
        archives = sorted((self.root / "archive").glob("*.gz"))
        self.assertEqual(len(archives), 1)
        with gzip.open(archives[0], "rb") as fh:
            self.assertEqual(fh.read(), b"x" * 2048)

    def test_small_log_untouched(self) -> None:
        inode = self._write_log(10)
        rep = rotate_logs.rotate_logs(self.root, max_bytes=1024, now=self.NOW)
        self.assertEqual(rep["rotated"], 0)
        self.assertEqual(os.stat(self.log).st_ino, inode)
        self.assertEqual(self.log.read_bytes(), b"x" * 10)
        self.assertFalse((self.root / "archive").exists())

    def test_old_archives_are_cleaned(self) -> None:
        arc = self.root / "archive"
        arc.mkdir()
        old = arc / "old.log.gz"
        old.write_bytes(b"z")
        stamp = (self.NOW - timedelta(days=10)).timestamp()
        os.utime(old, (stamp, stamp))
        rep = rotate_logs.rotate_logs(
            self.root, max_bytes=1024, keep_days=3, now=self.NOW
        )
        self.assertEqual(rep["removed"], 1)
        self.assertFalse(old.exists())

    def test_dry_run_changes_nothing(self) -> None:
        inode = self._write_log(2048)
        rep = rotate_logs.rotate_logs(
            self.root, max_bytes=1024, now=self.NOW, dry_run=True
        )
        self.assertEqual(rep["rotated"], 1)
        self.assertEqual(self.log.read_bytes(), b"x" * 2048)
        self.assertEqual(os.stat(self.log).st_ino, inode)
        self.assertFalse((self.root / "archive").exists())
        self.assertFalse((self.root / ".rotate.lock").exists())

    def test_lock_conflict_skips(self) -> None:
        self._write_log(2048)
        (self.root / ".rotate.lock").mkdir()
        rep = rotate_logs.rotate_logs(self.root, max_bytes=1024, now=self.NOW)
        self.assertTrue(rep["skipped"])
        self.assertEqual(len(self.log.read_bytes()), 2048)


if __name__ == "__main__":
    unittest.main()
