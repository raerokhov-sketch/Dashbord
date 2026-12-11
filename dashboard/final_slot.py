"""Финальный шаг: конкретное существующее окно для готового кандидата.

Модуль работает **после** того, как уже определены кандидат, услуга и
мастер (`dashboard/candidate_queue.py`). Он ничего не создаёт и не двигает:
берутся **только** уже существующие свободные интервалы из смен и записей
(`MasterDayLoad.free_intervals`), окна не дробятся и искусственные разрывы
не появляются.

Горизонт — **ровно три дня** (сегодня, завтра, послезавтра). Иное значение
отклоняется: молча расширять горизонт нельзя.

Норматив — существующий `records_quality.services_normative` (сумма
длительностей всех услуг записи у конкретного мастера). Окно подходит,
если его длительность не меньше норматива. Неизвестная длительность хотя бы
одной услуги → норматив не считается, кандидат попадает в «требует
уточнения»: время не выдумывается.

Конфликт с записями клиента проверяется **по пересечению времени** с любой
записью клиента этого дня (в том числе в другом зале). Запись в другом
направлении сама по себе окно не отменяет — иначе не сработал бы сценарий
«маникюр до/после окрашивания» (`dashboard/offer_eligibility.py` проверяет
целевое направление отдельно).

Если подходящего окна нет, кандидат остаётся в очереди со ``slot = None``;
сообщение и подсказка в этом случае не создаются (правило Stage 6).

Сеть не вызывается, файлы не читаются и не пишутся.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable, Iterable, Mapping, Sequence

from dashboard.candidate_queue import Candidate
from dashboard.load_check import MinuteInterval
from dashboard.records_quality import services_normative
from dashboard.service_timings import ServiceCatalog

# Горизонт новой логики: только три дня.
REQUIRED_HORIZON_DAYS = 3


class FinalSlotError(Exception):
    """Горизонт или входные данные не позволяют подобрать окно."""


NO_WINDOW_REASON = "нет свободного окна, куда помещается норматив услуги"
UNKNOWN_DURATION_REASON = "неизвестна длительность услуги: время не рассчитывается"
NO_CATALOG_REASON = "каталог таймингов недоступен: норматив не определяется"
MASTER_NO_SERVICE_REASON = "мастер не выполняет услугу из предложения"
NO_POSITIONS_REASON = "услуги прошлого визита неизвестны: норматив не определён"
CONFLICT_REASON = "окно пересекается по времени с записью клиента"


@dataclass(frozen=True)
class ClientBooking:
    """Запись клиента: интервал в минутах от местной полуночи филиала."""

    start_minutes: float
    end_minutes: float
    category: str = ""
    staff_name: str = ""
    label: str = ""

    @property
    def for_text(self) -> str:
        start = _clock(self.start_minutes)
        end = _clock(self.end_minutes)
        return f"{start}–{end}" + (f", {self.label}" if self.label else "")


def _clock(minutes: float) -> str:
    hour, rest = divmod(float(minutes), 60)
    minute = int(rest)
    second = round((rest - minute) * 60)
    if second:
        return f"{int(hour):02d}:{minute:02d}:{second:02d}"
    return f"{int(hour):02d}:{minute:02d}"


@dataclass(frozen=True)
class FinalSlot:
    """Существующее свободное окно, вмещающее норматив."""

    company_id: str
    staff_id: str
    staff_name: str
    day: date
    start_minutes: float
    end_minutes: float
    normative_minutes: float
    service_positions: tuple[tuple[str, int], ...] = ()
    source: str = "смены и записи YCLIENTS"

    @property
    def duration_minutes(self) -> float:
        return self.end_minutes - self.start_minutes

    @property
    def start(self) -> datetime:
        """Начало окна как дата-время (местное время филиала, без пояса)."""
        return datetime.combine(self.day, time.min) + timedelta(
            minutes=self.start_minutes
        )

    @property
    def end(self) -> datetime:
        return datetime.combine(self.day, time.min) + timedelta(
            minutes=self.end_minutes
        )

    @property
    def time_text(self) -> str:
        return f"{self.start:%d.%m %H:%M}–{self.end:%H:%M}"


@dataclass(frozen=True)
class SlotDecision:
    """Итог финального шага для одного кандидата."""

    candidate: Candidate
    slot: FinalSlot | None = None
    alternatives: tuple[FinalSlot, ...] = ()
    reason: str = ""

    @property
    def has_slot(self) -> bool:
        return self.slot is not None

    @property
    def needs_clarification(self) -> bool:
        return self.slot is None and self.reason in (
            UNKNOWN_DURATION_REASON,
            NO_CATALOG_REASON,
            NO_POSITIONS_REASON,
        )


@dataclass(frozen=True)
class FinalSlotResult:
    """Решения по всем кандидатам очереди."""

    company_id: str
    days: tuple[date, ...]
    decisions: tuple[SlotDecision, ...] = ()
    notices: tuple[str, ...] = ()

    @property
    def placed(self) -> tuple[SlotDecision, ...]:
        return tuple(item for item in self.decisions if item.has_slot)

    @property
    def unplaced(self) -> tuple[SlotDecision, ...]:
        """Кандидаты без окна: остаются в очереди, но без сообщения."""
        return tuple(item for item in self.decisions if not item.has_slot)

    def for_staff(
        self, staff_id: str, day: date | None = None
    ) -> tuple[SlotDecision, ...]:
        return tuple(
            item
            for item in self.decisions
            if item.candidate.staff_id == str(staff_id)
            and (day is None or item.candidate.day == day)
        )


def _overlaps(
    interval: MinuteInterval,
    bookings: Sequence[ClientBooking],
) -> ClientBooking | None:
    """Первая запись клиента, пересекающаяся с интервалом."""
    for booking in bookings:
        if interval.start_minutes < booking.end_minutes and (
            booking.start_minutes < interval.end_minutes
        ):
            return booking
    return None


def _positions(candidate: Candidate) -> tuple[dict[str, int] | None, str | None]:
    """Позиции услуг для норматива; ``None`` — считать нельзя."""
    if not candidate.service_positions:
        return None, NO_POSITIONS_REASON
    positions: dict[str, int] = {}
    for service_id, amount in candidate.service_positions:
        if amount is None or amount <= 0:
            return None, UNKNOWN_DURATION_REASON
        positions[service_id] = amount
    return positions, None


def match_final_slots(
    candidate: Candidate,
    *,
    company_id: str,
    free_intervals: Mapping[date, Sequence[MinuteInterval]] | None,
    timing_catalog: ServiceCatalog | None,
    client_bookings: Mapping[date, Sequence[ClientBooking]] | None = None,
    horizon_days: int = REQUIRED_HORIZON_DAYS,
    allow_alternative_days: bool = False,
) -> SlotDecision:
    """Подобрать существующее окно для одного кандидата.

    ``free_intervals`` — свободные интервалы мастера по дням (из
    `MasterDayLoad.free_intervals`, окна не создаются заново).
    ``client_bookings`` — записи клиента по дням: окно, пересекающееся с
    любой из них, не подходит (0.12).
    """
    if horizon_days != REQUIRED_HORIZON_DAYS:
        raise FinalSlotError(
            "Новая логика работает ровно на три дня: "
            f"получено horizon_days={horizon_days}."
        )

    positions, error = _positions(candidate)
    if error is not None:
        return SlotDecision(candidate=candidate, reason=error)

    if timing_catalog is None:
        return SlotDecision(candidate=candidate, reason=NO_CATALOG_REASON)

    if any(
        timing_catalog.timing_for(company_id, candidate.staff_id, service_id) is None
        for service_id in positions
    ):
        return SlotDecision(candidate=candidate, reason=MASTER_NO_SERVICE_REASON)

    normative = services_normative(
        company_id, candidate.staff_id, positions, timing_catalog
    )
    if normative.minutes is None:
        return SlotDecision(candidate=candidate, reason=UNKNOWN_DURATION_REASON)

    # Кандидат привязан к своему дню; другие дни — только по явному запросу.
    days = [candidate.day]
    if allow_alternative_days:
        days = [
            candidate.day + timedelta(days=offset)
            for offset in range(REQUIRED_HORIZON_DAYS)
            if offset > 0
        ]

    bookings_by_day = client_bookings or {}
    intervals_by_day = free_intervals or {}
    found: list[FinalSlot] = []
    conflict: str | None = None

    for day in days:
        for interval in intervals_by_day.get(day) or ():
            if interval.duration_minutes < normative.minutes:
                continue
            busy = _overlaps(interval, bookings_by_day.get(day) or ())
            if busy is not None:
                conflict = busy.for_text
                continue
            found.append(
                FinalSlot(
                    company_id=str(company_id),
                    staff_id=str(candidate.staff_id),
                    staff_name=candidate.staff_name,
                    day=day,
                    start_minutes=interval.start_minutes,
                    end_minutes=interval.end_minutes,
                    normative_minutes=float(normative.minutes),
                    service_positions=tuple(
                        (service_id, amount)
                        for service_id, amount in positions.items()
                    ),
                )
            )

    if not found:
        reason = NO_WINDOW_REASON
        if conflict is not None:
            reason = f"{CONFLICT_REASON} ({conflict})"
        return SlotDecision(candidate=candidate, reason=reason)

    # Основное окно — самое раннее; остальные сохраняются как варианты.
    found.sort(key=lambda item: (item.day, item.start_minutes))
    return SlotDecision(
        candidate=candidate,
        slot=found[0],
        alternatives=tuple(found[1:]),
    )


def match_queue_slots(
    candidates: Iterable[Candidate],
    *,
    company_id: str,
    windows: Mapping[tuple[date, str], Sequence[MinuteInterval]] | None,
    timing_catalog: ServiceCatalog | None,
    bookings_for: Callable[[Candidate], Sequence[ClientBooking]] | None = None,
    horizon_days: int = REQUIRED_HORIZON_DAYS,
    notices: Iterable[str] = (),
) -> FinalSlotResult:
    """Финальный шаг для всей очереди.

    ``windows`` — свободные интервалы по ключу ``(день, staff_id)``: обычно
    берутся из `MasterDayLoad.free_intervals` (ни один интервал не создаётся).
    ``bookings_for`` — записи клиента для конкретного кандидата (обычно уже
    в целевом направлении и по времени).
    """
    if horizon_days != REQUIRED_HORIZON_DAYS:
        raise FinalSlotError(
            "Новая логика работает ровно на три дня: "
            f"получено horizon_days={horizon_days}."
        )

    candidate_list = tuple(candidates)
    decisions: list[SlotDecision] = []
    for candidate in sorted(
        candidate_list,
        key=lambda item: (item.day, item.staff_id, item.client_key, item.category),
    ):
        key = (candidate.day, str(candidate.staff_id))
        day_windows = (windows or {}).get(key, ())
        bookings = tuple(bookings_for(candidate)) if bookings_for else ()
        decision = match_final_slots(
            candidate,
            company_id=company_id,
            free_intervals={candidate.day: day_windows},
            timing_catalog=timing_catalog,
            client_bookings={candidate.day: bookings},
            horizon_days=horizon_days,
        )
        decisions.append(decision)

    days = tuple(sorted({item.day for item in candidate_list}))
    return FinalSlotResult(
        company_id=str(company_id),
        days=days,
        decisions=tuple(decisions),
        notices=tuple(notices),
    )


def windows_from_master_load(
    master_load: object,
) -> dict[tuple[date, str], tuple[MinuteInterval, ...]]:
    """Свободные интервалы мастера по ключу ``(день, staff_id)``.

    Источник — уже посчитанные `MasterDayLoad.free_intervals`. Каждый интервал
    берётся как есть: ни склейки, ни дробления. Недостоверные строки
    (``free_intervals is None``) пропускаются — там «неизвестно», а не «пусто».
    """
    result: dict[tuple[date, str], tuple[MinuteInterval, ...]] = {}
    for row in getattr(master_load, "rows", ()) or ():
        intervals = getattr(row, "free_intervals", None)
        day = getattr(row, "day", None)
        staff_id = getattr(row, "staff_id", None)
        if intervals is None or day is None or staff_id is None:
            continue
        result[(day, str(staff_id))] = tuple(intervals)
    return result
