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
поля администратора («Канал», «Следующее действие», «Когда перезвонить»,
«Комментарий») не затираются, а переносятся по ключу клиента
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
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from dashboard.admin_registry import AdminRegistryError, load_admin_registry
from dashboard.admin_task_import import (
    AdminTaskImportError,
    ImportOutcome,
    ReportImport,
    import_report,
    report_from_sheet_rows,
)
from dashboard.contact_log import ContactLogError, ContactLogStore
from dashboard.daily_report import (
    CALL_ADMIN_COLUMNS,
    CALL_CHANNEL_CHOICES,
    CALL_CHANNEL_COLUMN,
    CALL_CHANNEL_LINKS,
    CALL_LINK_COLUMNS,
    CALL_OPEN_COLUMN,
    CALL_OPEN_PROMPT,
    CALL_TECHNICAL_COLUMNS,
    NO_DATA,
    DailyReport,
    GanttRow,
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

# Поле «Администратор» в шапке блока: подпись в столбце A, значение — в соседней
# ячейке (столбец B). В ячейку значения ставится список активных
# администраторов филиала: выбор администратора живёт в шапке «Сводки».
SUMMARY_ADMIN_LABEL = "Администратор"
SUMMARY_ADMIN_VALUE_COLUMN = 1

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
    3: 120,
    4: 160,
    5: 160,
    6: 320,
    7: 320,
    8: 280,
    9: 330,
    10: 140,
    11: 100,
    12: 120,
    13: 160,
    14: 120,
    15: 120,
    16: 170,
    17: 120,
    18: 260,
}
CALL_WRAP_COLUMNS = (
    "Сообщение клиенту",
    "Следующее действие",
    "Когда перезвонить",
    "Комментарий",
)

# Раскладка листа «Кого позвать» в суточном цикле: строки 1–8 — шапка отчёта
# (заголовок и поля выпуска), строка 9 — названия столбцов, клиенты — с 10-й
# строки. Шапка обновляется значениями каждый запуск, а очищаются и
# заполняются только строки с 10-й: правка администратора живёт ниже шапки.
CALL_HEADER_ROWS = 8
CALL_HEADER_ROW = CALL_HEADER_ROWS + 1
CALL_DATA_START_ROW = CALL_HEADER_ROW + 1
# Строка названий столбцов ищется по наличию `mark_key` в первых строках
# листа: так читаются обе раскладки — старая (шапка в строке 1) и текущая
# (шапка в строке 9).
CALL_HEADER_SCAN_ROWS = 15
MARK_KEY_COLUMN = "mark_key"

# Диаграмма загрузки мастеров на «Сводке»: данные берутся из готового блока
# `report.gantt` (мастера со сменой и рассчитанной загрузкой), служебный блок
# строк скрывается — как в XLSX. Новых расчётов нет.
SUMMARY_CHART_TITLE = "Загрузка мастеров за день, %"
SUMMARY_CHART_COLUMNS = ("Мастер", "Загрузка, %")
SUMMARY_CHART_WIDTH_PX = 600
SUMMARY_CHART_HEIGHT_PX = 320
# Служебные строки диаграммы скрываются (`hiddenByUser`), а диаграмма по
# умолчанию скрытые строки не читает: без явного SHOW_ALL источник пуст и
# столбцы не рисуются. Поэтому стратегия задаётся в `ChartSpec` всегда.
SUMMARY_CHART_HIDDEN_STRATEGY = "SHOW_ALL"
# Мастеров с подтверждённой сменой нет — вместо диаграммы в лист пишется
# строка «нет данных», а не пустое место.
SUMMARY_CHART_EMPTY_NOTE = "нет данных: нет мастеров с подтверждённой сменой"

# Отметки администратора в таблице ↔ коды в SQLite (`contact_marks.contact_status`).
# Ключи — значения столбца «Канал» в нижнем регистре: регистр не важен,
# «Звонок» и «звонок» — один канал.
_SHEET_TO_DB_CONTACT = {
    "звонок": "call",
    "whatsapp": "whatsapp",
    "telegram": "telegram",
    "max": "max",
    "sms": "sms",
}
_DB_TO_SHEET_CONTACT = {
    "whatsapp": "WhatsApp",
    "telegram": "Telegram",
    "call": "Звонок",
    "whatsapp_telegram": "WhatsApp",
    "max": "MAX",
    "sms": "SMS",
}

# Коды `contact_marks.contact_status`, которые ставит администратор в листе.
CONTACT_STATUSES = frozenset(_SHEET_TO_DB_CONTACT.values())


def _sheet_contact_code(value: Any) -> str:
    """Код канала по значению «Канала»: регистр не важен, неизвестное — ``""``."""
    text = _cell(value).strip()
    if not text:
        return ""
    return _SHEET_TO_DB_CONTACT.get(text.casefold(), "")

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


def load_sheet_settings(
    env: Mapping[str, str] | None = None,
    *,
    company_id: str | None = None,
) -> dict[str, Any]:
    """Настройки Google-таблицы из окружения (ключ не читается).

    ID таблицы филиала берётся из `GOOGLE_SPREADSHEET_ID_<филиал>`; общий
    `GOOGLE_SPREADSHEET_ID` остаётся запасным значением (обратная
    совместимость и дымовой тест). Значения по умолчанию совпадают с
    `tools/sheets_smoke_test.py`, чтобы тест и экспорт видели одни и те же
    названия листов.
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

    def _spreadsheet_id() -> str:
        branch = str(company_id or "").strip()
        if branch:
            branch_id = _text(f"GOOGLE_SPREADSHEET_ID_{branch}")
            if branch_id:
                return branch_id
        return _text("GOOGLE_SPREADSHEET_ID")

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
        "spreadsheet_id": _spreadsheet_id(),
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
    resolved = (
        dict(settings)
        if settings is not None
        else load_sheet_settings(company_id=report.header.company_id)
    )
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
    call_channels = _call_channel_map(existing_calls, headers)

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
    calls_grid = _prepare_call_grid(calls_grid, headers, call_channels)
    _write_sheet(client, calls_name, existing_calls, calls_grid, log=emit)
    _apply_call_controls(
        client,
        calls_name,
        headers,
        _call_data_row_numbers(calls_grid, headers),
        log=emit,
    )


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

    Канал касания — столбец «Канал». Если блоков несколько, более свежий (по
    строке ``Сформирован``) перекрывает старый. Пустые ячейки пропускаются:
    пустое значение не затирает отметку.
    """
    header_list = list(headers)
    key_index = _client_key_index(header_list)
    if key_index is None:
        return {}
    width = len(header_list)
    contact_index = (
        header_list.index(CALL_CHANNEL_COLUMN)
        if CALL_CHANNEL_COLUMN in header_list
        else None
    )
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
            contact = (
                cells[contact_index].strip() if contact_index is not None else ""
            )
            action = cells[action_index].strip()
            remind = cells[remind_index].strip()
            comment = cells[comment_index].strip()
            if not (contact or action or remind or comment):
                continue
            entry = marks.setdefault(client_key, {})
            if contact:
                entry["contact_status"] = _sheet_contact_code(contact) or contact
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
        "contact": headers.index(CALL_CHANNEL_COLUMN),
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


def _gantt_free_text(item: GanttRow) -> str:
    """Свободные интервалы: у неизвестной смены «нет данных», а не прочерк.

    Прочерк читается как «окон нет», а это утверждение о смене, которой нет в
    источнике. Прочерк остаётся только у подтверждённой смены без окон.
    """
    if not item.shift_known:
        return NO_DATA
    return item.free_text


def _gantt_minutes_text(item: GanttRow) -> str:
    """Минуты смены: без подтверждённой смены ноль не показывается.

    Ноль свободных минут честен только тогда, когда смена подтверждена и
    полностью занята. Иначе в расчёте нет данных — так и пишется.
    """
    if not item.shift_known:
        return f"доступно {NO_DATA}, занято {NO_DATA}, свободно {NO_DATA}"
    return item.minutes_text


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
                    _gantt_free_text(item),
                    _gantt_minutes_text(item),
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


def _call_sheet_rows(report: DailyReport) -> list[list[str]]:
    """Строки листа «Кого позвать» для суточного цикла: данные без шапки."""
    headers = list(call_sheet_header())
    rows: list[list[str]] = []
    for item in report.calls:
        values = call_row_values(report, item)
        rows.append([_cell(values.get(name)) for name in headers])
    return rows


def _horizon_text(report: DailyReport) -> str:
    """Горизонт отчёта: дни блока выручки (сегодня, завтра, послезавтра)."""
    days = [f"{item.label} {item.day:%d.%m}" for item in report.revenue.days]
    return ", ".join(days) if days else NO_DATA


def _call_summary_text(report: DailyReport) -> str:
    """Сводные числа листа «Кого позвать»: что уже посчитано в выпуске."""
    return (
        f"клиентов {len(report.calls)}, окон {len(report.windows)}, "
        f"проблемных записей {len(report.problems)}, "
        f"мастеров {len(report.gantt)}"
    )


def _call_sheet_header_rows(report: DailyReport) -> list[list[str]]:
    """Шапка листа «Кого позвать»: строки 1–8 и названия столбцов в строке 9.

    Значения те же, что в выпуске (`release_id`, филиал, администратор), плюс
    горизонт и сводные числа. Новых расчётов нет: числа — размеры готовых
    разделов выпуска. Шапка обновляется значениями каждый запуск, поэтому
    дата и `release_id` на листе не устаревают.
    """
    header = report.header
    rows: list[list[str]] = [[CALL_TITLE]]
    for label, value in (
        ("Дата работы", f"{header.work_date_text} ({_weekday(header.work_date)})"),
        ("Филиал", _branch_text(report)),
        ("Администратор", header.admin_title or "—"),
        ("release_id", str(header.release_id)),
        ("Горизонт", _horizon_text(report)),
        ("Сводка", _call_summary_text(report)),
    ):
        rows.append([label, value])
    rows.append([""])
    rows.append(list(call_sheet_header()))
    return rows


# --- «Канал» и «Открыть»: выбор канала, формула и скрытые ссылки -----------

# Каналы без прямой ссылки: `tel:` и `sms:` в `HYPERLINK` не работают, у MAX
# своей ссылки нет. Для них «Открыть» показывает номер и подпись вместо
# ссылки. Сторонние редиректы не нужны.
CALL_PLAIN_CHANNELS = ("Звонок", "SMS", "MAX")
# Функциональные форматы столбцов листа «Кого позвать» (`repeatCell`):
# телефон — текст (номер не превращается в число), дата перезвона — дата.
_CALL_NUMBER_FORMATS: dict[str, dict[str, str]] = {
    "Телефон": {"type": "TEXT", "pattern": "@"},
    "Когда перезвонить": {"type": "DATE", "pattern": "dd.mm.yyyy"},
}


def call_open_formula(row_number: int, headers: Sequence[str]) -> str:
    """Формула «Открыть» для строки `row_number` листа (1-based).

    Канал берётся из столбца «Канал», ссылка — из скрытого столбца канала
    (`CALL_CHANNEL_LINKS`: соответствие по имени, а не по позиции, поэтому
    канал без ссылки формулу не ломает). Запись идёт через `USER_ENTERED`,
    но разделитель аргументов — `;`: таблица в локали ru_RU понимает только
    его, запятая даёт #ERROR! «Formula parse error». Имена функций английские;
    массивы-константы только вертикальные (`;` между строками), горизонтальных
    массивов нет — от локали они не зависят.
    """
    names = list(headers)

    def ref(name: str) -> str:
        return f"{column_letter(names.index(name) + 1)}{row_number}"

    channel = ref(CALL_CHANNEL_COLUMN)
    phone = ref("Телефон")
    links = ";".join(ref(column) for _, column in CALL_CHANNEL_LINKS)
    linked = ";".join(f'"{name}"' for name, _ in CALL_CHANNEL_LINKS)
    plain = ";".join(f'{channel}="{name}"' for name in CALL_PLAIN_CHANNELS)
    return (
        f"=IFERROR(IF(OR({plain});"
        f'{phone}&" — скопируйте номер";'
        f"HYPERLINK(INDEX({{{links}}};MATCH({channel};{{{linked}}};0));"
        f'"Открыть: "&{channel}));'
        f'"{CALL_OPEN_PROMPT}")'
    )


def _fill_open_formulas(
    rows: Sequence[Sequence[str]],
    headers: Sequence[str],
    row_numbers: Sequence[int],
) -> list[list[str]]:
    """Подставить формулу «Открыть» в строки данных по номерам их строк."""
    header = list(headers)
    if CALL_OPEN_COLUMN not in header:
        return [list(row) for row in rows]
    width = len(header)
    open_index = header.index(CALL_OPEN_COLUMN)
    result: list[list[str]] = []
    for row, row_number in zip(rows, row_numbers):
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        cells[open_index] = call_open_formula(row_number, header)
        result.append(cells)
    return result


def _call_channel_map(
    rows: Sequence[Sequence[Any]], headers: Sequence[str]
) -> dict[str, str]:
    """Значения столбца «Канал» из листа по `mark_key` (только непустые).

    «Канал» — отметка администратора: она хранится в `contact_marks`
    (`contact_status`) и переносится по `mark_key`, а здесь дополнительно
    возвращается в новые строки по `mark_key` до записи в SQLite. Пустая
    ячейка непустое значение не затирает. Строка заголовков ищется по
    `mark_key`.
    """
    header = list(headers)
    if CALL_CHANNEL_COLUMN not in header or "mark_key" not in header:
        return {}
    position = _call_header_position(rows, header) if rows else None
    if position is None:
        return {}
    header_row = [_cell(value).strip() for value in rows[position]]
    if CALL_CHANNEL_COLUMN not in header_row or "mark_key" not in header_row:
        return {}
    channel_index = header_row.index(CALL_CHANNEL_COLUMN)
    key_index = header_row.index("mark_key")
    width = len(header_row)
    result: dict[str, str] = {}
    for row in rows[position + 1 :]:
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        key = _cell(cells[key_index]).strip()
        value = _cell(cells[channel_index]).strip()
        if key and value:
            result[key] = value
    return result


def _apply_call_channels(
    rows: Sequence[Sequence[str]],
    headers: Sequence[str],
    channels: Mapping[str, str],
) -> list[list[str]]:
    """Вернуть «Канал» по `mark_key`; непустая ячейка не перезаписывается."""
    header = list(headers)
    if (
        not channels
        or CALL_CHANNEL_COLUMN not in header
        or "mark_key" not in header
    ):
        return [list(row) for row in rows]
    width = len(header)
    channel_index = header.index(CALL_CHANNEL_COLUMN)
    key_index = header.index("mark_key")
    result: list[list[str]] = []
    for row in rows:
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        key = _cell(cells[key_index]).strip()
        saved = channels.get(key)
        if saved and not _cell(cells[channel_index]).strip():
            cells[channel_index] = saved
        result.append(cells)
    return result


def _call_data_row_numbers(
    grid: Sequence[Sequence[Any]], headers: Sequence[str]
) -> list[int]:
    """Номера строк данных (1-based) под шапками столбцов в сетке листа.

    Шапка столбцов опознаётся по полному совпадению с `call_sheet_header()`,
    данные — непустые строки сразу под ней до пустой строки или следующей
    шапки. Так читаются и суточная раскладка (шапка в строке 9), и блоки.
    """
    expected = list(headers)
    width = len(expected)
    numbers: list[int] = []
    in_block = False
    for index, row in enumerate(grid):
        cells = [_cell(value) for value in list(row)[:width]]
        cells += [""] * (width - len(cells))
        if cells == expected:
            in_block = True
            continue
        if not in_block:
            continue
        if _is_blank_row(row):
            in_block = False
            continue
        numbers.append(index + 1)
    return numbers


def _prepare_call_grid(
    grid: Sequence[Sequence[str]],
    headers: Sequence[str],
    channels: Mapping[str, str],
) -> list[list[str]]:
    """Формулы «Открыть» и перенос «Канала» по всей сетке листа."""
    numbers = _call_data_row_numbers(grid, headers)
    if not numbers:
        return [list(row) for row in grid]
    indexes = [number - 1 for number in numbers]
    data_rows = _apply_call_channels(
        [grid[index] for index in indexes], headers, channels
    )
    data_rows = _fill_open_formulas(data_rows, headers, numbers)
    result = [list(row) for row in grid]
    for index, row in zip(indexes, data_rows):
        result[index] = row
    return result


def _call_controls_requests(
    sheet_id: int,
    headers: Sequence[str],
    row_numbers: Sequence[int],
) -> list[dict[str, Any]]:
    """Запросы `batchUpdate`: скрыть столбцы-ссылки, список каналов и форматы.

    Столбцы скрываются (`hiddenByUser`), а не удаляются: на них ссылается
    формула «Открыть». `setDataValidation` заменяет правило в тех же ячейках,
    `repeatCell` — формат ячеек, поэтому повторный запуск не копит ни правила,
    ни форматы.

    Функциональные форматы: «Телефон» — текст (номер не превращается в число и
    не теряет ведущие знаки), «Когда перезвонить» — дата `dd.mm.yyyy`.
    Остальное оформление листа не трогается.
    """
    header = list(headers)
    requests: list[dict[str, Any]] = []
    for name in CALL_LINK_COLUMNS:
        if name not in header:
            continue
        index = header.index(name)
        requests.append(
            {
                "updateDimensionProperties": {
                    "range": {
                        "sheetId": sheet_id,
                        "dimension": "COLUMNS",
                        "startIndex": index,
                        "endIndex": index + 1,
                    },
                    "properties": {"hiddenByUser": True},
                    "fields": "hiddenByUser",
                }
            }
        )
    if row_numbers:
        first_row = min(row_numbers) - 1
        last_row = max(row_numbers)
        for name, number_format in _CALL_NUMBER_FORMATS.items():
            if name not in header:
                continue
            index = header.index(name)
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": first_row,
                            "endRowIndex": last_row,
                            "startColumnIndex": index,
                            "endColumnIndex": index + 1,
                        },
                        "cell": {
                            "userEnteredFormat": {"numberFormat": number_format}
                        },
                        "fields": "userEnteredFormat.numberFormat",
                    }
                }
            )
    if CALL_CHANNEL_COLUMN in header and row_numbers:
        index = header.index(CALL_CHANNEL_COLUMN)
        requests.append(
            {
                "setDataValidation": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": min(row_numbers) - 1,
                        "endRowIndex": max(row_numbers),
                        "startColumnIndex": index,
                        "endColumnIndex": index + 1,
                    },
                    "rule": {
                        "condition": {
                            "type": "ONE_OF_LIST",
                            "values": [
                                {"userEnteredValue": name}
                                for name in CALL_CHANNEL_CHOICES
                            ],
                        },
                        "showCustomUi": True,
                        "strict": False,
                    },
                }
            }
        )
    return requests


def _apply_call_controls(
    client: Any,
    sheet: str,
    headers: Sequence[str],
    row_numbers: Sequence[int],
    *,
    log: Callable[[str], None] | None = None,
) -> None:
    """Применить оформление листа «Кого позвать» одним `batchUpdate`."""
    batch = getattr(client, "batch_update", None)
    if batch is None:
        return
    meta = _sheet_meta(client).get(sheet)
    props = sheet_properties(meta) if meta else {}
    sheet_id = props.get("sheetId")
    if sheet_id is None:
        sheet_id = _sheet_ids(client, (sheet,)).get(sheet)
    if sheet_id is None:
        if log is not None:
            log(f"лист «{sheet}»: оформление пропущено — не найден sheetId листа")
        return
    requests = _call_controls_requests(int(sheet_id), headers, row_numbers)
    if not requests:
        return
    batch(requests)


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


@dataclass(frozen=True)
class SheetFormatReset:
    """Итог сброса формата листа: что снято по размеру сетки."""

    sheet: str
    sheet_id: int
    rows: int
    columns: int
    unmerged: int
    rules_deleted: int


def _sheet_meta(client: Any) -> dict[str, dict[str, Any]]:
    """Листы таблицы с разметкой по названию (`spreadsheet_sheets`)."""
    getter = getattr(client, "spreadsheet_sheets", None)
    if getter is None:
        return {}
    try:
        sheets = getter() or ()
    except Exception:  # noqa: BLE001 - поддельный клиент без метода
        return {}
    result: dict[str, dict[str, Any]] = {}
    for item in sheets:
        if not isinstance(item, Mapping):
            continue
        props = sheet_properties(item)
        title = str(props.get("title") or "").strip()
        if title:
            result[title] = dict(item)
    return result


def reset_sheet_format(
    client: Any,
    sheet: str,
    *,
    log: Callable[[str], None] | None = None,
) -> SheetFormatReset | None:
    """Снять формат листа на всём его размере — до записи значений.

    Размер берётся из `gridProperties` листа, а не из фиксированного A1:J50:
    иначе ниже последней строки остаются старые форматы и выделения. Одним
    `batchUpdate` снимаются объединения ячеек (`unmergeCells`), формат всех
    ячеек сетки (`repeatCell` с `fields=userEnteredFormat`) и правила
    условного форматирования (`deleteConditionalFormatRule`). Значения не
    трогаются; повторный вызов ничего не меняет. Если свойства листа
    недоступны, сброс пропускается: размер сетки не угадывается.
    """
    title = str(sheet or "").strip()
    if not title:
        raise DailyReportSheetsError("сброс формата: не задано имя листа.")
    batch = getattr(client, "batch_update", None)
    meta = _sheet_meta(client).get(title)
    props = sheet_properties(meta) if meta else {}
    sheet_id = props.get("sheetId")
    if sheet_id is None:
        sheet_id = _sheet_ids(client, (title,)).get(title)
    if sheet_id is None or batch is None:
        if log is not None:
            log(f"лист «{title}»: сброс формата пропущен — нет свойств листа.")
        return None
    grid = props.get("gridProperties") or {}
    try:
        rows = int(grid.get("rowCount") or 0)
        columns = int(grid.get("columnCount") or 0)
    except (TypeError, ValueError):
        rows, columns = 0, 0
    if rows <= 0 or columns <= 0:
        if log is not None:
            log(
                f"лист «{title}»: сброс формата пропущен — нет размеров сетки "
                "(gridProperties)."
            )
        return None
    request_sheet_id = int(sheet_id)
    merges = list((meta or {}).get("merges") or ())
    rules = list((meta or {}).get("conditionalFormats") or ())
    requests: list[dict[str, Any]] = []
    if merges:
        requests.append(
            {
                "unmergeCells": {
                    "range": {
                        "sheetId": request_sheet_id,
                        "startRowIndex": 0,
                        "endRowIndex": rows,
                        "startColumnIndex": 0,
                        "endColumnIndex": columns,
                    }
                }
            }
        )
    requests.append(
        build_repeat_cell_request(
            request_sheet_id,
            start_row=0,
            end_row=rows,
            start_column=0,
            end_column=columns,
            cell_format={},
            fields="userEnteredFormat",
        )
    )
    for index in range(len(rules) - 1, -1, -1):
        requests.append(
            {
                "deleteConditionalFormatRule": {
                    "sheetId": request_sheet_id,
                    "index": index,
                }
            }
        )
    batch(requests)
    if log is not None:
        log(
            f"лист «{title}»: сброс формата по сетке {rows}×{columns} — "
            f"объединений снято {len(merges)}, правил условного "
            f"форматирования удалено {len(rules)}."
        )
    return SheetFormatReset(
        sheet=title,
        sheet_id=request_sheet_id,
        rows=rows,
        columns=columns,
        unmerged=len(merges),
        rules_deleted=len(rules),
    )


def _summary_chart_rows(report: DailyReport) -> list[list[str]]:
    """Данные диаграммы: мастера со сменой и рассчитанной загрузкой.

    Те же строки, что попадают в диаграмму XLSX: мастер без подтверждённой
    смены или без расчёта не рисуется — «нет данных» не равно нулю.
    """
    return [
        [item.staff_name, _cell(item.load_percent)]
        for item in report.gantt
        if item.shift_known and item.load_percent is not None
    ]


def _source_range(
    sheet_id: int, start_row: int, end_row: int, column: int
) -> dict[str, Any]:
    """`sourceRange` диаграммы: один столбец листа от строки до строки."""
    return {
        "sources": [
            {
                "sheetId": int(sheet_id),
                "startRowIndex": int(start_row),
                "endRowIndex": int(end_row),
                "startColumnIndex": int(column),
                "endColumnIndex": int(column) + 1,
            }
        ]
    }


def _summary_chart_request(
    sheet_id: int,
    *,
    start_row: int,
    end_row: int,
    anchor_row: int,
    anchor_column: int,
) -> dict[str, Any]:
    """`addChart`: столбчатая диаграмма загрузки мастеров."""
    return {
        "addChart": {
            "chart": {
                "spec": {
                    "title": SUMMARY_CHART_TITLE,
                    # Без SHOW_ALL диаграмма пропускает скрытые строки блока
                    # и остаётся пустой.
                    "hiddenDimensionStrategy": SUMMARY_CHART_HIDDEN_STRATEGY,
                    "basicChart": {
                        "chartType": "COLUMN",
                        "legendPosition": "NO_LEGEND",
                        "headerCount": 1,
                        "domains": [
                            {
                                "domain": {
                                    "sourceRange": _source_range(
                                        sheet_id, start_row, end_row, 0
                                    )
                                }
                            }
                        ],
                        "series": [
                            {
                                "series": {
                                    "sourceRange": _source_range(
                                        sheet_id, start_row, end_row, 1
                                    )
                                },
                                "targetAxis": "LEFT_AXIS",
                            }
                        ],
                        "axis": [
                            {
                                "position": "BOTTOM_AXIS",
                                "title": SUMMARY_CHART_COLUMNS[0],
                            },
                            {
                                "position": "LEFT_AXIS",
                                "title": SUMMARY_CHART_COLUMNS[1],
                                "viewWindowOptions": {
                                    "viewWindowMin": 0,
                                    "viewWindowMax": 100,
                                },
                            },
                        ],
                    },
                },
                "position": {
                    "overlayPosition": {
                        "anchorCell": {
                            "sheetId": int(sheet_id),
                            "rowIndex": int(anchor_row),
                            "columnIndex": int(anchor_column),
                        },
                        "widthPixels": SUMMARY_CHART_WIDTH_PX,
                        "heightPixels": SUMMARY_CHART_HEIGHT_PX,
                    }
                },
            }
        }
    }


def apply_summary_chart(
    client: Any,
    sheet: str,
    report: DailyReport,
    *,
    block_start_row: int,
    anchor_row: int,
    anchor_column: int,
    note_row: int | None = None,
    log: Callable[[str], None] | None = None,
) -> bool:
    """Диаграмма загрузки мастеров на листе «Сводка».

    Прежние диаграммы листа удаляются (`deleteEmbeddedObject`), затем
    создаётся одна: повторный запуск не оставляет двух версий. Источник —
    служебный блок строк (мастер и числовая загрузка), сами эти строки
    скрываются, а в `ChartSpec` задаётся `hiddenDimensionStrategy = SHOW_ALL`:
    без неё диаграмма пропускает скрытые строки и остаётся пустой. Если
    мастеров с рассчитанной загрузкой нет, диаграмма не строится, старые
    всё равно удаляются, а строка «нет данных» (`note_row`, её пишет
    `rewrite_summary_sheet`) показывается — ряд не остаётся скрытым с
    прошлого запуска. Ошибка Google API превращается в
    `DailyReportSheetsError` — в цикле это код возврата 4.
    """
    title = str(sheet or "").strip()
    batch = getattr(client, "batch_update", None)
    meta = _sheet_meta(client).get(title)
    props = sheet_properties(meta) if meta else {}
    sheet_id = props.get("sheetId")
    if sheet_id is None:
        sheet_id = _sheet_ids(client, (title,)).get(title)
    if sheet_id is None or batch is None:
        if log is not None:
            log(f"лист «{title}»: диаграмма пропущена — нет свойств листа.")
        return False
    request_sheet_id = int(sheet_id)
    grid = props.get("gridProperties") or {}
    row_count = int(grid.get("rowCount") or 0)
    column_count = int(grid.get("columnCount") or 0)
    if column_count > 0:
        anchor_column = min(int(anchor_column), column_count - 1)
    if row_count > 0:
        anchor_row = min(int(anchor_row), row_count - 1)
    requests: list[dict[str, Any]] = []
    for chart in (meta or {}).get("charts") or ():
        chart_id = chart.get("chartId") if isinstance(chart, Mapping) else None
        if chart_id is not None:
            requests.append({"deleteEmbeddedObject": {"objectId": int(chart_id)}})
    removed = len(requests)
    rows = _summary_chart_rows(report)
    if not rows:
        if note_row is not None:
            # Строка «нет данных» могла остаться скрытой с прошлого запуска,
            # когда на этом месте был служебный блок диаграммы: показываем её.
            requests.append(
                {
                    "updateDimensionProperties": {
                        "range": {
                            "sheetId": request_sheet_id,
                            "dimension": "ROWS",
                            "startIndex": int(note_row),
                            "endIndex": int(note_row) + 1,
                        },
                        "properties": {"hiddenByUser": False},
                        "fields": "hiddenByUser",
                    }
                }
            )
        if requests:
            batch(requests)
        if log is not None:
            log(
                f"лист «{title}»: мастеров с подтверждённой сменой нет — "
                f"диаграмма не строится, в лист записано "
                f"«{SUMMARY_CHART_EMPTY_NOTE}» (прежних диаграмм удалено "
                f"{removed})."
            )
        return False
    start_row = int(block_start_row) + 1
    end_row = start_row + 1 + len(rows)
    requests.append(
        _summary_chart_request(
            request_sheet_id,
            start_row=start_row,
            end_row=end_row,
            anchor_row=anchor_row,
            anchor_column=anchor_column,
        )
    )
    requests.append(
        {
            "updateDimensionProperties": {
                "range": {
                    "sheetId": request_sheet_id,
                    "dimension": "ROWS",
                    "startIndex": int(block_start_row),
                    "endIndex": end_row,
                },
                "properties": {"hiddenByUser": True},
                "fields": "hiddenByUser",
            }
        }
    )
    try:
        batch(requests)
    except Exception as exc:  # noqa: BLE001 - ошибка Google API
        raise DailyReportSheetsError(
            f"лист «{title}»: диаграмма «{SUMMARY_CHART_TITLE}» не создана — "
            f"{exc}"
        ) from exc
    if log is not None:
        log(
            f"лист «{title}»: диаграмма «{SUMMARY_CHART_TITLE}» — мастеров "
            f"{len(rows)}, прежних диаграмм удалено {removed}."
        )
    return True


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

# --- суточный цикл: лист → SQLite → (история, отчёт) → лист ----------------

# Данные строки листа, которые переносятся в `contact_marks` вместе с отметкой.
_ROW_FIELDS = (
    ("client_name", "Клиент"),
    ("phone", "Телефон"),
    ("staff_name", "Мастер"),
    ("category", "Категория"),
    ("window_text", "Окно"),
    ("release_id", "release_id"),
    ("task_id", "task_id"),
    ("window_start", "window_start"),
    ("staff_id", "staff_id"),
    ("company_id", "company_id"),
    ("category_code", "category_code"),
)

# `release_id` выпуска: «DR-<филиал>-<ГГГГММДД>-<номер>».
_RELEASE_DATE_RE = re.compile(r"^DR-(\d+)-(\d{8})-")


@dataclass(frozen=True)
class SheetMarksSync:
    """Итог шагов 1–2 суточного цикла: лист прочитан, отметки сохранены."""

    company_id: str
    sheet: str
    rows_read: int
    marks_read: int
    marks_stored: int


@dataclass(frozen=True)
class SheetRewritePlan:
    """Итог шага 5: что очищено и что записано в лист «Кого позвать»."""

    company_id: str
    sheet: str
    clear_range: str | None
    write_range: str
    rows_to_clear: int
    rows_to_write: int
    marks_read: int
    marks_stored: int
    dry_run: bool
    reset_sheet: bool = False
    header_range: str = ""
    data_range: str = ""


def _call_header_position(
    rows: Sequence[Sequence[str]], headers: Sequence[str]
) -> int | None:
    """Строка названий столбцов листа (0-based) в первых строках листа.

    Сначала ищется полное совпадение с `call_sheet_header()`, затем — любая
    строка с `mark_key`: так читаются обе раскладки сразу, старая (шапка в
    строке 1) и текущая (шапка в строке 9). `None` — шапки нет, лист менять
    нельзя.
    """
    expected = list(headers)
    width = len(expected)
    for index, row in enumerate(rows[:CALL_HEADER_SCAN_ROWS]):
        cells = [_cell(value) for value in row]
        padded = cells[:width] + [""] * max(0, width - len(cells))
        if padded[:width] == expected:
            return index
    for index, row in enumerate(rows[:CALL_HEADER_SCAN_ROWS]):
        if any(_cell(value).strip() == MARK_KEY_COLUMN for value in row):
            return index
    return None


def _call_sheet_layout(
    rows: Sequence[Sequence[str]], headers: Sequence[str]
) -> str:
    """Раскладка листа «Кого позвать»: empty, flat, legacy или unknown.

    `flat` — текущая раскладка суточного цикла: шапка столбцов в строке 9,
    клиенты — с 10-й строки; `legacy` — шапка нашлась в другом месте (старая
    раскладка с шапкой в строке 1 или блоки выпусков); `unknown` — `mark_key`
    в начале листа нет, и менять такой лист нельзя.
    """
    if not rows or all(_is_blank_row(row) for row in rows):
        return "empty"
    position = _call_header_position(rows, headers)
    if position is None:
        return "unknown"
    if position != CALL_HEADER_ROW - 1:
        return "legacy"
    width = len(headers)
    cells = [_cell(value) for value in list(rows[position])[:width]]
    padded = cells + [""] * max(0, width - len(cells))
    return "flat" if padded[:width] == list(headers) else "legacy"


def _marks_by_key(
    rows: Sequence[Sequence[str]], headers: Sequence[str]
) -> dict[str, dict[str, str]]:
    """Отметки администратора из листа по `mark_key`.

    Строка названий столбцов ищется по `mark_key` в первых строках листа,
    поэтому читаются обе раскладки: старая (шапка в строке 1) и текущая
    (шапка в строке 9). Данные — всё, что ниже найденной строки.

    Пустые ячейки не попадают в результат, поэтому не затирают сохранённые.
    Отметка без `mark_key` или `client_key` — ошибка: иначе её нельзя записать
    в SQLite, а очистка листа уничтожила бы правку администратора.
    """
    position = _call_header_position(rows, headers) if rows else None
    if position is None:
        if not rows or all(_is_blank_row(row) for row in rows):
            return {}
        raise DailyReportSheetsError(
            f"в листе «{CALL_SHEET}» нет столбца «{MARK_KEY_COLUMN}» в первых "
            f"{CALL_HEADER_SCAN_ROWS} строках: строку отметок не найти. "
            "Лист не изменён."
        )
    header_row = [_cell(value).strip() for value in rows[position]]
    for name in ("mark_key", "client_key"):
        if name not in header_row:
            raise DailyReportSheetsError(
                f"в листе «{CALL_SHEET}» нет столбца «{name}»: отметки нельзя "
                "сопоставить с клиентом. Лист не изменён."
            )
    missing = [
        name
        for name in (*CALL_ADMIN_COLUMNS, CALL_CHANNEL_COLUMN)
        if name not in header_row
    ]
    if missing:
        raise DailyReportSheetsError(
            "в листе «Кого позвать» нет столбцов отметок: "
            + ", ".join(missing)
            + ". Лист не изменён."
        )
    columns = {name: header_row.index(name) for name in header_row}
    width = len(header_row)
    marks: dict[str, dict[str, str]] = {}
    data: Sequence[Sequence[str]] = rows[position + 1 :]
    for row_no, row in enumerate(data, start=1):
        cells = list(row)[:width] + [""] * max(0, width - len(row))
        values = {name: cells[columns[name]].strip() for name in CALL_ADMIN_COLUMNS}
        channel = cells[columns[CALL_CHANNEL_COLUMN]].strip()
        if not any(values.values()) and not channel:
            continue
        key = cells[columns["mark_key"]].strip()
        if not key:
            raise DailyReportSheetsError(
                f"в листе «Кого позвать» есть отметка без mark_key "
                f"(строка данных {row_no}). Лист не изменён."
            )
        client_key = cells[columns["client_key"]].strip()
        if not client_key:
            raise DailyReportSheetsError(
                f"в листе «Кого позвать» есть отметка без client_key "
                f"(строка данных {row_no}, mark_key {key}). Лист не изменён."
            )
        entry = marks.setdefault(key, {})
        entry.setdefault("client_key", client_key)
        if channel:
            # Неизвестное значение остаётся как есть: его проверит запись в
            # SQLite и остановит запуск до очистки листа.
            entry["contact_status"] = _sheet_contact_code(channel) or channel
        action, remind, comment = (values[name] for name in CALL_ADMIN_COLUMNS)
        if action:
            entry["next_action"] = action
        if remind:
            entry["callback_date"] = _parse_sheet_date(remind) or remind
        if comment:
            entry["comment"] = comment
        for field, name in _ROW_FIELDS:
            if name in columns and not entry.get(field):
                entry[field] = cells[columns[name]].strip()
    return marks


def read_call_sheet_marks(
    client: Any,
    *,
    sheet_calls: str = CALL_SHEET,
    company_id: str = "",
    work_date: date | None = None,
    contact_store: Any | None = None,
    contact_log_path: Path | str | None = None,
    log: Callable[[str], None] | None = None,
) -> SheetMarksSync:
    """Шаги 1–2 суточного цикла: отметки листа → SQLite.

    Лист только читается и при любом исходе остаётся прежним: очистка вынесена
    в отдельный шаг (`rewrite_call_sheet`). Возвращаются числа прочитанных и
    записанных отметок; если они разошлись — `DailyReportSheetsError`.
    """
    sheet = str(sheet_calls or "").strip() or CALL_SHEET
    headers = list(call_sheet_header())
    run_company = str(company_id or "").strip()

    def emit(text: str) -> None:
        if log is not None:
            log(f"[{run_company or 'филиал'}] Google Таблицы: {text}")

    rows = _read_sheet(client, sheet)
    marks = _marks_by_key(rows, headers)
    if not run_company:
        run_company = next(
            (
                str(entry.get("company_id") or "").strip()
                for entry in marks.values()
                if str(entry.get("company_id") or "").strip()
            ),
            "",
        )
    store = contact_store or ContactLogStore(contact_log_path)
    stored = _store_sheet_marks(
        marks,
        store,
        company_id=run_company,
        work_date=work_date or date.today(),
        emit=emit,
    )
    if stored != len(marks):
        raise DailyReportSheetsError(
            f"отметки не сохранены в SQLite: прочитано {len(marks)}, "
            f"записано {stored}. Лист не изменён."
        )
    emit(
        f"лист «{sheet}»: прочитано {len(marks)} отметок, "
        f"записано в SQLite {stored}; строк листа — {len(rows)}."
    )
    return SheetMarksSync(
        company_id=run_company,
        sheet=sheet,
        rows_read=len(rows),
        marks_read=len(marks),
        marks_stored=stored,
    )


@dataclass(frozen=True)
class SheetReportImport:
    """Итог загрузки отметок из таблицы тем же импортом, что XLSX."""

    company_id: str
    sheet_summary: str
    work_date: date | None
    admin_name: str
    release_id: str
    rows_with_marks: int = 0
    events_recorded: int = 0
    events_duplicates: int = 0
    events_unchanged: int = 0
    events_legacy_skipped: int = 0
    imported: bool = False
    note: str = ""

    @property
    def summary_text(self) -> str:
        return (
            f"филиал {self.company_id or '—'}: строк с отметкой "
            f"{self.rows_with_marks}, событий записано {self.events_recorded}, "
            f"повторов {self.events_duplicates}, без изменений "
            f"{self.events_unchanged}, пропущено прошлым импортом "
            f"{self.events_legacy_skipped}"
            + (f"; {self.note}" if self.note else "")
        )


def read_report_from_sheets(
    client: Any,
    *,
    company_id: str,
    sheet_summary: str = SUMMARY_SHEET,
    sheet_calls: str = CALL_SHEET,
    timezone_name: str | None = None,
) -> ReportImport:
    """Прочитать шапку «Сводки» и лист «Кого позвать» как XLSX-отчёт.

    Структура — та же `ReportImport`, что у `admin_task_import.read_report`:
    разбор строк общий (`report_from_sheet_rows`), поэтому отметки из Google
    Таблицы идут в базу тем же импортом, что и из XLSX. Дата работы,
    администратор и выпуск читаются из шапки «Сводки»: дата — только
    ДД.ММ.ГГГГ, администратор — как написано, `release_id` — до первого « · ».
    Колонка «Канал» читается: значение уходит в `contact_status` тем же
    разбором, что и «Как связались» в старых отчётах (резерв на один прогон).
    """
    company = str(company_id or "").strip()
    if not (company.isascii() and company.isdigit()):
        raise DailyReportSheetsError(
            "не удалось определить филиал: отметки из таблицы не читаются."
        )
    summary_name = str(sheet_summary or "").strip() or SUMMARY_SHEET
    calls_name = str(sheet_calls or "").strip() or CALL_SHEET
    if summary_name == calls_name:
        raise DailyReportSheetsError(
            "Листы «Сводка» и «Кого позвать» должны иметь разные названия."
        )
    summary_rows = _read_sheet(client, summary_name)
    call_rows = _read_sheet(client, calls_name)
    try:
        return report_from_sheet_rows(
            call_rows,
            summary_rows=summary_rows,
            company_id=company,
            source=f"Google Таблица: лист «{calls_name}»",
            timezone_name=timezone_name,
        )
    except AdminTaskImportError as exc:
        raise DailyReportSheetsError(f"лист «{calls_name}»: {exc}") from exc


def import_report_from_sheets(
    client: Any,
    *,
    company_id: str,
    sheet_summary: str = SUMMARY_SHEET,
    sheet_calls: str = CALL_SHEET,
    status_path: Path | str | None = None,
    contact_log_path: Path | str | None = None,
    timezone_name: str | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    log: Callable[[str], None] | None = None,
) -> SheetReportImport:
    """Отметки из Google Таблицы → база тем же импортом, что XLSX.

    Читает шапку «Сводки» (дата работы, администратор, выпуск) и лист «Кого
    позвать», затем вызывает существующий `admin_task_import.import_report`:
    связка «администратор + дата + клиент» не дублируется. Без даты,
    администратора или выпуска в шапке события не пишутся, а в лог уходит
    одно сообщение без телефонов и имён клиентов. Повторная загрузка тех же
    отметок дублей не создаёт (UNIQUE по выпуску и `mark_key`).
    """
    company = str(company_id or "").strip()
    summary_name = str(sheet_summary or "").strip() or SUMMARY_SHEET
    calls_name = str(sheet_calls or "").strip() or CALL_SHEET

    def emit(text: str) -> None:
        if log is not None:
            log(f"[{company or 'филиал'}] Google Таблицы: {text}")

    imported = read_report_from_sheets(
        client,
        company_id=company,
        sheet_summary=summary_name,
        sheet_calls=calls_name,
        timezone_name=timezone_name,
    )
    rows_with_marks = len(imported.applicable)
    missing = [
        name
        for name, value in (
            ("дата работы", imported.work_date),
            ("администратор", imported.admin_name),
            ("выпуск", imported.release_id),
        )
        if not value
    ]
    base = dict(
        company_id=imported.company_id,
        sheet_summary=summary_name,
        work_date=imported.work_date,
        admin_name=imported.admin_name,
        release_id=imported.release_id,
        rows_with_marks=rows_with_marks,
    )
    if missing:
        emit(
            f"отметки не загружены: в шапке «{summary_name}» нет "
            + ", ".join(missing)
            + ". События не записаны."
        )
        return SheetReportImport(
            **base, note="шапка без данных: " + ", ".join(missing)
        )
    if not rows_with_marks:
        emit(
            f"строк с отметкой в листе «{calls_name}» нет: события не записаны."
        )
        return SheetReportImport(**base, note="строк с отметкой нет")
    try:
        outcome: ImportOutcome = import_report(
            imported,
            status_path=Path(status_path) if status_path is not None else None,
            contact_log_path=(
                Path(contact_log_path) if contact_log_path is not None else None
            ),
            now=now,
            dry_run=dry_run,
        )
    except AdminTaskImportError as exc:
        raise DailyReportSheetsError(
            f"отметки листа «{calls_name}» не применены: {exc}"
        ) from exc
    for warning in outcome.warnings:
        emit(warning)
    emit(
        f"отметки из шапки: строк с отметкой {rows_with_marks}, событий "
        f"записано {outcome.events_recorded}, повторов "
        f"{outcome.events_duplicates}, без изменений "
        f"{outcome.events_unchanged}, пропущено прошлым импортом "
        f"{outcome.events_legacy_skipped}."
    )
    return SheetReportImport(
        **base,
        events_recorded=outcome.events_recorded,
        events_duplicates=outcome.events_duplicates,
        events_unchanged=outcome.events_unchanged,
        events_legacy_skipped=outcome.events_legacy_skipped,
        imported=not dry_run,
        note="пробный запуск, в базу не записано" if dry_run else "",
    )


def _has_values(row: Sequence[Any]) -> bool:
    return any(str(value or "").strip() for value in row)


@dataclass(frozen=True)
class SheetSummaryPlan:
    """Итог записи листа «Сводка»: оперативный снимок на момент запуска."""

    company_id: str
    sheet: str
    clear_range: str | None
    write_range: str
    rows_to_clear: int
    rows_to_write: int
    columns: int
    dry_run: bool
    admin_name: str = ""
    admin_source: str = ""


def _header_value(rows: Sequence[Sequence[Any]], label: str) -> str:
    """Значение поля шапки: подпись в столбце A, значение — в соседней ячейке."""
    for row in rows:
        cells = [_cell(value) for value in row]
        if len(cells) >= 2 and cells[0].strip() == label:
            return cells[1].strip()
    return ""


def _header_row_index(rows: Sequence[Sequence[Any]], label: str) -> int | None:
    """Номер строки поля шапки (0-based) — адрес ячейки для проверки данных."""
    for index, row in enumerate(rows):
        cells = [_cell(value) for value in row]
        if cells and cells[0].strip() == label:
            return index
    return None


def _summary_release_value(rows: Sequence[Sequence[Any]]) -> str:
    """`release_id` из шапки «Сводки»: отдельное поле или начало «Выпуска»."""
    direct = _header_value(rows, "release_id")
    if direct:
        return direct
    return _header_value(rows, "Выпуск").split("·")[0].strip()


def _active_admin_names(
    company_id: str, explicit: Sequence[str] | None = None
) -> tuple[list[str], str]:
    """Активные администраторы филиала для выпадающего списка в шапке.

    Явный список (`explicit`) используется как есть. Иначе читается реестр
    `config/users/<филиал>.yaml` — только активные записи. Пустой список
    означает «список не ставим, значение остаётся из отчёта»: имя не
    угадывается, а причина уходит в лог одной строкой.
    """
    if explicit is not None:
        names = [str(name).strip() for name in explicit if str(name).strip()]
        if not names:
            return [], (
                "список администраторов пуст: проверка данных в ячейке "
                "«Администратор» не поставлена"
            )
        return names, ""
    try:
        registry = load_admin_registry(company_id=company_id)
    except AdminRegistryError as exc:
        return [], (
            f"реестр администраторов не прочитан: {exc} — проверка данных в "
            "ячейке «Администратор» не поставлена"
        )
    names = [item.title.strip() for item in registry.active if item.title.strip()]
    if not names:
        return [], (
            "в реестре администраторов нет активных записей: проверка данных "
            "в ячейке «Администратор» не поставлена"
        )
    return names, ""


def _summary_admin_choice(
    saved_admin: str,
    saved_release: str,
    release_id: str,
    admin_names: Sequence[str],
    report_admin: str,
) -> tuple[str, str, str]:
    """Какое значение поставить в «Администратор» и почему.

    Выбор из шапки сохраняется при повторном запуске того же выпуска, если
    значение есть в списке активных администраторов. Новый выпуск (другой
    день или номер) и значение вне списка заменяются администратором из
    отчёта: чужое имя в шапке не остаётся. Возвращаются значение, источник
    («выбор» / «отчёт») и причина замены для лога.
    """
    if not saved_admin:
        return report_admin, "отчёт", "в шапке не было администратора"
    if not admin_names:
        return report_admin, "отчёт", "список администраторов пуст"
    if saved_release != release_id:
        reason = (
            f"выпуск в шапке {saved_release} ≠ {release_id}"
            if saved_release
            else f"в шапке не было release_id (нужен {release_id})"
        )
        return report_admin, "отчёт", reason
    if saved_admin not in admin_names:
        return report_admin, "отчёт", "значение вне списка активных администраторов"
    return saved_admin, "выбор", ""


def _apply_summary_admin_control(
    client: Any,
    sheet: str,
    row_index: int,
    admin_names: Sequence[str],
    *,
    log: Callable[[str], None] | None = None,
) -> bool:
    """Проверка данных в ячейке «Администратор»: список активных администраторов.

    `setDataValidation` с `strict` заменяет правило в той же ячейке, поэтому
    повторный запуск не копит правила, а чужое значение таблица не принимает.
    Ошибка Google API не останавливает запись: значения уже записаны, а
    причина уходит в лог одной строкой.
    """
    batch = getattr(client, "batch_update", None)
    if batch is None:
        return False
    meta = _sheet_meta(client).get(sheet)
    props = sheet_properties(meta) if meta else {}
    sheet_id = props.get("sheetId")
    if sheet_id is None:
        sheet_id = _sheet_ids(client, (sheet,)).get(sheet)
    if sheet_id is None:
        if log is not None:
            log(
                f"лист «{sheet}»: список администраторов не поставлен — "
                "не найден sheetId листа"
            )
        return False
    requests = [
        {
            "setDataValidation": {
                "range": {
                    "sheetId": int(sheet_id),
                    "startRowIndex": int(row_index),
                    "endRowIndex": int(row_index) + 1,
                    "startColumnIndex": SUMMARY_ADMIN_VALUE_COLUMN,
                    "endColumnIndex": SUMMARY_ADMIN_VALUE_COLUMN + 1,
                },
                "rule": {
                    "condition": {
                        "type": "ONE_OF_LIST",
                        "values": [
                            {"userEnteredValue": name} for name in admin_names
                        ],
                    },
                    "showCustomUi": True,
                    "strict": True,
                },
            }
        }
    ]
    try:
        batch(requests)
    except Exception as exc:  # noqa: BLE001 - ошибка Google API
        if log is not None:
            log(f"лист «{sheet}»: список администраторов не поставлен — {exc}")
        return False
    if log is not None:
        log(
            f"лист «{sheet}»: список администраторов в ячейке "
            f"B{int(row_index) + 1} — значений {len(admin_names)}, "
            "выбор строгий"
        )
    return True


def rewrite_summary_sheet(
    report: DailyReport,
    *,
    client: Any,
    sheet_summary: str = SUMMARY_SHEET,
    admin_names: Sequence[str] | None = None,
    dry_run: bool = False,
    log: Callable[[str], None] | None = None,
) -> SheetSummaryPlan:
    """Полностью перезаписать лист «Сводка» оперативным снимком.

    Содержимое берётся из той же сборки, что и в `write_daily_report_sheets`
    (`_summary_block`: тот же порядок и значения). Перед записью формат листа
    сбрасывается на всей сетке (`reset_sheet_format`): старые объединения,
    выделения и правила ниже последней строки не остаются. Затем лист
    очищается целиком и пишется с A1, поэтому повторный запуск не добавляет
    блоки. Отметок и данных клиентов на листе нет.

    «Администратор» в шапке — выбор администратора: в ячейку значения ставится
    проверка данных (`setDataValidation`, `ONE_OF_LIST` по активным
    администраторам филиала, выбор строгий). Перед перезаписью значение и
    `release_id` читаются из шапки: если выпуск тот же и значение есть в
    списке, выбор сохраняется, иначе ставится администратор из отчёта. Пустой
    реестр список не получает, значение остаётся из отчёта. `admin_names` —
    явный список для проверки данных (нужен тестам), по умолчанию реестр
    `config/users/<филиал>.yaml`.

    Под снимком, через пустую строку, пишется служебный блок диаграммы
    (мастер и числовая загрузка), он скрывается; диаграмма «Загрузка мастеров
    за день, %» создаётся заново, прежние диаграммы листа удаляются. Если
    мастеров с подтверждённой сменой нет, блока и диаграммы нет — вместо них
    пишется видимая строка «нет данных: нет мастеров с подтверждённой сменой».
    Новых расчётов нет: числа берутся из готового `report.gantt`. При
    `dry_run` ничего не пишется — показываются только диапазоны и число строк.
    """
    sheet = str(sheet_summary or "").strip() or SUMMARY_SHEET
    grid = [list(row) for row in _summary_block(report)]
    width = max([1] + [len(row) for row in grid])
    padded = [row + [""] * (width - len(row)) for row in grid]

    def emit(text: str) -> None:
        if log is not None:
            log(f"[{report.header.company_id}] Google Таблицы: {text}")

    # Читается ДО очистки: в шапке — выбор администратора прошлого запуска.
    rows = _read_sheet(client, sheet)
    admin_choices, names_note = _active_admin_names(
        report.header.company_id, admin_names
    )
    if names_note:
        emit(names_note)
    release_id = str(report.header.release_id)
    chosen, admin_source, reason = _summary_admin_choice(
        _header_value(rows, SUMMARY_ADMIN_LABEL),
        _summary_release_value(rows),
        release_id,
        admin_choices,
        report.header.admin_title,
    )
    admin_row = _header_row_index(padded, SUMMARY_ADMIN_LABEL)
    if admin_row is not None:
        cells = padded[admin_row]
        while len(cells) <= SUMMARY_ADMIN_VALUE_COLUMN:
            cells.append("")
        cells[SUMMARY_ADMIN_VALUE_COLUMN] = chosen
    emit(
        f"администратор: {chosen} "
        f"(из {'выбора' if admin_source == 'выбор' else 'отчёта'})"
        + (f" — {reason}" if reason else "")
    )

    chart_rows = _summary_chart_rows(report)
    block_start: int | None = None
    note_row: int | None = None
    payload = list(padded)
    if chart_rows:
        block_start = len(padded) + 1
        payload.append([""] * width)
        payload.append([SUMMARY_CHART_TITLE] + [""] * (width - 1))
        payload.append(list(SUMMARY_CHART_COLUMNS) + [""] * (width - 2))
        for name, value in chart_rows:
            payload.append([name, value] + [""] * (width - 2))
    else:
        # Мастеров с подтверждённой сменой нет: вместо пропавшей диаграммы в
        # лист пишется видимая строка «нет данных» (индекс строки — 0-based).
        note_row = len(padded) + 1
        payload.append([""] * width)
        payload.append([SUMMARY_CHART_EMPTY_NOTE] + [""] * (width - 1))
        emit(
            f"мастеров с подтверждённой сменой нет — в лист записана строка "
            f"«{SUMMARY_CHART_EMPTY_NOTE}»"
        )

    used_rows = len(rows)
    used_width = max([width] + [len(row) for row in rows])
    clear_range = (
        f"A1:{column_letter(used_width)}{max(used_rows, len(payload))}"
        if used_rows >= 1
        else None
    )
    detail = (
        f"лист «{sheet}»: очищен целиком ({clear_range or 'нечего'}), "
        f"записано {len(payload)} строк × {width} столбцов с A1"
    )
    if dry_run:
        emit(f"пробный запуск, лист не изменён: {detail}")
    else:
        reset_sheet_format(client, sheet, log=emit)
        if clear_range is not None:
            answer = client.clear_values(sheet, clear_range)
            emit(f"clear {clear_range} -> {_api_answer(answer)}")
        if payload:
            answer = client.write_values(sheet, "A1", payload)
            emit(f"update A1 ({len(payload)} строк) -> {_api_answer(answer)}")
        emit(detail)
        if admin_choices and admin_row is not None:
            _apply_summary_admin_control(
                client, sheet, admin_row, admin_choices, log=emit
            )
        apply_summary_chart(
            client,
            sheet,
            report,
            block_start_row=block_start if block_start is not None else 0,
            anchor_row=0,
            anchor_column=max(used_width, width),
            note_row=note_row,
            log=emit,
        )
    return SheetSummaryPlan(
        company_id=report.header.company_id,
        sheet=sheet,
        clear_range=clear_range,
        write_range=f"A1:{column_letter(width)}{max(len(payload), 1)}",
        rows_to_clear=used_rows,
        rows_to_write=len(payload),
        columns=width,
        dry_run=dry_run,
        admin_name=chosen,
        admin_source=admin_source,
    )


def rewrite_call_sheet(
    report: DailyReport,
    *,
    client: Any,
    sheet_calls: str = CALL_SHEET,
    contact_store: Any | None = None,
    contact_log_path: Path | str | None = None,
    synced: SheetMarksSync | None = None,
    dry_run: bool = False,
    reset_sheet: bool = False,
    log: Callable[[str], None] | None = None,
) -> SheetRewritePlan:
    """Шаг 5 суточного цикла: очистить лист с 10-й строки и записать клиентов.

    Строки 1–9 — шапка листа (шапка отчёта и названия столбцов): она
    обновляется значениями каждый запуск и не очищается. Клиенты пишутся с
    10-й строки; очищается и заполняется только диапазон с A10, поэтому
    отметки администратора ниже шапки не теряются. Перед очисткой сверяются
    числа прочитанных из листа и записанных в SQLite отметок; при расхождении
    лист не меняется. При `dry_run` лист только читается — показываются
    диапазоны и число строк.

    `reset_sheet` — одноразовый сброс раскладки: нужен только когда шапка
    листа не совпадает с текущей (старая раскладка с шапкой в строке 1 или
    блоки выпусков). Тогда формат листа сбрасывается на всей сетке
    (`reset_sheet_format`), лист очищается целиком, шапка пишется с A1,
    клиенты — с A10. Без флага лист с чужой шапкой не меняется.
    """
    sheet = str(sheet_calls or "").strip() or CALL_SHEET
    headers = list(call_sheet_header())

    def emit(text: str) -> None:
        if log is not None:
            log(f"[{report.header.company_id}] Google Таблицы: {text}")

    rows = _read_sheet(client, sheet)
    layout = _call_sheet_layout(rows, headers)
    if layout == "unknown":
        raise DailyReportSheetsError(
            f"лист «{sheet}»: в первых {CALL_HEADER_SCAN_ROWS} строках нет "
            f"столбца «{MARK_KEY_COLUMN}» — строку отметок не найти. "
            "Лист не изменён."
        )
    reset_layout = layout == "legacy"
    if reset_layout and not reset_sheet:
        raise DailyReportSheetsError(
            f"лист «{sheet}»: шапка не совпадает с текущей раскладкой "
            f"(строки 1–{CALL_HEADER_ROWS} — шапка отчёта, строка "
            f"{CALL_HEADER_ROW} — названия столбцов, клиенты с "
            f"{CALL_DATA_START_ROW}-й) — очистить с {CALL_DATA_START_ROW}-й "
            "строки без потери данных нельзя. Лист не изменён. Для "
            "одноразового сброса формата и перевода листа в текущую раскладку "
            "запустите с --reset-sheet."
        )
    if synced is not None:
        if synced.company_id and synced.company_id != report.header.company_id:
            raise DailyReportSheetsError(
                f"отметки прочитаны для филиала {synced.company_id}, а отчёт "
                f"филиала {report.header.company_id}. Лист не изменён."
            )
        # Перечитывание и повторное сохранение: правка администратора, сделанная
        # во время загрузки истории, тоже попадёт в SQLite до очистки листа.
        current = _marks_by_key(rows, headers)
        store = contact_store or ContactLogStore(contact_log_path)
        stored = _store_sheet_marks(
            current,
            store,
            company_id=report.header.company_id,
            work_date=report.header.work_date,
            emit=emit,
        )
        if stored != len(current) or synced.marks_read != len(current):
            raise DailyReportSheetsError(
                f"отметки не сохранены в SQLite: прочитано "
                f"{synced.marks_read}, в листе {len(current)}, записано "
                f"{stored}. Лист не изменён."
            )
        synced = SheetMarksSync(
            company_id=report.header.company_id,
            sheet=sheet,
            rows_read=len(rows),
            marks_read=len(current),
            marks_stored=stored,
        )

    if synced is not None:
        emit(
            f"отметок листа прочитано {synced.marks_read}, "
            f"сохранено в SQLite {synced.marks_stored}."
        )
    grid = [
        list(row) for row in _call_sheet_rows(report) if _has_values(row[1:])
    ]
    # «Канал» — отметка администратора без SQLite: значение берётся из
    # прежнего листа по `mark_key` и возвращается в новые строки.
    call_channels = _call_channel_map(rows, headers)
    header_rows = _call_sheet_header_rows(report)
    width = max(
        [len(headers)]
        + [len(row) for row in header_rows]
        + [len(row) for row in grid]
        + [1]
    )
    used_width = max([width] + [len(row) for row in rows])
    used_rows = len(rows)
    padded = [row + [""] * (width - len(row)) for row in grid]
    data_numbers = [
        CALL_DATA_START_ROW + offset for offset in range(len(padded))
    ]
    data_rows = _apply_call_channels(padded, headers, call_channels)
    data_rows = _fill_open_formulas(data_rows, headers, data_numbers)
    header_payload = [row + [""] * (width - len(row)) for row in header_rows]
    header_text = (
        f"шапка {len(headers)} столбцов: «{headers[0]}» … «{headers[-1]}»"
    )
    header_range = f"A1:{column_letter(width)}{len(header_payload)}"
    data_range = (
        f"A{CALL_DATA_START_ROW}:{column_letter(width)}"
        f"{max(len(padded) + CALL_DATA_START_ROW - 1, CALL_DATA_START_ROW)}"
    )
    full_layout = reset_layout or layout == "empty"
    if full_layout:
        clear_range = (
            f"A1:{column_letter(used_width)}{max(used_rows, 1)}"
            if used_rows >= 1
            else None
        )
        rows_to_clear = used_rows if reset_layout else 0
        payload = [*header_payload, *data_rows]
        detail = (
            f"лист «{sheet}»: "
            + ("сброс формата и раскладки" if reset_layout else "пуст")
            + f" — очищено {rows_to_clear} строк ({clear_range or 'нечего'}), "
            f"{header_text}, шапка в строках 1–{CALL_HEADER_ROW}, записано "
            f"{len(padded)} строк × {width} столбцов с {CALL_DATA_START_ROW}-й"
        )
    else:
        clear_range = (
            f"A{CALL_DATA_START_ROW}:{column_letter(used_width)}{used_rows}"
            if used_rows >= CALL_DATA_START_ROW
            else None
        )
        rows_to_clear = max(used_rows - (CALL_DATA_START_ROW - 1), 0)
        payload = data_rows
        detail = (
            f"лист «{sheet}»: очищено {rows_to_clear} строк "
            f"({clear_range or 'нечего'}), шапка обновлена (строки "
            f"1–{CALL_HEADER_ROW}), записано {len(padded)} строк × {width} "
            f"столбцов с {CALL_DATA_START_ROW}-й"
        )
    if dry_run:
        emit(f"пробный запуск, лист не изменён: {detail}")
    elif full_layout:
        reset_sheet_format(client, sheet, log=emit)
        if clear_range is not None:
            answer = client.clear_values(sheet, clear_range)
            emit(f"clear {clear_range} -> {_api_answer(answer)}")
        if payload:
            answer = client.write_values(sheet, "A1", payload)
            emit(f"update A1 ({len(payload)} строк) -> {_api_answer(answer)}")
        emit(detail)
    else:
        answer = client.write_values(sheet, "A1", header_payload)
        emit(
            f"update A1 ({len(header_payload)} строк шапки) -> "
            f"{_api_answer(answer)}"
        )
        if clear_range is not None:
            answer = client.clear_values(sheet, clear_range)
            emit(f"clear {clear_range} -> {_api_answer(answer)}")
        if payload:
            answer = client.write_values(
                sheet, f"A{CALL_DATA_START_ROW}", payload
            )
            emit(
                f"update A{CALL_DATA_START_ROW} ({len(payload)} строк) -> "
                f"{_api_answer(answer)}"
            )
        emit(detail)
    if not dry_run:
        _apply_call_controls(client, sheet, headers, data_numbers, log=emit)
    return SheetRewritePlan(
        company_id=report.header.company_id,
        sheet=sheet,
        clear_range=clear_range,
        write_range=data_range,
        rows_to_clear=rows_to_clear,
        rows_to_write=len(padded),
        marks_read=synced.marks_read if synced is not None else 0,
        marks_stored=synced.marks_stored if synced is not None else 0,
        dry_run=dry_run,
        reset_sheet=reset_layout,
        header_range=header_range,
        data_range=data_range,
    )


def _previous_mark(store: Any, mark_key: str) -> dict[str, Any] | None:
    """Сохранённая отметка `contact_marks` по `mark_key`; нет доступа — ``None``."""
    getter = getattr(store, "get_mark", None)
    if getter is None:
        return None
    try:
        found = getter(mark_key)
    except Exception:  # noqa: BLE001 - поддельная или недоступная база
        return None
    return found if isinstance(found, Mapping) else None


def _sheet_date(value: Any) -> date | None:
    """Дата из строки `ГГГГ-ММ-ДД`; иначе ``None``."""
    text = str(value or "").strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _mark_work_date(entry: Mapping[str, str], company_id: str, fallback: date) -> date:
    """Дата работы отметки: из `release_id` филиала, иначе — дата запуска."""
    match = _RELEASE_DATE_RE.match(str(entry.get("release_id") or "").strip())
    if match is None or match.group(1) != str(company_id):
        return fallback
    try:
        found = datetime.strptime(match.group(2), "%Y%m%d").date()
    except ValueError:
        return fallback
    return found if found <= fallback else fallback


def _store_sheet_marks(
    marks: Mapping[str, Mapping[str, str]],
    store: Any,
    *,
    company_id: str,
    work_date: date,
    emit: Callable[[str], None] | None = None,
) -> int:
    """Сохранить отметки листа в `contact_marks`; вернуть число записанных.

    Пустые поля не затирают сохранённые: пустой статус не передаётся, а
    остальные поля защищает `upsert_marks`. Неизвестный статус не угадывается:
    такая отметка остаётся в листе, а запуск останавливается до очистки.

    «Канал» хранится в `contact_status` и переносится по `mark_key`. Дата
    работы у неизменившегося канала не обновляется: это дата первого касания,
    поэтому перенесённое значение не считается новым касанием (см.
    `admin_task_import._channel_is_carried`).
    """
    if not marks:
        return 0
    expected = str(company_id or "").strip()
    if not expected:
        expected = next(
            (
                str(entry.get("company_id") or "").strip()
                for entry in marks.values()
                if str(entry.get("company_id") or "").strip()
            ),
            "",
        )
    if not expected:
        raise DailyReportSheetsError(
            "не удалось определить филиал отметки: нет company_id ни в строке "
            "листа, ни в запуске. Лист не изменён."
        )
    now_text = datetime.now(timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )
    records: list[dict[str, Any]] = []
    for mark_key, entry in marks.items():
        contact = str(entry.get("contact_status") or "").strip()
        status = ""
        if contact:
            status = _sheet_contact_code(contact) or contact
            if status not in CONTACT_STATUSES:
                raise DailyReportSheetsError(
                    f"неизвестная отметка «{contact}» (mark_key {mark_key}); "
                    "допустимы: "
                    + ", ".join(sorted(_SHEET_TO_DB_CONTACT))
                    + ". Лист не изменён."
                )
        row_company = str(entry.get("company_id") or "").strip()
        if row_company and row_company != expected:
            raise DailyReportSheetsError(
                f"отметка mark_key {mark_key} относится к филиалу "
                f"{row_company}, а запуск — {expected}. Лист не изменён."
            )
        day = _mark_work_date(entry, expected, work_date)
        previous = _previous_mark(store, mark_key)
        if (
            status
            and previous is not None
            and str(previous.get("contact_status") or "").strip() == status
        ):
            stored_day = _sheet_date(str(previous.get("work_date") or ""))
            if stored_day is not None:
                day = stored_day
        records.append(
            {
                "mark_key": mark_key,
                "company_id": expected,
                "work_date": day.isoformat(),
                "release_id": str(entry.get("release_id") or "").strip(),
                "task_id": str(entry.get("task_id") or "").strip(),
                "imported_at": now_text,
                "client_key": str(entry.get("client_key") or "").strip(),
                "client_name": str(entry.get("client_name") or "").strip(),
                "phone": str(entry.get("phone") or "").strip(),
                "staff_id": str(entry.get("staff_id") or "").strip(),
                "staff_name": str(entry.get("staff_name") or "").strip(),
                "category": str(
                    entry.get("category_code") or entry.get("category") or ""
                ).strip(),
                "window_start": str(entry.get("window_start") or "").strip(),
                "window_text": str(entry.get("window_text") or "").strip(),
                "contact_status": status,
                "comment": str(entry.get("comment") or "").strip(),
                "next_action": str(entry.get("next_action") or "").strip(),
                "callback_date": _parse_sheet_date(
                    str(entry.get("callback_date") or "")
                ),
                "marked_at": now_text,
                "updated_at": now_text,
            }
        )
    try:
        stored = int(store.upsert_marks(records) or 0)
    except ContactLogError as exc:
        raise DailyReportSheetsError(
            f"отметки листа не сохранены в SQLite: {exc}"
        ) from exc
    if stored != len(marks):
        return stored
    if emit is not None:
        emit(f"отметок листа сохранено в SQLite: {stored}")
    return stored



