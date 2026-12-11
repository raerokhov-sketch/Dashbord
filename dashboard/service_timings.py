"""Persistent, normalized service timings for the dashboard."""

from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


SERVICE_SOURCE = "YCLIENTS /book_services/{company_id}/"


class ServiceCatalogRefreshError(Exception):
    """Raised when the service catalog could not be refreshed."""


@dataclass(frozen=True)
class ServiceTiming:
    company_id: str
    staff_id: str
    service_id: str
    duration_minutes: float | None
    source: str
    updated_at: datetime


@dataclass(frozen=True)
class ServiceCatalog:
    company_id: str
    services_by_staff: dict[str, list[dict[str, Any]]]
    timings: dict[tuple[str, str, str], ServiceTiming]
    updated_at: datetime | None
    max_age_hours: float
    error: str | None = None

    def age_hours(self, now: datetime | None = None) -> float | None:
        if self.updated_at is None:
            return None
        current = _utc_datetime(now or datetime.now(timezone.utc))
        return max(0.0, (current - self.updated_at).total_seconds() / 3600)

    def is_fresh(self, now: datetime | None = None) -> bool:
        age = self.age_hours(now)
        return age is not None and age <= self.max_age_hours

    def timing_for(
        self,
        company_id: Any,
        staff_id: Any,
        service_id: Any,
    ) -> ServiceTiming | None:
        company_key = normalize_identifier(company_id)
        staff_key = normalize_identifier(staff_id)
        service_key = normalize_identifier(service_id)
        if company_key is None or staff_key is None or service_key is None:
            return None
        return self.timings.get((company_key, staff_key, service_key))


def normalize_identifier(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return str(int(value))
    normalized = str(value).strip()
    return normalized or None


def seconds_to_minutes(value: Any) -> float | None:
    """Convert a YCLIENTS seance_length value from seconds exactly once."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    minutes = round(seconds / 60, 1)
    return minutes if minutes > 0 else None


def max_age_hours_from_env(value: str | None) -> float:
    raw_value = "24" if value is None or not value.strip() else value.strip()
    try:
        hours = float(raw_value)
    except ValueError as exc:
        raise ValueError("YCLIENTS_TIMINGS_MAX_AGE_HOURS должен быть числом.") from exc
    if not math.isfinite(hours) or hours <= 0:
        raise ValueError("YCLIENTS_TIMINGS_MAX_AGE_HOURS должен быть больше нуля.")
    return hours


def load_service_catalog(
    *,
    company_id: Any,
    staff_ids: list[Any],
    fetch_services: Callable[[str], list[dict[str, Any]]],
    cache_path: Path,
    max_age_hours: float,
    now: datetime | None = None,
) -> ServiceCatalog:
    normalized_company_id = normalize_identifier(company_id)
    if normalized_company_id is None:
        raise ValueError("company_id обязателен для загрузки таймингов.")
    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise ValueError("max_age_hours должен быть больше нуля.")

    current = _utc_datetime(now or datetime.now(timezone.utc))
    cache_error: str | None = None
    try:
        cached = _read_catalog(cache_path, normalized_company_id, max_age_hours)
    except (OSError, ValueError, TypeError) as exc:
        cached = None
        cache_error = f"Не удалось прочитать сохранённые тайминги: {exc}"

    if cached is not None and cached.is_fresh(current):
        return cached

    normalized_staff_ids = sorted(
        {
            staff_id
            for value in staff_ids
            if (staff_id := normalize_identifier(value)) is not None
        }
    )
    try:
        refreshed = _build_catalog(
            normalized_company_id,
            normalized_staff_ids,
            fetch_services,
            current,
            max_age_hours,
        )
    except ServiceCatalogRefreshError as exc:
        error = str(exc)
        if cache_error:
            error = f"{error} {cache_error}"
        if cached is not None:
            return ServiceCatalog(
                company_id=cached.company_id,
                services_by_staff=cached.services_by_staff,
                timings=cached.timings,
                updated_at=cached.updated_at,
                max_age_hours=max_age_hours,
                error=error,
            )
        return ServiceCatalog(
            company_id=normalized_company_id,
            services_by_staff={},
            timings={},
            updated_at=None,
            max_age_hours=max_age_hours,
            error=error,
        )

    try:
        _write_catalog(cache_path, refreshed)
    except OSError as exc:
        if cached is not None:
            return ServiceCatalog(
                company_id=cached.company_id,
                services_by_staff=cached.services_by_staff,
                timings=cached.timings,
                updated_at=cached.updated_at,
                max_age_hours=max_age_hours,
                error=f"Не удалось сохранить обновлённые тайминги: {exc}",
            )
        return ServiceCatalog(
            company_id=refreshed.company_id,
            services_by_staff=refreshed.services_by_staff,
            timings=refreshed.timings,
            updated_at=refreshed.updated_at,
            max_age_hours=max_age_hours,
            error=f"Тайминги обновлены, но не удалось сохранить кэш: {exc}",
        )
    return refreshed


def _build_catalog(
    company_id: str,
    staff_ids: list[str],
    fetch_services: Callable[[str], list[dict[str, Any]]],
    updated_at: datetime,
    max_age_hours: float,
) -> ServiceCatalog:
    services_by_staff: dict[str, list[dict[str, Any]]] = {}
    timings: dict[tuple[str, str, str], ServiceTiming] = {}

    for staff_id in staff_ids:
        try:
            services = fetch_services(staff_id)
        except ServiceCatalogRefreshError:
            raise
        except (OSError, ValueError) as exc:
            raise ServiceCatalogRefreshError(
                f"Не удалось обновить услуги мастера {staff_id}: {exc}"
            ) from exc

        normalized_services = []
        for service in services:
            if not isinstance(service, dict):
                continue
            service_id = normalize_identifier(service.get("id"))
            if service_id is None:
                continue
            timing = ServiceTiming(
                company_id=company_id,
                staff_id=staff_id,
                service_id=service_id,
                duration_minutes=seconds_to_minutes(service.get("seance_length")),
                source=SERVICE_SOURCE.format(company_id=company_id),
                updated_at=updated_at,
            )
            price_min = _number(service.get("price_min"))
            if price_min is None:
                price_min = _number(service.get("price"))
            entry = {
                "company_id": timing.company_id,
                "staff_id": timing.staff_id,
                "service_id": timing.service_id,
                "id": timing.service_id,
                "title": str(service.get("title") or service.get("name") or "Услуга"),
                "name": str(service.get("name") or ""),
                "price_min": price_min,
                "price_max": _number(service.get("price_max")),
                "duration_minutes": timing.duration_minutes,
                "source": timing.source,
                "updated_at": timing.updated_at.isoformat(),
            }
            normalized_services.append(entry)
            timings[(company_id, staff_id, service_id)] = timing
        services_by_staff[staff_id] = normalized_services

    return ServiceCatalog(
        company_id=company_id,
        services_by_staff=services_by_staff,
        timings=timings,
        updated_at=updated_at,
        max_age_hours=max_age_hours,
    )


def _read_catalog(
    cache_path: Path,
    company_id: str,
    max_age_hours: float,
) -> ServiceCatalog | None:
    if not cache_path.exists():
        return None
    with cache_path.open(encoding="utf-8") as cache_file:
        payload = json.load(cache_file)
    if not isinstance(payload, dict):
        raise ValueError("корень кэша должен быть объектом JSON")
    if normalize_identifier(payload.get("company_id")) != company_id:
        return None
    updated_at = _parse_datetime(payload.get("updated_at"))
    raw_services = payload.get("services_by_staff")
    if updated_at is None or not isinstance(raw_services, dict):
        raise ValueError("неверная структура сохранённых таймингов")

    services_by_staff: dict[str, list[dict[str, Any]]] = {}
    timings: dict[tuple[str, str, str], ServiceTiming] = {}
    for raw_staff_id, raw_entries in raw_services.items():
        staff_id = normalize_identifier(raw_staff_id)
        if staff_id is None or not isinstance(raw_entries, list):
            raise ValueError("неверный ID мастера или список услуг в кэше")
        entries = []
        for raw_entry in raw_entries:
            if not isinstance(raw_entry, dict):
                raise ValueError("неверная запись услуги в кэше")
            service_id = normalize_identifier(raw_entry.get("service_id"))
            if service_id is None:
                raise ValueError("у услуги в кэше отсутствует ID")
            duration = raw_entry.get("duration_minutes")
            if duration is not None and (
                isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(duration)
                or duration <= 0
            ):
                raise ValueError(f"неверная длительность услуги {service_id} в кэше")
            source = raw_entry.get("source")
            entry_updated_at = _parse_datetime(raw_entry.get("updated_at"))
            if not isinstance(source, str) or entry_updated_at is None:
                raise ValueError(f"неверный источник или дата услуги {service_id} в кэше")
            timing = ServiceTiming(
                company_id=company_id,
                staff_id=staff_id,
                service_id=service_id,
                duration_minutes=float(duration) if duration is not None else None,
                source=source,
                updated_at=entry_updated_at,
            )
            entry = {
                "company_id": company_id,
                "staff_id": staff_id,
                "service_id": service_id,
                "id": service_id,
                "title": str(raw_entry.get("title") or "Услуга"),
                "name": str(raw_entry.get("name") or ""),
                "price_min": _number(raw_entry.get("price_min")),
                "price_max": _number(raw_entry.get("price_max")),
                "duration_minutes": timing.duration_minutes,
                "source": source,
                "updated_at": entry_updated_at.isoformat(),
            }
            entries.append(entry)
            timings[(company_id, staff_id, service_id)] = timing
        services_by_staff[staff_id] = entries

    return ServiceCatalog(
        company_id=company_id,
        services_by_staff=services_by_staff,
        timings=timings,
        updated_at=updated_at,
        max_age_hours=max_age_hours,
    )


def _write_catalog(cache_path: Path, catalog: ServiceCatalog) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "company_id": catalog.company_id,
        "updated_at": catalog.updated_at.isoformat() if catalog.updated_at else None,
        "services_by_staff": catalog.services_by_staff,
    }
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=cache_path.parent,
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(payload, temporary_file, ensure_ascii=False, allow_nan=False)
        os.replace(temporary_path, cache_path)
    except OSError:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise


def _number(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _utc_datetime(datetime.fromisoformat(value))
    except ValueError:
        return None


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
