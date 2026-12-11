from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import export_yclients

from dashboard.records_check import (
    NO_DATA,
    RecordsCheckError,
    branch_days,
    build_records_check,
    load_records_check,
    technical_staff_ids,
)

STAFF = [
    {"id": 11, "name": "Анна"},
    {"id": 12, "name": "Борис"},
    {"id": 1652036, "name": "Предварительная запись"},
]

COMPANY = "78021"
TZ = "Europe/Moscow"


def record(
    record_id: int,
    starts_at: str,
    *,
    staff_id: int = 11,
    client_id: int | None = 5001,
    seance_length: int | None = 3600,
    services: list[dict[str, object]] | None = None,
    cost: object = None,
    attendance: int | None = 1,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": record_id,
        "datetime": starts_at,
        "staff_id": staff_id,
        "seance_length": seance_length,
        "services": services if services is not None else [{"id": 501, "title": "Стрижка"}],
        "attendance": attendance,
    }
    if client_id is not None:
        payload["client_id"] = client_id
    if cost is not None:
        payload["cost"] = cost
    return payload


def build(records, days=(date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2))):
    return build_records_check(
        company_id=COMPANY,
        days=days,
        records=records,
        staff=STAFF,
        timezone_name=TZ,
    )


class RecordsCheckDayBoundsTests(unittest.TestCase):
    def test_three_days_include_only_records_inside_branch_dates(self) -> None:
        check = build(
            [
                record(1, "2026-10-31T00:00:00+03:00"),
                record(2, "2026-10-31T23:59:00+03:00"),
                record(3, "2026-11-02T23:59:00+03:00"),
                record(4, "2026-10-30T23:59:00+03:00"),
                record(5, "2026-11-03T00:00:00+03:00"),
            ]
        )

        self.assertEqual([row.record_id for row in check.rows], ["1", "2", "3"])
        self.assertEqual(
            [row.day for row in check.rows],
            [date(2026, 10, 31), date(2026, 10, 31), date(2026, 11, 2)],
        )

    def test_utc_timestamps_are_split_by_branch_timezone(self) -> None:
        # 21:30 UTC 30.10 = 00:30 31.10 по Москве; 21:30 UTC 02.11 = 00:30 03.11.
        check = build(
            [
                record(1, "2026-10-30T21:30:00+00:00"),
                record(2, "2026-11-02T21:30:00+00:00"),
            ]
        )

        self.assertEqual([row.record_id for row in check.rows], ["1"])
        self.assertEqual(check.rows[0].day, date(2026, 10, 31))
        self.assertEqual(check.rows[0].starts_at.strftime("%H:%M"), "00:30")

    def test_days_are_three_consecutive_dates_from_branch_today(self) -> None:
        self.assertEqual(
            branch_days(date(2026, 10, 31), TZ),
            (date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)),
        )
        # 22:30 UTC 31.10 = 01:30 01.11 по Москве, поэтому «сегодня» уже 1 ноября.
        with patch("dashboard.records_check.datetime") as fake_datetime:
            fake_datetime.now.side_effect = lambda tz=None: datetime(
                2026, 10, 31, 22, 30, tzinfo=timezone.utc
            ).astimezone(tz)
            self.assertEqual(
                branch_days(None, TZ),
                (date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)),
            )


class RecordsCheckTableTests(unittest.TestCase):
    def test_uses_actual_record_duration(self) -> None:
        check = build(
            [
                record(1, "2026-10-31T10:00:00+03:00", seance_length=5400),
                # Длительность записи не задана; у услуг тоже нет — норматив не подставляем.
                record(
                    2,
                    "2026-10-31T12:00:00+03:00",
                    seance_length=None,
                    services=[{"id": 501, "title": "Стрижка"}],
                ),
                # Длительность записи не задана, но все услуги записи её содержат.
                record(
                    3,
                    "2026-10-31T14:00:00+03:00",
                    seance_length=None,
                    services=[
                        {"id": 501, "title": "Стрижка", "seance_length": 1800},
                        {"id": 502, "title": "Укладка", "seance_length": 900},
                    ],
                ),
            ]
        )
        rows = {row.record_id: row for row in check.rows}

        self.assertEqual(rows["1"].duration_minutes, 90)
        self.assertEqual(rows["1"].ends_at.strftime("%H:%M"), "11:30")
        self.assertIsNone(rows["2"].duration_minutes)
        self.assertIsNone(rows["2"].ends_at)
        self.assertEqual(rows["3"].duration_minutes, 45)
        self.assertEqual(rows["3"].ends_at.strftime("%H:%M"), "14:45")

    def test_row_has_required_fields_and_no_client_personal_data(self) -> None:
        check = build(
            [
                record(
                    77,
                    "2026-10-31T10:00:00+03:00",
                    client_id=4242,
                    cost=2500,
                    services=[{"id": 501, "title": "Стрижка"}],
                )
            ]
        )
        row = check.rows[0]

        self.assertEqual(row.record_id, "77")
        self.assertEqual(row.staff_name, "Анна")
        self.assertEqual(row.client_id, "4242")
        self.assertEqual(row.services, "Стрижка")
        self.assertEqual(row.starts_at.strftime("%H:%M"), "10:00")
        self.assertEqual(row.ends_at.strftime("%H:%M"), "11:00")
        self.assertEqual(row.duration_minutes, 60)
        self.assertEqual(row.amount, 2500)
        self.assertEqual(row.status, "Состоялся")

    def test_amount_falls_back_to_service_costs(self) -> None:
        check = build(
            [
                record(
                    1,
                    "2026-10-31T10:00:00+03:00",
                    services=[
                        {"id": 501, "title": "Стрижка", "cost": 1000},
                        {"id": 502, "title": "Укладка", "cost": 500},
                    ],
                )
            ]
        )

        self.assertEqual(check.rows[0].amount, 1500)

    def test_missing_amount_and_client_are_no_data(self) -> None:
        check = build([record(1, "2026-10-31T10:00:00+03:00", client_id=None)])
        row = check.rows[0]

        self.assertIsNone(row.amount)
        self.assertIsNone(row.client_id)


class RecordsCheckTechnicalStaffTests(unittest.TestCase):
    def test_technical_staff_is_excluded_from_table_only(self) -> None:
        records = [
            record(1, "2026-10-31T10:00:00+03:00", staff_id=11),
            record(2, "2026-10-31T10:00:00+03:00", staff_id=1652036),
        ]
        check = build(records)

        self.assertEqual([row.record_id for row in check.rows], ["1"])
        self.assertEqual(check.technical_staff_ids, ("1652036",))
        # Исходные записи не изменяются.
        self.assertEqual([item["id"] for item in records], [1, 2])

    def test_technical_staff_detected_by_name_only(self) -> None:
        self.assertEqual(
            technical_staff_ids(
                [
                    {"id": 5, "name": "Предварительная запись"},
                    {"id": 6, "name": "  предварительная   ЗАПИСЬ "},
                    {"id": 7, "name": "Анна"},
                    {"id": None, "name": "Предварительная запись"},
                ]
            ),
            {"5", "6"},
        )


class RecordsCheckPaginationAndErrorsTests(unittest.TestCase):
    def test_load_reads_three_days_through_existing_loader_all_pages(self) -> None:
        pages = [
            {"data": [record(1, "2026-10-31T10:00:00+03:00"), record(2, "2026-11-01T10:00:00+03:00")],
             "meta": {"total_count": 3}},
            {"data": [record(3, "2026-11-02T10:00:00+03:00")], "meta": {"total_count": 3}},
        ]
        requests: list[dict[str, object]] = []

        def api_get(session, path, params=None):  # noqa: ANN001, ARG001
            if path.startswith("/company/"):
                return {"data": {"timezone_name": TZ}}
            if path.startswith("/staff/"):
                return {"data": STAFF}
            if path.startswith("/book_staff/"):
                return {"data": []}
            requests.append({"path": path, **dict(params or {})})
            return pages[len(requests) - 1]

        with (
            patch.object(export_yclients, "PAGE_SIZE", 2),
            patch("dashboard.yclients_data.time.sleep"),
            patch.object(
                export_yclients,
                "load_config",
                return_value={"partner_token": "p", "user_token": "u"},
            ),
            patch.object(export_yclients, "build_session", return_value=object()),
            patch("dashboard.yclients_data.yclients.api_get", side_effect=api_get),
            patch("dashboard.records_check.fetch_company_timezones", return_value={COMPANY: TZ}),
            patch("dashboard.records_check.branch_days", return_value=branch_days(
                date(2026, 10, 31), TZ
            )),
        ):
            check = load_records_check(COMPANY)

        self.assertEqual([row.record_id for row in check.rows], ["1", "2", "3"])
        self.assertEqual([item["page"] for item in requests], [1, 2])
        self.assertEqual(requests[0]["start_date"], "2026-10-31")
        self.assertEqual(requests[0]["end_date"], "2026-11-02")
        self.assertTrue(all(item["path"] == "/records/78021" for item in requests))
        self.assertIsNotNone(check.loaded_at)

    def test_api_error_is_raised_not_reported_as_empty(self) -> None:
        with (
            patch.object(
                export_yclients,
                "load_config",
                return_value={"partner_token": "p", "user_token": "u"},
            ),
            patch.object(export_yclients, "build_session", return_value=object()),
            patch("dashboard.records_check.fetch_company_timezones", return_value={COMPANY: TZ}),
            patch.object(export_yclients, "fetch_all_staff", return_value=STAFF),
            patch(
                "dashboard.records_check._fetch_records_range",
                side_effect=export_yclients.YClientsError("HTTP 500 при запросе /records/78021"),
            ),
        ):
            with self.assertRaisesRegex(RecordsCheckError, "HTTP 500"):
                load_records_check(COMPANY)

    def test_complete_empty_answer_is_not_an_error(self) -> None:
        check = build([])

        self.assertEqual(check.rows, ())
        self.assertEqual(check.days, (date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)))

    def test_incomplete_pagination_is_reported_as_error(self) -> None:
        with (
            patch.object(export_yclients, "PAGE_SIZE", 2),
            patch("dashboard.yclients_data.time.sleep"),
            patch.object(
                export_yclients,
                "load_config",
                return_value={"partner_token": "p", "user_token": "u"},
            ),
            patch.object(export_yclients, "build_session", return_value=object()),
            patch("dashboard.records_check.fetch_company_timezones", return_value={COMPANY: TZ}),
            patch.object(export_yclients, "fetch_all_staff", return_value=STAFF),
            patch(
                "dashboard.yclients_data.yclients.api_get",
                side_effect=[
                    {"data": [{"id": 1}], "meta": {"total_count": 2}},
                    {"data": []},
                ],
            ),
        ):
            with self.assertRaisesRegex(RecordsCheckError, "Неполная выгрузка записей"):
                load_records_check(COMPANY)

    def test_rows_are_sorted_by_day_then_start(self) -> None:
        check = build(
            [
                record(1, "2026-11-01T09:00:00+03:00"),
                record(2, "2026-10-31T18:00:00+03:00"),
                record(3, "2026-10-31T09:00:00+03:00"),
            ]
        )

        self.assertEqual([row.record_id for row in check.rows], ["3", "2", "1"])


if __name__ == "__main__":
    unittest.main()
