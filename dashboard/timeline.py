"""Статусы клеток полосы дня мастера: занято, свободно, перерыв, вне смены.

Модуль выделен из ленты Streamlit без изменения правил: та же проверка
пересечений, тот же приоритет статусов и то же «нет данных» вместо
свободного времени. Лента (`dashboard/app.py`) и ежедневный отчёт
(`dashboard/daily_report.py`) вызывают эту функцию, поэтому картинка дня в
Excel и на экране не расходятся.

Сетевых запросов нет: используются уже загруженные смены, записи и свободные
интервалы. Ничего не меняется в YCLIENTS.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from dashboard.analytics import TimeInterval

# Шаг клетки полосы дня. Часы салона задают границы, шаг — только детализацию
# отображения; шаг начала записи из настроек филиала на ленту не влияет.
TIMELINE_STEP_MINUTES = 30

STATUS_BUSY = "busy"
STATUS_FREE = "free"
STATUS_BREAK = "break"
STATUS_BLOCKED = "blocked"
STATUS_OFF = "off"
STATUS_UNKNOWN = "unknown"

# Метка клетки и подпись статуса. Тексты совпадают с лентой дословно.
STATUS_LABELS = {
    STATUS_BUSY: "З",
    STATUS_FREE: "С",
    STATUS_BREAK: "П",
    STATUS_BLOCKED: "Б",
    STATUS_OFF: "В",
    STATUS_UNKNOWN: "?",
}
STATUS_TITLES = {
    STATUS_BUSY: "Занято",
    STATUS_FREE: "Свободно",
    STATUS_BREAK: "Перерыв",
    STATUS_BLOCKED: "Блокировка",
    STATUS_OFF: "Вне смены",
    STATUS_UNKNOWN: "Нет данных",
}
# Подписи для отчёта: статус без сокращений, чтобы легенда читалась без ленты.
STATUS_REPORT_TITLES = {
    STATUS_BUSY: "Занято",
    STATUS_FREE: "Свободно",
    STATUS_BREAK: "Перерыв",
    STATUS_BLOCKED: "Блокировка",
    STATUS_OFF: "Вне смены",
    STATUS_UNKNOWN: "Нет данных (не свободно)",
}

# Отдельная подпись «нет данных» внутри смены: причина — неполные ограничения.
TITLE_UNKNOWN_LIMITS = "Нет данных об ограничениях"

# Значения, которые не могут считаться свободным временем.
UNKNOWN_NOT_FREE_NOTE = (
    "«Нет данных» не означает «свободно»: график или ограничения не "
    "подтверждены источником."
)


@dataclass(frozen=True)
class TimelineCell:
    """Одна клетка полосы дня в минутах от местной полуночи филиала."""

    start_minutes: int
    end_minutes: int
    status: str
    label: str
    title: str
    highlighted: bool = False

    @property
    def is_free(self) -> bool:
        return self.status == STATUS_FREE


def timeline_window(window: tuple[int, int] | None) -> tuple[int, int]:
    """Границы отображения ленты в минутах; ровно сутки при отсутствии настроек."""
    if window is None:
        return 0, 24 * 60
    start, end = window
    if not 0 <= start < end <= 24 * 60:
        return 0, 24 * 60
    return start, end


def timeline_cells(
    start_minutes: int,
    end_minutes: int,
    *,
    step_minutes: int = TIMELINE_STEP_MINUTES,
) -> int:
    """Число клеток в границах окна: округление вверх, минимум одна."""
    return max(1, -(-(end_minutes - start_minutes) // step_minutes))


def _branch_timezone(
    staff_id: str,
    shifts: Mapping[str, list[TimeInterval]] | None,
    breaks: Mapping[str, list[TimeInterval]] | None,
    blocks: Mapping[str, list[TimeInterval]] | None,
    appointments: Sequence[Any],
    target_slots: Sequence[Any],
) -> Any:
    """Часовой пояс из уже полученных моментов; иначе ``None``."""
    reference_times = [
        appointment.starts_at
        for appointment in appointments
        if appointment.staff_id == staff_id
    ]
    reference_times.extend(
        start
        for source in (shifts, breaks, blocks)
        if source is not None
        for start, _ in source.get(staff_id, [])
    )
    reference_times.extend(
        slot.starts_at for slot in target_slots if slot.staff_id == staff_id
    )
    return reference_times[0].tzinfo if reference_times else None


def _display_shifts(
    staff_id: str,
    day: date,
    display_shift_minutes: Mapping[str, list[tuple[int, int]]] | None,
    shifts: Mapping[str, list[TimeInterval]] | None,
    timezone_info: Any,
) -> list[tuple[datetime, datetime]]:
    """Рабочие интервалы мастера для отображения.

    Приоритет — подтверждённая смена из «Проверки смен»
    (`display_shift_minutes`); она не участвует в расчётах загрузки, свободных
    окон и переносов. Иначе берутся интервалы `work_intervals` из отчёта.
    """
    day_start = datetime.combine(day, time())
    staff_minutes = (display_shift_minutes or {}).get(staff_id, [])
    if staff_minutes:
        return [
            (
                (day_start + timedelta(minutes=start)).replace(tzinfo=timezone_info),
                (day_start + timedelta(minutes=end)).replace(tzinfo=timezone_info),
            )
            for start, end in staff_minutes
        ]
    coordinates = shifts.get(staff_id, []) if shifts is not None else []
    if timezone_info is None:
        return [(start, end) for start, end in coordinates]
    return [
        (
            start if start.tzinfo is not None else start.replace(tzinfo=timezone_info),
            end if end.tzinfo is not None else end.replace(tzinfo=timezone_info),
        )
        for start, end in coordinates
    ]


def _highlighted(
    staff_id: str,
    start: datetime,
    end: datetime,
    target_slots: Sequence[Any],
    target_service_id: str | None,
    free_intervals: Mapping[str, list[TimeInterval]] | None,
) -> bool:
    """Клетка подходит под выбранную целевую услугу (как на ленте)."""
    if target_service_id is None or free_intervals is None:
        return False
    return any(
        slot.staff_id == staff_id
        and slot.service_id == target_service_id
        and slot.start_is_allowed is True
        and slot.service_available is True
        and slot.duration_minutes is not None
        and slot.duration_minutes > 0
        and slot.buffer_before_minutes is not None
        and slot.buffer_before_minutes >= 0
        and slot.buffer_after_minutes is not None
        and slot.buffer_after_minutes >= 0
        and slot.resource_constraints_satisfied is True
        and start <= slot.starts_at < end
        and any(
            free_start
            <= slot.starts_at - timedelta(minutes=slot.buffer_before_minutes)
            and slot.starts_at
            + timedelta(minutes=slot.duration_minutes + slot.buffer_after_minutes)
            <= free_end
            for free_start, free_end in free_intervals.get(staff_id, [])
        )
        for slot in target_slots
    )


def timeline_window_cells(
    staff_id: str,
    day_report: Mapping[str, Any],
    appointments: Sequence[Any],
    free_intervals: Mapping[str, list[TimeInterval]] | None,
    target_slots: Sequence[Any],
    target_service_id: str | None,
    display_shift_minutes: Mapping[str, list[tuple[int, int]]] | None = None,
    window: tuple[int, int] | None = None,
    *,
    step_minutes: int = TIMELINE_STEP_MINUTES,
) -> list[TimelineCell]:
    """Клетки полосы дня мастера в границах часов салона.

    ``window`` — минуты от начала суток (начало, окончание). Границы задают
    только отображение: записи и смены вне окна не обрезаются и не меняются.
    Порядок проверок совпадает с лентой:
    занято → вне смены → перерыв → блокировка → нет данных → свободно.
    """
    shifts = day_report["work_intervals"]
    breaks = day_report["break_intervals"]
    blocks = day_report["blocked_intervals"]
    day = day_report["date"]
    window_start_minutes, window_end_minutes = timeline_window(window)
    step = timedelta(minutes=step_minutes)
    timezone_info = _branch_timezone(
        staff_id, shifts, breaks, blocks, appointments, target_slots
    )
    staff_shifts = _display_shifts(
        staff_id, day, display_shift_minutes, shifts, timezone_info
    )
    schedule_known = bool(staff_shifts)
    breaks_known = breaks is not None and day_report["breaks_complete"]
    blocks_known = blocks is not None and day_report["blocks_complete"]

    cells: list[TimelineCell] = []
    for index in range(
        timeline_cells(window_start_minutes, window_end_minutes, step_minutes=step_minutes)
    ):
        cell_start_minutes = window_start_minutes + index * step_minutes
        start = datetime.combine(day, time(), tzinfo=timezone_info) + timedelta(
            minutes=cell_start_minutes
        )
        end = start + step
        status = STATUS_UNKNOWN
        title_suffix: str | None = None

        overlaps_appointment = any(
            appointment.staff_id == staff_id
            and appointment.ends_at is not None
            and start < appointment.ends_at
            and appointment.starts_at < end
            for appointment in appointments
        )
        if overlaps_appointment:
            status = STATUS_BUSY
        elif schedule_known:
            inside_shift = any(
                shift_start <= start and end <= shift_end
                for shift_start, shift_end in staff_shifts
            )
            if not inside_shift:
                status = STATUS_OFF
            else:
                breaks_for_staff = (breaks or {}).get(staff_id, [])
                blocks_for_staff = (blocks or {}).get(staff_id, [])
                overlaps_break = breaks_known and any(
                    start < interval_end and interval_start < end
                    for interval_start, interval_end in breaks_for_staff
                )
                overlaps_block = blocks_known and any(
                    start < interval_end and interval_start < end
                    for interval_start, interval_end in blocks_for_staff
                )
                if overlaps_break:
                    status = STATUS_BREAK
                elif overlaps_block:
                    status = STATUS_BLOCKED
                elif not breaks_known or not blocks_known:
                    status = STATUS_UNKNOWN
                    title_suffix = TITLE_UNKNOWN_LIMITS
                elif free_intervals is not None and any(
                    free_start <= start and end <= free_end
                    for free_start, free_end in free_intervals.get(staff_id, [])
                ):
                    status = STATUS_FREE

        highlighted = status == STATUS_FREE and _highlighted(
            staff_id,
            start,
            end,
            target_slots,
            target_service_id,
            free_intervals,
        )
        title = f"{start:%H:%M}–{end:%H:%M} · {title_suffix or STATUS_TITLES[status]}"
        if highlighted:
            title += " · Подходит для выбранной услуги"
        cells.append(
            TimelineCell(
                start_minutes=cell_start_minutes,
                end_minutes=cell_start_minutes + step_minutes,
                status=status,
                label=STATUS_LABELS[status],
                title=title,
                highlighted=highlighted,
            )
        )
    return cells


def timeline_hour_labels(
    window: tuple[int, int] | None,
    *,
    step_minutes: int = TIMELINE_STEP_MINUTES,
) -> list[tuple[int, int]]:
    """Подписи часов оси: пары «номер колонки, час» для ленты и отчёта."""
    window_start_minutes, window_end_minutes = timeline_window(window)
    cells_per_hour = 60 // step_minutes
    first_hour = window_start_minutes // 60
    last_hour = -(-window_end_minutes // 60)
    return [
        ((hour - first_hour) * cells_per_hour + 1, hour)
        for hour in range(first_hour, min(last_hour, 24))
    ]


def free_intervals_by_staff(
    cells: Sequence[TimelineCell],
) -> list[tuple[int, int]]:
    """Непрерывные свободные интервалы из клеток: только подряд идущее «С»."""
    intervals: list[tuple[int, int]] = []
    start: int | None = None
    for cell in cells:
        if cell.status == STATUS_FREE:
            start = cell.start_minutes if start is None else start
            continue
        if start is not None:
            intervals.append((start, cell.start_minutes))
            start = None
    if start is not None and cells:
        intervals.append((start, cells[-1].end_minutes))
    return intervals


def format_minutes_span(start_minutes: int, end_minutes: int) -> str:
    """Интервал в минутах от полуночи в вид ``ЧЧ:ММ–ЧЧ:ММ``."""
    return f"{_clock(start_minutes)}–{_clock(end_minutes)}"


def _clock(minutes: int) -> str:
    hour, minute = divmod(int(minutes), 60)
    return f"{hour:02d}:{minute:02d}"


def branch_zone(timezone_name: str) -> ZoneInfo:
    """Часовой пояс филиала с понятной ошибкой на неизвестном имени."""
    try:
        return ZoneInfo(timezone_name)
    except Exception as exc:  # noqa: BLE001 - имя зоны приходит из API
        raise ValueError(
            f"Неизвестный часовой пояс филиала: {timezone_name!r}."
        ) from exc
