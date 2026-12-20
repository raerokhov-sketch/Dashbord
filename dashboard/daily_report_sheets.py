"""Экспорт ежедневного отчёта в Google Таблицы (этап 1).

Модуль пишет **рядом** с XLSX (`dashboard/daily_report_xlsx.py`), а не вместо
него: оба формата собираются из одной модели `DailyReport`. Состав столбцов
листа «Кого позвать» берётся из `call_sheet_header()` / `call_row_values()`,
поэтому он не может разойтись с Excel.

Листы:

* «Сводка» — блоки выпусков: шапка (дата работы, филиал, администратор,
  ``release_id``, ``task_id``, время формирования), затем разделы выручки,
  загрузки мастеров, проблемных записей, окон и сценариев;
* «Кого позвать» — блоки выпусков: такая же шапка, строка столбцов
  `call_sheet_header()` и строки `call_row_values()`.

Каждому выпуску соответствует свой блок. Повторный запуск того же выпуска
перезаписывает системные и технические столбцы на месте, не создавая дублей;
поля администратора («Как связались», «Следующее действие», «Когда
перезвонить», «Комментарий») сохраняются по ``mark_key``. Выпуск с другим
``release_id`` добавляется новым блоком.

Модуль ничего не считает заново и не обращается к YCLIENTS. Сетевые запросы
делает только переданный клиент Google Sheets; тесты используют поддельные
объекты.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from dashboard.daily_report import (
    CALL_ADMIN_COLUMNS,
    NO_DATA,
    DailyReport,
    call_row_values,
    call_sheet_header,
)
from dashboard.daily_report_xlsx import CALL_SHEET, SUMMARY_SHEET
from dashboard.sheets.client import GoogleSheetsClient
from dashboard.sheets.errors import SheetsConfigError

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_TIMEOUT = 30.0
DEFAULT_RETRIES = 3
SHEET_READ_RANGE = "A1:ZZ"

SUMMARY_TITLE = "Ежедневный рабочий отчёт"
CALL_TITLE = "Кого позвать: рабочая таблица на сегодня"

# Шапка блока выпуска: подпись в столбце A, значение в столбце B.
# Первые четыре поля обязательны: дата, филиал, администратор, release_id.
RELEASE_HEADER_LABELS = (
    "Дата работы",
    "Филиал",
    "Администратор",
    "release_id",
    "task_id",
    "Сформирован",
)

REVENUE_HEADERS = (
    "День",
    "Дата",
    "Актуальных записей",
    "из них: ожидание",
    "из них: подтверждена",
    "из них: состоялся",
    "Отмен: неявка/отмена",
    "Сумма услуг по записям",
    "Сумма отменённых записей",
    "Прогноз выручки",
)
GANTT_HEADERS = (
    "Мастер",
    "Смена подтверждена",
    "Загрузка",
    "Свободные интервалы",
    "Минуты",
    "Предупреждения",
)
PROBLEM_HEADERS = (
    "Дата",
    "Мастер",
    "Клиент",
    "client_id",
    "Услуга",
    "Длительность, мин",
    "Причина проверки",
    "Объяснение",
    "Статус объяснения",
)
WINDOW_HEADERS = (
    "Дата",
    "Тип",
    "Мастер",
    "Интервал",
    "Длительность, мин",
    "Рекомендация",
    "Статус",
)


class DailyReportSheetsError(Exception):
    """Отчёт нельзя записать в Google Таблицы."""


def load_sheet_settings(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Настройки Google-таблицы из окружения (ключ не читается).

    Значения по умолчанию совпадают с `tools/sheets_smoke_test.py`, чтобы
    дымовой тест и экспорт видели одну таблицу и одни названия листов.
    """
    if env is None:
        load_dotenv(ROOT / ".env")
        source: Mapping[str, str] = os.environ
    else:
        source = env

    def _text(name: str, default: str = "") -> str:
        value = source.get(name, "")
        text = str(value).strip() if value is not None else ""
        return text or default

    try:
        timeout = float(_text("GOOGLE_SHEETS_TIMEOUT", str(DEFAULT_TIMEOUT)))
    except ValueError as exc:
        raise SheetsConfigError("GOOGLE_SHEETS_TIMEOUT должен быть числом.") from exc
    try:
        retries = int(_text("GOOGLE_SHEETS_RETRIES", str(DEFAULT_RETRIES)))
    except ValueError as exc:
        raise SheetsConfigError(
            "GOOGLE_SHEETS_RETRIES должен быть целым числом."
        ) from exc
    if timeout <= 0:
        raise SheetsConfigError("GOOGLE_SHEETS_TIMEOUT должен быть больше нуля.")
    if retries < 0:
        raise SheetsConfigError("GOOGLE_SHEETS_RETRIES не может быть отрицательным.")
    return {
        "service_account_json": _text("GOOGLE_SERVICE_ACCOUNT_JSON"),
        "spreadsheet_id": _text("GOOGLE_SPREADSHEET_ID"),
        "sheet_summary": _text("GOOGLE_SHEET_SUMMARY", SUMMARY_SHEET),
        "sheet_calls": _text("GOOGLE_SHEET_CALLS", CALL_SHEET),
        "timeout": timeout,
        "retries": retries,
    }


def build_sheets_client(settings: Mapping[str, Any]) -> GoogleSheetsClient:
    """Клиент Google Sheets из настроек; сеть начинается только при вызове."""
    return GoogleSheetsClient(
        service_account_json=settings["service_account_json"],
        spreadsheet_id=settings["spreadsheet_id"],
        retries=int(settings["retries"]),
        timeout=float(settings["timeout"]),
    )


def write_report_to_sheets(
    report: DailyReport,
    *,
    settings: Mapping[str, Any] | None = None,
    client: Any | None = None,
) -> None:
    """Записать отчёт в листы из настроек окружения (или в переданный клиент)."""
    resolved = dict(settings) if settings is not None else load_sheet_settings()
    if client is None:
        client = build_sheets_client(resolved)
    write_daily_report_sheets(
        report,
        client=client,
        sheet_summary=str(resolved.get("sheet_summary") or SUMMARY_SHEET),
        sheet_calls=str(resolved.get("sheet_calls") or CALL_SHEET),
    )


def write_daily_report_sheets(
    report: DailyReport,
    *,
    client: Any,
    sheet_summary: str = SUMMARY_SHEET,
    sheet_calls: str = CALL_SHEET,
) -> None:
    """Записать «Сводку» и «Кого позвать» в Google Таблицы.

    Повторный запуск того же ``release_id`` заменяет его блок на месте:
    системные столбцы перезаписываются, поля администратора сохраняются по
    ``mark_key``. Другой выпуск добавляется новым блоком.
    """
    summary_name = str(sheet_summary or "").strip() or SUMMARY_SHEET
    calls_name = str(sheet_calls or "").strip() or CALL_SHEET
    if summary_name == calls_name:
        raise DailyReportSheetsError(
            "Листы «Сводка» и «Кого позвать» должны иметь разные названия."
        )
    headers = list(call_sheet_header())
    client.ensure_sheet(summary_name)
    client.ensure_sheet(calls_name)

    release_id = str(report.header.release_id)

    existing_summary = _read_sheet(client, summary_name)
    summary_grid = _merge_blocks(
        existing_summary,
        _summary_block(report),
        release_id,
    )
    _write_sheet(client, summary_name, existing_summary, summary_grid)

    existing_calls = _read_sheet(client, calls_name)
    calls_grid = _merge_blocks(
        existing_calls,
        _call_block(report),
        release_id,
        headers=headers,
        preserve_admin=True,
    )
    _write_sheet(client, calls_name, existing_calls, calls_grid)


def _read_sheet(client: Any, sheet: str) -> list[list[str]]:
    rows = client.read_values(sheet, SHEET_READ_RANGE)
    return [list(row) for row in (rows or ())]


def _write_sheet(
    client: Any,
    sheet: str,
    existing_rows: Sequence[Sequence[str]],
    grid: Sequence[Sequence[str]],
) -> None:
    """Записать сетку с A1 и затереть строки/столбцы старого содержимого."""
    old_rows = len(existing_rows)
    old_width = max((len(row) for row in existing_rows), default=0)
    new_width = max((len(row) for row in grid), default=0)
    width = max(old_width, new_width, 1)
    padded = [list(row) + [""] * (width - len(row)) for row in grid]
    while len(padded) < old_rows:
        padded.append([""] * width)
    client.write_values(sheet, "A1", padded)


# --- блоки выпусков -------------------------------------------------------


def _cell(value: Any) -> str:
    """Значение ячейки Google Таблицы строкой (как ждёт values.update)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:g}"
    return str(value)


def _weekday(day: date) -> str:
    names = (
        "понедельник",
        "вторник",
        "среда",
        "четверг",
        "пятница",
        "суббота",
        "воскресенье",
    )
    return names[day.weekday()]


def _branch_text(report: DailyReport) -> str:
    header = report.header
    title = (header.company_title or "").strip()
    branch = f"филиал {header.company_id}"
    if not title or title.casefold() == branch.casefold():
        return branch
    return f"{title} ({branch})"


def _release_header_rows(report: DailyReport) -> list[list[str]]:
    header = report.header
    values = (
        f"{header.work_date_text} ({_weekday(header.work_date)})",
        _branch_text(report),
        header.admin_title or "—",
        str(header.release_id),
        header.task_id or NO_DATA,
        f"{header.generated_text} ({header.timezone_name})",
    )
    return [
        [label, value]
        for label, value in zip(RELEASE_HEADER_LABELS, values)
    ]


def _summary_block(report: DailyReport) -> list[list[str]]:
    """Блок выпуска на листе «Сводка»: шапка и те же разделы, что в Excel."""
    rows: list[list[str]] = [[SUMMARY_TITLE]]
    rows.extend(_release_header_rows(report))
    rows.append(["1. Выручка"])
    rows.append(list(REVENUE_HEADERS))
    for day in report.revenue.days:
        rows.append(
            [
                day.label,
                day.day.strftime("%d.%m.%Y"),
                day.active,
                day.pending,
                day.confirmed,
                day.visited,
                day.cancelled,
                day.amount,
                day.cancelled_amount,
                day.forecast,
            ]
        )
    for note in getattr(report.revenue, "notes", ()) or ():
        if str(note).strip():
            rows.append([str(note)])

    rows.append(["2. Загрузка мастеров на сегодня"])
    for note in report.gantt_notices:
        if str(note).strip():
            rows.append([str(note)])
    if not report.gantt:
        rows.append(["Мастеров с данными на дату нет: диаграмма не строится."])
    else:
        rows.append(list(GANTT_HEADERS))
        for item in report.gantt:
            rows.append(
                [
                    item.staff_name,
                    "да" if item.shift_known else "нет",
                    item.load_text,
                    item.free_text,
                    item.minutes_text,
                    item.warnings_text,
                ]
            )

    rows.append(["3. Проблемные записи (три дня)"])
    if not report.problems:
        rows.append(["Проблемных записей за три дня нет."])
    else:
        rows.append(list(PROBLEM_HEADERS))
        for item in report.problems:
            rows.append(
                [
                    item.day.strftime("%d.%m.%Y"),
                    item.staff_name,
                    item.client_name,
                    item.client_id,
                    item.services,
                    NO_DATA if item.duration_minutes is None else item.duration_minutes,
                    item.reasons_text,
                    item.explanation or "нет объяснения",
                    item.explanation_status or "—",
                ]
            )
    for note in report.problem_notices:
        if str(note).strip():
            rows.append([str(note)])

    rows.append(["4. Окошки и «Проверка переносов»"])
    if not report.windows:
        rows.append(["Окон и сценариев переноса по подтверждённым данным нет."])
    else:
        rows.append(list(WINDOW_HEADERS))
        for item in report.windows:
            rows.append(
                [
                    item.day.strftime("%d.%m.%Y"),
                    item.kind,
                    item.staff_name,
                    item.interval_text,
                    item.duration_text,
                    item.recommendation,
                    item.status,
                ]
            )
    for note in report.window_notices:
        if str(note).strip():
            rows.append([str(note)])
    return [[_cell(value) for value in row] for row in rows]


def _call_block(report: DailyReport) -> list[list[str]]:
    """Блок выпуска на листе «Кого позвать» по столбцам модели."""
    headers = list(call_sheet_header())
    rows: list[list[str]] = [[CALL_TITLE]]
    rows.extend(_release_header_rows(report))
    rows.append(headers)
    for item in report.calls:
        values = call_row_values(report, item)
        rows.append([_cell(values.get(name)) for name in headers])
    return rows


# --- блоки листа: разбор, замена, сохранение полей администратора ---------


def _is_blank_row(row: Sequence[Any]) -> bool:
    return all(str(cell).strip() == "" for cell in row)


def _split_blocks(rows: Sequence[Sequence[Any]]) -> list[list[list[str]]]:
    blocks: list[list[list[str]]] = []
    current: list[list[str]] = []
    for row in rows:
        if _is_blank_row(row):
            if current:
                blocks.append(current)
                current = []
            continue
        current.append([_cell(cell) for cell in row])
    if current:
        blocks.append(current)
    return blocks


def _flatten_blocks(blocks: Sequence[Sequence[Sequence[str]]]) -> list[list[str]]:
    grid: list[list[str]] = []
    for index, block in enumerate(blocks):
        if index:
            grid.append([""])
        grid.extend([list(row) for row in block])
    return grid


def _block_release_id(block: Sequence[Sequence[str]]) -> str | None:
    for row in block:
        if len(row) >= 2 and str(row[0]).strip() == "release_id":
            value = str(row[1]).strip()
            if value:
                return value
    return None


def _call_header_index(
    block: Sequence[Sequence[str]], headers: Sequence[str]
) -> int | None:
    width = len(headers)
    expected = list(headers)
    for index, row in enumerate(block):
        padded = list(row)[:width] + [""] * max(0, width - len(row))
        if padded[:width] == expected:
            return index
    return None


def _preserved_admin_values(
    block: Sequence[Sequence[str]], headers: Sequence[str]
) -> dict[str, dict[int, str]]:
    """Значения полей администратора из существующего блока по ``mark_key``."""
    header_index = _call_header_index(block, headers)
    if header_index is None:
        return {}
    width = len(headers)
    admin_indexes = [
        headers.index(name) for name in CALL_ADMIN_COLUMNS if name in headers
    ]
    if "mark_key" not in headers:
        return {}
    mark_index = headers.index("mark_key")
    preserved: dict[str, dict[int, str]] = {}
    for row in block[header_index + 1 :]:
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        key = cells[mark_index].strip()
        if not key:
            continue
        preserved[key] = {
            index: cells[index] for index in admin_indexes if index < len(cells)
        }
    return preserved


def _apply_admin_values(
    block: list[list[str]],
    headers: Sequence[str],
    preserved: Mapping[str, Mapping[int, str]],
) -> list[list[str]]:
    if not preserved:
        return block
    header_index = _call_header_index(block, headers)
    if header_index is None:
        return block
    width = len(headers)
    mark_index = headers.index("mark_key")
    result: list[list[str]] = [list(row) for row in block[: header_index + 1]]
    for row in block[header_index + 1 :]:
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        key = cells[mark_index].strip()
        saved = preserved.get(key)
        if saved:
            for index, value in saved.items():
                if value and index < width:
                    cells[index] = value
        result.append(cells)
    return result


def _merge_blocks(
    existing_rows: Sequence[Sequence[Any]],
    new_block: list[list[str]],
    release_id: str,
    *,
    headers: Sequence[str] | None = None,
    preserve_admin: bool = False,
) -> list[list[str]]:
    """Заменить блок того же выпуска или добавить новый; дублей не оставлять."""
    blocks = _split_blocks(existing_rows)
    merged: list[list[list[str]]] = []
    replaced = False
    for block in blocks:
        if _block_release_id(block) != release_id:
            merged.append([list(row) for row in block])
            continue
        if replaced:
            # Повторный блок того же выпуска (например, после ручной правки
            # листа) убирается: у выпуска должен быть один блок.
            continue
        candidate = [list(row) for row in new_block]
        if preserve_admin and headers is not None:
            preserved = _preserved_admin_values(block, headers)
            candidate = _apply_admin_values(candidate, headers, preserved)
        merged.append(candidate)
        replaced = True
    if not replaced:
        merged.append([list(row) for row in new_block])
    return _flatten_blocks(merged)


