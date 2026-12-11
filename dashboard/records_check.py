"""Проверка фактических записей филиала за сегодня и два следующих дня.

Модуль переиспользует существующую загрузку `dashboard/yclients_data.py`
(пагинацию `/records/{company_id}` и список сотрудников). Второго API-клиента
нет. Расчёты расписания, загрузки, свободных окон и переносов не изменяются:
здесь только отдельная таблица для сверки с журналом YCLIENTS.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import export_yclients as yclients
from dashboard.analytics import _date_time, _service_rows
from dashboard.service_timings import normalize_identifier, seconds_to_minutes
from dashboard.yclients_data import _fetch_records_range, fetch_company_timezones


DAYS_AHEAD = 3
NO_DATA = "нет данных"

# Технический сотрудник «Предварительная запись» (лист ожидания). Строки этого
# мастера исключаются только из таблицы проверки; исходные записи и расчёты
# расписания не меняются.
TECHNICAL_STAFF_NAME = "предварительная запись"

ATTENDANCE_TITLES = {
    -1: "Неявка/отмена",
    0: "Ожидание",
    1: "Состоялся",
    2: "Подтверждена",
}


class RecordsCheckError(Exception):
    """Не удалось получить список записей для проверки."""


@dataclass(frozen=True)
class RecordCheckRow:
    day: date
    record_id: str
    staff_name: str
    client_id: str | None
    services: str | None
    starts_at: datetime
    ends_at: datetime | None
    duration_minutes: float | None
    amount: float | None
    status: str


@dataclass(frozen=True)
class RecordsCheck:
    company_id: str
    timezone_name: str
    days: tuple[date, ...]
    loaded_at: datetime
    rows: tuple[RecordCheckRow, ...]
    technical_staff_ids: tuple[str, ...]

    @property
    def loaded_at_local(self) -> datetime:
        return self.loaded_at.astimezone(ZoneInfo(self.timezone_name))


def technical_staff_ids(staff: Iterable[dict[str, Any]]) -> set[str]:
    """staff_id технического сотрудника «Предварительная запись»."""
    found: set[str] = set()
    for item in staff:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split()).casefold()
        if name == TECHNICAL_STAFF_NAME:
            staff_id = normalize_identifier(item.get("id"))
            if staff_id is not None:
                found.add(staff_id)
    return found


def branch_days(
    today: date | None,
    timezone_name: str,
    days_ahead: int = DAYS_AHEAD,
) -> tuple[date, ...]:
    if today is None:
        today = datetime.now(ZoneInfo(timezone_name)).date()
    return tuple(today + timedelta(days=index) for index in range(days_ahead))


def build_records_check(
    *,
    company_id: str,
    days: Iterable[date],
    records: Iterable[dict[str, Any]],
    staff: Iterable[dict[str, Any]],
    timezone_name: str,
    loaded_at: datetime | None = None,
) -> RecordsCheck:
    """Собрать таблицу проверки из ответа API. Сетевых запросов нет."""
    try:
        branch_tz = ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise RecordsCheckError(
            f"Неизвестный часовой пояс филиала {company_id}: {timezone_name}."
        ) from exc

    day_list = tuple(days)
    target_days = set(day_list)
    staff_names = {
        staff_id: str(item.get("name") or "Мастер")
        for item in staff
        if isinstance(item, dict)
        and (staff_id := normalize_identifier(item.get("id"))) is not None
    }
    excluded = technical_staff_ids(staff)

    rows: list[RecordCheckRow] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        starts_at = _date_time(record)
        if starts_at is None:
            continue
        starts_local = (
            starts_at.replace(tzinfo=branch_tz)
            if starts_at.tzinfo is None
            else starts_at.astimezone(branch_tz)
        )
        day = starts_local.date()
        # Границы периода — календарные даты филиала, а не UTC.
        if day not in target_days:
            continue
        staff_id = _record_staff_id(record)
        if staff_id is not None and staff_id in excluded:
            continue
        rows.append(
            _build_row(
                record,
                day=day,
                starts_local=starts_local,
                staff_id=staff_id,
                staff_names=staff_names,
            )
        )

    rows.sort(
        key=lambda row: (
            row.day,
            row.starts_at,
            row.staff_name.casefold(),
            row.record_id,
        )
    )
    return RecordsCheck(
        company_id=company_id,
        timezone_name=timezone_name,
        days=day_list,
        loaded_at=loaded_at or datetime.now(timezone.utc),
        rows=tuple(rows),
        technical_staff_ids=tuple(sorted(excluded)),
    )


def load_records_check(
    company_id: str | int = yclients.COMPANY_ID,
) -> RecordsCheck:
    """Загрузить записи филиала через существующий клиент и загрузчик."""
    normalized_company_id = normalize_identifier(company_id)
    if normalized_company_id is None:
        raise RecordsCheckError("Не задан корректный ID филиала.")

    try:
        config = yclients.load_config()
        session = yclients.build_session(
            config["partner_token"], config["user_token"]
        )
        del config
        timezone_name = fetch_company_timezones([normalized_company_id])[
            normalized_company_id
        ]
        period = branch_days(None, timezone_name)
        staff = yclients.fetch_all_staff(session, normalized_company_id)
        records = _fetch_records_range(
            session,
            period[0],
            period[-1],
            normalized_company_id,
        )
    except RecordsCheckError:
        raise
    except yclients.YClientsError as exc:
        raise RecordsCheckError(str(exc)) from exc

    return build_records_check(
        company_id=normalized_company_id,
        days=period,
        records=records,
        staff=staff,
        timezone_name=timezone_name,
    )


def _build_row(
    record: dict[str, Any],
    *,
    day: date,
    starts_local: datetime,
    staff_id: str | None,
    staff_names: dict[str, str],
) -> RecordCheckRow:
    services = _service_rows(record)
    duration_minutes = _record_duration(record, services)
    return RecordCheckRow(
        day=day,
        record_id=str(record.get("id", record.get("record_id")) or NO_DATA),
        staff_name=staff_names.get(
            staff_id or "",
            str(_record_staff_name(record) or "Мастер"),
        ),
        client_id=_client_id(record),
        services=(
            ", ".join(
                str(service.get("title") or service.get("name") or "Услуга")
                for service in services
            )
            or None
        ),
        starts_at=starts_local,
        ends_at=(
            None
            if duration_minutes is None
            else starts_local + timedelta(minutes=duration_minutes)
        ),
        duration_minutes=duration_minutes,
        amount=_record_amount(record, services),
        status=_record_status(record),
    )


def _record_duration(
    record: dict[str, Any],
    services: list[dict[str, Any]],
) -> float | None:
    """Фактическая длительность записи; норматив каталога не подставляется."""
    duration = seconds_to_minutes(record.get("seance_length"))
    if duration is not None:
        return duration
    own_durations = [
        seconds_to_minutes(service.get("seance_length")) for service in services
    ]
    if own_durations and all(value is not None for value in own_durations):
        return float(sum(value for value in own_durations if value is not None))
    return None


def _record_amount(
    record: dict[str, Any],
    services: list[dict[str, Any]],
) -> float | None:
    for key in ("cost", "amount", "total_cost"):
        value = _money(record.get(key))
        if value is not None:
            return value
    costs = [
        value
        for service in services
        if (
            value := _money(
                service.get("cost_to_pay")
                if service.get("cost_to_pay") is not None
                else service.get("cost")
            )
        )
        is not None
    ]
    return float(sum(costs)) if costs else None


def _money(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _record_status(record: dict[str, Any]) -> str:
    deleted = record.get("deleted", record.get("is_deleted", False))
    if deleted is True or str(deleted).strip().lower() in {"1", "true", "yes"}:
        return "Удалена"
    attendance = record.get("attendance")
    try:
        attendance_code = int(attendance)
    except (TypeError, ValueError):
        attendance_code = None
    if attendance_code is not None and attendance_code in ATTENDANCE_TITLES:
        return ATTENDANCE_TITLES[attendance_code]
    status = str(record.get("status") or "").strip()
    return status or NO_DATA


def _record_staff_id(record: dict[str, Any]) -> str | None:
    staff = record.get("staff")
    staff_id = record.get("staff_id")
    if staff_id is None and isinstance(staff, dict):
        staff_id = staff.get("id")
    return normalize_identifier(staff_id)


def _record_staff_name(record: dict[str, Any]) -> str:
    staff = record.get("staff")
    if isinstance(staff, dict):
        return str(staff.get("name") or "")
    return str(record.get("staff_name") or "")


def _client_id(record: dict[str, Any]) -> str | None:
    client = record.get("client")
    client_id = record.get("client_id")
    if client_id is None and isinstance(client, dict):
        client_id = client.get("id")
    return normalize_identifier(client_id)
