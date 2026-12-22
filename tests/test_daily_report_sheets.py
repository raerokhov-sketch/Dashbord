"""Экспорт ежедневного отчёта в Google Таблицы: поддельные объекты, без сети."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from dashboard import contact_log
from dashboard.admin_registry import Administrator
from dashboard.contact_log import ContactLogStore, default_contact_log_path
from dashboard.daily_report import (
    CallRow,
    DailyReport,
    ReportHeader,
    RevenueBlock,
    RevenueDay,
    call_row_values,
    call_sheet_header,
)
from dashboard.daily_report_sheets import (
    CALL_TITLE,
    SUMMARY_TITLE,
    load_sheet_settings,
    write_daily_report_sheets,
)
from dashboard.daily_report_xlsx import CALL_SHEET, SUMMARY_SHEET

COMPANY = "78021"
DAY = date(2026, 11, 18)
RELEASE = "DR-78021-20261118-01"
ADMIN = Administrator(id="adm-01", name="Иванова Мария")


class FakeSheetsClient:
    """Поддельный клиент Google Sheets: хранит значения листов в памяти."""

    def __init__(self, sheets: dict[str, list[list[str]]] | None = None) -> None:
        self.sheets: dict[str, list[list[str]]] = {
            name: [list(row) for row in rows]
            for name, rows in (sheets or {}).items()
        }
        self.created: list[str] = []
        self.writes: list[tuple[str, str, list[list[str]]]] = []
        self.cleared: list[tuple[str, str]] = []
        self.events: list[tuple[str, str, str]] = []

    def ensure_sheet(self, sheet: str, *, rows: int = 1000, columns: int = 26) -> int:
        if sheet not in self.sheets:
            self.sheets[sheet] = []
            self.created.append(sheet)
        return list(self.sheets).index(sheet)

    def read_values(self, sheet: str, range_a1: str) -> list[list[str]]:
        del range_a1
        return [list(row) for row in self.sheets.get(sheet, [])]

    def clear_values(self, sheet: str, range_a1: str) -> dict[str, str]:
        self.cleared.append((sheet, range_a1))
        self.events.append(("clear", sheet, range_a1))
        self.sheets[sheet] = []
        return {
            "spreadsheetId": "fake",
            "clearedRange": f"'{sheet}'!{range_a1}",
        }

    def write_values(
        self,
        sheet: str,
        range_a1: str,
        values: list[list[str]],
        *,
        value_input_option: str = "USER_ENTERED",
    ) -> dict[str, str]:
        del value_input_option
        grid = [list(row) for row in values]
        self.writes.append((sheet, range_a1, grid))
        self.events.append(("write", sheet, range_a1))
        self.sheets[sheet] = grid
        return {
            "spreadsheetId": "fake",
            "updatedRange": f"'{sheet}'!{range_a1}",
            "updatedRows": str(len(grid)),
            "updatedColumns": str(max((len(row) for row in grid), default=0)),
            "updatedCells": str(sum(len(row) for row in grid)),
        }


def _minimal_report(
    *,
    release_id: str = RELEASE,
    work_date: date = DAY,
    calls: tuple[CallRow, ...] = (),
) -> DailyReport:
    header = ReportHeader(
        company_id=COMPANY,
        company_title="Точка красоты",
        work_date=work_date,
        administrator=ADMIN,
        release_id=release_id,
        task_id=f"daily-report-{COMPANY}-{work_date:%Y%m%d}",
        generated_at=datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc),
        timezone_name="Europe/Moscow",
    )
    revenue = RevenueBlock(
        days=(
            RevenueDay(
                day=work_date,
                label="Сегодня",
                records_total=2,
                cancelled=0,
                pending=1,
                confirmed=1,
                visited=0,
                amount=1500.0,
                cancelled_amount=0.0,
                forecast="не готов",
            ),
            RevenueDay(
                day=work_date,
                label="Завтра",
                records_total=0,
                cancelled=0,
                pending=0,
                confirmed=0,
                visited=0,
                amount=0.0,
                cancelled_amount=0.0,
            ),
        )
    )
    return DailyReport(
        header=header,
        revenue=revenue,
        gantt=(),
        problems=(),
        windows=(),
        calls=tuple(calls),
    )


def _call(
    *,
    row_no: int = 1,
    mark_key: str = "mk-1",
    name: str = "Анна",
    client_key: str = "79001112233",
) -> CallRow:
    return CallRow(
        row_no=row_no,
        client_key=client_key,
        client_name=name,
        message="Здравствуйте! Есть удобное время.",
        category="Стрижка",
        stage="Активный",
        segment="Высокий",
        staff_id="11",
        staff_name="Мастер Анна",
        window_start=datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc),
        window_text="18.11 10:00",
        row_key=f"row-{row_no}",
        mark_key=mark_key,
    )


def _find_row_index(grid: list[list[str]], values: list[str]) -> int:
    width = len(values)
    for index, row in enumerate(grid):
        if list(row)[:width] == values and len(row) >= width:
            return index
    raise AssertionError(f"Строка не найдена: {values!r}")


def _label_value(grid: list[list[str]], label: str) -> str:
    for row in grid:
        if len(row) >= 2 and row[0] == label:
            return row[1]
    raise AssertionError(f"Поле шапки не найдено: {label!r}")


@pytest.fixture(autouse=True)
def isolated_default_contact_log(tmp_path, monkeypatch):
    """Путь базы по умолчанию на время теста — временный файл в `tmp_path`."""
    target = tmp_path / "contact_log.sqlite3"
    monkeypatch.setattr(contact_log, "default_contact_log_path", lambda: target)
    return target


class TemporaryStoreTestCase(unittest.TestCase):
    """Отметки пишутся только во временную БД теста, не в dashboard/.data."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary_directory.cleanup)
        self.contact_store = ContactLogStore(
            Path(self._temporary_directory.name) / "contact_log.sqlite3"
        )


class SheetCompositionTests(TemporaryStoreTestCase):
    def test_creates_both_sheets(self) -> None:
        client = FakeSheetsClient()

        write_daily_report_sheets(
            _minimal_report(calls=(_call(),)),
            client=client,
            contact_store=self.contact_store,
        )

        self.assertEqual(client.created, [SUMMARY_SHEET, CALL_SHEET])
        self.assertEqual(set(client.sheets), {SUMMARY_SHEET, CALL_SHEET})
        self.assertEqual(
            [sheet for sheet, _range, _values in client.writes],
            [SUMMARY_SHEET, CALL_SHEET],
        )

    def test_summary_block_has_header_and_sections(self) -> None:
        client = FakeSheetsClient()
        report = _minimal_report(calls=(_call(),))

        write_daily_report_sheets(
            report, client=client, contact_store=self.contact_store
        )

        grid = client.sheets[SUMMARY_SHEET]
        self.assertEqual(grid[0][0], SUMMARY_TITLE)
        self.assertTrue(_label_value(grid, "Дата работы").startswith("18.11.2026"))
        self.assertIn(COMPANY, _label_value(grid, "Филиал"))
        self.assertIn("Точка красоты", _label_value(grid, "Филиал"))
        self.assertEqual(_label_value(grid, "Администратор"), "Иванова Мария")
        self.assertEqual(_label_value(grid, "release_id"), RELEASE)
        first_column = [row[0] for row in grid if row]
        for section in (
            "1. Выручка",
            "2. Загрузка мастеров на сегодня",
            "3. Проблемные записи (три дня)",
            "4. Окошки и «Проверка переносов»",
        ):
            self.assertIn(section, first_column)
        flat = [cell for row in grid for cell in row]
        self.assertIn("Сумма услуг по записям", flat)

    def test_calls_columns_and_order_match_the_model(self) -> None:
        client = FakeSheetsClient()
        report = _minimal_report(calls=(_call(),))

        write_daily_report_sheets(
            report, client=client, contact_store=self.contact_store
        )

        grid = client.sheets[CALL_SHEET]
        headers = list(call_sheet_header())
        self.assertEqual(grid[0][0], CALL_TITLE)
        self.assertEqual(_label_value(grid, "release_id"), RELEASE)
        header_index = _find_row_index(grid, headers)
        self.assertEqual(list(grid[header_index])[: len(headers)], headers)
        values = call_row_values(report, report.calls[0])
        expected = [
            "" if values.get(name) is None else str(values.get(name))
            for name in headers
        ]
        self.assertEqual(list(grid[header_index + 1])[: len(headers)], expected)
        self.assertEqual(
            headers[:13],
            [
                "№",
                "Клиент",
                "Телефон",
                "Сообщение клиенту",
                "Категория",
                "Стадия",
                "Сегмент",
                "Мастер",
                "Окно",
                "Как связались",
                "Следующее действие",
                "Когда перезвонить",
                "Комментарий",
            ],
        )
        self.assertEqual(headers[13], "release_id")
        self.assertEqual(headers[-1], "schema_version")
        self.assertEqual(len(headers), 26)


class RepeatRunTests(TemporaryStoreTestCase):
    def test_same_release_overwrites_without_duplicates(self) -> None:
        client = FakeSheetsClient()
        report = _minimal_report(calls=(_call(),))
        write_daily_report_sheets(
            report, client=client, contact_store=self.contact_store
        )

        headers = list(call_sheet_header())
        grid = client.sheets[CALL_SHEET]
        header_index = _find_row_index(grid, headers)
        data_index = header_index + 1
        admin_channel = headers.index("Как связались")
        admin_comment = headers.index("Комментарий")
        client_cell = headers.index("Клиент")
        grid[data_index][admin_channel] = "WhatsApp"
        grid[data_index][admin_comment] = "перезвонил"
        grid[data_index][client_cell] = "испорчено"

        write_daily_report_sheets(
            report, client=client, contact_store=self.contact_store
        )

        grid = client.sheets[CALL_SHEET]
        self.assertEqual(
            sum(1 for row in grid if row and row[0] == CALL_TITLE), 1
        )
        self.assertEqual(
            sum(1 for row in grid if list(row)[: len(headers)] == headers), 1
        )
        header_index = _find_row_index(grid, headers)
        row = grid[header_index + 1]
        self.assertEqual(row[admin_channel], "WhatsApp")
        self.assertEqual(row[admin_comment], "перезвонил")
        self.assertEqual(row[client_cell], "Анна")
        summary = client.sheets[SUMMARY_SHEET]
        self.assertEqual(
            sum(1 for row in summary if row and row[0] == SUMMARY_TITLE), 1
        )
        releases = [row[1] for row in summary if row and row[0] == "release_id"]
        self.assertEqual(releases, [RELEASE])

    def test_new_release_adds_its_own_header_block(self) -> None:
        client = FakeSheetsClient()
        first = _minimal_report(calls=(_call(row_no=1, mark_key="mk-1"),))
        second_release = "DR-78021-20261119-01"
        second = _minimal_report(
            release_id=second_release,
            work_date=date(2026, 11, 19),
            calls=(_call(row_no=1, mark_key="mk-2", name="Борис"),),
        )

        write_daily_report_sheets(
            first, client=client, contact_store=self.contact_store
        )
        write_daily_report_sheets(
            second, client=client, contact_store=self.contact_store
        )

        headers = list(call_sheet_header())
        summary = client.sheets[SUMMARY_SHEET]
        calls = client.sheets[CALL_SHEET]
        for grid, title in ((summary, SUMMARY_TITLE), (calls, CALL_TITLE)):
            self.assertEqual(
                [row[1] for row in grid if row and row[0] == "release_id"],
                [RELEASE, second_release],
            )
            self.assertEqual(
                sum(1 for row in grid if row and row[0] == title), 2
            )
        self.assertEqual(
            sum(1 for row in calls if list(row)[: len(headers)] == headers), 2
        )
        mark_column = headers.index("mark_key")
        mark_keys = [
            row[mark_column]
            for row in calls
            if len(row) > mark_column and str(row[mark_column]).startswith("mk-")
        ]
        self.assertEqual(mark_keys, ["mk-1", "mk-2"])

    def test_two_runs_give_identical_sheet_content(self) -> None:
        client = FakeSheetsClient()
        report = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(
                    row_no=2,
                    mark_key="mk-2",
                    name="Борис",
                    client_key="79002223344",
                ),
            )
        )

        write_daily_report_sheets(
            report, client=client, contact_store=self.contact_store
        )
        first_summary = [list(row) for row in client.sheets[SUMMARY_SHEET]]
        first_calls = [list(row) for row in client.sheets[CALL_SHEET]]

        write_daily_report_sheets(
            report, client=client, contact_store=self.contact_store
        )

        self.assertEqual(client.sheets[SUMMARY_SHEET], first_summary)
        self.assertEqual(client.sheets[CALL_SHEET], first_calls)

    def test_write_clears_owned_range_then_updates_from_a1(self) -> None:
        client = FakeSheetsClient()

        write_daily_report_sheets(
            _minimal_report(calls=(_call(),)),
            client=client,
            contact_store=self.contact_store,
        )

        self.assertEqual(
            [(event, sheet) for event, sheet, _range in client.events],
            [
                ("clear", SUMMARY_SHEET),
                ("write", SUMMARY_SHEET),
                ("clear", CALL_SHEET),
                ("write", CALL_SHEET),
            ],
        )
        for event, _sheet, range_a1 in client.events:
            if event == "write":
                self.assertEqual(range_a1, "A1")
            else:
                self.assertTrue(range_a1.startswith("A1:"), range_a1)

    def test_manual_marks_are_transferred_by_client_key(self) -> None:
        client = FakeSheetsClient()
        first = _minimal_report(calls=(_call(row_no=1, mark_key="mk-old"),))
        write_daily_report_sheets(
            first, client=client, contact_store=self.contact_store
        )

        headers = list(call_sheet_header())
        grid = client.sheets[CALL_SHEET]
        header_index = _find_row_index(grid, headers)
        row = grid[header_index + 1]
        row[headers.index("Как связались")] = "WhatsApp"
        row[headers.index("Следующее действие")] = "Перезвонить клиенту"
        row[headers.index("Комментарий")] = "просил перезвонить"
        # Тот же клиент, но у строки сменился mark_key (другое окно).
        second = _minimal_report(calls=(_call(row_no=1, mark_key="mk-new"),))

        write_daily_report_sheets(
            second, client=client, contact_store=self.contact_store
        )

        grid = client.sheets[CALL_SHEET]
        header_index = _find_row_index(grid, headers)
        row = grid[header_index + 1]
        self.assertEqual(row[headers.index("mark_key")], "mk-new")
        self.assertEqual(row[headers.index("Клиент")], "Анна")
        self.assertEqual(row[headers.index("Как связались")], "WhatsApp")
        self.assertEqual(
            row[headers.index("Следующее действие")], "Перезвонить клиенту"
        )
        self.assertEqual(row[headers.index("Комментарий")], "просил перезвонить")

    def test_log_sheet_is_not_cleared_or_rewritten(self) -> None:
        log_rows = [["18.11.2026 09:00", "WhatsApp", "mk-1"]]
        client = FakeSheetsClient({"Журнал": log_rows})

        write_daily_report_sheets(
            _minimal_report(calls=(_call(),)),
            client=client,
            contact_store=self.contact_store,
        )

        self.assertEqual(
            client.sheets["Журнал"], [list(row) for row in log_rows]
        )
        self.assertNotIn("Журнал", [sheet for sheet, _range in client.cleared])
        self.assertNotIn(
            "Журнал", [sheet for sheet, _range, _grid in client.writes]
        )

    def test_legacy_blocks_are_dropped_and_marks_transferred(self) -> None:
        headers = list(call_sheet_header())
        legacy_row = [""] * len(headers)
        legacy_row[headers.index("Клиент")] = "Старый клиент"
        legacy_row[headers.index("client_key")] = "79001112233"
        legacy_row[headers.index("mark_key")] = "mk-legacy"
        legacy_row[headers.index("Как связались")] = "Telegram"
        legacy_row[headers.index("Комментарий")] = "старая отметка"
        client = FakeSheetsClient(
            {
                SUMMARY_SHEET: [
                    [SUMMARY_TITLE],
                    ["Выпуск", "СТАРЫЙ XLSX"],
                    [],
                    ["1. Выручка"],
                ],
                CALL_SHEET: [
                    [CALL_TITLE],
                    ["Дата работы: 21.12.2026 ..."],
                    [],
                    headers,
                    legacy_row,
                ],
            }
        )

        write_daily_report_sheets(
            _minimal_report(calls=(_call(),)),
            client=client,
            contact_store=self.contact_store,
        )

        summary = client.sheets[SUMMARY_SHEET]
        summary_text = " ".join(
            str(value) for row in summary for value in row if value
        )
        self.assertNotIn("СТАРЫЙ XLSX", summary_text)
        self.assertEqual(
            sum(1 for row in summary if row and row[0] == SUMMARY_TITLE), 1
        )
        calls = client.sheets[CALL_SHEET]
        calls_text = " ".join(
            str(value) for row in calls for value in row if value
        )
        self.assertNotIn("Старый клиент", calls_text)
        self.assertEqual(
            sum(1 for row in calls if row and row[0] == CALL_TITLE), 1
        )
        header_index = _find_row_index(calls, headers)
        row = calls[header_index + 1]
        self.assertEqual(row[headers.index("Клиент")], "Анна")
        self.assertEqual(row[headers.index("Как связались")], "Telegram")
        self.assertEqual(row[headers.index("Комментарий")], "старая отметка")

    def test_write_logs_clear_update_and_api_answers(self) -> None:
        client = FakeSheetsClient()
        messages: list[str] = []

        write_daily_report_sheets(
            _minimal_report(calls=(_call(),)),
            client=client,
            contact_store=self.contact_store,
            log=messages.append,
        )

        self.assertEqual(len(messages), 2)
        for message, sheet in zip(messages, (SUMMARY_SHEET, CALL_SHEET)):
            self.assertIn(f"лист «{sheet}»", message)
            self.assertIn("clear A1:", message)
            self.assertIn("update A1", message)
            self.assertIn("clearedRange=", message)
            self.assertIn("updatedRange=", message)

    def test_clear_covers_whole_used_range_of_sheet(self) -> None:
        client = FakeSheetsClient(
            {SUMMARY_SHEET: [["старое"] * 31 for _ in range(4)]}
        )

        write_daily_report_sheets(
            _minimal_report(calls=(_call(),)),
            client=client,
            contact_store=self.contact_store,
        )

        ranges = [
            range_a1
            for sheet, range_a1 in client.cleared
            if sheet == SUMMARY_SHEET
        ]
        self.assertEqual(len(ranges), 1)
        self.assertTrue(ranges[0].startswith("A1:AE"), ranges[0])


class WorkingDatabaseIsolationTests(unittest.TestCase):
    """Рабочая база `dashboard/.data/contact_log.sqlite3` тестами не меняется."""

    def _working_db_state(self) -> tuple[int, int] | None:
        path = default_contact_log_path()
        if not path.exists():
            return None
        stat = path.stat()
        return (stat.st_size, stat.st_mtime_ns)

    def test_write_without_explicit_store_does_not_touch_working_database(
        self,
    ) -> None:
        before = self._working_db_state()
        client = FakeSheetsClient()

        write_daily_report_sheets(
            _minimal_report(calls=(_call(),)), client=client
        )

        self.assertTrue(client.sheets.get(CALL_SHEET))
        self.assertEqual(self._working_db_state(), before)


class SettingsTests(unittest.TestCase):
    def test_defaults_match_the_xlsx_sheet_names(self) -> None:
        settings = load_sheet_settings(env={})

        self.assertEqual(settings["sheet_summary"], SUMMARY_SHEET)
        self.assertEqual(settings["sheet_calls"], CALL_SHEET)
        self.assertEqual(settings["timeout"], 30.0)
        self.assertEqual(settings["retries"], 3)

    def test_env_overrides_sheet_names(self) -> None:
        settings = load_sheet_settings(
            env={
                "GOOGLE_SPREADSHEET_ID": " copy-id ",
                "GOOGLE_SHEET_SUMMARY": "Итоги",
                "GOOGLE_SHEET_CALLS": "Позвонить",
                "GOOGLE_SHEETS_TIMEOUT": "12.5",
                "GOOGLE_SHEETS_RETRIES": "1",
            }
        )

        self.assertEqual(settings["spreadsheet_id"], "copy-id")
        self.assertEqual(settings["sheet_summary"], "Итоги")
        self.assertEqual(settings["sheet_calls"], "Позвонить")
        self.assertEqual(settings["timeout"], 12.5)
        self.assertEqual(settings["retries"], 1)


if __name__ == "__main__":
    unittest.main()

