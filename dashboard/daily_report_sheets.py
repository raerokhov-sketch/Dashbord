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
перезвонить», «Комментарий») не затираются, а переносятся по ключу клиента
(`client_key`, при его отсутствии — `mark_key`): отметка остаётся у клиента,
даже если у строки сменились окно или мастер. Выпуск с другим ``release_id``
добавляется новым блоком.

Запись идемпотентна: лист очищается в пределах диапазона, которым владеет
скрипт (`clear_values`), и записывается одним обновлением с A1
(`write_values`), поэтому два запуска подряд дают одинаковое содержимое.
Лист «Журнал» этим модулем не очищается и не перезаписывается: изменения
туда только дописываются (`append_rows`).

Модуль ничего не считает заново и не обращается к YCLIENTS. Сетевые запросы
делает только переданный клиент Google Sheets; тесты используют поддельные
объекты.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from dashboard.contact_log import ContactLogError, ContactLogStore
from dashboard.daily_report import (
    CALL_ADMIN_COLUMNS,
    CALL_TECHNICAL_COLUMNS,
    NO_DATA,
    DailyReport,
    call_row_values,
    call_sheet_header,
)
from dashboard.daily_report_xlsx import CALL_SHEET, SUMMARY_SHEET
from dashboard.sheets.client import (
    GoogleSheetsClient,
    build_basic_filter_request,
    build_layout_requests,
    build_legacy_cleanup_requests,
    build_repeat_cell_request,
    legacy_layout_summary,
    sheet_properties,
)
from dashboard.sheets.errors import SheetsConfigError
from dashboard.sheets.schema import column_letter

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

# Рабочий экран: свои листы и служебный лист диаграмм.
CHARTS_SHEET = "Графики"
CHART_DATA_SHEET = "Данные_графиков"

# Заглушки диаграмм: заголовок блока = заголовок диаграммы. Блок «Данные_графиков»
# занимает CHART_BLOCK_ROWS строк (запас под будущие данные), колонки A:B.
CHART_BLOCK_ROWS = 20
CHART_BLOCKS = (
    ("1. Выручка по дням (заглушка)", "День", "Сумма услуг"),
    ("2. Загрузка мастеров (заглушка)", "Мастер", "Загрузка, %"),
    ("3. Проблемные записи (заглушка)", "Причина", "Количество"),
    ("4. Переносы (заглушка)", "Тип", "Количество"),
)
CHART_TITLES = tuple(item[0] for item in CHART_BLOCKS)

# Оформление листов «Сводка» / «Кого позвать» (одно на весь лист).
FORMAT_HEADER_BG = {"red": 0.2039, "green": 0.2510, "blue": 0.3294}
FORMAT_HEADER_FG = {"red": 1.0, "green": 1.0, "blue": 1.0}
SUMMARY_COLUMN_WIDTHS_PX = {
    0: 230,
    1: 210,
    2: 120,
    3: 140,
    4: 140,
    5: 140,
    6: 150,
    7: 160,
    8: 170,
    9: 130,
}
CALL_COLUMN_WIDTHS_PX = {
    0: 36,
    1: 160,
    2: 120,
    3: 330,
    4: 140,
    5: 100,
    6: 120,
    7: 160,
    8: 120,
    9: 120,
    10: 170,
    11: 120,
    12: 260,
}
CALL_WRAP_COLUMNS = (
    "Сообщение клиенту",
    "Как связались",
    "Следующее действие",
    "Когда перезвонить",
    "Комментарий",
)

# Отметки администратора в таблице ↔ коды в SQLite (`contact_marks`).
_SHEET_TO_DB_CONTACT = {
    "WhatsApp": "whatsapp",
    "Telegram": "telegram",
    "звонок": "call",
}
_DB_TO_SHEET_CONTACT = {
    "whatsapp": "WhatsApp",
    "telegram": "Telegram",
    "call": "звонок",
    "whatsapp_telegram": "WhatsApp",
}
_SHEET_DATE_FORMATS = (
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%m/%Y",
)
_SECTION_RE = re.compile(r"^\d+\.\s")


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
    log: Callable[[str], None] | None = print,
) -> None:
    """Записать отчёт в листы из настроек окружения (или в переданный клиент).

    `log` получает строки с именем листа, диапазоном clear, диапазоном update
    и ответом API; по умолчанию печатает в вывод скрипта.
    """
    resolved = dict(settings) if settings is not None else load_sheet_settings()
    if client is None:
        client = build_sheets_client(resolved)
    write_daily_report_sheets(
        report,
        client=client,
        sheet_summary=str(resolved.get("sheet_summary") or SUMMARY_SHEET),
        sheet_calls=str(resolved.get("sheet_calls") or CALL_SHEET),
        log=log,
    )


def write_daily_report_sheets(
    report: DailyReport,
    *,
    client: Any,
    sheet_summary: str = SUMMARY_SHEET,
    sheet_calls: str = CALL_SHEET,
    log: Callable[[str], None] | None = None,
    contact_store: Any | None = None,
    contact_log_path: Path | str | None = None,
) -> None:
    """Записать «Сводку» и «Кого позвать» в Google Таблицы.

    Порядок: прочитать отметки администратора из таблицы и сохранить их в
    SQLite (`contact_marks`, источник правды) → собрать выпуск → очистить
    свои листы и записать с A1 → оформить (`batchUpdate`) → обновить
    «Данные_графиков» и диаграммы на «Графики».

    Запись идемпотентна: весь используемый диапазон листа очищается
    (`clear_values`) и заполняется одним обновлением с A1. Строки не удаляются,
    очищаются только значения. Отметки переносятся по ключу клиента
    (`client_key`), в том числе при смене дня. Блоки без ``release_id``
    (импорт XLSX) не переносятся. Лист «Журнал» не трогается.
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

    def emit(text: str) -> None:
        if log is not None:
            log(f"[{report.header.company_id}] Google Таблицы: {text}")

    release_id = str(report.header.release_id)
    store = contact_store or ContactLogStore(contact_log_path)

    existing_summary = _read_sheet(client, summary_name)
    existing_calls = _read_sheet(client, calls_name)
    # Чтение отметок всегда ДО очистки листов: иначе правки администратора
    # потерялись бы между clear и update.
    sheet_marks = _read_call_marks(existing_calls, headers)
    _store_marks_in_sql(report, sheet_marks, store, emit)
    db_marks = _load_marks_from_sql(report, store)

    summary_grid = _merge_blocks(
        existing_summary,
        _summary_block(report),
        release_id,
    )
    _write_sheet(
        client, summary_name, existing_summary, summary_grid, log=emit
    )

    calls_grid = _merge_blocks(
        existing_calls,
        _call_block(report),
        release_id,
        headers=headers,
        preserve_admin=True,
    )
    calls_grid = _apply_sql_marks(calls_grid, headers, db_marks)
    _write_sheet(client, calls_name, existing_calls, calls_grid, log=emit)

    _apply_sheet_format(client, summary_name, calls_name, log=emit)
    _sync_charts(client, log=emit)


def _read_sheet(client: Any, sheet: str) -> list[list[str]]:
    rows = client.read_values(sheet, SHEET_READ_RANGE)
    return [list(row) for row in (rows or ())]


def _api_answer(payload: Any) -> str:
    """Краткий ответ API для лога: диапазоны и счётчики, без шума."""
    if isinstance(payload, Mapping):
        keys = (
            "clearedRange",
            "updatedRange",
            "updatedRows",
            "updatedColumns",
            "updatedCells",
        )
        parts = [f"{key}={payload[key]}" for key in keys if key in payload]
        if parts:
            return ", ".join(parts)
        return str(dict(payload))[:300] if payload else "{}"
    return repr(payload)


def _write_sheet(
    client: Any,
    sheet: str,
    existing_rows: Sequence[Sequence[str]],
    grid: Sequence[Sequence[str]],
    *,
    log: Callable[[str], None] | None = None,
) -> None:
    """Идемпотентно перезаписать лист: clear используемого диапазона и update A1.

    Clear охватывает весь используемый диапазон — от A1 до последней строки и
    столбца, которые занимали прежние данные или займут новые. После clear
    пишется только новая сетка (с A1). Чужие столбцы и «Журнал» не трогаются.
    """
    old_rows = len(existing_rows)
    old_width = max((len(row) for row in existing_rows), default=0)
    new_width = max((len(row) for row in grid), default=0)
    clear_width = max(old_width, new_width, 1)
    clear_rows = max(old_rows, len(grid), 1)
    write_width = max(new_width, 1)
    padded = [list(row) + [""] * (write_width - len(row)) for row in grid]
    clear_range = f"A1:{column_letter(clear_width)}{clear_rows}"
    clear_answer = client.clear_values(sheet, clear_range)
    write_answer: Any = {}
    if padded:
        write_answer = client.write_values(sheet, "A1", padded)
    if log is not None:
        log(
            f"лист «{sheet}»: clear {clear_range} → {_api_answer(clear_answer)}; "
            f"update A1 ({len(padded)} строк × {write_width} столбцов) → "
            f"{_api_answer(write_answer)}"
        )


# --- отметки: таблица → SQLite → таблица ---------------------------------


def _parse_sheet_date(value: str) -> str:
    """Дата перезвона из ячейки таблицы → ISO ``YYYY-MM-DD`` (или пусто)."""
    text = str(value or "").strip()
    if not text:
        return ""
    for pattern in _SHEET_DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            continue
    return ""


def _read_call_marks(
    rows: Sequence[Sequence[str]], headers: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Отметки администратора из блоков листа «Кого позвать» по ключу клиента.

    Если блоков несколько, более свежий (по строке ``Сформирован``) перекрывает
    старый. Пустые ячейки пропускаются: пустое значение не затирает отметку.
    """
    header_list = list(headers)
    key_index = _client_key_index(header_list)
    if key_index is None:
        return {}
    width = len(header_list)
    contact_index = header_list.index("Как связались")
    action_index = header_list.index("Следующее действие")
    remind_index = header_list.index("Когда перезвонить")
    comment_index = header_list.index("Комментарий")
    ranked: list[tuple[str, Sequence[Sequence[str]]]] = []
    for block in _split_blocks(rows):
        header_index = _call_header_index(block, header_list)
        if header_index is None:
            continue
        formed = ""
        for row in block:
            if len(row) >= 2 and str(row[0]).strip() == "Сформирован":
                formed = str(row[1]).strip()
        ranked.append((formed, block[header_index + 1 :]))
    marks: dict[str, dict[str, Any]] = {}
    for _formed, block_rows in sorted(ranked, key=lambda item: item[0]):
        for row in block_rows:
            cells = list(row)[:width] + [""] * max(0, width - len(row))
            client_key = cells[key_index].strip()
            if not client_key:
                continue
            contact = cells[contact_index].strip()
            action = cells[action_index].strip()
            remind = cells[remind_index].strip()
            comment = cells[comment_index].strip()
            if not (contact or action or remind or comment):
                continue
            entry = marks.setdefault(client_key, {})
            if contact:
                entry["contact_status"] = _SHEET_TO_DB_CONTACT.get(contact, contact)
            if action:
                entry["next_action"] = action
            if remind:
                entry["callback_date"] = _parse_sheet_date(remind)
            if comment:
                entry["comment"] = comment
    return marks


def _store_marks_in_sql(
    report: DailyReport,
    marks: Mapping[str, Mapping[str, Any]],
    store: Any,
    emit: Callable[[str], None],
) -> int:
    """Сохранить отметки из таблицы в `contact_marks` (SQLite — источник правды)."""
    if not marks:
        return 0
    now_text = datetime.now(timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )
    header = report.header
    records: list[dict[str, Any]] = []
    for item in report.calls:
        saved = marks.get(item.client_key)
        if not saved:
            continue
        records.append(
            {
                "mark_key": item.mark_key,
                "company_id": header.company_id,
                "work_date": header.work_date.isoformat(),
                "release_id": header.release_id,
                "task_id": header.task_id,
                "imported_at": now_text,
                "admin_id": header.administrator.id,
                "admin_name": header.admin_title,
                "client_key": item.client_key,
                "client_name": item.client_name,
                "phone": item.phone,
                "staff_id": item.staff_id,
                "staff_name": item.staff_name,
                "category": item.category,
                "window_start": item.window_start.isoformat(),
                "window_text": item.window_text,
                "contact_status": str(saved.get("contact_status") or ""),
                "comment": str(saved.get("comment") or ""),
                "next_action": str(saved.get("next_action") or ""),
                "callback_date": str(saved.get("callback_date") or ""),
                "marked_at": now_text,
                "updated_at": now_text,
            }
        )
    if not records:
        return 0
    try:
        store.upsert_marks(records)
    except ContactLogError as exc:
        emit(f"отметки из таблицы не сохранены в SQLite: {exc}")
        return 0
    emit(f"отметок из таблицы сохранено в SQLite: {len(records)}")
    return len(records)


def _load_marks_from_sql(
    report: DailyReport, store: Any
) -> dict[str, dict[str, str]]:
    """Отметки из SQLite по клиентам для показа в таблице.

    Окно — дни выпуска (сегодня–послезавтра): отметка остаётся у клиента и
    переносится при смене дня.
    """
    days = report.days or (report.header.work_date,)
    try:
        rows = store.get_marks(
            company_id=report.header.company_id,
            date_from=min(days).isoformat(),
            date_to=max(days).isoformat(),
        )
    except ContactLogError:
        return {}
    result: dict[str, dict[str, str]] = {}
    for row in rows:
        client_key = str(row.get("client_key") or "").strip()
        if not client_key:
            continue
        entry = result.setdefault(client_key, {})
        contact = _DB_TO_SHEET_CONTACT.get(
            str(row.get("contact_status") or ""), ""
        )
        if contact:
            entry["contact"] = contact
        action = str(row.get("next_action") or "").strip()
        if action:
            entry["next_action"] = action
        remind = str(row.get("callback_date") or "").strip()
        if remind:
            entry["callback_date"] = _parse_sheet_date(remind) or remind
        comment = str(row.get("comment") or "").strip()
        if comment:
            entry["comment"] = comment
    return result


def _apply_sql_marks(
    block: list[list[str]],
    headers: Sequence[str],
    marks: Mapping[str, Mapping[str, str]],
) -> list[list[str]]:
    """Дописать в блок отметки из SQLite по ключу клиента (только пустые поля)."""
    if not marks:
        return block
    header_index = _call_header_index(block, headers)
    if header_index is None:
        return block
    key_index = _client_key_index(headers)
    if key_index is None:
        return block
    columns = {
        "contact": headers.index("Как связались"),
        "next_action": headers.index("Следующее действие"),
        "callback_date": headers.index("Когда перезвонить"),
        "comment": headers.index("Комментарий"),
    }
    width = len(headers)
    result: list[list[str]] = [list(row) for row in block[: header_index + 1]]
    for row in block[header_index + 1 :]:
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        saved = marks.get(cells[key_index].strip())
        if saved:
            for name, index in columns.items():
                if not str(cells[index]).strip() and saved.get(name):
                    cells[index] = str(saved[name])
        result.append(cells)
    return result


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


def _client_key_index(headers: Sequence[str]) -> int | None:
    """Столбец ключа, по которому переносятся отметки администратора.

    Основной ключ — ``client_key``: отметка («Не беспокоить», комментарий,
    дата перезвона) остаётся у клиента, даже если у строки поменялись окно,
    мастер или ``mark_key``. Если столбца ``client_key`` в шапке нет,
    используется ``mark_key``.
    """
    for name in ("client_key", "mark_key"):
        if name in headers:
            return headers.index(name)
    return None


def _preserved_admin_values(
    block: Sequence[Sequence[str]], headers: Sequence[str]
) -> dict[str, dict[int, str]]:
    """Значения полей администратора из существующего блока по ключу клиента."""
    header_index = _call_header_index(block, headers)
    if header_index is None:
        return {}
    width = len(headers)
    admin_indexes = [
        headers.index(name) for name in CALL_ADMIN_COLUMNS if name in headers
    ]
    key_index = _client_key_index(headers)
    if key_index is None:
        return {}
    preserved: dict[str, dict[int, str]] = {}
    for row in block[header_index + 1 :]:
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        key = cells[key_index].strip()
        if not key:
            continue
        saved = preserved.setdefault(key, {})
        for index in admin_indexes:
            value = cells[index] if index < len(cells) else ""
            # Пустая ячейка не затирает сохранённую отметку.
            if value.strip():
                saved[index] = value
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
    key_index = _client_key_index(headers)
    if key_index is None:
        return block
    width = len(headers)
    result: list[list[str]] = [list(row) for row in block[: header_index + 1]]
    for row in block[header_index + 1 :]:
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        key = cells[key_index].strip()
        saved = preserved.get(key)
        if saved:
            for index, value in saved.items():
                if value and index < width:
                    cells[index] = value
        result.append(cells)
    return result


def _collect_admin_values(
    collected: dict[str, dict[int, str]],
    block: Sequence[Sequence[str]],
    headers: Sequence[str],
) -> None:
    """Добавить непустые отметки администратора из блока в общий набор."""
    for key, saved in _preserved_admin_values(block, headers).items():
        target = collected.setdefault(key, {})
        for index, value in saved.items():
            if value.strip():
                target[index] = value


def _merge_blocks(
    existing_rows: Sequence[Sequence[Any]],
    new_block: list[list[str]],
    release_id: str,
    *,
    headers: Sequence[str] | None = None,
    preserve_admin: bool = False,
) -> list[list[str]]:
    """Заменить блок того же выпуска или добавить новый; дублей не оставлять.

    Листы принадлежат скрипту: блоки без опознавательного ``release_id``
    (например, загруженное из XLSX содержимое) не переносятся — иначе новые
    данные оказывались бы ниже старых. Отметки администратора из таких блоков
    забираются по ключу клиента и переносятся в блок текущего выпуска.
    """
    blocks = _split_blocks(existing_rows)
    preserved: dict[str, dict[int, str]] = {}
    if preserve_admin and headers is not None:
        # Сначала чужие блоки, затем блок того же выпуска: его отметки
        # считаются более свежими и перекрывают чужие.
        for block in blocks:
            if _block_release_id(block) is None:
                _collect_admin_values(preserved, block, headers)
        for block in blocks:
            if _block_release_id(block) == release_id:
                _collect_admin_values(preserved, block, headers)
                break
    candidate = [list(row) for row in new_block]
    if preserve_admin and headers is not None:
        candidate = _apply_admin_values(candidate, headers, preserved)
    merged: list[list[list[str]]] = []
    replaced = False
    for block in blocks:
        block_release = _block_release_id(block)
        if block_release is None:
            # Чужой/устаревший блок (XLSX-импорт) не переносится.
            continue
        if block_release != release_id:
            merged.append([list(row) for row in block])
            continue
        if replaced:
            # Повторный блок того же выпуска (например, после ручной правки
            # листа) убирается: у выпуска должен быть один блок.
            continue
        merged.append([list(row) for row in candidate])
        replaced = True
    if not replaced:
        merged.append([list(row) for row in candidate])
    return _flatten_blocks(merged)


# --- оформление через batchUpdate -----------------------------------------


def _sheet_ids(client: Any, titles: Sequence[str]) -> dict[str, int]:
    """`sheetId` по названиям листов (``sheet_entries`` или ``sheet_id``)."""
    entries: Any = []
    if hasattr(client, "sheet_entries"):
        try:
            entries = client.sheet_entries() or ()
        except Exception:  # noqa: BLE001 - поддельный клиент без метода
            entries = ()
    result: dict[str, int] = {}
    for entry in entries:
        title = str(entry.get("title") or "")
        if title in titles and entry.get("sheetId") is not None:
            result[title] = int(entry["sheetId"])
    for title in titles:
        if title not in result and hasattr(client, "sheet_id"):
            try:
                result[title] = int(client.sheet_id(title))
            except Exception:  # noqa: BLE001
                pass
    return result


def _apply_sheet_format(
    client: Any,
    summary_name: str,
    calls_name: str,
    *,
    log: Callable[[str], None] | None = None,
) -> None:
    """Оформление «Сводки» и «Кого позвать» одним `batchUpdate` на лист.

    Повтор безопасен: ширины, закрепление, перенос, фильтр и шапка задаются
    заново, дублей не возникает; строки не удаляются.
    """
    ids = _sheet_ids(client, (summary_name, calls_name))
    summary_id = ids.get(summary_name)
    calls_id = ids.get(calls_name)
    if summary_id is None or calls_id is None:
        if log is not None:
            log("оформление пропущено: не найден sheetId листа")
        return

    summary_requests = build_layout_requests(
        summary_id,
        column_widths=SUMMARY_COLUMN_WIDTHS_PX,
        frozen_rows=SUMMARY_FROZEN_ROWS,
    )
    summary_requests.append(
        build_basic_filter_request(
            summary_id,
            start_row=0,
            end_row=SUMMARY_FILTER_ROWS,
            start_column=0,
            end_column=len(SUMMARY_COLUMN_WIDTHS_PX),
        )
    )
    summary_requests.append(
        build_repeat_cell_request(
            summary_id,
            start_row=0,
            end_row=SUMMARY_FILTER_ROWS,
            start_column=0,
            end_column=len(SUMMARY_COLUMN_WIDTHS_PX),
            cell_format={"verticalAlignment": "TOP", "wrapStrategy": "WRAP"},
            fields="userEnteredFormat(verticalAlignment,wrapStrategy)",
        )
    )
    summary_requests.append(
        build_repeat_cell_request(
            summary_id,
            start_row=0,
            end_row=1,
            start_column=0,
            end_column=len(SUMMARY_COLUMN_WIDTHS_PX),
            cell_format={
                "textFormat": {
                    "bold": True,
                    "foregroundColor": FORMAT_HEADER_FG,
                },
                "backgroundColor": FORMAT_HEADER_BG,
            },
            fields="userEnteredFormat(textFormat,backgroundColor)",
        )
    )
    client.batch_update(summary_requests)

    headers = list(call_sheet_header())
    wrap_columns = tuple(
        headers.index(name) for name in CALL_WRAP_COLUMNS if name in headers
    )
    calls_requests = build_layout_requests(
        calls_id,
        column_widths=CALL_COLUMN_WIDTHS_PX,
        wrap_columns=wrap_columns,
        frozen_rows=CALL_FROZEN_ROWS,
        frozen_columns=CALL_FROZEN_COLUMNS,
    )
    calls_requests.append(
        build_basic_filter_request(
            calls_id,
            start_row=0,
            end_row=1,
            start_column=0,
            end_column=len(headers),
        )
    )
    calls_requests.append(
        build_repeat_cell_request(
            calls_id,
            start_row=0,
            end_row=1,
            start_column=0,
            end_column=len(headers),
            cell_format={
                "verticalAlignment": "MIDDLE",
                "wrapStrategy": "WRAP",
                "textFormat": {
                    "bold": True,
                    "foregroundColor": FORMAT_HEADER_FG,
                },
                "backgroundColor": FORMAT_HEADER_BG,
            },
            fields=(
                "userEnteredFormat(verticalAlignment,wrapStrategy,"
                "textFormat,backgroundColor)"
            ),
        )
    )
    client.batch_update(calls_requests)
    if log is not None:
        log("оформление: закрепление, ширины, перенос, фильтр, шапка — применено")


# --- лист «Графики» и служебный «Данные_графиков» ------------------------


def _chart_block_rows() -> list[list[str]]:
    """Данные диаграмм (заглушки): 4 блока по ``CHART_BLOCK_ROWS`` строк, A:B.

    Блок начинается заголовком (он же заголовок диаграммы), затем шапка
    «категория | значение» и пустой запас строк под будущие значения.
    """
    rows: list[list[str]] = []
    for title, category, value in CHART_BLOCKS:
        rows.append([title, ""])
        rows.append([category, value])
        rows.extend([["", ""] for _ in range(CHART_BLOCK_ROWS - 2)])
    return rows


def _chart_source(
    data_sheet_id: int, start_row: int, column: int
) -> dict[str, Any]:
    return {
        "sources": [
            {
                "sheetId": int(data_sheet_id),
                "startRowIndex": start_row + 1,
                "endRowIndex": start_row + CHART_BLOCK_ROWS,
                "startColumnIndex": column,
                "endColumnIndex": column + 1,
            }
        ]
    }


def _chart_requests(
    charts_sheet_id: int,
    data_sheet_id: int,
    existing_titles: Sequence[str],
) -> list[dict[str, Any]]:
    """`addChart` для четырёх диаграмм в сетке 2×2.

    Диаграмма с уже существующим заголовком повторно не создаётся. Источник —
    блок «Данные_графиков» с запасом строк (категория в A, значение в B).
    """
    requests: list[dict[str, Any]] = []
    positions = ((0, 0), (0, 8), (16, 0), (16, 8))
    for index, (title, _category, _value) in enumerate(CHART_BLOCKS):
        if title in existing_titles:
            continue
        row, column = positions[index]
        start_row = index * CHART_BLOCK_ROWS
        requests.append(
            {
                "addChart": {
                    "chart": {
                        "spec": {
                            "title": title,
                            "basicChart": {
                                "chartType": "COLUMN",
                                "legendPosition": "BOTTOM_LEGEND",
                                "domains": [
                                    {
                                        "domain": {
                                            "sourceRange": _chart_source(
                                                data_sheet_id, start_row, 0
                                            )
                                        }
                                    }
                                ],
                                "series": [
                                    {
                                        "series": {
                                            "sourceRange": _chart_source(
                                                data_sheet_id, start_row, 1
                                            )
                                        },
                                        "targetAxis": "LEFT_AXIS",
                                    }
                                ],
                                "headerCount": 1,
                            },
                        },
                        "position": {
                            "overlayPosition": {
                                "anchorCell": {
                                    "sheetId": int(charts_sheet_id),
                                    "rowIndex": row,
                                    "columnIndex": column,
                                },
                                "widthPixels": 600,
                                "heightPixels": 320,
                            }
                        },
                    }
                }
            }
        )
    return requests


