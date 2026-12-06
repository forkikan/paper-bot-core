"""S4：告警降噪状态机单测（注入 now、临时目录，绝不写 runtime/）。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import config
from notify import mute


class TestParseSpec(unittest.TestCase):
    NOW = datetime(2026, 12, 6, 10, 0, 0)

    def test_duration_formats(self) -> None:
        cases = {
            "30m": 30 * 60,
            "2h": 2 * 3600,
            "1h30m": 5400,
            "60s": 60,
            " 2 H ": 7200,
        }
        for spec, secs in cases.items():
            with self.subTest(spec=spec):
                self.assertEqual(
                    mute.parse_spec(spec, now=self.NOW),
                    self.NOW + timedelta(seconds=secs),
                )

    def test_cancel_words(self) -> None:
        for word in ("off", "0", "reset", "取消", "关闭", "恢复"):
            with self.subTest(word=word):
                self.assertIsNone(mute.parse_spec(word, now=self.NOW))

    def test_twelve_hour_cap(self) -> None:
        self.assertEqual(
            mute.parse_spec("48h", now=self.NOW),
            self.NOW + timedelta(seconds=mute.MAX_SECS),
        )
        self.assertEqual(
            mute.parse_spec("13h", now=self.NOW),
            self.NOW + timedelta(seconds=mute.MAX_SECS),
        )

    def test_invalid_spec_returns_none(self) -> None:
        for spec in ("", "abc", "1d", "-1h", "1hxyz"):
            with self.subTest(spec=spec):
                self.assertIsNone(mute.parse_spec(spec, now=self.NOW))


class TestMuteState(unittest.TestCase):
    NOW = datetime(2026, 12, 6, 10, 0, 0)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "live" / "mute_until.json"

    def test_set_then_is_muted(self) -> None:
        text = mute.set_mute("30m", now=self.NOW, set_by="tester", state_path=self.path)
        self.assertIn("静音", text)
        self.assertTrue(mute.is_muted(now=self.NOW, state_path=self.path))
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(state["set_by"], "tester")

    def test_expires_automatically(self) -> None:
        mute.set_mute("30m", now=self.NOW, state_path=self.path)
        self.assertTrue(mute.is_muted(now=self.NOW + timedelta(minutes=29), state_path=self.path))
        self.assertFalse(mute.is_muted(now=self.NOW + timedelta(minutes=30), state_path=self.path))
        self.assertFalse(mute.is_muted(now=self.NOW + timedelta(minutes=31), state_path=self.path))

    def test_cancel_word_clears_immediately(self) -> None:
        mute.set_mute("2h", now=self.NOW, state_path=self.path)
        self.assertTrue(mute.is_muted(now=self.NOW, state_path=self.path))
        text = mute.set_mute("恢复", now=self.NOW + timedelta(seconds=1), state_path=self.path)
        self.assertIn("取消", text)
        self.assertFalse(mute.is_muted(now=self.NOW + timedelta(seconds=1), state_path=self.path))
        self.assertEqual(mute.remaining_text(now=self.NOW, state_path=self.path), "未静音")

    def test_corrupt_json_degrades_to_unmuted(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{broken", encoding="utf-8")
        self.assertFalse(mute.is_muted(now=self.NOW, state_path=self.path))
        self.assertEqual(mute.remaining_text(now=self.NOW, state_path=self.path), "未静音")
        self.assertEqual(mute.status(now=self.NOW, state_path=self.path), "未静音")

    def test_missing_state_is_unmuted(self) -> None:
        self.assertFalse(mute.is_muted(now=self.NOW, state_path=self.path))
        self.assertEqual(mute.remaining_text(now=self.NOW, state_path=self.path), "未静音")

    def test_trade_category_is_never_muted(self) -> None:
        mute.set_mute("2h", now=self.NOW, state_path=self.path)
        for category in ("ops", "health", "guard"):
            with self.subTest(category=category):
                self.assertFalse(
                    mute.should_deliver(category, now=self.NOW, state_path=self.path)
                )
        self.assertTrue(mute.should_deliver("trade", now=self.NOW, state_path=self.path))

    def test_remaining_text_and_status(self) -> None:
        mute.set_mute("1h30m", now=self.NOW, set_by="alice", state_path=self.path)
        later = self.NOW + timedelta(minutes=30)
        self.assertIn("1小时", mute.remaining_text(now=later, state_path=self.path))
        self.assertIn("alice", mute.status(now=later, state_path=self.path))

    def test_default_path_uses_config_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            fake = Path(root) / "runtime"
            with mock.patch.object(config, "DATA_DIR", fake):
                mute.set_mute("30m", now=self.NOW)
            self.assertTrue((fake / "live" / "mute_until.json").is_file())


if __name__ == "__main__":
    unittest.main()
