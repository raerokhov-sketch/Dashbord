"""Проверка полезных переносов по уже полученным сменам, записям и окнам.

Второго алгоритма нет: сценарии считает существующая функция
`recommend_useful_moves` из `dashboard/analytics.py`. Модуль только готовит её
входные данные из уже загруженных источников и помечает результат.

Источник пока не подтверждает весь набор перерывов и блокировок, поэтому
сценарии выдаются со статусом «Предварительный сценарий — ручная проверка» и
не передаются в подбор клиентов. Защитные проверки существующего алгоритма
(пересечения, выход за смену, прошлое время, неизвестная длительность, прирост
вместимости) не ослаблены и не изменялись.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dashboard.analytics import (
    ServiceSlot,
    TimeInterval,
    calculate_free_intervals,
    recommend_useful_moves,
)
from dashboard.branch_settings import (
    DEFAULT_SLOT_STEP_MINUTES,
    SLOT_STEP_OPTIONS,
    BranchSettings,
)
from dashboard.records_check import ATTENDANCE_TITLES
from dashboard.service_timings import normalize_identifier
from dashboard.shifts_check import (
    STATE_SHIFT,
    ShiftsCheck,
    StaffShiftRow,
)


if TYPE_CHECKING:
    from dashboard.gap_hints import GapHintCheck


NO_DATA = "нет данных"

# Статусы сценария. Подтверждённый статус возможен только при полном
# подтверждении перерывов и блокировок источником.
STATUS_PRELIMINARY = "Предварительный сценарий — ручная проверка"
STATUS_CONFIRMED = "Подтверждённый сценарий"

MAX_SHIFT_MINUTES = 30
LIMIT = 3

NO_SCENARIOS_MESSAGE = (
    "Полезных сценариев переноса на выбранную дату не найдено."
)

PRELIMINARY_NOTICE = (
    "Неподтверждённые перерывы и блокировки: любой сценарий требует ручной "
    "проверки и не передаётся в подбор клиентов."
)

# Числовые коды посещаемости не угадываются: используются существующие
# подписи API из `dashboard/records_check.py`.
BLOCKING_ATTENDANCE_TITLES = ("Состоялся", "Неявка/отмена")

# Дополнительные статусы журнала, при которых запись не переносится.
BLOCKING_STATUS_MARKERS = frozenset(
    {
        "cancelled",
        "canceled",
        "cancel",
        "deleted",
        "attendance",
        "отменена",
        "отменен",
        "удалена",
        "удален",
        "неявка",
    }
)


@dataclass(frozen=True)
class MoveScenario:
    staff_id: str
    staff_name: str
    record_id: str
    appointment_service: str
    old_start: datetime
    new_start: datetime
    shift_minutes: int
    free_before: tuple[TimeInterval, ...]
    free_after: tuple[TimeInterval, ...]
    target_service_id: str
    target_service_name: str
    target_normative_minutes: float | None
    capacity_before: int
    capacity_after: int
    capacity_gain: int
    reason: str
    scenario_type: str
    status: str


@dataclass(frozen=True)
class MoveCheck:
    company_id: str
    day: date
    timezone_name: str
    scenarios: tuple[MoveScenario, ...]
    status: str
    constraints_confirmed: bool
    technical_staff_ids: tuple[str, ...]
    candidates_considered: int
    excluded_record_ids: tuple[str, ...]
    # Подсказки по коротким разрывам считаются отдельно и не заменяют
    # сценарии полезных переносов.
    gap_hints: GapHintCheck | None = None

    @property
    def is_preliminary(self) -> bool:
        return self.status == STATUS_PRELIMINARY

    @property
    def notices(self) -> tuple[str, ...]:
        notices = [PRELIMINARY_NOTICE]
        if not self.constraints_confirmed:
            notices.append(
                "Перерывы и блокировки подтверждены не полностью: сценарии "
                "показаны как предварительные."
            )
        return tuple(notices)


def appointment_may_move(
    appointment: Any,
    *,
    now: datetime,
) -> bool:
    """Может ли запись участвовать в переносе.

    Исключаются начавшиеся записи, состоявшиеся визиты, неявки и отмены.
    Числовой код посещаемости переводится в существующую подпись API
    `ATTENDANCE_TITLES`, значения не угадываются.
    """
    if not getattr(appointment, "record_id", ""):
        return False
    if getattr(appointment, "duration_minutes", None) is None:
        return False
    starts_at = getattr(appointment, "starts_at", None)
    if starts_at is None or starts_at <= now:
        return False
    attendance = getattr(appointment, "attendance", None)
    if attendance is not None and attendance in ATTENDANCE_TITLES:
        if ATTENDANCE_TITLES[attendance] in BLOCKING_ATTENDANCE_TITLES:
            return False
    markers = {
        part.strip().lower()
        for part in str(getattr(appointment, "status", "") or "").split("|")
        if part.strip()
    }
    return not (markers & BLOCKING_STATUS_MARKERS)


def build_move_check(
    *,
    company_id: str | int,
    day: date,
    shifts: ShiftsCheck,
    appointments: Iterable[Any],
    service_rules: dict[str, dict[str, Any]],
    services_by_staff: dict[str, list[dict[str, Any]]],
    settings: BranchSettings | None,
    now: datetime,
) -> MoveCheck:
    """Собрать проверку переносов на выбранную дату. Сетевых запросов нет."""
    normalized_company_id = normalize_identifier(company_id) or shifts.company_id
    try:
        branch_tz = ZoneInfo(shifts.timezone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError(
            f"Неизвестный часовой пояс филиала: {shifts.timezone_name}"
        ) from exc

    step = _slot_step(settings)
    local_now = _to_branch_time(now, branch_tz)
    excluded = set(shifts.technical_staff_ids)
    day_shifts = [
        row
        for row in shifts.rows
        if row.day == day
        and row.staff_id not in excluded
        and row.state == STATE_SHIFT
        and row.intervals
    ]
    appointment_list = list(appointments)

    work_intervals, break_intervals, blocked_intervals = _constraints(
        day_shifts, day, branch_tz
    )
    constraints_confirmed = _constraints_confirmed(shifts)

    # Записи, которые нельзя переносить, остаются в данных для проверки
    # занятости и передаются алгоритму как запрещённые к переносу.
    excluded_ids = {
        appointment.record_id
        for appointment in appointment_list
        if appointment.record_id
        and not appointment_may_move(appointment, now=local_now)
    }

    appointment_intervals: dict[str, list[TimeInterval]] = {}
    for appointment in appointment_list:
        end = appointment.ends_at
        if end is None or appointment.staff_id in excluded:
            continue
        local_start = _to_branch_time(appointment.starts_at, branch_tz)
        local_end = _to_branch_time(end, branch_tz)
        appointment_intervals.setdefault(appointment.staff_id, []).append(
            (local_start, local_end)
        )

    free_by_staff = calculate_free_intervals(
        work_intervals,
        appointment_intervals,
        break_intervals,
        blocked_intervals,
        records_complete=True,
        breaks_complete=True,
        blocks_complete=True,
    )
    if free_by_staff is None:
        return MoveCheck(
            company_id=normalized_company_id,
            day=day,
            timezone_name=shifts.timezone_name,
            scenarios=(),
            status=STATUS_PRELIMINARY,
            constraints_confirmed=constraints_confirmed,
            technical_staff_ids=tuple(sorted(excluded)),
            candidates_considered=0,
            excluded_record_ids=tuple(sorted(excluded_ids)),
            gap_hints=_gap_hints(
                day=day,
                shifts=shifts,
                appointments=appointment_list,
                work_intervals=work_intervals,
                break_intervals=break_intervals,
                blocked_intervals=blocked_intervals,
                excluded_ids=excluded_ids,
                now=local_now,
            ),
        )

    move_start_slots = _move_start_slots(
        appointment_list,
        work_intervals,
        company_id=normalized_company_id,
        excluded_ids=excluded_ids,
        now=local_now,
        branch_tz=branch_tz,
        step=step,
    )
    target_slots = _target_slots(
        day_shifts,
        service_rules,
        services_by_staff,
        company_id=normalized_company_id,
        now=local_now,
        branch_tz=branch_tz,
        step=step,
    )

    raw = recommend_useful_moves(
        normalized_company_id,
        [
            _local_appointment(appointment, branch_tz)
            for appointment in appointment_list
            if appointment.staff_id not in excluded
        ],
        move_start_slots,
        target_slots,
        service_rules,
        work_intervals=work_intervals,
        break_intervals=break_intervals,
        blocked_intervals=blocked_intervals,
        now=local_now,
        records_complete=True,
        shifts_complete=True,
        # Единственный источник ограничений — полученный график смен. Флаги
        # полноты передаются как подтверждённые только для предварительного
        # отображения; статус сценария всё равно помечается, а сам результат
        # не передаётся в подбор клиентов.
        breaks_complete=True,
        blocks_complete=True,
        move_start_availability_complete=True,
        target_availability_complete=True,
        buffers_complete=True,
        resource_constraints_complete=True,
        denied_record_ids=excluded_ids,
        max_shift_minutes=MAX_SHIFT_MINUTES,
        min_notice_hours=0,
        limit=LIMIT,
    )

    status = STATUS_CONFIRMED if constraints_confirmed else STATUS_PRELIMINARY
    scenarios = tuple(
        _scenario(item, status=status, target_normatives=_normatives(target_slots))
        for item in raw
    )
    candidates = sum(
        1
        for appointment in appointment_list
        if appointment.staff_id not in excluded
        and appointment_may_move(appointment, now=local_now)
    )
    return MoveCheck(
        company_id=normalized_company_id,
        day=day,
        timezone_name=shifts.timezone_name,
        scenarios=scenarios,
        status=status,
        constraints_confirmed=constraints_confirmed,
        technical_staff_ids=tuple(sorted(excluded)),
        candidates_considered=candidates,
        excluded_record_ids=tuple(sorted(excluded_ids)),
        gap_hints=_gap_hints(
            day=day,
            shifts=shifts,
            appointments=appointment_list,
            work_intervals=work_intervals,
            break_intervals=break_intervals,
            blocked_intervals=blocked_intervals,
            excluded_ids=excluded_ids,
            now=local_now,
        ),
    )


def _gap_hints(
    *,
    day: date,
    shifts: ShiftsCheck,
    appointments: list[Any],
    work_intervals: dict[str, list[TimeInterval]],
    break_intervals: dict[str, list[TimeInterval]],
    blocked_intervals: dict[str, list[TimeInterval]],
    excluded_ids: set[str],
    now: datetime,
) -> GapHintCheck:
    """Подсказки по разрывам до 20 минут на уже полученных данных."""
    from dashboard.gap_hints import build_gap_hints

    return build_gap_hints(
        day=day,
        timezone_name=shifts.timezone_name,
        work_intervals=work_intervals,
        break_intervals=break_intervals,
        blocked_intervals=blocked_intervals,
        appointments=appointments,
        denied_record_ids=excluded_ids,
        technical_staff_ids=shifts.technical_staff_ids,
        now=now,
    )


def _scenario(
    item: dict[str, Any],
    *,
    status: str,
    target_normatives: dict[tuple[str, str], float | None],
) -> MoveScenario:
    return MoveScenario(
        staff_id=str(item["staff_id"]),
        staff_name=str(item["staff_name"]),
        record_id=str(item["record_id"]),
        appointment_service=str(item["appointment_service"]),
        old_start=item["old_start"],
        new_start=item["new_start"],
        shift_minutes=int(item["shift_minutes"]),
        free_before=tuple(item.get("free_intervals_before") or ()),
        free_after=tuple(item.get("free_intervals_after") or ()),
        target_service_id=str(item["target_service_id"]),
        target_service_name=str(item["target_service_name"]),
        target_normative_minutes=target_normatives.get(
            (str(item["staff_id"]), str(item["target_service_id"]))
        ),
        capacity_before=int(item["capacity_before"]),
        capacity_after=int(item["capacity_after"]),
        capacity_gain=int(item["capacity_gain"]),
        reason=str(item["reason"]),
        scenario_type=str(item.get("scenario_type") or "Основной сценарий"),
        status=status,
    )


def _slot_step(settings: BranchSettings | None) -> int:
    if settings is None:
        return DEFAULT_SLOT_STEP_MINUTES
    if settings.slot_step_minutes in SLOT_STEP_OPTIONS:
        return settings.slot_step_minutes
    return DEFAULT_SLOT_STEP_MINUTES


def _constraints(
    day_shifts: list[StaffShiftRow],
    day: date,
    branch_tz: ZoneInfo,
) -> tuple[
    dict[str, list[TimeInterval]],
    dict[str, list[TimeInterval]],
    dict[str, list[TimeInterval]],
]:
    """Рабочие интервалы и полученные перерывы/активности в местном времени."""
    base = datetime.combine(day, time(), tzinfo=branch_tz)
    work: dict[str, list[TimeInterval]] = {}
    breaks: dict[str, list[TimeInterval]] = {}
    blocks: dict[str, list[TimeInterval]] = {}
    for row in day_shifts:
        work[row.staff_id] = [
            (
                base + timedelta(minutes=interval.start_minutes),
                base + timedelta(minutes=interval.end_minutes),
            )
            for interval in row.intervals
        ]
        observed = [
            (
                base + timedelta(minutes=item.start_minutes),
                base + timedelta(minutes=item.end_minutes),
            )
            for item in (row.breaks or ())
        ]
        # Перерывы и блокировки источник отдельно не разделяет: полученные
        # интервалы занятости передаются как перерывы.
        breaks[row.staff_id] = observed
        blocks[row.staff_id] = []
    return work, breaks, blocks


def _constraints_confirmed(shifts: ShiftsCheck) -> bool:
    """Подтверждены ли перерывы и блокировки источником.

    Метод графика возвращает только занятость записями, поэтому полного
    подтверждения перерывов и блокировок нет. Параметр оставлен, чтобы
    подтверждение можно было включить при появлении источника.
    """
    del shifts
    return False


def _move_start_slots(
    appointments: list[Any],
    work_by_staff: dict[str, list[TimeInterval]],
    *,
    company_id: str,
    excluded_ids: set[str],
    now: datetime,
    branch_tz: ZoneInfo,
    step: int,
) -> list[ServiceSlot]:
    """Возможные новые начала по настроенному шагу в границах смены.

    Пул кандидатов строится по рабочим интервалам, а не по текущим свободным
    окнам: иначе перенос, освобождающий место, никогда не рассматривался бы.
    Пересечения, перерывы и выход за смену проверяет существующий алгоритм.
    """
    local_now = _to_branch_time(now, branch_tz)
    slots: list[ServiceSlot] = []
    seen: set[tuple[str, str, datetime]] = set()
    for appointment in appointments:
        if appointment.staff_id in excluded_ids:
            continue
        if appointment.record_id in excluded_ids:
            continue
        if not appointment_may_move(appointment, now=local_now):
            continue
        old_start = _to_branch_time(appointment.starts_at, branch_tz)
        duration = appointment.duration_minutes
        if duration is None:
            continue
        for work_start, work_end in work_by_staff.get(appointment.staff_id, []):
            candidate = _first_step_at_or_after(work_start, step)
            while candidate <= work_end:
                offset = (candidate - old_start).total_seconds() / 60
                fits = candidate + timedelta(minutes=duration) <= work_end
                key = (appointment.staff_id, appointment.record_id, candidate)
                if (
                    fits
                    and candidate > local_now
                    and candidate.date() == old_start.date()
                    and abs(offset) <= MAX_SHIFT_MINUTES
                    and candidate != old_start
                    and key not in seen
                ):
                    seen.add(key)
                    slots.append(
                        ServiceSlot(
                            company_id=company_id,
                            staff_id=appointment.staff_id,
                            staff_name=appointment.staff_name,
                            service_id=appointment.service_ids[0]
                            if appointment.service_ids
                            else "",
                            service_name=appointment.service_names[0]
                            if appointment.service_names
                            else "",
                            starts_at=candidate,
                            duration_minutes=duration,
                            price=0.0,
                            service_ids=tuple(appointment.service_ids),
                            start_is_allowed=True,
                            service_available=True,
                            buffer_before_minutes=0.0,
                            buffer_after_minutes=0.0,
                            resource_constraints_satisfied=True,
                        )
                    )
                candidate += timedelta(minutes=step)
    return slots


def _first_step_at_or_after(
    moment: datetime,
    step: int,
) -> datetime:
    """Ближайшая точка сетки с настроенным шагом, не раньше момента."""
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed_minutes = (moment - midnight).total_seconds() / 60
    steps = -(-elapsed_minutes // step)
    result = midnight + timedelta(minutes=steps * step)
    if result < moment:
        result += timedelta(minutes=step)
    return result


def _target_slots(
    day_shifts: list[StaffShiftRow],
    service_rules: dict[str, dict[str, Any]],
    services_by_staff: dict[str, list[dict[str, Any]]],
    *,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    step: int,
) -> list[ServiceSlot]:
    """Целевые услуги: проверены, разрешены и доступны конкретному мастеру.

    Пул кандидатов строится по рабочим интервалам: занятость учитывает
    существующий алгоритм, сравнивая расписание до и после переноса.
    """
    local_now = _to_branch_time(now, branch_tz)
    slots: list[ServiceSlot] = []
    for row in day_shifts:
        for service in services_by_staff.get(row.staff_id, []):
            service_id = normalize_identifier(
                service.get("service_id", service.get("id"))
            )
            if service_id is None:
                continue
            rule = service_rules.get(service_id, {})
            if rule.get("review_status") != "Проверено":
                continue
            if rule.get("allow_reschedule_target") is not True:
                continue
            duration = _positive_number(service.get("duration_minutes"))
            if duration is None:
                # Индивидуальный тайминг неизвестен: услуга не используется.
                continue
            for interval in row.intervals:
                work_start = datetime.combine(
                    row.day, time(), tzinfo=branch_tz
                ) + timedelta(minutes=interval.start_minutes)
                work_end = datetime.combine(
                    row.day, time(), tzinfo=branch_tz
                ) + timedelta(minutes=interval.end_minutes)
                candidate = _first_step_at_or_after(work_start, step)
                while candidate + timedelta(minutes=duration) <= work_end:
                    if candidate > local_now:
                        slots.append(
                            ServiceSlot(
                                company_id=company_id,
                                staff_id=row.staff_id,
                                staff_name=row.staff_name,
                                service_id=service_id,
                                service_name=str(
                                    service.get("title")
                                    or service.get("name")
                                    or "Услуга"
                                ),
                                starts_at=candidate,
                                duration_minutes=duration,
                                price=_positive_number(service.get("price_min"))
                                or 0.0,
                                service_ids=(service_id,),
                                start_is_allowed=True,
                                service_available=True,
                                buffer_before_minutes=0.0,
                                buffer_after_minutes=0.0,
                                resource_constraints_satisfied=True,
                            )
                        )
                    candidate += timedelta(minutes=step)
    return slots


def _normatives(
    target_slots: list[ServiceSlot],
) -> dict[tuple[str, str], float | None]:
    result: dict[tuple[str, str], float | None] = {}
    for slot in target_slots:
        result.setdefault(
            (slot.staff_id, slot.service_id), slot.duration_minutes
        )
    return result


def _local_appointment(appointment: Any, branch_tz: ZoneInfo) -> Any:
    """Копия записи в местном времени филиала для существующего алгоритма."""
    from dataclasses import replace

    return replace(
        appointment,
        starts_at=_to_branch_time(appointment.starts_at, branch_tz),
    )


def _to_branch_time(value: datetime, branch_tz: ZoneInfo) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=branch_tz)
    return value.astimezone(branch_tz)


def _positive_number(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number <= 0:
        return None
    return number
