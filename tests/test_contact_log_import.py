"""Импорт XLSX → contact_marks: план, подтверждение, диалог и защита данных."""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
from io import StringIO
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

from dashboard.admin_registry import AdminRegistry, Administrator
from dashboard.contact_log import ContactLogStore
from dashboard.contact_log_import import (
    ANSWER_CANCEL,
    ANSWER_MANUAL,
    ANSWER_REGISTRY,
    ANSWER_SKIP,
    AdminAnswer,
    apply_import,
    plan_import,
    read_summary,
)
from dashboard.daily_report import call_sheet_header
from dashboard.invite_marks import mark_key

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import import_contacts  # noqa: E402

COMPANY = "78021"
OTHER = "183947"
DAY = date(2026, 12, 5)
TZ = timezone.utc
CLIENT = "79636510368"
CATEGORY = "Парикмахерский зал"
WINDOW = "2026-12-05T10:00:00+03:00"


def registry(company: str = COMPANY, names=None) -> AdminRegistry:
    if names is None:
        names = {"adm-01": "Ольшевская Екатерина", "adm-02": "Михальцова Дарья"}
    return AdminRegistry(
        company_id=company,
        administrators=tuple(
            Administrator(id=key, name=value) for key, value in names.items()
        ),
    )


def registry_loader(names=None):
    def loader(*_args, company_id=COMPANY, **_kwargs):
        return registry(str(company_id), names)

    return loader


def call_row(**overrides) -> dict:
    row = {
        "client": CLIENT,
        "client_name": "Клиент",
        "staff": "Айя Акбарали",
        "staff_id": "11",
        "category": CATEGORY,
        "window_start": WINDOW,
        "contact": "WhatsApp",
        "action": "",
        "remind": "",
        "comment": "",
        "message": "Услуга: Женская стрижка. Добрый день!",
        "mark_key": None,
        "release": None,
        "task": None,
        "company": COMPANY,
    }
    row.update(overrides)
    if row["mark_key"] is None:
        row["mark_key"] = mark_key(
            row["staff_id"],
            row["window_start"],
            row["client"],
            row["category"],
            company_id=row["company"],
        )
    return row


def make_report(
    path: Path,
    *,
    company: str = COMPANY,
    day: date = DAY,
    admin_name: str = "Михальцова Дарья",
    admin_id: str = "adm-01",
    release: str | None = None,
    task: str | None = None,
    generated: str | None = None,
    formula_admin: bool = False,
    admin_list: list[str] | None = None,
    rows: list[dict] | None = None,
) -> Path:
    release = release or f"DR-{company}-{day:%Y%m%d}-01"
    task = task or f"daily-report-{company}-{day:%Y%m%d}"
    generated = generated or f"{day:%d.%m.%Y} 09:16"
    workbook = Workbook()
    summary = workbook.active
    summary.title = "Сводка"
    summary["A1"] = "Ежедневный рабочий отчёт"
    summary["A2"] = "Дата работы"
    summary["B2"] = f"{day:%d.%m.%Y} (суббота)"
    summary["A3"] = "Салон"
    summary["B3"] = f"Точка красоты (филиал {company})"
    summary["A4"] = "Администратор"
    summary["B4"] = f'="{admin_name}"' if formula_admin else admin_name
    summary["A5"] = "Выпуск"
    summary["B5"] = (
        f"{release} · задача {task} · сформирован {generated} (Europe/Moscow)"
    )
    summary["AB4"] = "administrator_id"
    summary["AC4"] = admin_id
    for index, name in enumerate(admin_list or [], start=1):
        summary.cell(row=index, column=27, value=name)
    sheet = workbook.create_sheet("Кого позвать")
    header = list(call_sheet_header())
    sheet.append(header)
    for row in rows or []:
        item = {
            "Клиент": row.get("client_name", "Клиент"),
            "Телефон": row["client"],
            "Мастер": row.get("staff", "Айя Акбарали"),
            "Категория": row.get("category", CATEGORY),
            "Окно": row.get("window_text", ""),
            "Как связались": row.get("contact", ""),
            "Следующее действие": row.get("action", ""),
            "Когда перезвонить": row.get("remind", ""),
            "Комментарий": row.get("comment", ""),
            "Сообщение клиенту": row.get("message", ""),
            "release_id": row.get("release") or release,
            "task_id": row.get("task") or task,
            "mark_key": row["mark_key"],
            "company_id": row.get("company", company),
            "client_key": row["client"],
            "category_code": row.get("category", CATEGORY),
            "window_start": row.get("window_start", WINDOW),
            "staff_id": row.get("staff_id", "11"),
            "schema_version": 1,
        }
        sheet.append([item.get(name, "") for name in header])
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


def write_statuses(
    directory: Path,
    company: str,
    entries: dict[str, dict],
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"admin_task_status_{company}.json"
    path.write_text(
        json.dumps(
            {"schema_version": 1, "entries": entries},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def status_entry(**overrides) -> dict:
    entry = {
        "contact_status": "whatsapp",
        "delivery_status": "delivered",
        "do_not_disturb": False,
        "updated_at": "2026-12-05T12:00:00+03:00",
        "client_key": CLIENT,
        "client_name": "Клиент",
        "staff_name": "Айя Акбарали",
        "window_start": WINDOW,
        "category": CATEGORY,
        "company_id": COMPANY,
    }
    entry.update(overrides)
    return entry

class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._temporary_directory.name)
        self.reports = self.directory / "reports"
        self.statuses = self.directory / "statuses"
        self.db = self.directory / "contact_log.sqlite3"
        self.store = ContactLogStore(self.db)
        self.run_at = datetime(2026, 12, 7, 10, 0, tzinfo=TZ)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def plan(self, files=None, **kwargs):
        options = dict(
            company_id=None,
            work_date=None,
            files=files,
            report_dirs=(self.reports,),
            status_dir=self.statuses,
            ask_admin=None,
            run_at=self.run_at,
            registry_loader=registry_loader(),
        )
        options.update(kwargs)
        return plan_import(self.store, **options)


class AdminResolutionTests(_Base):
    def test_header_admin_wins_over_registry(self) -> None:
        path = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            admin_name="Михальцова Дарья",
            admin_id="adm-01",
            rows=[call_row()],
        )

        plan = self.plan(files=[path])
        apply_import(plan, self.store)

        stored = self.store.get_mark(call_row()["mark_key"])
        self.assertEqual(stored["admin_name"], "Михальцова Дарья")
        self.assertEqual(plan.files[0].resolved_by, "auto_header")

    def test_empty_header_falls_back_to_registry(self) -> None:
        path = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            admin_name="",
            admin_id="adm-01",
            rows=[call_row()],
        )

        plan = self.plan(files=[path])
        apply_import(plan, self.store)

        stored = self.store.get_mark(call_row()["mark_key"])
        self.assertEqual(stored["admin_name"], "Ольшевская Екатерина")
        self.assertEqual(plan.files[0].resolved_by, "registry")

    def test_formula_header_without_cache_falls_back_to_registry(self) -> None:
        path = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            admin_name="Михальцова Дарья",
            admin_id="adm-01",
            formula_admin=True,
            rows=[call_row()],
        )

        summary = read_summary(path)
        self.assertEqual(summary.admin_name, "")

        plan = self.plan(files=[path])
        apply_import(plan, self.store)

        stored = self.store.get_mark(call_row()["mark_key"])
        self.assertEqual(stored["admin_name"], "Ольшевская Екатерина")
        self.assertEqual(plan.files[0].resolved_by, "registry")


    def test_dirty_header_is_reduced_to_name(self) -> None:
        path = make_report(
            self.reports / "Отчёт_78021_20261130.xlsx",
            day=date(2026, 11, 30),
            admin_name="Михальцова Дарья · реестр пользователей, id adm-02",
            admin_id="adm-02",
            rows=[call_row()],
        )

        summary = read_summary(path)
        self.assertEqual(summary.admin_name, "Михальцова Дарья")

    def test_single_name_in_report_list_is_used_automatically(self) -> None:
        path = make_report(
            self.reports / "Отчёт_183947_20261206.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            admin_list=["Зимилова О."],
            rows=[call_row(company=OTHER)],
        )

        plan = self.plan(
            files=[path],
            registry_loader=registry_loader({}),
        )
        apply_import(plan, self.store)

        self.assertEqual(plan.questions, ())
        stored = self.store.get_mark(call_row(company=OTHER)["mark_key"])
        self.assertEqual(stored["admin_name"], "Зимилова О.")
        self.assertEqual(plan.files[0].resolved_by, "report_list")

    def test_report_list_options_are_offered_when_registry_empty(self) -> None:
        path = make_report(
            self.reports / "Отчёт_183947_20261206.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            admin_list=["Зимилова О.", "Пономаренко М."],
            rows=[call_row(company=OTHER)],
        )
        asked: list = []

        def ask(question):
            asked.append(question)
            return AdminAnswer(ANSWER_REGISTRY, admin_id="")

        plan = self.plan(
            files=[path],
            ask_admin=ask,
            registry_loader=registry_loader({}),
        )
        apply_import(plan, self.store)

        self.assertEqual(len(asked), 1)
        self.assertEqual(
            asked[0].registry,
            (("", "Зимилова О."), ("", "Пономаренко М.")),
        )
        stored = self.store.get_mark(call_row(company=OTHER)["mark_key"])
        self.assertEqual(stored["admin_name"], "Зимилова О.")
        self.assertEqual(plan.files[0].resolved_by, "report_list")

    def test_unresolved_admin_asks_and_manual_is_saved(self) -> None:
        path = make_report(
            self.reports / "Отчёт_183947_20261205.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            rows=[call_row(company=OTHER)],
        )
        asked: list = []

        def ask(question):
            asked.append(question)
            return AdminAnswer(ANSWER_MANUAL, admin_name="Пономаренко М.")

        plan = self.plan(
            files=[path],
            ask_admin=ask,
            registry_loader=registry_loader({"adm-01": "Зимилова О."}),
        )
        apply_import(plan, self.store)

        self.assertEqual(len(asked), 1)
        stored = self.store.get_mark(call_row(company=OTHER)["mark_key"])
        self.assertEqual(stored["admin_name"], "Пономаренко М.")
        resolution = self.store.get_admin_resolution(
            OTHER,
            "2026-12-05",
            "DR-183947-20261205-01",
            "daily-report-183947-20261205",
        )
        self.assertEqual(resolution["resolved_by"], "manual")
        self.assertEqual(resolution["admin_name"], "Пономаренко М.")

    def test_unresolved_admin_registry_answer(self) -> None:
        path = make_report(
            self.reports / "Отчёт_183947_20261205.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            rows=[call_row(company=OTHER)],
        )

        plan = self.plan(
            files=[path],
            ask_admin=lambda _q: AdminAnswer(ANSWER_REGISTRY, admin_id="adm-01"),
            registry_loader=registry_loader({"adm-01": "Зимилова О."}),
        )
        apply_import(plan, self.store)

        stored = self.store.get_mark(call_row(company=OTHER)["mark_key"])
        self.assertEqual(stored["admin_name"], "Зимилова О.")
        resolution = self.store.get_admin_resolution(
            OTHER,
            "2026-12-05",
            "DR-183947-20261205-01",
            "daily-report-183947-20261205",
        )
        self.assertEqual(resolution["resolved_by"], "registry")

    def test_unresolved_admin_skip_writes_nothing(self) -> None:
        path = make_report(
            self.reports / "Отчёт_183947_20261205.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            rows=[call_row(company=OTHER)],
        )

        plan = self.plan(
            files=[path],
            ask_admin=lambda _q: AdminAnswer(ANSWER_SKIP),
            registry_loader=registry_loader({"adm-01": "Зимилова О."}),
        )
        apply_import(plan, self.store)

        self.assertEqual(plan.records, ())
        self.assertEqual(self.store.get_marks(), [])
        self.assertTrue(plan.files[0].note)

    def test_unresolved_admin_cancel_stops_import(self) -> None:
        path = make_report(
            self.reports / "Отчёт_183947_20261205.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            rows=[call_row(company=OTHER)],
        )

        plan = self.plan(
            files=[path],
            ask_admin=lambda _q: AdminAnswer(ANSWER_CANCEL),
            registry_loader=registry_loader({"adm-01": "Зимилова О."}),
        )

        self.assertTrue(plan.cancelled)
        self.assertEqual(plan.records, ())
        self.assertEqual(self.store.get_marks(), [])

    def test_saved_resolution_is_reused_without_question(self) -> None:
        path = make_report(
            self.reports / "Отчёт_183947_20261205.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            rows=[call_row(company=OTHER)],
        )
        first = self.plan(
            files=[path],
            ask_admin=lambda _q: AdminAnswer(
                ANSWER_MANUAL, admin_name="Пономаренко М."
            ),
            registry_loader=registry_loader({"adm-01": "Зимилова О."}),
        )
        apply_import(first, self.store)

        second = self.plan(files=[path], ask_admin=None)
        apply_import(second, self.store)

        self.assertEqual(second.questions, ())
        stored = self.store.get_mark(call_row(company=OTHER)["mark_key"])
        self.assertEqual(stored["admin_name"], "Пономаренко М.")

    def test_new_admin_id_asks_again(self) -> None:
        first_path = make_report(
            self.reports / "Отчёт_183947_20261205.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            rows=[call_row(company=OTHER)],
        )
        first = self.plan(
            files=[first_path],
            ask_admin=lambda _q: AdminAnswer(
                ANSWER_MANUAL, admin_name="Пономаренко М."
            ),
            registry_loader=registry_loader({"adm-01": "Зимилова О."}),
        )
        apply_import(first, self.store)

        second_path = make_report(
            self.reports / "Отчёт_183947_20261205 1.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="adm-99",
            release="DR-183947-20261205-02",
            rows=[call_row(company=OTHER)],
        )
        asked: list = []

        def ask(question):
            asked.append(question)
            return AdminAnswer(ANSWER_REGISTRY, admin_id="adm-02")

        plan = self.plan(
            files=[second_path],
            ask_admin=ask,
            registry_loader=registry_loader(
                {"adm-01": "Зимилова О.", "adm-02": "Пономаренко М."}
            ),
        )

        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0].admin_id, "adm-99")
        apply_import(plan, self.store)
        self.assertEqual(
            self.store.get_mark(call_row(company=OTHER)["mark_key"])["admin_name"],
            "Пономаренко М.",
        )


class ImportFlowTests(_Base):
    def test_plan_only_does_not_write(self) -> None:
        path = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx", rows=[call_row()]
        )

        plan = self.plan(files=[path])

        self.assertGreater(plan.created, 0)
        self.assertEqual(self.store.get_marks(), [])

    def test_apply_writes_and_repeat_is_idempotent(self) -> None:
        path = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx", rows=[call_row()]
        )
        first = self.plan(files=[path])
        apply_import(first, self.store)
        count = len(self.store.get_marks())

        second = self.plan(files=[path])
        apply_import(second, self.store)

        self.assertGreater(count, 0)
        self.assertEqual(len(self.store.get_marks()), count)
        self.assertEqual(second.created, 0)
        self.assertEqual(second.updated, count)

    def test_work_date_from_header_not_filename(self) -> None:
        path = make_report(
            self.reports / "Отчёт_78021_20261209.xlsx",
            day=date(2026, 12, 5),
            rows=[call_row()],
        )
        plan = self.plan(files=[path])
        self.assertEqual(plan.files[0].work_date, date(2026, 12, 5))

        apply_import(plan, self.store)
        stored = self.store.get_mark(call_row()["mark_key"])
        self.assertEqual(stored["work_date"], "2026-12-05")

        apply_import(self.plan(files=[path]), self.store)
        self.assertEqual(
            self.store.get_mark(call_row()["mark_key"])["work_date"],
            "2026-12-05",
        )

    def test_date_filter_uses_work_date_not_window_start(self) -> None:
        path = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            day=date(2026, 12, 5),
            rows=[call_row(window_start="2026-12-07T10:00:00+03:00")],
        )

        by_work_date = self.plan(files=[path], work_date=date(2026, 12, 5))
        by_window_day = self.plan(files=[path], work_date=date(2026, 12, 7))

        self.assertTrue(by_work_date.records)
        self.assertFalse(by_window_day.records)

    def test_later_release_wins(self) -> None:
        key = call_row()["mark_key"]
        first = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            release="DR-78021-20261205-01",
            rows=[call_row(mark_key=key, comment="первый", release="DR-78021-20261205-01")],
        )
        second = make_report(
            self.reports / "Отчёт_78021_20261205 1.xlsx",
            release="DR-78021-20261205-02",
            rows=[call_row(mark_key=key, comment="второй", release="DR-78021-20261205-02")],
        )

        plan = self.plan(files=[first, second])
        apply_import(plan, self.store)

        self.assertEqual(self.store.get_mark(key)["comment"], "второй")

    def test_empty_comment_does_not_erase_saved(self) -> None:
        key = call_row()["mark_key"]
        first = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            rows=[call_row(mark_key=key, comment="не берет")],
        )
        apply_import(self.plan(files=[first]), self.store)

        second = make_report(
            self.reports / "Отчёт_78021_20261205 1.xlsx",
            release="DR-78021-20261205-02",
            rows=[call_row(mark_key=key, comment="", release="DR-78021-20261205-02")],
        )
        apply_import(self.plan(files=[second]), self.store)

        self.assertEqual(self.store.get_mark(key)["comment"], "не берет")

    def test_delete_row_is_skipped_and_keeps_existing(self) -> None:
        key = call_row()["mark_key"]
        first = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            rows=[call_row(mark_key=key, comment="не берет")],
        )
        apply_import(self.plan(files=[first]), self.store)

        second = make_report(
            self.reports / "Отчёт_78021_20261205 1.xlsx",
            release="DR-78021-20261205-02",
            rows=[call_row(mark_key=key, comment="УДАЛИТЬ", release="DR-78021-20261205-02")],
        )
        plan = self.plan(files=[second])

        self.assertFalse(plan.records)
        self.assertTrue(plan.files[0].warnings)
        self.assertGreaterEqual(plan.skipped, 1)
        apply_import(plan, self.store)
        self.assertEqual(self.store.get_mark(key)["comment"], "не берет")

    def test_xlsx_wins_over_json_for_same_key(self) -> None:
        key = call_row()["mark_key"]
        write_statuses(
            self.statuses,
            COMPANY,
            {key: status_entry(contact_status="whatsapp")},
        )
        path = make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            rows=[call_row(mark_key=key, contact="Telegram")],
        )

        plan = self.plan(files=[path])
        apply_import(plan, self.store)

        self.assertEqual(self.store.get_mark(key)["contact_status"], "telegram")

    def test_json_fallback_uses_updated_at_date(self) -> None:
        key = call_row()["mark_key"]
        write_statuses(
            self.statuses,
            COMPANY,
            {
                key: status_entry(
                    updated_at="2026-12-03T12:00:00+03:00",
                    contact_status="call",
                )
            },
        )

        plan = self.plan(files=None, report_dirs=[self.reports])
        apply_import(plan, self.store)

        stored = self.store.get_mark(key)
        self.assertEqual(stored["work_date"], "2026-12-03")
        self.assertEqual(stored["admin_name"], "")
        self.assertEqual(stored["comment"], "")
        self.assertEqual(stored["marked_at"], stored["updated_at"])


class CliTests(_Base):
    # Реестр фиксированный: номера вариантов в диалоге не зависят от
    # config/users/<филиал>.yaml на машине разработчика.
    REGISTRY = AdminRegistry(
        company_id=OTHER,
        administrators=(
            Administrator(id="adm-01", name="Зимилова О."),
            Administrator(id="adm-02", name="Пономаренко М."),
        ),
    )

    def run_cli(self, argv, answers) -> tuple[int, str]:
        output = StringIO()
        with (
            mock.patch("builtins.input", side_effect=answers),
            redirect_stdout(output),
        ):
            code = import_contacts.main(
                argv, registry_loader=lambda **_kwargs: self.REGISTRY
            )
        return code, output.getvalue()

    def base_args(self, *extra) -> list[str]:
        return [
            "--file",
            str(self.reports / "Отчёт_78021_20261205.xlsx"),
            "--db",
            str(self.db),
            *extra,
        ]

    def test_confirmation_no_does_not_write(self) -> None:
        make_report(
            self.reports / "Отчёт_78021_20261205.xlsx", rows=[call_row()]
        )

        code, output = self.run_cli(self.base_args(), ["нет"])

        self.assertEqual(code, 0)
        self.assertIn("Импорт отменён", output)
        self.assertEqual(self.store.get_marks(), [])

    def test_confirmation_yes_writes(self) -> None:
        make_report(
            self.reports / "Отчёт_78021_20261205.xlsx", rows=[call_row()]
        )

        code, output = self.run_cli(self.base_args(), ["да"])

        self.assertEqual(code, 0)
        self.assertIn("Готово", output)
        self.assertTrue(self.store.get_marks())

    def test_dry_run_needs_no_confirmation_and_writes_nothing(self) -> None:
        make_report(
            self.reports / "Отчёт_78021_20261205.xlsx", rows=[call_row()]
        )

        code, output = self.run_cli(self.base_args("--dry-run"), [])

        self.assertEqual(code, 0)
        self.assertIn("--dry-run", output)
        self.assertEqual(self.store.get_marks(), [])

    def test_log_has_no_client_pii(self) -> None:
        make_report(
            self.reports / "Отчёт_78021_20261205.xlsx",
            rows=[call_row(client_name="Романенко Ольга")],
        )

        _code, output = self.run_cli(self.base_args("--dry-run"), [])

        self.assertNotIn(CLIENT, output)
        self.assertNotIn("Романенко", output)

    def test_unresolved_admin_prompt_in_cli(self) -> None:
        make_report(
            self.reports / "Отчёт_183947_20261205.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            rows=[call_row(company=OTHER)],
        )
        args = [
            "--file",
            str(self.reports / "Отчёт_183947_20261205.xlsx"),
            "--db",
            str(self.db),
        ]

        code, _output = self.run_cli(args, ["1", "да"])

        self.assertEqual(code, 0)
        stored = self.store.get_mark(call_row(company=OTHER)["mark_key"])
        self.assertEqual(stored["admin_name"], "Зимилова О.")

    def test_cancel_in_dialog_writes_nothing(self) -> None:
        make_report(
            self.reports / "Отчёт_183947_20261205.xlsx",
            company=OTHER,
            admin_name="",
            admin_id="",
            rows=[call_row(company=OTHER)],
        )
        args = [
            "--file",
            str(self.reports / "Отчёт_183947_20261205.xlsx"),
            "--db",
            str(self.db),
        ]

        code, output = self.run_cli(args, ["5"])

        self.assertEqual(code, 0)
        self.assertIn("Импорт отменён", output)
        self.assertEqual(self.store.get_marks(), [])


if __name__ == "__main__":
    unittest.main()

