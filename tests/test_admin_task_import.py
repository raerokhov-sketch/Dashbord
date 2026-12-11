from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from openpyxl import Workbook

from dashboard.admin_task_import import (
    AdminTaskImportError,
    branch_report_files,
    contacted_pairs_from_reports,
    import_report,
    read_report,
    report_date_from_name,
)
from dashboard.admin_task_status import (
    CONTACT_CALL,
    CONTACT_TELEGRAM,
    CONTACT_WHATSAPP,
    CONTACT_WHATSAPP_TELEGRAM,
    DELIVERY_DELIVERED,
    load_status,
    update_status,
)
from dashboard.daily_report import call_sheet_header
from dashboard.daily_report_xlsx import CALL_SHEET
from dashboard.invite_marks import mark_key
from contact_store_fixture import ensure_test_path, forbid_production_store

COMPANY = "78021"
OTHER = "99999"
TZ = timezone(timedelta(hours=3))
NOW = datetime(2026, 11, 21, 20, 0, tzinfo=TZ)
RELEASE = "DR-78021-20261121-01"
TASK = "daily-report-78021-20261121"
WINDOW = "2026-11-22T10:00:00+03:00"
CATEGORY = "Парикмахерский зал"


def status_key(
    *, company: str = COMPANY, client: str = "79160000001"
) -> str:
    return mark_key("11", WINDOW, client, CATEGORY, company_id=company)


def write_report(
    path: Path,
    rows: list[dict],
    *,
    release: str = RELEASE,
    task: str = TASK,
    sheet_name: str = CALL_SHEET,
) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    header = list(call_sheet_header())
    sheet.append(header)
    for row in rows:
        client = row.get("client", "79160000001")
        company = row.get("company", COMPANY)
        values = {
            "Клиент": "Иван",
            "Телефон": client,
            "Мастер": "Анна",
            "Категория": CATEGORY,
            "release_id": release,
            "task_id": task,
            "mark_key": row.get("key", status_key(client=client, company=company)),
            "company_id": company,
            "Как связались": row.get("contact", ""),
            "Следующее действие": row.get("action", ""),
            "Когда перезвонить": row.get("remind", ""),
            "Комментарий": row.get("comment", ""),
        }
        sheet.append([values.get(name, "") for name in header])
    workbook.save(path)
    return path


class AdminTaskImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        root = Path(self._temporary_directory.name)
        self.path = root / "report.xlsx"
        self.status_path = root / "admin_task_status.json"
        # События контактов пишутся в отдельную временную базу: настоящая
        # `dashboard/.data/contact_log.sqlite3` тестами не меняется.
        self.contact_log = ensure_test_path(root / "contact_events.sqlite3")
        self.enterContext(forbid_production_store())

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_contact_is_imported(self) -> None:
        write_report(self.path, [{"contact": "WhatsApp"}])

        outcome = import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        self.assertEqual(outcome.applied, 1)
        stored = load_status(self.status_path)[status_key()]
        self.assertEqual(stored.contact_status, CONTACT_WHATSAPP)
        self.assertEqual(stored.client_key, "79160000001")
        self.assertEqual(stored.company_id, COMPANY)

    def test_channel_values_are_mapped(self) -> None:
        write_report(
            self.path,
            [
                {"contact": "звонок", "client": "79160000001"},
                {"contact": "Telegram", "client": "79160000002"},
                {"contact": "WhatsApp и Telegram", "client": "79160000003"},
            ],
        )

        import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        stored = load_status(self.status_path)
        self.assertEqual(
            stored[status_key(client="79160000001")].contact_status,
            CONTACT_CALL,
        )
        self.assertEqual(
            stored[status_key(client="79160000002")].contact_status,
            CONTACT_TELEGRAM,
        )
        self.assertEqual(
            stored[status_key(client="79160000003")].contact_status,
            CONTACT_WHATSAPP_TELEGRAM,
        )

    def test_empty_cells_do_not_change_saved_status(self) -> None:
        update_status(
            self.status_path,
            status_key(),
            contact_status=CONTACT_WHATSAPP,
            do_not_disturb=True,
            now=NOW - timedelta(hours=1),
        )
        write_report(self.path, [{}])

        outcome = import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        self.assertEqual(outcome.applied, 0)
        self.assertEqual(outcome.unchanged, 1)
        stored = load_status(self.status_path)[status_key()]
        self.assertEqual(stored.contact_status, CONTACT_WHATSAPP)
        self.assertTrue(stored.do_not_disturb)

    def test_do_not_disturb_and_other_action(self) -> None:
        update_status(
            self.status_path,
            status_key(client="79160000002"),
            do_not_disturb=True,
            now=NOW - timedelta(hours=1),
        )
        write_report(
            self.path,
            [
                {
                    "client": "79160000001",
                    "action": "Не беспокоить",
                },
                {
                    "client": "79160000002",
                    "action": "Перезвонить клиенту",
                },
            ],
        )

        import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        stored = load_status(self.status_path)
        self.assertTrue(stored[status_key(client="79160000001")].do_not_disturb)
        self.assertFalse(
            stored[status_key(client="79160000002")].do_not_disturb
        )

    def test_remind_date_becomes_branch_morning(self) -> None:
        write_report(
            self.path,
            [
                {"client": "79160000001", "remind": date(2026, 11, 25)},
                {"client": "79160000002", "remind": "26.11.2026"},
            ],
        )

        import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        stored = load_status(self.status_path)
        self.assertEqual(
            stored[status_key(client="79160000001")].remind_at,
            datetime(2026, 11, 25, 10, 0, tzinfo=TZ),
        )
        self.assertEqual(
            stored[status_key(client="79160000002")].remind_at,
            datetime(2026, 11, 26, 10, 0, tzinfo=TZ),
        )

    def test_delete_marker_removes_entry(self) -> None:
        update_status(
            self.status_path,
            status_key(),
            contact_status=CONTACT_WHATSAPP,
            now=NOW - timedelta(hours=1),
        )
        write_report(self.path, [{"comment": "удалить"}])

        outcome = import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        self.assertEqual(outcome.deleted, 1)
        self.assertEqual(load_status(self.status_path), {})

    def test_file_without_release_is_rejected(self) -> None:
        write_report(self.path, [{"contact": "WhatsApp"}], release="")

        with self.assertRaises(AdminTaskImportError):
            read_report(self.path, company_id=COMPANY)

    def test_missing_sheet_is_rejected(self) -> None:
        write_report(self.path, [{"contact": "WhatsApp"}], sheet_name="Сводка")

        with self.assertRaises(AdminTaskImportError):
            read_report(self.path, company_id=COMPANY)

    def test_other_company_rows_are_skipped(self) -> None:
        write_report(
            self.path,
            [
                {"client": "79160000001"},
                {"client": "79160000002", "company": OTHER},
            ],
        )

        imported = read_report(self.path, company_id=COMPANY)

        self.assertEqual(len(imported.rows), 1)
        self.assertEqual(imported.skipped, 1)
        self.assertEqual(imported.release_id, RELEASE)
        self.assertEqual(imported.task_id, TASK)

    def test_file_without_branch_rows_is_rejected(self) -> None:
        write_report(
            self.path,
            [{"client": "79160000002", "company": OTHER}],
        )

        with self.assertRaises(AdminTaskImportError):
            read_report(self.path, company_id=COMPANY)

    def test_unknown_contact_is_not_applied(self) -> None:
        write_report(self.path, [{"contact": "Почта"}])

        outcome = import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        self.assertEqual(outcome.applied, 0)
        self.assertTrue(outcome.warnings)
        self.assertEqual(load_status(self.status_path), {})

    def test_repeated_import_is_idempotent(self) -> None:
        write_report(self.path, [{"contact": "Telegram"}])

        import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )
        import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        stored = load_status(self.status_path)
        self.assertEqual(len(stored), 1)
        self.assertEqual(
            list(stored.values())[0].contact_status, CONTACT_TELEGRAM
        )

    def test_changed_channel_clears_delivery(self) -> None:
        update_status(
            self.status_path,
            status_key(),
            contact_status=CONTACT_WHATSAPP,
            delivery_status=DELIVERY_DELIVERED,
            now=NOW - timedelta(hours=1),
        )
        write_report(self.path, [{"contact": "Telegram"}])

        import_report(
            self.path, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        stored = load_status(self.status_path)[status_key()]
        self.assertEqual(stored.contact_status, CONTACT_TELEGRAM)
        self.assertIsNone(stored.delivery_status)

    def test_bytes_source_is_supported(self) -> None:
        write_report(self.path, [{"contact": "звонок"}])
        payload = self.path.read_bytes()

        outcome = import_report(
            payload, company_id=COMPANY, status_path=self.status_path, now=NOW, contact_log_path=self.contact_log
        )

        self.assertEqual(outcome.applied, 1)
        self.assertEqual(
            load_status(self.status_path)[status_key()].contact_status,
            CONTACT_CALL,
        )

    def test_dry_run_does_not_write(self) -> None:
        write_report(self.path, [{"contact": "WhatsApp"}])

        outcome = import_report(
            self.path,
            company_id=COMPANY,
            status_path=self.status_path,
            now=NOW,
            dry_run=True,
            contact_log_path=self.contact_log,
        )

        self.assertEqual(outcome.applied, 1)
        self.assertFalse(self.status_path.exists())
        self.assertFalse(self.contact_log.exists())


class ReportContactTests(unittest.TestCase):
    """Ответы администратора из уже сохранённых отчётов: пауза по контактам."""

    CLIENT = "79636510368"

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._temporary_directory.name)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_report_date_from_name(self) -> None:
        self.assertEqual(
            report_date_from_name("Отчёт_99817_20261202.xlsx"), date(2026, 12, 2)
        )
        self.assertIsNone(report_date_from_name("report.xlsx"))
        self.assertIsNone(report_date_from_name("Отчёт_99817_20261332.xlsx"))

    def test_branch_files_are_sorted_and_filtered(self) -> None:
        write_report(
            self.directory / f"Отчёт_{COMPANY}_20261202.xlsx",
            [{"contact": "WhatsApp"}],
        )
        write_report(
            self.directory / f"Отчёт_{COMPANY}_20261201.xlsx",
            [{"contact": "Telegram"}],
        )
        (self.directory / "notes.xlsx").write_bytes(b"")
        (self.directory / f"Отчёт_{OTHER}_20261202.xlsx").write_bytes(b"")

        found = branch_report_files(self.directory, COMPANY)

        self.assertEqual(
            [path.name for _day, path in found],
            [
                f"Отчёт_{COMPANY}_20261201.xlsx",
                f"Отчёт_{COMPANY}_20261202.xlsx",
            ],
        )

    def test_whatsapp_in_report_is_a_contact_with_report_date(self) -> None:
        path = write_report(
            self.directory / f"Отчёт_{COMPANY}_20261202.xlsx",
            [{"contact": "WhatsApp", "client": self.CLIENT}],
        )

        contacts, warnings = contacted_pairs_from_reports(
            [path], company_id=COMPANY
        )

        self.assertEqual(contacts.get((self.CLIENT, CATEGORY)), date(2026, 12, 2))
        self.assertEqual(warnings, ())

    def test_do_not_disturb_closes_pair_without_term(self) -> None:
        path = write_report(
            self.directory / f"Отчёт_{COMPANY}_20261202.xlsx",
            [{"action": "Не беспокоить", "client": self.CLIENT}],
        )

        contacts, _warnings = contacted_pairs_from_reports(
            [path], company_id=COMPANY
        )

        self.assertEqual(contacts.get((self.CLIENT, CATEGORY)), date.max)

    def test_reports_outside_window_and_empty_rows_are_skipped(self) -> None:
        old = write_report(
            self.directory / f"Отчёт_{COMPANY}_20261101.xlsx",
            [{"contact": "WhatsApp", "client": "79160000009"}],
        )
        empty = write_report(
            self.directory / f"Отчёт_{COMPANY}_20261202.xlsx", [{}]
        )

        contacts, warnings = contacted_pairs_from_reports(
            [old, empty],
            company_id=COMPANY,
            since=date(2026, 11, 11),
            until=date(2026, 12, 3),
        )

        self.assertEqual(contacts, {})
        self.assertEqual(warnings, ())

    def test_broken_report_does_not_stop_other_files(self) -> None:
        broken = self.directory / f"Отчёт_{COMPANY}_20261202.xlsx"
        broken.write_bytes(b"not an xlsx")
        good = write_report(
            self.directory / f"Отчёт_{COMPANY}_20261203.xlsx",
            [{"contact": "Telegram", "client": self.CLIENT}],
        )

        contacts, warnings = contacted_pairs_from_reports(
            [broken, good], company_id=COMPANY
        )

        self.assertEqual(contacts.get((self.CLIENT, CATEGORY)), date(2026, 12, 3))
        self.assertTrue(warnings)


if __name__ == "__main__":
    unittest.main()
