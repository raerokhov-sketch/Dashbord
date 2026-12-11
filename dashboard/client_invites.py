"""Invitation timing estimates and durable manual contact history.

DEPRECATED: правила «кого позвать» читают `dashboard/contact_store.py`
(таблица `contact_events`); этот JSON остаётся журналом интерфейса и не
удаляется до отдельного подтверждения.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dashboard.client_history import (
    ACTIVE_FUTURE_ATTENDANCE,
    VISITED_ATTENDANCE,
    _is_cancelled,
    _not_after_now,
    _record_datetime,
)
from dashboard.service_timings import normalize_identifier


DEFAULT_INVITE_SETTINGS = {
    "lead_days": 5,
    "exclude_active_booking_days": 14,
    "repeat_contact_days": 30,
}
CONTACT_EVENT_TYPES = {
    "contact_prohibited",
    "refused",
    "contact_allowed",
    "invitation",
    "task_started",
    "task_completed",
    "task_cancelled",
}


class ClientInvitesError(Exception):
    """Raised when invitation timing or contact history data is invalid."""


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "settings": dict(DEFAULT_INVITE_SETTINGS),
        "contact_history": [],
        "results": [],
        "updated_at": None,
    }


def load_client_invites(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _default_state()
    try:
        with path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise ClientInvitesError(f"Не удалось прочитать список приглашений: {exc}") from exc
    if not isinstance(state, dict):
        raise ClientInvitesError("Файл приглашений имеет неверный формат.")
    for key in ("contact_history", "results"):
        if not isinstance(state.get(key, []), list):
            raise ClientInvitesError(f"Список {key} имеет неверный формат.")
    settings = state.get("settings", {})
    if not isinstance(settings, dict):
        raise ClientInvitesError("Настройки приглашений имеют неверный формат.")
    merged_settings = {**DEFAULT_INVITE_SETTINGS, **settings}
    for key in ("lead_days", "exclude_active_booking_days", "repeat_contact_days"):
        try:
            merged_settings[key] = int(merged_settings[key])
        except (TypeError, ValueError) as exc:
            raise ClientInvitesError("Сроки приглашений должны быть целыми числами.") from exc
        if merged_settings[key] < 0 or merged_settings[key] > 3650:
            raise ClientInvitesError("Сроки приглашений должны быть от 0 до 3650 дней.")
    state["settings"] = merged_settings
    state.setdefault("schema_version", 1)
    state.setdefault("updated_at", None)
    state.setdefault("contact_history", [])
    state.setdefault("results", [])
    return state


def save_client_invites(path: Path, state: dict[str, Any]) -> None:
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
        raise ClientInvitesError(f"Не удалось сохранить список приглашений: {exc}") from exc


def save_invite_settings(
    path: Path,
    *,
    lead_days: int,
    exclude_active_booking_days: int,
    repeat_contact_days: int,
) -> dict[str, Any]:
    settings = {
        "lead_days": lead_days,
        "exclude_active_booking_days": exclude_active_booking_days,
        "repeat_contact_days": repeat_contact_days,
    }
    if any(value < 0 or value > 3650 for value in settings.values()):
        raise ValueError("Настройки приглашений должны быть от 0 до 3650 дней.")
    state = load_client_invites(path)
    state["settings"] = settings
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_client_invites(path, state)
    return state


def record_contact_event(
    path: Path,
    *,
    company_id: str,
    client_id: str,
    event_type: str,
    service_group: str | None = None,
    outcome: str = "",
    note: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    company = normalize_identifier(company_id)
    client = normalize_identifier(client_id)
    if company is None or client is None:
        raise ValueError("Для записи контакта нужны филиал и ID клиента.")
    if event_type not in CONTACT_EVENT_TYPES:
        raise ValueError("Неизвестный тип события контакта.")
    group = str(service_group or "").strip() or None
    if event_type in {"invitation", "task_started", "task_completed", "task_cancelled"} and not group:
        raise ValueError("Для приглашения или задачи укажите группу услуг.")
    state = load_client_invites(path)
    event = {
        "event_id": uuid.uuid4().hex,
        "company_id": company,
        "client_id": client,
        "service_group": group,
        "event_type": event_type,
        "outcome": str(outcome or "").strip(),
        "note": str(note or "").strip(),
        "created_at": (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
    }
    state["contact_history"].append(event)
    state["updated_at"] = event["created_at"]
    save_client_invites(path, state)
    return state


def _local_datetime(value: datetime, timezone_name: str) -> datetime:
    zone = ZoneInfo(timezone_name)
    if value.tzinfo is None:
        return value.replace(tzinfo=zone)
    return value.astimezone(zone)


def _eligible_event(event: dict[str, Any], key: tuple[str, str, str]) -> bool:
    return (
        normalize_identifier(event.get("company_id")) == key[0]
        and normalize_identifier(event.get("client_id")) == key[1]
        and (
            not event.get("service_group")
            or str(event.get("service_group")).strip() == key[2]
        )
    )


def _contact_blocked(
    events: list[dict[str, Any]],
    key: tuple[str, str, str],
) -> tuple[bool, str]:
    relevant = [
        event
        for event in events
        if event.get("event_type") in {"contact_prohibited", "refused", "contact_allowed"}
        and _eligible_event(event, key)
    ]
    latest = max(relevant, key=lambda event: event.get("created_at", ""), default=None)
    if latest is None:
        return False, ""
    if latest["event_type"] == "contact_prohibited":
        return True, "контакт запрещён вручную"
    if latest["event_type"] == "refused":
        return True, "клиент отказался от контакта"
    return False, ""


def _unfinished_task(
    events: list[dict[str, Any]],
    key: tuple[str, str, str],
) -> bool:
    scoped = [
        event
        for event in events
        if event.get("event_type") in {"task_started", "task_completed", "task_cancelled"}
        and _eligible_event(event, key)
    ]
    scoped.sort(key=lambda event: event.get("created_at", ""))
    pending_count = 0
    for event in scoped:
        if event["event_type"] == "task_started":
            pending_count += 1
        elif pending_count:
            pending_count -= 1
    return pending_count > 0


def _recent_invitation(
    events: list[dict[str, Any]],
    key: tuple[str, str, str],
    now: datetime,
    cooldown_days: int,
) -> bool:
    cutoff = now - timedelta(days=cooldown_days)
    for event in events:
        if event.get("event_type") != "invitation" or not _eligible_event(event, key):
            continue
        try:
            created = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            raise ClientInvitesError("В истории контактов найдена неверная дата приглашения.")
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created >= cutoff:
            return True
    return False


def build_invitation_candidates(
    records: list[dict[str, Any]],
    coverage_by_company: dict[str, dict[str, Any]],
    timezone_by_company: dict[str, str],
    settings: dict[str, Any],
    contact_history: list[dict[str, Any]],
    master_preferences: list[dict[str, Any]] | None = None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    try:
        lead_days = int(settings["lead_days"])
        exclude_days = int(settings["exclude_active_booking_days"])
        repeat_days = int(settings["repeat_contact_days"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ClientInvitesError("Не заданы корректные настройки приглашений.") from exc
    if any(value < 0 or value > 3650 for value in (lead_days, exclude_days, repeat_days)):
        raise ClientInvitesError("Настройки приглашений должны быть от 0 до 3650 дней.")

    by_client_group: dict[tuple[str, str, str], dict[str, Any]] = {}
    active_bookings: dict[tuple[str, str], set[date]] = defaultdict(set)
    for record in records:
        company = normalize_identifier(record.get("company_id"))
        client = normalize_identifier(record.get("client_id"))
        if company is None or client is None:
            continue
        timezone_name = timezone_by_company.get(company)
        visit_time = _record_datetime(record)
        if visit_time is None:
            continue
        if timezone_name:
            try:
                local_now = _local_datetime(now or datetime.now(timezone.utc), timezone_name)
                local_time = _local_datetime(visit_time, timezone_name)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ClientInvitesError(
                    f"Для филиала {company} не настроен корректный часовой пояс."
                ) from exc
        else:
            local_now = None
            local_time = visit_time
        event_record = {
            "attendance": record.get("attendance"),
            "deleted": record.get("deleted"),
            "status": record.get("status"),
        }
        if (
            timezone_name
            and local_time.date() >= local_now.date()
            and record.get("attendance") in ACTIVE_FUTURE_ATTENDANCE
            and not record.get("deleted")
            and not _is_cancelled(event_record)
        ):
            # «Ожидание» (0) тоже занимает клиента: подтверждение делается за
            # 12 часов, но приглашение на это время отправлять нельзя. Визитом
            # такая запись не считается — ниже она отсекается по attendance.
            active_bookings[(company, client)].add(local_time.date())
        if (
            record.get("attendance") != VISITED_ATTENDANCE
            or (
                local_now is not None
                and not _not_after_now(local_time, local_now)
            )
            or record.get("deleted")
            or _is_cancelled(event_record)
        ):
            continue
        record_id = normalize_identifier(record.get("record_id"))
        if record_id is None:
            continue
        services = {
            group
            for service in record.get("services", [])
            if isinstance(service, dict)
            and (group := str(service.get("service_group") or "").strip())
        }
        for service_group in services:
            key = (company, client, service_group)
            visits = by_client_group.setdefault(
                key,
                {
                    "visits": {},
                    "client_name": str(record.get("client_name") or ""),
                },
            )["visits"]
            visits.setdefault(record_id, local_time)

    preferences = {
        (
            normalize_identifier(item.get("company_id")),
            normalize_identifier(item.get("client_id")),
            str(item.get("service_group") or "").strip(),
        ): item
        for item in (master_preferences or [])
    }
    candidates = []
    for key, group_data in by_client_group.items():
        company, client, service_group = key
        timezone_name = timezone_by_company.get(company)
        if not timezone_name:
            candidates.append(
                {
                    "company_id": company,
                    "client_id": client,
                    "client_name": group_data["client_name"],
                    "service_group": service_group,
                    "status": "unknown_timezone",
                    "reason": "часовой пояс филиала не подтверждён",
                    "visit_count": len(group_data["visits"]),
                    "interval_days": None,
                    "last_visit": None,
                    "expected_date": None,
                    "candidate_from": None,
                    "timezone": None,
                    "master_preference": preferences.get(key, {}),
                }
            )
            continue
        try:
            local_now = _local_datetime(now or datetime.now(timezone.utc), timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ClientInvitesError(
                f"Для филиала {company} не настроен корректный часовой пояс."
            ) from exc
        visit_dates = sorted(value.date() for value in group_data["visits"].values())
        visit_count = len(visit_dates)
        intervals = [
            (later - earlier).days
            for earlier, later in zip(visit_dates, visit_dates[1:])
        ]
        if visit_count < 3 or not intervals:
            candidates.append(
                {
                    "company_id": company,
                    "client_id": client,
                    "client_name": group_data["client_name"],
                    "service_group": service_group,
                    "status": "unknown",
                    "reason": "недостаточно трёх состоявшихся визитов для оценки интервала",
                    "visit_count": visit_count,
                    "interval_days": None,
                    "last_visit": visit_dates[-1].isoformat() if visit_dates else None,
                    "expected_date": None,
                    "candidate_from": None,
                    "timezone": timezone_name,
                    "master_preference": preferences.get(key, {}),
                }
            )
            continue

        interval_days = float(median(intervals))
        last_visit = visit_dates[-1]
        expected_date = last_visit + timedelta(days=interval_days)
        candidate_from = expected_date - timedelta(days=lead_days)
        entry: dict[str, Any] = {
            "company_id": company,
            "client_id": client,
            "client_name": group_data["client_name"],
            "service_group": service_group,
            "timing_status": "upcoming" if local_now.date() < candidate_from else (
                "overdue" if local_now.date() > expected_date else "due"
            ),
            "status": "upcoming" if local_now.date() < candidate_from else (
                "overdue" if local_now.date() > expected_date else "due"
            ),
            "reason": "срок рассчитан по медиане интервалов между визитами",
            "visit_count": visit_count,
            "interval_days": interval_days,
            "last_visit": last_visit.isoformat(),
            "expected_date": expected_date.isoformat(),
            "candidate_from": candidate_from.isoformat(),
            "timezone": timezone_name,
            "master_preference": preferences.get(key, {}),
        }
        if not coverage_by_company.get(company, {}).get("complete"):
            entry["status"] = "unknown"
            entry["reason"] = "полнота истории не подтверждена"
        elif local_now.date() < candidate_from:
            entry["status"] = "not_due"
        elif (company, client) in active_bookings and any(
            local_now.date()
            <= booking_date
            <= local_now.date() + timedelta(days=exclude_days)
            for booking_date in active_bookings[(company, client)]
        ):
            entry["status"] = "excluded_active_booking"
            entry["reason"] = (
                f"есть активная запись сегодня или в следующие {exclude_days} дней"
            )
        elif _contact_blocked(contact_history, key)[0]:
            entry["status"] = "excluded_contact"
            entry["reason"] = _contact_blocked(contact_history, key)[1]
        elif _unfinished_task(contact_history, key):
            entry["status"] = "excluded_pending_task"
            entry["reason"] = "есть незавершённая задача контакта"
        elif _recent_invitation(contact_history, key, local_now, repeat_days):
            entry["status"] = "excluded_recent_contact"
            entry["reason"] = f"после последнего приглашения не прошло {repeat_days} дней"
        candidates.append(entry)

    return sorted(
        candidates,
        key=lambda item: (
            item["status"] not in {"due", "overdue"},
            item.get("expected_date") or "9999-12-31",
            item["company_id"],
            item["client_id"],
            item["service_group"],
        ),
    )


def save_invitation_results(path: Path, results: list[dict[str, Any]]) -> dict[str, Any]:
    state = load_client_invites(path)
    state["results"] = results
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    save_client_invites(path, state)
    return state
