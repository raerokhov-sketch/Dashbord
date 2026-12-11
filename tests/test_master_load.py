from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any

from dashboard.analytics import Appointment
from dashboard.discount_policy import master_load_percent
from dashboard.load_check import (
    LoadCheck,
    LoadWarning,
    MinuteInterval,
    build_load_check,
)
from dashboard.master_load import (
    EXPECTED_DAYS,
    MasterDayLoad,
    build_master_load,
)
from dashboard.shifts_check import (
    STATE_DAY_OFF,
    STATE_SHIFT,
    BusyInterval,
    ShiftInterval,
    ShiftsCheck,
    StaffShiftRow,
)

COMPANY = "78021"
TZ_NAME = "Europe/Moscow"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))


def shift_row(
    staff_id: str = "11",
    staff_name: str = "Анна",
    intervals: tuple[tuple[int, int], ...] = ((600, 1200),),
    breaks: tuple[BusyInterval, ...] | None = None,
    state: str = STATE_SHIFT,
    day: date = DAY,
) -> StaffShiftRow:
    return StaffShiftRow(
        day=day,
        staff_id=staff_id,
        staff_name=staff_name,
        state=state,
        intervals=tuple(
            ShiftInterval(start_minutes=start, end_minutes=end)
            for start, end in intervals
        ),
        busy=breaks,
    )


def shifts(*rows: StaffShiftRow, busy_included: bool = True) -> ShiftsCheck:
    return ShiftsCheck(
        company_id=COMPANY,
        timezone_name=TZ_NAME,
        days=DAYS,
        loaded_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
        rows=tuple(rows),
        technical_staff_ids=("1652036",),
        busy_included=busy_included,
        off_day_type_included=True,
    )


def appointment(
    record_id: str = "1",
    staff_id: str = "11",
    staff_name: str = "Анна",
    start: tuple[int, int] = (10, 0),
    minutes: float | None = 60,
    day: date = DAY,
) -> Appointment:
    return Appointment(
        record_id=record_id,
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=datetime(
            day.year, day.month, day.day, start[0], start[1], tzinfo=TZ
        ),
        duration_minutes=minutes,
        planned_revenue=0.0,
        service_ids=("501",),
        service_names=("Стрижка",),
    )


def load_check(shift_check: ShiftsCheck, appointments: list[Appointment]) -> LoadCheck:
    return build_load_check(
        company_id=COMPANY,
        shifts=shift_check,
        appointments=appointments,
    )


def master_load(shift_check: ShiftsCheck, appointments: list[Appointment]):
    return build_master_load(load_check(shift_check, appointments))


def only_row(result, staff_id: str = "11", day: date = DAY) -> MasterDayLoad:
    row = result.day_row(staff_id, day)
    assert row is not None
    return row


class FreeResourceTests(unittest.TestCase):
    def test_free_shift_has_resource(self) -> None:
        row = only_row(master_load(shifts(shift_row()), []))

        self.assertTrue(row.reliable)
        self.assertTrue(row.has_free_resource)
        self.assertFalse(row.fully_booked)
        self.assertEqual(row.available_minutes, 600)
        self.assertEqual(row.occupied_minutes, 0)
        self.assertEqual(row.free_minutes, 600)
        self.assertEqual(
            [(item.start_minutes, item.end_minutes) for item in row.free_intervals],
            [(600, 1200)],
        )
        self.assertEqual(row.load_percent, 0)
        self.assertEqual(row.effective_load_percent, 0.0)
        self.assertFalse(row.has_warnings)

    def test_fully_booked_day(self) -> None:
        row = only_row(master_load(shifts(shift_row()), [appointment(minutes=600)]))

        self.assertTrue(row.reliable)
        self.assertFalse(row.has_free_resource)
        self.assertTrue(row.fully_booked)
        self.assertEqual(row.free_minutes, 0)
        self.assertEqual(row.free_intervals, ())
        self.assertEqual(row.load_percent, 100)
        self.assertEqual(row.effective_load_percent, 100.0)
        self.assertEqual(row.free_intervals_count, 0)

    def test_partial_booking_keeps_both_free_intervals(self) -> None:
        row = only_row(
            master_load(shifts(shift_row()), [appointment(start=(14, 0), minutes=60)])
        )

        self.assertTrue(row.has_free_resource)
        self.assertFalse(row.fully_booked)
        self.assertEqual(row.occupied_minutes, 60)
        self.assertEqual(row.free_minutes, 540)
        self.assertEqual(row.free_intervals_count, 2)

    def test_several_work_intervals_keep_gap_out_of_free(self) -> None:
        row = only_row(
            master_load(
                shifts(shift_row(intervals=((600, 900), (1020, 1320)))),
                [appointment(start=(10, 0), minutes=60)],
            )
        )

        self.assertEqual(row.available_minutes, 600)
        self.assertEqual(row.free_minutes, 540)
        # Промежуток 15:00–17:00 остаётся вне свободного времени.
        self.assertEqual(
            [(item.start_minutes, item.end_minutes) for item in row.free_intervals],
            [(660, 900), (1020, 1320)],
        )


class UnreliableDayTests(unittest.TestCase):
    def test_unknown_duration_is_not_reported_as_free(self) -> None:
        row = only_row(master_load(shifts(shift_row()), [appointment(minutes=None)]))

        self.assertFalse(row.reliable)
        self.assertFalse(row.has_free_resource)
        self.assertFalse(row.fully_booked)
        self.assertIsNone(row.occupied_minutes)
        self.assertIsNone(row.free_minutes)
        self.assertIsNone(row.free_intervals)
        self.assertIsNone(row.effective_load_percent)
        self.assertEqual(row.free_intervals_count, 0)
        self.assertTrue(row.has_warnings)

    def test_missing_busy_source_is_not_reported_as_free(self) -> None:
        result = master_load(shifts(shift_row(), busy_included=False), [])
        row = only_row(result)

        self.assertFalse(row.reliable)
        self.assertIsNone(row.free_intervals)
        self.assertIsNone(row.free_minutes)
        self.assertFalse(row.has_free_resource)
        self.assertFalse(row.fully_booked)

    def test_zero_available_minutes_is_not_fully_booked(self) -> None:
        row = only_row(
            master_load(
                shifts(
                    shift_row(
                        intervals=((600, 660),),
                        breaks=(
                            BusyInterval(
                                entity_type="activity",
                                entity_id="9",
                                start_minutes=600,
                                end_minutes=660,
                            ),
                        ),
                    )
                ),
                [],
            )
        )

        self.assertTrue(row.reliable)
        self.assertEqual(row.available_minutes, 0)
        self.assertIsNone(row.load_percent)
        self.assertIsNone(row.effective_load_percent)
        # Нулевая смена — не «полностью расписан».
        self.assertFalse(row.fully_booked)
        self.assertFalse(row.has_free_resource)


class EffectiveLoadTests(unittest.TestCase):
    def test_effective_percent_matches_existing_policy(self) -> None:
        result = master_load(shifts(shift_row()), [appointment(start=(14, 0), minutes=90)])
        row = only_row(result)

        self.assertEqual(
            row.effective_load_percent,
            master_load_percent(
                row.load_percent, row.free_minutes, row.available_minutes
            ),
        )
        # 90 из 600 = 15%.
        self.assertEqual(row.load_percent, 15)
        self.assertAlmostEqual(row.effective_load_percent or 0.0, 15.0)

    def test_effective_percent_prefers_free_time_share(self) -> None:
        # Округлённый процент строки = 8, а доля свободного времени точнее.
        record = Appointment(
            record_id="1",
            staff_id="11",
            staff_name="Анна",
            starts_at=datetime(DAY.year, DAY.month, DAY.day, 10, 7, tzinfo=TZ),
            duration_minutes=45,
            planned_revenue=0.0,
            service_ids=("501",),
            service_names=("Стрижка",),
        )
        row = only_row(master_load(shifts(shift_row()), [record]))

        self.assertEqual(row.load_percent, 8)
        self.assertAlmostEqual(row.effective_load_percent or 0.0, 7.5)


class HorizonTests(unittest.TestCase):
    def test_three_days_are_present_and_no_extra_days(self) -> None:
        result = master_load(
            shifts(
                shift_row(day=DAYS[0]),
                shift_row(day=DAYS[1]),
                shift_row(day=DAYS[2]),
            ),
            [],
        )

        self.assertEqual(result.days, DAYS)
        self.assertEqual(len(result.days), EXPECTED_DAYS)
        self.assertEqual(len(result.rows), 3)
        self.assertEqual(result.notices, ())

    def test_staff_grouping_holds_all_three_days_in_order(self) -> None:
        result = master_load(
            shifts(
                shift_row(day=DAYS[2]),
                shift_row(day=DAYS[0]),
                shift_row(day=DAYS[1]),
            ),
            [],
        )

        days = [item.day for item in result.staff_days("11")]
        self.assertEqual(days, list(DAYS))
        self.assertEqual(result.staff_ids, ("11",))

    def test_row_outside_horizon_is_ignored_with_notice(self) -> None:
        outside = DAYS[2] + timedelta(days=1)
        result = build_master_load(
            LoadCheck(
                company_id=COMPANY,
                days=DAYS,
                rows=(
                    MasterDayLoad(
                        day=outside,
                        staff_id="11",
                        staff_name="Анна",
                        reliable=True,
                        available_minutes=600,
                        occupied_minutes=0,
                        free_minutes=600,
                        free_intervals=(MinuteInterval(600, 1200),),
                        load_percent=0,
                        effective_load_percent=0.0,
                        has_free_resource=True,
                        fully_booked=False,
                    ),
                ),
                technical_staff_ids=(),
                busy_included=True,
            )
        )

        self.assertEqual(result.rows, ())
        self.assertTrue(any("вне трёхдневного горизонта" in item for item in result.notices))

    def test_wrong_horizon_length_is_reported(self) -> None:
        result = build_master_load(
            LoadCheck(
                company_id=COMPANY,
                days=(DAY,),
                rows=(),
                technical_staff_ids=(),
                busy_included=True,
            )
        )

        self.assertTrue(any("вместо 3" in item for item in result.notices))


class MissingShiftTests(unittest.TestCase):
    def test_master_without_shift_row_has_no_entry(self) -> None:
        # День без строки в ответе — «неизвестно», а не выходной.
        result = master_load(shifts(shift_row(day=DAYS[0])), [])

        self.assertIsNone(result.day_row("11", DAYS[1]))
        self.assertIsNone(result.day_row("11", DAYS[2]))
        self.assertEqual([item.day for item in result.staff_days("11")], [DAYS[0]])

    def test_confirmed_day_off_master_is_absent(self) -> None:
        result = master_load(
            shifts(shift_row(state=STATE_DAY_OFF)), []
        )

        self.assertEqual(result.rows, ())
        self.assertEqual(result.staff_ids, ())

    def test_unknown_staff_has_no_row(self) -> None:
        result = master_load(shifts(shift_row()), [])

        self.assertIsNone(result.day_row("999", DAY))
        self.assertEqual(result.staff_days("999"), ())


class ReadOnlyTests(unittest.TestCase):
    def test_source_load_check_is_not_modified(self) -> None:
        source = load_check(shifts(shift_row()), [appointment(minutes=60)])
        before = (
            source.company_id,
            source.days,
            tuple(source.rows),
            source.technical_staff_ids,
            source.busy_included,
        )

        build_master_load(source)

        self.assertEqual(
            (
                source.company_id,
                source.days,
                tuple(source.rows),
                source.technical_staff_ids,
                source.busy_included,
            ),
            before,
        )

    def test_repeated_build_is_deterministic(self) -> None:
        source = load_check(shifts(shift_row()), [appointment(minutes=60)])
        moment = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)

        first = build_master_load(source, now=moment)
        second = build_master_load(source, now=moment)

        self.assertEqual(first, second)
        self.assertEqual(first.sourced_at, moment)

    def test_warnings_are_passed_through(self) -> None:
        result = master_load(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(start=(13, 0), minutes=60)],
        )
        row = only_row(result)

        self.assertTrue(row.warnings)
        self.assertTrue(all(isinstance(item, LoadWarning) for item in row.warnings))


if __name__ == "__main__":
    unittest.main()
