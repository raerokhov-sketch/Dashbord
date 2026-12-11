from __future__ import annotations

import unittest
from datetime import date
from typing import Any
from unittest.mock import patch

import export_yclients

from dashboard.shifts_check import (
    STATE_DAY_OFF,
    STATE_SHIFT,
    STATE_UNKNOWN,
    ShiftsCheckError,
    StaffShiftRow,
    build_shifts_check,
    fetch_staff_schedule,
    load_shifts_check,
    parse_clock,
)

COMPANY = "78021"
TZ = "Europe/Moscow"
DAYS = (date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2))

STAFF = [
    {"id": 11, "name": "Анна"},
    {"id": 12, "name": "Борис"},
    {"id": 1652036, "name": "Предварительная запись"},
]


def schedule_row(
    staff_id: int,
    day: str,
    slots: list[tuple[str, str]] | None = None,
    *,
    busy: list[dict[str, object]] | None = None,
    off_day_type: object = None,
) -> dict[str, object]:
    row: dict[str, Any] = {
        "staff_id": staff_id,
        "date": day,
        "slots": [
            {"from": start, "to": end} for start, end in (slots or [])
        ],
        "off_day_type": off_day_type,
    }
    if busy is not None:
        row["busy_intervals"] = busy
    return row


def record_busy(start: str, end: str, entity_id: object = 1) -> dict[str, object]:
    return {
        "entity_type": "record",
        "entity_id": entity_id,
        "from": start,
        "to": end,
    }


def build(schedule_rows, staff=STAFF, days=DAYS):
    return build_shifts_check(
        company_id=COMPANY,
        days=days,
        staff=staff,
        schedule_rows=schedule_rows,
        timezone_name=TZ,
    )


def rows_by_key(check) -> dict[tuple[str, date], StaffShiftRow]:
    return {(row.staff_id, row.day): row for row in check.rows}


class ShiftParsingTests(unittest.TestCase):
    def test_clock_parsing_accepts_hours_minutes_and_seconds(self) -> None:
        self.assertEqual(parse_clock("10:00"), 600)
        self.assertEqual(parse_clock("10:00:00"), 600)
        self.assertEqual(parse_clock("24:00"), 1440)
        self.assertIsNone(parse_clock("10:00:60"))
        self.assertIsNone(parse_clock("25:00"))
        self.assertIsNone(parse_clock(""))
        self.assertIsNone(parse_clock(None))
        self.assertIsNone(parse_clock("десять"))

    def test_shift_without_records_has_full_duration_and_no_breaks(self) -> None:
        check = build(
            [schedule_row(11, "2026-10-31", [("10:00", "20:00")], busy=[])],
            staff=[{"id": 11, "name": "Анна"}],
        )
        row = rows_by_key(check)[("11", date(2026, 10, 31))]

        self.assertEqual(row.state, STATE_SHIFT)
        self.assertEqual(row.shift_minutes, 600)
        self.assertEqual(row.breaks, ())
        self.assertIsNone(row.note)

    def test_fully_busy_shift_keeps_working_interval(self) -> None:
        # Смена целиком занята записями: рабочие интервалы из ответа не режем,
        # занятость записями не вычитается и не превращается в перерыв.
        check = build(
            [
                schedule_row(
                    11,
                    "2026-10-31",
                    [("10:00", "12:00")],
                    busy=[record_busy("10:00:00", "11:00:00"),
                          record_busy("11:00:00", "12:00:00")],
                )
            ],
            staff=[{"id": 11, "name": "Анна"}],
        )
        row = rows_by_key(check)[("11", date(2026, 10, 31))]

        self.assertEqual(row.state, STATE_SHIFT)
        self.assertEqual(row.shift_minutes, 120)
        self.assertEqual(row.breaks, ())
        self.assertEqual(len(row.busy or ()), 2)

    def test_several_working_intervals_are_kept_separately(self) -> None:
        check = build(
            [
                schedule_row(
                    11,
                    "2026-10-31",
                    [("10:00", "15:00"), ("17:30", "22:00")],
                    busy=[record_busy("12:00:00", "13:00:00")],
                )
            ],
            staff=[{"id": 11, "name": "Анна"}],
        )
        row = rows_by_key(check)[("11", date(2026, 10, 31))]

        self.assertEqual(
            [(item.start_minutes, item.end_minutes) for item in row.intervals],
            [(600, 900), (1050, 1320)],
        )
        self.assertEqual(row.shift_minutes, 570)
        self.assertEqual(row.breaks, ())

    def test_row_without_intervals_is_confirmed_day_off(self) -> None:
        check = build(
            [schedule_row(11, "2026-10-31", [], off_day_type=3)],
            staff=[{"id": 11, "name": "Анна"}],
            days=(date(2026, 10, 31),),
        )
        row = rows_by_key(check)[("11", date(2026, 10, 31))]

        self.assertEqual(row.state, STATE_DAY_OFF)
        self.assertIsNone(row.shift_minutes)
        self.assertEqual(row.off_day_type, "3")
        self.assertIn("без рабочих интервалов", row.note or "")

    def test_missing_row_is_unknown_not_day_off(self) -> None:
        check = build([], staff=[{"id": 11, "name": "Анна"}],
                      days=(date(2026, 10, 31),))
        row = rows_by_key(check)[("11", date(2026, 10, 31))]

        self.assertEqual(row.state, STATE_UNKNOWN)
        self.assertIsNone(row.shift_minutes)
        self.assertIsNone(row.busy)
        self.assertIsNone(row.breaks)
        self.assertIn("не подтверждено", row.note or "")

    def test_breaks_come_only_from_non_record_busy_intervals(self) -> None:
        check = build(
            [
                schedule_row(
                    11,
                    "2026-10-31",
                    [("10:00", "22:00")],
                    busy=[
                        record_busy("11:00:00", "12:00:00", 1),
                        {
                            "entity_type": "activity",
                            "entity_id": 2,
                            "from": "15:00:00",
                            "to": "16:00:00",
                        },
                    ],
                )
            ],
            staff=[{"id": 11, "name": "Анна"}],
        )
        row = rows_by_key(check)[("11", date(2026, 10, 31))]

        self.assertEqual(
            [
                (item.entity_type, item.start_minutes, item.end_minutes)
                for item in (row.breaks or ())
            ],
            [("activity", 900, 960)],
        )

    def test_busy_not_returned_is_no_data_not_empty_breaks(self) -> None:
        check = build(
            [schedule_row(11, "2026-10-31", [("10:00", "20:00")])],
            staff=[{"id": 11, "name": "Анна"}],
            days=(date(2026, 10, 31),),
        )
        row = rows_by_key(check)[("11", date(2026, 10, 31))]

        self.assertIsNone(row.busy)
        self.assertIsNone(row.breaks)

    def test_null_busy_is_no_data_not_a_parse_error(self) -> None:
        row = schedule_row(11, "2026-10-31", [("10:00", "20:00")])
        row["busy_intervals"] = None
        check = build([row], staff=[{"id": 11, "name": "Анна"}],
                      days=(date(2026, 10, 31),))

        self.assertIsNone(rows_by_key(check)[("11", date(2026, 10, 31))].busy)

    def test_non_list_busy_is_an_error(self) -> None:
        row = schedule_row(11, "2026-10-31", [("10:00", "20:00")])
        row["busy_intervals"] = "нет"
        with self.assertRaisesRegex(ShiftsCheckError, "интервалами занятости"):
            build([row], staff=[{"id": 11, "name": "Анна"}],
                  days=(date(2026, 10, 31),))


class ShiftsCheckTechnicalStaffTests(unittest.TestCase):
    def test_technical_staff_is_excluded_and_visits_untouched(self) -> None:
        rows = [
            schedule_row(11, "2026-10-31", [("10:00", "20:00")]),
            schedule_row(1652036, "2026-10-31", [("10:00", "22:00")]),
        ]
        check = build(rows)

        self.assertEqual(
            {row.staff_id for row in check.rows},
            {"11", "12"},
        )
        self.assertEqual(check.technical_staff_ids, ("1652036",))
        # Исходные строки ответа не изменяются.
        self.assertEqual([item["staff_id"] for item in rows], [11, 1652036])
        self.assertEqual(len(rows[1]["slots"] or ()), 1)  # type: ignore[arg-type]

    def test_all_staff_and_days_produce_full_grid(self) -> None:
        check = build([])

        self.assertEqual(len(check.rows), 2 * 3)
        self.assertEqual(check.count(STATE_UNKNOWN), 6)


class ShiftsCheckSourceTests(unittest.TestCase):
    def test_missing_rows_counter_is_partial_answer(self) -> None:
        with (
            patch.object(export_yclients, "load_config", return_value={
                "partner_token": "p", "user_token": "u",
            }),
            patch.object(export_yclients, "build_session", return_value=object()),
            patch.object(
                export_yclients,
                "api_get",
                return_value={"success": True, "data": [], "meta": []},
            ),
        ):
            with self.assertRaisesRegex(ShiftsCheckError, "нет количества строк"):
                fetch_staff_schedule(object(), COMPANY, DAYS[0], DAYS[-1])

    def test_meta_count_mismatch_is_partial_answer(self) -> None:
        with patch.object(
            export_yclients,
            "api_get",
            return_value={
                "success": True,
                "data": [schedule_row(11, "2026-10-31", [("10:00", "20:00")])],
                "meta": {"count": 2},
            },
        ):
            with self.assertRaisesRegex(ShiftsCheckError, "Неполный ответ графиков"):
                fetch_staff_schedule(object(), COMPANY, DAYS[0], DAYS[-1])

    def test_api_error_is_raised_not_empty_schedule(self) -> None:
        with patch.object(
            export_yclients,
            "api_get",
            side_effect=export_yclients.YClientsError(
                "HTTP 403 при запросе /company/78021/staff/schedule"
            ),
        ):
            with self.assertRaisesRegex(ShiftsCheckError, "HTTP 403"):
                fetch_staff_schedule(object(), COMPANY, DAYS[0], DAYS[-1])

    def test_documented_method_and_params(self) -> None:
        captured: dict[str, Any] = {}

        def api_get(session, path, params=None):  # noqa: ANN001, ARG001
            captured["path"] = path
            captured["params"] = dict(params or {})
            return {
                "success": True,
                "data": [schedule_row(11, "2026-10-31", [("10:00", "20:00")])],
                "meta": {"count": 1},
            }

        with patch.object(export_yclients, "api_get", side_effect=api_get):
            fetch_staff_schedule(object(), COMPANY, DAYS[0], DAYS[-1])

        self.assertEqual(captured["path"], "/company/78021/staff/schedule")
        self.assertEqual(captured["params"]["start_date"], "2026-10-31")
        self.assertEqual(captured["params"]["end_date"], "2026-11-02")
        self.assertEqual(
            captured["params"]["include[]"],
            ["busy_intervals", "off_day_type"],
        )

    def test_duplicate_row_is_an_error(self) -> None:
        with self.assertRaisesRegex(ShiftsCheckError, "повторную строку"):
            build(
                [
                    schedule_row(11, "2026-10-31", [("10:00", "20:00")]),
                    schedule_row(11, "2026-10-31", [("11:00", "20:00")]),
                ]
            )

    def test_malformed_interval_is_an_error(self) -> None:
        with self.assertRaisesRegex(ShiftsCheckError, "границы рабочего интервала"):
            build([schedule_row(11, "2026-10-31", [("20:00", "10:00")])])

    def test_slots_must_be_a_list(self) -> None:
        row = schedule_row(11, "2026-10-31", [])
        row["slots"] = None
        with self.assertRaisesRegex(ShiftsCheckError, "без списка интервалов"):
            build([row])

    def test_load_uses_existing_client_and_three_branch_days(self) -> None:
        requested: list[dict[str, Any]] = []

        def api_get(session, path, params=None):  # noqa: ANN001, ARG001
            requested.append({"path": path, **dict(params or {})})
            return {
                "success": True,
                "data": [schedule_row(11, "2026-10-31", [("10:00", "20:00")])],
                "meta": {"count": 1},
            }

        with (
            patch.object(export_yclients, "load_config", return_value={
                "partner_token": "p", "user_token": "u",
            }),
            patch.object(export_yclients, "build_session", return_value=object()),
            patch.object(export_yclients, "fetch_all_staff", return_value=STAFF),
            patch("dashboard.shifts_check.yclients.api_get", side_effect=api_get),
            patch(
                "dashboard.yclients_data.fetch_company_timezones",
                return_value={COMPANY: TZ},
            ),
            patch(
                "dashboard.shifts_check.branch_days",
                return_value=DAYS,
            ),
        ):
            check = load_shifts_check(COMPANY)

        self.assertEqual([item["path"] for item in requested],
                         ["/company/78021/staff/schedule"])
        self.assertEqual(requested[0]["start_date"], "2026-10-31")
        self.assertEqual(requested[0]["end_date"], "2026-11-02")
        self.assertEqual(check.days, DAYS)
        self.assertIsNotNone(check.loaded_at)
        self.assertEqual(rows_by_key(check)[("11", DAYS[0])].state, STATE_SHIFT)

    def test_unknown_timezone_is_an_error(self) -> None:
        with self.assertRaisesRegex(ShiftsCheckError, "часовой пояс"):
            build_shifts_check(
                company_id=COMPANY,
                days=DAYS,
                staff=STAFF,
                schedule_rows=[],
                timezone_name="Mars/Olympus",
            )


if __name__ == "__main__":
    unittest.main()
