"""Read-only data access for the rolling YCLIENTS dashboard."""

from __future__ import annotations

import sys
import time
import os
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import export_yclients as yclients  # noqa: E402
from dashboard.analytics import normalize_appointments, normalize_service_slots  # noqa: E402
from dashboard.recommendation_services import RecommendationCatalogError  # noqa: E402
from dashboard.service_timings import (  # noqa: E402
    ServiceCatalog,
    ServiceCatalogRefreshError,
    load_service_catalog,
    max_age_hours_from_env,
    normalize_identifier,
)


# Размер страницы записей истории визитов. Отдельная константа, а не
# `export_yclients.PAGE_SIZE`: тот размер задаёт загрузку сотрудников, и
# менять его ради истории нельзя.
VISIT_HISTORY_PAGE_SIZE = 1000

# Жёсткий верхний предел `count`. YCLIENTS при `count > 1000` не возвращает
# ошибку, а молча отдаёт 100 записей, поэтому без явного предела выигрыш от
# крупных страниц исчезает без единого сообщения.
MAX_VISIT_HISTORY_PAGE_SIZE = 1000


def _records_page_size() -> int:
    """Размер страницы записей истории визитов в допустимых границах."""
    try:
        requested = int(VISIT_HISTORY_PAGE_SIZE)
    except (TypeError, ValueError):
        requested = MAX_VISIT_HISTORY_PAGE_SIZE
    return max(1, min(requested, MAX_VISIT_HISTORY_PAGE_SIZE))


def _payload_list(payload: Any) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def _fetch_records(
    session: Any,
    day: date,
    company_id: int | str = yclients.COMPANY_ID,
) -> list[dict[str, Any]]:
    return _fetch_records_range(session, day, day, company_id)


def _iter_records_range_pages(
    session: Any,
    start_date: date,
    end_date: date,
    company_id: int | str = yclients.COMPANY_ID,
) -> Iterator[list[dict[str, Any]]]:
    """Страницы записей филиала с прежней строгой проверкой пагинации.

    Отдаёт результат постранично, чтобы вызывающий код мог сохранять каждую
    страницу отдельно и не терять уже полученные данные при обрыве.
    """
    if start_date > end_date:
        raise ValueError("Начало периода не может быть позже его окончания.")

    path = f"/records/{company_id}"
    params: dict[str, Any] = {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "page": 1,
        "count": _records_page_size(),
    }
    period = (
        start_date.isoformat()
        if start_date == end_date
        else f"{start_date.isoformat()}—{end_date.isoformat()}"
    )
    payload = yclients.api_get(session, path, params=params)
    records = _payload_list(payload)
    meta = payload.get("meta") if isinstance(payload, dict) else None
    if meta is not None and not isinstance(meta, dict):
        raise yclients.YClientsError("API вернул некорректные метаданные записей.")
    total = meta.get("total_count") if isinstance(meta, dict) else None
    try:
        total_count = int(total) if total is not None else None
    except (TypeError, ValueError) as exc:
        raise yclients.YClientsError("API вернул некорректное число записей.") from exc
    if total_count is not None and total_count < 0:
        raise yclients.YClientsError("API вернул отрицательное число записей.")

    seen_ids: set[str] = set()

    def register(page_records: list[dict[str, Any]], page_number: int) -> None:
        for record in page_records:
            record_id = record.get("id", record.get("record_id"))
            if record_id is None:
                continue
            normalized_id = str(record_id)
            if normalized_id in seen_ids:
                position = "Первая страница" if page_number == 1 else "Пагинация"
                raise yclients.YClientsError(
                    f"{position} записей за {period} содержит повторный ID."
                )
            seen_ids.add(normalized_id)

    register(records, 1)
    if records:
        yield records

    page_fingerprints = {
        hashlib.sha256(
            json.dumps(records, sort_keys=True, default=str).encode("utf-8")
        ).digest()
    }
    received = len(records)
    page = 2
    last_chunk = records
    while (
        received < total_count
        if total_count is not None
        else bool(last_chunk)
    ):
        time.sleep(yclients.REQUEST_PAUSE_SEC)
        params["page"] = page
        next_payload = yclients.api_get(session, path, params=params)
        chunk = _payload_list(next_payload)
        if not chunk:
            if total_count is not None and received < total_count:
                raise yclients.YClientsError(
                    f"Неполная выгрузка записей за {period}: "
                    f"получено {received} из {total_count}."
                )
            break
        fingerprint = hashlib.sha256(
            json.dumps(chunk, sort_keys=True, default=str).encode("utf-8")
        ).digest()
        if fingerprint in page_fingerprints:
            raise yclients.YClientsError(
                f"Пагинация записей за {period} повторила страницу {page}."
            )
        page_fingerprints.add(fingerprint)
        register(chunk, page)
        received += len(chunk)
        if total_count is not None and received > total_count:
            raise yclients.YClientsError(
                f"Пагинация записей за {period} превысила заявленное число {total_count}."
            )
        yield chunk
        last_chunk = chunk
        page += 1
    if total_count is not None and received != total_count:
        raise yclients.YClientsError(
            f"Неполная выгрузка записей за {period}: "
            f"получено {received} из {total_count}."
        )


def _fetch_records_range(
    session: Any,
    start_date: date,
    end_date: date,
    company_id: int | str = yclients.COMPANY_ID,
) -> list[dict[str, Any]]:
    """Все записи филиала за период (все страницы, строгая пагинация)."""
    records: list[dict[str, Any]] = []
    for page_records in _iter_records_range_pages(
        session, start_date, end_date, company_id
    ):
        records.extend(page_records)
    return records


def create_history_records_fetcher() -> Callable[[str, date, date], list[dict[str, Any]]]:
    """Create an authenticated fetch function for client-history date ranges."""
    config = yclients.load_config()
    session = yclients.build_session(config["partner_token"], config["user_token"])
    del config

    def fetch_records(
        company_id: str,
        start_date: date,
        end_date: date,
    ) -> list[dict[str, Any]]:
        return _fetch_records_range(session, start_date, end_date, company_id)

    return fetch_records


@dataclass(frozen=True)
class VisitHistoryBranches:
    """Доступные филиалы и постраничная загрузка их записей."""

    branches: tuple[dict[str, str], ...]
    iter_pages: Callable[
        [str, date, date], Iterator[list[dict[str, Any]]]
    ]
    fetch_staff: Callable[[str], list[dict[str, Any]]]


def create_visit_history_branches() -> VisitHistoryBranches:
    """Все филиалы текущего `user_token` и постраничная загрузка их записей.

    Список филиалов — `GET /companies?my=1` (тот же `user_token`). Записи
    запрашиваются существующим `/records/{company_id}` постранично, чтобы
    каждая страница сохранялась сразу. Второго API-клиента нет.
    """
    config = yclients.load_config()
    session = yclients.build_session(config["partner_token"], config["user_token"])
    del config
    companies = yclients.fetch_my_companies(session)
    branches = tuple(
        {
            "company_id": normalize_identifier(item.get("id")) or "",
            "company_title": str(
                item.get("public_title")
                or item.get("title")
                or item.get("name")
                or ""
            ).strip(),
        }
        for item in companies
    )

    def iter_pages(
        company_id: str,
        start_date: date,
        end_date: date,
    ) -> Iterator[list[dict[str, Any]]]:
        return _iter_records_range_pages(
            session, start_date, end_date, company_id
        )

    def fetch_staff(company_id: str) -> list[dict[str, Any]]:
        return yclients.fetch_all_staff(session, company_id)

    return VisitHistoryBranches(
        branches=branches,
        iter_pages=iter_pages,
        fetch_staff=fetch_staff,
    )


def fetch_company_timezones(company_ids: list[str]) -> dict[str, str]:
    """Fetch and validate branch IANA time zones from the connected API."""
    config = yclients.load_config()
    session = yclients.build_session(config["partner_token"], config["user_token"])
    del config
    timezones: dict[str, str] = {}
    for company_id in company_ids:
        payload = yclients.api_get(session, f"/company/{company_id}")
        data = payload.get("data") if isinstance(payload, dict) else None
        timezone_name = (
            data.get("timezone_name")
            if isinstance(data, dict)
            else None
        )
        if not isinstance(timezone_name, str) or not timezone_name.strip():
            raise yclients.YClientsError(
                f"Филиал {company_id}: API не вернул часовой пояс."
            )
        try:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

            ZoneInfo(timezone_name)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise yclients.YClientsError(
                f"Филиал {company_id}: API вернул неизвестный часовой пояс."
            ) from exc
        timezones[company_id] = timezone_name
    return timezones


def _fetch_slots(
    session: Any,
    day: date,
    catalog_company_id: str,
    staff_id: str,
    staff_name: str,
    services: list[dict[str, Any]],
    service_ids: tuple[str, ...],
    company_id: str,
) -> list[Any]:
    if not service_ids:
        return []
    time.sleep(yclients.REQUEST_PAUSE_SEC)
    payload = yclients.api_get(
        session,
        f"/book_times/{company_id}/{staff_id}/{day.isoformat()}",
        params={"service_ids[]": list(service_ids)},
    )
    # For a multi-service booking, duration and pricing come from the appointment
    # itself. The first service still supplies display metadata for the slot.
    service = next(
        (
            item for item in services
            if normalize_identifier(item.get("service_id", item.get("id"))) == service_ids[0]
        ),
        {
            "id": service_ids[0],
            "title": "Запись",
            "duration_minutes": None,
        },
    )
    return normalize_service_slots(
        payload,
        slot_date=day,
        company_id=catalog_company_id,
        staff_id=staff_id,
        staff_name=staff_name,
        service=service,
        service_ids=service_ids,
    )


def _service_price(service: dict[str, Any]) -> float | None:
    for key in ("price_min", "price"):
        value = service.get(key)
        if value is None or value == "":
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def fetch_recommendation_services(company_id: str) -> list[dict[str, Any]]:
    """Fetch the complete service list through the existing YCLIENTS integration."""
    try:
        config = yclients.load_config()
        session = yclients.build_session(config["partner_token"], config["user_token"])
        del config
        staff = yclients.fetch_all_staff(session, company_id, strict=True)
        entries = []
        for staff_member in staff:
            staff_id = normalize_identifier(staff_member.get("id"))
            if staff_id is None:
                raise RecommendationCatalogError(
                    f"В филиале {company_id} у сотрудника отсутствует ID."
                )
            service_data = yclients.fetch_staff_services(
                session,
                staff_id,
                company_id=company_id,
            )
            category_map = yclients.build_category_map(service_data)
            services = service_data.get("services")
            if not isinstance(services, list):
                raise RecommendationCatalogError(
                    f"Филиал {company_id}, мастер {staff_id}: "
                    "API не вернул полный список услуг."
                )
            for service in services:
                if not isinstance(service, dict):
                    raise RecommendationCatalogError(
                        f"Филиал {company_id}, мастер {staff_id}: "
                        "API вернул некорректную услугу."
                    )
                service_id = normalize_identifier(service.get("id"))
                if service_id is None:
                    raise RecommendationCatalogError(
                        f"Филиал {company_id}, мастер {staff_id}: "
                        "у услуги отсутствует ID."
                    )
                category_id = service.get("category_id")
                category = category_map.get(category_id)
                if not category:
                    raw_category = service.get("category")
                    if isinstance(raw_category, dict):
                        category = raw_category.get("title") or raw_category.get("name")
                    else:
                        category = raw_category or service.get("category_title") or ""
                entries.append(
                    {
                        "service_id": service_id,
                        "name": str(service.get("title") or service.get("name") or "Услуга"),
                        "category": str(category or ""),
                    }
                )
        return entries
    except yclients.YClientsError as exc:
        raise RecommendationCatalogError(
            f"Не удалось полностью загрузить услуги филиала {company_id}: {exc}"
        ) from exc


def configured_company_ids() -> list[str]:
    configured = [
        value.strip()
        for value in os.getenv("YCLIENTS_COMPANY_IDS", "").split(",")
        if value.strip()
    ]
    company_ids = configured or [str(yclients.COMPANY_ID)]
    normalized = []
    for value in company_ids:
        company_id = normalize_identifier(value)
        if company_id is None:
            raise ValueError("YCLIENTS_COMPANY_IDS содержит пустой ID филиала.")
        if company_id not in normalized:
            normalized.append(company_id)
    return normalized


def load_three_day_report(
    today: date | None = None,
    company_id: str | int = yclients.COMPANY_ID,
) -> list[dict[str, Any]]:
    base_day = today or date.today()
    normalized_company_id = normalize_identifier(company_id)
    if normalized_company_id is None:
        raise ValueError("Не задан корректный ID филиала.")
    days = [base_day + timedelta(days=offset) for offset in range(3)]

    config = yclients.load_config()
    session = yclients.build_session(config["partner_token"], config["user_token"])
    del config

    staff = yclients.fetch_all_staff(session, normalized_company_id)
    staff_by_id = {}
    for item in staff:
        staff_id = normalize_identifier(item.get("id"))
        if staff_id is not None:
            staff_by_id[staff_id] = item
    staff_names = {
        staff_id: str(item.get("name") or "Мастер")
        for staff_id, item in staff_by_id.items()
    }
    max_age_hours = max_age_hours_from_env(
        os.getenv("YCLIENTS_TIMINGS_MAX_AGE_HOURS")
    )

    def fetch_services(staff_id: str) -> list[dict[str, Any]]:
        try:
            service_data = yclients.fetch_staff_services(
                session, staff_id, company_id=normalized_company_id
            )
        except yclients.YClientsError as exc:
            raise ServiceCatalogRefreshError(str(exc)) from exc
        services = service_data.get("services") or []
        return [
            service for service in services
            if isinstance(service, dict)
            and (_service_price(service) or 0) > 0
        ]

    timing_catalog: ServiceCatalog = load_service_catalog(
        company_id=normalized_company_id,
        staff_ids=list(staff_by_id),
        fetch_services=fetch_services,
        cache_path=(
            ROOT
            / "dashboard"
            / ".cache"
            / f"service_timings_{normalized_company_id}.json"
        ),
        max_age_hours=max_age_hours,
    )
    services_by_staff = timing_catalog.services_by_staff

    report: list[dict[str, Any]] = []
    slot_jobs = []
    records_permission_error: str | None = None
    for day in days:
        records_available = True
        records_error = None
        if records_permission_error:
            records_available = False
            records = []
            records_error = records_permission_error
        else:
            try:
                records = _fetch_records(session, day, normalized_company_id)
            except yclients.YClientsError as exc:
                if "HTTP 403" not in str(exc):
                    raise
                records_available = False
                records_error = str(exc)
                records_permission_error = records_error
                records = []

        appointments = normalize_appointments(records, staff_names)
        relevant_appointments = [
            appointment for appointment in appointments
            if appointment.starts_at.date() == day
        ]

        # /book_times provides point samples for these exact booking combinations;
        # it is not a source of shift boundaries or continuous free intervals.
        combinations: dict[str, set[tuple[str, ...]]] = {
            staff_id: {
                tuple(sorted(appointment.service_ids))
                for appointment in relevant_appointments
                if appointment.staff_id == staff_id and appointment.service_ids
            }
            for staff_id in staff_by_id
        }
        for staff_id, service_combinations in combinations.items():
            for service_ids in sorted(service_combinations):
                slot_jobs.append(
                    (
                        day,
                        staff_id,
                        staff_names.get(staff_id, "Мастер"),
                        services_by_staff.get(staff_id, []),
                        service_ids,
                    )
                )

        report.append(
            {
                "date": day,
                "company_id": normalized_company_id,
                "loaded_at": datetime.now(timezone.utc),
                "staff": [
                    {
                        "staff_id": staff_id,
                        "name": staff_names.get(staff_id, "Мастер"),
                        "position": yclients.staff_position_title(staff_by_id[staff_id]),
                    }
                    for staff_id in staff_by_id
                ],
                "appointments": relevant_appointments,
                "slots": [],
                "book_times_points": [],
                "services_by_staff": services_by_staff,
                "timing_catalog": timing_catalog,
                "records_available": records_available,
                "records_error": records_error,
                "records_complete": records_available,
                "shifts_complete": False,
                "work_intervals": None,
                "break_intervals": None,
                "blocked_intervals": None,
                "breaks_complete": False,
                "blocks_complete": False,
                "move_start_slots": [],
                "move_start_availability_complete": False,
                "target_service_slots": [],
                "target_availability_complete": False,
                "buffers_complete": False,
                "resource_constraints_complete": False,
            }
        )

    day_reports = {item["date"]: item for item in report}
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [
            executor.submit(
                _fetch_slots,
                session,
                day,
                timing_catalog.company_id,
                staff_id,
                staff_name,
                services,
                service_ids,
                normalized_company_id,
            )
            for day, staff_id, staff_name, services, service_ids in slot_jobs
        ]
        for job, future in zip(slot_jobs, futures):
            slots = future.result()
            day_reports[job[0]]["slots"].extend(slots)
            day_reports[job[0]]["book_times_points"].extend(slots)

    return report
