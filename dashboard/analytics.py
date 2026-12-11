"""Pure transformations for the YCLIENTS three-day dashboard."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import math
import os
from typing import Any

from dashboard.service_timings import normalize_identifier, seconds_to_minutes


@dataclass(frozen=True)
class Appointment:
    record_id: str
    staff_id: str
    staff_name: str
    starts_at: datetime
    duration_minutes: float | None
    planned_revenue: float
    service_ids: tuple[str, ...]
    service_names: tuple[str, ...]
    status: str = ""
    client_id: str | None = None
    # Количество по каждой позиции услуги: структурное поле `services[].amount`
    # из журнала. `None` означает недостоверное/некорректное значение.
    service_amounts: tuple[int | None, ...] = ()
    # Числовой код посещаемости из журнала (`attendance`) без интерпретации.
    attendance: int | None = None

    @property
    def ends_at(self) -> datetime | None:
        if self.duration_minutes is None:
            return None
        return self.starts_at + timedelta(minutes=self.duration_minutes)


@dataclass(frozen=True)
class ServiceSlot:
    company_id: str
    staff_id: str
    staff_name: str
    service_id: str
    service_name: str
    starts_at: datetime
    duration_minutes: float | None
    price: float
    service_ids: tuple[str, ...]
    start_is_allowed: bool | None = None
    service_available: bool | None = None
    buffer_before_minutes: float | None = None
    buffer_after_minutes: float | None = None
    resource_constraints_satisfied: bool | None = None


def _number(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def reschedule_policy_from_env() -> tuple[int, float]:
    """Read safe, configurable limits for same-day move recommendations."""
    try:
        max_shift_minutes = int(os.getenv("YCLIENTS_RESCHEDULE_MAX_SHIFT_MINUTES", "30"))
        min_notice_hours = float(os.getenv("YCLIENTS_RESCHEDULE_MIN_NOTICE_HOURS", "24"))
    except ValueError as exc:
        raise ValueError(
            "YCLIENTS_RESCHEDULE_MAX_SHIFT_MINUTES and "
            "YCLIENTS_RESCHEDULE_MIN_NOTICE_HOURS must be numeric."
        ) from exc
    if (
        max_shift_minutes < 0
        or not math.isfinite(min_notice_hours)
        or min_notice_hours < 0
    ):
        raise ValueError("Reschedule limits cannot be negative.")
    return max_shift_minutes, min_notice_hours


def _date_time(record: dict[str, Any]) -> datetime | None:
    value = record.get("datetime") or record.get("date_time")
    if value:
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            pass

    day_value = record.get("date")
    time_value = record.get("time") or record.get("start_time")
    if not day_value or not time_value:
        return None
    try:
        parsed_date = date.fromisoformat(str(day_value)[:10])
        parsed_time = time.fromisoformat(str(time_value))
    except ValueError:
        return None
    return datetime.combine(parsed_date, parsed_time)


def _is_cancelled(record: dict[str, Any]) -> bool:
    deleted = record.get("deleted", record.get("is_deleted", False))
    if deleted is True or str(deleted).strip().lower() in {"1", "true", "yes"}:
        return True
    status = str(record.get("status", "")).strip().lower()
    return status in {"cancelled", "canceled", "cancel", "отменена", "отменен", "удалена", "удален"}


def _service_rows(record: dict[str, Any]) -> list[dict[str, Any]]:
    services = record.get("services") or []
    if isinstance(services, dict):
        services = [services]
    return [service for service in services if isinstance(service, dict)] if isinstance(services, list) else []


def _attendance_code(record: dict[str, Any]) -> int | None:
    """Числовой код посещаемости без интерпретации значения."""
    raw = record.get("attendance")
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _service_amount(service: dict[str, Any]) -> int | None:
    """Количество услуги из структурного поля `amount` журнала.

    Возвращает ``None``, если поле отсутствует или значение недостоверно:
    не целое, не положительное или противоречит `cost / cost_per_unit`.
    """
    raw = service.get("amount")
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0 or not number.is_integer():
        return None
    amount = int(number)

    unit_cost = _number(service.get("cost_per_unit"))
    total_cost = _number(service.get("cost"))
    if unit_cost is not None and total_cost is not None and unit_cost > 0:
        if abs(total_cost - unit_cost * amount) > 0.01:
            return None
    return amount


def normalize_appointments(
    records: list[dict[str, Any]],
    staff_names: dict[str, str],
) -> list[Appointment]:
    appointments: list[Appointment] = []
    for record in records:
        if _is_cancelled(record):
            continue

        starts_at = _date_time(record)
        staff = record.get("staff")
        staff_id = record.get("staff_id")
        if staff_id is None and isinstance(staff, dict):
            staff_id = staff.get("id")
        if starts_at is None or staff_id is None:
            continue

        staff_key = normalize_identifier(staff_id)
        if staff_key is None:
            continue
        services = _service_rows(record)
        duration_seconds = _number(record.get("seance_length"))
        if duration_seconds is None:
            service_durations = [
                _number(service.get("seance_length")) for service in services
            ]
            if (
                service_durations
                and all(value is not None and value > 0 for value in service_durations)
            ):
                duration_seconds = sum(
                    value for value in service_durations if value is not None
                )
        duration_value = seconds_to_minutes(duration_seconds)
        duration_minutes = duration_value

        amount = _number(record.get("cost"))
        if amount is None:
            amount = sum(
                next(
                    (
                        value
                        for key in ("cost_to_pay", "cost", "price", "amount")
                        if (value := _number(service.get(key))) is not None
                    ),
                    0.0,
                )
                for service in services
            )

        record_id = record.get("id", record.get("record_id"))
        client = record.get("client")
        client_id = record.get("client_id")
        if client_id is None and isinstance(client, dict):
            client_id = client.get("id")
        # Идентификаторы услуг исторически сортируются. Количество переносим
        # парами с тем же ключом, чтобы позиции оставались согласованными.
        service_entries = sorted(
            (
                (service_id, _service_amount(service))
                for service in services
                if (
                    service_id := normalize_identifier(service.get("id"))
                )
                is not None
            ),
            key=lambda entry: entry[0],
        )
        appointments.append(
            Appointment(
                record_id=str(record_id) if record_id is not None else "",
                staff_id=staff_key,
                staff_name=staff_names.get(
                    staff_key,
                    str(staff.get("name", "") if isinstance(staff, dict) else ""),
                ),
                starts_at=starts_at,
                duration_minutes=duration_minutes,
                planned_revenue=amount,
                service_ids=tuple(entry[0] for entry in service_entries),
                service_names=tuple(
                    str(service.get("title") or service.get("name") or "Услуга")
                    for service in services
                ),
                status="|".join(
                    sorted(
                        str(record[key]).strip().lower()
                        for key in ("status", "attendance")
                        if record.get(key) is not None
                    )
                ),
                client_id=normalize_identifier(client_id),
                service_amounts=tuple(entry[1] for entry in service_entries),
                attendance=_attendance_code(record),
            )
        )
    return sorted(
        appointments,
        key=lambda item: (item.staff_name.lower(), item.starts_at.isoformat()),
    )


def _slot_datetime(value: Any, slot_date: date) -> datetime | None:
    if isinstance(value, dict):
        value = value.get("datetime") or value.get("time") or value.get("date")
    if value is None:
        return None
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        pass
    try:
        return datetime.combine(slot_date, time.fromisoformat(text))
    except ValueError:
        return None


def normalize_service_slots(
    payload: Any,
    *,
    slot_date: date,
    company_id: str,
    staff_id: str,
    staff_name: str,
    service: dict[str, Any],
    service_ids: tuple[str, ...],
) -> list[ServiceSlot]:
    if isinstance(payload, dict):
        payload = payload.get("data", payload)
    if isinstance(payload, dict):
        if any(key in payload for key in ("time", "datetime", "date")):
            items = [payload]
        else:
            items = [entry for values in payload.values() for entry in (values if isinstance(values, list) else [values])]
    elif isinstance(payload, list):
        items = payload
    else:
        return []

    duration_value = _number(service.get("duration_minutes"))
    duration_minutes = (
        duration_value
        if duration_value is not None and duration_value > 0
        else None
    )
    price = _number(service.get("price_min"))
    if price is None:
        price = _number(service.get("price")) or 0

    normalized_service_ids = tuple(
        sorted(
            service_id
            for value in service_ids
            if (service_id := normalize_identifier(value)) is not None
        )
    )
    slots: list[ServiceSlot] = []
    for item in items:
        starts_at = _slot_datetime(item, slot_date)
        if starts_at is None:
            continue
        slots.append(
            ServiceSlot(
                company_id=normalize_identifier(company_id) or "",
                staff_id=normalize_identifier(staff_id) or "",
                staff_name=staff_name,
                service_id=normalize_identifier(service.get("service_id", service.get("id"))) or "",
                service_name=str(service.get("title") or service.get("name") or "Услуга"),
                starts_at=starts_at,
                duration_minutes=duration_minutes,
                price=price,
                service_ids=normalized_service_ids,
            )
        )
    return slots


TimeInterval = tuple[datetime, datetime]


def _merge_intervals(intervals: list[TimeInterval]) -> list[TimeInterval]:
    valid = [(start, end) for start, end in intervals if end > start]
    if not valid:
        return []
    has_timezone = {start.utcoffset() is not None for start, _ in valid}
    has_timezone.update(end.utcoffset() is not None for _, end in valid)
    if len(has_timezone) > 1:
        raise ValueError("Cannot combine timezone-aware and naive schedule times.")

    merged: list[list[datetime]] = []
    for start, end in sorted(valid):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def calculate_free_intervals(
    shifts: dict[str, list[TimeInterval]] | None,
    appointments: dict[str, list[TimeInterval]],
    breaks: dict[str, list[TimeInterval]] | None,
    blocks: dict[str, list[TimeInterval]] | None,
    *,
    records_complete: bool,
    breaks_complete: bool,
    blocks_complete: bool,
) -> dict[str, list[TimeInterval]] | None:
    """Subtract known occupancy from confirmed shifts; None means insufficient data."""
    if (
        shifts is None
        or breaks is None
        or blocks is None
        or not records_complete
        or not breaks_complete
        or not blocks_complete
    ):
        return None

    free_by_staff: dict[str, list[TimeInterval]] = {}
    staff_ids = set(shifts) | set(appointments) | set(breaks) | set(blocks)
    for staff_id in staff_ids:
        source_intervals = (
            shifts.get(staff_id, [])
            + appointments.get(staff_id, [])
            + breaks.get(staff_id, [])
            + blocks.get(staff_id, [])
        )
        has_timezone = {
            value.utcoffset() is not None
            for interval in source_intervals
            for value in interval
        }
        if len(has_timezone) > 1:
            raise ValueError("Cannot combine timezone-aware and naive schedule times.")
        shift_intervals = _merge_intervals(shifts.get(staff_id, []))
        occupied = _merge_intervals(
            appointments.get(staff_id, [])
            + breaks.get(staff_id, [])
            + blocks.get(staff_id, [])
        )
        result: list[TimeInterval] = []
        for shift_start, shift_end in shift_intervals:
            cursor = shift_start
            for busy_start, busy_end in occupied:
                if busy_end <= cursor:
                    continue
                if busy_start >= shift_end:
                    break
                if busy_start > cursor:
                    result.append((cursor, min(busy_start, shift_end)))
                cursor = max(cursor, busy_end)
                if cursor >= shift_end:
                    break
            if cursor < shift_end:
                result.append((cursor, shift_end))
        free_by_staff[staff_id] = result
    return free_by_staff


def workload_percent(
    staff_id: str,
    shifts: dict[str, list[TimeInterval]] | None,
    appointments: dict[str, list[TimeInterval]],
    breaks: dict[str, list[TimeInterval]] | None,
    blocks: dict[str, list[TimeInterval]] | None,
    *,
    records_complete: bool,
    shifts_complete: bool,
    breaks_complete: bool,
    blocks_complete: bool,
) -> int | None:
    """Booked minutes as a share of confirmed work minutes net of breaks and blocks."""
    if (
        shifts is None
        or breaks is None
        or blocks is None
        or not all((records_complete, shifts_complete, breaks_complete, blocks_complete))
    ):
        return None

    work_time = _subtract_intervals(
        _merge_intervals(shifts.get(staff_id, [])),
        _merge_intervals(
            breaks.get(staff_id, []) + blocks.get(staff_id, [])
        ),
    )
    denominator = _interval_minutes(work_time)
    if denominator <= 0:
        return None
    occupied = _merge_intervals(appointments.get(staff_id, []))
    booked_time = _subtract_intervals(work_time, occupied)
    booked_minutes = denominator - _interval_minutes(booked_time)
    return min(100, round(booked_minutes / denominator * 100))


def _subtract_intervals(
    source: list[TimeInterval],
    excluded: list[TimeInterval],
) -> list[TimeInterval]:
    result: list[TimeInterval] = []
    for start, end in source:
        cursor = start
        for excluded_start, excluded_end in excluded:
            if excluded_end <= cursor:
                continue
            if excluded_start >= end:
                break
            if excluded_start > cursor:
                result.append((cursor, min(excluded_start, end)))
            cursor = max(cursor, excluded_end)
            if cursor >= end:
                break
        if cursor < end:
            result.append((cursor, end))
    return result


def _interval_minutes(intervals: list[TimeInterval]) -> float:
    return sum((end - start).total_seconds() / 60 for start, end in intervals)


def count_non_overlapping_bookings(
    free_intervals: dict[str, list[TimeInterval]] | None,
    candidates: list[ServiceSlot],
    *,
    service_availability_complete: bool,
    buffers_complete: bool,
    resource_constraints_complete: bool,
) -> dict[str, int] | None:
    """Count distinct fitting booking intervals only when all constraints are known."""
    if (
        free_intervals is None
        or not service_availability_complete
        or not buffers_complete
        or not resource_constraints_complete
    ):
        return None

    candidates_by_staff: dict[str, set[TimeInterval]] = {}
    for slot in candidates:
        if len(slot.service_ids) != 1:
            return None
        if (
            slot.start_is_allowed is None
            or slot.service_available is None
            or slot.buffer_before_minutes is None
            or slot.buffer_after_minutes is None
            or slot.resource_constraints_satisfied is None
            or slot.duration_minutes is None
        ):
            return None
        if (
            not slot.start_is_allowed
            or not slot.service_available
            or not slot.resource_constraints_satisfied
            or slot.duration_minutes <= 0
            or slot.buffer_before_minutes < 0
            or slot.buffer_after_minutes < 0
        ):
            continue
        occupied_start = slot.starts_at - timedelta(minutes=slot.buffer_before_minutes)
        occupied_end = slot.starts_at + timedelta(
            minutes=slot.duration_minutes + slot.buffer_after_minutes
        )
        if any(
            free_start <= occupied_start and occupied_end <= free_end
            for free_start, free_end in free_intervals.get(slot.staff_id, [])
        ):
            candidates_by_staff.setdefault(slot.staff_id, set()).add(
                (occupied_start, occupied_end)
            )

    counts: dict[str, int] = {}
    for staff_id, intervals in candidates_by_staff.items():
        count = 0
        last_end: datetime | None = None
        for start, end in sorted(intervals, key=lambda item: (item[1], item[0])):
            if last_end is None or start >= last_end:
                count += 1
                last_end = end
        counts[staff_id] = count
    return counts


def recommend_useful_moves(
    company_id: str,
    appointments: list[Appointment],
    move_start_slots: list[ServiceSlot],
    target_service_slots: list[ServiceSlot],
    service_rules: dict[str, dict[str, Any]],
    *,
    work_intervals: dict[str, list[TimeInterval]] | None,
    break_intervals: dict[str, list[TimeInterval]] | None,
    blocked_intervals: dict[str, list[TimeInterval]] | None,
    now: datetime,
    records_complete: bool,
    shifts_complete: bool,
    breaks_complete: bool,
    blocks_complete: bool,
    move_start_availability_complete: bool,
    target_availability_complete: bool,
    buffers_complete: bool,
    resource_constraints_complete: bool,
    denied_record_ids: set[str] | None = None,
    max_shift_minutes: int = 30,
    min_notice_hours: float = 24,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Return only verified single-booking moves that increase a target's capacity."""
    if (
        normalize_identifier(company_id) is None
        or work_intervals is None
        or break_intervals is None
        or blocked_intervals is None
        or not all(
            (
                records_complete,
                shifts_complete,
                breaks_complete,
                blocks_complete,
                move_start_availability_complete,
                target_availability_complete,
                buffers_complete,
                resource_constraints_complete,
            )
        )
        or max_shift_minutes < 0
        or not math.isfinite(min_notice_hours)
        or min_notice_hours < 0
        or limit <= 0
    ):
        return []

    company_key = normalize_identifier(company_id)
    denied_ids = denied_record_ids or set()
    appointment_intervals: dict[str, list[TimeInterval]] = {}
    for appointment in appointments:
        end = appointment.ends_at
        if end is None:
            return []
        appointment_intervals.setdefault(appointment.staff_id, []).append(
            (appointment.starts_at, end)
        )

    baseline_free = calculate_free_intervals(
        work_intervals,
        appointment_intervals,
        break_intervals,
        blocked_intervals,
        records_complete=records_complete,
        breaks_complete=breaks_complete,
        blocks_complete=blocks_complete,
    )
    if baseline_free is None:
        return []

    targets_by_service: dict[str, list[ServiceSlot]] = {}
    for slot in target_service_slots:
        rule = service_rules.get(slot.service_id, {})
        if (
            slot.company_id == company_key
            and rule.get("allow_reschedule_target") is True
            and len(slot.service_ids) == 1
            and slot.service_ids[0] == slot.service_id
        ):
            targets_by_service.setdefault(slot.service_id, []).append(slot)
    if not targets_by_service:
        return []

    def capacity_schedules(
        free_by_staff: dict[str, list[TimeInterval]],
    ) -> dict[tuple[str, str], list[TimeInterval]] | None:
        result: dict[tuple[str, str], list[TimeInterval]] = {}
        for service_id, service_slots in targets_by_service.items():
            for staff_id in {slot.staff_id for slot in service_slots}:
                eligible_intervals: set[TimeInterval] = set()
                for slot in service_slots:
                    if slot.staff_id != staff_id:
                        continue
                    if (
                        slot.start_is_allowed is None
                        or slot.service_available is None
                        or slot.buffer_before_minutes is None
                        or slot.buffer_after_minutes is None
                        or slot.resource_constraints_satisfied is None
                        or slot.duration_minutes is None
                    ):
                        return None
                    if (
                        not slot.start_is_allowed
                        or not slot.service_available
                        or not slot.resource_constraints_satisfied
                        or slot.duration_minutes <= 0
                        or slot.buffer_before_minutes < 0
                        or slot.buffer_after_minutes < 0
                    ):
                        continue
                    occupied_start = slot.starts_at - timedelta(
                        minutes=slot.buffer_before_minutes
                    )
                    occupied_end = slot.starts_at + timedelta(
                        minutes=slot.duration_minutes + slot.buffer_after_minutes
                    )
                    if any(
                        free_start <= occupied_start and occupied_end <= free_end
                        for free_start, free_end in free_by_staff.get(staff_id, [])
                    ):
                        eligible_intervals.add((occupied_start, occupied_end))

                selected_intervals: list[TimeInterval] = []
                last_end: datetime | None = None
                for start, end in sorted(
                    eligible_intervals, key=lambda interval: (interval[1], interval[0])
                ):
                    if last_end is None or start >= last_end:
                        selected_intervals.append((start, end))
                        last_end = end
                result[(staff_id, service_id)] = selected_intervals
        return result

    baseline_schedules = capacity_schedules(baseline_free)
    if baseline_schedules is None:
        return []

    candidates: list[dict[str, Any]] = []
    for appointment in appointments:
        appointment_end = appointment.ends_at
        if (
            not appointment.record_id
            or appointment.record_id in denied_ids
            or appointment_end is None
            or appointment.starts_at <= now
            or appointment.starts_at - now < timedelta(hours=min_notice_hours)
            or bool(
                {"true", "completed", "complete", "done", "finished", "attended",
                 "visited", "in_progress", "in progress", "started", "visit complete",
                 "завершен", "завершена", "пришел", "пришла", "посетил",
                 "посетила", "начат", "начата", "в процессе", "в работе"}
                & set(appointment.status.split("|"))
            )
        ):
            continue

        appointment_move_slots = {
            slot.starts_at: slot for slot in move_start_slots
            if slot.company_id == company_key
            and slot.staff_id == appointment.staff_id
            and slot.service_ids == appointment.service_ids
            and slot.start_is_allowed is True
            and slot.service_available is True
            and slot.resource_constraints_satisfied is True
        }
        for move_slot in appointment_move_slots.values():
            new_start = move_slot.starts_at
            shift_minutes = (new_start - appointment.starts_at).total_seconds() / 60
            if (
                new_start.date() != appointment.starts_at.date()
                or new_start <= now
                or abs(shift_minutes) > max_shift_minutes
                or new_start - now < timedelta(hours=min_notice_hours)
                or new_start == appointment.starts_at
            ):
                continue
            new_end = new_start + timedelta(
                minutes=appointment.duration_minutes
            )
            shift_containing_move = any(
                shift_start <= new_start and new_end <= shift_end
                for shift_start, shift_end in work_intervals.get(
                    appointment.staff_id, []
                )
            )
            if not shift_containing_move:
                continue
            if any(
                new_start < busy_end and busy_start < new_end
                for busy_start, busy_end in (
                    break_intervals.get(appointment.staff_id, [])
                    + blocked_intervals.get(appointment.staff_id, [])
                )
            ):
                continue

            overlaps_appointments = False
            for other in appointments:
                if other.record_id == appointment.record_id:
                    continue
                other_end = other.ends_at
                if other_end is None:
                    overlaps_appointments = True
                    break
                if (
                    other.staff_id == appointment.staff_id
                    and new_start < other_end
                    and other.starts_at < new_end
                ):
                    overlaps_appointments = True
                    break
            if overlaps_appointments:
                continue

            simulated = [
                replace(item, starts_at=new_start)
                if item.record_id == appointment.record_id
                else item
                for item in appointments
            ]
            simulated_intervals: dict[str, list[TimeInterval]] = {}
            for item in simulated:
                item_end = item.ends_at
                if item_end is None:
                    simulated_intervals = {}
                    break
                simulated_intervals.setdefault(item.staff_id, []).append(
                    (item.starts_at, item_end)
                )
            if not simulated_intervals:
                continue
            after_free = calculate_free_intervals(
                work_intervals,
                simulated_intervals,
                break_intervals,
                blocked_intervals,
                records_complete=records_complete,
                breaks_complete=breaks_complete,
                blocks_complete=blocks_complete,
            )
            if after_free is None:
                continue
            after_schedules = capacity_schedules(after_free)
            if after_schedules is None:
                continue
            if any(
                len(schedule) < len(baseline_schedules.get(key, []))
                for key, schedule in after_schedules.items()
            ):
                continue

            before_intervals = {
                service_id: list(baseline_free.get(appointment.staff_id, []))
                for service_id in targets_by_service
            }
            after_intervals = {
                service_id: list(after_free.get(appointment.staff_id, []))
                for service_id in targets_by_service
            }
            for service_id, service_slots in targets_by_service.items():
                if not any(
                    slot.staff_id == appointment.staff_id
                    and slot.service_available is True
                    and slot.start_is_allowed is True
                    for slot in service_slots
                ):
                    continue
                before = baseline_schedules.get(
                    (appointment.staff_id, service_id), []
                )
                after = after_schedules.get(
                    (appointment.staff_id, service_id), []
                )
                if len(after) <= len(before):
                    continue
                gained_intervals = sorted(set(after) - set(before))
                if not gained_intervals:
                    continue
                service_slot = next(
                    slot for slot in service_slots
                    if slot.staff_id == appointment.staff_id
                    and slot.service_available is True
                    and slot.start_is_allowed is True
                )
                candidates.append(
                    {
                        "staff_id": appointment.staff_id,
                        "staff_name": appointment.staff_name,
                        "record_id": appointment.record_id,
                        "appointment_service": ", ".join(appointment.service_names)
                        or ", ".join(appointment.service_ids),
                        "old_start": appointment.starts_at,
                        "new_start": new_start,
                        "shift_minutes": int(shift_minutes),
                        "free_intervals_before": before_intervals[service_id],
                        "free_intervals_after": after_intervals[service_id],
                        "target_service_id": service_id,
                        "target_service_name": service_slot.service_name,
                        "target_duration_minutes": service_slot.duration_minutes,
                        "capacity_before": len(before),
                        "capacity_after": len(after),
                        "capacity_gain": len(after) - len(before),
                        "reason": (
                            "Подтверждён прирост вместимости для целевой услуги "
                            "без потери вместимости других разрешённых услуг."
                        ),
                        "_moved_interval": (new_start, new_end),
                        "_gained_intervals": gained_intervals,
                    }
                )

    candidates.sort(
        key=lambda item: (
            -item["capacity_gain"],
            abs(item["shift_minutes"]),
            item["old_start"],
            item["target_service_id"],
        )
    )
    selected: list[dict[str, Any]] = []
    selected_intervals: list[list[Any]] = []
    for candidate in candidates:
        candidate_intervals = candidate.pop("_gained_intervals", [])
        candidate.pop("_moved_interval", None)
        conflicting = any(
            existing["record_id"] == candidate["record_id"]
            or (
                existing["target_service_id"] == candidate["target_service_id"]
                and any(
                    candidate_interval[0] < existing_interval[1]
                    and existing_interval[0] < candidate_interval[1]
                    for candidate_interval in candidate_intervals
                    for existing_interval in existing_intervals
                )
            )
            for existing, existing_intervals in zip(selected, selected_intervals)
        )
        candidate["scenario_type"] = "Альтернатива" if conflicting else "Основной сценарий"
        selected.append(candidate)
        selected_intervals.append(candidate_intervals)
        if len(selected) >= limit:
            break
    return selected
