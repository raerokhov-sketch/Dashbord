"""Загрузка ответов администратора из отчёта XLSX обратно в дашборд.

Читает лист «Кого позвать» существующей выгрузки
(`dashboard/daily_report_xlsx.py`) и переносит поля администратора в
локальный `dashboard/.data/admin_task_status.json`:

* «Канал» → «Связались» (`contact_status`);
* «Следующее действие» (Не беспокоить) → «Не беспокоить»;
* «Когда перезвонить» → «Напомнить через»;
* «Комментарий» = УДАЛИТЬ → удаление записи.

Правила взяты из `dashboard/daily_report.IMPORT_NOTE`: пустая ячейка означает
«не менять» (повторная загрузка не удаляет сохранённый контакт), удаление —
только явным словом УДАЛИТЬ, файл без `release_id` отклоняется целиком,
повторная загрузка того же выпуска не создаёт дублей (ключ строки — `mark_key`,
тот же, что у локальных отметок и статуса обработки).

Файл отчёта только читается: ничего не отправляется, записи YCLIENTS не
меняются, скрытые технические колонки не правятся.
"""

from __future__ import annotations

import re
import sqlite3
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from dashboard.admin_task_status import (
    CONTACT_CALL,
    CONTACT_MAX,
    CONTACT_SMS,
    CONTACT_TELEGRAM,
    CONTACT_WHATSAPP,
    CONTACT_WHATSAPP_TELEGRAM,
    AdminTaskStatusError,
    apply_status_changes,
    default_admin_task_status_path,
    load_status,
    load_status_for_company,
)
from dashboard.admin_registry import (
    AdminRegistryError,
    default_admin_registry_path,
    load_admin_registry,
)
from dashboard.contact_log import ContactLogError, ContactLogStore
from dashboard.daily_report import CALL_CHANNEL_COLUMN
from dashboard.daily_report_xlsx import CALL_SHEET, SUMMARY_SHEET
from dashboard.invite_marks import parse_key
from dashboard.contact_store import (
    ContactStoreError,
    ImportedEvents,
    clear_report_events,
    import_report_rows,
    mask_phone,
)
from dashboard.visit_history import normalize_client_key

DEFAULT_TIMEZONE = "Europe/Moscow"

# Имя файла отчёта: «Отчёт_<филиал>_<ГГГГММДД>.xlsx».
_REPORT_STEM_RE = re.compile(r"^Отчёт_(\d+)_(\d{8})$")

# Канал касания: единый столбец «Канал» листа «Кого позвать».
CONTACT_COLUMN = CALL_CHANNEL_COLUMN
# Резерв на один прогон: старые отчёты и таблицы, где ещё есть «Как связались».
LEGACY_CONTACT_COLUMN = "Как связались"
ACTION_COLUMN = "Следующее действие"
REMIND_COLUMN = "Когда перезвонить"
COMMENT_COLUMN = "Комментарий"

# Технические колонки, без которых строку нельзя сопоставить с карточкой.
KEY_COLUMN = "mark_key"
COMPANY_COLUMN = "company_id"
RELEASE_COLUMN = "release_id"
TASK_COLUMN = "task_id"

REQUIRED_COLUMNS: tuple[str, ...] = (
    CONTACT_COLUMN,
    ACTION_COLUMN,
    REMIND_COLUMN,
    COMMENT_COLUMN,
    RELEASE_COLUMN,
    TASK_COLUMN,
    KEY_COLUMN,
    COMPANY_COLUMN,
)

# Шаблоны источников филиала: выпуск, задача и шапка «Сводки».
RELEASE_PATTERN = re.compile(r"DR-(\d+)-")
TASK_PATTERN = re.compile(r"daily-report-(\d+)-")
BRANCH_PATTERN = re.compile(r"филиал\s*(\d+)", re.IGNORECASE)
TIMEZONE_PATTERN = re.compile(r"\(([A-Za-z_]+/[A-Za-z_]+)\)")

# Шапка «Сводки»: подпись в ячейке, значение — в соседней справа. XLSX пишет
# «Салон» и «Выпуск» одной строкой, Google Таблица — «Филиал», «release_id»,
# «task_id», «Сформирован»; читаются оба вида.
SUMMARY_LABELS: tuple[str, ...] = (
    "Дата работы",
    "Администратор",
    "Салон",
    "Филиал",
    "Выпуск",
    "release_id",
    "task_id",
    "Сформирован",
)
SUMMARY_HEADER_ROWS = 12
# Дата работы: только ДД.ММ.ГГГГ, слово в скобках («суббота») не читается.
SUMMARY_DATE_FORMAT = "%d.%m.%Y"
_SUMMARY_TASK_RE = re.compile(r"задача\s+([^\s·]+)")
# Заглушка вместо значения: «—» не имя администратора.
SUMMARY_EMPTY_VALUES: tuple[str, ...] = ("—", "-")

DO_NOT_DISTURB_ACTION = "не беспокоить"
OTHER_ACTIONS: tuple[str, ...] = (
    "перезвонить клиенту",
    "клиент перезвонит сам",
)
DELETE_MARKER = "удалить"

# Дата без времени в отчёте: напоминание ставится на утро пояса филиала.
IMPORT_REMIND_TIME = time(10, 0)

# Значения столбца «Канал» и их коды в дашборде (список единый: звонок,
# WhatsApp, Telegram, MAX, SMS). Старые «Как связались» читаются теми же
# кодами: «отправил WhatsApp» и т. п.
CONTACT_IMPORT_CODES: dict[str, str] = {
    "звонок": CONTACT_CALL,
    "позвонил": CONTACT_CALL,
    "call": CONTACT_CALL,
    "whatsapp": CONTACT_WHATSAPP,
    "отправил whatsapp": CONTACT_WHATSAPP,
    "telegram": CONTACT_TELEGRAM,
    "отправил telegram": CONTACT_TELEGRAM,
    "max": CONTACT_MAX,
    "отправил max": CONTACT_MAX,
    "sms": CONTACT_SMS,
    "отправил sms": CONTACT_SMS,
    "whatsapp и telegram": CONTACT_WHATSAPP_TELEGRAM,
    "whatsapp+telegram": CONTACT_WHATSAPP_TELEGRAM,
    "whatsapp, telegram": CONTACT_WHATSAPP_TELEGRAM,
    "отправил whatsapp и telegram": CONTACT_WHATSAPP_TELEGRAM,
}

REMIND_FORMATS: tuple[str, ...] = (
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d/%m/%Y",
)


@dataclass(frozen=True)
class CompanyDetection:
    """Найденный филиал файла и значения, по которым он определён."""

    company_id: str | None
    candidates: tuple[str, ...] = ()
    found: dict[str, tuple[str, ...]] = field(default_factory=dict)
    raw_values: tuple[str, ...] = ()
    timezone_name: str = ""

    @property
    def is_conflict(self) -> bool:
        return len(self.candidates) > 1


class AdminTaskImportError(Exception):
    """Отчёт нельзя прочитать или перенести отметки администратора."""


@dataclass(frozen=True)
class ImportedRow:
    """Одна строка отчёта с отметками администратора."""

    row_no: int
    status_key: str
    company_id: str
    contact_status: str | None = None
    do_not_disturb: bool | None = None
    remind_at: datetime | None = None
    delete: bool = False
    client_name: str = ""
    client_key: str = ""
    staff_name: str = ""
    window_start: str = ""
    category: str = ""
    next_action: str = ""
    comment: str = ""

    @property
    def has_changes(self) -> bool:
        return bool(
            self.delete
            or self.contact_status
            or self.do_not_disturb is not None
            or self.remind_at is not None
        )


@dataclass(frozen=True)
class ReportImport:
    """Прочитанный файл: строки филиала и предупреждения."""

    source: str
    release_id: str
    task_id: str
    company_id: str
    rows: tuple[ImportedRow, ...] = ()
    skipped: int = 0
    warnings: tuple[str, ...] = ()
    # Шапка «Сводки»: дата работы и ответственный администратор. Пустые
    # значения — «в шапке этого нет»: импорт такие события не пишет.
    work_date: date | None = None
    admin_name: str = ""

    @property
    def applicable(self) -> tuple[ImportedRow, ...]:
        """Строки, которые действительно что-то меняют."""
        return tuple(row for row in self.rows if row.has_changes)


@dataclass(frozen=True)
class ImportOutcome:
    """Итог импорта для экрана и консоли."""

    source: str
    release_id: str
    task_id: str
    company_id: str
    rows_read: int
    applied: int
    deleted: int
    unchanged: int
    skipped: int
    warnings: tuple[str, ...] = ()
    status_path: str = ""
    # Итог записи в `contact_events`: что записано, что было повтором, что
    # осталось без изменений и что пропущено из-за события прошлого импорта.
    events_recorded: int = 0
    events_duplicates: int = 0
    events_unchanged: int = 0
    events_legacy_skipped: int = 0

    @property
    def summary_text(self) -> str:
        return (
            f"Выпуск {self.release_id or '—'} · задача {self.task_id or '—'}: "
            f"прочитано {self.rows_read}, изменено {self.applied}, "
            f"удалено {self.deleted}, без изменений {self.unchanged}, "
            f"пропущено {self.skipped}."
        )


def _source_name(source: Any) -> str:
    if isinstance(source, (Path, str)):
        return str(source)
    return "<загруженный файл>"


def _materialize_source(source: Any) -> Any:
    """Один раз прочитать поток, чтобы открыть книгу дважды (поиск и чтение)."""
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    if isinstance(source, (Path, str)):
        return source
    if hasattr(source, "read"):
        return source.read()
    return source


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _normalized(value: Any) -> str:
    return " ".join(_text(value).split()).casefold()


def _contact_code(value: Any) -> str | None:
    text = _normalized(value)
    if not text:
        return None
    return CONTACT_IMPORT_CODES.get(text)


def _branch_zone(timezone_name: str | None) -> ZoneInfo:
    name = str(timezone_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise AdminTaskImportError(
            f"Неизвестный часовой пояс для импорта: {name}."
        ) from exc


def _remind_datetime(value: Any, branch_tz: ZoneInfo) -> datetime | None:
    """Дата из отчёта → момент напоминания в поясе филиала.

    В отчёте проверяется только дата; если время не указано, напоминание
    ставится на утро филиала, чтобы не выдумывать точное время контакта.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=branch_tz)
        if moment.time() == time.min:
            # Excel отдаёт дату без времени полуночью: это «дата», а не 00:00.
            return datetime.combine(
                moment.date(), IMPORT_REMIND_TIME, tzinfo=branch_tz
            )
        return moment
    if isinstance(value, date):
        return datetime.combine(value, IMPORT_REMIND_TIME, tzinfo=branch_tz)
    text = str(value).strip()
    for pattern in REMIND_FORMATS:
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            continue
        if parsed.time() == time.min:
            parsed = datetime.combine(parsed.date(), IMPORT_REMIND_TIME)
        return parsed.replace(tzinfo=branch_tz)
    return None


def _open_workbook(source: Path | str | bytes | BinaryIO) -> Any:
    try:
        if isinstance(source, (bytes, bytearray)):
            return load_workbook(
                BytesIO(bytes(source)), data_only=True, read_only=True
            )
        if isinstance(source, (Path, str)):
            return load_workbook(Path(source), data_only=True, read_only=True)
        payload = source.read() if hasattr(source, "read") else bytes(source)
        return load_workbook(BytesIO(payload), data_only=True, read_only=True)
    except (OSError, ValueError, zipfile.BadZipFile, InvalidFileException) as exc:
        raise AdminTaskImportError(
            f"Не удалось прочитать файл отчёта: {exc}"
        ) from exc


def _columns_of(values: Any) -> dict[str, int] | None:
    columns: dict[str, int] = {}
    for position, value in enumerate(values, start=1):
        name = _text(value)
        if name:
            columns[name] = position
    return columns or None


def _row_values(values: Any, columns: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, position in columns.items():
        index = int(position) - 1
        result[name] = values[index] if 0 <= index < len(values) else None
    return result


def _contact_value(values: Mapping[str, Any]) -> Any:
    """Значение канала: «Канал», иначе резерв «Как связались» (один прогон)."""
    raw = values.get(CONTACT_COLUMN)
    if _normalized(raw):
        return raw
    return values.get(LEGACY_CONTACT_COLUMN)


def _row_from_values(
    row_no: int,
    values: Any,
    *,
    branch_tz: ZoneInfo,
    warnings: list[str],
) -> ImportedRow:
    """Разобрать поля администратора одной строки."""
    key = _text(values.get(KEY_COLUMN))
    parsed = parse_key(key)
    raw_contact = _text(_contact_value(values))
    contact_code = _contact_code(raw_contact)
    if raw_contact and contact_code is None:
        warnings.append(
            f"Строка {row_no}: неизвестное значение «{CONTACT_COLUMN}» "
            f"({raw_contact}) — не применено."
        )
    action = _normalized(values.get(ACTION_COLUMN))
    do_not_disturb: bool | None = None
    if action == DO_NOT_DISTURB_ACTION:
        do_not_disturb = True
    elif action in OTHER_ACTIONS:
        do_not_disturb = False
    elif action:
        warnings.append(
            f"Строка {row_no}: неизвестное «Следующее действие» "
            f"({_text(values.get(ACTION_COLUMN))}) — не применено."
        )
    raw_remind = values.get(REMIND_COLUMN)
    remind_at = _remind_datetime(raw_remind, branch_tz)
    if _text(raw_remind) and remind_at is None:
        warnings.append(
            f"Строка {row_no}: не удалось разобрать «Когда перезвонить» "
            f"({_text(raw_remind)}) — не применено."
        )
    delete = _normalized(values.get(COMMENT_COLUMN)) == DELETE_MARKER
    card_client = (
        normalize_client_key(parsed.client_key) if parsed is not None else None
    )
    row_client = normalize_client_key(_text(values.get("Телефон")))
    if card_client is not None and row_client is not None and card_client != row_client:
        warnings.append(
            f"Строка {row_no}: телефон в строке {mask_phone(row_client)} не совпадает "
            f"с карточкой {mask_phone(card_client)} — ответ записан по номеру из строки."
        )
    return ImportedRow(
        row_no=row_no,
        status_key=key,
        company_id=parsed.company_id if parsed is not None else "",
        contact_status=contact_code,
        do_not_disturb=do_not_disturb,
        remind_at=remind_at,
        delete=delete,
        client_name=_text(values.get("Клиент")),
        client_key=_text(values.get("Телефон")),
        staff_name=_text(values.get("Мастер")),
        window_start=parsed.window_start if parsed is not None else "",
        category=_text(values.get("Категория")),
        next_action=_text(values.get(ACTION_COLUMN)),
        comment=_text(values.get(COMMENT_COLUMN)),
    )


def _unique_value(values: Any) -> str:
    for value in values:
        if value:
            return str(value)
    return ""


def _company_key(value: str) -> tuple[int, int | str]:
    text = str(value)
    return (0, int(text)) if text.isdigit() else (1, text)


def _detection_details(detection: CompanyDetection) -> str:
    parts = [
        f"{name}: {', '.join(values)}"
        for name, values in detection.found.items()
        if values
    ]
    return "; ".join(parts)


def _conflict_message(detection: CompanyDetection) -> str:
    return (
        "В файле указаны разные филиалы: "
        + ", ".join(detection.candidates)
        + f". Источники — {_detection_details(detection) or '—'}. "
        "Импорт отклонён."
    )


def _undetermined_message(detection: CompanyDetection) -> str:
    values = "; ".join(detection.raw_values) or "значения не найдены"
    return f"Не удалось определить филиал по файлу. Найденные значения: {values}."


def _summary_header_values(values_rows: Iterable[Any]) -> dict[str, str]:
    """Значения шапки «Сводки»: подпись → значение в соседней ячейке.

    Читаются только первые `SUMMARY_HEADER_ROWS` строк: в них шапка и в XLSX,
    и в Google Таблице. Одна и та же подпись не подменяется более поздней
    строкой того же листа.
    """
    labels: dict[str, str] = {}
    for index, values in enumerate(values_rows):
        if index >= SUMMARY_HEADER_ROWS:
            break
        cells = list(values)
        for position, value in enumerate(cells):
            text = _text(value)
            if text in SUMMARY_LABELS and text not in labels:
                labels[text] = (
                    _text(cells[position + 1])
                    if position + 1 < len(cells)
                    else ""
                )
    return labels


def _summary_work_date(values: Mapping[str, str]) -> date | None:
    """Дата работы из шапки: только ДД.ММ.ГГГГ, остальное не угадывается."""
    text = _text(values.get("Дата работы"))
    head = text.split()[0] if text else ""
    if not head:
        return None
    try:
        return datetime.strptime(head, SUMMARY_DATE_FORMAT).date()
    except ValueError:
        return None


def _summary_admin_name(values: Mapping[str, str]) -> str:
    """Администратор из шапки как написано; заглушка «—» считается пустой."""
    text = _text(values.get("Администратор"))
    return "" if text in SUMMARY_EMPTY_VALUES else text


def _summary_release_id(values: Mapping[str, str]) -> str:
    """`release_id` из шапки: отдельное поле или начало строки «Выпуск»."""
    direct = _text(values.get("release_id"))
    if direct:
        return direct
    return _text(values.get("Выпуск")).split("·")[0].strip()


def _summary_task_id(values: Mapping[str, str]) -> str:
    """`task_id` из шапки: отдельное поле или «задача …» в строке «Выпуск»."""
    direct = _text(values.get("task_id"))
    if direct:
        return direct
    match = _SUMMARY_TASK_RE.search(_text(values.get("Выпуск")))
    return match.group(1) if match else ""


def _summary_timezone(values: Mapping[str, str]) -> str:
    """Часовой пояс филиала из шапки: «(Europe/Moscow)»."""
    for name in ("Сформирован", "Выпуск"):
        match = TIMEZONE_PATTERN.search(_text(values.get(name)))
        if match:
            return match.group(1)
    return ""


def detect_report_company(
    source: Path | str | bytes | BinaryIO,
    *,
    sheet_name: str = CALL_SHEET,
    summary_sheet: str = SUMMARY_SHEET,
) -> CompanyDetection:
    """Определить филиал по файлу, не выбирая один из нескольких.

    Источники: `company_id`, `release_id` и `task_id` строк «Кого позвать»,
    `mark_key`, шапка «Сводки» и метаданные файла. Если источники расходятся
    или филиалов несколько, возвращается конфликт: выбор одного не делается.
    """
    workbook = _open_workbook(source)
    found: dict[str, set[str]] = {}
    raw: list[str] = []
    timezone_name = ""

    def remember(
        name: str,
        value: Any,
        pattern: re.Pattern[str] | None = None,
    ) -> None:
        nonlocal timezone_name
        text = _text(value)
        if not text:
            return
        if pattern is None:
            matches = [text]
        else:
            matches = [str(item) for item in pattern.findall(text)]
            if not matches:
                return
        if text not in raw:
            raw.append(text)
        for match in matches:
            digits = str(match).strip()
            if digits.isascii() and digits.isdigit():
                found.setdefault(name, set()).add(digits)

    try:
        if sheet_name in workbook.sheetnames:
            worksheet = workbook[sheet_name]
            columns: dict[str, int] | None = None
            for values in worksheet.iter_rows(values_only=True):
                if columns is None:
                    candidate = _columns_of(values)
                    if candidate is not None and all(
                        required in candidate for required in REQUIRED_COLUMNS
                    ):
                        columns = candidate
                    continue
                row = _row_values(values, columns)
                remember(
                    "company_id (лист «Кого позвать»)",
                    row.get(COMPANY_COLUMN),
                )
                remember("release_id", row.get(RELEASE_COLUMN), RELEASE_PATTERN)
                remember("task_id", row.get(TASK_COLUMN), TASK_PATTERN)
                key = _text(row.get(KEY_COLUMN))
                if key:
                    parsed = parse_key(key)
                    if parsed is not None and not parsed.is_legacy:
                        remember("mark_key", parsed.company_id)
        if summary_sheet in workbook.sheetnames:
            worksheet = workbook[summary_sheet]
            for values in worksheet.iter_rows(values_only=True):
                for value in values:
                    text = _text(value)
                    if not text:
                        continue
                    remember(
                        "шапка «Сводки» (филиал)", text, BRANCH_PATTERN
                    )
                    remember(
                        "шапка «Сводки» (release_id)", text, RELEASE_PATTERN
                    )
                    remember(
                        "шапка «Сводки» (task_id)", text, TASK_PATTERN
                    )
                    timezone_matches = TIMEZONE_PATTERN.findall(text)
                    if timezone_matches and not timezone_name:
                        timezone_name = timezone_matches[0]
        remember(
            "метаданные файла",
            getattr(workbook.properties, "title", ""),
        )
    finally:
        workbook.close()

    candidates = tuple(
        sorted(
            {item for values in found.values() for item in values},
            key=_company_key,
        )
    )
    return CompanyDetection(
        company_id=candidates[0] if len(candidates) == 1 else None,
        candidates=candidates,
        found={
            name: tuple(sorted(values, key=_company_key))
            for name, values in found.items()
        },
        raw_values=tuple(raw),
        timezone_name=timezone_name,
    )


def _legacy_columns(candidate: Mapping[str, int]) -> dict[str, int] | None:
    """Шапка старого отчёта без «Канала», но с «Как связались» (один прогон)."""
    if CONTACT_COLUMN in candidate or LEGACY_CONTACT_COLUMN not in candidate:
        return None
    missing = [
        name
        for name in REQUIRED_COLUMNS
        if name != CONTACT_COLUMN and name not in candidate
    ]
    if missing:
        return None
    columns = dict(candidate)
    columns[CONTACT_COLUMN] = candidate[LEGACY_CONTACT_COLUMN]
    return columns


def _collect_report_rows(
    values_rows: Iterable[Any],
    *,
    company: str,
    branch_tz: ZoneInfo,
    warnings: list[str],
) -> tuple[list[ImportedRow], list[str], list[str], int, int]:
    """Разобрать строки листа «Кого позвать»: общий шаг XLSX и Google Таблиц.

    Строка заголовков ищется по обязательным столбцам (`REQUIRED_COLUMNS`),
    поэтому читается та же раскладка, что у отчёта. Возвращает строки
    филиала, встреченные `release_id` и `task_id`, число пропущенных строк и
    число строк с ключом.
    """
    rows: list[ImportedRow] = []
    release_ids: list[str] = []
    task_ids: list[str] = []
    columns: dict[str, int] | None = None
    skipped = 0
    total_keyed = 0
    for row_no, values in enumerate(values_rows, start=1):
        if columns is None:
            candidate = _columns_of(values)
            if candidate is not None and all(
                name in candidate for name in REQUIRED_COLUMNS
            ):
                columns = candidate
            elif candidate is not None:
                # Резерв одного прогона: в старой шапке ещё «Как связались».
                columns = _legacy_columns(candidate)
            continue
        row = _row_values(values, columns)
        release = _text(row.get(RELEASE_COLUMN))
        task = _text(row.get(TASK_COLUMN))
        if release:
            release_ids.append(release)
        if task:
            task_ids.append(task)
        key = _text(row.get(KEY_COLUMN))
        if not key:
            if any(
                _text(row.get(name))
                for name in (
                    CONTACT_COLUMN,
                    ACTION_COLUMN,
                    REMIND_COLUMN,
                    COMMENT_COLUMN,
                )
            ):
                warnings.append(
                    f"Строка {row_no}: пустой mark_key — пропущена."
                )
                skipped += 1
            continue
        parsed = parse_key(key)
        row_company = _text(row.get(COMPANY_COLUMN)) or (
            parsed.company_id if parsed is not None else ""
        )
        if (
            parsed is None
            or parsed.is_legacy
            or row_company != parsed.company_id
        ):
            warnings.append(
                f"Строка {row_no}: некорректный mark_key — пропущена."
            )
            skipped += 1
            continue
        total_keyed += 1
        if row_company != company:
            skipped += 1
            continue
        rows.append(
            _row_from_values(
                row_no, row, branch_tz=branch_tz, warnings=warnings
            )
        )
    if columns is None:
        raise AdminTaskImportError(
            "Не найдена строка заголовков листа «Кого позвать»: нужны "
            "колонки " + ", ".join(REQUIRED_COLUMNS) + "."
        )
    return rows, release_ids, task_ids, skipped, total_keyed


def report_from_sheet_rows(
    rows: Sequence[Any],
    *,
    summary_rows: Sequence[Any] = (),
    company_id: str = "",
    source: str = "",
    timezone_name: str | None = None,
) -> ReportImport:
    """Собрать `ReportImport` из значений листов Google Таблицы.

    Разбор строк тот же, что у XLSX (`read_report`): `mark_key`, «Канал»,
    «Следующее действие», «Когда перезвонить», «Комментарий». Дата работы,
    администратор и выпуск читаются только из шапки «Сводки»: без них поля
    остаются пустыми, и вызывающий код такие события не пишет.
    """
    company = _text(company_id)
    if not (company.isascii() and company.isdigit()):
        raise AdminTaskImportError(
            f"Некорректный company_id: {company or '—'}. Ожидается числовой ID."
        )
    summary = _summary_header_values(summary_rows)
    branch_tz = _branch_zone(
        timezone_name or _summary_timezone(summary) or DEFAULT_TIMEZONE
    )
    warnings: list[str] = []
    collected: list[ImportedRow] = []
    release_ids: list[str] = []
    task_ids: list[str] = []
    skipped = 0
    if any(_text(value) for row in rows for value in row):
        collected, release_ids, task_ids, skipped, _ = _collect_report_rows(
            rows, company=company, branch_tz=branch_tz, warnings=warnings
        )
    if len(set(release_ids)) > 1:
        warnings.append(
            "В листе несколько выпусков (release_id): строки применены все, "
            "проверьте, что это один отчёт."
        )
    return ReportImport(
        source=source or "Google Таблица",
        # Выпуск — только из шапки «Сводки»: по нему импорт отличает прошлую
        # загрузку от текущей. Без выпуска в шапке события не пишутся.
        release_id=_summary_release_id(summary),
        task_id=_summary_task_id(summary) or _unique_value(task_ids),
        company_id=company,
        rows=tuple(collected),
        skipped=skipped,
        warnings=tuple(warnings),
        work_date=_summary_work_date(summary),
        admin_name=_summary_admin_name(summary),
    )


def read_report(
    source: Path | str | bytes | BinaryIO,
    *,
    company_id: str | None = None,
    sheet_name: str = CALL_SHEET,
    summary_sheet: str = SUMMARY_SHEET,
    timezone_name: str | None = None,
) -> ReportImport:
    """Прочитать лист «Кого позвать» и собрать отметки администратора.

    Филиал определяется по самому файлу. Явный `company_id` допускается только
    как проверка: если файл относится к другому филиалу, импорт отклоняется.
    Файл только читается; скрытые технические колонки не меняются.
    """
    payload = _materialize_source(source)
    detection = detect_report_company(payload, sheet_name=sheet_name)
    if detection.is_conflict:
        raise AdminTaskImportError(_conflict_message(detection))
    explicit = str(company_id or "").strip()
    if explicit:
        if not (explicit.isascii() and explicit.isdigit()):
            raise AdminTaskImportError(
                f"Некорректный company_id: {explicit}. Ожидается числовой ID."
            )
        if detection.company_id and detection.company_id != explicit:
            raise AdminTaskImportError(
                f"Файл относится к филиалу {detection.company_id}, "
                f"а указан {explicit}."
            )
        company = explicit
    else:
        if not detection.company_id:
            raise AdminTaskImportError(_undetermined_message(detection))
        company = detection.company_id
    registry_path = default_admin_registry_path(company)
    if not registry_path.exists():
        raise AdminTaskImportError(
            f"У филиала {company} нет реестра администраторов "
            f"({registry_path}): импорт отклонён."
        )
    try:
        registry = load_admin_registry(registry_path, company_id=company)
    except AdminRegistryError as exc:
        raise AdminTaskImportError(
            f"Реестр администраторов филиала {company} недоступен: {exc}"
        ) from exc
    branch_tz = _branch_zone(
        timezone_name or detection.timezone_name or DEFAULT_TIMEZONE
    )
    workbook = _open_workbook(payload)
    warnings: list[str] = []
    if not registry.administrators:
        warnings.append(
            f"У филиала {company} в реестре нет администраторов "
            f"({registry_path})."
        )
    summary: dict[str, str] = {}
    try:
        if sheet_name not in workbook.sheetnames:
            raise AdminTaskImportError(
                f"В файле нет листа «{sheet_name}»: это не отчёт «Кого позвать»."
            )
        if summary_sheet in workbook.sheetnames:
            summary = _summary_header_values(
                workbook[summary_sheet].iter_rows(values_only=True)
            )
        (
            rows,
            release_ids,
            task_ids,
            skipped,
            total_keyed,
        ) = _collect_report_rows(
            workbook[sheet_name].iter_rows(values_only=True),
            company=company,
            branch_tz=branch_tz,
            warnings=warnings,
        )
    finally:
        workbook.close()
    release_id = _unique_value(release_ids)
    if not release_id:
        raise AdminTaskImportError(
            "Файл без release_id отклоняется целиком: это может быть чужой "
            "или неполный отчёт."
        )
    if len(set(release_ids)) > 1:
        warnings.append(
            "В файле несколько выпусков (release_id): строки применены все, "
            "проверьте, что это один отчёт."
        )
    if not rows and total_keyed:
        raise AdminTaskImportError(
            f"В файле нет строк филиала {company}: проверьте выбранный отчёт."
        )
    return ReportImport(
        source=_source_name(source),
        release_id=release_id,
        task_id=_unique_value(task_ids),
        company_id=company,
        rows=tuple(rows),
        skipped=skipped,
        warnings=tuple(warnings),
        work_date=_summary_work_date(summary),
        admin_name=_summary_admin_name(summary),
    )


def _row_work_date(row: ImportedRow) -> date | None:
    """Дата контакта строки — дата окна задачи из `mark_key`."""
    text = str(row.window_start or "")[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _marks_lookup(path: Path | None) -> Callable[[str], dict[str, Any] | None]:
    """Поиск сохранённой отметки `contact_marks` по `mark_key` с кэшем.

    База может быть недоступна (нет файла, чужая схема) — тогда сверка
    пропускается, импорт не падает: «нет данных» вместо догадки.
    """
    cache: dict[str, dict[str, Any] | None] = {}

    def lookup(mark_key: str) -> dict[str, Any] | None:
        key = str(mark_key or "").strip()
        if not key:
            return None
        if key not in cache:
            try:
                cache[key] = ContactLogStore(path).get_mark(key)
            except (ContactLogError, sqlite3.Error, OSError):
                cache[key] = None
        return cache[key]

    return lookup


def _channel_is_carried(
    channel: str, day: date, previous: Mapping[str, Any] | None
) -> bool:
    """Канал перенесён из прошлого выпуска без изменений.

    Сверка — с сохранённой отметкой `contact_marks` того же `mark_key`: канал
    совпадает, а дата работы отметки другая (более ранняя). Такое значение —
    перенос, а не новое касание: событие `contacted` не пишется. Новое
    значение или изменённое даёт дату отметки, равную дате шапки.
    """
    if not previous:
        return False
    stored = str(previous.get("contact_status") or "").strip()
    if stored != str(channel or "").strip():
        return False
    stored_day = str(previous.get("work_date") or "")[:10]
    return bool(stored_day) and stored_day != day.isoformat()


def _write_contact_events(
    imported: ReportImport,
    *,
    path: Path | None,
    now: datetime,
) -> ImportedEvents:
    """Записать ответы администратора в `contact_events`.

    Дата контакта — дата работы из шапки «Сводки», если она прочитана; без неё
    действует прежнее правило — дата окна задачи (`window_start`). Админ
    пишется только вместе с датой из шапки: без неё источник имени неизвестен,
    и поле остаётся пустым. Повторная загрузка того же `release_id` не сдвигает
    паузу 21 день и не создаёт дублей. «УДАЛИТЬ» в комментарии снимает события
    этого выпуска за дату.

    «Канал» пишется в `contact_events.channel`, но только когда значение новое
    или изменилось относительно сохранённого для этого `mark_key` в
    `contact_marks`: перенесённый из прошлого выпуска канал касанием не
    считается (см. `_channel_is_carried`).
    """
    report_day = imported.work_date
    admin_name = imported.admin_name if report_day is not None else ""
    by_day: dict[date, list[dict[str, Any]]] = {}
    deletions: dict[date, list[str]] = {}
    warnings: list[str] = []
    marks = _marks_lookup(path)
    for row in imported.rows:
        day = report_day or _row_work_date(row)
        if day is None:
            if row.has_changes:
                warnings.append(
                    f"Строка {row.row_no}: не удалось определить дату контакта — "
                    "событие не записано."
                )
            continue
        key = normalize_client_key(row.client_key)
        if key is None:
            if row.has_changes:
                warnings.append(
                    f"Строка {row.row_no}: телефон {mask_phone(row.client_key)} "
                    "не распознан — событие не записано."
                )
            continue
        if row.delete:
            deletions.setdefault(day, []).append(key)
            continue
        if not row.has_changes:
            continue
        channel = row.contact_status or ""
        if channel and _channel_is_carried(channel, day, marks(row.status_key)):
            # Значение перенесено без изменений: это не новое касание.
            channel = ""
        by_day.setdefault(day, []).append(
            {
                "row_no": row.row_no,
                "company_id": row.company_id or imported.company_id,
                "client_key": key,
                "contact_status": channel,
                "next_action": row.next_action,
                "do_not_disturb": row.do_not_disturb,
                "callback_date": row.remind_at.date() if row.remind_at else None,
                "comment": (
                    "" if row.comment.lower() == DELETE_MARKER else row.comment
                ),
                "category": row.category,
            }
        )
    recorded = 0
    duplicates = 0
    unchanged = 0
    legacy_skipped = 0
    admin_filled = 0
    try:
        for day in sorted(by_day):
            result = import_report_rows(
                by_day[day],
                work_date=day,
                release_id=imported.release_id,
                admin_name=admin_name,
                path=path,
                now=now,
            )
            recorded += result.recorded
            duplicates += result.duplicates
            unchanged += result.unchanged
            legacy_skipped += result.legacy_skipped
            admin_filled += result.admin_filled
            warnings.extend(result.warnings)
        for day, keys in sorted(deletions.items()):
            clear_report_events(
                imported.company_id,
                keys,
                work_date=day,
                release_id=imported.release_id,
                path=path,
            )
    except ContactStoreError as exc:
        warnings.append(f"События контактов не записаны: {exc}")
    return ImportedEvents(
        recorded=recorded,
        duplicates=duplicates,
        unchanged=unchanged,
        warnings=tuple(warnings),
        legacy_skipped=legacy_skipped,
        admin_filled=admin_filled,
    )


def apply_report(
    imported: ReportImport,
    *,
    status_path: Path,
    now: datetime | None = None,
    contact_log_path: Path | None = None,
) -> ImportOutcome:
    """Применить прочитанные строки: статус отчёта и события контактов.

    Статус (`admin_task_status`) остаётся для экрана карточки, а правила
    списка «Кого позвать» теперь читают `contact_events` — оба пишутся из
    одного и того же ответа администратора.
    """
    stamp = now or datetime.now()
    status = load_status(status_path)
    changes: dict[str, dict[str, Any]] = {}
    deletions: list[str] = []
    unchanged = 0
    for row in imported.rows:
        if row.delete:
            deletions.append(row.status_key)
            continue
        if not row.has_changes:
            unchanged += 1
            continue
        fields: dict[str, Any] = {
            "client_key": row.client_key,
            "client_name": row.client_name,
            "staff_name": row.staff_name,
            "window_start": row.window_start,
            "category": row.category,
            "company_id": row.company_id,
        }
        if row.contact_status:
            fields["contact_status"] = row.contact_status
        if row.do_not_disturb is not None:
            fields["do_not_disturb"] = row.do_not_disturb
        if row.remind_at is not None:
            stored = status.get(row.status_key)
            if (
                stored is not None
                and stored.remind_at is not None
                and stored.remind_at.date() == row.remind_at.date()
            ):
                # Дата та же: сохранённое время не подменяется утренним.
                fields["remind_at"] = stored.remind_at
            else:
                fields["remind_at"] = row.remind_at
        changes[row.status_key] = fields
    if changes or deletions:
        try:
            apply_status_changes(
                status_path, changes, deletions=deletions, now=stamp
            )
        except AdminTaskStatusError as exc:
            raise AdminTaskImportError(str(exc)) from exc
    contact = _write_contact_events(imported, path=contact_log_path, now=stamp)
    return ImportOutcome(
        source=imported.source,
        release_id=imported.release_id,
        task_id=imported.task_id,
        company_id=imported.company_id,
        rows_read=len(imported.rows),
        applied=len(changes),
        deleted=len(deletions),
        unchanged=unchanged,
        skipped=imported.skipped,
        warnings=tuple(imported.warnings) + contact.warnings,
        status_path=str(status_path),
        events_recorded=contact.recorded,
        events_duplicates=contact.duplicates,
        events_unchanged=contact.unchanged,
        events_legacy_skipped=contact.legacy_skipped,
    )


def _resolve_status_path(
    company_id: str,
    *,
    status_path: Path | None,
    status_dir: Path | None,
) -> Path:
    """Путь статуса: явный файл, каталог данных или отдельный файл филиала."""
    if status_path is not None:
        return Path(status_path)
    if status_dir is not None:
        return Path(status_dir) / f"admin_task_status_{company_id}.json"
    return default_admin_task_status_path(company_id)


def report_date_from_name(path: Path | str) -> date | None:
    """Дата работы из имени отчёта «Отчёт_<филиал>_<ГГГГММДД>.xlsx»."""
    stem = Path(path).stem
    match = _REPORT_STEM_RE.match(stem)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(2), "%Y%m%d").date()
    except ValueError:
        return None


def branch_report_files(
    directory: Path | str,
    company_id: str | int,
) -> list[tuple[date, Path]]:
    """Отчёты филиала в каталоге: пары «дата работы, файл», по дате.

    Имя файла — единственный источник даты: по нему же выпуск отличается от
    повторной выгрузки за другой день. Посторонние файлы пропускаются.
    """
    folder = Path(directory)
    if not folder.is_dir():
        return []
    company = str(company_id).strip()
    if not company.isdigit():
        return []
    found: list[tuple[date, Path]] = []
    for path in folder.glob(f"Отчёт_{company}_*.xlsx"):
        day = report_date_from_name(path)
        if day is not None:
            found.append((day, path))
    found.sort(key=lambda item: (item[0], item[1].name))
    return found


def contacted_pairs_from_reports(
    files: Iterable[Path | str],
    *,
    company_id: str,
    since: date | None = None,
    until: date | None = None,
) -> tuple[dict[tuple[str, str], date], tuple[str, ...]]:
    """Пары «клиент + направление», по которым администратор уже связался.

    Читаются ответы администратора из уже сохранённых отчётов: «Канал»
    (Звонок/WhatsApp/Telegram/MAX/SMS), «Когда перезвонить» и «Не
    беспокоить». Дата
    контакта — дата работы отчёта из имени файла: она не зависит от того, когда
    отчёт прочитан. `date.max` — «Не беспокоить»: пара закрыта без срока.

    Файлы только читаются; повреждённый или чужой отчёт не останавливает
    остальные — причина попадает в предупреждения.
    """
    contacts: dict[tuple[str, str], date] = {}
    warnings: list[str] = []
    for item in files:
        path = Path(item)
        day = report_date_from_name(path)
        if day is None:
            warnings.append(f"{path.name}: дата отчёта не распознана — пропущен.")
            continue
        if since is not None and day < since:
            continue
        if until is not None and day > until:
            continue
        try:
            imported = read_report(path, company_id=company_id)
        except AdminTaskImportError as exc:
            warnings.append(f"{path.name}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - файл отчёта может быть повреждён
            warnings.append(f"{path.name}: не удалось прочитать ({exc}).")
            continue
        for row in imported.rows:
            if not row.client_key:
                continue
            pair = (str(row.client_key), str(row.category))
            if row.do_not_disturb:
                contacts[pair] = date.max
                continue
            if row.contact_status or row.remind_at is not None:
                contacts[pair] = max(contacts.get(pair, day), day)
    return contacts, tuple(warnings)


def import_report(
    source: Path | str | bytes | BinaryIO | ReportImport,
    *,
    company_id: str | None = None,
    status_path: Path | None = None,
    status_dir: Path | None = None,
    now: datetime | None = None,
    timezone_name: str | None = None,
    sheet_name: str = CALL_SHEET,
    dry_run: bool = False,
    contact_log_path: Path | None = None,
) -> ImportOutcome:
    """Прочитать отчёт и перенести отметки администратора в локальный статус.

    Филиал берётся из файла; `company_id` — только проверка соответствия.
    Статус хранится отдельно по филиалам (`admin_task_status_<филиал>.json`),
    поэтому обработка одного филиала не затирает статус другого.

    Источник — файл XLSX или уже прочитанный `ReportImport`: так отметки из
    Google Таблицы (`report_from_sheet_rows`) идут в базу тем же импортом,
    с той же защитой от дублей и тем же статусом.
    """
    if isinstance(source, ReportImport):
        imported = source
        explicit = str(company_id or "").strip()
        if explicit and explicit != imported.company_id:
            raise AdminTaskImportError(
                f"Отметки прочитаны для филиала {imported.company_id}, "
                f"а указан {explicit}."
            )
    else:
        imported = read_report(
            source,
            company_id=company_id,
            sheet_name=sheet_name,
            timezone_name=timezone_name,
        )
    resolved = _resolve_status_path(
        imported.company_id, status_path=status_path, status_dir=status_dir
    )
    if not dry_run:
        load_status_for_company(resolved, imported.company_id)
        outcome = apply_report(
            imported,
            status_path=resolved,
            now=now,
            contact_log_path=contact_log_path,
        )
        return outcome
    applied = sum(
        1 for row in imported.rows if row.has_changes and not row.delete
    )
    deleted = sum(1 for row in imported.rows if row.delete)
    unchanged = sum(1 for row in imported.rows if not row.has_changes)
    return ImportOutcome(
        source=imported.source,
        release_id=imported.release_id,
        task_id=imported.task_id,
        company_id=imported.company_id,
        rows_read=len(imported.rows),
        applied=applied,
        deleted=deleted,
        unchanged=unchanged,
        skipped=imported.skipped,
        warnings=imported.warnings,
        status_path=str(resolved),
    )


__all__ = [
    "ACTION_COLUMN",
    "COMMENT_COLUMN",
    "CONTACT_COLUMN",
    "DELETE_MARKER",
    "IMPORT_REMIND_TIME",
    "REMIND_COLUMN",
    "REQUIRED_COLUMNS",
    "AdminTaskImportError",
    "CompanyDetection",
    "ImportOutcome",
    "ImportedRow",
    "ReportImport",
    "apply_report",
    "branch_report_files",
    "contacted_pairs_from_reports",
    "detect_report_company",
    "import_report",
    "read_report",
    "report_date_from_name",
    "report_from_sheet_rows",
]
