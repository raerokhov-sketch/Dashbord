"""Экспорт ежедневного отчёта в Google Таблицы: поддельные объекты, без сети."""

from __future__ import annotations

import re
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from dashboard import contact_log
from dashboard.admin_registry import Administrator
from dashboard.contact_log import ContactLogStore, default_contact_log_path
from dashboard.daily_report import (
    CALL_CHANNEL_CHOICES,
    CALL_CHANNEL_COLUMN,
    CALL_CHANNEL_LINK_COLUMNS,
    CALL_LINK_COLUMNS,
    CALL_OPEN_COLUMN,
    NO_DATA,
    CallRow,
    DailyReport,
    GanttRow,
    ReportHeader,
    RevenueBlock,
    RevenueDay,
    TELEGRAM_COLUMN,
    call_row_values,
    call_sheet_header,
)
from dashboard.daily_report_sheets import (
    CALL_DATA_START_ROW,
    CALL_HEADER_ROW,
    CALL_PLAIN_CHANNELS,
    CALL_TITLE,
    SUMMARY_CHART_EMPTY_NOTE,
    SUMMARY_CHART_HIDDEN_STRATEGY,
    SUMMARY_CHART_TITLE,
    SUMMARY_TITLE,
    DailyReportSheetsError,
    SheetMarksSync,
    call_open_formula,
    import_report_from_sheets,
    load_sheet_settings,
    read_call_sheet_marks,
    read_report_from_sheets,
    reset_sheet_format,
    rewrite_call_sheet,
    rewrite_summary_sheet,
    write_daily_report_sheets,
)
from dashboard.daily_report_xlsx import (
    CALL_SHEET,
    SUMMARY_SHEET,
    write_daily_report_xlsx,
)
from dashboard.sheets.schema import column_letter

COMPANY = "78021"
DAY = date(2026, 11, 18)
RELEASE = "DR-78021-20261118-01"
ADMIN = Administrator(id="adm-01", name="Иванова Мария")
# Выбор администратора в шапке «Сводки»: второй активный администратор филиала.
ADMIN_SELECTED = "Михальцова Дарья"
ADMIN_CHOICES = (ADMIN.name, ADMIN_SELECTED)


class FakeSheetsClient:
    """Поддельный клиент Google Sheets: значения и разметка листов в памяти."""

    def __init__(
        self,
        sheets: dict[str, list[list[str]]] | None = None,
        *,
        rows: int = 200,
        columns: int = 26,
    ) -> None:
        self.sheets: dict[str, list[list[str]]] = {
            name: [list(row) for row in values]
            for name, values in (sheets or {}).items()
        }
        self.created: list[str] = []
        self.writes: list[tuple[str, str, list[list[str]]]] = []
        self.cleared: list[tuple[str, str]] = []
        self.events: list[tuple[str, str, str]] = []
        self.batches: list[list[dict[str, Any]]] = []
        self.requests: list[dict[str, Any]] = []
        self.grid: dict[str, dict[str, int]] = {
            name: {"rowCount": rows, "columnCount": columns}
            for name in self.sheets
        }
        self.merges: dict[str, list[dict[str, int]]] = {}
        self.charts: dict[str, list[dict[str, Any]]] = {}
        self.conditional_formats: dict[str, int] = {}
        self._next_chart_id = 100

    def ensure_sheet(
        self, sheet: str, *, rows: int = 1000, columns: int = 26
    ) -> int:
        if sheet not in self.sheets:
            self.sheets[sheet] = []
            self.grid[sheet] = {"rowCount": rows, "columnCount": columns}
            self.created.append(sheet)
        return list(self.sheets).index(sheet)

    def read_values(self, sheet: str, range_a1: str) -> list[list[str]]:
        del range_a1
        return [list(row) for row in self.sheets.get(sheet, [])]

    def spreadsheet_sheets(self) -> list[dict[str, Any]]:
        """Листы с разметкой — как отдаёт `spreadsheets.get`."""
        entries: list[dict[str, Any]] = []
        for sheet_id, name in enumerate(self.sheets):
            item: dict[str, Any] = {
                "properties": {
                    "sheetId": sheet_id,
                    "title": name,
                    "gridProperties": dict(
                        self.grid.get(name, {"rowCount": 200, "columnCount": 26})
                    ),
                }
            }
            if self.merges.get(name):
                item["merges"] = [dict(merge) for merge in self.merges[name]]
            if self.charts.get(name):
                item["charts"] = [dict(chart) for chart in self.charts[name]]
            if self.conditional_formats.get(name):
                item["conditionalFormats"] = [
                    {"ranges": []}
                    for _ in range(self.conditional_formats[name])
                ]
            entries.append(item)
        return entries

    def _sheet_name(self, sheet_id: int) -> str | None:
        names = list(self.sheets)
        return names[sheet_id] if 0 <= sheet_id < len(names) else None

    def batch_update(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        batch = [dict(item) for item in requests]
        self.batches.append(batch)
        for request in batch:
            self.requests.append(request)
            if "deleteEmbeddedObject" in request:
                object_id = int(request["deleteEmbeddedObject"]["objectId"])
                for name, charts in self.charts.items():
                    self.charts[name] = [
                        chart
                        for chart in charts
                        if int(chart["chartId"]) != object_id
                    ]
            elif "addChart" in request:
                chart = request["addChart"]["chart"]
                anchor = chart["position"]["overlayPosition"]["anchorCell"]
                name = self._sheet_name(int(anchor["sheetId"]))
                if name is not None:
                    self._next_chart_id += 1
                    self.charts.setdefault(name, []).append(
                        {"chartId": self._next_chart_id, "spec": chart["spec"]}
                    )
            elif "unmergeCells" in request:
                name = self._sheet_name(
                    int(request["unmergeCells"]["range"]["sheetId"])
                )
                if name is not None:
                    self.merges[name] = []
            elif "deleteConditionalFormatRule" in request:
                name = self._sheet_name(
                    int(request["deleteConditionalFormatRule"]["sheetId"])
                )
                if name is not None:
                    left = self.conditional_formats.get(name, 0)
                    self.conditional_formats[name] = max(left - 1, 0)
        return {"replies": []}

    @staticmethod
    def _start_row(range_a1: str) -> int:
        digits = "".join(char for char in str(range_a1 or "") if char.isdigit())
        return max(int(digits or "1"), 1)

    def clear_values(self, sheet: str, range_a1: str) -> dict[str, str]:
        self.cleared.append((sheet, range_a1))
        self.events.append(("clear", sheet, range_a1))
        start = self._start_row(range_a1) - 1
        existing = [list(row) for row in self.sheets.get(sheet, [])]
        # Очистка с N-й строки не трогает строки выше — как в Google Таблицах.
        self.sheets[sheet] = existing[:start]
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
        start = self._start_row(range_a1) - 1
        existing = [list(row) for row in self.sheets.get(sheet, [])]
        head = existing[:start]
        while len(head) < start:
            head.append([])
        self.sheets[sheet] = head + grid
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
    gantt: tuple[GanttRow, ...] = (),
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
        gantt=tuple(gantt),
        problems=(),
        windows=(),
        calls=tuple(calls),
    )


def _gantt_row(name: str = "Мастер Анна", percent: int | None = 67) -> GanttRow:
    """Строка диаграммы загрузки: мастер со сменой и процентом загрузки."""
    return GanttRow(
        day=DAY,
        staff_id="11",
        staff_name=name,
        cells=(),
        load_percent=percent,
        reliable=True,
        shift_known=True,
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
        expected[headers.index(CALL_OPEN_COLUMN)] = call_open_formula(
            header_index + 2, headers
        )
        self.assertEqual(list(grid[header_index + 1])[: len(headers)], expected)
        self.assertEqual(
            headers[:18],
            [
                "№",
                "Клиент",
                "Телефон",
                CALL_CHANNEL_COLUMN,
                CALL_OPEN_COLUMN,
                "Позвонить",
                "WhatsApp",
                "SMS",
                TELEGRAM_COLUMN,
                "Сообщение клиенту",
                "Следующее действие",
                "Когда перезвонить",
                "Категория",
                "Стадия",
                "Сегмент",
                "Мастер",
                "Окно",
                "Комментарий",
            ],
        )
        # Отдельного столбца «Как связались» больше нет: канал один — «Канал».
        self.assertNotIn("Как связались", headers)
        self.assertEqual(headers[18], "release_id")
        self.assertEqual(headers[-1], "schema_version")
        self.assertEqual(len(headers), 31)
    def test_excel_and_google_use_the_same_call_columns(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = FakeSheetsClient()
        rewrite_call_sheet(
            report, client=client, contact_store=self.contact_store
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.xlsx"
            write_daily_report_xlsx(report, path)
            workbook = load_workbook(path)
            try:
                calls = workbook[CALL_SHEET]
                header = next(
                    calls.iter_rows(
                        min_row=CALL_HEADER_ROW,
                        max_row=CALL_HEADER_ROW,
                        values_only=True,
                    )
                )
                row = next(
                    calls.iter_rows(
                        min_row=CALL_DATA_START_ROW,
                        max_row=CALL_DATA_START_ROW,
                        values_only=True,
                    )
                )
            finally:
                workbook.close()

        grid = client.sheets[CALL_SHEET]
        google_header = grid[CALL_HEADER_ROW - 1]
        google_row = grid[CALL_DATA_START_ROW - 1]
        values = call_row_values(report, report.calls[0])
        self.assertEqual(tuple(header), call_sheet_header())
        self.assertEqual(google_header, list(call_sheet_header()))
        for name in CALL_LINK_COLUMNS:
            index = google_header.index(name)
            self.assertEqual(row[index], values[name], name)
            self.assertEqual(google_row[index], values[name], name)



    def test_same_sheet_names_fail_before_writing(self) -> None:
        client = FakeSheetsClient()
        report = _minimal_report(calls=(_call(),))

        with self.assertRaises(DailyReportSheetsError) as caught:
            write_daily_report_sheets(
                report,
                client=client,
                sheet_summary="Кого позвать",
                sheet_calls="Кого позвать",
                contact_store=self.contact_store,
            )

        self.assertIn("разные названия", str(caught.exception))
        self.assertEqual(client.writes, [])
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.sheets, {})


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
        admin_channel = headers.index(CALL_CHANNEL_COLUMN)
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
        row[headers.index(CALL_CHANNEL_COLUMN)] = "WhatsApp"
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
        self.assertEqual(row[headers.index(CALL_CHANNEL_COLUMN)], "WhatsApp")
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
        legacy_row[headers.index(CALL_CHANNEL_COLUMN)] = "Telegram"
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
        self.assertEqual(row[headers.index(CALL_CHANNEL_COLUMN)], "Telegram")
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


def _flat_client(report: DailyReport) -> FakeSheetsClient:
    """Лист «Кого позвать» в текущей раскладке: шапка 1–9, клиенты с 10-й."""
    headers = list(call_sheet_header())
    rows: list[list[str]] = [[CALL_TITLE]]
    for label in (
        "Дата работы",
        "Филиал",
        "Администратор",
        "release_id",
        "Горизонт",
        "Сводка",
    ):
        rows.append([label, "значение"])
    rows.append([""])
    rows.append(headers)
    for item in report.calls:
        values = call_row_values(report, item)
        rows.append([str(values.get(name) or "") for name in headers])
    return FakeSheetsClient({CALL_SHEET: rows})


def _legacy_flat_client(report: DailyReport) -> FakeSheetsClient:
    """Старая раскладка: шапка столбцов в строке 1, клиенты с A2."""
    headers = list(call_sheet_header())
    rows: list[list[str]] = [headers]
    for item in report.calls:
        values = call_row_values(report, item)
        rows.append([str(values.get(name) or "") for name in headers])
    return FakeSheetsClient({CALL_SHEET: rows})


def _set_cell(
    client: FakeSheetsClient, row_no: int, name: str, value: str
) -> None:
    """Значение столбца `name` в строке данных `row_no` (1 — первая под шапкой)."""
    headers = list(call_sheet_header())
    index = CALL_DATA_START_ROW - 1 + (row_no - 1)
    client.sheets[CALL_SHEET][index][headers.index(name)] = value


def _block_client(report: DailyReport) -> FakeSheetsClient:
    """Лист «Кого позвать» в прежнем блочном формате с одной отметкой."""
    headers = list(call_sheet_header())
    marked = [""] * len(headers)
    marked[headers.index("mark_key")] = "mk-1"
    marked[headers.index("client_key")] = "79001112233"
    marked[headers.index("company_id")] = COMPANY
    marked[headers.index(CALL_CHANNEL_COLUMN)] = "звонок"
    rows = [
        [CALL_TITLE],
        ["Дата работы", "18.11.2026"],
        ["release_id", RELEASE],
        ["Сформирован", "2026-11-18T09:00:00"],
        headers,
        marked,
    ]
    return FakeSheetsClient({CALL_SHEET: rows})


class _DeafStore:
    """Поддельная база, которая «теряет» отметки: записано меньше, чем прочитано."""

    def upsert_marks(self, records) -> int:
        del records
        return 0


class SummarySheetCycleTests(TemporaryStoreTestCase):
    """Лист «Сводка» в цикле: снимок на момент запуска, перезапись целиком."""

    def test_rewrite_summary_clears_whole_sheet_and_writes_from_a1(self) -> None:
        report = _minimal_report()
        client = FakeSheetsClient(
            {SUMMARY_SHEET: [[f"старая строка {index}"] for index in range(5)]}
        )

        plan = rewrite_summary_sheet(report, client=client)

        self.assertEqual(len(client.cleared), 1)
        sheet, clear_range = client.cleared[0]
        self.assertEqual(sheet, SUMMARY_SHEET)
        self.assertTrue(clear_range.startswith("A1:"))
        self.assertEqual(
            [item[:2] for item in client.writes], [(SUMMARY_SHEET, "A1")]
        )
        grid = client.sheets[SUMMARY_SHEET]
        self.assertEqual(grid[0][0], SUMMARY_TITLE)
        self.assertEqual(len(grid[0]), plan.columns)
        self.assertEqual(len(grid), plan.rows_to_write)
        self.assertGreater(plan.rows_to_write, 1)
        self.assertGreater(plan.columns, 1)
        self.assertFalse(plan.dry_run)

    def test_rewrite_summary_twice_keeps_row_count(self) -> None:
        report = _minimal_report()
        client = FakeSheetsClient({SUMMARY_SHEET: [["старая строка"]]})

        first = rewrite_summary_sheet(report, client=client)
        rows_after_first = len(client.sheets[SUMMARY_SHEET])
        second = rewrite_summary_sheet(report, client=client)

        self.assertEqual(len(client.sheets[SUMMARY_SHEET]), rows_after_first)
        self.assertEqual(second.rows_to_write, first.rows_to_write)
        self.assertEqual(
            sum(
                1
                for row in client.sheets[SUMMARY_SHEET]
                if row and row[0] == SUMMARY_TITLE
            ),
            1,
        )

    def test_rewrite_summary_header_has_release_fields(self) -> None:
        report = _minimal_report()
        client = FakeSheetsClient()

        rewrite_summary_sheet(report, client=client)

        grid = client.sheets[SUMMARY_SHEET]
        date_value = _label_value(grid, "Дата работы")
        self.assertIn(report.header.work_date_text, date_value)
        self.assertIn(DAY.strftime("%d.%m.%Y"), date_value)
        self.assertIn(COMPANY, _label_value(grid, "Филиал"))
        self.assertEqual(_label_value(grid, "Администратор"), ADMIN.name)
        self.assertEqual(_label_value(grid, "release_id"), RELEASE)

    def test_rewrite_summary_resets_format_over_whole_grid(self) -> None:
        report = _minimal_report()
        client = FakeSheetsClient({SUMMARY_SHEET: [["старая строка"]]}, rows=200)
        client.merges[SUMMARY_SHEET] = [
            {
                "startRowIndex": 1,
                "endRowIndex": 2,
                "startColumnIndex": 0,
                "endColumnIndex": 26,
            }
        ]
        client.conditional_formats[SUMMARY_SHEET] = 2

        rewrite_summary_sheet(report, client=client)

        repeat = [item for item in client.requests if "repeatCell" in item]
        self.assertEqual(len(repeat), 1)
        self.assertEqual(
            repeat[0]["repeatCell"]["fields"], "userEnteredFormat"
        )
        self.assertEqual(repeat[0]["repeatCell"]["range"]["endRowIndex"], 200)
        self.assertEqual(
            repeat[0]["repeatCell"]["range"]["endColumnIndex"], 26
        )
        unmerge = [item for item in client.requests if "unmergeCells" in item]
        self.assertEqual(unmerge[0]["unmergeCells"]["range"]["endRowIndex"], 200)
        rules = [
            item
            for item in client.requests
            if "deleteConditionalFormatRule" in item
        ]
        self.assertEqual(len(rules), 2)
        self.assertEqual(client.merges[SUMMARY_SHEET], [])
        self.assertEqual(client.conditional_formats[SUMMARY_SHEET], 0)

    def test_summary_chart_replaces_previous_charts(self) -> None:
        report = _minimal_report(
            gantt=(
                _gantt_row("Александра", 67),
                _gantt_row("Елена", 40),
            )
        )
        client = FakeSheetsClient({SUMMARY_SHEET: [["старая строка"]]})
        client.charts[SUMMARY_SHEET] = [{"chartId": 11}, {"chartId": 12}]

        rewrite_summary_sheet(report, client=client)

        deleted = sorted(
            item["deleteEmbeddedObject"]["objectId"]
            for item in client.requests
            if "deleteEmbeddedObject" in item
        )
        self.assertEqual(deleted, [11, 12])
        added = [item["addChart"] for item in client.requests if "addChart" in item]
        self.assertEqual(len(added), 1)
        spec = added[0]["chart"]["spec"]
        self.assertEqual(spec["title"], SUMMARY_CHART_TITLE)
        series = spec["basicChart"]["series"][0]["series"]["sourceRange"]
        self.assertEqual(len(series["sources"]), 1)
        self.assertEqual(series["sources"][0]["startColumnIndex"], 1)
        self.assertEqual(series["sources"][0]["endColumnIndex"], 2)
        self.assertEqual(
            series["sources"][0]["endRowIndex"]
            - series["sources"][0]["startRowIndex"],
            3,
        )
        self.assertEqual(len(client.charts[SUMMARY_SHEET]), 1)

    def test_summary_chart_stays_single_after_second_run(self) -> None:
        report = _minimal_report(gantt=(_gantt_row(),))
        client = FakeSheetsClient({SUMMARY_SHEET: []})

        rewrite_summary_sheet(report, client=client)
        rewrite_summary_sheet(report, client=client)

        self.assertEqual(len(client.charts[SUMMARY_SHEET]), 1)
        added = [item for item in client.requests if "addChart" in item]
        deleted = [
            item for item in client.requests if "deleteEmbeddedObject" in item
        ]
        self.assertEqual(len(added), 2)
        self.assertEqual(len(deleted), 1)

    def test_summary_chart_spec_shows_hidden_rows(self) -> None:
        report = _minimal_report(
            gantt=(
                _gantt_row("Александра", 67),
                _gantt_row("Елена", 40),
            )
        )
        client = FakeSheetsClient({SUMMARY_SHEET: []})

        rewrite_summary_sheet(report, client=client)

        added = [item["addChart"] for item in client.requests if "addChart" in item]
        self.assertEqual(len(added), 1)
        chart = added[0]["chart"]
        spec = chart["spec"]
        # Служебные строки скрыты, поэтому без SHOW_ALL диаграмма пустая.
        self.assertEqual(spec["hiddenDimensionStrategy"], "SHOW_ALL")
        self.assertEqual(
            spec["hiddenDimensionStrategy"], SUMMARY_CHART_HIDDEN_STRATEGY
        )
        hidden = [
            item["updateDimensionProperties"]
            for item in client.requests
            if "updateDimensionProperties" in item
        ]
        self.assertEqual(len(hidden), 1)
        self.assertTrue(hidden[0]["properties"]["hiddenByUser"])
        block = hidden[0]["range"]
        self.assertEqual(block["dimension"], "ROWS")
        # Диапазон диаграммы — тот же блок строк: заголовок и мастера.
        basic = spec["basicChart"]
        self.assertEqual(basic["headerCount"], 1)
        series = basic["series"][0]["series"]["sourceRange"]["sources"][0]
        domain = basic["domains"][0]["domain"]["sourceRange"]["sources"][0]
        self.assertEqual(domain["startColumnIndex"], 0)
        self.assertEqual(domain["endColumnIndex"], 1)
        self.assertEqual(series["startColumnIndex"], 1)
        self.assertEqual(series["endColumnIndex"], 2)
        for source in (domain, series):
            self.assertEqual(source["sheetId"], block["sheetId"])
            self.assertEqual(source["startRowIndex"], block["startIndex"] + 1)
            self.assertEqual(source["endRowIndex"], block["endIndex"])
        # Позиция диаграммы: якорь в первой строке, правее блока данных.
        position = chart["position"]["overlayPosition"]
        anchor = position["anchorCell"]
        self.assertEqual(anchor["sheetId"], block["sheetId"])
        self.assertEqual(anchor["rowIndex"], 0)
        self.assertGreater(anchor["columnIndex"], 1)
        self.assertGreater(position["widthPixels"], 0)
        self.assertGreater(position["heightPixels"], 0)

    def test_summary_without_shift_writes_no_data_note(self) -> None:
        report = _minimal_report(gantt=(_gantt_row("Борис", None),))
        client = FakeSheetsClient({SUMMARY_SHEET: [["старая строка"]]})
        client.charts[SUMMARY_SHEET] = [{"chartId": 11}]
        messages: list[str] = []

        rewrite_summary_sheet(report, client=client, log=messages.append)

        # Диаграмма не строится, прежняя удалена.
        self.assertFalse([item for item in client.requests if "addChart" in item])
        self.assertEqual(client.charts[SUMMARY_SHEET], [])
        deleted = [
            item["deleteEmbeddedObject"]["objectId"]
            for item in client.requests
            if "deleteEmbeddedObject" in item
        ]
        self.assertEqual(deleted, [11])
        # Вместо диаграммы — видимая строка «нет данных».
        grid = client.sheets[SUMMARY_SHEET]
        notes = [
            index
            for index, row in enumerate(grid)
            if row and row[0] == SUMMARY_CHART_EMPTY_NOTE
        ]
        self.assertEqual(len(notes), 1)
        self.assertEqual(
            SUMMARY_CHART_EMPTY_NOTE,
            "нет данных: нет мастеров с подтверждённой сменой",
        )
        cells = [cell for row in grid for cell in row]
        self.assertNotIn(SUMMARY_CHART_TITLE, cells)
        self.assertTrue(any(SUMMARY_CHART_EMPTY_NOTE in text for text in messages))
        # Строка показана: скрытие снимается, а не тянется с прошлого запуска.
        unhide = [
            item["updateDimensionProperties"]
            for item in client.requests
            if "updateDimensionProperties" in item
        ]
        self.assertEqual(len(unhide), 1)
        self.assertFalse(unhide[0]["properties"]["hiddenByUser"])
        self.assertEqual(unhide[0]["range"]["startIndex"], notes[0])
        self.assertEqual(unhide[0]["range"]["endIndex"], notes[0] + 1)

    def test_summary_without_any_gantt_writes_no_data_note(self) -> None:
        report = _minimal_report()
        client = FakeSheetsClient({SUMMARY_SHEET: []})

        rewrite_summary_sheet(report, client=client)

        self.assertFalse([item for item in client.requests if "addChart" in item])
        cells = [cell for row in client.sheets[SUMMARY_SHEET] for cell in row]
        self.assertIn(SUMMARY_CHART_EMPTY_NOTE, cells)

    def test_summary_no_data_note_then_chart_hides_block_again(self) -> None:
        client = FakeSheetsClient({SUMMARY_SHEET: []})

        rewrite_summary_sheet(_minimal_report(), client=client)
        rewrite_summary_sheet(
            _minimal_report(gantt=(_gantt_row("Александра", 67),)), client=client
        )

        self.assertEqual(len(client.charts[SUMMARY_SHEET]), 1)
        changes = [
            item["updateDimensionProperties"]
            for item in client.requests
            if "updateDimensionProperties" in item
        ]
        hidden = [
            change for change in changes if change["properties"]["hiddenByUser"]
        ]
        self.assertEqual(len(hidden), 1)
        cells = [cell for row in client.sheets[SUMMARY_SHEET] for cell in row]
        self.assertNotIn(SUMMARY_CHART_EMPTY_NOTE, cells)
        self.assertIn(SUMMARY_CHART_TITLE, cells)

    def test_chart_failure_stops_with_sheet_error(self) -> None:
        class _NoChartClient(FakeSheetsClient):
            def batch_update(self, requests):  # type: ignore[override]
                for request in requests:
                    if "addChart" in request:
                        raise RuntimeError("Google не принял диаграмму")
                return super().batch_update(requests)

        report = _minimal_report(gantt=(_gantt_row(),))
        client = _NoChartClient({SUMMARY_SHEET: []})

        with self.assertRaises(DailyReportSheetsError) as caught:
            rewrite_summary_sheet(report, client=client)

        self.assertIn("диаграмма", str(caught.exception))
        self.assertIn(SUMMARY_CHART_TITLE, str(caught.exception))

    def test_rewrite_summary_dry_run_does_not_write(self) -> None:
        report = _minimal_report()
        client = FakeSheetsClient({SUMMARY_SHEET: [["старая строка"]]})
        before = [list(row) for row in client.sheets[SUMMARY_SHEET]]
        messages: list[str] = []

        plan = rewrite_summary_sheet(
            report, client=client, dry_run=True, log=messages.append
        )

        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])
        self.assertEqual(client.batches, [])
        self.assertEqual(client.sheets[SUMMARY_SHEET], before)
        self.assertTrue(plan.dry_run)
        self.assertGreater(plan.rows_to_write, 0)
        self.assertGreater(plan.columns, 0)
        self.assertTrue(
            any("строк ×" in text and "столбцов" in text for text in messages)
        )


class SummaryGanttBlockTests(unittest.TestCase):
    """Блок загрузки на «Сводке»: «нет данных» вместо нуля и прочерка."""

    def _grid(self, gantt: tuple[GanttRow, ...]) -> list[list[str]]:
        client = FakeSheetsClient()
        rewrite_summary_sheet(
            _minimal_report(gantt=gantt),
            client=client,
            admin_names=ADMIN_CHOICES,
        )
        return client.sheets[SUMMARY_SHEET]

    @staticmethod
    def _master_row(grid: list[list[str]], name: str) -> list[str]:
        for row in grid:
            if row and row[0] == name:
                return row
        raise AssertionError(f"Мастер не найден: {name!r}")

    def test_unknown_shift_has_no_data_instead_of_zero(self) -> None:
        unknown = GanttRow(
            day=DAY,
            staff_id="99",
            staff_name="Борис",
            cells=(),
            shift_known=False,
        )

        row = self._master_row(self._grid((unknown,)), "Борис")

        self.assertEqual(row[2], NO_DATA)
        # Прочерк читался бы как «окон нет»: у неизвестной смены «нет данных».
        self.assertEqual(row[3], NO_DATA)
        self.assertEqual(
            row[4],
            f"доступно {NO_DATA}, занято {NO_DATA}, свободно {NO_DATA}",
        )

    def test_confirmed_full_shift_keeps_zero_free_minutes(self) -> None:
        busy = GanttRow(
            day=DAY,
            staff_id="77",
            staff_name="Вера",
            cells=(),
            free_intervals=(),
            free_minutes=0.0,
            available_minutes=600.0,
            occupied_minutes=600.0,
            load_percent=100,
            shift_known=True,
        )

        row = self._master_row(self._grid((busy,)), "Вера")

        self.assertEqual(row[2], "100%")
        self.assertEqual(row[3], "—")
        self.assertEqual(row[4], "доступно 600, занято 600, свободно 0")


def _summary_client(admin: str, release: str) -> FakeSheetsClient:
    """«Сводка» прошлого запуска: шапка с выбранным администратором."""
    rows: list[list[str]] = [[SUMMARY_TITLE]]
    for label, value in (
        ("Дата работы", f"{DAY:%d.%m.%Y} (среда)"),
        ("Филиал", f"филиал {COMPANY}"),
        ("Администратор", admin),
        ("release_id", release),
    ):
        rows.append([label, value])
    return FakeSheetsClient({SUMMARY_SHEET: rows})


class SummaryAdminChoiceTests(unittest.TestCase):
    """Выбор администратора в шапке «Сводки»: список и сохранение выбора."""

    def _rule(self, client: FakeSheetsClient) -> dict[str, Any]:
        rules = [
            item["setDataValidation"]
            for item in client.requests
            if "setDataValidation" in item
        ]
        self.assertEqual(len(rules), 1)
        return rules[0]

    def _admin(self, client: FakeSheetsClient) -> str:
        return _label_value(client.sheets[SUMMARY_SHEET], "Администратор")

    def test_admin_cell_gets_list_of_active_admins(self) -> None:
        client = FakeSheetsClient()

        rewrite_summary_sheet(
            _minimal_report(), client=client, admin_names=ADMIN_CHOICES
        )

        rule = self._rule(client)
        grid = client.sheets[SUMMARY_SHEET]
        index = next(
            position
            for position, row in enumerate(grid)
            if row and row[0] == "Администратор"
        )
        self.assertEqual(rule["range"]["startRowIndex"], index)
        self.assertEqual(rule["range"]["endRowIndex"], index + 1)
        self.assertEqual(rule["range"]["startColumnIndex"], 1)
        self.assertEqual(rule["range"]["endColumnIndex"], 2)
        self.assertEqual(rule["rule"]["condition"]["type"], "ONE_OF_LIST")
        self.assertEqual(
            [
                item["userEnteredValue"]
                for item in rule["rule"]["condition"]["values"]
            ],
            list(ADMIN_CHOICES),
        )
        self.assertTrue(rule["rule"]["showCustomUi"])
        self.assertTrue(rule["rule"]["strict"])

    def test_same_release_keeps_selected_admin(self) -> None:
        client = _summary_client(ADMIN_SELECTED, RELEASE)
        messages: list[str] = []

        plan = rewrite_summary_sheet(
            _minimal_report(),
            client=client,
            admin_names=ADMIN_CHOICES,
            log=messages.append,
        )

        self.assertEqual(self._admin(client), ADMIN_SELECTED)
        self.assertEqual(plan.admin_name, ADMIN_SELECTED)
        self.assertEqual(plan.admin_source, "выбор")
        self.assertTrue(
            any(
                f"администратор: {ADMIN_SELECTED} (из выбора)" in text
                for text in messages
            )
        )

    def test_new_release_resets_admin_to_report(self) -> None:
        client = _summary_client(ADMIN_SELECTED, "DR-78021-20261117-01")
        messages: list[str] = []

        plan = rewrite_summary_sheet(
            _minimal_report(),
            client=client,
            admin_names=ADMIN_CHOICES,
            log=messages.append,
        )

        self.assertEqual(self._admin(client), ADMIN.name)
        self.assertEqual(plan.admin_name, ADMIN.name)
        self.assertEqual(plan.admin_source, "отчёт")
        self.assertTrue(
            any("(из отчёта)" in text and "выпуск" in text for text in messages)
        )

    def test_admin_outside_list_is_replaced_with_reason(self) -> None:
        client = _summary_client("Кто-то Другой", RELEASE)
        messages: list[str] = []

        rewrite_summary_sheet(
            _minimal_report(),
            client=client,
            admin_names=ADMIN_CHOICES,
            log=messages.append,
        )

        self.assertEqual(self._admin(client), ADMIN.name)
        self.assertTrue(
            any("вне списка" in text and "(из отчёта)" in text for text in messages)
        )

    def test_empty_admin_list_skips_validation(self) -> None:
        client = FakeSheetsClient()
        messages: list[str] = []

        rewrite_summary_sheet(
            _minimal_report(), client=client, admin_names=(), log=messages.append
        )

        self.assertFalse(
            [item for item in client.requests if "setDataValidation" in item]
        )
        self.assertEqual(self._admin(client), ADMIN.name)
        self.assertTrue(any("проверка данных" in text for text in messages))

    def test_marks_import_takes_admin_from_chosen_cell(self) -> None:
        client = _summary_client(ADMIN_SELECTED, RELEASE)
        rewrite_summary_sheet(
            _minimal_report(), client=client, admin_names=ADMIN_CHOICES
        )

        imported = read_report_from_sheets(client, company_id=COMPANY)

        self.assertEqual(imported.admin_name, ADMIN_SELECTED)
        self.assertEqual(imported.work_date, DAY)
        self.assertEqual(imported.release_id, RELEASE)



class SettingsTests(unittest.TestCase):
    def test_defaults_match_the_xlsx_sheet_names(self) -> None:
        settings = load_sheet_settings(env={})

        self.assertEqual(settings["sheet_summary"], SUMMARY_SHEET)
        self.assertEqual(settings["sheet_calls"], CALL_SHEET)
        self.assertEqual(settings["timeout"], 30.0)
        self.assertEqual(settings["retries"], 3)

    def test_branch_spreadsheet_id_is_used_first(self) -> None:
        env = {
            "GOOGLE_SPREADSHEET_ID": "common",
            "GOOGLE_SPREADSHEET_ID_578943": " branch-id ",
        }

        self.assertEqual(
            load_sheet_settings(env=env, company_id="578943")["spreadsheet_id"],
            "branch-id",
        )
        self.assertEqual(
            load_sheet_settings(env=env, company_id="78021")["spreadsheet_id"],
            "common",
        )
        self.assertEqual(
            load_sheet_settings(env=env)["spreadsheet_id"], "common"
        )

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


class DailyCycleTests(TemporaryStoreTestCase):
    """Суточный цикл: отметки из листа → SQLite → очистка A2 → новые строки."""

    def test_marks_from_sheet_are_stored_in_sqlite_before_cleaning(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "WhatsApp")
        _set_cell(client, 1, "Комментарий", "перезвонить утром")

        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        self.assertEqual((synced.marks_read, synced.marks_stored), (1, 1))
        self.assertEqual(client.writes, [])
        self.assertEqual(client.cleared, [])
        stored = self.contact_store.get_mark("mk-1")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["contact_status"], "whatsapp")
        self.assertEqual(stored["comment"], "перезвонить утром")
        self.assertEqual(stored["work_date"], DAY.isoformat())

    def test_empty_sheet_cell_does_not_erase_saved_mark(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "Telegram")
        _set_cell(client, 1, "Следующее действие", "перезвонить")
        read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "")
        _set_cell(client, 1, "Следующее действие", "")
        read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        stored = self.contact_store.get_mark("mk-1")
        self.assertEqual(stored["contact_status"], "telegram")
        self.assertEqual(stored["next_action"], "перезвонить")

    def test_rewrite_clears_only_from_a10_and_keeps_header(self) -> None:
        first = _minimal_report(calls=(_call(),))
        client = _flat_client(first)
        _set_cell(client, 1, "Комментарий", "пометка")
        headers = list(call_sheet_header())
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )
        second = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(row_no=2, mark_key="mk-2", client_key="79002223344"),
            )
        )

        plan = rewrite_call_sheet(
            second,
            client=client,
            contact_store=self.contact_store,
            synced=synced,
        )

        expected_clear = f"A{CALL_DATA_START_ROW}:{column_letter(len(headers))}{CALL_DATA_START_ROW}"
        self.assertEqual(client.cleared, [(CALL_SHEET, expected_clear)])
        self.assertEqual(
            [item[:2] for item in client.writes],
            [(CALL_SHEET, "A1"), (CALL_SHEET, f"A{CALL_DATA_START_ROW}")],
        )
        grid = client.sheets[CALL_SHEET]
        self.assertEqual(grid[CALL_HEADER_ROW - 1], headers)
        self.assertEqual(len(grid), CALL_DATA_START_ROW - 1 + 2)
        self.assertEqual(plan.rows_to_clear, 1)
        self.assertEqual(plan.rows_to_write, 2)
        self.assertFalse(plan.dry_run)
        self.assertEqual(plan.marks_read, 1)
        self.assertEqual(plan.marks_stored, 1)

    def test_call_sheet_header_rows_and_clients_from_row_ten(self) -> None:
        report = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(row_no=2, mark_key="mk-2", client_key="79002223344"),
            )
        )
        client = FakeSheetsClient()

        plan = rewrite_call_sheet(
            report,
            client=client,
            contact_store=self.contact_store,
            synced=SheetMarksSync(
                company_id=COMPANY,
                sheet=CALL_SHEET,
                rows_read=0,
                marks_read=0,
                marks_stored=0,
            ),
        )

        grid = client.sheets[CALL_SHEET]
        self.assertEqual(grid[0][0], CALL_TITLE)
        labels = [row[0] for row in grid[1 : CALL_HEADER_ROW - 2]]
        self.assertEqual(
            labels,
            ["Дата работы", "Филиал", "Администратор", "release_id", "Горизонт", "Сводка"],
        )
        self.assertFalse(any(str(cell).strip() for cell in grid[CALL_HEADER_ROW - 2]))
        self.assertEqual(grid[CALL_HEADER_ROW - 1], list(call_sheet_header()))
        self.assertEqual(len(grid), CALL_DATA_START_ROW - 1 + 2)
        self.assertEqual(plan.header_range, f"A1:{column_letter(len(call_sheet_header()))}{CALL_HEADER_ROW}")
        self.assertEqual(plan.data_range.split(":")[0], f"A{CALL_DATA_START_ROW}")
        self.assertEqual(client.cleared, [])
        self.assertEqual([item[:2] for item in client.writes], [(CALL_SHEET, "A1")])

    def test_dry_run_shows_plan_and_does_not_touch_sheet(self) -> None:
        first = _minimal_report(calls=(_call(),))
        client = _flat_client(first)
        _set_cell(client, 1, "Комментарий", "пометка")
        before = [list(row) for row in client.sheets[CALL_SHEET]]
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )
        second = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(row_no=2, mark_key="mk-2", client_key="79002223344"),
            )
        )
        messages: list[str] = []

        plan = rewrite_call_sheet(
            second,
            client=client,
            contact_store=self.contact_store,
            synced=synced,
            dry_run=True,
            log=messages.append,
        )

        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])
        self.assertEqual(client.sheets[CALL_SHEET], before)
        self.assertTrue(plan.dry_run)
        self.assertEqual(plan.rows_to_clear, 1)
        self.assertEqual(plan.rows_to_write, 2)
        self.assertTrue(any("пробный запуск" in text for text in messages))

    def test_mark_without_mark_key_stops_before_cleaning(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, "mark_key", "")
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "звонок")

        with self.assertRaises(DailyReportSheetsError) as caught:
            read_call_sheet_marks(
                client,
                contact_store=self.contact_store,
                company_id=COMPANY,
                work_date=DAY,
            )

        self.assertIn("mark_key", str(caught.exception))
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])

    def test_missing_mark_columns_stops_before_cleaning(self) -> None:
        headers = [name for name in call_sheet_header() if name != "mark_key"]
        client = FakeSheetsClient({CALL_SHEET: [headers, [""] * len(headers)]})

        with self.assertRaises(DailyReportSheetsError) as caught:
            read_call_sheet_marks(
                client,
                contact_store=self.contact_store,
                company_id=COMPANY,
                work_date=DAY,
            )

        self.assertIn("mark_key", str(caught.exception))
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])

    def test_marks_are_read_from_old_layout_header_in_row_one(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _legacy_flat_client(report)
        headers = list(call_sheet_header())
        client.sheets[CALL_SHEET][1][headers.index(CALL_CHANNEL_COLUMN)] = "звонок"

        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        self.assertEqual((synced.marks_read, synced.marks_stored), (1, 1))
        self.assertEqual(
            self.contact_store.get_mark("mk-1")["contact_status"], "call"
        )
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])

    def test_marks_are_read_from_new_layout_header_in_row_nine(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "WhatsApp")

        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        self.assertEqual((synced.marks_read, synced.marks_stored), (1, 1))
        self.assertEqual(
            self.contact_store.get_mark("mk-1")["contact_status"], "whatsapp"
        )
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])
    def test_link_columns_do_not_hide_marks(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "WhatsApp")
        _set_cell(client, 1, "Комментарий", "пометка")

        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        self.assertEqual((synced.marks_read, synced.marks_stored), (1, 1))
        saved = self.contact_store.get_mark("mk-1")
        self.assertEqual(saved["contact_status"], "whatsapp")
        self.assertEqual(saved["comment"], "пометка")

    def test_links_are_written_as_values_next_to_phone_and_message(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)

        rewrite_call_sheet(
            report, client=client, contact_store=self.contact_store
        )

        headers = list(call_sheet_header())
        row = client.sheets[CALL_SHEET][CALL_DATA_START_ROW - 1]
        values = call_row_values(report, report.calls[0])
        self.assertEqual(len(row), len(headers))
        self.assertEqual(row[headers.index("Телефон")], "79001112233")
        self.assertEqual(row[headers.index("Позвонить")], "tel:+79001112233")
        self.assertEqual(
            row[headers.index(TELEGRAM_COLUMN)], "https://t.me/+79001112233"
        )
        for name, prefix in (
            ("WhatsApp", "https://wa.me/79001112233?text="),
            ("SMS", "sms:+79001112233?&body="),
        ):
            self.assertTrue(row[headers.index(name)].startswith(prefix), name)
            self.assertNotIn(" ", row[headers.index(name)])
        for name in CALL_LINK_COLUMNS:
            # Ссылки пишутся значениями: формула HYPERLINK не нужна.
            self.assertFalse(row[headers.index(name)].startswith("="), name)
        self.assertEqual(
            row[headers.index("Сообщение клиенту")], report.calls[0].message
        )
        expected = [str(values.get(name) or "") for name in headers]
        expected[headers.index(CALL_OPEN_COLUMN)] = call_open_formula(
            CALL_DATA_START_ROW, headers
        )
        self.assertEqual(row, expected)

    def test_clear_and_header_ranges_cover_every_header_column(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        headers = list(call_sheet_header())
        last_column = column_letter(len(headers))

        plan = rewrite_call_sheet(
            report, client=client, contact_store=self.contact_store
        )

        self.assertEqual(len(headers), 31)
        self.assertEqual(plan.header_range, f"A1:{last_column}{CALL_HEADER_ROW}")
        self.assertEqual(
            plan.data_range,
            f"A{CALL_DATA_START_ROW}:{last_column}{CALL_DATA_START_ROW}",
        )
        self.assertEqual(
            plan.clear_range,
            f"A{CALL_DATA_START_ROW}:{last_column}{CALL_DATA_START_ROW}",
        )
        self.assertEqual(len(client.writes[-1][2][0]), len(headers))



    def test_sheet_without_mark_key_stops_and_stays_untouched(self) -> None:
        report = _minimal_report(calls=(_call(),))
        rows = [["Кого позвать"], ["Дата работы", "18.11.2026"], ["Клиент", "Анна"]]
        client = FakeSheetsClient({CALL_SHEET: rows})
        before = [list(row) for row in client.sheets[CALL_SHEET]]

        with self.assertRaises(DailyReportSheetsError) as caught:
            read_call_sheet_marks(
                client,
                contact_store=self.contact_store,
                company_id=COMPANY,
                work_date=DAY,
            )
        self.assertIn("mark_key", str(caught.exception))

        with self.assertRaises(DailyReportSheetsError) as rewrite_error:
            rewrite_call_sheet(
                report,
                client=client,
                contact_store=self.contact_store,
                synced=None,
                reset_sheet=True,
            )
        self.assertIn("mark_key", str(rewrite_error.exception))
        self.assertEqual(client.sheets[CALL_SHEET], before)
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])
        self.assertEqual(client.batches, [])

    def test_mark_columns_without_key_column_stop_before_cleaning(self) -> None:
        headers = [name for name in call_sheet_header() if name != "client_key"]
        row = [""] * len(headers)
        row[0] = "Анна"
        row[headers.index(CALL_CHANNEL_COLUMN)] = "звонок"
        client = FakeSheetsClient({CALL_SHEET: [headers, row]})

        with self.assertRaises(DailyReportSheetsError) as caught:
            read_call_sheet_marks(
                client,
                contact_store=self.contact_store,
                company_id=COMPANY,
                work_date=DAY,
            )

        self.assertIn("client_key", str(caught.exception))
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])

    def test_not_saved_marks_stop_before_cleaning(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "WhatsApp")

        with self.assertRaises(DailyReportSheetsError) as caught:
            read_call_sheet_marks(
                client,
                contact_store=_DeafStore(),
                company_id=COMPANY,
                work_date=DAY,
            )
        self.assertIn("не сохранены", str(caught.exception))
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])

        synced = SheetMarksSync(
            company_id=COMPANY,
            sheet=CALL_SHEET,
            rows_read=2,
            marks_read=2,
            marks_stored=1,
        )
        with self.assertRaises(DailyReportSheetsError) as rewrite_error:
            rewrite_call_sheet(
                report,
                client=client,
                contact_store=self.contact_store,
                synced=synced,
            )
        self.assertIn("не сохранены", str(rewrite_error.exception))
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])

    def test_flat_rows_match_call_row_values(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, "Комментарий", "пометка")
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        rewrite_call_sheet(
            report,
            client=client,
            contact_store=self.contact_store,
            synced=synced,
        )

        headers = list(call_sheet_header())
        values = call_row_values(report, report.calls[0])
        expected = [str(values.get(name) or "") for name in headers]
        expected[headers.index(CALL_OPEN_COLUMN)] = call_open_formula(
            CALL_DATA_START_ROW, headers
        )
        grid = client.sheets[CALL_SHEET]
        self.assertEqual(grid[CALL_HEADER_ROW - 1], headers)
        self.assertEqual(len(grid[CALL_DATA_START_ROW - 1]), len(headers))
        self.assertEqual(grid[CALL_DATA_START_ROW - 1], expected)

    def test_flat_sheet_rewrite_keeps_header_rows_and_replaces_clients(self) -> None:
        first = _minimal_report(calls=(_call(),))
        client = _flat_client(first)
        _set_cell(client, 1, "Комментарий", "пометка")
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )
        second = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(row_no=2, mark_key="mk-2", client_key="79002223344"),
            )
        )

        rewrite_call_sheet(
            second,
            client=client,
            contact_store=self.contact_store,
            synced=synced,
        )

        grid = client.sheets[CALL_SHEET]
        self.assertEqual(grid[0][0], CALL_TITLE)
        self.assertEqual(grid[CALL_HEADER_ROW - 1], list(call_sheet_header()))
        self.assertEqual(len(grid), CALL_DATA_START_ROW - 1 + 2)
        self.assertEqual(grid[CALL_DATA_START_ROW - 1][0], "1")
        self.assertEqual(grid[CALL_DATA_START_ROW][0], "2")

    def test_empty_sheet_gets_full_layout_from_row_one(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = FakeSheetsClient()
        headers = list(call_sheet_header())

        plan = rewrite_call_sheet(
            report,
            client=client,
            contact_store=self.contact_store,
            synced=SheetMarksSync(
                company_id=COMPANY,
                sheet=CALL_SHEET,
                rows_read=0,
                marks_read=0,
                marks_stored=0,
            ),
        )

        self.assertEqual([item[:2] for item in client.writes], [(CALL_SHEET, "A1")])
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.sheets[CALL_SHEET][0][0], CALL_TITLE)
        self.assertEqual(client.sheets[CALL_SHEET][CALL_HEADER_ROW - 1], headers)
        self.assertEqual(len(client.sheets[CALL_SHEET]), CALL_DATA_START_ROW - 1 + 1)
        self.assertEqual(plan.rows_to_write, 1)
        self.assertFalse(plan.reset_sheet)

    def test_sheet_without_column_header_is_not_cleared(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = FakeSheetsClient({CALL_SHEET: [["Дата работы", "18.11.2026"]]})
        synced = SheetMarksSync(
            company_id=COMPANY,
            sheet=CALL_SHEET,
            rows_read=1,
            marks_read=0,
            marks_stored=0,
        )

        with self.assertRaises(DailyReportSheetsError) as caught:
            rewrite_call_sheet(
                report,
                client=client,
                contact_store=self.contact_store,
                synced=synced,
            )

        self.assertIn("mark_key", str(caught.exception))
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])
        self.assertEqual(client.batches, [])

    def test_block_sheet_with_marks_is_kept_without_reset_flag(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _block_client(report)
        before = [list(row) for row in client.sheets[CALL_SHEET]]
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        self.assertEqual((synced.marks_read, synced.marks_stored), (1, 1))
        self.assertEqual(
            self.contact_store.get_mark("mk-1")["contact_status"], "call"
        )
        with self.assertRaises(DailyReportSheetsError):
            rewrite_call_sheet(
                report,
                client=client,
                contact_store=self.contact_store,
                synced=synced,
            )

        self.assertEqual(client.sheets[CALL_SHEET], before)
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])

    def test_reset_sheet_turns_block_into_flat_layout(self) -> None:
        first = _minimal_report(calls=(_call(),))
        client = _block_client(first)
        before = [list(row) for row in client.sheets[CALL_SHEET]]
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )
        report = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(row_no=2, mark_key="mk-2", client_key="79002223344"),
            )
        )
        headers = list(call_sheet_header())
        messages: list[str] = []

        plan = rewrite_call_sheet(
            report,
            client=client,
            contact_store=self.contact_store,
            synced=synced,
            reset_sheet=True,
            log=messages.append,
        )

        expected_clear = f"A1:{column_letter(len(headers))}{len(before)}"
        self.assertEqual(client.cleared, [(CALL_SHEET, expected_clear)])
        self.assertEqual([item[:2] for item in client.writes], [(CALL_SHEET, "A1")])
        grid = client.sheets[CALL_SHEET]
        self.assertEqual(grid[CALL_HEADER_ROW - 1], headers)
        self.assertEqual(len(grid), CALL_DATA_START_ROW - 1 + 2)
        self.assertTrue(plan.reset_sheet)
        self.assertEqual(plan.rows_to_clear, len(before))
        self.assertEqual(plan.rows_to_write, 2)
        self.assertTrue(
            any("прочитано 1, сохранено в SQLite 1" in text for text in messages)
        )

    def test_reset_sheet_dry_run_does_not_write(self) -> None:
        first = _minimal_report(calls=(_call(),))
        client = _block_client(first)
        before = [list(row) for row in client.sheets[CALL_SHEET]]
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )
        messages: list[str] = []

        plan = rewrite_call_sheet(
            first,
            client=client,
            contact_store=self.contact_store,
            synced=synced,
            reset_sheet=True,
            dry_run=True,
            log=messages.append,
        )

        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])
        self.assertEqual(client.sheets[CALL_SHEET], before)
        self.assertTrue(plan.reset_sheet)
        self.assertTrue(any("сброс формата" in text for text in messages))
        self.assertTrue(any("шапка" in text for text in messages))

    def test_reset_sheet_stops_when_marks_do_not_match(self) -> None:
        first = _minimal_report(calls=(_call(),))
        client = _block_client(first)
        before = [list(row) for row in client.sheets[CALL_SHEET]]
        synced = SheetMarksSync(
            company_id=COMPANY,
            sheet=CALL_SHEET,
            rows_read=len(before),
            marks_read=2,
            marks_stored=1,
        )

        with self.assertRaises(DailyReportSheetsError) as caught:
            rewrite_call_sheet(
                first,
                client=client,
                contact_store=self.contact_store,
                synced=synced,
                reset_sheet=True,
            )

        self.assertIn("не сохранены", str(caught.exception))
        self.assertEqual(client.sheets[CALL_SHEET], before)
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])


class CallChannelTests(TemporaryStoreTestCase):
    """Канал и «Открыть»: ссылки скрыты, «Канал» переносится по mark_key."""

    def test_open_formula_points_to_its_own_row_cells(self) -> None:
        report = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(row_no=2, mark_key="mk-2", client_key="79002223344"),
            )
        )
        client = _flat_client(report)
        headers = list(call_sheet_header())

        rewrite_call_sheet(
            report, client=client, contact_store=self.contact_store
        )

        grid = client.sheets[CALL_SHEET]
        open_index = headers.index(CALL_OPEN_COLUMN)
        channel = column_letter(headers.index(CALL_CHANNEL_COLUMN) + 1)
        phone = column_letter(headers.index("Телефон") + 1)
        letters = [
            column_letter(headers.index(name) + 1)
            for name in CALL_CHANNEL_LINK_COLUMNS
        ]
        first = grid[CALL_DATA_START_ROW - 1][open_index]
        second = grid[CALL_DATA_START_ROW][open_index]
        for formula, number in (
            (first, CALL_DATA_START_ROW),
            (second, CALL_DATA_START_ROW + 1),
        ):
            self.assertTrue(formula.startswith("=IFERROR("), formula)
            self.assertIn(f"{channel}{number}", formula)
            self.assertIn(f"{phone}{number}", formula)
            self.assertIn(
                "INDEX({"
                + ";".join(f"{letter}{number}" for letter in letters)
                + "}",
                formula,
            )
            self.assertIn(f'"Открыть: "&{channel}{number}', formula)
            self.assertIn('{"WhatsApp";"Telegram";"Звонок";"SMS"}', formula)
        self.assertNotEqual(first, second)

    def test_open_formula_has_no_tel_or_sms_links(self) -> None:
        headers = list(call_sheet_header())
        channel = (
            f"{column_letter(headers.index(CALL_CHANNEL_COLUMN) + 1)}"
            f"{CALL_DATA_START_ROW}"
        )

        formula = call_open_formula(CALL_DATA_START_ROW, headers)

        self.assertNotIn("tel:", formula.lower())
        self.assertNotIn("sms:", formula.lower())
        self.assertIn("скопируйте номер", formula)
        plain = ";".join(f'{channel}="{name}"' for name in CALL_PLAIN_CHANNELS)
        self.assertIn(f"IF(OR({plain});", formula)

    def test_open_formula_uses_semicolon_argument_separator(self) -> None:
        headers = list(call_sheet_header())

        formula = call_open_formula(CALL_DATA_START_ROW, headers)
        # Подписи в кавычках не считаются: проверяется только синтаксис
        # аргументов и массивов.
        without_text = re.sub(r'"[^"]*"', '""', formula)

        self.assertNotIn(",", without_text)
        self.assertIn(";", without_text)
        for name in ("IFERROR(", "IF(", "OR(", "HYPERLINK(", "INDEX(", "MATCH("):
            self.assertIn(name, formula)

    def test_hidden_links_and_channel_dropdown_go_to_batch_update(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        headers = list(call_sheet_header())

        rewrite_call_sheet(
            report, client=client, contact_store=self.contact_store
        )

        hidden = [
            item["updateDimensionProperties"]
            for item in client.requests
            if "updateDimensionProperties" in item
        ]
        self.assertEqual(
            {item["range"]["startIndex"] for item in hidden},
            {headers.index(name) for name in CALL_LINK_COLUMNS},
        )
        for item in hidden:
            self.assertEqual(item["range"]["dimension"], "COLUMNS")
            self.assertTrue(item["properties"]["hiddenByUser"])
            self.assertEqual(item["fields"], "hiddenByUser")

        rules = [
            item["setDataValidation"]
            for item in client.requests
            if "setDataValidation" in item
        ]
        self.assertEqual(len(rules), 1)
        rule = rules[0]
        self.assertEqual(
            rule["range"]["startColumnIndex"],
            headers.index(CALL_CHANNEL_COLUMN),
        )
        self.assertEqual(rule["range"]["startRowIndex"], CALL_DATA_START_ROW - 1)
        self.assertEqual(rule["range"]["endRowIndex"], CALL_DATA_START_ROW)
        self.assertEqual(rule["rule"]["condition"]["type"], "ONE_OF_LIST")
        self.assertEqual(
            [
                value["userEnteredValue"]
                for value in rule["rule"]["condition"]["values"]
            ],
            list(CALL_CHANNEL_CHOICES),
        )
        self.assertTrue(rule["rule"]["showCustomUi"])

    def test_repeat_run_does_not_duplicate_rules_or_formulas(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        headers = list(call_sheet_header())

        rewrite_call_sheet(
            report, client=client, contact_store=self.contact_store
        )
        rewrite_call_sheet(
            report, client=client, contact_store=self.contact_store
        )

        rules = [
            item["setDataValidation"]
            for item in client.requests
            if "setDataValidation" in item
        ]
        self.assertEqual(len(rules), 2)
        self.assertEqual(rules[0], rules[1])
        formula = client.sheets[CALL_SHEET][CALL_DATA_START_ROW - 1][
            headers.index(CALL_OPEN_COLUMN)
        ]
        self.assertEqual(formula.count("=IFERROR("), 1)
        self.assertEqual(formula, call_open_formula(CALL_DATA_START_ROW, headers))



    def test_channel_is_kept_on_repeat_run_by_mark_key(self) -> None:
        report = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(row_no=2, mark_key="mk-2", client_key="79002223344"),
            )
        )
        client = _flat_client(report)
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "WhatsApp")
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )
        self.assertEqual(synced.marks_read, 1)

        rewrite_call_sheet(
            report,
            client=client,
            contact_store=self.contact_store,
            synced=synced,
        )

        headers = list(call_sheet_header())
        grid = client.sheets[CALL_SHEET]
        channel_index = headers.index(CALL_CHANNEL_COLUMN)
        self.assertEqual(grid[CALL_DATA_START_ROW - 1][channel_index], "WhatsApp")
        # Новая строка без совпадения по mark_key остаётся с пустым каналом.
        self.assertEqual(grid[CALL_DATA_START_ROW][channel_index], "")

    def test_reset_sheet_keeps_channel_for_matching_mark_key(self) -> None:
        report = _minimal_report(
            calls=(
                _call(row_no=1, mark_key="mk-1"),
                _call(row_no=2, mark_key="mk-2", client_key="79002223344"),
            )
        )
        client = _block_client(report)
        headers = list(call_sheet_header())
        block = client.sheets[CALL_SHEET]
        header_index = _find_row_index(block, headers)
        block[header_index + 1][headers.index(CALL_CHANNEL_COLUMN)] = "Telegram"
        synced = read_call_sheet_marks(
            client,
            contact_store=self.contact_store,
            company_id=COMPANY,
            work_date=DAY,
        )

        rewrite_call_sheet(
            report,
            client=client,
            contact_store=self.contact_store,
            synced=synced,
            reset_sheet=True,
        )

        grid = client.sheets[CALL_SHEET]
        channel_index = headers.index(CALL_CHANNEL_COLUMN)
        key_index = headers.index("mark_key")
        keys = [row[key_index] for row in grid[CALL_DATA_START_ROW - 1 :]]
        self.assertEqual(keys, ["mk-1", "mk-2"])
        self.assertEqual(grid[CALL_DATA_START_ROW - 1][channel_index], "Telegram")
        self.assertEqual(grid[CALL_DATA_START_ROW][channel_index], "")

    def test_failed_marks_sync_keeps_sheet_and_channel(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "SMS")
        before = [list(row) for row in client.sheets[CALL_SHEET]]
        synced = SheetMarksSync(
            company_id=COMPANY,
            sheet=CALL_SHEET,
            rows_read=len(before),
            marks_read=2,
            marks_stored=2,
        )

        with self.assertRaises(DailyReportSheetsError):
            rewrite_call_sheet(
                report,
                client=client,
                contact_store=self.contact_store,
                synced=synced,
            )

        self.assertEqual(client.sheets[CALL_SHEET], before)
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])
        self.assertEqual(client.batches, [])

    def test_dry_run_does_not_send_controls_or_touch_channel(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        _set_cell(client, 1, CALL_CHANNEL_COLUMN, "Telegram")
        before = [list(row) for row in client.sheets[CALL_SHEET]]

        plan = rewrite_call_sheet(
            report,
            client=client,
            contact_store=self.contact_store,
            dry_run=True,
        )

        self.assertTrue(plan.dry_run)
        self.assertEqual(client.sheets[CALL_SHEET], before)
        self.assertEqual(client.cleared, [])
        self.assertEqual(client.writes, [])
        self.assertEqual(client.batches, [])

    def test_functional_formats_for_phone_and_callback_date(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _flat_client(report)
        headers = list(call_sheet_header())

        rewrite_call_sheet(
            report, client=client, contact_store=self.contact_store
        )

        cells = [
            item["repeatCell"]
            for item in client.requests
            if "repeatCell" in item
        ]
        by_column = {
            cell["range"]["startColumnIndex"]: cell
            for cell in cells
            if cell["fields"] == "userEnteredFormat.numberFormat"
        }
        phone = by_column[headers.index("Телефон")]
        self.assertEqual(
            phone["cell"]["userEnteredFormat"]["numberFormat"],
            {"type": "TEXT", "pattern": "@"},
        )
        callback = by_column[headers.index("Когда перезвонить")]
        self.assertEqual(
            callback["cell"]["userEnteredFormat"]["numberFormat"]["type"],
            "DATE",
        )
        self.assertEqual(
            callback["range"]["startRowIndex"], CALL_DATA_START_ROW - 1
        )

    def test_block_layout_gets_formula_and_channel_too(self) -> None:
        report = _minimal_report(calls=(_call(),))
        client = _block_client(report)
        headers = list(call_sheet_header())
        block = client.sheets[CALL_SHEET]
        header_index = _find_row_index(block, headers)
        block[header_index + 1][headers.index(CALL_CHANNEL_COLUMN)] = "WhatsApp"

        write_daily_report_sheets(
            report, client=client, contact_store=self.contact_store
        )

        grid = client.sheets[CALL_SHEET]
        header_indexes = [
            index
            for index, row in enumerate(grid)
            if list(row)[: len(headers)] == headers
        ]
        self.assertEqual(len(header_indexes), 1)
        data_index = header_indexes[0] + 1
        row = grid[data_index]
        self.assertEqual(row[headers.index(CALL_CHANNEL_COLUMN)], "WhatsApp")
        self.assertEqual(
            row[headers.index(CALL_OPEN_COLUMN)],
            call_open_formula(data_index + 1, headers),
        )
        rules = [
            item["setDataValidation"]
            for item in client.requests
            if "setDataValidation" in item
        ]
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0]["range"]["startRowIndex"], data_index)



HEADER_DAY = date(2026, 12, 26)
HEADER_ADMIN = "Ерохов Н.Р."
HEADER_RELEASE = "DR-183947-20261226-01"
HEADER_BRANCH = "183947"
HEADER_WINDOW = "2026-12-26T10:00:00+03:00"


def _task_mark_key(client: str) -> str:
    from dashboard.invite_marks import mark_key

    return mark_key(
        "11", HEADER_WINDOW, client, "Парикмахерский зал", company_id=HEADER_BRANCH
    )


def _task_summary_rows() -> list[list[str]]:
    """Шапка «Сводки» из реального примера филиала 183947."""
    return [
        [SUMMARY_TITLE],
        ["Дата работы", "26.12.2026 (суббота)"],
        ["Салон", "Точка красоты (филиал 183947)"],
        ["Администратор", HEADER_ADMIN],
        [
            "Выпуск",
            "DR-183947-20261226-01 · задача daily-report-183947-20261226 · "
            "сформирован 26.12.2026 09:14 (Europe/Moscow)",
        ],
    ]


def _task_call_rows(
    marks: dict[str, dict[str, str]] | None = None,
) -> list[list[str]]:
    """Лист «Кого позвать»: заголовки и строки клиентов с отметками."""
    headers = list(call_sheet_header())
    grid: list[list[str]] = [headers]
    for client, mark in (marks or {}).items():
        values = {
            "Клиент": "Иван",
            "Телефон": client,
            "Мастер": "Анна",
            "Категория": "Парикмахерский зал",
            "release_id": HEADER_RELEASE,
            "task_id": "daily-report-183947-20261226",
            "mark_key": _task_mark_key(client),
            "company_id": HEADER_BRANCH,
            CALL_CHANNEL_COLUMN: "",
            **mark,
        }
        grid.append([values.get(name, "") for name in headers])
    return grid


def _task_events(path: Path) -> list[dict]:
    """События контактов из временной базы (пусто, если базы ещё нет)."""
    import sqlite3

    if not path.exists():
        return []
    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        try:
            found = connection.execute(
                "SELECT client_key, contacted_at, kind, channel, admin_name,"
                " release_id FROM contact_events ORDER BY client_key, kind"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        connection.close()
    return [dict(row) for row in found]


class SheetReportImportTests(TemporaryStoreTestCase):
    """Отметки из Google Таблицы → база тем же импортом, что XLSX."""

    def setUp(self) -> None:
        super().setUp()
        root = Path(self._temporary_directory.name)
        self.events_path = root / "contact_events.sqlite3"
        self.status_path = root / "admin_task_status.json"
        self.logs: list[str] = []

    def _client(self, summary=None, calls=None) -> FakeSheetsClient:
        return FakeSheetsClient(
            {
                SUMMARY_SHEET: (
                    _task_summary_rows() if summary is None else summary
                ),
                CALL_SHEET: (
                    _task_call_rows(
                        {
                            "79160000011": {CALL_CHANNEL_COLUMN: "WhatsApp"},
                            "79160000012": {},
                        }
                    )
                    if calls is None
                    else calls
                ),
            }
        )

    def _import(self, client, **kwargs):
        return import_report_from_sheets(
            client,
            company_id=HEADER_BRANCH,
            status_path=self.status_path,
            contact_log_path=self.events_path,
            now=datetime(2026, 12, 26, 9, 30, tzinfo=timezone.utc),
            log=self.logs.append,
            **kwargs,
        )

    def test_reads_header_and_marks(self) -> None:
        imported = read_report_from_sheets(self._client(), company_id=HEADER_BRANCH)

        self.assertEqual(imported.work_date, HEADER_DAY)
        self.assertEqual(imported.admin_name, HEADER_ADMIN)
        self.assertEqual(imported.release_id, HEADER_RELEASE)
        self.assertEqual(imported.task_id, "daily-report-183947-20261226")
        self.assertEqual(len(imported.rows), 2)
        self.assertEqual(imported.rows[0].contact_status, "whatsapp")
        # «Канал» — источник касания: он и есть contact_status строки.
        self.assertEqual(CALL_CHANNEL_COLUMN, "Канал")
        self.assertFalse(hasattr(imported.rows[0], "channel"))

    def test_google_header_layout_is_read_too(self) -> None:
        summary = [
            [SUMMARY_TITLE],
            ["Дата работы", "26.12.2026 (суббота)"],
            ["Филиал", "Точка красоты (филиал 183947)"],
            ["Администратор", HEADER_ADMIN],
            ["release_id", HEADER_RELEASE],
            ["task_id", "daily-report-183947-20261226"],
            ["Сформирован", "26.12.2026 09:14 (Europe/Moscow)"],
        ]

        imported = read_report_from_sheets(
            self._client(summary=summary), company_id=HEADER_BRANCH
        )

        self.assertEqual(imported.work_date, HEADER_DAY)
        self.assertEqual(imported.release_id, HEADER_RELEASE)
        self.assertEqual(imported.admin_name, HEADER_ADMIN)

    def test_events_get_admin_and_report_date(self) -> None:
        result = self._import(self._client())

        events = _task_events(self.events_path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["client_key"], "79160000011")
        self.assertEqual(events[0]["contacted_at"], "2026-12-26")
        self.assertEqual(events[0]["admin_name"], HEADER_ADMIN)
        self.assertEqual(events[0]["release_id"], HEADER_RELEASE)
        self.assertEqual(events[0]["channel"], "whatsapp")
        self.assertTrue(result.imported)
        self.assertEqual(result.rows_with_marks, 1)
        self.assertEqual(result.events_recorded, 1)
        self.assertTrue(any("событий записано 1" in line for line in self.logs))

    def test_events_take_admin_from_selected_cell(self) -> None:
        summary = _task_summary_rows()
        summary[3] = ["Администратор", ADMIN_SELECTED]

        self._import(self._client(summary=summary))

        events = _task_events(self.events_path)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["admin_name"], ADMIN_SELECTED)

    def test_repeated_load_does_not_duplicate(self) -> None:
        client = self._client()
        self._import(client)
        result = self._import(client)

        self.assertEqual(len(_task_events(self.events_path)), 1)
        self.assertEqual(result.events_recorded, 0)
        self.assertEqual(result.events_duplicates, 1)

    def test_header_without_admin_writes_no_events(self) -> None:
        summary = _task_summary_rows()
        summary[3] = ["Администратор", "—"]

        result = self._import(self._client(summary=summary))

        self.assertEqual(_task_events(self.events_path), [])
        self.assertFalse(result.imported)
        self.assertIn("администратор", result.note)
        self.assertEqual(len(self.logs), 1)
        self.assertIn("События не записаны", self.logs[0])
        self.assertNotIn("79160000011", self.logs[0])

    def test_header_without_date_writes_no_events(self) -> None:
        summary = [row for row in _task_summary_rows() if row[0] != "Дата работы"]

        result = self._import(self._client(summary=summary))

        self.assertEqual(_task_events(self.events_path), [])
        self.assertIn("дата работы", result.note)

    def test_header_without_release_writes_no_events(self) -> None:
        summary = [row for row in _task_summary_rows() if row[0] != "Выпуск"]

        result = self._import(self._client(summary=summary))

        self.assertEqual(_task_events(self.events_path), [])
        self.assertIn("выпуск", result.note)

    def test_no_marks_writes_no_events(self) -> None:
        result = self._import(
            self._client(calls=_task_call_rows({"79160000011": {}}))
        )

        self.assertEqual(_task_events(self.events_path), [])
        self.assertFalse(result.imported)
        self.assertEqual(result.rows_with_marks, 0)
        self.assertTrue(any("строк с отметкой" in line for line in self.logs))

    def test_dry_run_writes_nothing(self) -> None:
        result = self._import(self._client(), dry_run=True)

        self.assertEqual(_task_events(self.events_path), [])
        self.assertFalse(result.imported)
        self.assertIn("пробный запуск", result.note)


if __name__ == "__main__":
    unittest.main()

