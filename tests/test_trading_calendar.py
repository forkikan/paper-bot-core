"""Unit tests for core.trading_calendar (T2).

All file access is confined to a TemporaryDirectory; market probes are injected
via ``probe_fn``. No real network request and no write to the repository's
runtime/ directory is performed.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import config
from core import trading_calendar as cal


class _CalendarTestCase(unittest.TestCase):
    """Redirect override/probe paths into a temp dir and reset the global cache."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.override_file = self.root / "cn_holidays.json"
        self.probe_file = self.root / "live" / "calendar_probe.json"

        for patcher in (
            mock.patch.object(cal, "override_path", return_value=self.override_file),
            mock.patch.object(cal, "probe_cache_path", return_value=self.probe_file),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        cal._OVERRIDE_CACHE = None
        self.addCleanup(self._reset_cache)

    @staticmethod
    def _reset_cache() -> None:
        cal._OVERRIDE_CACHE = None

    def write_override(self, payload) -> None:
        self.override_file.write_text(json.dumps(payload), encoding="utf-8")
        self._reset_cache()  # _load_override caches on (path, mtime)

    def read_probe_cache(self) -> dict:
        return json.loads(self.probe_file.read_text(encoding="utf-8"))


class TestStaticCalendar(_CalendarTestCase):
    """Weekends and the built-in 2025/2026 holiday table."""

    def test_weekends_are_never_trading_days(self) -> None:
        for day in ("2026-12-05", "2026-12-06"):
            with self.subTest(day=day):
                self.assertEqual(cal.is_cn_trading_day(day, allow_probe=False), (False, "weekend"))
                self.assertEqual(cal.holiday_reason(day), "weekend")
                self.assertFalse(cal.is_trading_day(day, allow_probe=False))

    def test_2025_static_holidays_and_normal_workday(self) -> None:
        for day, reason in (
            ("2025-01-01", "holiday:元旦"),
            ("2025-02-03", "holiday:春节"),
            ("2025-10-08", "holiday:国庆中秋"),
        ):
            with self.subTest(day=day):
                self.assertEqual(cal.is_cn_trading_day(day, allow_probe=False), (False, reason))
                self.assertEqual(cal.holiday_reason(day), reason.split("holiday:", 1)[1])
        self.assertEqual(
            cal.is_cn_trading_day("2025-03-10", allow_probe=False), (True, "static")
        )
        self.assertIsNone(cal.holiday_reason("2025-03-10"))

    def test_2026_static_holidays_and_normal_workday(self) -> None:
        for day, reason in (
            ("2026-01-01", "holiday:元旦"),
            ("2026-02-17", "holiday:春节"),
            ("2026-10-02", "holiday:国庆"),
        ):
            with self.subTest(day=day):
                self.assertEqual(cal.is_cn_trading_day(day, allow_probe=False), (False, reason))
        self.assertEqual(
            cal.is_cn_trading_day("2026-12-03", allow_probe=False), (True, "static")
        )

    def test_2027_static_holidays_and_normal_workday(self) -> None:
        # 国办发明电〔2026〕10 号（2026-11-05）
        for day, reason in (
            ("2027-01-01", "holiday:元旦"),
            ("2027-02-05", "holiday:春节"),
            ("2027-02-12", "holiday:春节"),
            ("2027-04-05", "holiday:清明"),
            ("2027-05-03", "holiday:劳动节"),
            ("2027-06-09", "holiday:端午"),
            ("2027-09-15", "holiday:中秋"),
            ("2027-10-01", "holiday:国庆"),
            ("2027-10-07", "holiday:国庆"),
        ):
            with self.subTest(day=day):
                self.assertEqual(cal.is_cn_trading_day(day, allow_probe=False), (False, reason))
        # 周末调休上班日对 A 股仍休市
        for weekend_makeup in ("2027-01-31", "2027-02-14", "2027-05-08", "2027-09-26", "2027-10-09"):
            with self.subTest(day=weekend_makeup):
                self.assertEqual(cal.is_cn_trading_day(weekend_makeup, allow_probe=False), (False, "weekend"))
        # 节后首个正常交易日
        for open_day in ("2027-01-04", "2027-02-15", "2027-10-08"):
            with self.subTest(day=open_day):
                self.assertEqual(cal.is_cn_trading_day(open_day, allow_probe=False), (True, "static"))

    def test_cn_timezone_is_utc_plus_8(self) -> None:
        now = cal._now_cn()
        self.assertIsNotNone(now.tzinfo)
        self.assertEqual(now.utcoffset().total_seconds(), 8 * 3600)
        self.assertEqual(cal.today8(), now.strftime("%Y%m%d"))
        self.assertEqual(cal.now_hhmm(), now.strftime("%H%M"))

    def test_day_argument_formats(self) -> None:
        variants = (
            date(2026, 12, 6),
            datetime(2026, 12, 6, 12, 0),
            "2026-12-06",
            "20261206",
        )
        for day in variants:
            with self.subTest(day=day):
                self.assertEqual(cal.is_cn_trading_day(day, allow_probe=False), (False, "weekend"))
        self.assertEqual(cal.is_cn_trading_day("nonsense", allow_probe=False), (True, "uncertain(bad_date)"))


class TestExternalOverride(_CalendarTestCase):
    """cn_holidays.json: holidays, extra_open precedence, corrupt-file fallback."""

    def test_holidays_override_creates_closed_day(self) -> None:
        self.write_override({"holidays": ["2026-03-10"]})
        self.assertEqual(
            cal.is_cn_trading_day("2026-03-10", allow_probe=False),
            (False, "holiday:external"),
        )
        self.assertEqual(cal.holiday_reason("2026-03-10"), "holiday:external")

    def test_extra_open_beats_weekend_and_static_holiday(self) -> None:
        self.write_override({"extra_open": ["2026-12-06", "2026-01-01"]})
        for day in ("2026-12-06", "2026-01-01"):
            with self.subTest(day=day):
                self.assertEqual(
                    cal.is_cn_trading_day(day, allow_probe=False), (True, "extra_open")
                )
                self.assertIsNone(cal.holiday_reason(day))

    def test_extra_open_wins_when_same_day_is_also_holiday(self) -> None:
        self.write_override(
            {"holidays": ["2026-03-10"], "extra_open": ["2026-03-10"]}
        )
        self.assertEqual(
            cal.is_cn_trading_day("2026-03-10", allow_probe=False), (True, "extra_open")
        )

    def test_corrupt_json_degrades_to_static_table(self) -> None:
        self.override_file.write_text("{broken json", encoding="utf-8")
        self._reset_cache()
        # No exception, and the built-in table still applies.
        self.assertEqual(
            cal.is_cn_trading_day("2026-01-01", allow_probe=False), (False, "holiday:元旦")
        )
        self.assertEqual(
            cal.is_cn_trading_day("2026-12-06", allow_probe=False), (False, "weekend")
        )

    def test_malformed_structure_is_ignored(self) -> None:
        self.write_override({"holidays": 123, "extra_open": "2026-12-06"})
        self.assertEqual(
            cal.is_cn_trading_day("2026-12-06", allow_probe=False), (False, "weekend")
        )


class TestIntradayProbe(_CalendarTestCase):
    """09:33 self-proof rules. Today is pinned to a static-table workday."""

    TODAY = "20261203"

    def setUp(self) -> None:
        super().setUp()
        for patcher in (
            mock.patch.object(cal, "today8", return_value=self.TODAY),
            mock.patch.object(cal, "now_hhmm", return_value="1200"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_before_0933_does_not_call_probe(self) -> None:
        probe = mock.Mock(return_value=self.TODAY)
        self.assertEqual(
            cal.is_cn_trading_day(hhmm="0932", probe_fn=probe),
            (True, "static(before_0933)"),
        )
        probe.assert_not_called()
        self.assertFalse(self.probe_file.exists())

    def test_allow_probe_false_does_not_call_probe(self) -> None:
        probe = mock.Mock(return_value=self.TODAY)
        self.assertEqual(
            cal.is_cn_trading_day(hhmm="1200", allow_probe=False, probe_fn=probe),
            (True, "static"),
        )
        probe.assert_not_called()

    def test_non_today_skips_probe(self) -> None:
        probe = mock.Mock(return_value=self.TODAY)
        self.assertEqual(
            cal.is_cn_trading_day("20261202", hhmm="1200", probe_fn=probe),
            (True, "static(not_today)"),
        )
        probe.assert_not_called()

    def test_weekend_never_calls_probe(self) -> None:
        probe = mock.Mock(return_value=self.TODAY)
        self.assertEqual(
            cal.is_cn_trading_day("20261206", hhmm="1200", probe_fn=probe),
            (False, "weekend"),
        )
        probe.assert_not_called()

    def test_probe_today_writes_open_cache_and_is_reused(self) -> None:
        probe = mock.Mock(return_value=self.TODAY)
        self.assertEqual(
            cal.is_cn_trading_day(hhmm="1200", probe_fn=probe),
            (True, "self_proof_open"),
        )
        probe.assert_called_once_with()
        cached = self.read_probe_cache()[self.TODAY]
        self.assertTrue(cached["is_trading_day"])
        self.assertEqual(cached["probe_date"], self.TODAY)
        self.assertEqual(cached["source"], "intraday_self_proof")

        # Cache hit: no second network-style probe.
        probe2 = mock.Mock(return_value="19700101")
        self.assertEqual(
            cal.is_cn_trading_day(hhmm="1201", probe_fn=probe2),
            (True, "probe_cache:intraday_self_proof"),
        )
        probe2.assert_not_called()

    def test_probe_past_date_writes_closed_cache_and_is_reused(self) -> None:
        probe = mock.Mock(return_value="20261202")
        self.assertEqual(
            cal.is_cn_trading_day(hhmm="1200", probe_fn=probe),
            (False, "self_proof_closed(probe=20261202)"),
        )
        cached = self.read_probe_cache()[self.TODAY]
        self.assertFalse(cached["is_trading_day"])
        self.assertEqual(cached["probe_date"], "20261202")

        probe2 = mock.Mock(return_value=self.TODAY)
        self.assertEqual(
            cal.is_cn_trading_day(hhmm="1201", probe_fn=probe2),
            (False, "probe_cache:intraday_self_proof"),
        )
        probe2.assert_not_called()

    def test_probe_none_returns_uncertain_without_writing_cache(self) -> None:
        self.assertEqual(
            cal.is_cn_trading_day(hhmm="1200", probe_fn=lambda: None),
            (True, "uncertain(probe_failed)"),
        )
        self.assertFalse(self.probe_file.exists())

    def test_probe_exception_returns_uncertain_without_writing_cache(self) -> None:
        def boom() -> str:
            raise RuntimeError("network down")

        self.assertEqual(
            cal.is_cn_trading_day(hhmm="1200", probe_fn=boom),
            (True, "uncertain(probe_failed)"),
        )
        self.assertFalse(self.probe_file.exists())

    def test_probe_future_date_is_uncertain_without_writing_cache(self) -> None:
        self.assertEqual(
            cal.is_cn_trading_day(hhmm="1200", probe_fn=lambda: "20261204"),
            (True, "uncertain(probe_future)"),
        )
        self.assertFalse(self.probe_file.exists())

    def test_cached_closed_day_is_not_overturned_by_later_probe(self) -> None:
        cal.is_cn_trading_day(hhmm="1200", probe_fn=lambda: "20261202")
        probe = mock.Mock(return_value=self.TODAY)
        self.assertFalse(cal.is_cn_trading_day(hhmm="1201", probe_fn=probe)[0])
        probe.assert_not_called()


class TestChangeFreeze(_CalendarTestCase):
    """in_change_freeze: trading-day window boundaries and closed days."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(config, "FREEZE_WINDOW", ("0915", "1505"), create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_window_boundaries_on_trading_day(self) -> None:
        day = "20261203"  # Thursday, not in the static holiday table
        for hhmm, frozen in (
            ("0914", False),
            ("0915", True),
            ("1200", True),
            ("1505", True),
            ("1506", False),
        ):
            with self.subTest(hhmm=hhmm):
                got, why = cal.in_change_freeze(hhmm, day=day)
                self.assertIs(got, frozen)
                if frozen:
                    self.assertIn("变更冻结中", why)
                else:
                    self.assertIn("可改", why)

    def test_closed_day_is_not_frozen(self) -> None:
        frozen, why = cal.in_change_freeze("1200", day="20261206")
        self.assertFalse(frozen)
        self.assertIn("休市（weekend）", why)

    def test_default_window_used_when_config_missing(self) -> None:
        with mock.patch.object(config, "FREEZE_WINDOW", None, create=True):
            frozen, why = cal.in_change_freeze("1000", day="20261203")
        self.assertTrue(frozen)
        self.assertIn("0915-1505", why)


class TestSkipIfClosed(_CalendarTestCase):
    """skip_if_closed: force bypass, quiet open day, one-line closed-day notice."""

    def test_force_never_checks_calendar(self) -> None:
        with mock.patch.object(cal, "is_cn_trading_day") as check:
            self.assertFalse(cal.skip_if_closed(force=True))
        check.assert_not_called()

    def test_open_day_is_silent(self) -> None:
        with mock.patch.object(cal, "is_cn_trading_day", return_value=(True, "static")) as check:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertFalse(cal.skip_if_closed(allow_probe=False))
        check.assert_called_once_with(hhmm=None, allow_probe=False)
        self.assertEqual(out.getvalue(), "")

    def test_closed_day_prints_one_line_and_returns_true(self) -> None:
        with mock.patch.object(cal, "is_cn_trading_day", return_value=(False, "weekend")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertTrue(cal.skip_if_closed())
        self.assertIn("[CAL] holiday", out.getvalue())
        self.assertIn("reason=weekend", out.getvalue())


if __name__ == "__main__":
    unittest.main()
