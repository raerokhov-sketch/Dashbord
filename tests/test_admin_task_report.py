from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from dashboard.admin_task_report import (
    AdminTaskReportError,
    build_evening_report,
    default_admin_task_report_path,
    load_reports,
    save_evening_report,
)
from dashboard.admin_task_status import (
    CONTACT_CALL,
    CONTACT_TELEGRAM,
    CONTACT_WHATSAPP,
    DELIVERY_DELIVERED,
    DELIVERY_NOT_WHATSAPP,
    NO_CONTACT_TITLE,
    AdminTaskStatusEntry,
)
from dashboard.call_results import (
    RESULT_BOOKED,
    RESULT_CALLBACK_LATER,
    RESULT_TITLES,
    CallResult,
)
from dashboard.invite_marks import mark_key

COMPANY = "78021"
OTHER = "99999"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 21)
CATEGORY = "Парикмахерский зал"


def entry(
    day: date,
    *,
    code: str = "",
    delivery: str = "",
    dnd: bool = False,
    remind: datetime | None = None,
    company: str = COMPANY,
    client: str = "79160000001",
    name: str = "Иван",
) -> AdminTaskStatusEntry:
    moment = datetime.combine(day, time(12, 0), tzinfo=TZ)
    key = mark_key("11", moment.isoformat(), client, CATEGORY, company_id=company)
    return AdminTaskStatusEntry(
        key=key,
        updated_at=moment,
        contact_status=code or None,
        delivery_status=delivery or None,
        do_not_disturb=dnd,
        remind_at=remind,
        client_key=client,
        client_name=name,
        staff_name="Анна",
        window_start=moment.isoformat(),
        category=CATEGORY,
        company_id=company,
    )


def status_of(*items: AdminTaskStatusEntry) -> dict[str, AdminTaskStatusEntry]:
    return {item.key: item for item in items}


class EveningReportTests(unittest.TestCase):
    def test_only_changed_today_are_counted(self) -> None:
        status = status_of(
            entry(DAY, code=CONTACT_CALL, name="Сегодня"),
            entry(DAY, code=CONTACT_WHATSAPP, client="79160000002"),
            entry(DAY - timedelta(days=1), code=CONTACT_CALL, client="79160000003"),
            entry(DAY, code=CONTACT_CALL, company=OTHER, client="79160000004"),
        )

        report = build_evening_report(
            status, report_date=DAY, company_id=COMPANY, now=datetime(2026, 11, 21, 20, tzinfo=TZ)
        )

        self.assertEqual(report.processed, 2)
        self.assertEqual(len(report.entries), 2)
        self.assertTrue(all(item.company_id == COMPANY for item in report.entries))

    def test_counts_by_contact_and_delivery(self) -> None:
        status = status_of(
            entry(DAY, code=CONTACT_CALL, client="79160000001"),
            entry(
                DAY,
                code=CONTACT_WHATSAPP,
                delivery=DELIVERY_DELIVERED,
                client="79160000002",
            ),
            entry(
                DAY,
                code=CONTACT_TELEGRAM,
                delivery=DELIVERY_NOT_WHATSAPP,
                client="79160000003",
            ),
        )

        report = build_evening_report(status, report_date=DAY, company_id=COMPANY)

        self.assertEqual(report.contact_counts[CONTACT_CALL], 1)
        self.assertEqual(report.contact_counts[CONTACT_WHATSAPP], 1)
        self.assertEqual(report.contact_counts[CONTACT_TELEGRAM], 1)
        self.assertEqual(report.delivery_counts[DELIVERY_DELIVERED], 1)
        self.assertEqual(report.delivery_counts[DELIVERY_NOT_WHATSAPP], 1)
        self.assertEqual(report.no_contact, 0)

    def test_no_contact_title_for_rows_without_status(self) -> None:
        status = status_of(entry(DAY, code="", dnd=True))

        report = build_evening_report(status, report_date=DAY, company_id=COMPANY)

        self.assertEqual(report.no_contact, 1)
        self.assertEqual(report.do_not_disturb, 1)
        titles = {row["Показатель"] for row in report.summary_rows()}
        self.assertIn(NO_CONTACT_TITLE, titles)

    def test_reminders_are_counted(self) -> None:
        remind = datetime.combine(DAY, time(10, 0), tzinfo=TZ)
        status = status_of(
            entry(DAY, code=CONTACT_CALL, remind=remind, client="79160000001"),
            entry(DAY, code=CONTACT_CALL, client="79160000002"),
        )

        report = build_evening_report(status, report_date=DAY, company_id=COMPANY)

        self.assertEqual(report.reminders, 1)

    def test_unprocessed_uses_total_rows(self) -> None:
        status = status_of(
            entry(DAY, code=CONTACT_CALL, client="79160000001"),
            entry(DAY, code=CONTACT_CALL, client="79160000002"),
        )

        report = build_evening_report(
            status, report_date=DAY, company_id=COMPANY, total_rows=5
        )

        self.assertEqual(report.total_rows, 5)
        self.assertEqual(report.processed, 2)
        self.assertEqual(report.unprocessed, 3)

    def test_unprocessed_is_never_negative(self) -> None:
        status = status_of(
            entry(DAY, code=CONTACT_CALL, client="79160000001"),
            entry(DAY, code=CONTACT_CALL, client="79160000002"),
        )

        report = build_evening_report(
            status, report_date=DAY, company_id=COMPANY, total_rows=1
        )

        self.assertEqual(report.unprocessed, 0)

    def test_unprocessed_is_empty_without_total(self) -> None:
        report = build_evening_report(
            status_of(entry(DAY, code=CONTACT_CALL)),
            report_date=DAY,
            company_id=COMPANY,
        )

        self.assertIsNone(report.unprocessed)
        values = [row["Значение"] for row in report.summary_rows()]
        self.assertIn("—", values)

    def test_call_results_are_counted_when_given(self) -> None:
        day_moment = datetime.combine(DAY, time(15, 0), tzinfo=TZ)
        results = {
            "a": CallResult(
                key="a", result=RESULT_BOOKED, recorded_at=day_moment, company_id=COMPANY
            ),
            "b": CallResult(
                key="b",
                result=RESULT_CALLBACK_LATER,
                recorded_at=day_moment,
                company_id=COMPANY,
            ),
            "c": CallResult(
                key="c",
                result=RESULT_BOOKED,
                recorded_at=day_moment - timedelta(days=1),
                company_id=COMPANY,
            ),
            "d": CallResult(
                key="d",
                result=RESULT_BOOKED,
                recorded_at=day_moment,
                company_id=OTHER,
            ),
        }

        report = build_evening_report(
            status_of(entry(DAY, code=CONTACT_CALL)),
            report_date=DAY,
            company_id=COMPANY,
            call_results=results,
        )

        self.assertEqual(report.call_result_counts[RESULT_BOOKED], 1)
        self.assertEqual(report.call_result_counts[RESULT_CALLBACK_LATER], 1)
        titles = {row["Показатель"] for row in report.summary_rows()}
        for title in RESULT_TITLES.values():
            self.assertIn(f"Результат звонка: {title}", titles)

    def test_empty_company_is_rejected(self) -> None:
        with self.assertRaises(AdminTaskReportError):
            build_evening_report({}, report_date=DAY, company_id="  ")


class EveningReportArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = (
            Path(self._temporary_directory.name) / "admin_task_reports.json"
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def build(self, *, company: str = COMPANY, day: date = DAY) -> object:
        return build_evening_report(
            status_of(entry(day, code=CONTACT_CALL, company=company)),
            report_date=day,
            company_id=company,
            total_rows=4,
            now=datetime.combine(day, time(20, 0), tzinfo=TZ),
        )

    def test_missing_archive_is_empty(self) -> None:
        self.assertEqual(load_reports(self.path), [])

    def test_save_and_load_round_trip(self) -> None:
        report = self.build()
        save_evening_report(self.path, report)

        stored = load_reports(self.path)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].report_date, DAY)
        self.assertEqual(stored[0].company_id, COMPANY)
        self.assertEqual(stored[0].processed, 1)
        self.assertEqual(stored[0].unprocessed, 3)
        self.assertEqual(stored[0].contact_counts[CONTACT_CALL], 1)
        self.assertEqual(len(stored[0].entries), 1)

    def test_repeated_save_replaces_same_day_and_company(self) -> None:
        save_evening_report(self.path, self.build())
        save_evening_report(self.path, self.build())

        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["schema_version"], 1)
        self.assertEqual(len(raw["reports"]), 1)
        self.assertEqual(len(load_reports(self.path)), 1)

    def test_other_company_keeps_its_own_record(self) -> None:
        save_evening_report(self.path, self.build())
        save_evening_report(self.path, self.build(company=OTHER))

        stored = load_reports(self.path)
        self.assertEqual(len(stored), 2)
        self.assertEqual(
            {item.company_id for item in stored}, {COMPANY, OTHER}
        )

    def test_other_day_is_kept(self) -> None:
        save_evening_report(self.path, self.build())
        save_evening_report(
            self.path, self.build(day=DAY + timedelta(days=1))
        )

        self.assertEqual(len(load_reports(self.path)), 2)

    def test_default_path_points_to_data_directory(self) -> None:
        self.assertEqual(
            default_admin_task_report_path().name, "admin_task_reports.json"
        )


if __name__ == "__main__":
    unittest.main()
