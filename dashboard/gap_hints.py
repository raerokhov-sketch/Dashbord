"""Подсказки по устранению коротких разрывов между записями мастера.

Модуль считает только точное примыкание записи к соседней и ничего не меняет в
YCLIENTS. Он не является вторым алгоритмом полезных переносов: существующая
функция `recommend_useful_moves` и её фильтры (целевые услуги, прирост
вместимости, шаг сетки) здесь не используются и не изменяются.

Разрыв ищется между соседними активными записями одного мастера внутри одного
рабочего интервала, если он больше нуля и не превышает 20 минут. «Подряд»
означает, что конец одной записи совпадает с началом следующей.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from dashboard.analytics import Appointment, TimeInterval
from dashboard.move_check import appointment_may_move
from dashboard.service_timings import normalize_identifier

MAX_GAP_MINUTES = 20

MOVE_EARLIER = "раньше"
MOVE_LATER = "позже"

DIRECTION_TITLES = {
    MOVE_EARLIER: "Сдвинуть раньше",
    MOVE_LATER: "Сдвинуть позже",
}

REASON_HINT = "Подсказка — проверить перерыв и согласовать с клиентом"
REASON_CHAIN = "Обе стороны разрыва — группы подряд: цепочки не двигаются"
REASON_SINGLE_BEFORE = (
    "Одиночная запись после группы подряд: сдвинуть раньше, вплотную к "
    "предыдущей"
)
REASON_SINGLE_AFTER = (
    "Одиночная запись перед группой подряд: сдвинуть позже, вплотную к "
    "следующей"
)
REASON_NOT_MOVABLE = "Запись нельзя переносить: началась или уже состоялась"

SCENARIO_TYPE_MAIN = "Основной сценарий"
SCENARIO_TYPE_ALTERNATIVE = "Альтернатива"

# Статус подсказки. Предварительный статус переносов её не скрывает.
STATUS_HINT = "Подсказка — ручная проверка"
HINT_CAUTION = "Подсказка — проверить перерыв и согласовать с клиентом"

GAP_HINTS_LIMIT = 20

# Явно известные блокировки и перерывы. Записи источник блокировками не
# подтверждает, поэтому сюда попадают только полученные интервалы занятости.
BlockedKind = tuple[str, list[TimeInterval]]


@dataclass(frozen=True)
class GapHint:
    staff_id: str
    staff_name: str
    day: Any
    gap_minutes: int
    direction: str
    record_id: str
    appointment_service: str
    old_start: datetime
    new_start: datetime
    duration_minutes: float
    before_record_ids: tuple[str, ...]
    after_record_ids: tuple[str, ...]
    before_group_size: int
    after_group_size: int
    reason: str
    scenario_type: str
    status: str


@dataclass(frozen=True)
class GapWarning:
    staff_id: str
    staff_name: str
    gap_minutes: int
    gap_start: datetime
    gap_end: datetime
    before_record_ids: tuple[str, ...]
    after_record_ids: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class GapHintCheck:
    day: Any
    timezone_name: str
    hints: tuple[GapHint, ...]
    warnings: tuple[GapWarning, ...]
    max_gap_minutes: int

    @property
    def notices(self) -> tuple[str, ...]:
        return (HINT_CAUTION,)


def gap_hint_notices(known_blocks: bool) -> tuple[str, ...]:
    """Предупреждения блока «Разрывы до 20 минут».

    При неизвестных перерывах/блокировках подсказка не скрывается: она
    показывается со статусом ручной проверки.
    """
    if known_blocks:
        return ()
    return (HINT_CAUTION,)


def build_gap_hints(
    *,
    day: Any,
    timezone_name: str,
    work_intervals: dict[str, list[TimeInterval]],
    break_intervals: dict[str, list[TimeInterval]],
    blocked_intervals: dict[str, list[TimeInterval]],
    appointments: Iterable[Appointment],
    denied_record_ids: Iterable[str] = (),
    technical_staff_ids: Iterable[str] = (),
    now: datetime,
    max_gap_minutes: int = MAX_GAP_MINUTES,
    limit: int = GAP_HINTS_LIMIT,
) -> GapHintCheck:
    """Найти короткие разрывы и предложить точное примыкание к соседу.

    Сетевых запросов нет: используются уже полученные смены, записи и
    длительности. Возвращаются только подсказки и предупреждения.
    """
    branch_tz = ZoneInfo(timezone_name)
    local_now = _to_branch_time(now, branch_tz)
    excluded_staff = _identifiers(technical_staff_ids)
    normalized_denied = _identifiers(denied_record_ids)
    appointment_list = list(appointments)

    by_staff: dict[str, list[Appointment]] = {}
    for appointment in appointment_list:
        staff_id = normalize_identifier(appointment.staff_id)
        if staff_id is None or staff_id in excluded_staff:
            continue
        by_staff.setdefault(staff_id, []).append(appointment)

    hints: list[GapHint] = []
    warnings: list[GapWarning] = []
    for staff_id, staff_appointments in by_staff.items():
        breaks = _local_intervals(break_intervals.get(staff_id), branch_tz)
        blocks = _local_intervals(blocked_intervals.get(staff_id), branch_tz)
        for window_start, window_end in _local_intervals(
            work_intervals.get(staff_id), branch_tz
        ):
            chain = _chain_interval(
                staff_appointments,
                window_start,
                window_end,
            )
            groups = _split_groups(chain)
            for group_index in range(len(groups) - 1):
                before_group = groups[group_index]
                after_group = groups[group_index + 1]
                gap_start = before_group[-1].ends_at
                gap_end = after_group[0].starts_at
                gap_minutes = (gap_end - gap_start).total_seconds() / 60
                if not 0 < gap_minutes <= max_gap_minutes:
                    continue
                staff_name = before_group[-1].staff_name

                if len(before_group) > 1 and len(after_group) > 1:
                    warnings.append(
                        GapWarning(
                            staff_id=staff_id,
                            staff_name=staff_name,
                            gap_minutes=int(gap_minutes),
                            gap_start=gap_start,
                            gap_end=gap_end,
                            before_record_ids=tuple(
                                item.record_id for item in before_group
                            ),
                            after_record_ids=tuple(
                                item.record_id for item in after_group
                            ),
                            reason=REASON_CHAIN,
                        )
                    )
                    continue

                directions: list[str] = []
                # «Перед разрывом группа, после — одиночная»: двигается
                # одиночная запись. Обе одиночные — оба варианта.
                if len(after_group) == 1 and len(before_group) > 1:
                    directions.append(MOVE_EARLIER)
                elif len(before_group) == 1 and len(after_group) == 1:
                    directions.extend((MOVE_EARLIER, MOVE_LATER))
                elif len(before_group) == 1 and len(after_group) > 1:
                    directions.append(MOVE_LATER)

                for direction in directions:
                    if direction == MOVE_EARLIER:
                        moved = after_group[0]
                        # Начало перемещаемой записи вплотную к концу
                        # предыдущей: new_start = конец предыдущей.
                        new_start = gap_start
                        reason = REASON_SINGLE_BEFORE
                        neighbour_ids = (before_group[-1].record_id,)
                    else:
                        moved = before_group[0]
                        # Конец перемещаемой записи вплотную к началу
                        # следующей: new_start = начало следующей − длительность.
                        duration = moved.duration_minutes
                        if duration is None:
                            continue
                        new_start = gap_end - timedelta(minutes=duration)
                        reason = REASON_SINGLE_AFTER
                        neighbour_ids = (after_group[0].record_id,)

                    if not _may_move(
                        moved,
                        now=local_now,
                        denied=normalized_denied,
                    ):
                        continue
                    # Сдвиг ровно на разрыв: 0 < |смещение| <= 20 минут.
                    shift_minutes = (
                        new_start - moved.starts_at
                    ).total_seconds() / 60
                    if not 0 < abs(shift_minutes) <= max_gap_minutes:
                        continue
                    if direction == MOVE_LATER and _starts_at_work_start(
                        moved, window_start
                    ):
                        # Запись в начале рабочего интервала (в т.ч. в момент
                        # открытия салона) позже не сдвигается.
                        continue
                    if not _fits_shift(
                        moved, new_start, (window_start, window_end)
                    ):
                        continue
                    if _is_blocked(moved, new_start, breaks, blocks):
                        continue
                    if _overlaps_appointments(
                        appointment_list,
                        moved,
                        new_start,
                        keep=neighbour_ids,
                    ):
                        continue
                    if new_start <= local_now:
                        continue

                    hints.append(
                        GapHint(
                            staff_id=staff_id,
                            staff_name=staff_name,
                            day=day,
                            gap_minutes=int(gap_minutes),
                            direction=direction,
                            record_id=moved.record_id,
                            appointment_service=", ".join(moved.service_names)
                            or ", ".join(moved.service_ids),
                            old_start=moved.starts_at,
                            new_start=new_start,
                            duration_minutes=float(moved.duration_minutes or 0),
                            before_record_ids=tuple(
                                item.record_id for item in before_group
                            ),
                            after_record_ids=tuple(
                                item.record_id for item in after_group
                            ),
                            before_group_size=len(before_group),
                            after_group_size=len(after_group),
                            reason=reason,
                            scenario_type=SCENARIO_TYPE_MAIN,
                            status=STATUS_HINT,
                        )
                    )

    selected = _select(hints, limit=limit)
    return GapHintCheck(
        day=day,
        timezone_name=timezone_name,
        hints=tuple(selected),
        warnings=tuple(warnings),
        max_gap_minutes=max_gap_minutes,
    )


def gap_hint_to_display(hint: GapHint) -> dict[str, Any]:
    return {
        "Мастер": hint.staff_name,
        "Разрыв, мин": hint.gap_minutes,
        "record_id": hint.record_id,
        "Перемещаемая услуга": hint.appointment_service,
        "Было": f"{hint.old_start:%H:%M}",
        "Станет": f"{hint.new_start:%H:%M}",
        "Направление": DIRECTION_TITLES[hint.direction],
        "Смещение, мин": _format_shift(hint.new_start - hint.old_start),
        "Длительность, мин": _format_minutes(hint.duration_minutes),
        "Тип": hint.scenario_type,
        "Статус": hint.status,
        "Причина подсказки": hint.reason,
    }


def gap_warning_to_display(warning: GapWarning) -> dict[str, Any]:
    return {
        "Мастер": warning.staff_name,
        "Разрыв, мин": warning.gap_minutes,
        "Разрыв": f"{warning.gap_start:%H:%M}–{warning.gap_end:%H:%M}",
        "Группа до": ", ".join(warning.before_record_ids),
        "Группа после": ", ".join(warning.after_record_ids),
        "Причина": warning.reason,
    }


def _chain_interval(
    staff_appointments: list[Appointment],
    window_start: datetime,
    window_end: datetime,
) -> list[Appointment]:
    """Активные записи интервала в порядке времени (дубли не дублируются).

    Начавшиеся, состоявшиеся, отменённые записи и неявки остаются в цепочке:
    они удерживают «подряд», но сами не переносятся.
    """
    chain: list[Appointment] = []
    seen: set[str] = set()
    for appointment in sorted(
        staff_appointments, key=lambda item: (item.starts_at, item.record_id)
    ):
        if appointment.ends_at is None:
            continue
        if appointment.record_id in seen:
            continue
        if (
            appointment.starts_at < window_start
            or appointment.ends_at > window_end
            or appointment.starts_at.date() != window_start.date()
        ):
            continue
        seen.add(appointment.record_id)
        chain.append(appointment)
    return chain


def _split_groups(chain: list[Appointment]) -> list[list[Appointment]]:
    """Разбить цепочку на группы, где конец одной = начало следующей."""
    groups: list[list[Appointment]] = []
    current: list[Appointment] = []
    for appointment in chain:
        if current and current[-1].ends_at == appointment.starts_at:
            current.append(appointment)
        else:
            if current:
                groups.append(current)
            current = [appointment]
    if current:
        groups.append(current)
    return groups


def _identifiers(values: Iterable[Any]) -> set[str]:
    return {
        identifier
        for value in values
        if (identifier := normalize_identifier(value)) is not None
    }


def _may_move(appointment: Appointment, *, now: datetime, denied: set[str]) -> bool:
    if normalize_identifier(appointment.record_id) in denied:
        return False
    return appointment_may_move(appointment, now=now)


def _fits_shift(
    appointment: Appointment,
    new_start: datetime,
    window: TimeInterval,
) -> bool:
    duration = appointment.duration_minutes
    if duration is None:
        return False
    window_start, window_end = window
    return window_start <= new_start and new_start + timedelta(
        minutes=duration
    ) <= window_end


def _starts_at_work_start(
    appointment: Appointment,
    window_start: datetime,
) -> bool:
    """Запись начинается в начале рабочего интервала (в т.ч. при открытии)."""
    return appointment.starts_at == window_start


def _is_blocked(
    appointment: Appointment,
    new_start: datetime,
    breaks: list[TimeInterval],
    blocks: list[TimeInterval],
) -> bool:
    duration = appointment.duration_minutes
    if duration is None:
        return True
    new_end = new_start + timedelta(minutes=duration)
    return any(
        new_start < busy_end and busy_start < new_end
        for busy_start, busy_end in [*breaks, *blocks]
    )


def _overlaps_appointments(
    appointments: list[Appointment],
    moved: Appointment,
    new_start: datetime,
    *,
    keep: tuple[str, ...] = (),
) -> bool:
    """Пересечения в новом интервале с записями помимо самой цепочки разрыва.

    Сдвиг ограничен найденным разрывом, поэтому единственное, с чем может
    совпасть перемещаемая запись, — соседи, к которым она примыкает. Их
    идентификаторы передаются в ``keep`` и не считаются пересечением.
    """
    duration = moved.duration_minutes
    if duration is None:
        return True
    new_end = new_start + timedelta(minutes=duration)
    staff_key = normalize_identifier(moved.staff_id)
    allowed = set(keep)
    for other in appointments:
        if other.record_id == moved.record_id or other.record_id in allowed:
            continue
        if normalize_identifier(other.staff_id) != staff_key:
            continue
        other_end = other.ends_at
        if other_end is None:
            return True
        if new_start < other_end and other.starts_at < new_end:
            return True
    return False


def _select(hints: list[GapHint], *, limit: int) -> list[GapHint]:
    """Отметить варианты, конкурирующие за одно и то же окно.

    Два направления одного разрыва относятся к разным записям и не являются
    конфликтом. «Альтернатива» возможна, только если перемещаемая запись уже
    предложена другим разрывом.
    """
    selected: list[GapHint] = []
    seen_records: set[str] = set()
    for hint in hints:
        taken = hint.record_id in seen_records
        if not taken:
            seen_records.add(hint.record_id)
        selected.append(
            GapHint(
                **{
                    **hint.__dict__,
                    "scenario_type": (
                        SCENARIO_TYPE_ALTERNATIVE if taken else SCENARIO_TYPE_MAIN
                    ),
                }
            )
        )
        if len(selected) >= limit:
            break
    return selected


def _local_intervals(
    intervals: list[TimeInterval] | None,
    branch_tz: ZoneInfo,
) -> list[TimeInterval]:
    if not intervals:
        return []
    return [
        (_to_branch_time(start, branch_tz), _to_branch_time(end, branch_tz))
        for start, end in intervals
    ]


def _to_branch_time(value: datetime, branch_tz: ZoneInfo) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=branch_tz)
    return value.astimezone(branch_tz)


def _format_shift(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes == 0:
        return "0"
    return f"{minutes:+d}"


def _format_minutes(value: float) -> str:
    return f"{value:g}".replace(".", ",")
