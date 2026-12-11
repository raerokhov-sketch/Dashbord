from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from dashboard.branch_settings import (
    DEFAULT_DAY_END_MINUTES,
    DEFAULT_DAY_START_MINUTES,
    DEFAULT_SLOT_STEP_MINUTES,
    SLOT_STEP_OPTIONS,
    BranchSettings,
    BranchSettingsError,
    BranchSettingsStore,
    build_settings,
    describe_out_of_range,
    find_out_of_range,
    format_time_of_day,
    parse_time_of_day,
    validate_settings,
)


class BranchSettingsDefaultsTests(unittest.TestCase):
    def test_defaults_are_ten_to_twenty_two_and_fifteen_minutes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            settings = BranchSettingsStore(Path(temporary) / "s.sqlite3").load("78021")

        self.assertEqual(settings.day_start, "10:00")
        self.assertEqual(settings.day_end, "22:00")
        self.assertEqual(settings.slot_step_minutes, 15)
        self.assertEqual(settings.day_start_minutes, DEFAULT_DAY_START_MINUTES)
        self.assertEqual(settings.day_end_minutes, DEFAULT_DAY_END_MINUTES)
        self.assertEqual(settings.window_minutes, 12 * 60)
        self.assertIsNone(settings.updated_at)

    def test_defaults_are_used_by_build_settings(self) -> None:
        settings = build_settings("78021")

        self.assertEqual(settings.day_start, "10:00")
        self.assertEqual(settings.day_end, "22:00")
        self.assertEqual(settings.slot_step_minutes, DEFAULT_SLOT_STEP_MINUTES)

    def test_slot_step_options_are_five_ten_fifteen_thirty(self) -> None:
        self.assertEqual(SLOT_STEP_OPTIONS, (5, 10, 15, 30))


class BranchSettingsValidationTests(unittest.TestCase):
    def test_start_must_be_before_end(self) -> None:
        with self.assertRaisesRegex(BranchSettingsError, "раньше окончания"):
            build_settings("78021", day_start="22:00", day_end="10:00")

    def test_equal_bounds_are_rejected(self) -> None:
        with self.assertRaisesRegex(BranchSettingsError, "раньше окончания"):
            build_settings("78021", day_start="12:00", day_end="12:00")

    def test_night_shift_across_midnight_is_not_supported(self) -> None:
        with self.assertRaisesRegex(BranchSettingsError, "через полночь"):
            build_settings("78021", day_start="20:00", day_end="02:00")

    def test_invalid_time_format_is_rejected(self) -> None:
        for value in ("25:00", "10:60", "десять", "", "10"):
            with self.subTest(value=value):
                with self.assertRaises(BranchSettingsError):
                    build_settings("78021", day_start=value)

    def test_unlisted_slot_step_is_rejected(self) -> None:
        for value in (7, 20, 60, 0, -15):
            with self.subTest(value=value):
                with self.assertRaisesRegex(BranchSettingsError, "шаг начала записи"):
                    build_settings("78021", slot_step_minutes=value)

    def test_allowed_slot_steps_are_accepted(self) -> None:
        for value in SLOT_STEP_OPTIONS:
            with self.subTest(value=value):
                self.assertEqual(
                    build_settings("78021", slot_step_minutes=value).slot_step_minutes,
                    value,
                )

    def test_minutes_outside_day_are_rejected(self) -> None:
        with self.assertRaisesRegex(BranchSettingsError, "диапазона"):
            validate_settings(
                day_start_minutes=-30,
                day_end_minutes=600,
                slot_step_minutes=15,
            )
        with self.assertRaisesRegex(BranchSettingsError, "диапазона"):
            validate_settings(
                day_start_minutes=600,
                day_end_minutes=24 * 60 + 30,
                slot_step_minutes=15,
            )

    def test_time_parsing_roundtrip(self) -> None:
        self.assertEqual(parse_time_of_day("10:00"), 600)
        self.assertEqual(parse_time_of_day("10:00:00"), 600)
        self.assertEqual(parse_time_of_day("00:00"), 0)
        self.assertEqual(parse_time_of_day("24:00"), 24 * 60)
        self.assertEqual(format_time_of_day(600), "10:00")
        self.assertEqual(format_time_of_day(0), "00:00")


class BranchSettingsPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary.name) / "settings.sqlite3"
        self.addCleanup(self._temporary.cleanup)

    def test_settings_survive_reopening(self) -> None:
        BranchSettingsStore(self.path).save(
            BranchSettings(
                company_id="78021",
                day_start_minutes=9 * 60,
                day_end_minutes=21 * 60,
                slot_step_minutes=30,
            )
        )

        reopened = BranchSettingsStore(self.path).load("78021")

        self.assertEqual(reopened.day_start, "09:00")
        self.assertEqual(reopened.day_end, "21:00")
        self.assertEqual(reopened.slot_step_minutes, 30)
        self.assertIsNotNone(reopened.updated_at)

    def test_branches_are_independent(self) -> None:
        store = BranchSettingsStore(self.path)
        store.save(
            BranchSettings(
                company_id="78021",
                day_start_minutes=9 * 60,
                day_end_minutes=20 * 60,
                slot_step_minutes=10,
            )
        )

        other = store.load("20202")

        self.assertEqual(other.company_id, "20202")
        self.assertEqual(other.day_start, "10:00")
        self.assertEqual(other.day_end, "22:00")
        self.assertEqual(other.slot_step_minutes, 15)

        store.save(
            BranchSettings(
                company_id="20202",
                day_start_minutes=11 * 60,
                day_end_minutes=19 * 60,
                slot_step_minutes=5,
            )
        )

        first = store.load("78021")
        second = store.load("20202")
        self.assertEqual(first.day_start, "09:00")
        self.assertEqual(first.day_end, "20:00")
        self.assertEqual(first.slot_step_minutes, 10)
        self.assertEqual(second.day_start, "11:00")
        self.assertEqual(second.day_end, "19:00")
        self.assertEqual(second.slot_step_minutes, 5)

    def test_updating_one_branch_does_not_touch_another(self) -> None:
        store = BranchSettingsStore(self.path)
        store.save(
            BranchSettings(
                company_id="78021",
                day_start_minutes=8 * 60,
                day_end_minutes=18 * 60,
                slot_step_minutes=15,
            )
        )
        store.save(
            BranchSettings(
                company_id="78021",
                day_start_minutes=10 * 60,
                day_end_minutes=22 * 60,
                slot_step_minutes=15,
            )
        )

        updated = store.load("78021")
        self.assertEqual(updated.day_start, "10:00")
        self.assertEqual(updated.day_end, "22:00")

    def test_save_rejects_invalid_range(self) -> None:
        store = BranchSettingsStore(self.path)

        with self.assertRaises(BranchSettingsError):
            store.save(
                BranchSettings(
                    company_id="78021",
                    day_start_minutes=22 * 60,
                    day_end_minutes=10 * 60,
                )
            )
        # Невалидные данные не попали в базу: остались значения по умолчанию.
        self.assertEqual(store.load("78021").day_start, "10:00")

    def test_corrupted_stored_values_are_reported(self) -> None:
        import sqlite3

        store = BranchSettingsStore(self.path)
        store.initialize()
        connection = sqlite3.connect(self.path)
        connection.execute(
            "INSERT INTO branch_settings (company_id, day_start_minutes,"
            " day_end_minutes, slot_step_minutes, updated_at)"
            " VALUES ('78021', 1320, 600, 15, '2026-10-31T00:00:00+00:00')"
        )
        connection.commit()
        connection.close()

        with self.assertRaisesRegex(BranchSettingsError, "некорректны"):
            store.load("78021")


class OutOfRangeTests(unittest.TestCase):
    def settings(self, start: int, end: int) -> BranchSettings:
        return BranchSettings(
            company_id="78021",
            day_start_minutes=start,
            day_end_minutes=end,
        )

    def test_shift_inside_window_has_no_findings(self) -> None:
        findings = find_out_of_range(
            self.settings(10 * 60, 22 * 60),
            shifts=[("Анна", 10 * 60, 22 * 60)],
        )

        self.assertEqual(findings, ())
        self.assertIsNone(describe_out_of_range(self.settings(600, 1320), findings))

    def test_shift_outside_window_is_reported_without_changing_it(self) -> None:
        shifts = [("Анна", 9 * 60, 23 * 60)]
        findings = find_out_of_range(self.settings(10 * 60, 22 * 60), shifts=shifts)

        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].kind, "shift")
        self.assertEqual(findings[0].interval, "09:00–23:00")
        # Исходный интервал не изменился.
        self.assertEqual(shifts, [("Анна", 9 * 60, 23 * 60)])
        message = describe_out_of_range(self.settings(10 * 60, 22 * 60), findings)
        self.assertIn("Вне часов салона 10:00–22:00", message)
        self.assertIn("не изменены", message)

    def test_appointment_outside_window_is_reported(self) -> None:
        findings = find_out_of_range(
            self.settings(10 * 60, 22 * 60),
            appointments=[("Борис", 8 * 60, 9 * 60)],
        )

        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].kind, "appointment")
        self.assertIn("записей 1", describe_out_of_range(self.settings(600, 1320), findings))

    def test_message_lists_at_most_three_examples(self) -> None:
        findings = find_out_of_range(
            self.settings(10 * 60, 22 * 60),
            shifts=[
                ("Анна", 8 * 60, 9 * 60),
                ("Борис", 8 * 60, 9 * 60),
                ("Вера", 8 * 60, 9 * 60),
                ("Глеб", 8 * 60, 9 * 60),
            ],
        )
        message = describe_out_of_range(self.settings(10 * 60, 22 * 60), findings)

        self.assertIn("смен 4", message)
        self.assertIn("и ещё 1", message)


if __name__ == "__main__":
    unittest.main()
