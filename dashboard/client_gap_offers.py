"""Conservative matching of confirmed service slots to due client profiles."""

from __future__ import annotations

import json
import os
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dashboard.analytics import ServiceSlot, TimeInterval
from dashboard.client_history import (
    ACTIVE_FUTURE_ATTENDANCE,
    VISITED_ATTENDANCE,
    _is_cancelled,
    _record_datetime,
)
from dashboard.service_timings import normalize_identifier


class ClientGapOffersError(Exception):
    """Raised when persisted needs or offer inputs are invalid."""


def _default_state() -> dict[str, Any]:
    return {"schema_version": 1, "confirmed_needs": [], "updated_at": None}


def load_client_gap_offers(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _default_state()
    try:
        with path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise ClientGapOffersError(
            f"Не удалось прочитать подтверждённые потребности: {exc}"
        ) from exc
    if not isinstance(state, dict) or not isinstance(
        state.get("confirmed_needs", []), list
    ):
        raise ClientGapOffersError("Файл подтверждённых потребностей имеет неверный формат.")
    normalized = []
    for item in state.get("confirmed_needs", []):
        if not isinstance(item, dict):
            raise ClientGapOffersError("Запись подтверждённой потребности имеет неверный формат.")
        company = normalize_identifier(item.get("company_id"))
        client = normalize_identifier(item.get("client_id"))
        service = normalize_identifier(item.get("service_id"))
        if not company or not client or not service:
            raise ClientGapOffersError("В подтверждённой потребности отсутствуют ID.")
        normalized.append(
            {
                "company_id": company,
                "client_id": client,
                "service_id": service,
                "confirmed_at": str(item.get("confirmed_at") or ""),
                "note": str(item.get("note") or ""),
            }
        )
    state["confirmed_needs"] = normalized
    state.setdefault("schema_version", 1)
    state.setdefault("updated_at", None)
    return state


def save_confirmed_need(
    path: Path,
    *,
    company_id: str,
    client_id: str,
    service_id: str,
    note: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    company = normalize_identifier(company_id)
    client = normalize_identifier(client_id)
    service = normalize_identifier(service_id)
    if not company or not client or not service:
        raise ValueError("Для подтверждённой потребности нужны ID филиала, клиента и услуги.")

    state = load_client_gap_offers(path)
    state["confirmed_needs"] = [
        item
        for item in state["confirmed_needs"]
        if not (
            item["company_id"] == company
            and item["client_id"] == client
            and item["service_id"] == service
        )
    ]
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    state["confirmed_needs"].append(
        {
            "company_id": company,
            "client_id": client,
            "service_id": service,
            "confirmed_at": timestamp,
            "note": str(note or "").strip(),
        }
    )
    state["updated_at"] = timestamp
    _save_state(path, state)
    return state


def remove_confirmed_need(
    path: Path,
    *,
    company_id: str,
    client_id: str,
    service_id: str,
) -> dict[str, Any]:
    company = normalize_identifier(company_id)
    client = normalize_identifier(client_id)
    service = normalize_identifier(service_id)
    if not company or not client or not service:
        raise ValueError("Для удаления потребности нужны ID филиала, клиента и услуги.")
    state = load_client_gap_offers(path)
    state["confirmed_needs"] = [
        item
        for item in state["confirmed_needs"]
        if not (
            item["company_id"] == company
            and item["client_id"] == client
            and item["service_id"] == service
        )
    ]
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    _save_state(path, state)
    return state


def _save_state(path: Path, state: dict[str, Any]) -> None:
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
        raise ClientGapOffersError(
            f"Не удалось сохранить подтверждённые потребности: {exc}"
        ) from exc


def _branch_time(value: datetime, timezone_name: str) -> datetime:
    try:
        zone = ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ClientGapOffersError(
            f"Не настроен часовой пояс филиала: {timezone_name}."
        ) from exc
    if value.tzinfo is None:
        return value.replace(tzinfo=zone)
    return value.astimezone(zone)


def _valid_visit(record: dict[str, Any], now: datetime, timezone_name: str) -> bool:
    if (
        record.get("attendance") != VISITED_ATTENDANCE
        or record.get("deleted")
        or _is_cancelled(record)
    ):
        return False
    starts_at = _record_datetime(record)
    return starts_at is not None and _branch_time(starts_at, timezone_name) <= now


def _valid_future_booking(
    record: dict[str, Any],
    now: datetime,
    timezone_name: str,
) -> bool:
    if (
        record.get("attendance") not in ACTIVE_FUTURE_ATTENDANCE
        or record.get("deleted")
        or _is_cancelled(record)
    ):
        return False
    starts_at = _record_datetime(record)
    return starts_at is not None and _branch_time(starts_at, timezone_name) > now


def _preference_allows(
    preference: dict[str, Any] | None,
    staff_id: str,
) -> tuple[bool, str]:
    if not preference:
        return False, "предпочтение мастера unknown"
    status = preference.get("status")
    denied = {
        normalized
        for item in preference.get("denied_master_ids", [])
        if (normalized := normalize_identifier(item)) is not None
    }
    if staff_id in denied:
        return False, "мастер запрещён вручную"
    if status == "any_master":
        return True, "вручную разрешён любой мастер"
    allowed = {
        normalized
        for item in preference.get("candidate_master_ids", [])
        if (normalized := normalize_identifier(item)) is not None
    }
    if status in {"manual_preferred", "bound", "visited_masters"} and staff_id in allowed:
        return True, str(preference.get("reason") or status)
    return False, "предпочтение клиента не разрешает этого мастера"


def build_client_gap_tasks(
    *,
    records: list[dict[str, Any]],
    invitation_candidates: list[dict[str, Any]],
    master_preferences: list[dict[str, Any]],
    service_rules: dict[str, dict[str, Any]],
    services_by_staff: dict[str, list[dict[str, Any]]],
    free_intervals: dict[str, list[TimeInterval]] | None,
    service_slots: list[ServiceSlot],
    coverage_by_company: dict[str, dict[str, Any]],
    timezone_by_company: dict[str, str],
    confirmed_needs: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
    history_updated_at: str | None = None,
    schedule_updated_at: str | None = None,
) -> list[dict[str, Any]]:
    """Match only due clients and explicitly confirmed, bookable service slots."""
    if free_intervals is None:
        return []
    current_time = now or datetime.now(timezone.utc)
    preferences = {
        (
            normalize_identifier(item.get("company_id")),
            normalize_identifier(item.get("client_id")),
            str(item.get("service_group") or "").strip(),
        ): item
        for item in master_preferences
    }
    due_candidates = {
        (
            normalize_identifier(item.get("company_id")),
            normalize_identifier(item.get("client_id")),
            str(item.get("service_group") or "").strip(),
        ): item
        for item in invitation_candidates
        if item.get("status") in {"due", "overdue"}
    }
    visit_service_ids: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    active_bookings: set[tuple[str, str]] = set()
    for record in records:
        company = normalize_identifier(record.get("company_id"))
        client = normalize_identifier(record.get("client_id"))
        timezone_name = timezone_by_company.get(company or "")
        if not company or not client or not timezone_name:
            continue
        local_now = _branch_time(current_time, timezone_name)
        if _valid_future_booking(record, local_now, timezone_name):
            active_bookings.add((company, client))
        if not _valid_visit(record, local_now, timezone_name):
            continue
        groups = {
            str(service.get("service_group") or "").strip()
            for service in record.get("services", [])
            if isinstance(service, dict)
        }
        for service in record.get("services", []):
            if not isinstance(service, dict):
                continue
            service_id = normalize_identifier(service.get("service_id"))
            group = str(service.get("service_group") or "").strip()
            if service_id and group in groups:
                visit_service_ids[(company, client, group)].add(service_id)

    need_service_ids = {
        (
            normalize_identifier(item.get("company_id")),
            normalize_identifier(item.get("client_id")),
        ): set()
        for item in (confirmed_needs or [])
    }
    for item in confirmed_needs or []:
        key = (
            normalize_identifier(item.get("company_id")),
            normalize_identifier(item.get("client_id")),
        )
        service_id = normalize_identifier(item.get("service_id"))
        if key[0] and key[1] and service_id:
            need_service_ids.setdefault(key, set()).add(service_id)

    service_ids_by_staff = {
        normalize_identifier(staff_id) or "": {
            service_id
            for service in services
            if (service_id := normalize_identifier(
                service.get("service_id", service.get("id"))
            ))
        }
        for staff_id, services in services_by_staff.items()
    }
    options_by_client: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    for slot in service_slots:
        company = normalize_identifier(slot.company_id)
        staff_id = normalize_identifier(slot.staff_id)
        service_id = normalize_identifier(slot.service_id)
        if not company or not staff_id or not service_id:
            continue
        rule = service_rules.get(service_id, {})
        group = str(rule.get("service_group") or "").strip()
        if not group or rule.get("allow_gap_offer") is not True:
            continue
        if service_id not in service_ids_by_staff.get(staff_id, set()):
            continue
        duration = slot.duration_minutes
        if duration is None or duration <= 0:
            continue
        if (
            slot.start_is_allowed is not True
            or slot.service_available is not True
            or slot.resource_constraints_satisfied is not True
            or slot.buffer_before_minutes is None
            or slot.buffer_after_minutes is None
            or slot.buffer_before_minutes < 0
            or slot.buffer_after_minutes < 0
        ):
            continue
        timezone_name = timezone_by_company.get(company)
        coverage = coverage_by_company.get(company, {})
        if (
            not timezone_name
            or coverage.get("complete") is not True
            or not coverage.get("end_date")
        ):
            continue
        try:
            slot_local = _branch_time(slot.starts_at, timezone_name)
            coverage_end = datetime.fromisoformat(str(coverage["end_date"])).date()
        except ValueError as exc:
            raise ClientGapOffersError(
                f"Некорректный диапазон истории филиала {company}."
            ) from exc
        if coverage_end < slot_local.date():
            continue
        slot_end = slot_local + timedelta(
            minutes=duration + slot.buffer_after_minutes
        )
        slot_start = slot_local - timedelta(minutes=slot.buffer_before_minutes)
        if not any(
            free_start <= slot_start and slot_end <= free_end
            for free_start, free_end in free_intervals.get(staff_id, [])
        ):
            continue

        for key, candidate in due_candidates.items():
            candidate_company, client, candidate_group = key
            if (
                candidate_company != company
                or not client
                or candidate_group != group
                or (company, client) in active_bookings
            ):
                continue
            if service_id not in visit_service_ids.get((company, client, group), set()) and (
                service_id not in need_service_ids.get((company, client), set())
            ):
                continue
            preference = preferences.get(key)
            allowed, master_basis = _preference_allows(preference, staff_id)
            if not allowed:
                continue
            options_by_client[(company, client)].append(
                {
                    "service_id": service_id,
                    "service": slot.service_name,
                    "master_id": staff_id,
                    "master": slot.staff_name,
                    "time": slot_local.isoformat(),
                    "duration_minutes": duration,
                    "why_invite": str(candidate.get("reason") or ""),
                    "master_basis": master_basis,
                    "timing_status": str(candidate.get("timing_status") or candidate["status"]),
                    "expected_date": candidate.get("expected_date"),
                }
            )

    tasks = []
    for (company, client), options in options_by_client.items():
        unique_options = {
            (
                item["service_id"],
                item["master_id"],
                item["time"],
            ): item
            for item in options
        }
        ranked_options = sorted(
            unique_options.values(),
            key=lambda item: (
                item["timing_status"] != "overdue",
                item.get("expected_date") or "9999-12-31",
                item["time"],
                item["service_id"],
                item["master_id"],
            ),
        )[:3]
        client_name = next(
            (
                str(record.get("client_name") or "")
                for record in records
                if normalize_identifier(record.get("company_id")) == company
                and normalize_identifier(record.get("client_id")) == client
            ),
            "",
        )
        tasks.append(
            {
                "company_id": company,
                "client_id": client,
                "client_name": client_name,
                "options": ranked_options,
                "history_updated_at": history_updated_at,
                "schedule_updated_at": schedule_updated_at,
            }
        )
    return sorted(
        tasks,
        key=lambda task: (
            not any(
                option["timing_status"] == "overdue"
                for option in task["options"]
            ),
            task["options"][0].get("expected_date") or "9999-12-31",
            task["company_id"],
            task["client_id"],
        ),
    )
