from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from openpyxl import Workbook

from dashboard.admin_task_import import (
    AdminTaskImportError,
    branch_report_files,
    contacted_pairs_from_reports,
    import_report,
    read_report,
    report_date_from_name,
    report_from_sheet_rows,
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
from dashboard.contact_log import ContactLogStore
from dashboard.daily_report import call_sheet_header
from dashboard.daily_report_xlsx import CALL_SHEET, SUMMARY_SHEET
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
            "Канал": row.get("contact", ""),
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


# --- шапка «Сводки»: администратор и дата работы в событиях -----------------

BRANCH = "183947"
REPORT_DAY = date(2026, 12, 26)
REPORT_ADMIN = "Ерохов Н.Р."
REPORT_RELEASE = "DR-183947-20261226-01"
REPORT_TASK = "daily-report-183947-20261226"
WINDOW_BRANCH = "2026-12-26T10:00:00+03:00"


def summary_header(
    *,
    date_text: str = "26.12.2026 (суббота)",
    admin: str = REPORT_ADMIN,
    release: str = REPORT_RELEASE,
    branch: str = BRANCH,
) -> list[list[str]]:
    """Шапка «Сводки» как в реальном примере филиала 183947."""
    day = release.split("-")[2]
    return [
        ["Ежедневный рабочий отчёт"],
        ["Дата работы", date_text],
        ["Салон", f"Точка красоты (филиал {branch})"],
        ["Администратор", admin],
        [
            "Выпуск",
            f"{release} · задача daily-report-{branch}-{day} · сформирован "
            f"{date_text.split()[0]} 09:14 (Europe/Moscow)",
        ],
    ]


def branch_key(client: str, *, company: str = BRANCH) -> str:
    return mark_key("11", WINDOW_BRANCH, client, CATEGORY, company_id=company)


def call_rows(
    rows: list[dict],
    *,
    release: str = REPORT_RELEASE,
    task: str = REPORT_TASK,
    company: str = BRANCH,
) -> list[list[str]]:
    """Строки листа «Кого позвать»: заголовки и данные, как в отчёте."""
    header = list(call_sheet_header())
    table: list[list[str]] = [header]
    for row in rows:
        client = row.get("client", "79160000011")
        values = {
            "Клиент": "Иван",
            "Телефон": client,
            "Мастер": "Анна",
            "Категория": CATEGORY,
            "release_id": release,
            "task_id": task,
            "mark_key": row.get("key") or branch_key(client, company=company),
            "company_id": company,
            "Канал": row.get("contact", ""),
            "Следующее действие": row.get("action", ""),
            "Когда перезвонить": row.get("remind", ""),
            "Комментарий": row.get("comment", ""),
        }
        table.append([values.get(name, "") for name in header])
    return table


def write_report_with_header(
    path: Path,
    rows: list[dict],
    *,
    header: list[list[str]] | None = None,
    release: str = REPORT_RELEASE,
    task: str = REPORT_TASK,
    company: str = BRANCH,
) -> Path:
    """Файл отчёта с шапкой «Сводки» и листом «Кого позвать»."""
    workbook = Workbook()
    summary = workbook.active
    summary.title = SUMMARY_SHEET
    for row in summary_header() if header is None else header:
        summary.append(list(row))
    calls = workbook.create_sheet(CALL_SHEET)
    for row in call_rows(rows, release=release, task=task, company=company):
        calls.append(row)
    workbook.save(path)
    return path


def read_events(path: Path) -> list[dict]:
    """События контактов из временной базы: без служебных полей времени."""
    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        found = connection.execute(
            "SELECT company_id, client_key, contacted_at, kind, channel,"
            " admin_name, release_id, comment FROM contact_events"
            " ORDER BY client_key, kind"
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in found]


class SummaryHeaderTests(unittest.TestCase):
    """Администратор и дата работы из шапки «Сводки» идут в `contact_events`."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        root = Path(self._temporary_directory.name)
        self.path = root / "report.xlsx"
        self.status_path = root / "admin_task_status.json"
        self.contact_log = ensure_test_path(root / "contact_events.sqlite3")
        self.enterContext(forbid_production_store())

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_header_gives_admin_and_report_date_to_events(self) -> None:
        write_report_with_header(
            self.path,
            [
                {"client": "79160000011", "contact": "WhatsApp"},
                {"client": "79160000012"},
            ],
        )

        outcome = import_report(
            self.path,
            company_id=BRANCH,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )

        events = read_events(self.contact_log)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["admin_name"], REPORT_ADMIN)
        self.assertEqual(events[0]["contacted_at"], "2026-12-26")
        self.assertEqual(events[0]["release_id"], REPORT_RELEASE)
        self.assertEqual(events[0]["channel"], "whatsapp")
        self.assertEqual(events[0]["client_key"], "79160000011")
        self.assertEqual(outcome.events_recorded, 1)

    def test_header_is_read_into_report(self) -> None:
        write_report_with_header(
            self.path, [{"client": "79160000011", "contact": "WhatsApp"}]
        )

        imported = read_report(self.path, company_id=BRANCH)

        self.assertEqual(imported.work_date, REPORT_DAY)
        self.assertEqual(imported.admin_name, REPORT_ADMIN)
        self.assertEqual(imported.release_id, REPORT_RELEASE)
        self.assertEqual(imported.task_id, REPORT_TASK)

    def test_without_summary_sheet_the_window_date_stays(self) -> None:
        write_report(
            self.path, [{"client": "79160000001", "contact": "WhatsApp"}]
        )

        import_report(
            self.path,
            company_id=COMPANY,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )

        events = read_events(self.contact_log)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["contacted_at"], "2026-11-22")
        self.assertEqual(events[0]["admin_name"], "")

    def test_repeated_import_does_not_duplicate(self) -> None:
        write_report_with_header(
            self.path, [{"client": "79160000011", "contact": "WhatsApp"}]
        )

        first = import_report(
            self.path,
            company_id=BRANCH,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )
        second = import_report(
            self.path,
            company_id=BRANCH,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )

        self.assertEqual(len(read_events(self.contact_log)), 1)
        self.assertEqual(first.events_recorded, 1)
        self.assertEqual(second.events_recorded, 0)
        self.assertEqual(second.events_duplicates, 1)

    def test_event_of_old_import_with_window_date_is_not_duplicated(self) -> None:
        # Прошлый импорт записал событие датой окна и без администратора:
        # та же загрузка с шапкой не создаёт второе событие.
        write_report(
            self.path, [{"client": "79160000001", "contact": "WhatsApp"}]
        )
        import_report(
            self.path,
            company_id=COMPANY,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )
        header = summary_header(
            date_text="21.11.2026 (суббота)", release=RELEASE, branch=COMPANY
        )
        write_report_with_header(
            self.path,
            [{"client": "79160000001", "contact": "WhatsApp"}],
            header=header,
            release=RELEASE,
            task=TASK,
            company=COMPANY,
        )

        outcome = import_report(
            self.path,
            company_id=COMPANY,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )

        events = read_events(self.contact_log)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["contacted_at"], "2026-11-22")
        self.assertEqual(events[0]["admin_name"], REPORT_ADMIN)
        self.assertEqual(outcome.events_recorded, 0)
        self.assertEqual(outcome.events_legacy_skipped, 1)

    def test_sheets_and_xlsx_give_same_events(self) -> None:
        rows = [
            {
                "client": "79160000011",
                "contact": "WhatsApp",
                "comment": "перезвонить утром",
            },
            {"client": "79160000012", "action": "Не беспокоить"},
        ]
        write_report_with_header(self.path, rows)
        import_report(
            self.path,
            company_id=BRANCH,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )
        from_xlsx = read_events(self.contact_log)

        imported = report_from_sheet_rows(
            call_rows(rows),
            summary_rows=summary_header(),
            company_id=BRANCH,
        )
        second_dir = Path(self._temporary_directory.name) / "sheets"
        second_dir.mkdir()
        sheets_log = ensure_test_path(second_dir / "contact_events.sqlite3")
        import_report(
            imported,
            company_id=BRANCH,
            status_path=second_dir / "admin_task_status.json",
            now=NOW,
            contact_log_path=sheets_log,
        )

        self.assertEqual(len(from_xlsx), 2)
        self.assertEqual(read_events(sheets_log), from_xlsx)


class CarriedChannelTests(unittest.TestCase):
    """«Канал», перенесённый из прошлого выпуска, — не новое касание.

    Сверка идёт с `contact_marks` по тому же `mark_key`: то же значение с более
    ранней датой — перенос, событие `contacted` не пишется. Новое или
    изменённое значение даёт событие на дату шапки.
    """

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        root = Path(self._temporary_directory.name)
        self.path = root / "report.xlsx"
        self.status_path = root / "admin_task_status.json"
        self.contact_log = ensure_test_path(root / "contact_events.sqlite3")
        self.enterContext(forbid_production_store())

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def _store_mark(self, *, channel: str, work_date: date) -> None:
        ContactLogStore(self.contact_log).upsert_mark(
            {
                "mark_key": branch_key("79160000011"),
                "company_id": BRANCH,
                "work_date": work_date,
                "release_id": "DR-183947-20261225-01",
                "task_id": "daily-report-183947-20261225",
                "imported_at": "2026-12-25T09:00:00+03:00",
                "client_key": "79160000011",
                "contact_status": channel,
            }
        )

    def _import(self, day_text: str, release: str) -> Any:
        write_report_with_header(
            self.path,
            [{"client": "79160000011", "contact": "WhatsApp"}],
            header=summary_header(date_text=day_text, release=release),
            release=release,
        )
        return import_report(
            self.path,
            company_id=BRANCH,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )

    def test_carried_channel_on_next_day_is_not_a_new_contact(self) -> None:
        self._store_mark(channel="whatsapp", work_date=date(2026, 12, 26))

        outcome = self._import(
            "27.12.2026 (воскресенье)", "DR-183947-20261227-01"
        )

        self.assertEqual(read_events(self.contact_log), [])
        self.assertEqual(outcome.events_recorded, 0)

    def test_changed_channel_gives_contact_on_header_date(self) -> None:
        self._store_mark(channel="whatsapp", work_date=date(2026, 12, 26))

        write_report_with_header(
            self.path,
            [{"client": "79160000011", "contact": "Telegram"}],
            header=summary_header(
                date_text="27.12.2026 (воскресенье)",
                release="DR-183947-20261227-01",
            ),
            release="DR-183947-20261227-01",
        )
        import_report(
            self.path,
            company_id=BRANCH,
            status_path=self.status_path,
            now=NOW,
            contact_log_path=self.contact_log,
        )

        events = read_events(self.contact_log)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "contacted")
        self.assertEqual(events[0]["channel"], "telegram")
        self.assertEqual(events[0]["contacted_at"], "2026-12-27")

    def test_legacy_contact_column_is_read_as_fallback(self) -> None:
        # Резерв на один прогон: старый отчёт без «Канала», но с «Как связались».
        header = [name for name in call_sheet_header() if name != "Канал"]
        header.append("Как связались")
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = CALL_SHEET
        sheet.append(header)
        values = {
            "Клиент": "Иван",
            "Телефон": "79160000011",
            "Мастер": "Анна",
            "Категория": CATEGORY,
            "release_id": REPORT_RELEASE,
            "task_id": REPORT_TASK,
            "mark_key": branch_key("79160000011"),
            "company_id": BRANCH,
            "Как связались": "Telegram",
        }
        sheet.append([values.get(name, "") for name in header])
        workbook.save(self.path)

        imported = read_report(self.path, company_id=BRANCH)

        self.assertEqual(len(imported.rows), 1)
        self.assertEqual(imported.rows[0].contact_status, "telegram")


if __name__ == "__main__":
    unittest.main()
