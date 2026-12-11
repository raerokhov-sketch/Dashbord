"""Проверка качества записей на три дня: только отображение.

Модуль использует уже загруженные записи (`Appointment` из
`dashboard/analytics.py`) и уже загруженный каталог таймингов
(`ServiceCatalog`). Новых API-запросов нет, исходные записи не изменяются.

Красным помечаются три подтверждённых дефекта: фактическая длительность больше
норматива, отсутствие услуг и отсутствие `client_id`. Отсутствие норматива и
неподтверждённый норматив комплекса — отдельные статусы, а не превышение.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable, Mapping

from dashboard.analytics import Appointment
from dashboard.records_check import technical_staff_ids
from dashboard.service_timings import ServiceCatalog, normalize_identifier


NO_DATA = "нет данных"

REASON_DURATION_EXCEEDS = "Фактическая длительность больше норматива"
REASON_NO_SERVICES = "Нет услуг"
REASON_NO_CLIENT = "Нет client_id"

# Значения `status`. Красный цвет присваивается только статусу превышения;
# остальные статусы описывают отсутствие данных или неподтверждённый норматив.
STATUS_EXCEEDS = "Превышение"
STATUS_OK = "Норматив соблюдён"
STATUS_NO_NORMATIVE = "Нет норматива"
STATUS_NEEDS_REVIEW = "Норматив требует проверки"
STATUS_NO_ACTUAL = "Нет фактической длительности"

PROBLEM_STATUSES = (STATUS_EXCEEDS,)

DEFAULT_DAYS_AHEAD = 3


@dataclass(frozen=True)
class ServicePosition:
    """Позиция услуги записи: id, название и количество."""

    service_id: str
    name: str
    amount: int | None


@dataclass(frozen=True)
class RecordQualityRow:
    day: date
    record_id: str
    staff_id: str
    staff_name: str
    services: str
    starts_at: datetime
    actual_minutes: float | None
    normative_minutes: float | None
    overrun_minutes: float | None
    status: str
    reasons: tuple[str, ...] = ()
    note: str | None = None
    client_id: str | None = None
    service_positions: tuple[ServicePosition, ...] = ()

    @property
    def is_problem(self) -> bool:
        """Красная строка: только подтверждённые дефекты."""
        return bool(self.reasons)

    @property
    def requires_attention(self) -> bool:
        """Запись, для которой имеет смысл объяснение администратора."""
        return self.is_problem or self.status in (
            STATUS_NO_NORMATIVE,
            STATUS_NEEDS_REVIEW,
        )

    @property
    def duration_exceeds(self) -> bool:
        return REASON_DURATION_EXCEEDS in self.reasons

    @property
    def reasons_text(self) -> str:
        return "; ".join(self.reasons) if self.reasons else NO_DATA


@dataclass(frozen=True)
class RecordsQuality:
    company_id: str
    days: tuple[date, ...]
    rows: tuple[RecordQualityRow, ...]
    technical_staff_ids: tuple[str, ...]

    @property
    def problem_rows(self) -> tuple[RecordQualityRow, ...]:
        return tuple(row for row in self.rows if row.is_problem)

    def count(self, status: str) -> int:
        return sum(1 for row in self.rows if row.status == status)


def build_records_quality(
    *,
    company_id: str | int,
    days: Iterable[date],
    appointments: Iterable[Appointment],
    staff: Iterable[dict[str, Any]],
    timing_catalog: ServiceCatalog | None,
) -> RecordsQuality:
    """Собрать таблицу контроля из уже загруженных данных.

    Сетевых запросов нет. `staff` — список филиала в формате `{"id": ..., "name":
    ...}`, используется только для поиска технического мастера.
    """
    normalized_company_id = normalize_identifier(company_id) or ""
    day_list = tuple(days)
    target_days = set(day_list)
    # Отчёт ленты хранит мастера как `staff_id`, API — как `id`. Приводим к
    # формату, который понимает общий поиск технического мастера.
    staff_items = [
        {
            "id": item.get("id", item.get("staff_id")),
            "name": item.get("name"),
        }
        for item in staff
        if isinstance(item, dict)
    ]
    excluded = technical_staff_ids(staff_items)

    rows: list[RecordQualityRow] = []
    for appointment in appointments:
        day = appointment.starts_at.date()
        if day not in target_days:
            continue
        # Исключение только из этой проверки: исходные записи не меняются.
        if appointment.staff_id in excluded:
            continue
        rows.append(
            _build_row(
                appointment,
                day=day,
                company_id=normalized_company_id,
                timing_catalog=timing_catalog,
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
    return RecordsQuality(
        company_id=normalized_company_id,
        days=day_list,
        rows=tuple(rows),
        technical_staff_ids=tuple(sorted(excluded)),
    )


def _build_row(
    appointment: Appointment,
    *,
    day: date,
    company_id: str,
    timing_catalog: ServiceCatalog | None,
) -> RecordQualityRow:
    reasons: list[str] = []
    note: str | None = None

    service_ids = tuple(appointment.service_ids)
    if not service_ids:
        reasons.append(REASON_NO_SERVICES)
    if not appointment.client_id:
        reasons.append(REASON_NO_CLIENT)

    actual = appointment.duration_minutes
    normative: float | None = None
    positions = _service_positions(appointment)
    status: str

    if not service_ids:
        # Без услуг норматив определить нельзя: это уже отдельная причина.
        status = STATUS_NO_NORMATIVE
        note = "Нет услуг: норматив по service_id не определяется."
    elif positions is None:
        # Количество недостоверно или не согласовано с услугами: не додумываем.
        status = STATUS_NEEDS_REVIEW
        note = (
            "Количество услуги неизвестно или некорректно: "
            "норматив требует проверки."
        )
    else:
        # Норматив записи — сумма нормативов всех услуг: стрижка 60 +
        # окрашивание 120 + уход 30 = 210. Среднее и время только первой
        # услуги не используются.
        total, missing, parts, has_catalog = _normative_total(
            company_id,
            appointment.staff_id,
            positions,
            timing_catalog,
        )
        if not has_catalog:
            status = STATUS_NO_NORMATIVE
            note = "Каталог таймингов недоступен: норматив не определяется."
        elif missing:
            status = STATUS_NEEDS_REVIEW
            note = (
                "Нет тайминга для услуг: "
                + ", ".join(missing)
                + ". Норматив не суммируется: запись требует уточнения."
            )
        else:
            normative = total
            note = "Норматив: " + " + ".join(parts) + f" = {normative:g} мин."
            if actual is None:
                status = STATUS_NO_ACTUAL
                note = (
                    f"Норматив {normative:g} мин, "
                    "фактическая длительность записи не указана: сравнение "
                    "невозможно."
                )
            elif actual > normative:
                status = STATUS_EXCEEDS
                reasons.append(REASON_DURATION_EXCEEDS)
            else:
                status = STATUS_OK

    overrun = (
        round(actual - normative, 1)
        if actual is not None and normative is not None
        else None
    )
    return RecordQualityRow(
        day=day,
        record_id=appointment.record_id or NO_DATA,
        staff_id=appointment.staff_id,
        staff_name=appointment.staff_name or f"Мастер {appointment.staff_id}",
        services=", ".join(appointment.service_names) or NO_DATA,
        starts_at=appointment.starts_at,
        actual_minutes=actual,
        normative_minutes=normative,
        overrun_minutes=overrun,
        status=status,
        reasons=tuple(reasons),
        note=note,
        client_id=appointment.client_id,
        service_positions=_snapshot_positions(appointment, positions),
    )


def _snapshot_positions(
    appointment: Appointment,
    positions: dict[str, int] | None,
) -> tuple[ServicePosition, ...]:
    """Позиции услуги для снимка: id, название и количество."""
    names = tuple(appointment.service_names)
    ids = tuple(appointment.service_ids)
    name_by_id: dict[str, str] = {}
    for index, service_id in enumerate(ids):
        name_by_id.setdefault(
            service_id,
            names[index] if index < len(names) else "Услуга",
        )
    ordered_ids = list(dict.fromkeys(ids))
    return tuple(
        ServicePosition(
            service_id=service_id,
            name=name_by_id.get(service_id, "Услуга"),
            amount=(positions or {}).get(service_id),
        )
        for service_id in ordered_ids
    )


def _service_positions(appointment: Appointment) -> dict[str, int] | None:
    """Свести позиции услуги по `service_id` без двойного подсчёта.

    Количество берётся из структурного поля `services[].amount` журнала,
    перенесённого в `Appointment.service_amounts`. Повторные строки одной и той
    же услуги не суммируются повторно: количество уже содержится в `amount`.
    ``None`` — количество хотя бы одной позиции недостоверно.
    """
    amounts = tuple(appointment.service_amounts)
    service_ids = tuple(appointment.service_ids)
    if not service_ids or len(amounts) != len(service_ids):
        return None
    merged: dict[str, int] = {}
    for service_id, amount in zip(service_ids, amounts):
        if amount is None:
            return None
        merged[service_id] = amount
    return merged


def _normative_total(
    company_id: str,
    staff_id: str,
    positions: Mapping[str, int],
    timing_catalog: ServiceCatalog | None,
) -> tuple[float | None, tuple[str, ...], tuple[str, ...], bool]:
    """Норматив записи — сумма нормативов всех её услуг.

    Возвращает ``(итог, услуги_без_тайминга, слагаемые, есть_каталог)``. Если
    тайминга нет хотя бы для одной услуги, итог ``None``: время не
    выдумывается, запись помечается как требующая уточнения. Количество услуги
    умножает норматив только своей услуги; фактическая длительность записи не
    умножается.
    """
    if timing_catalog is None:
        return None, tuple(positions), (), False
    total = 0.0
    missing: list[str] = []
    parts: list[str] = []
    for service_id, amount in positions.items():
        base = _normative_for(company_id, staff_id, service_id, timing_catalog)
        if base is None:
            missing.append(service_id)
            continue
        total += base * amount
        if amount > 1:
            parts.append(f"{base:g} мин × {amount}")
        else:
            parts.append(f"{base:g} мин")
    if missing:
        return None, tuple(missing), (), True
    return round(total, 1), (), tuple(parts), True


@dataclass(frozen=True)
class ServicesNormative:
    """Норматив времени набора услуг одной записи у конкретного мастера."""

    minutes: float | None
    missing: tuple[str, ...] = ()
    parts: tuple[str, ...] = ()
    catalog_available: bool = True

    @property
    def needs_clarification(self) -> bool:
        """Норматив не определён: время не выдумывается."""
        return self.minutes is None


def services_normative(
    company_id: str,
    staff_id: str,
    positions: Mapping[str, int],
    timing_catalog: ServiceCatalog | None,
) -> ServicesNormative:
    """Норматив набора услуг = сумма нормативов всех услуг (публичная обёртка).

    Тот же расчёт, что и в «Контроле записей»: среднее и время первой услуги
    не используются, количество умножает норматив только своей услуги, а
    неизвестная длительность хотя бы одной услуги даёт ``minutes = None``.
    """
    total, missing, parts, available = _normative_total(
        company_id, staff_id, positions, timing_catalog
    )
    return ServicesNormative(
        minutes=total,
        missing=missing,
        parts=parts,
        catalog_available=available,
    )


def _normative_for(
    company_id: str,
    staff_id: str,
    service_id: str,
    timing_catalog: ServiceCatalog | None,
) -> float | None:
    if timing_catalog is None:
        return None
    timing = timing_catalog.timing_for(company_id, staff_id, service_id)
    if timing is None:
        return None
    return timing.duration_minutes
