"""Импорт отметок из XLSX-отчётов в базу контактов (этап 2).

Источник истины — XLSX-отчёт: дата работы берётся из шапки «Сводка» (B2),
администратор — из B4 (или из реестра по скрытому `administrator_id`), строки —
с листа «Кого позвать» по техническому `mark_key`. JSON статусов не меняется и
используется только как дополнение для записей, которых нет ни в одном XLSX.

Двухфазный порядок: `plan_import` ничего не пишет и возвращает план (что будет
создано/обновлено, какие филиалы и даты, где не определён администратор),
`apply_import` записывает план в базу. Диалог по администратору передаётся
функцией `ask_admin`, поэтому импорт тестируется без ввода с клавиатуры.

Правила:

* `work_date` — всегда дата отчёта из «Сводки», а не имя файла и не
  `window_start`; повторный импорт её не меняет;
* для строк XLSX `marked_at = updated_at = imported_at =` время запуска
  импорта: точное время метки администратора неизвестно и не выдумывается;
* строка с «УДАЛИТЬ» в комментарии пропускается с предупреждением, сохранённые
  записи не удаляются;
* пустые `admin_name`, `comment`, `next_action`, `callback_date` не затирают
  сохранённые значения (это делает `ContactLogStore`);
* в лог попадают только файлы, филиалы, даты, счётчики и ФИО администратора —
  телефоны и имена клиентов не выводятся.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from openpyxl import load_workbook

from dashboard.admin_registry import AdminRegistryError, load_admin_registry
from dashboard.admin_task_import import (
    AdminTaskImportError,
    read_report,
)
from dashboard.admin_task_status import (
    AdminTaskStatusError,
    default_admin_task_status_path,
    load_status_for_company,
)
from dashboard.contact_log import ContactLogError, ContactLogStore
from dashboard.daily_report import call_sheet_header
from dashboard.daily_report_xlsx import (
    CALL_SHEET,
    SUMMARY_ADMIN_LIST_COLUMN,
    SUMMARY_SHEET,
)
from dashboard.invite_marks import parse_key
from dashboard.service_timings import normalize_identifier
from dashboard.window_label import window_label

ROOT = Path(__file__).resolve().parents[1]

RESOLVED_BY_HEADER = "auto_header"
RESOLVED_BY_REGISTRY = "registry"
RESOLVED_BY_REPORT_LIST = "report_list"
RESOLVED_BY_MANUAL = "manual"

ANSWER_REGISTRY = "registry"
ANSWER_MANUAL = "manual"
ANSWER_SKIP = "skip"
ANSWER_CANCEL = "cancel"

_DELETE_MARKER = "УДАЛИТЬ"
_DATE_PATTERNS = ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y")
_GENERATED_PATTERNS = ("%d.%m.%Y %H:%M", "%Y-%m-%d %H:%M", "%d.%m.%Y")
_RELEASE_RE = re.compile(r"\bDR-[A-Za-z0-9_-]+\b")
_TASK_RE = re.compile(r"задача\s+([A-Za-z0-9_.:-]+)")
_COMPANY_RE = re.compile(r"филиал\s+(\d+)", re.IGNORECASE)
_ADMIN_ID_RE = re.compile(r"\badm-[A-Za-z0-9_-]+\b")
_SERVICE_PREFIX = "Услуга:"


class ContactImportError(Exception):
    """Отчёт не прочитан: причина готова для лога без персональных данных."""


@dataclass(frozen=True)
class Summary:
    """Шапка «Сводки»: филиал, дата работы, администратор и выпуск."""

    path: Path
    company_id: str
    work_date: date
    admin_id: str = ""
    admin_name: str = ""
    release_id: str = ""
    task_id: str = ""
    generated_at: str = ""
    report_file: str = ""
    admin_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdminQuestion:
    """Вопрос по администратору отчёта, если ФИО не определено."""

    company_id: str
    work_date: date
    release_id: str
    task_id: str
    admin_id: str
    report_file: str
    registry: tuple[tuple[str, str], ...] = ()

    def text(self) -> str:
        lines = [
            f"Филиал {self.company_id}, дата отчёта {self.work_date:%d.%m.%Y}.",
            "Не удалось определить администратора.",
        ]
        if self.registry:
            lines.append(
                "В реестре есть: "
                + ", ".join(f"{admin_id} = {name}" for admin_id, name in self.registry)
                + "."
            )
        lines.append("Кто администрировал этот отчёт?")
        number = 1
        for _admin_id, name in self.registry:
            lines.append(f"{number}. {name}")
            number += 1
        lines.append(f"{number}. Другой администратор (ввести ФИО вручную)")
        lines.append(f"{number + 1}. Пропустить этот файл/дату")
        lines.append(f"{number + 2}. Отменить весь импорт")
        return "\n".join(lines)


@dataclass(frozen=True)
class AdminAnswer:
    """Ответ на вопрос по администратору: registry/manual/skip/cancel."""

    kind: str
    admin_id: str = ""
    admin_name: str = ""


@dataclass(frozen=True)
class FilePlan:
    """Итог планирования одного XLSX."""

    path: Path
    company_id: str = ""
    work_date: date | None = None
    admin_id: str = ""
    admin_name: str = ""
    resolved_by: str = ""
    rows: int = 0
    marks: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    duplicates: int = 0
    no_admin: int = 0
    note: str = ""
    error: str = ""
    warnings: tuple[str, ...] = ()

    @property
    def line(self) -> str:
        """Строка проверки ФИО внутри файла (без персональных данных клиентов)."""
        parts = [f"[{self.company_id or '?'}] {self.path.name}"]
        if self.work_date is not None:
            parts.append(f"{self.work_date:%d.%m.%Y}")
        if self.admin_id:
            parts.append(f"admin_id={self.admin_id}")
        if self.admin_name:
            parts.append(f"{self.admin_name} ({self.resolved_by or '—'})")
        else:
            parts.append("администратор не определён")
        return " · ".join(parts)


@dataclass(frozen=True)
class ImportPlan:
    """План импорта: ничего не записано, только подготовлено."""

    files: tuple[FilePlan, ...] = ()
    records: tuple[dict[str, Any], ...] = ()
    resolutions: tuple[dict[str, Any], ...] = ()
    questions: tuple[AdminQuestion, ...] = ()
    fallback_records: tuple[dict[str, Any], ...] = ()
    created: int = 0
    updated: int = 0
    skipped: int = 0
    no_admin: int = 0
    errors: tuple[str, ...] = ()
    cancelled: bool = False
    run_at: datetime = field(default_factory=datetime.now)

    def branch_totals(self) -> dict[str, dict[str, int]]:
        """Сводка по филиалам: файлы, строки, создано, обновлено, без админа."""
        totals: dict[str, dict[str, int]] = {}
        for item in self.files:
            if not item.company_id:
                continue
            row = totals.setdefault(
                item.company_id,
                {"files": 0, "rows": 0, "created": 0, "updated": 0,
                 "skipped": 0, "duplicates": 0, "no_admin": 0},
            )
            row["files"] += 1
            row["rows"] += item.rows
            row["created"] += item.created
            row["updated"] += item.updated
            row["skipped"] += item.skipped
            row["duplicates"] += item.duplicates
            row["no_admin"] += item.no_admin
        return totals

    def summary_text(self) -> str:
        """Сводка плана перед записью (пример из задания)."""
        lines: list[str] = []
        totals = self.branch_totals()
        for company in sorted(totals):
            row = totals[company]
            lines.append(f"Филиал {company}:")
            lines.append(f"- файлов XLSX: {row['files']}")
            lines.append(f"- строк с mark_key: {row['rows']}")
            lines.append(f"- будет создано: {row['created']}")
            lines.append(f"- будет обновлено: {row['updated']}")
            if row["skipped"]:
                lines.append(
                    f"- пропущено: {row['skipped']} "
                    f"(повторы mark_key в более ранних выгрузках: "
                    f"{row['duplicates']}, «УДАЛИТЬ»: "
                    f"{row['skipped'] - row['duplicates']})"
                )
            lines.append(
                f"- записей без определённого администратора: {row['no_admin']}"
            )
            lines.append("")
        if self.fallback_records:
            lines.append(
                f"JSON-дополнение (нет строки в XLSX): {len(self.fallback_records)}"
            )
        if self.errors:
            lines.append("Ошибки:")
            lines.extend(f"- {text}" for text in self.errors)
        if self.cancelled:
            lines.append("Импорт отменён пользователем.")
        return "\n".join(lines).strip()


@dataclass(frozen=True)
class ImportResult:
    """Итог записи плана в базу."""

    created: int = 0
    updated: int = 0
    skipped: int = 0
    files: int = 0
    errors: tuple[str, ...] = ()
    cancelled: bool = False


@dataclass(frozen=True)
class MarkRow:
    """Строка листа «Кого позвать» с техническими полями."""

    mark_key: str
    client_key: str
    client_name: str
    staff_id: str
    staff_name: str
    category: str
    service_name: str
    window_start: str
    window_text: str
    contact_status: str
    delivery_status: str
    do_not_disturb: int
    comment: str
    next_action: str
    callback_date: str
    release_id: str
    task_id: str
    row_no: int
    delete: bool = False


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _parse_day(value: Any, *, field_name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value)
    head = text[:10]
    for pattern in _DATE_PATTERNS:
        try:
            return datetime.strptime(head, pattern).date()
        except ValueError:
            continue
    raise ContactImportError(
        f"не удалось разобрать {field_name}: «{text[:20]}»"
    )


def _parse_generated(value: Any) -> str:
    """Дата формирования выпуска в ISO, чтобы сравнивать строки по времени."""
    text = _text(value)
    match = re.search(r"сформирован\s+([0-9./-]+(?:\s+[0-9:]+)?)", text)
    raw = match.group(1).strip() if match else text
    for pattern in _GENERATED_PATTERNS:
        try:
            return datetime.strptime(raw, pattern).isoformat()
        except ValueError:
            continue
    return ""


def _clean_admin_name(value: str) -> str:
    """ФИО администратора из шапки: без служебных приписок после « · »."""
    text = _text(value)
    for separator in ("·", " — ", " - "):
        if separator in text:
            text = text.split(separator)[0]
    return text.strip().strip(",").strip()


def _next_value(cells: Sequence[Any], index: int) -> str:
    """Значение в соседней справа ячейке (метка → значение), без поиска дальше."""
    position = index + 1
    if 0 <= position < len(cells):
        return _text(getattr(cells[position], "value", cells[position]))
    return ""


def _call_sheet_meta(workbook: Any) -> dict[str, str]:
    """Технические поля первой строки «Кого позвать»: компания, выпуск, задача."""
    if CALL_SHEET not in workbook.sheetnames:
        return {}
    sheet = workbook[CALL_SHEET]
    header: dict[str, int] | None = None
    first: Sequence[Any] | None = None
    for row in sheet.iter_rows(min_row=1, max_row=40, values_only=True):
        values = list(row)
        names = [_text(value) for value in values]
        if "mark_key" in names:
            header = {name: index for index, name in enumerate(names) if name}
            continue
        if header is not None and any(_text(value) for value in values):
            first = values
            break
    if header is None or first is None:
        return {}

    def pick(name: str) -> str:
        index = header.get(name)
        if index is None or index >= len(first):
            return ""
        return _text(first[index])

    return {
        "company_id": pick("company_id"),
        "release_id": pick("release_id"),
        "task_id": pick("task_id"),
    }


def _service_from_message(message: str) -> str:
    for line in str(message or "").splitlines():
        text = line.strip()
        if text.startswith(_SERVICE_PREFIX):
            rest = text[len(_SERVICE_PREFIX):].strip()
            return rest.split(". ")[0].rstrip(".").strip()
    return ""


def _call_sheet_rows(workbook: Any) -> dict[str, dict[str, str]]:
    """Технические поля строк «Кого позвать» по `mark_key`."""
    if CALL_SHEET not in workbook.sheetnames:
        return {}
    sheet = workbook[CALL_SHEET]
    header: dict[str, int] | None = None
    rows: dict[str, dict[str, str]] = {}
    for row in sheet.iter_rows(min_row=1, max_row=100000, values_only=True):
        values = list(row)
        names = [_text(value) for value in values]
        if "mark_key" in names:
            header = {name: index for index, name in enumerate(names) if name}
            continue
        if header is None:
            continue

        def pick(name: str) -> str:
            index = header.get(name)
            if index is None or index >= len(values):
                return ""
            return _text(values[index])

        key = pick("mark_key")
        if not key:
            continue
        rows[key] = {
            "release_id": pick("release_id"),
            "task_id": pick("task_id"),
            "company_id": pick("company_id"),
            "client_key": pick("client_key"),
            "staff_id": pick("staff_id"),
            "category": pick("category_code") or pick("Категория"),
            "window_start": pick("window_start"),
            "window_text": pick("Окно"),
            "comment": pick("Комментарий"),
            "next_action": pick("Следующее действие"),
            "message": pick("Сообщение клиенту"),
        }
    return rows


def read_mark_rows(summary: Summary) -> list[MarkRow]:
    """Строки листа «Кого позвать» филиала отчёта.

    «Как связались», «Не беспокоить» и «Когда перезвонить» разбирает
    существующий `admin_task_import.read_report`; комментарий, следующее
    действие и услуга берутся из тех же колонок отчёта.
    """
    try:
        imported = read_report(summary.path, company_id=summary.company_id)
    except AdminTaskImportError as exc:
        raise ContactImportError(f"лист «Кого позвать»: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - повреждённый файл
        raise ContactImportError(f"лист «Кого позвать»: {exc}") from exc

    try:
        workbook = load_workbook(summary.path, data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001 - повреждённый файл
        raise ContactImportError(f"не удалось открыть XLSX: {exc}") from exc
    try:
        meta = _call_sheet_rows(workbook)
    finally:
        workbook.close()

    result: list[MarkRow] = []
    for row in imported.rows:
        key = str(row.status_key or "").strip()
        parsed = parse_key(key)
        if parsed is None or parsed.is_legacy:
            continue
        if str(parsed.company_id) != str(summary.company_id):
            continue
        tech = meta.get(key, {})
        window_start = (
            str(row.window_start or "").strip()
            or tech.get("window_start", "")
            or parsed.window_start
        )
        window_text = tech.get("window_text", "")
        if not window_text or "00:00" in window_text:
            try:
                moment = datetime.fromisoformat(window_start)
                window_text = window_label(moment)
            except ValueError:
                window_text = window_start
        result.append(
            MarkRow(
                mark_key=key,
                client_key=str(row.client_key or tech.get("client_key") or parsed.client_key),
                client_name=str(row.client_name or ""),
                staff_id=str(tech.get("staff_id") or parsed.staff_id),
                staff_name=str(row.staff_name or ""),
                category=str(row.category or tech.get("category") or parsed.category),
                service_name=_service_from_message(tech.get("message", "")),
                window_start=window_start,
                window_text=window_text,
                contact_status=str(row.contact_status or ""),
                delivery_status="",
                do_not_disturb=1 if row.do_not_disturb else 0,
                comment=tech.get("comment", ""),
                next_action=tech.get("next_action", ""),
                callback_date=(
                    row.remind_at.date().isoformat()
                    if row.remind_at is not None
                    else ""
                ),
                release_id=tech.get("release_id") or summary.release_id,
                task_id=tech.get("task_id") or summary.task_id,
                row_no=int(row.row_no or 0),
                delete=bool(row.delete),
            )
        )
    return result


def _admin_names_from_summary(sheet: Any) -> tuple[str, ...]:
    """Скрытая колонка «Сводки» со списком администраторов филиала.

    Копия реестра внутри файла: нужна, когда ФИО в шапке не сохранилось как
    значение, а `config/users/<филиал>.yaml` пуст.
    """
    names: list[str] = []
    for row in sheet.iter_rows(
        min_row=1,
        max_row=30,
        min_col=SUMMARY_ADMIN_LIST_COLUMN,
        max_col=SUMMARY_ADMIN_LIST_COLUMN,
    ):
        text = _text(row[0].value if row else "")
        if text and text not in names:
            names.append(text)
    return tuple(names)


def read_summary(path: Path | str) -> Summary:
    """Прочитать шапку «Сводки»: дата работы, администратор, выпуск, филиал."""
    source = Path(path)
    if not source.exists():
        raise ContactImportError("файл не найден")
    try:
        workbook = load_workbook(source, data_only=True, read_only=True)
    except Exception as exc:  # noqa: BLE001 - повреждённый файл
        raise ContactImportError(f"не удалось открыть XLSX: {exc}") from exc
    try:
        if SUMMARY_SHEET not in workbook.sheetnames:
            raise ContactImportError("нет листа «Сводка»")
        sheet = workbook[SUMMARY_SHEET]
        labels: dict[str, str] = {}
        admin_id = ""
        admin_names = _admin_names_from_summary(sheet)
        for row in sheet.iter_rows(min_row=1, max_row=12):
            cells = list(row)
            for index, cell in enumerate(cells):
                text = _text(cell.value)
                if not text:
                    continue
                if text in ("Дата работы", "Администратор", "Выпуск", "Салон"):
                    labels.setdefault(text, _next_value(cells, index))
                if text == "administrator_id":
                    admin_id = _next_value(cells, index)
                elif not admin_id:
                    match = _ADMIN_ID_RE.search(text)
                    if match:
                        admin_id = match.group(0)
        meta = _call_sheet_meta(workbook)
    finally:
        workbook.close()

    salon = labels.get("Салон", "")
    company_match = _COMPANY_RE.search(salon)
    release_line = labels.get("Выпуск", "")
    release_match = _RELEASE_RE.search(release_line)
    company = (
        company_match.group(1)
        if company_match
        else (meta.get("company_id") or "")
    )
    if not company and release_match:
        release_parts = release_match.group(0).split("-")
        if len(release_parts) >= 3 and release_parts[1].isdigit():
            company = release_parts[1]
    company_key = normalize_identifier(company)
    if company_key is None or not company_key.isdigit():
        raise ContactImportError("не удалось определить филиал отчёта")
    work_date = _parse_day(labels.get("Дата работы", ""), field_name="дату работы")
    task_match = _TASK_RE.search(release_line)
    return Summary(
        path=source,
        company_id=company_key,
        work_date=work_date,
        admin_id=admin_id,
        admin_name=_clean_admin_name(labels.get("Администратор", "")),
        release_id=(
            release_match.group(0) if release_match else meta.get("release_id", "")
        ),
        task_id=(task_match.group(1) if task_match else meta.get("task_id", "")),
        generated_at=_parse_generated(release_line),
        report_file=source.name,
        admin_names=admin_names,
    )


def collect_report_files(directories: Iterable[Path | str]) -> list[Path]:
    """Все `Отчёт_*.xlsx` в указанных каталогах (без временных файлов Excel)."""
    found: list[Path] = []
    for directory in directories:
        folder = Path(directory)
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("Отчёт_*.xlsx")):
            if path.name.startswith("~$") or not path.is_file():
                continue
            if path not in found:
                found.append(path)
    return found


def _registry_for(loader: Callable[..., Any], company_id: str) -> Any | None:
    try:
        registry = loader(company_id=company_id)
    except (AdminRegistryError, OSError, ValueError):
        return None
    return registry


def _mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _status_companies(directory: Path | str | None) -> list[str]:
    """Филиалы, для которых есть JSON статусов (для JSON-дополнения)."""
    folder = (
        Path(directory)
        if directory is not None
        else default_admin_task_status_path("").parent
    )
    if not folder.is_dir():
        return []
    found: set[str] = set()
    for path in folder.glob("admin_task_status_*.json"):
        suffix = path.stem.removeprefix("admin_task_status_")
        if suffix.isdigit():
            found.add(suffix)
    return sorted(found)


@dataclass(frozen=True)
class _AdminChoice:
    admin_id: str = ""
    admin_name: str = ""
    resolved_by: str = ""
    skip: bool = False
    cancel: bool = False
    question: AdminQuestion | None = None


def _resolve_admin(
    store: ContactLogStore,
    summary: Summary,
    registry: Any | None,
    ask_admin: Callable[[AdminQuestion], AdminAnswer | None] | None,
) -> _AdminChoice:
    """B4 → сохранённое решение → реестр по admin_id → вопрос."""
    if summary.admin_name:
        return _AdminChoice(
            summary.admin_id, summary.admin_name, RESOLVED_BY_HEADER
        )

    saved = store.get_admin_resolution(
        summary.company_id,
        summary.work_date,
        summary.release_id,
        summary.task_id,
    )
    if saved and str(saved.get("admin_name") or "").strip():
        saved_id = str(saved.get("admin_id") or "").strip()
        new_id = str(summary.admin_id or "").strip()
        if saved_id == new_id or (not new_id and saved_id):
            # Файл без admin_id доверяет сохранённому решению; новый другой
            # admin_id — повод спросить заново.
            return _AdminChoice(
                saved_id,
                str(saved["admin_name"]).strip(),
                str(saved.get("resolved_by") or RESOLVED_BY_MANUAL),
            )

    if registry is not None and summary.admin_id:
        administrator = registry.find(summary.admin_id)
        if administrator is not None and administrator.title:
            return _AdminChoice(
                administrator.id, administrator.title, RESOLVED_BY_REGISTRY
            )

    if len(summary.admin_names) == 1:
        # ФИО не сохранилось, реестр пуст, но в файле остался список из одного
        # администратора — сомнений нет, диалог не нужен.
        return _AdminChoice(
            summary.admin_id, summary.admin_names[0], RESOLVED_BY_REPORT_LIST
        )

    registry_pairs = tuple(
        (administrator.id, administrator.title)
        for administrator in getattr(registry, "administrators", ())
        if administrator.title
    )
    options = registry_pairs
    if not options and summary.admin_names:
        options = tuple(("", name) for name in summary.admin_names)
    question = AdminQuestion(
        company_id=summary.company_id,
        work_date=summary.work_date,
        release_id=summary.release_id,
        task_id=summary.task_id,
        admin_id=summary.admin_id,
        report_file=summary.report_file,
        registry=options,
    )
    if ask_admin is None:
        return _AdminChoice(question=question)
    answer = ask_admin(question)
    if answer is None or answer.kind == ANSWER_CANCEL:
        return _AdminChoice(cancel=True)
    if answer.kind == ANSWER_SKIP:
        return _AdminChoice(skip=True)
    if answer.kind == ANSWER_MANUAL:
        name = str(answer.admin_name or "").strip()
        if not name:
            return _AdminChoice(skip=True)
        matched = None
        if registry is not None:
            matched = next(
                (
                    administrator
                    for administrator in registry.administrators
                    if administrator.title.casefold() == name.casefold()
                ),
                None,
            )
        return _AdminChoice(
            matched.id if matched is not None else "",
            name,
            RESOLVED_BY_MANUAL,
        )
    admin_id = str(answer.admin_id or summary.admin_id or "").strip()
    administrator = registry.find(admin_id) if registry is not None else None
    if administrator is not None and administrator.title:
        return _AdminChoice(
            administrator.id, administrator.title, RESOLVED_BY_REGISTRY
        )
    chosen = next(
        (name for option_id, name in options if option_id == admin_id),
        "",
    )
    if chosen:
        return _AdminChoice(admin_id, chosen, RESOLVED_BY_REPORT_LIST)
    return _AdminChoice(skip=True)


def _window_text(window_start: str) -> str:
    try:
        moment = datetime.fromisoformat(str(window_start))
    except ValueError:
        return str(window_start)
    return f"{moment:%d.%m.%Y %H:%M}"


def _row_record(
    row: MarkRow,
    summary: Summary,
    choice: _AdminChoice,
    *,
    run_text: str,
) -> dict[str, Any]:
    """Запись `contact_marks` из строки XLSX.

    Время метки администратора неизвестно, поэтому `marked_at` и `updated_at` —
    время импорта (дату контакта не выдумываем); дата контакта — `work_date`.
    """
    return {
        "mark_key": row.mark_key,
        "company_id": summary.company_id,
        "work_date": summary.work_date.isoformat(),
        "release_id": row.release_id or summary.release_id,
        "task_id": row.task_id or summary.task_id,
        "report_file": summary.report_file,
        "imported_at": run_text,
        "admin_id": choice.admin_id,
        "admin_name": choice.admin_name,
        "client_key": row.client_key,
        "client_name": row.client_name,
        "phone": row.client_key,
        "staff_id": row.staff_id,
        "staff_name": row.staff_name,
        "category": row.category,
        "service_name": row.service_name,
        "window_start": row.window_start,
        "window_text": row.window_text or _window_text(row.window_start),
        "contact_status": row.contact_status,
        "delivery_status": row.delivery_status,
        "do_not_disturb": row.do_not_disturb,
        "comment": row.comment,
        "next_action": row.next_action,
        "callback_date": row.callback_date,
        "result": "",
        "marked_at": run_text,
        "updated_at": run_text,
    }


def _fallback_record(
    entry: Any,
    mark_key: str,
    *,
    run_text: str,
) -> dict[str, Any] | None:
    """Запись из JSON, если строки в XLSX нет: дата контакта = дата отметки."""
    parsed = parse_key(str(mark_key))
    if parsed is None or parsed.is_legacy:
        return None
    moment = getattr(entry, "updated_at", None)
    if not isinstance(moment, datetime):
        return None
    moment_text = moment.isoformat(timespec="seconds")
    company = str(getattr(entry, "company_id", "") or parsed.company_id)
    client_key = str(getattr(entry, "client_key", "") or parsed.client_key)
    window_start = str(
        getattr(entry, "window_start", "") or parsed.window_start
    )
    return {
        "mark_key": str(mark_key),
        "company_id": company,
        "work_date": moment.date().isoformat(),
        "release_id": "",
        "task_id": "",
        "report_file": "",
        "imported_at": run_text,
        "admin_id": "",
        "admin_name": "",
        "client_key": client_key,
        "client_name": str(getattr(entry, "client_name", "") or ""),
        "phone": client_key,
        "staff_id": parsed.staff_id,
        "staff_name": str(getattr(entry, "staff_name", "") or ""),
        "category": str(getattr(entry, "category", "") or parsed.category),
        "service_name": "",
        "window_start": window_start,
        "window_text": _window_text(window_start),
        "contact_status": str(getattr(entry, "contact_status", "") or ""),
        "delivery_status": str(getattr(entry, "delivery_status", "") or ""),
        "do_not_disturb": 1 if getattr(entry, "do_not_disturb", False) else 0,
        "comment": "",
        "next_action": "",
        "callback_date": "",
        "result": "",
        "marked_at": moment_text,
        "updated_at": moment_text,
    }

def plan_import(
    store: ContactLogStore,
    *,
    company_id: str | None = None,
    work_date: date | None = None,
    files: Sequence[Path | str] | None = None,
    report_dirs: Sequence[Path | str] = (),
    status_dir: Path | str | None = None,
    ask_admin: Callable[[AdminQuestion], AdminAnswer | None] | None = None,
    run_at: datetime | None = None,
    registry_loader: Callable[..., Any] = load_admin_registry,
) -> ImportPlan:
    """Собрать план импорта: база не меняется.

    XLSX — источник истины. JSON статусов читается только как дополнение для
    ключей, которых нет ни в одном отчёте, и только в режимах сканирования
    (без `--file`). `ask_admin` вызывается для отчётов без администратора;
    без него такие отчёты попадают в сводку как «без администратора».
    """
    run_moment = run_at or datetime.now()
    run_text = run_moment.isoformat(timespec="seconds")
    company_filter = normalize_identifier(company_id) if company_id else None
    if company_filter is not None and not company_filter.isdigit():
        raise ContactImportError(f"Некорректный ID филиала: «{company_id}».")
    paths = (
        [Path(item) for item in files]
        if files is not None
        else collect_report_files(report_dirs or (ROOT, ROOT / "reports"))
    )

    file_plans: list[FilePlan] = []
    errors: list[str] = []
    questions: list[AdminQuestion] = []
    resolutions: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    best: dict[str, tuple[tuple, dict[str, Any]]] = {}
    skipped_pairs: set[tuple[str, str]] = set()
    cancelled = False

    for path in paths:
        try:
            summary = read_summary(path)
        except ContactImportError as exc:
            errors.append(f"{path.name}: {exc}")
            file_plans.append(FilePlan(path=path, error=str(exc)))
            continue
        if company_filter and summary.company_id != company_filter:
            continue
        if work_date and summary.work_date != work_date:
            continue
        registry = _registry_for(registry_loader, summary.company_id)
        try:
            choice = _resolve_admin(store, summary, registry, ask_admin)
        except ContactLogError as exc:
            errors.append(f"{path.name}: {exc}")
            file_plans.append(
                FilePlan(
                    path=path,
                    company_id=summary.company_id,
                    work_date=summary.work_date,
                    error=str(exc),
                )
            )
            continue
        base_plan = dict(
            path=path,
            company_id=summary.company_id,
            work_date=summary.work_date,
            admin_id=choice.admin_id,
            admin_name=choice.admin_name,
            resolved_by=choice.resolved_by,
        )
        if choice.cancel:
            cancelled = True
            file_plans.append(FilePlan(**base_plan, note="импорт отменён"))
            break
        try:
            rows = read_mark_rows(summary)
        except ContactImportError as exc:
            errors.append(f"{path.name}: {exc}")
            file_plans.append(FilePlan(**base_plan, error=str(exc)))
            continue
        deletes = [row for row in rows if row.delete]
        marks = [row for row in rows if not row.delete]
        warnings = tuple(
            f"строка {row.row_no}: «УДАЛИТЬ» в комментарии, пропущена "
            "(удаление в этом этапе не выполняется)"
            for row in deletes
        )
        pair = (summary.company_id, summary.work_date.isoformat())
        if choice.skip or pair in skipped_pairs:
            skipped_pairs.add(pair)
            file_plans.append(
                FilePlan(
                    **base_plan,
                    rows=len(rows),
                    marks=len(marks),
                    skipped=len(rows),
                    note="пропущен по решению",
                    warnings=warnings,
                )
            )
            continue
        if choice.question is not None:
            questions.append(choice.question)
            file_plans.append(
                FilePlan(
                    **base_plan,
                    rows=len(rows),
                    marks=len(marks),
                    no_admin=len(marks),
                    note="администратор не определён",
                    warnings=warnings,
                )
            )
            continue
        if choice.admin_name:
            resolutions[
                (
                    summary.company_id,
                    summary.work_date.isoformat(),
                    summary.release_id,
                    summary.task_id,
                )
            ] = {
                "company_id": summary.company_id,
                "work_date": summary.work_date.isoformat(),
                "release_id": summary.release_id,
                "task_id": summary.task_id,
                "admin_id": choice.admin_id,
                "admin_name": choice.admin_name,
                "resolved_by": choice.resolved_by or RESOLVED_BY_MANUAL,
                "resolved_at": run_text,
            }
        for row in marks:
            record = _row_record(row, summary, choice, run_text=run_text)
            priority = (
                row.release_id,
                row.task_id,
                summary.generated_at,
                _mtime_ns(path),
                row.row_no,
            )
            known = best.get(row.mark_key)
            if known is None or priority > known[0]:
                best[row.mark_key] = (priority, record, str(path))
        file_plans.append(
            FilePlan(
                **base_plan,
                rows=len(rows),
                marks=len(marks),
                skipped=len(deletes),
                warnings=warnings,
            )
        )


    fallback: list[dict[str, Any]] = []
    if not cancelled and files is None:
        companies = {item.company_id for item in file_plans if item.company_id}
        targets = (
            [company_filter]
            if company_filter
            else (sorted(companies) or _status_companies(status_dir))
        )
        for company in targets:
            status_path = (
                Path(status_dir) / f"admin_task_status_{company}.json"
                if status_dir is not None
                else default_admin_task_status_path(company)
            )
            try:
                statuses = load_status_for_company(status_path, company)
            except (AdminTaskStatusError, OSError, ValueError) as exc:
                errors.append(f"{company}: статусы недоступны ({exc})")
                continue
            for key, entry in statuses.items():
                if key in best:
                    continue
                record = _fallback_record(entry, key, run_text=run_text)
                if record is None:
                    continue
                if record["company_id"] != company:
                    continue
                if work_date and record["work_date"] != work_date.isoformat():
                    continue
                fallback.append(record)

    counts: dict[str, dict[str, int]] = {}
    records: list[dict[str, Any]] = [
        best[key][1] for key in sorted(best)
    ]
    owner = {key: best[key][2] for key in best}
    all_keys = [record["mark_key"] for record in (*records, *fallback)]
    existing = store.existing_keys(all_keys)
    created = updated = 0
    for record in records:
        bucket = counts.setdefault(
            owner[record["mark_key"]], {"created": 0, "updated": 0}
        )
        if record["mark_key"] in existing:
            updated += 1
            bucket["updated"] += 1
        else:
            created += 1
            bucket["created"] += 1
    for record in fallback:
        if record["mark_key"] in existing:
            updated += 1
        else:
            created += 1

    rebuilt: list[FilePlan] = []
    for item in file_plans:
        if item.resolved_by and not item.note and not item.error:
            file_counts = counts.get(
                str(item.path), {"created": 0, "updated": 0}
            )
            handled = file_counts["created"] + file_counts["updated"]
            duplicates = max(item.marks - handled, 0)
            item = replace(
                item,
                created=file_counts["created"],
                updated=file_counts["updated"],
                duplicates=duplicates,
                skipped=item.skipped + duplicates,
            )
        rebuilt.append(item)

    return ImportPlan(
        files=tuple(rebuilt),
        records=tuple(records),
        resolutions=tuple(resolutions.values()),
        questions=tuple(questions),
        fallback_records=tuple(fallback),
        created=created,
        updated=updated,
        skipped=sum(item.skipped for item in rebuilt),
        no_admin=sum(item.no_admin for item in rebuilt),
        errors=tuple(errors),
        cancelled=cancelled,
        run_at=run_moment,
    )


def render_file_lines(plan: ImportPlan) -> list[str]:
    """Короткие строки по файлам: филиал, дата, admin_id и ФИО администратора."""
    return [item.line for item in plan.files]


def apply_import(
    plan: ImportPlan,
    store: ContactLogStore,
) -> ImportResult:
    """Записать план: `contact_marks` и решения по администраторам."""
    if plan.cancelled:
        return ImportResult(cancelled=True, files=len(plan.files))
    errors = list(plan.errors)
    for resolution in plan.resolutions:
        try:
            store.save_admin_resolution(resolution)
        except ContactLogError as exc:
            errors.append(
                f"решение по администратору {resolution.get('company_id')} "
                f"{resolution.get('work_date')}: {exc}"
            )
    created = updated = 0
    records = (*plan.records, *plan.fallback_records)
    if records:
        keys = [record["mark_key"] for record in records]
        try:
            existing = store.existing_keys(keys)
            store.upsert_marks(records)
            created = sum(1 for key in keys if key not in existing)
            updated = len(keys) - created
        except ContactLogError as exc:
            # Одна проблемная строка не должна отменять весь импорт: пишем
            # по одной и собираем ошибки.
            errors.append(f"пакетная запись: {exc}")
            created = updated = 0
            for record in records:
                try:
                    existed = store.get_mark(record["mark_key"]) is not None
                    store.upsert_mark(record)
                except (ContactLogError, ValueError, TypeError) as item_exc:
                    errors.append(
                        f"отметка {record.get('mark_key')}: {item_exc}"
                    )
                    continue
                if existed:
                    updated += 1
                else:
                    created += 1
    return ImportResult(
        created=created,
        updated=updated,
        skipped=plan.skipped,
        files=len(plan.files),
        errors=tuple(errors),
        cancelled=False,
    )


__all__ = [
    "ANSWER_CANCEL",
    "ANSWER_MANUAL",
    "ANSWER_REGISTRY",
    "ANSWER_SKIP",
    "AdminAnswer",
    "AdminQuestion",
    "ContactImportError",
    "FilePlan",
    "ImportPlan",
    "ImportResult",
    "MarkRow",
    "RESOLVED_BY_HEADER",
    "RESOLVED_BY_MANUAL",
    "RESOLVED_BY_REGISTRY",
    "Summary",
    "apply_import",
    "collect_report_files",
    "plan_import",
    "read_mark_rows",
    "read_summary",
    "render_file_lines",
]

