"""Вечерний отчёт по изменённым за день строкам «Кого позвать».

Модуль читает локальный `dashboard/.data/admin_task_status.json` (канал связи,
статус доставки, «Не беспокоить», «Напомнить через») и выбирает только записи,
изменённые в отчётную дату. Отчёт сохраняется в JSON-архив
`dashboard/.data/admin_task_reports.json` с датой и филиалом: повторная сборка
за ту же дату заменяет запись, а не дублирует её.

Существующие `invite_marks.json` и `call_results.json` модуль не меняет.
Результаты звонка за день он может посчитать только на чтение, если их
передали явно. Ничего не отправляется, записи YCLIENTS не меняются.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping

from dashboard.admin_task_status import (
    CONTACT_TITLES,
    DELIVERY_TITLES,
    NO_CONTACT_TITLE,
    AdminTaskStatusEntry,
)
from dashboard.call_results import RESULT_TITLES, CallResult

SCHEMA_VERSION = 1


class AdminTaskReportError(Exception):
    """Не удалось собрать или сохранить вечерний отчёт."""


def default_admin_task_report_path() -> Path:
    root = Path(__file__).resolve().parents[1]
    return root / "dashboard" / ".data" / "admin_task_reports.json"


@dataclass(frozen=True)
class EveningReport:
    """Сводка вечернего отчёта по одному филиалу за одну дату."""

    report_date: date
    company_id: str
    generated_at: datetime
    total_rows: int | None
    processed: int
    no_contact: int
    unprocessed: int | None
    contact_counts: Mapping[str, int]
    delivery_counts: Mapping[str, int]
    do_not_disturb: int
    reminders: int
    call_result_counts: Mapping[str, int]
    entries: tuple[AdminTaskStatusEntry, ...] = ()

    @property
    def generated_text(self) -> str:
        return f"{self.generated_at:%d.%m.%Y %H:%M}"

    @property
    def date_text(self) -> str:
        return f"{self.report_date:%d.%m.%Y}"

    def summary_rows(self) -> tuple[dict[str, Any], ...]:
        """Сводка для экрана: подпись и число, без выдуманных значений."""
        rows: list[dict[str, Any]] = [
            {
                "Показатель": "Строк дня",
                "Значение": (
                    self.total_rows if self.total_rows is not None else "—"
                ),
            },
            {"Показатель": "Обработано", "Значение": self.processed},
            {
                "Показатель": "Осталось необработанными",
                "Значение": (
                    self.unprocessed if self.unprocessed is not None else "—"
                ),
            },
        ]
        for code, title in CONTACT_TITLES.items():
            rows.append(
                {
                    "Показатель": f"Связались: {title}",
                    "Значение": self.contact_counts.get(code, 0),
                }
            )
        rows.append(
            {
                "Показатель": NO_CONTACT_TITLE,
                "Значение": self.no_contact,
            }
        )
        for code, title in DELIVERY_TITLES.items():
            rows.append(
                {
                    "Показатель": f"Доставка: {title}",
                    "Значение": self.delivery_counts.get(code, 0),
                }
            )
        rows.append(
            {"Показатель": "Не беспокоить", "Значение": self.do_not_disturb}
        )
        rows.append(
            {"Показатель": "Напомнить через", "Значение": self.reminders}
        )
        for code, title in RESULT_TITLES.items():
            rows.append(
                {
                    "Показатель": f"Результат звонка: {title}",
                    "Значение": self.call_result_counts.get(code, 0),
                }
            )
        return tuple(rows)

    def as_dict(self) -> dict[str, Any]:
        return {
            "report_date": self.report_date.isoformat(),
            "company_id": self.company_id,
            "generated_at": self.generated_at.isoformat(timespec="seconds"),
            "total_rows": self.total_rows,
            "processed": self.processed,
            "no_contact": self.no_contact,
            "unprocessed": self.unprocessed,
            "contact_counts": dict(self.contact_counts),
            "delivery_counts": dict(self.delivery_counts),
            "do_not_disturb": self.do_not_disturb,
            "reminders": self.reminders,
            "call_result_counts": dict(self.call_result_counts),
            "entries": [_entry_dict(item) for item in self.entries],
        }


def _entry_dict(item: AdminTaskStatusEntry) -> dict[str, Any]:
    return {
        "key": item.key,
        "client_key": item.client_key,
        "client_name": item.client_name,
        "staff_name": item.staff_name,
        "window_start": item.window_start,
        "category": item.category,
        "contact_status": item.contact_status or "",
        "contact_title": item.contact_title,
        "delivery_status": item.delivery_status or "",
        "delivery_title": item.delivery_title,
        "do_not_disturb": bool(item.do_not_disturb),
        "remind_at": (
            item.remind_at.isoformat(timespec="seconds")
            if item.remind_at is not None
            else ""
        ),
        "updated_at": item.updated_at.isoformat(timespec="seconds"),
    }


def _same_day(moment: datetime, report_date: date) -> bool:
    return moment.date() == report_date


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _entry_from_dict(raw: Any) -> AdminTaskStatusEntry | None:
    if not isinstance(raw, dict):
        return None
    try:
        updated_at = datetime.fromisoformat(str(raw.get("updated_at", "")))
    except ValueError:
        return None
    remind_at: datetime | None = None
    raw_remind = str(raw.get("remind_at") or "").strip()
    if raw_remind:
        try:
            remind_at = datetime.fromisoformat(raw_remind)
        except ValueError:
            remind_at = None
    return AdminTaskStatusEntry(
        key=str(raw.get("key") or ""),
        updated_at=updated_at,
        contact_status=str(raw.get("contact_status") or "") or None,
        delivery_status=str(raw.get("delivery_status") or "") or None,
        do_not_disturb=bool(raw.get("do_not_disturb")),
        remind_at=remind_at,
        client_key=str(raw.get("client_key") or ""),
        client_name=str(raw.get("client_name") or ""),
        staff_name=str(raw.get("staff_name") or ""),
        window_start=str(raw.get("window_start") or ""),
        category=str(raw.get("category") or ""),
        company_id=str(raw.get("company_id") or ""),
    )


def _report_from_dict(raw: Any) -> EveningReport | None:
    if not isinstance(raw, dict):
        return None
    try:
        report_date = date.fromisoformat(str(raw.get("report_date", "")))
        generated_at = datetime.fromisoformat(str(raw.get("generated_at", "")))
    except ValueError:
        return None
    total_rows = _as_int(raw.get("total_rows"))
    unprocessed = _as_int(raw.get("unprocessed"))
    entries = tuple(
        item
        for item in (_entry_from_dict(value) for value in raw.get("entries") or ())
        if item is not None
    )
    return EveningReport(
        report_date=report_date,
        company_id=str(raw.get("company_id") or ""),
        generated_at=generated_at,
        total_rows=total_rows,
        processed=_as_int(raw.get("processed")) or 0,
        no_contact=_as_int(raw.get("no_contact")) or 0,
        unprocessed=unprocessed,
        contact_counts={
            str(key): _as_int(value) or 0
            for key, value in (raw.get("contact_counts") or {}).items()
        },
        delivery_counts={
            str(key): _as_int(value) or 0
            for key, value in (raw.get("delivery_counts") or {}).items()
        },
        do_not_disturb=_as_int(raw.get("do_not_disturb")) or 0,
        reminders=_as_int(raw.get("reminders")) or 0,
        call_result_counts={
            str(key): _as_int(value) or 0
            for key, value in (raw.get("call_result_counts") or {}).items()
        },
        entries=entries,
    )


def build_evening_report(
    status: Mapping[str, AdminTaskStatusEntry],
    *,
    report_date: date,
    company_id: str,
    total_rows: int | None = None,
    call_results: Mapping[str, CallResult] | None = None,
    now: datetime | None = None,
) -> EveningReport:
    """Собрать сводку по записям, изменённым в отчётную дату.

    Берутся только строки этого филиала, у которых `updated_at` попадает в
    `report_date`: строки другого дня и другого филиала в отчёт не входят.
    «Необработанные» считаются как `total_rows - processed`, если общее число
    строк дня передано; иначе значение не выдумывается и остаётся пустым.
    """
    company = str(company_id).strip()
    if not company:
        raise AdminTaskReportError("Не указан филиал вечернего отчёта.")
    changed = [
        item
        for item in status.values()
        if item.company_id == company and _same_day(item.updated_at, report_date)
    ]
    changed.sort(
        key=lambda item: (
            item.client_name or item.client_key,
            item.staff_name,
            item.window_start,
        )
    )
    contact_counts = {code: 0 for code in CONTACT_TITLES}
    delivery_counts = {code: 0 for code in DELIVERY_TITLES}
    no_contact = 0
    do_not_disturb = 0
    reminders = 0
    for item in changed:
        if item.contact_status in CONTACT_TITLES:
            contact_counts[item.contact_status] += 1
        else:
            no_contact += 1
        if item.delivery_status in DELIVERY_TITLES:
            delivery_counts[item.delivery_status] += 1
        if item.do_not_disturb:
            do_not_disturb += 1
        if item.remind_at is not None:
            reminders += 1
    result_counts = {code: 0 for code in RESULT_TITLES}
    for item in (call_results or {}).values():
        if str(item.company_id) != company:
            continue
        if not _same_day(item.recorded_at, report_date):
            continue
        if item.result in result_counts:
            result_counts[item.result] += 1
    processed = len(changed)
    unprocessed = (
        max(int(total_rows) - processed, 0) if total_rows is not None else None
    )
    return EveningReport(
        report_date=report_date,
        company_id=company,
        generated_at=now or datetime.now(),
        total_rows=total_rows,
        processed=processed,
        no_contact=no_contact,
        unprocessed=unprocessed,
        contact_counts=contact_counts,
        delivery_counts=delivery_counts,
        do_not_disturb=do_not_disturb,
        reminders=reminders,
        call_result_counts=result_counts,
        entries=tuple(changed),
    )


def load_reports(path: Path) -> list[EveningReport]:
    """Прочитать архив вечерних отчётов. Нет файла — пусто."""
    if not path.exists():
        return []
    try:
        with path.open(encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise AdminTaskReportError(
            f"Не удалось прочитать вечерние отчёты {path}: {exc}"
        ) from exc
    if not isinstance(state, dict):
        raise AdminTaskReportError(f"Вечерние отчёты {path} повреждены.")
    raw_reports = state.get("reports")
    if not isinstance(raw_reports, list):
        return []
    return [
        item
        for item in (_report_from_dict(raw) for raw in raw_reports)
        if item is not None
    ]


def save_evening_report(
    path: Path, report: EveningReport
) -> list[EveningReport]:
    """Сохранить отчёт в архив: запись за ту же дату и филиал заменяется."""
    reports = [
        item
        for item in load_reports(path)
        if not (
            item.report_date == report.report_date
            and item.company_id == report.company_id
        )
    ]
    reports.append(report)
    reports.sort(key=lambda item: (item.report_date, item.company_id))
    _write_reports(path, reports)
    return reports


def _write_reports(path: Path, reports: list[EveningReport]) -> None:
    """Атомарная запись архива: временный файл рядом и `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            delete=False,
            suffix=".tmp",
        ) as temporary_file:
            json.dump(
                {
                    "schema_version": SCHEMA_VERSION,
                    "reports": [item.as_dict() for item in reports],
                },
                temporary_file,
                ensure_ascii=False,
                indent=2,
            )
            temporary_path = Path(temporary_file.name)
        os.replace(temporary_path, path)
    except OSError as exc:
        raise AdminTaskReportError(
            f"Не удалось сохранить вечерние отчёты {path}: {exc}"
        ) from exc
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink(missing_ok=True)


__all__ = [
    "SCHEMA_VERSION",
    "AdminTaskReportError",
    "EveningReport",
    "build_evening_report",
    "default_admin_task_report_path",
    "load_reports",
    "save_evening_report",
]
