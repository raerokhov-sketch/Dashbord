from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any

from dashboard.analytics import Appointment
from dashboard.load_check import (
    LIMITATION_NOTICE,
    NO_DATA,
    NOT_CONFIRMED_FOR_RECOMMENDATIONS,
    WARNING_OUTSIDE_SHIFT,
    WARNING_OVERLAP,
    WARNING_UNKNOWN_DURATION,
    build_load_check,
    format_clock,
    format_minutes,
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
    service_ids: tuple[str, ...] = ("501",),
    day: date = DAY,
) -> Appointment:
    starts_at = datetime(
        day.year, day.month, day.day, start[0], start[1], tzinfo=TZ
    )
    return Appointment(
        record_id=record_id,
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=starts_at,
        duration_minutes=minutes,
        planned_revenue=0.0,
        service_ids=service_ids,
        service_names=("Стрижка",),
    )


def build(shift_check: ShiftsCheck, appointments: list[Appointment]):
    return build_load_check(
        company_id=COMPANY,
        shifts=shift_check,
        appointments=appointments,
    )


def only_row(result, staff_id: str = "11"):
    return next(row for row in result.rows if row.staff_id == staff_id)


class BasicLoadTests(unittest.TestCase):
    def test_empty_shift_is_fully_free(self) -> None:
        result = build(shifts(shift_row()), [])
        row = only_row(result)

        self.assertEqual(row.available_minutes, 600)
        self.assertEqual(row.occupied_minutes, 0)
        self.assertEqual(row.load_percent, 0)
        self.assertEqual(row.free_minutes, 600)
        self.assertEqual(
            [(item.start_minutes, item.end_minutes) for item in row.free_intervals],
            [(600, 1200)],
        )
        self.assertTrue(row.reliable)
        self.assertFalse(row.has_warnings)

    def test_fully_booked_shift(self) -> None:
        result = build(
            shifts(shift_row()),
            [appointment(minutes=600)],
        )
        row = only_row(result)

        self.assertEqual(row.available_minutes, 600)
        self.assertEqual(row.occupied_minutes, 600)
        self.assertEqual(row.load_percent, 100)
        self.assertEqual(row.free_intervals, ())
        self.assertEqual(row.free_minutes, 0)

    def test_partial_booking_percent(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(minutes=30)],
        )
        row = only_row(result)

        # 120 доступных минут, 30 занятых = 25%.
        self.assertEqual(row.available_minutes, 120)
        self.assertEqual(row.occupied_minutes, 30)
        self.assertEqual(row.load_percent, 25)

    def test_overlapping_appointments_are_counted_once(self) -> None:
        result = build(
            shifts(shift_row()),
            [
                appointment("1", start=(10, 0), minutes=60),
                appointment("2", start=(10, 30), minutes=60),
            ],
        )
        row = only_row(result)

        # 10:00–11:00 и 10:30–11:30 дают объединённые 90 минут, не 120.
        self.assertEqual(row.occupied_minutes, 90)
        self.assertEqual(row.load_percent, 15)
        kinds = [item.kind for item in row.warnings]
        self.assertIn(WARNING_OVERLAP, kinds)

    def test_several_work_intervals_keep_gap_unscheduled(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 900), (1020, 1320)))),
            [appointment(start=(10, 0), minutes=60)],
        )
        row = only_row(result)

        # 10:00–15:00 (300) + 17:00–22:00 (300) = 600 доступных минут.
        self.assertEqual(row.available_minutes, 600)
        self.assertEqual(row.occupied_minutes, 60)
        self.assertEqual(row.load_percent, 10)
        free = [(item.start_minutes, item.end_minutes) for item in row.free_intervals]
        # Промежуток 15:00–17:00 свободным не считается.
        self.assertEqual(free, [(660, 900), (1020, 1320)])
        self.assertEqual(row.free_minutes, 540)

    def test_confirmed_break_reduces_available_time(self) -> None:
        result = build(
            shifts(
                shift_row(
                    breaks=(
                        BusyInterval(
                            entity_type="activity",
                            entity_id="9",
                            start_minutes=720,
                            end_minutes=780,
                        ),
                    )
                )
            ),
            [],
        )
        row = only_row(result)

        # 600 - 60 перерыва = 540 доступных.
        self.assertEqual(row.available_minutes, 540)
        self.assertEqual(
            [(item.start_minutes, item.end_minutes) for item in row.breaks_applied],
            [(720, 780)],
        )
        self.assertEqual(
            [(item.start_minutes, item.end_minutes) for item in row.free_intervals],
            [(600, 720), (780, 1200)],
        )

    def test_break_overlapping_appointment_is_not_counted_twice(self) -> None:
        result = build(
            shifts(
                shift_row(
                    breaks=(
                        BusyInterval(
                            entity_type="activity",
                            entity_id="9",
                            start_minutes=600,
                            end_minutes=660,
                        ),
                    )
                )
            ),
            [appointment(start=(10, 0), minutes=60)],
        )
        row = only_row(result)

        self.assertEqual(row.available_minutes, 540)
        # Запись приходится на перерыв: занято 0 из 540 доступных.
        self.assertEqual(row.occupied_minutes, 0)
        self.assertEqual(row.load_percent, 0)


class UnknownDataTests(unittest.TestCase):
    def test_unknown_duration_makes_calculation_unreliable(self) -> None:
        result = build(
            shifts(shift_row()),
            [appointment("1", minutes=None)],
        )
        row = only_row(result)

        self.assertFalse(row.reliable)
        self.assertIsNone(row.occupied_minutes)
        self.assertIsNone(row.load_percent)
        self.assertIsNone(row.free_intervals)
        self.assertIsNone(row.free_minutes)
        self.assertIn(
            WARNING_UNKNOWN_DURATION,
            [item.kind for item in row.warnings],
        )
        self.assertEqual(result.count_unreliable(), 1)

    def test_zero_available_minutes_has_no_percent(self) -> None:
        # Смена полностью перекрыта перерывом: доступных минут 0.
        result = build(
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
        row = only_row(result)

        self.assertEqual(row.available_minutes, 0)
        self.assertIsNone(row.load_percent)
        self.assertTrue(row.reliable)

    def test_missing_busy_source_is_not_reported_as_free(self) -> None:
        result = build(shifts(shift_row(), busy_included=False), [])
        row = only_row(result)

        self.assertFalse(row.reliable)
        self.assertIsNone(row.occupied_minutes)
        self.assertIsNone(row.free_intervals)
        self.assertIsNone(row.load_percent)
        self.assertIn("не вернул", " ".join(result.notices))

    def test_appointment_outside_shift_warns(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(start=(13, 0), minutes=60)],
        )
        row = only_row(result)

        self.assertIn(
            WARNING_OUTSIDE_SHIFT,
            [item.kind for item in row.warnings],
        )
        # Занятость вне смены не увеличивает занятые минуты.
        self.assertEqual(row.occupied_minutes, 0)
        self.assertEqual(row.available_minutes, 120)

    def test_appointment_partially_outside_shift_is_clipped(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 660),))),
            [appointment(start=(10, 30), minutes=60)],
        )
        row = only_row(result)

        # 10:30–11:30 против смены 10:00–11:00: внутри только 30 минут.
        self.assertEqual(row.occupied_minutes, 30)
        self.assertEqual(row.load_percent, 50)
        self.assertIn(
            WARNING_OUTSIDE_SHIFT,
            [item.kind for item in row.warnings],
        )


class GridIndependenceTests(unittest.TestCase):
    def test_minutes_do_not_depend_on_slot_step(self) -> None:
        # Тот же интервал с записью 10:07–10:52 (45 минут, не кратно шагу).
        record_start = datetime(DAY.year, DAY.month, DAY.day, 10, 7, tzinfo=TZ)
        record = Appointment(
            record_id="1",
            staff_id="11",
            staff_name="Анна",
            starts_at=record_start,
            duration_minutes=45,
            planned_revenue=0.0,
            service_ids=("501",),
            service_names=("Стрижка",),
        )

        result = build(shifts(shift_row()), [record])
        row = only_row(result)

        # Шаг начала записи вообще не участвует: 45 минут как есть.
        self.assertEqual(row.occupied_minutes, 45)
        self.assertEqual(row.available_minutes, 600)
        self.assertEqual(row.load_percent, 8)
        self.assertEqual(
            [(item.start_minutes, item.end_minutes) for item in row.free_intervals],
            [(600, 607), (652, 1200)],
        )

    def test_seconds_are_preserved(self) -> None:
        record = Appointment(
            record_id="1",
            staff_id="11",
            staff_name="Анна",
            starts_at=datetime(DAY.year, DAY.month, DAY.day, 10, 0, 30, tzinfo=TZ),
            duration_minutes=29.5,
            planned_revenue=0.0,
            service_ids=("501",),
            service_names=("Стрижка",),
        )

        row = only_row(build(shifts(shift_row()), [record]))

        self.assertEqual(row.occupied_minutes, 29.5)
        self.assertEqual(row.free_minutes, 570.5)
        # Секунды не округляются: 10:00–10:00:30 и 10:30–20:00.
        first, second = row.free_intervals
        self.assertEqual(format_clock(first.start_minutes), "10:00")
        self.assertEqual(format_clock(first.end_minutes), "10:00:30")
        self.assertEqual(format_clock(second.start_minutes), "10:30")

    def test_format_helpers_do_not_round_minutes(self) -> None:
        self.assertEqual(format_clock(607.5), "10:07:30")
        self.assertEqual(format_clock(600), "10:00")
        self.assertEqual(format_minutes(90), "90")
        self.assertEqual(format_minutes(90.5), "90,5")
        self.assertEqual(format_minutes(None), NO_DATA)


class FilteringTests(unittest.TestCase):
    def test_only_confirmed_shifts_are_shown(self) -> None:
        result = build(
            shifts(
                shift_row("11", "Анна", ((600, 1200),)),
                shift_row("12", "Борис", state=STATE_DAY_OFF),
            ),
            [],
        )

        self.assertEqual([row.staff_id for row in result.rows], ["11"])

    def test_technical_staff_is_excluded_from_table_only(self) -> None:
        appointments = [
            appointment("1", staff_id="11"),
            appointment("2", staff_id="1652036", staff_name="Предварительная запись"),
        ]
        result = build(
            shifts(
                shift_row("11", "Анна"),
                shift_row("1652036", "Предварительная запись", ((0, 1440),)),
            ),
            appointments,
        )

        self.assertEqual([row.staff_id for row in result.rows], ["11"])
        self.assertEqual(result.technical_staff_ids, ("1652036",))
        # Исходный список записей не изменён.
        self.assertEqual([item.record_id for item in appointments], ["1", "2"])
        self.assertEqual(only_row(result).occupied_minutes, 60)

    def test_notices_state_the_source_limitation(self) -> None:
        result = build(shifts(shift_row()), [])

        self.assertIn(LIMITATION_NOTICE, result.notices)
        self.assertIn(NOT_CONFIRMED_FOR_RECOMMENDATIONS, result.notices)

    def test_day_filter_keeps_rows_per_day(self) -> None:
        result = build(
            shifts(
                shift_row("11", day=DAY),
                shift_row("11", day=DAY + timedelta(days=1)),
            ),
            [],
        )

        self.assertEqual(len(result.rows), 2)
        self.assertEqual({row.day for row in result.rows}, {DAY, DAY + timedelta(days=1)})


if __name__ == "__main__":
    unittest.main()
