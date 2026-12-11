"""Очередь кандидатов: «кого пригласить» — от мастеров к клиентам.

Модуль идёт не от окон (как `dashboard/who_to_invite.py`), а от потребности
мастера: для каждого дня, в который мастеру нужны клиенты
(`dashboard.master_need.py`, ``has_need = True``), собирается очередь
кандидатов. Конкретное окно здесь **не выбирается** — это делает финальный
шаг (`dashboard/final_slot.py`).

Приоритеты, причины и стадия берутся из существующей проверенной логики
`dashboard/who_to_invite.py` (`_reasons`, `_client_stage`, `PRIORITY_*`,
`STAGE_ORDER`); своего расчёта приоритетов и медианы здесь нет.

Правила, влияющие на состав очереди:

* **Направления независимы.** Недавний визит в парикмахерский зал не
  блокирует маникюр: срок считается по медиане своего направления.
* **Конфликт — только в целевом направлении.** Существующая запись клиента
  на этот день в *другом* зале кандидата **не исключает** (иначе не сработал
  бы сценарий «маникюр до/после окрашивания»). Существующее правило
  `who_to_invite._occupied` (блокирует клиента на весь день) здесь
  **не используется**.
* **Кросс-зальное предложение** — только при ≥ 3 состоявшихся визитах в
  целевом направлении **и** подошедшем сроке по его медиане; приоритет —
  минимальный (`PRIORITY_RISK`). Если у основного мастера клиента в этот
  день есть потребность, кросс-зальное не предлагается: клиент идёт к нему.
* **Средний чек** отдельным агрегатом не считается: ``value_hints`` передаются
  только как подсказка ценности, отсутствие значения не блокирует клиента и
  не понижает приоритет.
* **Тип предложения** (`offer_type`) — вычисляемая метка: «возврат»,
  «напоминание», «доп. услуга», «кросс-зальное предложение».

Ручные решения из `dashboard/client_preferences.py` здесь **не применяются**:
их группировка («Стрижки», «Простое окрашивание», …) не совпадает с
укрупнёнными направлениями один к одному, а придумывать отображение нельзя.
Привязка к мастеру берётся из профиля (`affinity_status`, `main_master_id`) —
это проверенный источник.

Сеть не вызывается, файлы не читаются и не пишутся, входные объекты
не изменяются.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable, Iterable, Mapping

from dashboard.client_profiles import (
    CHURN_STOPPED,
    MIN_VISITS_FOR_AFFINITY,
    STATUS_PERSONAL,
    CategoryProfile,
    ClientProfile,
)
from dashboard.load_check import MinuteInterval
from dashboard.master_need import MasterNeed
from dashboard.service_categories import GROUP_OTHER
from dashboard.who_to_invite import (
    DUE_LEAD_DAYS,
    PRIORITY_AFTER_DISMISSAL,
    PRIORITY_DUE,
    PRIORITY_LONG_ABSENT,
    PRIORITY_PERSONAL,
    PRIORITY_RISK,
    PRIORITY_TITLES,
    STAGE_ORDER,
    STAGE_UNKNOWN,
    _client_stage,
    _former_master,
    _reasons,
)

# Минимум состоявшихся визитов в целевом направлении для кросс-зального
# предложения: «более двух», то есть минимум три.
CROSS_HALL_MIN_VISITS = 3

OFFER_RETURN = "возврат"
OFFER_REMINDER = "напоминание"
OFFER_EXTRA = "доп. услуга"
OFFER_CROSS_HALL = "кросс-зальное предложение"

OFFER_TYPES = (OFFER_RETURN, OFFER_REMINDER, OFFER_EXTRA, OFFER_CROSS_HALL)

# Почему кандидат не попал в очередь (диагностика).
SKIP_TARGET_BOOKING = "запись в целевом направлении на этот день"
SKIP_ELIGIBILITY = "не прошёл правила уместности"
SKIP_BOUND_OTHER_MASTER = "привязан к другому работающему мастеру"
SKIP_DUE_NOT_REACHED = "срок по медиане ещё не подошёл"
SKIP_NO_MEDIAN = "нет медианы по направлению"
SKIP_CROSS_TOO_FEW = "меньше трёх визитов в целевом направлении"

NO_MEDIAN_NOTE = (
    "Направления без медианы не предлагаются: срок не выдумывается."
)


@dataclass(frozen=True)
class Candidate:
    """Клиент, которому есть смысл предложить услугу направления у мастера."""

    client_key: str
    client_name: str
    category: str
    day: date
    staff_id: str
    staff_name: str
    priority: int
    reasons: tuple[str, ...]
    offer_type: str
    stage: str = STAGE_UNKNOWN
    expected_date: date | None = None
    due_gap_days: int | None = None
    service_ids: tuple[str, ...] = ()
    service_names: tuple[str, ...] = ()
    # Позиции услуг последнего визита направления: (service_id, amount).
    # ``amount is None`` означает недостоверное количество — норматив не
    # считается, кандидат помечается «требует уточнения».
    service_positions: tuple[tuple[str, int | None], ...] = ()
    cross_hall: bool = False
    personal: bool = False
    replacement_required: bool = False
    former_master: str = ""
    visit_count_in_direction: int = 0
    # Вспомогательный признак ценности; может отсутствовать.
    value_hint: float | None = None
    free_intervals: tuple[MinuteInterval, ...] = ()

    @property
    def priority_title(self) -> str:
        return PRIORITY_TITLES.get(self.priority, "")

    @property
    def stage_order(self) -> int:
        return STAGE_ORDER.get(self.stage, len(STAGE_ORDER))

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)

    @property
    def free_minutes(self) -> float:
        return sum(interval.duration_minutes for interval in self.free_intervals)


@dataclass(frozen=True)
class MasterDayQueue:
    """Очередь кандидатов одного мастера на один день."""

    day: date
    staff_id: str
    staff_name: str
    candidates: tuple[Candidate, ...] = ()
    skipped: tuple[tuple[str, int], ...] = ()

    @property
    def empty(self) -> bool:
        return not self.candidates

    def skip_count(self, reason: str) -> int:
        for text, count in self.skipped:
            if text == reason:
                return count
        return 0


@dataclass(frozen=True)
class CandidateQueue:
    """Очередь кандидатов на горизонте, по мастеру и дню."""

    company_id: str
    days: tuple[date, ...]
    items: tuple[MasterDayQueue, ...] = ()
    notices: tuple[str, ...] = ()

    @property
    def candidates(self) -> tuple[Candidate, ...]:
        return tuple(
            candidate for item in self.items for candidate in item.candidates
        )

    @property
    def masters_with_queue(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.staff_id for item in self.items))

    def for_day(self, day: date) -> tuple[MasterDayQueue, ...]:
        return tuple(item for item in self.items if item.day == day)

    def for_staff(
        self, staff_id: str, day: date | None = None
    ) -> tuple[Candidate, ...]:
        return tuple(
            candidate
            for item in self.items
            if item.staff_id == str(staff_id)
            and (day is None or item.day == day)
            for candidate in item.candidates
        )


def _primary_category(profile: ClientProfile) -> str | None:
    """Основное (самое частое) направление клиента; «Другое» не считается."""
    usable = [
        category
        for category in profile.categories
        if category.category != GROUP_OTHER
    ]
    if not usable:
        return None
    return max(usable, key=lambda item: (item.visit_count, item.category)).category


def _expected_date(category: CategoryProfile) -> date | None:
    if category.last_visit is None or category.median_interval_days is None:
        return None
    return category.last_visit + timedelta(days=round(category.median_interval_days))


def _due_on(category: CategoryProfile, day: date, lead_days: int) -> bool:
    """Подошёл ли срок по медиане направления к этому дню.

    Используется только для проверки уместности кросс-зального предложения;
    приоритеты и текст причин берутся из `who_to_invite._reasons`.
    """
    if category.visit_count < MIN_VISITS_FOR_AFFINITY:
        return False
    expected = _expected_date(category)
    if expected is None:
        return False
    return expected <= day + timedelta(days=lead_days)


def _target_booking_on(category: CategoryProfile, day: date) -> bool:
    """Запись клиента в этом направлении на этот день (подтверждённая/ожидание)."""
    bookings = category.confirmed_bookings + category.pending_bookings
    return any(booking.starts_at.date() == day for booking in bookings)


def _bound_to_other_master(category: CategoryProfile, staff_id: str) -> bool:
    """Клиент привязан к другому мастеру — чужому мастеру не предлагаем."""
    if category.affinity_status != STATUS_PERSONAL:
        return False
    main = category.main_master_id
    return main is not None and str(main) != str(staff_id)


def _priority_for_day(category: CategoryProfile, day: date, lead_days: int) -> int:
    reasons = _reasons(category, day, lead_days)
    return reasons[0].priority if reasons else PRIORITY_RISK


def _offer_type(category: CategoryProfile, day: date, *, cross_hall: bool) -> str:
    if cross_hall:
        return OFFER_CROSS_HALL
    if category.churn_status == CHURN_STOPPED:
        return OFFER_RETURN
    priority = _priority_for_day(category, day, DUE_LEAD_DAYS)
    if priority in (PRIORITY_DUE, PRIORITY_LONG_ABSENT, PRIORITY_AFTER_DISMISSAL):
        return OFFER_REMINDER
    return OFFER_EXTRA


def _service_ids(category: CategoryProfile) -> tuple[str, ...]:
    return tuple(
        item.service_id
        for item in category.last_services
        if item.service_id is not None
    )


def _service_names(category: CategoryProfile) -> tuple[str, ...]:
    return tuple(item.name for item in category.last_services if item.name)


def _service_positions(
    category: CategoryProfile,
) -> tuple[tuple[str, int | None], ...]:
    """Позиции услуг последнего визита: (service_id, amount).

    Повторные строки одной услуги сводятся по ``service_id``; количество
    недостоверной строки остаётся ``None``, и норматив тогда не считается.
    """
    positions: dict[str, int | None] = {}
    for item in category.last_services:
        if item.service_id is None:
            continue
        amount = 1 if item.amount is None else item.amount
        if item.service_id in positions:
            previous = positions[item.service_id]
            if previous is None or item.amount is None:
                positions[item.service_id] = None
            else:
                positions[item.service_id] = previous + amount
        elif item.amount is None:
            positions[item.service_id] = None
        else:
            positions[item.service_id] = item.amount
    return tuple(sorted(positions.items()))


def _assign_one_per_client(
    pending: Iterable[Candidate],
    taken: set[tuple[str, str]],
) -> list[Candidate]:
    """По одному кандидату на «клиент × направление» в дне.

    Порядок выбора: персональный клиент мастера, затем ID мастера и клиента.
    Повтор из другой категории не удаляется: другие направления проверяются
    независимо. ``taken`` изменяется на месте и общий для всего дня.
    """
    ordered = sorted(
        pending,
        key=lambda item: (
            0 if item.personal else 1,
            item.staff_id,
            item.client_key,
            item.category,
        ),
    )
    result: list[Candidate] = []
    for candidate in ordered:
        key = (candidate.client_key, candidate.category)
        if key in taken:
            continue
        taken.add(key)
        result.append(candidate)
    return result


def sort_candidates(candidates: Iterable[Candidate]) -> tuple[Candidate, ...]:
    """Порядок показа: стадия, приоритет, близость срока, клиент, направление."""
    return tuple(
        sorted(
            candidates,
            key=lambda item: (
                item.stage_order,
                item.priority,
                item.due_gap_days if item.due_gap_days is not None else 10**6,
                item.client_key,
                item.category,
            ),
        )
    )


def _build_one(
    *,
    need: MasterNeed,
    day: date,
    category: CategoryProfile,
    profile: ClientProfile,
    day_need_intervals: tuple[MinuteInterval, ...],
    day_need_staff_name: str,
    personal: bool,
    cross_hall: bool,
    reasons: tuple[str, ...],
    priority: int,
    value_hint: float | None,
) -> Candidate:
    expected = _expected_date(category)
    return Candidate(
        client_key=profile.client_key,
        client_name=profile.client_name,
        category=category.category,
        day=day,
        staff_id=str(need.staff_id),
        staff_name=day_need_staff_name,
        priority=priority,
        reasons=reasons,
        offer_type=_offer_type(category, day, cross_hall=cross_hall),
        stage=_client_stage(expected, day),
        expected_date=expected,
        due_gap_days=abs((day - expected).days) if expected is not None else None,
        service_ids=_service_ids(category),
        service_names=_service_names(category),
        service_positions=_service_positions(category),
        cross_hall=cross_hall,
        personal=personal,
        replacement_required=(
            category.churn_status == CHURN_STOPPED
            and bool(_former_master(category))
        ),
        former_master=(
            _former_master(category)
            if category.churn_status == CHURN_STOPPED
            else ""
        ),
        visit_count_in_direction=category.visit_count,
        value_hint=value_hint,
        free_intervals=tuple(day_need_intervals),
    )


def build_candidate_queue(
    needs: Iterable[MasterNeed],
    profiles: Iterable[ClientProfile],
    *,
    company_id: str,
    lead_days: int = DUE_LEAD_DAYS,
    value_hints: Mapping[tuple[str, str], float] | None = None,
    eligible: Callable[[Candidate], bool] | None = None,
    notices: Iterable[str] = (),
) -> CandidateQueue:
    """Собрать очередь кандидатов по потребностям мастеров.

    ``needs`` — результат `build_master_need` (по мастеру и дню).
    ``profiles`` — профили клиентов филиала.
    ``value_hints`` — необязательные подсказки ценности по
    ``(client_key, category)``; отсутствие не блокирует кандидата.
    ``eligible`` — необязательный фильтр уместности (правила Stage 4):
    отклонённые кандидаты не попадают в очередь, счётчик фиксируется.
    """
    need_list = tuple(needs)
    profile_list = tuple(profiles)
    hints = dict(value_hints or {})

    need_days: dict[tuple[date, str], MasterNeed] = {}
    for need in need_list:
        for day_need in need.day_needs:
            if day_need.has_need:
                need_days[(day_need.day, need.staff_id)] = need

    days = tuple(need_list[0].days) if need_list else ()
    notices_list = list(notices)
    any_no_median = False

    grouped: dict[tuple[date, str], list[Candidate]] = {}
    skips: dict[tuple[date, str], dict[str, int]] = {}
    # Дедупликация внутри пары «день × мастер»: у каждого мастера своя
    # очередь, поэтому второй мастер того же дня не остаётся без клиентов.
    taken: dict[tuple[date, str], set[tuple[str, str]]] = {}

    for (day, staff_id), need in sorted(
        need_days.items(), key=lambda item: (item[0][0], item[0][1])
    ):
        counters = skips.setdefault((day, staff_id), {})
        grouped.setdefault((day, staff_id), [])
        day_taken = taken.setdefault((day, staff_id), set())
        day_need = need.day_need(day)
        intervals = (
            tuple(day_need.free_intervals)
            if day_need is not None and day_need.free_intervals
            else ()
        )
        staff_name = day_need.staff_name if day_need is not None else ""

        pending: list[Candidate] = []
        for profile in sorted(profile_list, key=lambda item: item.client_key):
            for category in profile.categories:
                if category.category == GROUP_OTHER or category.last_visit is None:
                    continue
                reasons = _reasons(category, day, lead_days)
                if not reasons:
                    continue
                if _target_booking_on(category, day):
                    _bump(counters, SKIP_TARGET_BOOKING)
                    continue
                if _bound_to_other_master(category, staff_id):
                    _bump(counters, SKIP_BOUND_OTHER_MASTER)
                    continue

                primary = _primary_category(profile)
                cross_hall = primary is not None and category.category != primary
                if cross_hall:
                    if category.visit_count < CROSS_HALL_MIN_VISITS:
                        _bump(counters, SKIP_CROSS_TOO_FEW)
                        continue
                    if category.median_interval_days is None:
                        any_no_median = True
                        _bump(counters, SKIP_NO_MEDIAN)
                        continue
                    if not _due_on(category, day, lead_days):
                        _bump(counters, SKIP_DUE_NOT_REACHED)
                        continue

                personal = (
                    category.affinity_status == STATUS_PERSONAL
                    and category.main_master_id == str(staff_id)
                )
                priority = (
                    PRIORITY_RISK
                    if cross_hall
                    else _priority_for_day(category, day, lead_days)
                )
                texts = [item.text for item in reasons]
                if personal:
                    priority = PRIORITY_PERSONAL
                    texts.insert(
                        0,
                        "Персональный клиент мастера "
                        f"({category.share:.0%} последних визитов)",
                    )
                candidate = _build_one(
                    need=need,
                    day=day,
                    category=category,
                    profile=profile,
                    day_need_intervals=intervals,
                    day_need_staff_name=staff_name,
                    personal=personal,
                    cross_hall=cross_hall,
                    reasons=tuple(texts),
                    priority=priority,
                    value_hint=hints.get((profile.client_key, category.category)),
                )

                if eligible is not None and not eligible(candidate):
                    _bump(counters, SKIP_ELIGIBILITY)
                    continue
                pending.append(candidate)

        grouped[(day, staff_id)].extend(_assign_one_per_client(pending, day_taken))

    items: list[MasterDayQueue] = []
    for key in sorted(grouped, key=lambda item: (item[0], item[1])):
        day, staff_id = key
        need = need_days[key]
        day_need = need.day_need(day)
        items.append(
            MasterDayQueue(
                day=day,
                staff_id=staff_id,
                staff_name=day_need.staff_name if day_need else "",
                candidates=sort_candidates(grouped[key]),
                skipped=tuple(sorted(skips[key].items())),
            )
        )

    if any_no_median:
        notices_list.append(NO_MEDIAN_NOTE)

    return CandidateQueue(
        company_id=str(company_id),
        days=days,
        items=tuple(items),
        notices=tuple(notices_list),
    )


def _bump(counter: dict[str, int], reason: str) -> None:
    counter[reason] = counter.get(reason, 0) + 1
