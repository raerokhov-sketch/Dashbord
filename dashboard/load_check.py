"""Проверка загрузки и свободных окон по уже полученным сменам и записям.

Модуль ничего не загружает: смены приходят из `dashboard/shifts_check.py`
(метод «График работы сотрудника»), записи — из уже загруженного отчёта на три
дня (`Appointment` из `dashboard/analytics.py`). Пересечения интервалов
считаются существующими проверенными функциями `dashboard/analytics.py`.

Ограничение источника: метод графика подтверждает рабочие интервалы и
занятость записями, но не подтверждает весь набор перерывов и блокировок.
Поэтому результат помечен как расчёт по полученным данным и не считается
подтверждённым для рекомендаций.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dashboard.analytics import (
    Appointment,
    _interval_minutes,
    _merge_intervals,
    _subtract_intervals,
)
from dashboard.service_timings import normalize_identifier
from dashboard.shifts_check import (
    STATE_SHIFT,
    ShiftsCheck,
    StaffShiftRow,
)


NO_DATA = "нет данных"

# Формулировка ограничения источника: перерывы и блокировки подтверждены не
# полностью, поэтому результат не выдаётся за подтверждённое расписание.
LIMITATION_NOTICE = (
    "Расчёт по полученным сменам и записям; неподтверждённые перерывы "
    "и блокировки не учтены."
)

# Расчёт не является подтверждённым входом для рекомендаций.
NOT_CONFIRMED_FOR_RECOMMENDATIONS = (
    "Интервалы не помечены как подтверждённые для рекомендаций."
)

WARNING_OVERLAP = "Пересекающиеся записи"
WARNING_OUTSIDE_SHIFT = "Запись выходит за смену"
WARNING_UNKNOWN_DURATION = "Неизвестная длительность записи"


@dataclass(frozen=True)
class MinuteInterval:
    """Интервал в минутах от местной полуночи филиала."""

    start_minutes: float
    end_minutes: float

    @property
    def duration_minutes(self) -> float:
        return self.end_minutes - self.start_minutes


@dataclass(frozen=True)
class LoadWarning:
    kind: str
    detail: str


@dataclass(frozen=True)
class StaffLoadRow:
    day: date
    staff_id: str
    staff_name: str
    work_intervals: tuple[MinuteInterval, ...]
    available_minutes: float
    occupied_minutes: float | None
    load_percent: int | None
    free_intervals: tuple[MinuteInterval, ...] | None
    free_minutes: float | None
    breaks_applied: tuple[MinuteInterval, ...]
    reliable: bool
    warnings: tuple[LoadWarning, ...] = ()

    @property
    def has_warnings(self) -> bool:
        return bool(self.warnings)

    @property
    def warnings_text(self) -> str:
        if not self.warnings:
            return NO_DATA
        return "; ".join(item.kind for item in self.warnings)


@dataclass(frozen=True)
class LoadCheck:
    company_id: str
    days: tuple[date, ...]
    rows: tuple[StaffLoadRow, ...]
    technical_staff_ids: tuple[str, ...]
    busy_included: bool

    @property
    def notices(self) -> tuple[str, ...]:
        notices = [LIMITATION_NOTICE, NOT_CONFIRMED_FOR_RECOMMENDATIONS]
        if not self.busy_included:
            notices.append(
                "Занятость и перерывы источник не вернул: свободные интервалы "
                "не рассчитаны."
            )
        return tuple(notices)

    def count_unreliable(self) -> int:
        return sum(1 for row in self.rows if not row.reliable)


def build_load_check(
    *,
    company_id: str | int,
    shifts: ShiftsCheck,
    appointments: Iterable[Appointment],
) -> LoadCheck:
    """Собрать проверку загрузки. Сетевых запросов нет."""
    normalized_company_id = normalize_identifier(company_id) or shifts.company_id
    try:
        branch_tz = ZoneInfo(shifts.timezone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError(
            f"Неизвестный часовой пояс филиала: {shifts.timezone_name}."
        ) from exc

    excluded = set(shifts.technical_staff_ids)
    by_staff_day: dict[tuple[str, date], list[Appointment]] = {}
    for appointment in appointments:
        if appointment.staff_id in excluded:
            # Технический мастер исключается только из этой таблицы.
            continue
        local_start = _to_branch_time(appointment.starts_at, branch_tz)
        by_staff_day.setdefault(
            (appointment.staff_id, local_start.date()), []
        ).append(appointment)

    rows: list[StaffLoadRow] = []
    for shift_row in shifts.rows:
        if shift_row.staff_id in excluded:
            continue
        if shift_row.state != STATE_SHIFT or not shift_row.intervals:
            continue
        day_appointments = by_staff_day.get(
            (shift_row.staff_id, shift_row.day), []
        )
        rows.append(
            _build_row(
                shift_row,
                day_appointments,
                branch_tz,
                busy_included=shifts.busy_included,
            )
        )

    rows.sort(
        key=lambda row: (row.day, row.staff_name.casefold(), row.staff_id)
    )
    return LoadCheck(
        company_id=normalized_company_id,
        days=shifts.days,
        rows=tuple(rows),
        technical_staff_ids=tuple(sorted(excluded)),
        busy_included=shifts.busy_included,
    )


def _build_row(
    shift_row: StaffShiftRow,
    appointments: list[Appointment],
    branch_tz: ZoneInfo,
    *,
    busy_included: bool,
) -> StaffLoadRow:
    day_start = datetime.combine(shift_row.day, datetime.min.time())
    work = _merge_intervals(
        [
            (
                day_start + timedelta(minutes=interval.start_minutes),
                day_start + timedelta(minutes=interval.end_minutes),
            )
            for interval in shift_row.intervals
        ]
    )

    breaks = _merge_intervals(
        [
            (
                day_start + timedelta(minutes=item.start_minutes),
                day_start + timedelta(minutes=item.end_minutes),
            )
            for item in (shift_row.breaks or ())
        ]
    )
    # Подтверждённые перерывы/активности уменьшают доступное время. Промежутки
    # между рабочими интервалами свободными не считаются: они вне `work`.
    available = _subtract_intervals(work, breaks) if breaks else work
    available_minutes = _interval_minutes(available)

    warnings: list[LoadWarning] = []
    occupied: float | None
    free_intervals: tuple[MinuteInterval, ...] | None
    free_minutes: float | None
    reliable = True

    if not busy_included:
        # Источник не вернул занятость: считать нечего, не выдаём за ноль.
        occupied = None
        free_intervals = None
        free_minutes = None
        reliable = False
    else:
        raw_intervals: list[tuple[datetime, datetime, Appointment]] = []
        unknown: list[str] = []
        for appointment in appointments:
            if appointment.ends_at is None:
                unknown.append(appointment.record_id or NO_DATA)
                continue
            local_start = _to_branch_time(appointment.starts_at, branch_tz)
            local_end = _to_branch_time(appointment.ends_at, branch_tz)
            raw_intervals.append((local_start, local_end, appointment))

        if unknown:
            reliable = False
            warnings.append(
                LoadWarning(
                    WARNING_UNKNOWN_DURATION,
                    "Длительность не указана в записях: "
                    + ", ".join(sorted(unknown)),
                )
            )

        # Пересечения ищутся по исходным интервалам записей до обрезки.
        for index, (start, end, appointment) in enumerate(raw_intervals):
            for other_start, other_end, other in raw_intervals[index + 1:]:
                if start < other_end and other_start < end:
                    warnings.append(
                        LoadWarning(
                            WARNING_OVERLAP,
                            f"Записи {appointment.record_id or NO_DATA} и "
                            f"{other.record_id or NO_DATA} пересекаются.",
                        )
                    )

        # Запись, которая не помещается в рабочие интервалы целиком.
        for start, end, appointment in raw_intervals:
            if not any(
                work_start <= start and end <= work_end
                for work_start, work_end in work
            ):
                warnings.append(
                    LoadWarning(
                        WARNING_OUTSIDE_SHIFT,
                        f"Запись {appointment.record_id or NO_DATA}: "
                        f"{_format_clock(start)}–{_format_clock(end)}.",
                    )
                )

        # Учитывается только занятость внутри рабочих интервалов; пересечения
        # склеиваются, поэтому минуты не считаются дважды.
        clipped = _merge_intervals(
            [
                (max(start, work_start), min(end, work_end))
                for start, end, _ in raw_intervals
                for work_start, work_end in work
                if start < work_end and work_start < end
            ]
        )
        booked = _merge_intervals(_intersect(clipped, available))
        occupied = _interval_minutes(booked)
        free = _subtract_intervals(available, booked)
        free_intervals = tuple(
            MinuteInterval(
                start_minutes=_offset_minutes(day_start, start),
                end_minutes=_offset_minutes(day_start, end),
            )
            for start, end in free
        )
        free_minutes = _interval_minutes(free)

    if not reliable:
        # Неизвестная длительность или отсутствие занятости: производные
        # значения не выдаются как достоверные.
        occupied = None
        free_intervals = None
        free_minutes = None

    load_percent = None
    if (
        reliable
        and occupied is not None
        and available_minutes > 0
    ):
        load_percent = min(100, round(occupied / available_minutes * 100))

    return StaffLoadRow(
        day=shift_row.day,
        staff_id=shift_row.staff_id,
        staff_name=shift_row.staff_name,
        work_intervals=tuple(
            MinuteInterval(
                start_minutes=interval.start_minutes,
                end_minutes=interval.end_minutes,
            )
            for interval in shift_row.intervals
        ),
        available_minutes=available_minutes,
        occupied_minutes=occupied,
        load_percent=load_percent,
        free_intervals=free_intervals,
        free_minutes=free_minutes,
        breaks_applied=tuple(
            MinuteInterval(
                start_minutes=_offset_minutes(day_start, start),
                end_minutes=_offset_minutes(day_start, end),
            )
            for start, end in breaks
        ),
        reliable=reliable,
        warnings=tuple(warnings),
    )


def _intersect(
    source: list[tuple[datetime, datetime]],
    mask: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    result: list[tuple[datetime, datetime]] = []
    for start, end in source:
        for mask_start, mask_end in mask:
            overlap_start = max(start, mask_start)
            overlap_end = min(end, mask_end)
            if overlap_start < overlap_end:
                result.append((overlap_start, overlap_end))
    return result


def _to_branch_time(value: datetime, branch_tz: ZoneInfo) -> datetime:
    """Привести время к местному времени филиала и убрать зону.

    Сравнение идёт в минутах от местной полуночи, поэтому зона снимается после
    пересчёта. Значения не округляются: секунды сохраняются.
    """
    if value.tzinfo is None:
        return value
    return value.astimezone(branch_tz).replace(tzinfo=None)


def _offset_minutes(day_start: datetime, value: datetime) -> float:
    return (value - day_start).total_seconds() / 60


def format_clock(minutes: float) -> str:
    """Время в ``ЧЧ:ММ`` или ``ЧЧ:ММ:СС`` без округления минут."""
    total_seconds = int(round(minutes * 60))
    hours, remainder = divmod(total_seconds, 3600)
    mins, seconds = divmod(remainder, 60)
    if seconds:
        return f"{hours:02d}:{mins:02d}:{seconds:02d}"
    return f"{hours:02d}:{mins:02d}"


def _format_clock(value: datetime) -> str:
    if value.second:
        return f"{value:%H:%M:%S}"
    return f"{value:%H:%M}"


def format_minutes(value: float | None) -> str:
    """Минуты без округления: ``90`` или ``90,5``."""
    if value is None:
        return NO_DATA
    return f"{value:g}".replace(".", ",")


def format_interval(interval: MinuteInterval) -> str:
    return (
        f"{format_clock(interval.start_minutes)}–"
        f"{format_clock(interval.end_minutes)}"
    )
