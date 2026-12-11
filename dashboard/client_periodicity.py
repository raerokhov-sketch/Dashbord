"""Периодичность и предпочтения клиентов по готовой истории визитов.

Модуль только читает существующую SQLite-историю (`visit_history_records`)
через `VisitHistoryStore` и не выполняет сетевых запросов и не создаёт
задач/сообщений. По каждому `client_key` считаются:

- дата последнего визита;
- средний и медианный интервал между состоявшимися визитами (дни);
- число визитов за выбранный период;
- предпочитаемый мастер (по числу визитов);
- предпочитаемые категории услуг (по названию услуги);
- есть ли будущая запись (активная запись позже «сегодня»).

Сортировка клиентов — «сначала те, кто давно не приходил, но раньше
приходил регулярно и не имеет будущей записи».
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable

from dashboard.service_categories import group_sort_key, resolve_group
from dashboard.visit_history import (
    ALL_COMPANIES,
    ClientPage,
    ClientVisit,
    VisitHistoryStore,
)


@dataclass(frozen=True)
class ClientPeriodicity:
    """Периодичность и предпочтения одного клиента по телефону."""

    client_key: str
    client_name: str
    visit_count: int
    last_visit: date | None
    average_interval_days: float | None
    median_interval_days: float | None
    preferred_master_id: str | None
    preferred_master_name: str
    preferred_categories: tuple[str, ...]
    has_future_booking: bool
    days_since_last_visit: int | None

    @property
    def regular(self) -> bool:
        """Приходил регулярно: минимум два интервала между визитами."""
        return self.visit_count >= 3


def _parse_starts_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _intervals(dates_asc: list[date]) -> list[int]:
    return [
        (next_date - prior_date).days
        for prior_date, next_date in zip(dates_asc, dates_asc[1:])
    ]


def _median(values: list[int]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def _preferred_master(
    visits: list[ClientVisit],
) -> tuple[str | None, str]:
    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    for visit in visits:
        staff_id = visit.staff_id or visit.staff_name or "?"
        counts[staff_id] = counts.get(staff_id, 0) + 1
        names.setdefault(staff_id, visit.staff_name or "Мастер")
    if not counts:
        return None, ""
    best = max(counts, key=lambda key: (counts[key], -(len(key))))
    return (best if best != "?" else None), names[best]


def _preferred_categories(
    visits: list[ClientVisit],
    catalog: dict[str, str] | None = None,
) -> tuple[str, ...]:
    """Преобладающие укрупнённые категории услуг клиента.

    Категории сворачиваются в три направления и «Другое»
    (`dashboard.service_categories`), поэтому в отчёте нет детальных групп
    вроде «Маникюр» отдельно от «Педикюр». Визит учитывается в категории
    один раз, даже если в нём несколько услуг этой категории; количество
    услуги (`amount`) весит, как и раньше.
    """
    counts: dict[str, int] = {}
    for visit in visits:
        per_visit: dict[str, int] = {}
        for service in visit.services:
            if not isinstance(service, dict):
                continue
            group = resolve_group(
                service.get("service_id"), service.get("name"), catalog
            )
            amount = service.get("amount")
            weight = amount if isinstance(amount, int) and amount > 0 else 1
            per_visit[group] = max(per_visit.get(group, 0), weight)
        for group, weight in per_visit.items():
            counts[group] = counts.get(group, 0) + weight
    ordered = sorted(
        counts,
        key=lambda group: (-counts[group], group_sort_key(group)),
    )
    return tuple(ordered[:5])


def build_client_periodicity(
    visits: list[ClientVisit],
    client_key: str,
    *,
    client_name: str = "",
    now: datetime | None = None,
    has_future_booking: bool | None = None,
    catalog: dict[str, str] | None = None,
) -> ClientPeriodicity:
    """Собрать периодичность по списку состоявшихся визитов одного клиента.

    ``has_future_booking`` — признак будущей записи из хранилища. Его стоит
    передавать: визиты приходят только с ``attendance = 1``, поэтому активную
    будущую запись («Ожидание», «Подтверждена») в этом списке не видно.
    Без значения признак вычисляется по датам визитов, как раньше.
    """
    reference = now or datetime.now().astimezone()
    reference_date = reference.date()

    attended = [
        visit
        for visit in visits
        if _parse_starts_at(visit.starts_at) is not None
    ]
    attended.sort(
        key=lambda visit: _parse_starts_at(visit.starts_at) or datetime.min
    )

    future = [
        visit
        for visit in visits
        if (started := _parse_starts_at(visit.starts_at)) is not None
        and started.date() > reference_date
    ]

    dates = [
        (_parse_starts_at(visit.starts_at)).date()
        for visit in attended
    ]
    intervals = _intervals(dates)
    last_visit = dates[-1] if dates else None
    days_since = (
        (reference_date - last_visit).days if last_visit is not None else None
    )
    master_id, master_name = _preferred_master(attended)

    return ClientPeriodicity(
        client_key=client_key,
        client_name=client_name or "",
        visit_count=len(attended),
        last_visit=last_visit,
        average_interval_days=(
            round(sum(intervals) / len(intervals), 1) if intervals else None
        ),
        median_interval_days=(
            round(_median(intervals), 1) if _median(intervals) is not None else None
        ),
        preferred_master_id=master_id,
        preferred_master_name=master_name,
        preferred_categories=_preferred_categories(attended, catalog),
        has_future_booking=(
            has_future_booking if has_future_booking is not None else bool(future)
        ),
        days_since_last_visit=days_since,
    )


def load_client_periodicity(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    *,
    now: datetime | None = None,
) -> list[ClientPeriodicity]:
    """Периодичность всех клиентов по уже сохранённой истории.

    Читает группы по телефону и визиты каждого клиента из SQLite. Новых
    запросов к YCLIENTS нет.

    Поднимает всех клиентов в память — для интерфейса используйте
    `load_client_periodicity_page`, который читает только одну страницу.
    """
    groups = store.client_keys(ALL_COMPANIES, start_date, end_date)
    result: list[ClientPeriodicity] = []
    for group in groups:
        visits = store.client_key_visits(
            ALL_COMPANIES,
            group.client_key,
            start_date,
            end_date,
        )
        result.append(
            build_client_periodicity(
                visits,
                group.client_key,
                client_name=group.client_name,
                now=now,
            )
        )
    return result


def load_client_periodicity_page(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    *,
    branch: str | int | None = ALL_COMPANIES,
    limit: int = 50,
    offset: int = 0,
    search: str = "",
    now: datetime | None = None,
    catalog: dict[str, str] | None = None,
) -> tuple[list[ClientPeriodicity], ClientPage, dict[str, list[ClientVisit]]]:
    """Периодичность одной страницы клиентов вместе с их визитами.

    Страницу выбирает SQL (`LIMIT`/`OFFSET` + поиск по `client_key`), визиты
    берутся одним запросом на всю страницу. Весь список клиентов в память
    не поднимается; порядок уже задан запросом.

    Визиты клиента для расчёта периодичности объединяются по всем филиалам,
    как и раньше; ``branch`` сужает только сам список клиентов.
    """
    reference = now or datetime.now().astimezone()
    page = store.client_list(
        branch,
        start_date,
        end_date,
        limit=limit,
        offset=offset,
        search=search,
        today=reference.date(),
    )
    visits_by_key = store.client_key_visits_many(
        ALL_COMPANIES,
        [group.client_key for group in page.clients],
        start_date,
        end_date,
    )
    clients = [
        build_client_periodicity(
            visits_by_key.get(group.client_key, []),
            group.client_key,
            client_name=group.client_name,
            now=reference,
            catalog=catalog,
        )
        for group in page.clients
    ]
    return clients, page, visits_by_key


def sort_by_recency(
    clients: Iterable[ClientPeriodicity],
) -> list[ClientPeriodicity]:
    """Сначала давно не приходившие, но регулярные и без будущей записи.

    Порядок:
    1. без будущей записи и регулярные — по убыванию дней с последнего визита;
    2. без будущей записи, но нерегулярные;
    3. с будущей записью.
    Внутри групп — по убыванию дней с последнего визита.
    """
    def priority(item: ClientPeriodicity) -> tuple[int, int]:
        if item.has_future_booking:
            return (2, 0)
        if item.regular:
            return (0, -(item.days_since_last_visit or 0))
        return (1, -(item.days_since_last_visit or 0))

    return sorted(clients, key=lambda item: (priority(item), item.client_key))
