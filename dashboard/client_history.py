"""Local client visit history and group-based profiles."""

from __future__ import annotations

import calendar
import json
import os
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from dashboard.analytics import _date_time, _is_cancelled, _service_rows
from dashboard.service_timings import normalize_identifier


VISITED_ATTENDANCE = 1
ACTIVE_FUTURE_ATTENDANCE = {0, 2}
SCHEMA_VERSION = 1


class ClientHistoryError(Exception):
    """Raised when local client history cannot be read or updated safely."""


def history_months_from_env(value: str | None = None) -> int:
    raw_value = os.getenv("YCLIENTS_HISTORY_MONTHS", "18") if value is None else value
    try:
        months = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("YCLIENTS_HISTORY_MONTHS должно быть целым числом.") from exc
    if months < 1 or months > 120:
        raise ValueError("YCLIENTS_HISTORY_MONTHS должно быть от 1 до 120.")
    return months


def future_days_from_env(value: str | None = None) -> int:
    raw_value = os.getenv("YCLIENTS_FUTURE_DAYS", "30") if value is None else value
    try:
        days = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise ValueError("YCLIENTS_FUTURE_DAYS должно быть целым числом.") from exc
    if days < 0 or days > 3650:
        raise ValueError("YCLIENTS_FUTURE_DAYS должно быть от 0 до 3650.")
    return days


def shift_months(value: date, months: int) -> date:
    month_index = value.year * 12 + value.month - 1 + months
    year, month = divmod(month_index, 12)
    return date(year, month + 1, min(value.day, calendar.monthrange(year, month + 1)[1]))


def selected_period(
    today: date | None = None,
    *,
    history_months: int | None = None,
    future_days: int | None = None,
) -> tuple[date, date]:
    reference_date = today or date.today()
    months = history_months_from_env() if history_months is None else history_months
    days = future_days_from_env() if future_days is None else future_days
    if months < 1 or months > 120:
        raise ValueError("Горизонт истории должен быть от 1 до 120 месяцев.")
    if days < 0 or days > 3650:
        raise ValueError("Горизонт будущих записей должен быть от 0 до 3650 дней.")
    return shift_months(reference_date, -months), reference_date + timedelta(days=days)


def service_groups_from_catalog(catalog_state: dict[str, Any]) -> dict[str, str]:
    groups: dict[str, str] = {}
    services = catalog_state.get("services", [])
    if not isinstance(services, list):
        raise ClientHistoryError("Справочник услуг имеет неверный формат.")
    for service in services:
        if not isinstance(service, dict):
            continue
        service_id = normalize_identifier(service.get("service_id", service.get("id")))
        group = str(service.get("service_group") or "").strip()
        if service_id is not None and group:
            groups[service_id] = group
    return groups


def _attendance_code(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _deleted(record: dict[str, Any]) -> bool:
    value = record.get("deleted", record.get("is_deleted", False))
    return value is True or str(value).strip().lower() in {"1", "true", "yes"}


def _service_details(
    record: dict[str, Any],
    service_groups: dict[str, str],
) -> list[dict[str, str]]:
    services: dict[str, dict[str, str]] = {}
    for service in _service_rows(record):
        raw_service_id = service.get("id")
        if raw_service_id is None:
            raw_service_id = service.get("service_id")
        service_id = normalize_identifier(raw_service_id)
        if service_id is None:
            continue
        services[service_id] = {
            "service_id": service_id,
            "name": str(service.get("title") or service.get("name") or "Услуга"),
            "service_group": service_groups.get(service_id, ""),
        }
    return [services[service_id] for service_id in sorted(services)]


def normalize_history_record(
    record: dict[str, Any],
    company_id: str,
    service_groups: dict[str, str],
) -> dict[str, Any] | None:
    starts_at = _date_time(record)
    raw_record_id = record.get("id")
    if raw_record_id is None:
        raw_record_id = record.get("record_id")
    record_id = normalize_identifier(raw_record_id)
    if starts_at is None or record_id is None:
        return None

    client = record.get("client")
    client = client if isinstance(client, dict) else {}
    raw_client_id = client.get("id")
    if raw_client_id is None:
        raw_client_id = record.get("client_id")
    client_id = normalize_identifier(raw_client_id)
    staff = record.get("staff")
    staff = staff if isinstance(staff, dict) else {}
    raw_master_id = record.get("staff_id")
    if raw_master_id is None:
        raw_master_id = staff.get("id")
    master_id = normalize_identifier(raw_master_id)
    attendance = _attendance_code(record.get("attendance"))
    return {
        "company_id": company_id,
        "record_id": record_id,
        "client_id": client_id,
        "client_name": str(client.get("display_name") or client.get("name") or ""),
        "master_id": master_id,
        "master_name": str(staff.get("name") or record.get("staff_name") or ""),
        "starts_at": starts_at.isoformat(),
        "attendance": attendance,
        "deleted": _deleted(record),
        "status": str(record.get("status") or ""),
        "services": _service_details(record, service_groups),
    }


def _record_datetime(record: dict[str, Any]) -> datetime | None:
    value = record.get("starts_at")
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _not_after_now(value: datetime, now: datetime) -> bool:
    if value.tzinfo is None:
        return value <= now.replace(tzinfo=None)
    if now.tzinfo is None:
        now = now.astimezone(value.tzinfo)
    return value <= now.astimezone(value.tzinfo)


def _is_successful_visit(record: dict[str, Any], now: datetime) -> bool:
    starts_at = _record_datetime(record)
    return (
        starts_at is not None
        and _not_after_now(starts_at, now)
        and record.get("attendance") == VISITED_ATTENDANCE
        and not record.get("deleted")
        and not _is_cancelled({"status": record.get("status")})
    )


def _is_active_future_booking(record: dict[str, Any], now: datetime) -> bool:
    starts_at = _record_datetime(record)
    if (
        starts_at is None
        or _not_after_now(starts_at, now)
        or record.get("attendance") not in ACTIVE_FUTURE_ATTENDANCE
        or record.get("deleted")
    ):
        return False
    return not _is_cancelled({"status": record.get("status")})


def build_client_profiles(
    records: list[dict[str, Any]],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    reference_time = now or datetime.now().astimezone()
    clients: dict[tuple[str, str], dict[str, Any]] = {}

    for record in records:
        client_id = normalize_identifier(record.get("client_id"))
        record_id = normalize_identifier(record.get("record_id"))
        if (
            client_id is None
            or record_id is None
            or not _is_successful_visit(record, reference_time)
        ):
            continue

        company_id = str(record["company_id"])
        key = (company_id, client_id)
        profile = clients.setdefault(
            key,
            {
                "company_id": company_id,
                "client_id": client_id,
                "client_name": str(record.get("client_name") or ""),
                "visit_count": 0,
                "last_visit": None,
                "_group_dates": defaultdict(list),
                "_group_counts": defaultdict(int),
                "_record_ids": set(),
            },
        )
        if record_id in profile["_record_ids"]:
            continue
        profile["_record_ids"].add(record_id)
        starts_at = _record_datetime(record)
        if starts_at is None:
            continue
        profile["visit_count"] += 1
        starts_iso = starts_at.isoformat()
        if profile["last_visit"] is None or starts_iso > profile["last_visit"]:
            profile["last_visit"] = starts_iso

        groups_in_visit = {
            str(service.get("service_group") or "").strip()
            for service in record.get("services", [])
            if isinstance(service, dict)
            and str(service.get("service_group") or "").strip()
        }
        for group in groups_in_visit:
            profile["_group_counts"][group] += 1
            profile["_group_dates"][group].append(starts_at.date())

    profiles = []
    for profile in clients.values():
        group_profiles = []
        for group, count in profile["_group_counts"].items():
            visit_dates = sorted(set(profile["_group_dates"][group]))
            intervals = [
                (next_date - prior_date).days
                for prior_date, next_date in zip(visit_dates, visit_dates[1:])
            ]
            group_profiles.append(
                {
                    "service_group": group,
                    "visit_count": count,
                    "last_visit": visit_dates[-1].isoformat(),
                    "average_interval_days": (
                        round(sum(intervals) / len(intervals), 1)
                        if intervals
                        else None
                    ),
                }
            )
        group_profiles.sort(
            key=lambda item: (-item["visit_count"], item["service_group"].casefold())
        )
        profile.pop("_record_ids")
        profile.pop("_group_dates")
        profile.pop("_group_counts")
        profile["groups"] = group_profiles
        profiles.append(profile)

    return sorted(
        profiles,
        key=lambda item: (
            item["company_id"],
            item["client_name"].casefold(),
            item["client_id"],
        ),
    )


def build_future_bookings(
    records: list[dict[str, Any]],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    reference_time = now or datetime.now().astimezone()
    future = [record for record in records if _is_active_future_booking(record, reference_time)]
    return sorted(future, key=lambda item: (item["starts_at"], item["company_id"], item["record_id"]))


def load_client_history(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "schema_version": SCHEMA_VERSION,
            "records": [],
            "profiles": [],
            "future_bookings": [],
            "coverage": {},
            "updated_at": None,
            "complete": False,
        }
    try:
        with path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise ClientHistoryError(f"Не удалось прочитать локальную историю клиентов: {exc}") from exc
    if (
        not isinstance(state, dict)
        or not isinstance(state.get("records"), list)
        or not isinstance(state.get("coverage"), dict)
    ):
        raise ClientHistoryError("Файл локальной истории клиентов имеет неверный формат.")
    state.setdefault("profiles", [])
    state.setdefault("future_bookings", [])
    state.setdefault("updated_at", None)
    state.setdefault("complete", False)
    return state


def save_client_history(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(state, temporary_file, ensure_ascii=False, allow_nan=False, indent=2)
            temporary_file.write("\n")
        os.replace(temporary_path, path)
    except (OSError, TypeError, ValueError) as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise ClientHistoryError(f"Не удалось сохранить локальную историю клиентов: {exc}") from exc


def sync_client_history(
    path: Path,
    company_ids: list[str],
    start_date: date,
    end_date: date,
    fetch_records: Callable[[str, date, date], list[dict[str, Any]]],
    service_groups: dict[str, str],
    *,
    timezone_by_company: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    if start_date > end_date:
        raise ValueError("Начало периода не может быть позже его окончания.")
    normalized_companies = sorted(
        {
            company_id
            for value in company_ids
            if (company_id := normalize_identifier(value)) is not None
        }
    )
    if not normalized_companies:
        raise ValueError("Не заданы филиалы для загрузки истории.")

    fetched_by_company: dict[str, list[dict[str, Any]]] = {}
    source_counts: dict[str, int] = {}
    clients_without_id: dict[str, int] = {}
    for company_id in normalized_companies:
        source_records = fetch_records(company_id, start_date, end_date)
        if not isinstance(source_records, list) or any(
            not isinstance(record, dict) for record in source_records
        ):
            raise ClientHistoryError(
                f"Филиал {company_id}: API вернул некорректный список записей."
            )
        source_counts[company_id] = len(source_records)
        normalized_records = []
        seen_record_ids: set[str] = set()
        clients_without_id[company_id] = 0
        for source_record in source_records:
            normalized = normalize_history_record(source_record, company_id, service_groups)
            if normalized is None:
                raise ClientHistoryError(
                    f"Филиал {company_id}: запись без корректного ID или даты; "
                    "локальная история не заменена."
                )
            starts_at = _record_datetime(normalized)
            if starts_at is None or not start_date <= starts_at.date() <= end_date:
                raise ClientHistoryError(
                    f"Филиал {company_id}: API вернул запись вне выбранного периода; "
                    "локальная история не заменена."
                )
            if normalized["record_id"] in seen_record_ids:
                raise ClientHistoryError(
                    f"Филиал {company_id}: повторный ID записи; "
                    "локальная история не заменена."
                )
            seen_record_ids.add(normalized["record_id"])
            if normalized["client_id"] is None:
                clients_without_id[company_id] += 1
            normalized_records.append(normalized)
        fetched_by_company[company_id] = normalized_records

    state = load_client_history(path)
    retained_records = [
        record
        for record in state["records"]
        if isinstance(record, dict)
        and str(record.get("company_id")) not in fetched_by_company
    ]
    all_records = retained_records + [
        record for company_records in fetched_by_company.values() for record in company_records
    ]
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    coverage = dict(state.get("coverage", {}))
    for company_id, company_records in fetched_by_company.items():
        coverage[company_id] = {
            "complete": True,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "record_count": source_counts[company_id],
            "stored_record_count": len(company_records),
            "records_without_client_id": clients_without_id[company_id],
            "timezone": (timezone_by_company or {}).get(company_id),
            "updated_at": timestamp,
        }

    state.update(
        {
            "schema_version": SCHEMA_VERSION,
            "records": all_records,
            "profiles": build_client_profiles(all_records, now),
            "future_bookings": build_future_bookings(all_records, now),
            "coverage": coverage,
            "updated_at": timestamp,
            "complete": all(
                coverage.get(company_id, {}).get("complete") is True
                and coverage[company_id].get("start_date") == start_date.isoformat()
                and coverage[company_id].get("end_date") == end_date.isoformat()
                for company_id in normalized_companies
            ),
        }
    )
    save_client_history(path, state)
    return state


def refresh_local_profiles(
    path: Path,
    service_groups: dict[str, str],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    state = load_client_history(path)
    for record in state["records"]:
        if not isinstance(record, dict):
            continue
        for service in record.get("services", []):
            if isinstance(service, dict):
                service["service_group"] = service_groups.get(
                    str(service.get("service_id") or ""),
                    "",
                )
    profiles = build_client_profiles(state["records"], now)
    future_bookings = build_future_bookings(state["records"], now)
    if profiles != state.get("profiles") or future_bookings != state.get("future_bookings"):
        state["profiles"] = profiles
        state["future_bookings"] = future_bookings
        save_client_history(path, state)
    return state
