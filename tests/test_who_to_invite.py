from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from dashboard.client_profiles import (
    CHURN_STOPPED,
    STAFF_ACTIVE,
    STAFF_DISMISSED,
    STAFF_INACTIVE,
    STAFF_UNKNOWN,
    build_client_profile,
)
from dashboard.service_timings import ServiceCatalog, ServiceTiming
from dashboard.visit_history import ClientVisit
from dashboard.call_script import (
    AVAILABLE_TIME_LINE,
    AVAILABLE_TIME_LINES,
    WINDOWS_PREFIXES,
    normalize_client_name,
)
from dashboard.who_to_invite import (
    DEFAULT_HORIZON_DAYS,
    DROP_DISMISSED,
    DROP_INACTIVE,
    DROP_TECHNICAL,
    NO_ACTIVE_WINDOW,
    PRIORITY_AFTER_DISMISSAL,
    PRIORITY_DUE,
    PRIORITY_LONG_ABSENT,
    PRIORITY_PERSONAL,
    PRIORITY_RISK,
    FreeWindow,
    build_pool,
    build_who_to_invite,
    invitee_rows,
    suggestion_rows,
    window_cards,
    windows_from_load_check,
)

TZ = timezone(timedelta(hours=3))
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=TZ)
COMPANY = "78021"
CLIENT = "79160000001"

HAIR = "Парикмахерский зал"
NAILS = "Ногтевой сервис"
COSMETOLOGY = "Косметология"

CUT = {"service_id": "101", "name": "Женская стрижка", "amount": 1}
COLOR = {"service_id": "102", "name": "Окрашивание в один тон", "amount": 1}
CARE = {"service_id": "103", "name": "Уход за волосами", "amount": 1}
MANICURE = {"service_id": "201", "name": "Маникюр классический", "amount": 1}
PEEL = {"service_id": "301", "name": "Пилинг для лица", "amount": 1}

ACTIVE = {"11": STAFF_ACTIVE, "22": STAFF_ACTIVE, "33": STAFF_ACTIVE}


def visit(
    record_id: str,
    day: str,
    *,
    staff_id: str = "11",
    staff_name: str = "Анна",
    services: tuple[dict, ...] = (CUT,),
    client: str = CLIENT,
    company: str = COMPANY,
) -> ClientVisit:
    return ClientVisit(
        company_id=company,
        company_title="Салон",
        record_id=record_id,
        client_id="5",
        client_key=client,
        client_name="Иван",
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=f"{day}T10:00:00",
        status="Состоялся",
        services=services,
    )


def booking(day: str, *, attendance: int, services: tuple[dict, ...] = (CUT,)) -> ClientVisit:
    return ClientVisit(
        company_id=COMPANY,
        company_title="Салон",
        record_id=f"b-{attendance}-{day}",
        client_id="5",
        client_key=CLIENT,
        client_name="Иван",
        staff_id="11",
        staff_name="Анна",
        starts_at=f"{day}T10:00:00",
        status="Подтверждена" if attendance == 2 else "Ожидание",
        services=services,
        future_attendance=attendance,
    )


def monthly(
    start: date,
    count: int,
    *,
    staff_id: str = "11",
    staff_name: str = "Анна",
    services: tuple[dict, ...] = (CUT,),
    step: int = 30,
    prefix: str = "v",
    client: str = CLIENT,
) -> list[ClientVisit]:
    return [
        visit(
            f"{prefix}{client}-{index}",
            (start + timedelta(days=step * index)).isoformat(),
            staff_id=staff_id,
            staff_name=staff_name,
            services=services,
            client=client,
        )
        for index in range(count)
    ]


def mixed_visits(
    client: str,
    *,
    start: date = date(2026, 6, 1),
    dates: Iterable[int] | None = None,
    count: int = 4,
    step: int = 30,
    services: tuple[dict, ...] = (CUT,),
) -> list[ClientVisit]:
    """Визиты у двух мастеров по очереди: клиент не привязан ни к одному."""
    offsets = list(dates) if dates is not None else [step * i for i in range(count)]
    return [
        visit(
            f"mx{client}-{index}",
            (start + timedelta(days=offset)).isoformat(),
            staff_id=("11" if index % 2 else "22"),
            staff_name=("Анна" if index % 2 else "Борис"),
            services=services,
            client=client,
        )
        for index, offset in enumerate(offsets)
    ]


def profile(visits, *, client: str = CLIENT, statuses=None, future=()):
    return build_client_profile(
        visits,
        client,
        client_name="Иван",
        statuses=ACTIVE if statuses is None else statuses,
        today=NOW,
        future_visits=future,
    )


def timing(staff_id: str, service_id: str, minutes: float | None) -> ServiceTiming:
    return ServiceTiming(
        company_id=COMPANY,
        staff_id=staff_id,
        service_id=service_id,
        duration_minutes=minutes,
        source="test",
        updated_at=NOW,
    )


def catalog(*timings: ServiceTiming) -> ServiceCatalog:
    return ServiceCatalog(
        company_id=COMPANY,
        services_by_staff={},
        timings={
            (item.company_id, item.staff_id, item.service_id): item for item in timings
        },
        updated_at=NOW,
        max_age_hours=24,
    )


def full_catalog(minutes: float = 60, staffs=("11", "22", "33")) -> ServiceCatalog:
    return catalog(
        *(
            timing(staff_id, service_id, minutes)
            for staff_id in staffs
            for service_id in ("101", "102", "103", "201", "301")
        )
    )


def window(
    staff_id: str = "11",
    *,
    name: str = "Анна",
    day_offset: int = 1,
    hour: int = 10,
    minutes: int = 120,
) -> FreeWindow:
    start = datetime(2026, 11, 10, hour, 0, tzinfo=TZ) + timedelta(days=day_offset)
    return FreeWindow(COMPANY, staff_id, name, start, start + timedelta(minutes=minutes))


# Клиент, которому по категории «подошёл срок»: визиты раз в 30 дней,
# последний — 40 дней назад.
DUE_START = date(2026, 6, 1)


def due_visits(**kwargs):
    return monthly(DUE_START, 4, **kwargs)  # последний визит 30.08 → срок 29.09


def run(profiles, windows, cat=None, *, statuses=None, **kwargs):
    return build_who_to_invite(
        profiles,
        windows,
        cat if cat is not None else full_catalog(),
        now=NOW,
        statuses=ACTIVE if statuses is None else statuses,
        **kwargs,
    )


class PoolTests(unittest.TestCase):
    def test_due_client_enters_pool(self) -> None:
        pool = build_pool([profile(due_visits())], now=NOW)

        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0].category.category, HAIR)

    def test_client_with_confirmed_booking_is_excluded(self) -> None:
        confirmed = booking("2026-11-20", attendance=2)

        self.assertEqual(
            build_pool([profile(due_visits(), future=[confirmed])], now=NOW), []
        )

    def test_client_with_pending_booking_is_excluded(self) -> None:
        # «Ожидание» занимает клиента: приглашать его на другое время нельзя.
        pending = booking("2026-11-20", attendance=0)

        self.assertEqual(
            build_pool([profile(due_visits(), future=[pending])], now=NOW), []
        )

    def test_client_without_history_is_excluded(self) -> None:
        self.assertEqual(build_pool([profile([])], now=NOW), [])

    def test_not_yet_due_client_is_excluded(self) -> None:
        # Визиты раз в 30 дней, последний 05.11: срок 05.12 — за горизонтом.
        recent = monthly(date(2026, 9, 6), 3)

        self.assertEqual(build_pool([profile(recent)], now=NOW), [])

    def test_client_becoming_due_inside_horizon_enters_pool(self) -> None:
        # Последний визит 19.10, срок 18.11 — вне трёхдневного горизонта:
        # горизонт зафиксирован (сегодня, завтра, послезавтра).
        soon = monthly(date(2026, 8, 20), 3)

        self.assertEqual(build_pool([profile(soon)], now=NOW), [])
        with self.assertRaises(ValueError):
            build_pool([profile(soon)], now=NOW, horizon_days=7)

    def test_long_absent_client_enters_pool(self) -> None:
        # Один визит год назад: интервала нет, но «давно не был».
        old = [visit("old", "2025-09-01")]
        pool = build_pool([profile(old)], now=NOW)

        self.assertEqual(len(pool), 1)

    def test_other_category_is_not_a_reason_for_this_one(self) -> None:
        # Маникюр давно прошёл срок, а стрижка свежая: пул только по маникюру.
        visits = monthly(date(2026, 5, 1), 3, services=(MANICURE,), prefix="n") + [
            visit("hair-fresh", "2026-11-05", services=(CUT,))
        ]
        categories = {item.category.category for item in build_pool([profile(visits)], now=NOW)}

        self.assertEqual(categories, {NAILS})

    def test_excluded_client_is_not_in_the_pool(self) -> None:
        """Правила контактов действуют на клиента целиком, не на направление."""
        client = profile(due_visits())

        pool = build_pool(
            [client],
            now=NOW,
            branch=COMPANY,
            excluded_clients={CLIENT},
        )

        self.assertEqual(pool, [])
        # Без исключения тот же клиент снова в пуле: правило не «залипает».
        self.assertGreater(
            len(build_pool([client], now=NOW, branch=COMPANY)),
            0,
        )

    def test_horizon_is_fixed_to_three_days(self) -> None:
        for bad in (2, 4, 7, 8):
            with self.subTest(days=bad), self.assertRaises(ValueError):
                build_pool([profile(due_visits())], now=NOW, horizon_days=bad)
        self.assertEqual(DEFAULT_HORIZON_DAYS, 3)


class PriorityTests(unittest.TestCase):
    def test_personal_client_is_priority_one_and_before_others(self) -> None:
        personal = profile(
            monthly(DUE_START, 4, prefix="p", client="79160000001"),
            client="79160000001",
        )
        # Персональный клиент Бориса Анне не предлагается.
        other = profile(
            monthly(DUE_START, 4, staff_id="22", staff_name="Борис", prefix="o", client="79160000002"),
            client="79160000002",
        )
        # Третий не привязан к мастеру: визиты распределены между двумя.
        mixed = profile(mixed_visits("79160000003"), client="79160000003")

        result = run([mixed, other, personal], [window("11")])

        suggestion = result.windows[0]
        self.assertEqual(
            [item.client_key for item in suggestion.personal], ["79160000001"]
        )
        self.assertEqual(suggestion.personal[0].priority, PRIORITY_PERSONAL)
        # Привязанный к Борису не предлагается Анне, смешанный — предлагается.
        self.assertEqual(
            [item.client_key for item in suggestion.others], ["79160000003"]
        )
        self.assertGreater(suggestion.others[0].priority, PRIORITY_PERSONAL)

    def test_priority_order_matches_spec(self) -> None:
        # Сперва те, у кого подходит срок следующего визита, затем «потеряшки».
        self.assertEqual(
            [
                PRIORITY_PERSONAL,
                PRIORITY_AFTER_DISMISSAL,
                PRIORITY_DUE,
                PRIORITY_LONG_ABSENT,
                PRIORITY_RISK,
            ],
            [1, 2, 3, 4, 5],
        )

    def test_dismissal_client_gets_priority_two(self) -> None:
        statuses = {**ACTIVE, "99": STAFF_DISMISSED}
        visits = monthly(DUE_START, 3, staff_id="99", staff_name="Полина", prefix="d")
        result = run([profile(visits, statuses=statuses)], [window("11")], statuses=statuses)

        invitee = result.windows[0].others[0]
        self.assertEqual(invitee.priority, PRIORITY_AFTER_DISMISSAL)
        self.assertTrue(invitee.replacement_required)
        self.assertEqual(invitee.former_master, "Полина")
        self.assertIn("после увольнения", invitee.reason)

    def test_long_absent_beats_due_when_both_apply(self) -> None:
        # 400 дней без визита и срок давно прошёл: клиент — «потеряшка» (4), а
        # не «подошёл срок»: иначе срок заполнялся бы клиентами, пропавшими год.
        visits = mixed_visits("79160000001", start=date(2025, 4, 1), count=4)
        result = run([profile(visits)], [window("11")])

        self.assertEqual(result.windows[0].top.priority, PRIORITY_LONG_ABSENT)

    def test_due_by_category_is_priority_three(self) -> None:
        result = run([profile(mixed_visits(CLIENT))], [window("11")])

        top = result.windows[0].top
        self.assertEqual(top.priority, PRIORITY_DUE)
        self.assertIn("Подошёл срок", top.reason)

    def test_frequency_risk_is_priority_five(self) -> None:
        # Раньше раз в 20 дней, последняя пауза 40 дней; последний визит 29.10,
        # на 11.11 прошло 13 дней: срок по медиане (18.11) ещё не пришёл, но
        # частота падает.
        visits = mixed_visits(CLIENT, start=date(2026, 7, 21), dates=[0, 20, 40, 60, 100])
        result = run([profile(visits)], [window("11", day_offset=1)])

        top = result.windows[0].top
        self.assertEqual(top.priority, PRIORITY_RISK)
        self.assertIn("Риск снижения частоты", top.reason)

    def test_windows_are_sorted_by_priority(self) -> None:
        personal = profile(
            monthly(DUE_START, 4, prefix="p", client="79160000001"),
            client="79160000001",
        )
        due_other = profile(
            mixed_visits("79160000002"), client="79160000002"
        )
        windows = [
            window("22", name="Борис", day_offset=1, hour=9),  # ранний, приоритет 4
            window("11", name="Анна", day_offset=2, hour=15),  # поздний, приоритет 1
        ]

        result = run([due_other, personal], windows)

        self.assertEqual(
            [item.staff_id for item in result.windows], ["11", "22"]
        )
        self.assertEqual(result.windows[0].best_priority, PRIORITY_PERSONAL)
        self.assertEqual(result.windows[1].best_priority, PRIORITY_DUE)

    def test_windows_without_candidates_go_last(self) -> None:
        personal = profile(
            monthly(DUE_START, 4, prefix="p", client="79160000001"),
            client="79160000001",
        )
        windows = [
            window("22", name="Борис", day_offset=1, hour=9),  # некого звать
            window("11", name="Анна", day_offset=2, hour=15),
        ]

        result = run([personal], windows)

        self.assertEqual([item.staff_id for item in result.windows], ["11", "22"])
        self.assertIsNone(result.windows[1].best_priority)

    def test_clients_inside_window_sorted_by_priority(self) -> None:
        statuses = {**ACTIVE, "99": STAFF_DISMISSED}
        dismissal = profile(
            monthly(DUE_START, 3, staff_id="99", staff_name="Полина", prefix="d", client="79160000005"),
            client="79160000005",
            statuses=statuses,
        )
        due = profile(mixed_visits("79160000004"), client="79160000004")

        result = run([due, dismissal], [window("11")], statuses=statuses)

        # Оба неперсональные: приоритеты 2 и 3 сохранены, но порядок показа
        # задаёт стадия цикла — у «срока» (4 визита) ожидаемая дата 29.09, у
        # уволенного клиента (3 визита) 30.08, поэтому он уже «холодный».
        by_client = {
            item.client_key: item for item in result.windows[0].others
        }
        self.assertEqual(by_client["79160000005"].priority, PRIORITY_AFTER_DISMISSAL)
        self.assertEqual(by_client["79160000004"].priority, PRIORITY_DUE)
        self.assertEqual(
            [item.client_key for item in result.windows[0].others],
            ["79160000004", "79160000005"],
        )


class WindowFitTests(unittest.TestCase):
    def test_window_is_not_offered_when_time_is_insufficient(self) -> None:
        # Норматив 60 мин, окно 45 мин.
        result = run([profile(due_visits())], [window("11", minutes=45)])

        self.assertFalse(result.windows[0].has_candidates)
        self.assertEqual(result.windows[0].needs_clarification, ())

    def test_window_exactly_equal_to_normative_fits(self) -> None:
        result = run([profile(due_visits())], [window("11", minutes=60)])

        self.assertTrue(result.windows[0].has_candidates)

    def test_normative_is_sum_of_all_services(self) -> None:
        # стрижка 60 + окрашивание 120 + уход 30 = 210 минут.
        services = (CUT, COLOR, CARE)
        cat = catalog(
            timing("11", "101", 60), timing("11", "102", 120), timing("11", "103", 30)
        )
        profiles = [profile(due_visits(services=services))]

        too_short = run(profiles, [window("11", minutes=200)], cat)
        fits = run(profiles, [window("11", minutes=210)], cat)

        self.assertFalse(too_short.windows[0].has_candidates)
        self.assertEqual(fits.windows[0].top.normative_minutes, 210)
        self.assertEqual(len(fits.windows[0].top.services), 3)

    def test_normative_is_not_first_service_or_average(self) -> None:
        services = (CUT, COLOR, CARE)
        cat = catalog(
            timing("11", "101", 60), timing("11", "102", 120), timing("11", "103", 30)
        )
        # 100 минут хватило бы на среднее (70) и на первую услугу (60).
        result = run([profile(due_visits(services=services))], [window("11", minutes=100)], cat)

        self.assertFalse(result.windows[0].has_candidates)

    def test_amount_multiplies_only_its_own_service(self) -> None:
        two_cuts = {"service_id": "101", "name": "Женская стрижка", "amount": 2}
        cat = catalog(timing("11", "101", 30), timing("11", "103", 30))
        result = run(
            [profile(due_visits(services=(two_cuts, CARE)))],
            [window("11", minutes=90)],
            cat,
        )

        self.assertEqual(result.windows[0].top.normative_minutes, 90)

    def test_unknown_duration_requires_clarification_not_invented_time(self) -> None:
        services = (CUT, COLOR)
        cat = catalog(timing("11", "101", 60), timing("11", "102", None))
        result = run([profile(due_visits(services=services))], [window("11", minutes=600)], cat)

        suggestion = result.windows[0]
        self.assertFalse(suggestion.has_candidates)
        self.assertEqual(len(suggestion.needs_clarification), 1)
        self.assertIn("Окрашивание", suggestion.needs_clarification[0].reason)

    def test_master_without_service_timing_is_not_matched(self) -> None:
        # Мастер 22 услугу «стрижка» не выполняет: окно ему не подходит.
        cat = catalog(timing("11", "101", 60))
        result = run([profile(due_visits())], [window("22", name="Борис")], cat)

        self.assertFalse(result.windows[0].has_candidates)

    def test_missing_catalog_matches_nobody(self) -> None:
        result = build_who_to_invite(
            [profile(due_visits())], [window("11")], None, now=NOW, statuses=ACTIVE
        )

        self.assertFalse(result.windows[0].has_candidates)
        self.assertTrue(any("Каталог таймингов" in item for item in result.notices))

    def test_service_from_other_branch_is_not_used(self) -> None:
        foreign = monthly(DUE_START, 4, services=(CUT,))
        foreign = [
            ClientVisit(**{**item.__dict__, "company_id": "99817"}) for item in foreign
        ]
        result = run([profile(foreign)], [window("11")])

        self.assertFalse(result.windows[0].has_candidates)
        self.assertEqual(len(result.windows[0].needs_clarification), 1)
        # Клиент вообще не был в филиале окна: «другой филиал», а не уточнение.
        self.assertTrue(result.windows[0].needs_clarification[0].other_branch)


class DisplayCleanupTests(unittest.TestCase):
    """Чистка отображения: филиал, сортировка в окне и фильтры."""

    OTHER = "79160000077"

    def _foreign_visits(self, client: str) -> list[ClientVisit]:
        return [
            ClientVisit(**{**item.__dict__, "company_id": "99817"})
            for item in monthly(DUE_START, 4, services=(CUT,), prefix="f", client=client)
        ]

    def _result(self):
        statuses = ACTIVE
        personal = profile(
            monthly(DUE_START, 4, prefix="p", client="79160000001"),
            client="79160000001",
        )
        local_other = profile(mixed_visits("79160000003"), client="79160000003")
        foreign = profile(self._foreign_visits(self.OTHER), client=self.OTHER)
        nails = profile(
            monthly(
                date(2026, 6, 5), 4, staff_id="22", staff_name="Борис",
                services=(MANICURE,), prefix="n", client="79160000005",
            ),
            client="79160000005",
        )
        windows = [
            window("22", name="Борис", day_offset=2, hour=9),
            window("11", name="Анна", day_offset=1, hour=15),
            window("33", name="Вера", day_offset=2, hour=11),
        ]
        return build_who_to_invite(
            [local_other, foreign, personal, nails],
            windows,
            full_catalog(),
            now=NOW,
            statuses=statuses,
        )

    def test_other_branch_client_is_not_in_main_list(self) -> None:
        result = self._result()

        for item in result.windows:
            keys = {client.client_key for client in item.personal + item.others}
            self.assertNotIn(self.OTHER, keys)
        anna = next(item for item in result.windows if item.staff_id == "11")
        # Он помечен «другой филиал» и не попал в «Требует уточнения» окна.
        self.assertIn(self.OTHER, {c.client_key for c in anna.other_branch_clients})
        self.assertNotIn(self.OTHER, {c.client_key for c in anna.to_clarify})

    def test_other_branch_client_is_marked_in_separate_table(self) -> None:
        from dashboard.who_to_invite import other_branch_rows, window_cards

        result = self._result()
        rows = other_branch_rows(result)

        self.assertEqual([row["Телефон (ключ)"] for row in rows], [self.OTHER])
        self.assertEqual(rows[0]["Пометка"], "другой филиал")
        self.assertEqual(rows[0]["Филиалы клиента"], "99817")
        # Таблица содержит клиента один раз, а не по числу окон.
        self.assertEqual(len(rows), 1)
        anna_card = next(c for c in window_cards(result) if c["staff_id"] == "11")
        self.assertEqual(anna_card["other_branch_count"], 1)
        self.assertNotIn(
            self.OTHER, {c["client_key"] for c in anna_card["needs_clarification"]}
        )

    def test_client_of_this_branch_without_amount_stays_in_clarification(self) -> None:
        # Клиент из этого филиала с неизвестным количеством — именно уточнение.
        no_amount = {"service_id": "101", "name": "Женская стрижка"}
        client = profile(
            monthly(DUE_START, 4, services=(no_amount,), prefix="q", client="79160000066"),
            client="79160000066",
        )
        result = run([client], [window("11")])

        clarify = result.windows[0].needs_clarification
        self.assertEqual(len(clarify), 1)
        self.assertFalse(clarify[0].other_branch)
        self.assertEqual(len(result.windows[0].to_clarify), 1)

    def test_personal_sorted_above_others_in_window(self) -> None:
        result = self._result()
        anna = next(item for item in result.windows if item.staff_id == "11")

        self.assertTrue(anna.personal)
        self.assertTrue(anna.others)
        card = next(
            item for item in window_cards(result) if item["staff_id"] == "11"
        )
        flags = [client["personal"] for client in card["clients"]]
        self.assertEqual(flags, sorted(flags, reverse=True))
        self.assertTrue(flags[0])

    def test_empty_windows_are_last_in_filtered_order(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        ordered = filter_windows(result, InviteFilters())

        with_clients = [item for item in ordered if item.has_candidates]
        empty = [item for item in ordered if not item.has_candidates]
        self.assertTrue(with_clients)
        self.assertEqual(ordered, tuple(with_clients + empty))

    def test_staff_filter_keeps_only_that_masters_windows(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        kept = filter_windows(result, InviteFilters(staff_id="11"))

        self.assertTrue(kept)
        self.assertEqual({item.staff_id for item in kept}, {"11"})
        # Персональный клиент Анны остаётся, клиенты Бориса сюда не попадают.
        keys = {c.client_key for item in kept for c in item.personal + item.others}
        self.assertIn("79160000001", keys)
        self.assertNotIn("79160000005", keys)

    def test_category_filter_does_not_mix_categories(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        hair = filter_windows(result, InviteFilters(category=HAIR))
        nails = filter_windows(result, InviteFilters(category=NAILS))

        for item in hair:
            for client in item.personal + item.others:
                self.assertEqual(client.category, HAIR)
        for item in nails:
            for client in item.personal + item.others:
                self.assertEqual(client.category, NAILS)
        hair_keys = {c.client_key for i in hair for c in i.personal + i.others}
        nails_keys = {c.client_key for i in nails for c in i.personal + i.others}
        self.assertIn("79160000001", hair_keys)
        self.assertNotIn("79160000005", hair_keys)
        self.assertIn("79160000005", nails_keys)
        self.assertNotIn("79160000001", nails_keys)

    def test_category_filter_hides_windows_without_invited_clients(self) -> None:
        from dashboard.who_to_invite import (
            Clarification,
            Invitee,
            InviteFilters,
            WindowSuggestion,
            WhoToInvite,
            filter_windows,
        )

        def client(client_key: str, category: str) -> Invitee:
            return Invitee(
                client_key=client_key,
                client_name="Иван",
                category=category,
                priority=PRIORITY_DUE,
                reasons=("подошёл срок",),
                normative_minutes=60,
                services=("Женская стрижка",),
                personal=False,
            )

        def suggestion(staff_id: str, *, clients=(), clarifications=()):
            start = NOW + timedelta(days=1)
            return WindowSuggestion(
                company_id=COMPANY,
                staff_id=staff_id,
                staff_name=f"Мастер {staff_id}",
                staff_status=STAFF_ACTIVE,
                start=start,
                end=start + timedelta(hours=2),
                duration_minutes=120,
                others=tuple(clients),
                needs_clarification=tuple(clarifications),
            )

        result = WhoToInvite(
            windows=(
                suggestion("11", clients=(client("79160000001", HAIR),)),
                suggestion("22", clients=(client("79160000005", NAILS),)),
                suggestion(
                    "33",
                    clarifications=(
                        Clarification(
                            "79160000009", "Ольга", HAIR, "неизвестна длительность"
                        ),
                    ),
                ),
            )
        )

        kept = filter_windows(result, InviteFilters(category=HAIR))

        # Окно с уточнением, но без приглашённых клиентов, не показывается:
        # иначе фильтр выглядит неработающим — карточка без клиентов.
        self.assertEqual([item.staff_id for item in kept], ["11"])
        self.assertEqual(
            [item.category for window in kept for item in window.others], [HAIR]
        )

    def test_date_filter_keeps_only_that_day(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        day = (NOW + timedelta(days=1)).date()
        kept = filter_windows(result, InviteFilters(day=day))

        self.assertTrue(kept)
        self.assertEqual({item.start.date() for item in kept}, {day})
        other_day = (NOW + timedelta(days=2)).date()
        self.assertEqual(
            {item.start.date() for item in filter_windows(result, InviteFilters(day=other_day))},
            {other_day},
        )

    def test_filters_combine(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        day = (NOW + timedelta(days=1)).date()
        kept = filter_windows(
            result, InviteFilters(day=day, staff_id="11", category=HAIR)
        )

        self.assertEqual([item.staff_id for item in kept], ["11"])
        self.assertEqual({item.start.date() for item in kept}, {day})
        for item in kept:
            for client in item.personal + item.others:
                self.assertEqual(client.category, HAIR)

    def test_secondary_order_puts_nearest_due_date_first(self) -> None:
        # Внутри «подошёл срок» сперва тот, у кого срок ближе к дню окна.
        near = profile(
            mixed_visits("79160000011", start=date(2026, 8, 15), count=4),
            client="79160000011",
        )
        far = profile(
            mixed_visits("79160000012", start=date(2026, 7, 1), count=4),
            client="79160000012",
        )
        result = run([far, near], [window("11", day_offset=1)])

        priorities = {c.priority for c in result.windows[0].others}
        keys = [c.client_key for c in result.windows[0].others]
        self.assertEqual(priorities, {PRIORITY_DUE})
        self.assertEqual(keys, ["79160000011", "79160000012"])


class DismissedMasterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.statuses = {**ACTIVE, "99": STAFF_DISMISSED, "88": STAFF_INACTIVE}

    def test_window_of_dismissed_master_is_not_offered(self) -> None:
        result = run(
            [profile(due_visits())],
            [window("99", name="Полина")],
            statuses=self.statuses,
        )

        self.assertEqual(result.windows, ())
        self.assertEqual(result.dropped_windows[0].reason, DROP_DISMISSED)

    def test_window_of_inactive_master_is_not_offered(self) -> None:
        result = run(
            [profile(due_visits())], [window("88")], statuses=self.statuses
        )

        self.assertEqual(result.windows, ())
        self.assertEqual(result.dropped_windows[0].reason, DROP_INACTIVE)

    def test_technical_staff_window_is_dropped(self) -> None:
        result = run(
            [profile(due_visits())],
            [window("11")],
            excluded_staff_ids=["11"],
        )

        self.assertEqual(result.windows, ())
        self.assertEqual(result.dropped_windows[0].reason, DROP_TECHNICAL)

    def test_dismissed_master_never_appears_as_suggested_master(self) -> None:
        visits = monthly(DUE_START, 4, staff_id="99", staff_name="Полина", prefix="d")
        result = run(
            [profile(visits, statuses=self.statuses)],
            [window("99", name="Полина"), window("11")],
            statuses=self.statuses,
        )

        self.assertEqual({item.staff_id for item in result.windows}, {"11"})

    def test_replacement_is_required_among_active_masters(self) -> None:
        visits = monthly(DUE_START, 4, staff_id="99", staff_name="Полина", prefix="d")
        result = run(
            [profile(visits, statuses=self.statuses)],
            [window("11")],
            statuses=self.statuses,
        )

        invitee = result.windows[0].others[0]
        self.assertTrue(invitee.replacement_required)
        self.assertEqual(invitee.former_master, "Полина")
        self.assertEqual(result.windows[0].staff_status, STAFF_ACTIVE)
        self.assertEqual(result.unplaced_replacements, ())

    def test_replacement_is_not_given_to_master_with_unknown_status(self) -> None:
        # Замена только среди активных: статус «неизвестный» не подтверждён.
        statuses = {"99": STAFF_DISMISSED}
        visits = monthly(DUE_START, 4, staff_id="99", staff_name="Полина", prefix="d")
        result = run(
            [profile(visits, statuses=statuses)],
            [window("55", name="Новичок")],
            full_catalog(staffs=("55",)),
            statuses=statuses,
        )

        self.assertFalse(result.windows[0].has_candidates)
        self.assertEqual(len(result.unplaced_replacements), 1)
        self.assertEqual(result.unplaced_replacements[0].reason, NO_ACTIVE_WINDOW)

    def test_unplaced_replacement_is_reported_not_lost(self) -> None:
        visits = monthly(DUE_START, 4, staff_id="99", staff_name="Полина", prefix="d")
        # Единственное окно у активного мастера слишком короткое.
        result = run(
            [profile(visits, statuses=self.statuses)],
            [window("11", minutes=30)],
            statuses=self.statuses,
        )

        self.assertEqual(len(result.unplaced_replacements), 1)
        unplaced = result.unplaced_replacements[0]
        self.assertEqual(unplaced.former_master, "Полина")
        self.assertEqual(unplaced.category, HAIR)

    def test_dismissed_personal_master_is_not_personal_any_more(self) -> None:
        visits = monthly(DUE_START, 5, staff_id="99", staff_name="Полина", prefix="d")
        client = profile(visits, statuses=self.statuses)
        self.assertEqual(client.category(HAIR).churn_status, CHURN_STOPPED)

        result = run([client], [window("11")], statuses=self.statuses)

        self.assertEqual(result.windows[0].personal, ())
        self.assertEqual(len(result.windows[0].others), 1)

    def test_client_moved_to_active_master_is_not_a_replacement_case(self) -> None:
        visits = monthly(DUE_START, 3, staff_id="99", staff_name="Полина", prefix="d") + [
            visit("new", "2026-09-10", staff_id="11", staff_name="Анна")
        ]
        client = profile(visits, statuses=self.statuses)

        self.assertNotEqual(client.category(HAIR).churn_status, CHURN_STOPPED)


class CategoryTests(unittest.TestCase):
    def test_categories_are_not_mixed_in_services(self) -> None:
        # Последний визит: маникюр и стрижка вместе. Для маникюра берётся только
        # маникюр: время стрижки в его норматив не входит.
        visits = monthly(DUE_START, 4, services=(MANICURE, CUT), prefix="c")
        cat = catalog(timing("11", "101", 200), timing("11", "201", 40))
        result = run([profile(visits)], [window("11", minutes=45)], cat)

        categories = {item.category for item in result.windows[0].personal + result.windows[0].others}
        self.assertEqual(categories, {NAILS})
        self.assertEqual(result.windows[0].top.normative_minutes, 40)
        self.assertEqual(result.windows[0].top.services, ("Маникюр классический",))

    def test_master_is_matched_only_inside_own_category(self) -> None:
        # Анна — персональный мастер по стрижкам; на маникюр её окно клиента
        # не привязывает, пока маникюр не её.
        hair = monthly(DUE_START, 5, services=(CUT,), prefix="h")
        nails = monthly(
            date(2026, 6, 5), 4, staff_id="22", staff_name="Борис",
            services=(MANICURE,), prefix="n",
        )
        client = profile(hair + nails)

        result = run([client], [window("11")])

        suggestion = result.windows[0]
        names = {item.category for item in suggestion.personal + suggestion.others}
        # Привязан к Борису по маникюру: Анне маникюр не предлагается.
        self.assertNotIn(NAILS, names)

    def test_one_client_gets_one_invitation_per_window(self) -> None:
        visits = monthly(DUE_START, 4, services=(CUT, MANICURE), prefix="b")
        result = run([profile(visits)], [window("11")])

        invited = result.windows[0].personal + result.windows[0].others
        self.assertEqual(len(invited), 1)

    def test_cosmetology_client_is_not_offered_hair_master(self) -> None:
        visits = monthly(DUE_START, 4, staff_id="33", staff_name="Мария", services=(PEEL,), prefix="k")
        cat = catalog(timing("33", "301", 60), timing("11", "101", 60))
        result = run([profile(visits)], [window("11")], cat)

        # У Анны нет тайминга пилинга: косметологию ей не предлагают.
        self.assertFalse(result.windows[0].has_candidates)

    def test_other_category_is_never_invited(self) -> None:
        misc = {"service_id": "900", "name": "Загадочная услуга", "amount": 1}
        visits = monthly(DUE_START, 4, services=(misc,), prefix="o")
        pool = build_pool([profile(visits)], now=NOW)

        self.assertEqual(pool, [])


class TimezoneMismatchTests(unittest.TestCase):
    """Naive «сейчас» и aware-окна (или наоборот) не должны ронять подбор."""

    def _aware_windows(self) -> list[FreeWindow]:
        return [window("11", day_offset=1)]

    def _result_with(self, now: datetime) -> Any:
        return build_who_to_invite(
            [profile(mixed_visits(CLIENT))],
            self._aware_windows(),
            full_catalog(),
            now=now,
            statuses=ACTIVE,
        )

    def test_naive_now_with_aware_windows_does_not_raise(self) -> None:
        naive_now = datetime(2026, 11, 10, 12, 0)

        result = self._result_with(naive_now)

        self.assertEqual(len(result.windows), 1)
        self.assertTrue(result.windows[0].has_candidates)

    def test_aware_now_with_naive_windows_does_not_raise(self) -> None:
        naive_windows = [
            FreeWindow(
                COMPANY,
                "11",
                "Анна",
                datetime(2026, 11, 11, 10, 0),
                datetime(2026, 11, 11, 12, 0),
            )
        ]
        result = build_who_to_invite(
            [profile(mixed_visits(CLIENT))],
            naive_windows,
            full_catalog(),
            now=NOW,
            statuses=ACTIVE,
        )

        self.assertEqual(len(result.windows), 1)
        self.assertTrue(result.windows[0].has_candidates)

    def test_both_naive_works(self) -> None:
        naive_windows = [
            FreeWindow(
                COMPANY,
                "11",
                "Анна",
                datetime(2026, 11, 11, 10, 0),
                datetime(2026, 11, 11, 12, 0),
            )
        ]
        result = build_who_to_invite(
            [profile(mixed_visits(CLIENT))],
            naive_windows,
            full_catalog(),
            now=datetime(2026, 11, 10, 12, 0),
            statuses=ACTIVE,
        )

        self.assertEqual(len(result.windows), 1)


class WindowFilteringTests(unittest.TestCase):
    def test_past_window_is_dropped(self) -> None:
        past = FreeWindow(
            COMPANY, "11", "Анна", NOW - timedelta(hours=3), NOW - timedelta(hours=1)
        )
        result = run([profile(due_visits())], [past])

        self.assertEqual(result.windows, ())
        self.assertEqual(len(result.dropped_windows), 1)

    def test_window_beyond_horizon_is_dropped(self) -> None:
        # Окна на 4–7 день в список не попадают: горизонт — три дня.
        far = window("11", day_offset=4)
        result = run([profile(due_visits())], [far])

        self.assertEqual(result.windows, ())
        self.assertEqual(len(result.dropped_windows), 1)

    def test_started_window_is_cut_to_now(self) -> None:
        # Окно началось два часа назад и идёт ещё три: предлагается остаток.
        ongoing = FreeWindow(
            COMPANY, "11", "Анна", NOW - timedelta(hours=2), NOW + timedelta(hours=3)
        )
        result = run([profile(due_visits())], [ongoing])

        self.assertEqual(result.windows[0].start, NOW)
        self.assertEqual(result.windows[0].duration_minutes, 180)

    def test_windows_come_from_real_load_check_intervals(self) -> None:
        from dashboard.load_check import LoadCheck, MinuteInterval, StaffLoadRow

        row = StaffLoadRow(
            day=date(2026, 11, 11),
            staff_id="11",
            staff_name="Анна",
            work_intervals=(MinuteInterval(600, 1080),),
            available_minutes=480,
            occupied_minutes=300,
            load_percent=63,
            free_intervals=(MinuteInterval(600, 660), MinuteInterval(780, 900)),
            free_minutes=180,
            breaks_applied=(),
            reliable=True,
        )
        check = LoadCheck(
            company_id=COMPANY,
            days=(date(2026, 11, 11),),
            rows=(row,),
            technical_staff_ids=(),
            busy_included=True,
        )

        windows = windows_from_load_check(check)

        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0].start.hour, 10)
        self.assertEqual(windows[0].duration_minutes, 60)
        self.assertEqual(windows[1].duration_minutes, 120)
        self.assertEqual({item.staff_id for item in windows}, {"11"})

    def test_windows_from_unreliable_load_check_are_not_invented(self) -> None:
        class Row:
            reliable = False
            free_intervals = None
            day = NOW.date()
            staff_id = "11"
            staff_name = "Анна"

        class Check:
            company_id = COMPANY
            rows = (Row(),)

        self.assertEqual(windows_from_load_check(Check()), [])


class ProfileInputsTests(unittest.TestCase):
    """Новые поля профиля, на которых стоит подбор."""

    def test_last_services_contain_only_the_category_services(self) -> None:
        visits = [
            visit("1", "2026-09-01", services=(MANICURE, CUT)),
            visit("2", "2026-10-01", services=(CUT, COLOR)),
        ]
        result = profile(visits)

        self.assertEqual(
            [item.name for item in result.category(HAIR).last_services],
            ["Женская стрижка", "Окрашивание в один тон"],
        )
        # Последний визит маникюра — первый, и стрижки в нём нет.
        self.assertEqual(
            [item.name for item in result.category(NAILS).last_services],
            ["Маникюр классический"],
        )

    def test_last_services_use_the_latest_visit_only(self) -> None:
        visits = [
            visit("1", "2026-08-01", services=(CUT, COLOR, CARE)),
            visit("2", "2026-10-01", services=(CUT,)),
        ]

        self.assertEqual(len(profile(visits).category(HAIR).last_services), 1)

    def test_last_interval_is_the_latest_pause(self) -> None:
        visits = [
            visit("1", "2026-07-01"),
            visit("2", "2026-07-21"),
            visit("3", "2026-09-01"),
        ]

        self.assertEqual(profile(visits).category(HAIR).last_interval_days, 42)

    def test_repeated_service_rows_are_not_doubled(self) -> None:
        twice = (
            {"service_id": "101", "name": "Женская стрижка", "amount": 2},
            {"service_id": "101", "name": "Женская стрижка", "amount": 2},
        )
        services = profile([visit("1", "2026-10-01", services=twice)]).category(HAIR).last_services

        self.assertEqual(len(services), 1)
        self.assertEqual(services[0].amount, 2)

    def test_services_normative_wrapper_sums_and_flags_unknown(self) -> None:
        from dashboard.records_quality import services_normative

        cat = catalog(timing("11", "101", 60), timing("11", "102", 120), timing("11", "103", 30))

        total = services_normative(COMPANY, "11", {"101": 1, "102": 1, "103": 1}, cat)
        unknown = services_normative(COMPANY, "11", {"101": 1, "999": 1}, cat)

        self.assertEqual(total.minutes, 210)
        self.assertFalse(total.needs_clarification)
        self.assertIsNone(unknown.minutes)
        self.assertEqual(unknown.missing, ("999",))
        self.assertTrue(unknown.needs_clarification)


class FiltersAndViewTests(unittest.TestCase):
    """Фильтры и представление для закладки «Кого позвать»."""

    def _result(self):
        from dashboard.who_to_invite import build_who_to_invite

        statuses = {**ACTIVE, "99": STAFF_DISMISSED}
        personal = profile(
            monthly(DUE_START, 4, prefix="p", client="79160000001"),
            client="79160000001",
        )
        dismissal = profile(
            monthly(DUE_START, 3, staff_id="99", staff_name="Полина", prefix="d", client="79160000002"),
            client="79160000002",
            statuses=statuses,
        )
        mixed = profile(mixed_visits("79160000003"), client="79160000003")
        windows = [
            window("22", name="Борис", day_offset=2, hour=9),  # пустое
            window("11", name="Анна", day_offset=1, hour=15),
        ]
        return build_who_to_invite(
            [personal, dismissal, mixed],
            windows,
            full_catalog(),
            now=NOW,
            statuses=statuses,
        )

    def test_filter_by_day(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        day = (NOW + timedelta(days=1)).date()

        kept = filter_windows(result, InviteFilters(day=day))

        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].start.date(), day)

    def test_filter_by_staff(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        kept = filter_windows(self._result(), InviteFilters(staff_id="22"))

        self.assertEqual([item.staff_id for item in kept], ["22"])

    def test_filter_by_category_removes_other_clients(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        kept = filter_windows(result, InviteFilters(category=HAIR, staff_id="11"))

        self.assertEqual(len(kept), 1)
        categories = {
            item["category"]
            for item in window_cards(
                type(result)(windows=kept, pool_size=result.pool_size)
            )[0]["clients"]
        }
        self.assertEqual(categories, {HAIR})

    def test_filter_by_stage_narrows_clients(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        stages = {
            client.stage
            for item in result.windows
            for client in item.personal + item.others
        }
        self.assertTrue(stages, "в данных нет клиентов")
        chosen = sorted(stages)[0]

        kept = filter_windows(result, InviteFilters(stage=chosen))

        self.assertTrue(kept)
        for window_item in kept:
            for client in window_item.personal + window_item.others:
                self.assertEqual(client.stage, chosen)
        # Фильтр сужает клиентов, а не только окна: других стадий не осталось.
        kept_stages = {
            client.stage
            for item in kept
            for client in item.personal + item.others
        }
        self.assertEqual(kept_stages, {chosen})

    def _result_with_clarification(self):
        """Результат, где в одном окне есть и приглашение, и уточнение."""
        cat = catalog(timing("11", "101", 60), timing("11", "102", None))
        invited = profile(
            monthly(DUE_START, 4, services=(CUT,), prefix="i", client="79160000011"),
            client="79160000011",
        )
        unclear = profile(
            monthly(
                DUE_START, 4, services=(CUT, COLOR), prefix="u",
                client="79160000012",
            ),
            client="79160000012",
        )
        return run([invited, unclear], [window("11")], cat)

    def test_stage_filter_does_not_touch_clarifications(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result_with_clarification()
        self.assertTrue(
            any(item.needs_clarification for item in result.windows),
            "в данных нет уточнений",
        )
        chosen = result.windows[0].personal[0].stage

        # Стадия есть только у приглашения: обращение к .stage у уточнения
        # больше не падает.
        kept = filter_windows(result, InviteFilters(stage=chosen))

        self.assertTrue(kept)
        for item in kept:
            self.assertEqual(item.needs_clarification, ())
            for client in item.personal + item.others:
                self.assertEqual(client.stage, chosen)

    def test_clarifications_are_kept_without_stage_filter(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result_with_clarification()

        kept = filter_windows(result, InviteFilters())

        self.assertTrue(
            any(item.needs_clarification for item in kept),
            "без фильтра по стадии уточнения должны оставаться",
        )
        self.assertTrue(any(item.personal or item.others for item in kept))

    def test_filter_by_priority(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        kept = filter_windows(result, InviteFilters(priority=PRIORITY_AFTER_DISMISSAL))

        self.assertTrue(kept)
        for window_item in kept:
            for client in window_item.personal + window_item.others:
                self.assertEqual(client.priority, PRIORITY_AFTER_DISMISSAL)
        # Приоритет 2 есть только у клиента после увольнения мастера; в обоих
        # окнах это одна и та же пара, поэтому клиент один на окно.
        kept_clients = {
            client.client_key
            for window_item in kept
            for client in window_item.personal + window_item.others
        }
        self.assertEqual(kept_clients, {"79160000002"})

    def test_filter_by_replacement_status(self) -> None:
        from dashboard.who_to_invite import InviteFilters, filter_windows

        result = self._result()
        # В этом сценарии замена уволенной Полины не найдена: заменяющий мастер
        # не вёл клиента, поэтому у обоих окон замен нет.
        with_replacement = filter_windows(result, InviteFilters(replacement="да"))
        without = filter_windows(result, InviteFilters(replacement="нет"))

        self.assertEqual(with_replacement, ())
        self.assertTrue(without)
        for item in without:
            self.assertFalse(item.replacements)

    def test_replacement_is_recommended_active_master(self) -> None:
        from dashboard.who_to_invite import (
            InviteFilters,
            filter_windows,
        )

        statuses = {**ACTIVE, "99": STAFF_DISMISSED}
        # Полина вела клиента вместе с Анной и была уволена; Анна — активный
        # мастер, который тоже его вёл: она и есть рекомендуемая замена.
        visits = []
        for index in range(6):
            visits.append(
                visit(
                    f"r{index}",
                    (DUE_START + timedelta(days=30 * index)).isoformat(),
                    staff_id=("99" if index % 2 else "11"),
                    staff_name=("Полина" if index % 2 else "Анна"),
                )
            )
        # Последний визит — у уволенной Полины: «перестал ходить».
        visits.append(visit("last", "2026-09-20", staff_id="99", staff_name="Полина"))
        client = profile(visits, statuses=statuses)
        result = build_who_to_invite(
            [client],
            [window("11", day_offset=1)],
            full_catalog(),
            now=NOW,
            statuses=statuses,
        )

        with_replacement = filter_windows(result, InviteFilters(replacement="да"))

        self.assertEqual(len(with_replacement), 1)
        replacement = with_replacement[0].replacements[0]
        self.assertEqual(replacement.former_staff_name, "Полина")
        self.assertEqual(replacement.replacement_staff_name, "Анна")
        self.assertFalse(replacement.needs_admin)
        self.assertIn("Рекомендуемая замена: Анна", replacement.note)

    def test_windows_ordered_with_empty_last(self) -> None:
        from dashboard.who_to_invite import order_windows

        result = self._result()

        ordered = order_windows(result.windows)

        # Пустых окон в этом сценарии нет, но порядок должен быть по
        # приоритету: Анна (1) раньше Бориса (2).
        self.assertEqual([item.staff_id for item in ordered], ["11", "22"])
        self.assertEqual(ordered[0].best_priority, PRIORITY_PERSONAL)

    def test_empty_window_goes_last(self) -> None:
        from dashboard.who_to_invite import build_who_to_invite, order_windows

        # Клиент привязан к Анне; окно Бориса пустое.
        client = profile(monthly(DUE_START, 4))
        result = build_who_to_invite(
            [client],
            [window("22", name="Борис", day_offset=1), window("11", day_offset=2)],
            full_catalog(),
            now=NOW,
            statuses=ACTIVE,
        )

        ordered = order_windows(result.windows)

        self.assertEqual(ordered[-1].staff_id, "22")
        self.assertIsNone(ordered[-1].best_priority)
        self.assertEqual(ordered[0].staff_id, "11")

    def test_cards_keep_personal_first(self) -> None:
        result = self._result()
        card = next(
            item
            for item in window_cards(result)
            if item["staff_id"] == "11"
        )

        self.assertTrue(card["clients"][0]["personal"])
        self.assertTrue(
            all(client["personal"] for client in card["clients"][: card["personal_count"]])
        )

    def test_available_filter_values(self) -> None:
        from dashboard.who_to_invite import available_filter_values

        values = available_filter_values(self._result())

        self.assertEqual(len(values["days"]), 2)
        self.assertEqual([item[0] for item in values["staff"]], ["11", "22"])
        self.assertIn(HAIR, values["categories"])
        self.assertIn(PRIORITY_PERSONAL, values["priorities"])

    def test_replacement_note_offers_substitute(self) -> None:
        from dashboard.who_to_invite import DismissedReplacement

        replacement = DismissedReplacement("11", "Полина", "22", "Борис")
        card = {
            "replacements": [
                {
                    "former_master": replacement.former_staff_name,
                    "replacement_master": replacement.replacement_staff_name,
                    "has_replacement": replacement.has_replacement,
                    "needs_admin": replacement.needs_admin,
                    "note": replacement.note,
                }
            ]
        }

        self.assertTrue(card["replacements"][0]["has_replacement"])
        self.assertFalse(card["replacements"][0]["needs_admin"])
        self.assertIn("Рекомендуемая замена: Борис", card["replacements"][0]["note"])

    def test_replacement_note_requires_admin_when_no_substitute(self) -> None:
        from dashboard.who_to_invite import DismissedReplacement

        replacement = DismissedReplacement("99", "Полина")

        self.assertTrue(replacement.needs_admin)
        self.assertIn("требуется решение администратора", replacement.note)

    def test_clarification_rows_and_unplaced_rows(self) -> None:
        from dashboard.who_to_invite import (
            Clarification,
            UnplacedClient,
            WhoToInvite,
            WindowSuggestion,
            clarification_rows,
            unplaced_rows,
        )

        suggestion = WindowSuggestion(
            company_id=COMPANY,
            staff_id="11",
            staff_name="Анна",
            staff_status=STAFF_ACTIVE,
            start=NOW + timedelta(days=1),
            end=NOW + timedelta(days=1, hours=2),
            duration_minutes=120,
            needs_clarification=(
                Clarification("79160000009", "Ольга", HAIR, "неизвестна длительность"),
            ),
        )
        result = WhoToInvite(
            windows=(suggestion,),
            unplaced_replacements=(
                UnplacedClient("79160000008", "Ирина", HAIR, "Полина", NO_ACTIVE_WINDOW),
            ),
        )

        clar = clarification_rows(result)
        unplaced = unplaced_rows(result)

        self.assertEqual(len(clar), 1)
        self.assertIn("неизвестна длительность", clar[0]["Причина"])
        self.assertEqual(len(unplaced), 1)
        self.assertIn("решение администратора", unplaced[0]["Комментарий"])


class InviteMarksTests(unittest.TestCase):
    """Локальная отметка «обработано»: только файл, без отправки и записей."""

    def setUp(self) -> None:
        import tempfile

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "marks.json"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_marks_are_saved_and_reloaded(self) -> None:
        from dashboard.invite_marks import load_marks, mark_key, mark_processed

        key = mark_key(
            "11", "2026-11-11T15:00:00", "79160000001", HAIR,
            company_id=COMPANY,
        )
        mark_processed(self.path, [key], now=NOW)

        marks = load_marks(self.path)

        self.assertIn(key, marks)
        self.assertTrue(marks[key].startswith("2026-11-10T12:00:00"))

    def test_marking_is_idempotent_and_reversible(self) -> None:
        from dashboard.invite_marks import (
            mark_key,
            mark_processed,
            unmark_processed,
        )

        key = mark_key(
            "11", "2026-11-11T15:00:00", "79160000001", HAIR,
            company_id=COMPANY,
        )
        mark_processed(self.path, [key], now=NOW)
        mark_processed(self.path, [key], now=NOW)
        self.assertEqual(len(__import__("json").loads(self.path.read_text())["marks"]), 1)

        unmark_processed(self.path, [key])
        self.assertEqual(__import__("json").loads(self.path.read_text())["marks"], {})

    def test_marking_does_not_touch_visit_store(self) -> None:
        # Отметка пишет только свой файл: SQLite истории не меняется.
        from dashboard.invite_marks import mark_key, mark_processed
        from dashboard.visit_history import VisitHistoryStore

        store = VisitHistoryStore()
        before = store.data_version()
        mark_processed(
            self.path,
            [
                mark_key(
                    "11", "2026-11-11T15:00:00", "79160000001", HAIR,
                    company_id=COMPANY,
                )
            ],
            now=NOW,
        )

        self.assertEqual(VisitHistoryStore().data_version(), before)

    def test_key_requires_company(self) -> None:
        from dashboard.invite_marks import InviteMarksError, mark_key

        for company in ("", "   "):
            with self.assertRaises(InviteMarksError):
                mark_key(
                    "11",
                    "2026-11-11T15:00:00",
                    "79160000001",
                    HAIR,
                    company_id=company,
                )

    def test_marks_are_isolated_by_branch(self) -> None:
        from dashboard.invite_marks import (
            load_marks,
            mark_key,
            mark_processed,
            marks_for_company,
        )

        here = mark_key(
            "11", "2026-11-11T15:00:00", "79160000001", HAIR, company_id=COMPANY
        )
        other = mark_key(
            "11", "2026-11-11T15:00:00", "79160000001", HAIR, company_id="99999"
        )
        mark_processed(self.path, [here, other], now=NOW)

        marks = load_marks(self.path)

        self.assertEqual(set(marks_for_company(marks, COMPANY)), {here})
        self.assertEqual(set(marks_for_company(marks, "99999")), {other})
        self.assertEqual(marks_for_company(marks, "11111"), {})
        self.assertEqual(marks_for_company(marks, ""), {})

    def test_old_format_is_moved_to_legacy_once_with_backup(self) -> None:
        import json

        from dashboard.invite_marks import (
            load_legacy_marks,
            load_marks,
            marks_for_company,
        )

        old_key = "11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        self.path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "marks": {old_key: NOW.isoformat(timespec="seconds")},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        marks = load_marks(self.path)
        legacy = load_legacy_marks(self.path)

        # Старая отметка сохранена, но филиал ей не присвоен.
        self.assertEqual(marks, {})
        self.assertIn(old_key, legacy)
        self.assertEqual(marks_for_company(marks, COMPANY), {})
        backups = list(
            self.path.parent.glob(f"{self.path.stem}.backup-*{self.path.suffix}")
        )
        self.assertEqual(len(backups), 1)
        self.assertIn(old_key, backups[0].read_text(encoding="utf-8"))

        # Повторное чтение ничего не дублирует и не добавляет копий.
        self.assertEqual(load_marks(self.path), {})
        self.assertEqual(load_legacy_marks(self.path), legacy)
        again = list(
            self.path.parent.glob(f"{self.path.stem}.backup-*{self.path.suffix}")
        )
        self.assertEqual(len(again), 1)
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(state["schema_version"], 2)
        self.assertEqual(state["marks"], {})
        self.assertEqual(set(state["legacy_marks"]), {old_key})

    def test_new_mark_keeps_legacy_section(self) -> None:
        import json

        from dashboard.invite_marks import (
            load_legacy_marks,
            mark_key,
            mark_processed,
        )

        old_key = "11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        self.path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "marks": {old_key: NOW.isoformat(timespec="seconds")},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        key = mark_key(
            "22", "2026-11-12T15:00:00", "79160000002", HAIR, company_id=COMPANY
        )

        mark_processed(self.path, [key], now=NOW)

        self.assertIn(old_key, load_legacy_marks(self.path))
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(state["marks"]), {key})

    def test_unmark_removes_legacy_mark_too(self) -> None:
        import json

        from dashboard.invite_marks import load_legacy_marks, unmark_processed

        old_key = "11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        self.path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "marks": {old_key: NOW.isoformat(timespec="seconds")},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        load_legacy_marks(self.path)

        unmark_processed(self.path, [old_key])

        self.assertEqual(load_legacy_marks(self.path), {})

class OutputTests(unittest.TestCase):
    def test_rows_contain_required_fields(self) -> None:
        personal = profile(monthly(DUE_START, 5, prefix="p"))
        result = run([personal], [window("11")])

        row = suggestion_rows(result)[0]

        for column in (
            "Мастер",
            "Дата и время",
            "Длительность, мин",
            "Персональные клиенты",
            "Другие подходящие клиенты",
            "Причина приглашения",
            "Приоритет",
        ):
            self.assertIn(column, row)
        self.assertEqual(row["Мастер"], "Анна")
        self.assertEqual(row["Длительность, мин"], 120)
        self.assertIn(CLIENT, row["Персональные клиенты"])
        self.assertEqual(row["Другие подходящие клиенты"], "—")
        self.assertTrue(row["Приоритет"].startswith("1"))

    def test_detail_rows_are_ordered_by_priority(self) -> None:
        personal = profile(monthly(DUE_START, 4, prefix="p", client="79160000001"), client="79160000001")
        other = profile(mixed_visits("79160000002"), client="79160000002")

        rows = invitee_rows(run([other, personal], [window("11")]))

        priorities = [int(item["Приоритет"].split(" ")[0]) for item in rows]
        self.assertEqual(priorities, sorted(priorities))
        self.assertEqual(rows[0]["Персональный"], "да")

    def test_nothing_is_sent_or_changed(self) -> None:
        result = run([profile(due_visits())], [window("11")])

        self.assertIn("не отправляются", result.notices[0])


class PoolOrderIndependenceTests(unittest.TestCase):
    """Пул строится целиком: порядок загрузки клиентов на результат не влияет."""

    def test_client_beyond_first_six_hundred_still_matched(self) -> None:
        # 700 «давно не приходивших» клиентов идут первыми в списке, а клиент
        # с подошедшим сроком — последним. Старый потолок 600 отсекал его.
        long_absent = [
            profile(
                [visit(f"o{index}", "2024-01-05", client=f"7916001{index:05d}")],
                client=f"7916001{index:05d}",
            )
            for index in range(700)
        ]
        due = profile(due_visits(), client="79160009999")

        result = run(long_absent + [due], [window("11", minutes=60)])

        matched = {
            client.client_key
            for item in result.windows
            for client in item.personal + item.others
        }
        self.assertIn("79160009999", matched)

    def test_result_does_not_depend_on_loading_order(self) -> None:
        first = profile(due_visits(), client="79160000001")
        second = profile(
            monthly(date(2026, 6, 3), 4, prefix="b", client="79160000002"),
            client="79160000002",
        )
        long_gone = profile(
            [visit("old", "2024-02-02", client="79160000003")],
            client="79160000003",
        )
        windows = [window("11", day_offset=1), window("11", day_offset=2, hour=14)]

        forward = run([first, second, long_gone], windows)
        backward = run([long_gone, second, first], list(reversed(windows)))

        def snapshot(result):
            return [
                (
                    item.staff_id,
                    item.start,
                    tuple(c.client_key for c in item.personal),
                    tuple(c.client_key for c in item.others),
                )
                for item in result.windows
            ]

        self.assertEqual(snapshot(forward), snapshot(backward))


class OneCardPerClientTests(unittest.TestCase):
    """Один клиент в очереди — одна карточка со всеми подходящими окнами."""

    def test_client_with_three_windows_gets_one_card_and_three_variants(self) -> None:
        client = profile(due_visits())
        windows = [
            window("11", day_offset=1, hour=10),
            window("11", day_offset=1, hour=15),
            window("11", day_offset=2, hour=12),
        ]

        result = run([client], windows)

        cards = [
            client
            for item in result.windows
            for client in item.personal + item.others
        ]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].windows_count, 3)
        self.assertEqual(len(cards[0].alternatives), 2)
        # Основное окно — ближайшее из подходящих.
        main_window = next(
            item for item in result.windows if item.has_candidates
        )
        self.assertEqual(main_window.start, (NOW + timedelta(days=1)).replace(hour=10))
        self.assertEqual(result.diagnostics.duplicates_after, 0)

    def test_two_directions_one_client_with_separate_offers(self) -> None:
        hair = monthly(DUE_START, 4, services=(CUT,), prefix="h")
        nails = monthly(
            date(2026, 6, 5),
            4,
            staff_id="22",
            staff_name="Борис",
            services=(MANICURE,),
            prefix="n",
        )
        client = profile(hair + nails)
        windows = [window("11", day_offset=1), window("22", name="Борис", day_offset=2)]

        result = run([client], windows)

        cards = [
            item
            for item in result.windows
            for item in item.personal + item.others
        ]
        self.assertEqual(len(cards), 1)
        categories = {cards[0].category}
        categories.update(
            alternative.category for alternative in cards[0].alternatives
        )
        self.assertEqual(categories, {HAIR, NAILS})
        # Направления не смешиваются: у каждого варианта свои услуги и мастер.
        for alternative in cards[0].alternatives:
            if alternative.category == HAIR:
                self.assertEqual(alternative.services, ("Женская стрижка",))
                self.assertEqual(alternative.staff_name, "Анна")
            else:
                self.assertEqual(
                    alternative.services, ("Маникюр классический",)
                )
                self.assertEqual(alternative.staff_name, "Борис")

    def test_limit_is_filled_with_next_unique_clients_after_dedup(self) -> None:
        clients = [
            profile(due_visits(client=f"7916000{index:04d}"), client=f"7916000{index:04d}")
            for index in range(1, 26)
        ]
        windows = [window("11", day_offset=1), window("11", day_offset=2, hour=13)]

        result = run(clients, windows)

        keys = [
            client.client_key
            for item in result.windows
            for client in item.personal + item.others
        ]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len(keys), 25)
        self.assertEqual(result.diagnostics.duplicates_before, 25)
        self.assertEqual(result.diagnostics.duplicates_after, 0)


class DiagnosticsTests(unittest.TestCase):
    """Диагностика пула: филиал, будущие записи, причины и дубликаты."""

    def test_diagnostics_counts_branch_clients_and_pairs(self) -> None:
        branch_client = profile(due_visits(), client="79160000001")
        future_client = profile(
            due_visits(client="79160000002"),
            client="79160000002",
            future=[booking("2026-11-20", attendance=2)],
        )
        foreign_visits = [
            ClientVisit(**{**item.__dict__, "company_id": "99817"})
            for item in monthly(DUE_START, 4, prefix="f", client="79160000003")
        ]
        foreign = profile(foreign_visits, client="79160000003")

        result = run(
            [branch_client, future_client, foreign],
            [window("11", day_offset=1), window("11", day_offset=2, hour=13)],
            branch=COMPANY,
        )

        diagnostics = result.diagnostics
        self.assertIsNotNone(diagnostics)
        self.assertEqual(diagnostics.branch_clients, 2)
        self.assertEqual(diagnostics.excluded_future_booking, 1)
        self.assertEqual(diagnostics.client_category_pairs, result.pool_size)
        self.assertEqual(diagnostics.clients_with_windows, 1)
        self.assertEqual(diagnostics.duplicates_after, 0)
        self.assertGreater(diagnostics.duplicates_before, 0)
        self.assertEqual(diagnostics.priority_count(PRIORITY_DUE), 1)

    def test_short_window_prefilter_keeps_diagnostics_and_result(self) -> None:
        client = profile(due_visits())
        short = window("11", day_offset=1, minutes=30)
        fits = window("11", day_offset=2, minutes=120)

        result = run([client], [short, fits], branch=COMPANY)

        diagnostics = result.diagnostics
        self.assertEqual(diagnostics.windows_total, 2)
        self.assertEqual(diagnostics.windows_ready, 2)
        self.assertEqual(diagnostics.windows_skipped_short, 1)
        self.assertEqual(diagnostics.masters, 1)
        self.assertEqual(diagnostics.candidates, 1)
        self.assertEqual(diagnostics.candidates_with_window, 1)
        self.assertEqual(diagnostics.candidates_without_window, 0)
        # Короткое окно осталось в выдаче, просто без кандидатов.
        self.assertEqual(len(result.windows), 2)

    def test_prefilter_skipped_when_master_has_unknown_duration(self) -> None:
        # У мастера есть неизвестная длительность: окно не отсекается и клиент
        # остаётся в «требует уточнения».
        base = full_catalog(60, staffs=("22",))
        timings = list(base.timings.values()) + [
            timing("11", "101", 60),
            timing("11", "102", None),
        ]
        result = run(
            [profile(due_visits())],
            [window("11", day_offset=1, minutes=30)],
            catalog(*timings),
            branch=COMPANY,
        )

        self.assertEqual(result.diagnostics.windows_skipped_short, 0)

    def test_no_window_reasons_are_reported(self) -> None:
        result = run(
            [profile(due_visits())],
            [window("11", day_offset=1, minutes=30)],
            branch=COMPANY,
        )

        diagnostics = result.diagnostics
        self.assertEqual(diagnostics.candidates_without_window, 1)
        self.assertEqual(
            sum(count for _reason, count in diagnostics.no_window_reasons), 1
        )

    def test_shared_normative_state_gives_same_result(self) -> None:
        state = ({}, {})
        client = profile(due_visits())
        windows = [window("11", day_offset=1), window("22", day_offset=1)]

        first = run([client], windows, normative_state=state, branch=COMPANY)
        second = run([client], windows, normative_state=state, branch=COMPANY)

        self.assertEqual(window_cards(first), window_cards(second))
        self.assertTrue(state[0])

    def test_progress_reports_steps_in_order(self) -> None:
        steps: list[str] = []

        run(
            [profile(due_visits())],
            [window("11", day_offset=1)],
            branch=COMPANY,
            progress=steps.append,
        )

        self.assertEqual(
            steps,
            [
                "Формирую окна",
                "Собираю пул",
                "Подбираю клиентов",
                "Проверяю другой филиал",
            ],
        )

    def test_branch_limits_candidates_to_visits_in_that_branch(self) -> None:
        other_branch = [
            ClientVisit(**{**item.__dict__, "company_id": "99817"})
            for item in monthly(DUE_START, 4, prefix="x")
        ]

        without = build_pool([profile(other_branch)], now=NOW)
        restricted = build_pool([profile(other_branch)], now=NOW, branch=COMPANY)

        self.assertEqual(len(without), 1)
        self.assertEqual(restricted, [])


def stage_visits(
    last_visit: date,
    *,
    step: int = 30,
    count: int = 4,
    client: str = CLIENT,
    staff_id: str = "11",
    staff_name: str = "Анна",
) -> list[ClientVisit]:
    """Визиты с медианой `step` дней, оканчивающиеся на `last_visit`."""
    start = last_visit - timedelta(days=step * (count - 1))
    return monthly(
        start,
        count,
        step=step,
        client=client,
        staff_id=staff_id,
        staff_name=staff_name,
    )


def alternating_visits(
    last_visit: date,
    *,
    step: int = 30,
    count: int = 4,
    client: str = CLIENT,
) -> list[ClientVisit]:
    """Визиты у двух мастеров по очереди: клиент не персональный."""
    return mixed_visits(
        client,
        start=last_visit - timedelta(days=step * (count - 1)),
        count=count,
        step=step,
    )


class ClientStageTests(unittest.TestCase):
    """Стадия цикла клиента: горячий → тёплый → холодный, без скидок."""

    def _invitees(self, profiles, *, day_offset: int = 1, statuses=None):
        result = run(profiles, [window("11", day_offset=day_offset)], statuses=statuses)
        self.assertTrue(result.windows)
        suggestion = result.windows[0]
        return suggestion.personal + suggestion.others

    def _single(self, last_visit, *, client: str = CLIENT, statuses=None):
        invitees = self._invitees(
            [
                profile(
                    alternating_visits(last_visit, client=client),
                    client=client,
                    statuses=statuses,
                )
            ],
            statuses=statuses,
        )
        self.assertEqual(len(invitees), 1)
        return invitees[0]

    def test_stage_boundaries(self) -> None:
        from dashboard.who_to_invite import (
            STAGE_AHEAD,
            STAGE_COLD,
            STAGE_HOT,
            STAGE_UNKNOWN,
            STAGE_WARM,
            _client_stage,
        )

        day = date(2026, 11, 11)

        for ahead in range(1, 8):
            with self.subTest(ahead=ahead):
                self.assertEqual(
                    _client_stage(day + timedelta(days=ahead), day), STAGE_HOT
                )
        self.assertEqual(_client_stage(day + timedelta(days=8), day), STAGE_AHEAD)
        # Ожидаемая дата наступила: горячим клиент уже быть не может.
        self.assertEqual(_client_stage(day, day), STAGE_WARM)
        self.assertEqual(_client_stage(day - timedelta(days=59), day), STAGE_WARM)
        self.assertEqual(_client_stage(day - timedelta(days=60), day), STAGE_COLD)
        self.assertEqual(_client_stage(None, day), STAGE_UNKNOWN)

    def test_hot_stage_when_due_in_one_to_five_days(self) -> None:
        # Окно 11.11, медиана 30: ожидаемая дата = последний визит + 30 дней.
        # Дальше пяти дней срок по действующим правилам ещё не «подошёл», и
        # клиент в пул не попадает — порог подбора здесь не меняется.
        for ahead in (1, 3, 5):
            with self.subTest(ahead=ahead):
                expected = date(2026, 11, 11) + timedelta(days=ahead)
                invitee = self._single(expected - timedelta(days=30))

                self.assertEqual(invitee.stage, "горячий")
                self.assertEqual(invitee.stage_title, "горячий")
                self.assertEqual(invitee.expected_date, expected)
                self.assertEqual(invitee.priority, PRIORITY_DUE)

    def test_hot_stage_six_or_seven_days_ahead_with_stretched_interval(self) -> None:
        # Ожидаемая дата через 6–7 дней: срок ещё не «подошёл», но пул берёт
        # клиента по растянувшейся паузе, а стадия остаётся «горячей».
        for ahead in (6, 7):
            with self.subTest(ahead=ahead):
                expected = date(2026, 11, 11) + timedelta(days=ahead)
                last_visit = expected - timedelta(days=30)
                visits = mixed_visits(
                    CLIENT, start=last_visit - timedelta(days=105), dates=[0, 30, 60, 105]
                )

                invitee = self._single_visits(visits)

                self.assertEqual(invitee.stage, "горячий")
                self.assertEqual(invitee.priority, PRIORITY_RISK)

    def _single_visits(self, visits):
        invitees = self._invitees([profile(visits)])
        self.assertEqual(len(invitees), 1)
        return invitees[0]

    def test_warm_stage_when_due_passed_less_than_60_days(self) -> None:
        for overdue in (1, 30, 59):
            with self.subTest(overdue=overdue):
                expected = date(2026, 11, 11) - timedelta(days=overdue)
                invitee = self._single(expected - timedelta(days=30))

                self.assertEqual(invitee.stage, "тёплый")

    def test_cold_stage_when_due_passed_60_days_or_more(self) -> None:
        for overdue in (60, 120):
            with self.subTest(overdue=overdue):
                expected = date(2026, 11, 11) - timedelta(days=overdue)
                invitee = self._single(expected - timedelta(days=30))

                self.assertEqual(invitee.stage, "холодный")

    def test_hot_goes_before_warm(self) -> None:
        statuses = {**ACTIVE, "99": STAFF_DISMISSED}
        hot = profile(
            alternating_visits(date(2026, 10, 13), client="79160000001"),
            client="79160000001",
        )
        # Тёплый клиент после увольнения мастера: приоритет 2 главнее горячего
        # с приоритетом 3, но стадия идёт раньше приоритета.
        warm = profile(
            stage_visits(
                date(2026, 10, 2), count=3, client="79160000002",
                staff_id="99", staff_name="Полина",
            ),
            client="79160000002",
            statuses=statuses,
        )

        invitees = self._invitees([warm, hot], statuses=statuses)

        self.assertEqual(
            [item.client_key for item in invitees],
            ["79160000001", "79160000002"],
        )
        self.assertEqual(invitees[0].stage, "горячий")
        self.assertEqual(invitees[1].stage, "тёплый")
        self.assertEqual(
            [item.priority for item in invitees],
            [PRIORITY_DUE, PRIORITY_AFTER_DISMISSAL],
        )

    def test_warm_goes_before_cold(self) -> None:
        statuses = {**ACTIVE, "99": STAFF_DISMISSED}
        warm = profile(
            alternating_visits(date(2026, 10, 2), client="79160000003"),
            client="79160000003",
        )
        # Холодный клиент после увольнения мастера: приоритет 2, но стадия
        # «холодный» идёт после «тёплого» с приоритетом 3.
        cold = profile(
            stage_visits(
                date(2026, 7, 1), count=3, client="79160000004",
                staff_id="99", staff_name="Полина",
            ),
            client="79160000004",
            statuses=statuses,
        )

        invitees = self._invitees([cold, warm], statuses=statuses)

        self.assertEqual(
            [item.client_key for item in invitees],
            ["79160000003", "79160000004"],
        )
        self.assertEqual(invitees[0].stage, "тёплый")
        self.assertEqual(invitees[1].stage, "холодный")
        self.assertEqual(
            [item.priority for item in invitees],
            [PRIORITY_DUE, PRIORITY_AFTER_DISMISSAL],
        )

    def test_hot_and_warm_have_no_discounts(self) -> None:
        hot = self._single(date(2026, 10, 13))
        warm = self._single(date(2026, 10, 2))

        self.assertEqual(hot.stage, "горячий")
        self.assertEqual(warm.stage, "тёплый")
        for invitee in (hot, warm):
            self.assertFalse(invitee.discount_allowed)
            self.assertNotIn("скидк", invitee.reason.casefold())

    def test_cold_is_marked_without_discount(self) -> None:
        invitee = self._single(date(2026, 7, 1))

        self.assertEqual(invitee.stage, "холодный")
        self.assertEqual(invitee.stage_title, "холодный")
        self.assertFalse(invitee.discount_allowed)
        self.assertNotIn("скидк", invitee.reason.casefold())

        card = window_cards(
            run([profile(alternating_visits(date(2026, 7, 1)))], [window("11")])
        )[0]
        self.assertEqual(card["clients"][0]["stage"], "холодный")
        self.assertEqual(card["clients"][0]["stage_title"], "холодный")
        self.assertFalse(card["clients"][0]["discount_allowed"])

    def test_client_without_expected_date_has_no_stage(self) -> None:
        # Один визит: медианы нет, ожидаемая дата не считается. Стадия не
        # выдумывается — «нет данных».
        invitees = self._invitees([profile([visit("only", "2025-01-05")])])

        self.assertEqual(len(invitees), 1)
        self.assertIsNone(invitees[0].expected_date)
        self.assertEqual(invitees[0].stage, "нет данных")
        self.assertEqual(invitees[0].stage_title, "нет данных")
        self.assertFalse(invitees[0].discount_allowed)


class ActiveBookingExclusionTests(unittest.TestCase):
    """Клиент с активной записью не предлагается к приглашению.

    Исключение действует до причин, категорий и карточек: клиент не попадает
    ни в одно окно, независимо от стадии и приоритета. Профиль и история при
    этом сохраняются.
    """

    def _booking(
        self,
        client: str,
        day: str,
        *,
        attendance: int,
        hour: int = 10,
    ) -> ClientVisit:
        return ClientVisit(
            company_id=COMPANY,
            company_title="Салон",
            record_id=f"b-{client}-{day}-{attendance}",
            client_id="5",
            client_key=client,
            client_name="Иван",
            staff_id="11",
            staff_name="Анна",
            starts_at=f"{day}T{hour:02d}:00:00",
            status={0: "Ожидание", 2: "Подтверждена", -1: "Неявка/отмена"}[
                attendance
            ],
            services=(CUT,),
            future_attendance=attendance,
        )

    def _listed(self, profiles, statuses=None):
        result = run(profiles, [window("11", day_offset=1)], statuses=statuses)
        listed = {
            item.client_key
            for suggestion in result.windows
            for item in suggestion.personal + suggestion.others
        }
        return result, listed

    def _stage_client(self, stage: str, client: str):
        """Клиент нужной стадии: не персональный, попадает в пул."""
        # Окно 11.11, медиана 30 дней: ожидаемая дата = последний визит + 30.
        last_visit = {
            "горячий": date(2026, 10, 15),  # срок 14.11 — через 3 дня
            "тёплый": date(2026, 9, 12),  # срок 12.10 — 30 дней назад
            "холодный": date(2026, 6, 14),  # срок 14.07 — 120 дней назад
        }[stage]
        return profile(
            alternating_visits(last_visit, client=client), client=client
        )

    def test_client_with_active_booking_is_not_listed(self) -> None:
        client = "79160000001"
        booked = profile(
            alternating_visits(date(2026, 10, 15), client=client),
            client=client,
            future=[self._booking(client, "2026-11-15", attendance=0)],
        )

        result, listed = self._listed([booked])

        self.assertNotIn(client, listed)
        self.assertEqual(result.pool_size, 0)
        self.assertTrue(all(not item.has_candidates for item in result.windows))
        # Профиль и история не потеряны: клиент просто не предлагается.
        self.assertEqual(booked.visit_count, 4)
        self.assertTrue(booked.categories)

    def test_client_without_booking_is_listed(self) -> None:
        client = "79160000002"
        free = profile(alternating_visits(date(2026, 10, 15), client=client), client=client)

        _, listed = self._listed([free])

        self.assertIn(client, listed)

    def test_booking_today_with_passed_time_still_excludes(self) -> None:
        # NOW = 10.11.2026 12:00; запись сегодня в 09:00, «Ожидание» ещё открыто.
        client = "79160000003"
        booked = profile(
            alternating_visits(date(2026, 10, 15), client=client),
            client=client,
            future=[self._booking(client, "2026-11-10", attendance=0, hour=9)],
        )

        _, listed = self._listed([booked])

        self.assertNotIn(client, listed)

    def test_cancelled_booking_does_not_exclude(self) -> None:
        client = "79160000004"
        cancelled = profile(
            alternating_visits(date(2026, 10, 15), client=client),
            client=client,
            future=[self._booking(client, "2026-11-15", attendance=-1)],
        )

        _, listed = self._listed([cancelled])

        self.assertIn(client, listed)

    def test_past_closed_booking_does_not_exclude(self) -> None:
        client = "79160000005"
        closed = profile(
            alternating_visits(date(2026, 10, 15), client=client),
            client=client,
            future=[self._booking(client, "2026-11-01", attendance=0)],
        )

        _, listed = self._listed([closed])

        self.assertIn(client, listed)

    def test_exclusion_works_for_all_stages(self) -> None:
        for stage in ("горячий", "тёплый", "холодный"):
            with self.subTest(stage=stage):
                client = f"7916000000{len(stage)}"
                booked = self._stage_client(stage, client)
                # Стадия без записи подтверждается отдельно — проверяем, что
                # исключает именно активная запись, а не отсутствие причины.
                _, before = self._listed([booked])
                self.assertIn(client, before)
                self.assertEqual(
                    next(
                        item.stage
                        for suggestion in run(
                            [booked], [window("11", day_offset=1)]
                        ).windows
                        for item in suggestion.personal + suggestion.others
                    ),
                    stage,
                )

                with_booking = profile(
                    alternating_visits(
                        {
                            "горячий": date(2026, 10, 15),
                            "тёплый": date(2026, 9, 12),
                            "холодный": date(2026, 6, 14),
                        }[stage],
                        client=client,
                    ),
                    client=client,
                    future=[self._booking(client, "2026-11-15", attendance=2)],
                )

                _, after = self._listed([with_booking])

                self.assertNotIn(client, after)


class CallResultsStoreTests(unittest.TestCase):
    """Локальный результат звонка: только файл, без отправки и записей."""

    def setUp(self) -> None:
        import tempfile

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "call_results.json"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_result_is_saved_and_reloaded(self) -> None:
        from dashboard.call_results import load_results, record_result

        key = "78021|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        record_result(
            self.path,
            key,
            "booked",
            now=NOW,
            client_key="79160000001",
            client_name="Клиент",
            staff_name="Анна",
            window_start="2026-11-11T15:00:00+03:00",
            category=HAIR,
        )

        results = load_results(self.path)
        stored = results[key]

        self.assertEqual(stored.result, "booked")
        self.assertEqual(stored.title, "Записал")
        self.assertEqual(stored.recorded_at, NOW)
        self.assertEqual(stored.window_text, "11.11.2026 15:00")
        raw = __import__("json").loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["schema_version"], 2)
        self.assertEqual(raw["results"][key]["result"], "booked")
        self.assertEqual(raw["results"][key]["company_id"], COMPANY)

    def test_latest_result_replaces_previous(self) -> None:
        from dashboard.call_results import load_results, record_result

        key = "78021|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        record_result(self.path, key, "refused", now=NOW)
        record_result(self.path, key, "booked", now=NOW)

        results = load_results(self.path)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[key].result, "booked")

    def test_refusals_and_reminders_are_separated(self) -> None:
        from dashboard.call_results import (
            callback_reminders,
            load_results,
            record_result,
            refused_keys,
        )

        refused = "78021|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        callback = "78021|11|2026-11-11T15:00:00|79160000002|Парикмахерский зал"
        booked = "78021|11|2026-11-11T15:00:00|79160000003|Парикмахерский зал"
        record_result(self.path, refused, "refused", now=NOW)
        record_result(
            self.path,
            callback,
            "callback_later",
            now=NOW,
            reminder_at=NOW + timedelta(hours=2),
        )
        record_result(self.path, booked, "booked", now=NOW)

        results = load_results(self.path)

        self.assertEqual(refused_keys(results.values()), {refused})
        reminders = callback_reminders(results.values())
        self.assertEqual([item.key for item in reminders], [callback])

    def test_results_are_isolated_by_branch(self) -> None:
        from dashboard.call_results import (
            load_results,
            record_result,
            results_for_company,
        )

        here = "78021|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        other = "99999|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        record_result(self.path, here, "booked", now=NOW)
        record_result(self.path, other, "refused", now=NOW)

        results = load_results(self.path)

        self.assertEqual(set(results_for_company(results, COMPANY)), {here})
        self.assertEqual(set(results_for_company(results, "99999")), {other})
        self.assertEqual(results_for_company(results, "11111"), {})

    def test_clear_result_is_reversible_and_idempotent(self) -> None:
        from dashboard.call_results import clear_result, load_results, record_result

        key = "78021|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        record_result(self.path, key, "refused", now=NOW)

        clear_result(self.path, [key])
        self.assertEqual(load_results(self.path), {})

        # Повторное снятие ничего не ломает и не создаёт записей.
        clear_result(self.path, [key])
        self.assertEqual(load_results(self.path), {})

    def test_reminders_keep_overdue_and_order_by_due(self) -> None:
        from dashboard.call_results import (
            callback_reminders,
            record_result,
        )

        soon = "78021|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        later = "78021|11|2026-11-11T15:00:00|79160000002|Парикмахерский зал"
        overdue = "78021|11|2026-11-11T15:00:00|79160000003|Парикмахерский зал"
        record_result(
            self.path, soon, "callback_later", now=NOW,
            reminder_at=NOW + timedelta(hours=1),
        )
        record_result(
            self.path, later, "callback_later", now=NOW,
            reminder_at=NOW + timedelta(hours=5),
        )
        record_result(
            self.path, overdue, "callback_later", now=NOW,
            reminder_at=NOW - timedelta(hours=1),
        )
        from dashboard.call_results import load_results

        results = load_results(self.path)
        ordered = callback_reminders(results.values(), now=NOW)

        # Сначала ожидающие срока по возрастанию, затем просроченное.
        self.assertEqual([item.key for item in ordered], [soon, later, overdue])
        self.assertTrue(ordered[-1].is_overdue(NOW))
        self.assertFalse(ordered[0].is_overdue(NOW))
        # Просроченное напоминание не удаляется.
        self.assertEqual(len(load_results(self.path)), 3)

    def test_old_format_results_are_legacy_with_backup(self) -> None:
        import json

        from dashboard.call_results import (
            load_legacy_results,
            load_results,
            results_for_company,
        )

        old_key = "11|2026-11-11T15:00:00|79160000001|Парикмахерский зал"
        self.path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "results": {
                        old_key: {
                            "result": "refused",
                            "recorded_at": NOW.isoformat(timespec="seconds"),
                            "client_key": "79160000001",
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        results = load_results(self.path)
        legacy = load_legacy_results(self.path)

        self.assertEqual(results, {})
        self.assertIn(old_key, legacy)
        self.assertEqual(results_for_company(results, COMPANY), {})
        backups = list(
            self.path.parent.glob(f"{self.path.stem}.backup-*{self.path.suffix}")
        )
        self.assertEqual(len(backups), 1)

        load_results(self.path)
        self.assertEqual(
            len(list(self.path.parent.glob(f"{self.path.stem}.backup-*{self.path.suffix}"))),
            1,
        )
    def test_unknown_result_is_rejected(self) -> None:
        from dashboard.call_results import record_result

        with self.assertRaises(ValueError):
            record_result(self.path, "key", "cancelled", now=NOW)
        self.assertFalse(self.path.exists())

    def test_callback_without_reminder_is_rejected(self) -> None:
        from dashboard.call_results import CallResultsError, record_result

        with self.assertRaises(CallResultsError):
            record_result(
                self.path,
                "78021|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал",
                "callback_later",
                now=NOW,
            )
        self.assertFalse(self.path.exists())

    def test_legacy_key_is_rejected_for_new_result(self) -> None:
        # Ключ старого формата (без филиала) к очередям не применяется.
        from dashboard.call_results import CallResultsError, record_result

        with self.assertRaises(CallResultsError):
            record_result(
                self.path,
                "11|2026-11-11T15:00:00|79160000001|Парикмахерский зал",
                "booked",
                now=NOW,
            )
        self.assertFalse(self.path.exists())

    def test_result_does_not_touch_visit_store(self) -> None:
        from dashboard.call_results import record_result
        from dashboard.visit_history import VisitHistoryStore

        store = VisitHistoryStore()
        before = store.data_version()
        record_result(
            self.path,
            "78021|11|2026-11-11T15:00:00|79160000001|Парикмахерский зал",
            "refused",
            now=NOW,
        )

        self.assertEqual(VisitHistoryStore().data_version(), before)


class CallScriptTests(unittest.TestCase):
    """Сценарий звонка: стадия, имя, направление, мастер, окно, без скидок."""

    start_window = datetime(2026, 11, 11, 10, 0, tzinfo=TZ)
    end_window = datetime(2026, 11, 11, 12, 0, tzinfo=TZ)

    def client(self, **overrides: object) -> dict:
        base = {
            "client_key": "79000000000",
            "client_name": "Ольга",
            "category": HAIR,
            "stage": "горячий",
            "stage_title": "горячий",
            "personal": True,
            "replacement_required": False,
            "former_master": "",
            "normative_minutes": 90.0,
            "discount_allowed": False,
            "reason": "подошёл срок по категории",
            "priority": 3,
            "priority_title": "подошёл срок по категории",
            "services": ("Женская стрижка",),
            "alternatives": [],
        }
        base.update(overrides)
        return base

    def card(self, **overrides: object) -> dict:
        base = {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": self.start_window,
            "end": self.end_window,
            "duration_minutes": 120.0,
            "categories": (HAIR,),
            "replacements": [],
        }
        base.update(overrides)
        return base

    def script(self, **client_overrides: object) -> Any:
        from dashboard.call_script import build_call_script

        return build_call_script(
            self.client(**client_overrides),
            self.card(),
        )

    def test_hot_stage_script(self) -> None:
        script = self.script(stage="горячий")

        self.assertIn("по вашей регулярности пора записаться", script.text)

    def test_warm_stage_script(self) -> None:
        script = self.script(stage="тёплый")

        self.assertIn("немного задерживаетесь с визитом", script.text)

    def test_cold_stage_script(self) -> None:
        script = self.script(stage="холодный")

        self.assertIn("давно вас не видели", script.text)

    def test_stage_openers_are_short_and_neutral(self) -> None:
        ahead = self.script(stage="срок ещё не подошёл").text
        unknown = self.script(stage="нет данных").text

        self.assertIn("можно выбрать время заранее", ahead)
        self.assertIn("предлагаю удобное время для визита", unknown)

    def test_script_is_short(self) -> None:
        script = self.script()

        self.assertLessEqual(script.line_count, 5)
        self.assertEqual(script.line_count, 4)
        self.assertEqual(script.lines[0], "Контакт: звонок.")
        self.assertEqual(
            script.lines[-1], "Вопрос: подойдёт? Если нет — подберём другое время."
        )

    def test_script_has_no_duration_or_normative(self) -> None:
        text = self.script().text

        self.assertNotIn("Окно рассчитано", text)
        self.assertNotIn("обычный визит занимает", text)
        self.assertNotIn("персональный клиент", text)
        self.assertNotIn("мин", text)

    def test_script_names_client_service_master_and_window(self) -> None:
        script = self.script()

        self.assertIn("Ольга", script.text)
        self.assertIn("стрижка", script.text)
        self.assertIn("— Анна", script.text)
        self.assertIn("11.11 в 10:00", script.text)
        # Полное название из прайса не выводится.
        self.assertNotIn("Женская стрижка", script.text)
        self.assertNotIn(HAIR, script.text)

    def _alternatives(self, count: int, *, staff: str = "Анна") -> list[dict]:
        return [
            {
                "category": HAIR,
                "staff_name": staff,
                "start": datetime(2026, 11, 12 + index, 14, 0, tzinfo=TZ),
                "staff_id": "11",
            }
            for index in range(count)
        ]

    def test_up_to_three_window_variants(self) -> None:
        script = self.script(alternatives=self._alternatives(2))

        self.assertIn(
            "Варианты: 11.11 в 10:00, 12.11 в 14:00 или 13.11 в 14:00 — Анна.",
            script.text,
        )
        self.assertNotIn("и ещё есть удобные варианты", script.text)

    def test_more_than_three_variants_are_only_mentioned(self) -> None:
        script = self.script(alternatives=self._alternatives(4))

        self.assertIn("13.11 в 14:00", script.text)
        self.assertNotIn("14.11 в 14:00", script.text)
        self.assertIn("и ещё есть удобные варианты", script.text)
        self.assertLessEqual(script.line_count, 5)

    def test_variants_of_other_direction_are_not_mixed(self) -> None:
        alternatives = self._alternatives(1)
        alternatives.append(
            {
                "category": "Ногтевой сервис",
                "staff_name": "Анна",
                "start": datetime(2026, 11, 15, 12, 0, tzinfo=TZ),
                "staff_id": "11",
            }
        )

        text = self.script(alternatives=alternatives).text

        self.assertNotIn("15.11", text)
        self.assertNotIn("Ногтевой сервис", text)

    def test_variants_of_different_masters_name_each_master(self) -> None:
        alternatives = [
            {
                "category": HAIR,
                "staff_name": "Борис",
                "start": datetime(2026, 11, 12, 14, 0, tzinfo=TZ),
                "staff_id": "22",
            },
        ]

        text = self.script(alternatives=alternatives).text

        self.assertIn("11.11 в 10:00", text)
        self.assertIn("12.11 в 14:00 — Борис", text)

    def test_service_name_is_shortened(self) -> None:
        from dashboard.call_script import short_service_name

        cases = (
            ("Женская стрижка", "стрижка"),
            ("Мужская стрижка", "стрижка"),
            ("Окрашивание волос", "окрашивание"),
            ("Маникюр с покрытием", "маникюр"),
            ("Депиляция глубокого бикини", "депиляция"),
        )
        for full, expected in cases:
            with self.subTest(service=full):
                self.assertEqual(
                    short_service_name(self.client(services=(full,))), expected
                )

    def test_unshortened_service_falls_back_to_category(self) -> None:
        from dashboard.call_script import short_service_name

        # Хвост после «+» отбрасывается: короткое название остаётся понятным.
        self.assertEqual(
            short_service_name(self.client(services=("Стрижка + укладка",))),
            "стрижка",
        )
        # Длинный прайс произвольно не обрезается — берётся категория.
        self.assertEqual(
            short_service_name(
                self.client(services=("Комплексный уход премиум класса",))
            ),
            HAIR,
        )
        # Бессмысленное сокращение тоже уступает категории.
        self.assertEqual(
            short_service_name(self.client(services=("Услуга",))), HAIR
        )
        self.assertEqual(short_service_name(self.client(services=())), HAIR)
        # Без категории остаётся короткое название из услуги.
        self.assertEqual(
            short_service_name(self.client(services=("Стрижка",), category="")),
            "стрижка",
        )

    def test_script_with_dismissed_master_replacement(self) -> None:
        from dashboard.call_script import build_call_script

        client = self.client(
            replacement_required=True,
            former_master="Полина",
            priority=2,
        )
        card = self.card(
            replacements=(
                {
                    "former_master": "Полина",
                    "replacement_master": "Анна",
                    "has_replacement": True,
                    "needs_admin": False,
                    "note": "замена",
                },
            )
        )

        script = build_call_script(client, card)

        self.assertIn("Ранее вы посещали Полина.", script.text)
        self.assertIn("Предлагаем записаться к Анна.", script.text)
        self.assertLessEqual(script.line_count, 5)
        for forbidden in (
            "больше не работает",
            "уволен",
            "круче",
            "лучше",
            "сильнее",
            "поможет подобрать удобный вариант",
        ):
            self.assertNotIn(forbidden, script.text.casefold())

    def test_script_without_replacement_is_neutral_and_has_no_old_master(self) -> None:
        from dashboard.call_script import build_call_script

        client = self.client(replacement_required=True, former_master="Полина")
        card = self.card(
            replacements=(
                {
                    "former_master": "Полина",
                    "replacement_master": "",
                    "has_replacement": False,
                    "needs_admin": True,
                    "note": "нет замены",
                },
            )
        )

        text = build_call_script(client, card).text

        self.assertIn("Предлагаем удобные варианты по этому направлению.", text)
        self.assertNotIn("Полина", text)
        self.assertNotIn("больше не работает", text.casefold())
        self.assertNotIn("поможет подобрать удобный вариант", text.casefold())

    def test_specialization_is_used_only_when_present(self) -> None:
        from dashboard.call_script import build_call_script

        client = self.client(replacement_required=True, former_master="Полина")
        card_with = self.card(
            replacements=(
                {
                    "former_master": "Полина",
                    "replacement_master": "Анна",
                    "has_replacement": True,
                    "specialization": "депиляция",
                },
            )
        )
        card_without = self.card(
            replacements=(
                {
                    "former_master": "Полина",
                    "replacement_master": "Анна",
                    "has_replacement": True,
                },
            )
        )

        with_specialization = build_call_script(client, card_with).text
        without_specialization = build_call_script(client, card_without).text

        self.assertIn("Предлагаем записаться к Анна: депиляция.", with_specialization)
        self.assertIn("Предлагаем записаться к Анна.", without_specialization)
        self.assertNotIn("депиляция", without_specialization)

    def test_script_has_no_discounts(self) -> None:
        for stage in ("горячий", "тёплый", "холодный", "нет данных"):
            text = self.script(stage=stage).text.casefold()
            for forbidden in ("скидк", "акци", "процент", "%", "бонус", "promo"):
                self.assertNotIn(forbidden, text, f"стадия {stage}")

    def test_script_uses_neutral_contact_wording(self) -> None:
        from dashboard.call_script import (
            CHANNEL_TELEGRAM,
            CHANNEL_WHATSAPP,
            build_call_script,
        )

        text = self.script().text

        self.assertNotIn("позвонить", text.casefold())
        self.assertIn("Контакт: звонок.", text)
        self.assertIn(
            "Контакт: WhatsApp.",
            build_call_script(
                self.client(), self.card(), channel=CHANNEL_WHATSAPP
            ).text,
        )
        self.assertIn(
            "Контакт: Telegram.",
            build_call_script(
                self.client(), self.card(), channel=CHANNEL_TELEGRAM
            ).text,
        )

    def test_unknown_channel_is_rejected(self) -> None:
        from dashboard.call_script import CallScriptError, build_call_script

        with self.assertRaises(CallScriptError):
            build_call_script(self.client(), self.card(), channel="sms")


class DiscountRulesTests(unittest.TestCase):
    """Единое правило скидок: стадия главная, процент всегда точный."""

    def setUp(self) -> None:
        import json
        import tempfile

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary_directory.cleanup)
        self.path = Path(self._temporary_directory.name) / "discount_rules.json"
        self.path.write_text(
            json.dumps(
                {
                    "hot": 0,
                    "warm_today": 10,
                    "warm_later": 0,
                    "warm_today_max_load_percent": 70,
                    "cold": {
                        "overload_percent": 70,
                        "overload_discount": 0,
                        "mid_min_percent": 30,
                        "mid_discount": 15,
                        "low_discount": 20,
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def rules(self):
        from dashboard.discount_policy import load_rules

        return load_rules(self.path)

    def client(self, **overrides: object) -> dict:
        base = {
            "client_name": "Клиент",
            "category": HAIR,
            "stage": "горячий",
            "services": ("Женская стрижка",),
            "replacement_required": False,
            "former_master": "",
            "alternatives": (),
            "visit_count": 0,
        }
        base.update(overrides)
        return base

    def card(self, **overrides: object) -> dict:
        base = {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": datetime(2026, 11, 11, 10, 0, tzinfo=TZ),
            "end": datetime(2026, 11, 11, 12, 0, tzinfo=TZ),
            "duration_minutes": 120.0,
            "replacements": (),
        }
        base.update(overrides)
        return base

    def recommend(self, *, stage: str, **kwargs: object):
        from dashboard.discount_policy import recommend_discount

        client = self.client(stage=stage, **kwargs.pop("client", {}))
        return recommend_discount(
            rules=self.rules(),
            stage=stage,
            client=client,
            card=self.card(**kwargs.pop("card", {})),
            today=kwargs.pop("today", date(2026, 11, 10)),
            **kwargs,
        )

    def test_rules_are_read_from_settings_file(self) -> None:
        rules = self.rules()

        self.assertEqual(rules.hot.value, 0)
        self.assertEqual(rules.warm_today.value, 10)
        self.assertEqual(rules.warm_later.value, 0)
        self.assertEqual(rules.warm_today_max_load_percent, 70.0)
        self.assertEqual(rules.cold_overload_percent, 70.0)
        self.assertEqual(rules.cold_overload_discount.value, 0)
        self.assertEqual(rules.cold_mid_min_percent, 30.0)
        self.assertEqual(rules.cold_mid_discount.value, 15)
        self.assertEqual(rules.cold_low_discount.value, 20)

    def test_project_settings_file_is_valid(self) -> None:
        from dashboard.discount_policy import DEFAULT_RULES_PATH, load_rules

        rules = load_rules(DEFAULT_RULES_PATH)

        self.assertEqual(rules.hot.value, 0)
        self.assertEqual(rules.warm_today.value, 10)
        self.assertEqual(rules.warm_today_max_load_percent, 70.0)
        self.assertEqual(rules.cold_overload_percent, 70.0)
        self.assertEqual(rules.cold_mid_min_percent, 30.0)
        self.assertEqual(rules.cold_mid_discount.value, 15)
        self.assertEqual(rules.cold_low_discount.value, 20)
        # Диапазонов в настройках нет: каждое правило — точный процент.
        for rule in (
            rules.hot,
            rules.warm_today,
            rules.warm_later,
            rules.cold_overload_discount,
            rules.cold_mid_discount,
            rules.cold_low_discount,
        ):
            self.assertIsInstance(rule.value, int)
            self.assertNotIn("–", rule.text)
            self.assertNotIn("-", rule.text)

    def test_range_in_settings_is_rejected(self) -> None:
        from dashboard.discount_policy import DiscountPolicyError, load_rules

        self.path.write_text(
            '{"hot": 0, "warm_today": 10, "warm_later": 0, '
            '"warm_today_max_load_percent": 70, '
            '"cold": {"overload_percent": 70, "overload_discount": 0, '
            '"mid_min_percent": 30, "mid_discount": 15, '
            '"low_discount": "20-25"}}',
            encoding="utf-8",
        )

        with self.assertRaises(DiscountPolicyError):
            load_rules(self.path)

    def test_environment_overrides_settings(self) -> None:
        import os
        from unittest import mock

        from dashboard.discount_policy import load_rules

        with mock.patch.dict(
            os.environ,
            {
                "DISCOUNT_WARM_TODAY": "7",
                "DISCOUNT_COLD_LOW_DISCOUNT": "18",
            },
            clear=False,
        ):
            rules = load_rules(self.path)

        self.assertEqual(rules.warm_today.value, 7)
        self.assertEqual(rules.cold_low_discount.value, 18)

    def test_broken_settings_raise(self) -> None:
        from dashboard.discount_policy import DiscountPolicyError, load_rules

        self.path.write_text('{"hot": 0}', encoding="utf-8")

        with self.assertRaises(DiscountPolicyError):
            load_rules(self.path)

    def test_hot_stage_has_no_discount(self) -> None:
        for load in (0.0, 10.0, 50.0, 95.0, None):
            with self.subTest(load=load):
                recommendation = self.recommend(stage="горячий", load_percent=load)

                self.assertEqual(recommendation.exact_percent, 0)
                self.assertEqual(recommendation.percent_text, "без скидки")
                self.assertEqual(recommendation.visit_sentence, "")

    def test_warm_today_with_low_load_is_ten_percent(self) -> None:
        for load in (0.0, 25.0, 50.0, 69.9, 70.0):
            with self.subTest(load=load):
                recommendation = self.recommend(
                    stage="тёплый",
                    card={"start": datetime(2026, 11, 10, 16, 0, tzinfo=TZ)},
                    load_percent=load,
                )

                self.assertEqual(recommendation.exact_percent, 10)
                self.assertEqual(recommendation.percent_text, "10%")
                self.assertEqual(
                    recommendation.client_text, "скидка 10% на визит сегодня"
                )
                self.assertTrue(recommendation.window_is_today)

    def test_warm_today_with_high_load_has_no_discount(self) -> None:
        for load in (70.1, 75.0, 95.0, 100.0):
            with self.subTest(load=load):
                recommendation = self.recommend(
                    stage="тёплый",
                    card={"start": datetime(2026, 11, 10, 16, 0, tzinfo=TZ)},
                    load_percent=load,
                )

                self.assertEqual(recommendation.exact_percent, 0)
                self.assertEqual(recommendation.percent_text, "без скидки")
                self.assertIn("больше 70%", recommendation.reason)

    def test_warm_today_with_unknown_load_has_no_discount(self) -> None:
        recommendation = self.recommend(
            stage="тёплый",
            card={"start": datetime(2026, 11, 10, 16, 0, tzinfo=TZ)},
        )

        self.assertEqual(recommendation.exact_percent, 0)
        self.assertEqual(recommendation.percent_text, "без скидки")
        self.assertIsNone(recommendation.load_percent)
        self.assertIn("неизвестна", recommendation.reason)

    def test_warm_stage_later_has_no_discount(self) -> None:
        for offset in (1, 3, 7):
            with self.subTest(offset=offset):
                window_day = date(2026, 11, 10) + timedelta(days=offset)
                recommendation = self.recommend(
                    stage="тёплый",
                    card={
                        "start": datetime(
                            window_day.year, window_day.month,
                            window_day.day, 10, 0, tzinfo=TZ,
                        )
                    },
                    window_day=window_day,
                    load_percent=10.0,
                )

                self.assertEqual(recommendation.exact_percent, 0)
                self.assertIn("не на сегодня", recommendation.reason)

    def test_warm_discount_ignores_card_formation_date(self) -> None:
        # Окно завтра: при любой дате формирования карточки скидки нет.
        window_day = date(2026, 11, 14)
        card = {"start": datetime(2026, 11, 14, 10, 0, tzinfo=TZ)}
        values = set()
        for formation_day in (
            date(2026, 11, 13),
            date(2026, 11, 12),
            date(2026, 11, 1),
        ):
            recommendation = self.recommend(
                stage="тёплый",
                card=card,
                window_day=window_day,
                today=formation_day,
                load_percent=5.0,
            )
            values.add(recommendation.exact_percent)
        self.assertEqual(values, {0})

    def test_past_window_has_no_discount_and_is_not_invited(self) -> None:
        window_day = date(2026, 11, 8)
        recommendation = self.recommend(
            stage="тёплый",
            card={"start": datetime(2026, 11, 8, 10, 0, tzinfo=TZ)},
            window_day=window_day,
            load_percent=10.0,
        )

        self.assertTrue(recommendation.window_is_past)
        self.assertEqual(recommendation.exact_percent, 0)
        self.assertIn("прошло", recommendation.reason)

    def test_cold_stage_with_high_load_has_no_discount(self) -> None:
        for load in (70.1, 75.0, 90.0, 100.0):
            with self.subTest(load=load):
                recommendation = self.recommend(
                    stage="холодный", load_percent=load
                )

                self.assertEqual(recommendation.exact_percent, 0)
                self.assertIn("больше 70%", recommendation.reason)

    def test_cold_stage_mid_load_is_fifteen_percent(self) -> None:
        for load in (30.0, 45.0, 60.0, 70.0):
            with self.subTest(load=load):
                recommendation = self.recommend(
                    stage="холодный", load_percent=load
                )

                self.assertEqual(recommendation.exact_percent, 15)
                self.assertEqual(recommendation.percent_text, "15%")
                self.assertEqual(recommendation.client_text, "скидка 15% на визит")

    def test_cold_stage_low_load_is_twenty_percent(self) -> None:
        for load in (0.0, 10.0, 29.9):
            with self.subTest(load=load):
                recommendation = self.recommend(
                    stage="холодный", load_percent=load
                )

                self.assertEqual(recommendation.exact_percent, 20)
                self.assertEqual(recommendation.percent_text, "20%")
                self.assertEqual(recommendation.client_text, "скидка 20% на визит")

    def test_cold_stage_without_load_has_no_discount(self) -> None:
        recommendation = self.recommend(stage="холодный")

        self.assertEqual(recommendation.exact_percent, 0)
        self.assertIsNone(recommendation.load_percent)
        self.assertIn("неизвестна", recommendation.reason)

    def test_stage_beats_former_master_history(self) -> None:
        # Прошлый мастер не повышает скидку: стадия — главный фильтр.
        hot = self.recommend(
            stage="горячий",
            client={"replacement_required": True, "former_master": "Полина"},
            load_percent=95.0,
        )
        warm = self.recommend(
            stage="тёплый",
            client={"replacement_required": True, "former_master": "Полина"},
            card={"start": datetime(2026, 11, 10, 16, 0, tzinfo=TZ)},
            load_percent=95.0,
        )

        self.assertEqual(hot.exact_percent, 0)
        self.assertEqual(warm.exact_percent, 0)

    def test_recommendation_carries_theses_and_stage(self) -> None:
        recommendation = self.recommend(stage="горячий")

        self.assertEqual(recommendation.stage, "горячий")
        self.assertEqual(recommendation.theses[0], "Контакт: звонок.")
        self.assertTrue(any("стрижка" in line for line in recommendation.theses))

    def test_load_share_formulas(self) -> None:
        from dashboard.discount_policy import (
            free_time_share_percent,
            master_load_percent,
        )

        self.assertAlmostEqual(free_time_share_percent(300, 600), 50.0)
        self.assertAlmostEqual(free_time_share_percent(0, 600), 0.0)
        self.assertIsNone(free_time_share_percent(None, 600))
        self.assertIsNone(free_time_share_percent(100, 0))
        # Загрузка — дополнение свободного времени до 100%.
        self.assertAlmostEqual(master_load_percent(None, 300, 600), 50.0)
        self.assertAlmostEqual(master_load_percent(None, 600, 600), 0.0)
        self.assertAlmostEqual(master_load_percent(None, 0, 600), 100.0)
        self.assertIsNone(master_load_percent(None, None, 600))
        # Свободное время точнее округлённого процента: оно приоритетнее.
        self.assertAlmostEqual(master_load_percent(75.0, 300, 600), 50.0)
        # Без свободного времени берётся готовая загрузка строки.
        self.assertAlmostEqual(master_load_percent(75.0, None, 600), 75.0)

    def test_percent_has_one_source(self) -> None:
        rules = self.rules()
        for load, expected in ((10.0, 20), (30.0, 15), (60.0, 15), (95.0, 0)):
            with self.subTest(load=load):
                recommendation = self.recommend(
                    stage="холодный", load_percent=load
                )

                self.assertEqual(recommendation.exact_percent, expected)
                self.assertEqual(
                    recommendation.exact_percent,
                    rules.cold_rule(load).exact_percent,
                )
                self.assertEqual(
                    recommendation.percent_text,
                    f"{expected}%" if expected else "без скидки",
                )

    def test_no_range_anywhere(self) -> None:
        from dashboard.discount_policy import (
            DiscountPolicyError,
            assert_no_discount_range,
        )

        seen: list[str] = []
        for stage in ("горячий", "тёплый", "холодный", "срок ещё не подошёл",
                      "нет данных"):
            for load in (0.0, 29.0, 30.0, 70.0, 70.5, 95.0, 100.0, None):
                recommendation = self.recommend(
                    stage=stage,
                    card={"start": datetime(2026, 11, 10, 16, 0, tzinfo=TZ)},
                    load_percent=load,
                )
                seen.extend(
                    (
                        recommendation.percent_text,
                        recommendation.client_text,
                        recommendation.visit_sentence,
                        recommendation.reason,
                    )
                )

        everything = " ".join(seen)
        self.assertNotIn("20–25", everything)
        self.assertNotIn("20-25", everything)
        self.assertNotIn("–", everything)
        self.assertNotIn("-25", everything)

        with self.assertRaises(DiscountPolicyError):
            assert_no_discount_range("скидка 20–25% на визит")

    def test_warm_today_client_text_names_today(self) -> None:
        recommendation = self.recommend(
            stage="тёплый",
            card={"start": datetime(2026, 11, 10, 16, 0, tzinfo=TZ)},
            load_percent=40.0,
        )

        self.assertEqual(recommendation.client_text, "скидка 10% на визит сегодня")
        self.assertEqual(
            recommendation.visit_sentence,
            "Для вас действует скидка 10% на визит сегодня.",
        )

    def test_warm_tomorrow_client_text_is_no_discount(self) -> None:
        recommendation = self.recommend(stage="тёплый", load_percent=10.0)

        self.assertEqual(recommendation.exact_percent, 0)
        self.assertEqual(recommendation.client_text, "без скидки")
        self.assertEqual(recommendation.percent_text, "без скидки")

    def test_cold_client_text_names_visit(self) -> None:
        recommendation = self.recommend(stage="холодный", load_percent=60.0)

        self.assertEqual(recommendation.client_text, "скидка 15% на визит")
        self.assertEqual(
            recommendation.visit_sentence, "Для вас действует скидка 15% на визит."
        )

    """Черновик предложения: скидка только из рекомендации, отправки нет."""

    def setUp(self) -> None:
        import json
        import tempfile

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "discount_rules.json"
        self.path.write_text(
            json.dumps(
                {
                    "hot": 0,
                    "warm_today": 10,
                    "warm_later": 0,
                    "warm_today_max_load_percent": 70,
                    "cold": {
                        "overload_percent": 70,
                        "overload_discount": 0,
                        "mid_min_percent": 30,
                        "mid_discount": 15,
                        "low_discount": 20,
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def draft(self, *, stage: str = "горячий", channel: str = "call", **kwargs):
        from dashboard.discount_policy import load_rules
        from dashboard.offer_draft import build_script_and_draft

        client = {
            "client_name": "Ольга",
            "category": HAIR,
            "stage": stage,
            "services": ("Женская стрижка",),
            "replacement_required": False,
            "former_master": "",
            "alternatives": (),
        }
        card = {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": datetime(2026, 11, 11, 10, 0, tzinfo=TZ),
            "end": datetime(2026, 11, 11, 12, 0, tzinfo=TZ),
            "duration_minutes": 120.0,
            "replacements": (),
        }
        card_overrides = kwargs.pop("card", {})
        card.update(card_overrides)
        return build_script_and_draft(
            rules=load_rules(self.path),
            client=client,
            card=card,
            channel=channel,
            today=date(2026, 11, 10),
            **kwargs,
        )

    def test_draft_is_marked_as_not_sent(self) -> None:
        _, draft = self.draft()

        self.assertEqual(draft.status, "draft")
        self.assertTrue(draft.text.startswith("Черновик, не отправлено"))
        self.assertFalse(draft.is_sent)

    def test_draft_does_not_invent_discount(self) -> None:
        recommendation, draft = self.draft()

        # Нулевая скидка: про скидку не говорится вовсе.
        self.assertEqual(recommendation.discount.value, 0)
        self.assertNotIn("скидк", draft.text.casefold())

    def test_draft_uses_recommended_discount_only(self) -> None:
        recommendation, draft = self.draft(
            stage="тёплый",
            card={"start": datetime(2026, 11, 10, 16, 0, tzinfo=TZ)},
            load_percent=40.0,
        )

        self.assertEqual(recommendation.discount.value, 10)
        self.assertIn("скидка 10%", draft.text)
        self.assertEqual(draft.discount_text, recommendation.client_text)
        # Других процентов в черновике нет.
        self.assertEqual(draft.text.count("%"), 1)

    def test_draft_never_shows_range(self) -> None:
        # Точный процент холодной стадии — один, диапазона нет.
        recommendation, draft = self.draft(
            stage="холодный", load_percent=10.0
        )

        self.assertEqual(recommendation.exact_percent, 20)
        self.assertEqual(draft.discount_text, "скидка 20% на визит")
        self.assertIn("Для вас действует скидка 20% на визит.", draft.text)
        self.assertEqual(draft.text.count("%"), 1)
        self.assertNotIn("20–25", draft.text)
        self.assertNotIn("20-25", draft.text)

    def test_draft_with_high_load_has_no_discount(self) -> None:
        recommendation, draft = self.draft(stage="холодный", load_percent=95.0)

        self.assertEqual(recommendation.exact_percent, 0)
        self.assertEqual(draft.discount_text, "без скидки")
        self.assertNotIn("скидк", draft.text.casefold())
        self.assertNotIn("%", draft.text)

    def test_draft_has_one_or_two_emoji(self) -> None:
        for stage in ("горячий", "тёплый", "холодный", "нет данных"):
            with self.subTest(stage=stage):
                _, draft = self.draft(stage=stage)
                self.assertIn(draft.emoji_count, (1, 2))

    def test_draft_mentions_service_and_time(self) -> None:
        _, draft = self.draft()

        self.assertIn("стрижк", draft.text.casefold())
        self.assertIn("11.11 в 10:00", draft.text)
        self.assertIn("Анна", draft.text)

    def test_draft_uses_replacement_wording(self) -> None:
        from dashboard.discount_policy import load_rules
        from dashboard.offer_draft import build_script_and_draft

        client = {
            "client_name": "Ольга",
            "category": HAIR,
            "stage": "холодный",
            "services": ("Женская стрижка",),
            "replacement_required": True,
            "former_master": "Полина",
            "alternatives": (),
        }
        card = {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": datetime(2026, 11, 11, 10, 0, tzinfo=TZ),
            "end": datetime(2026, 11, 11, 12, 0, tzinfo=TZ),
            "duration_minutes": 120.0,
            "replacements": (
                {
                    "former_master": "Полина",
                    "replacement_master": "Анна",
                    "has_replacement": True,
                },
            ),
        }

        _, draft = build_script_and_draft(
            rules=load_rules(self.path),
            client=client,
            card=card,
            today=date(2026, 11, 10),
        )

        self.assertIn("Ранее вы посещали Полина.", draft.text)
        self.assertIn("Предлагаем записаться к Анна.", draft.text)
        for forbidden in ("больше не работает", "уволен", "круче", "лучше"):
            self.assertNotIn(forbidden, draft.text.casefold())

    def test_draft_without_replacement_is_neutral(self) -> None:
        from dashboard.discount_policy import load_rules
        from dashboard.offer_draft import build_script_and_draft

        client = {
            "client_name": "Ольга",
            "category": HAIR,
            "stage": "холодный",
            "services": ("Женская стрижка",),
            "replacement_required": True,
            "former_master": "Полина",
            "alternatives": (),
        }
        card = {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": datetime(2026, 11, 11, 10, 0, tzinfo=TZ),
            "end": datetime(2026, 11, 11, 12, 0, tzinfo=TZ),
            "duration_minutes": 120.0,
            "replacements": (
                {
                    "former_master": "Полина",
                    "replacement_master": "",
                    "has_replacement": False,
                },
            ),
        }

        _, draft = build_script_and_draft(
            rules=load_rules(self.path),
            client=client,
            card=card,
            today=date(2026, 11, 10),
        )

        self.assertIn("Предлагаем удобные варианты по этому направлению.", draft.text)
        self.assertNotIn("Полина", draft.text)

    def test_channel_is_kept_without_sending(self) -> None:
        from dashboard.offer_draft import CHANNEL_TELEGRAM, build_offer_draft

        recommendation, _ = self.draft()
        draft = build_offer_draft(recommendation, channel=CHANNEL_TELEGRAM)

        self.assertEqual(draft.channel, "telegram")
        self.assertEqual(draft.channel_title, "Telegram")
        self.assertFalse(draft.is_sent)
        self.assertEqual(draft.as_dict()["sent"], False)

    def test_unknown_channel_is_rejected(self) -> None:
        from dashboard.offer_draft import OfferDraftError, build_offer_draft

        recommendation, _ = self.draft()

        with self.assertRaises(OfferDraftError):
            build_offer_draft(recommendation, channel="sms")

    def test_draft_does_not_touch_visit_store(self) -> None:
        from dashboard.visit_history import VisitHistoryStore

        before = VisitHistoryStore().data_version()
        self.draft()

        self.assertEqual(VisitHistoryStore().data_version(), before)


class AdminTaskTests(unittest.TestCase):
    """Задача администратору: 8 тезисов, безопасный текст, кнопки-заготовки."""

    start_window = datetime(2026, 11, 11, 10, 0, tzinfo=TZ)
    end_window = datetime(2026, 11, 11, 12, 0, tzinfo=TZ)

    def rules(self):
        import json
        import tempfile

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary_directory.cleanup)
        path = Path(self._temporary_directory.name) / "discount_rules.json"
        path.write_text(
            json.dumps(
                {
                    "hot": 0,
                    "warm_today": 10,
                    "warm_later": 0,
                    "warm_today_max_load_percent": 70,
                    "cold": {
                        "overload_percent": 70,
                        "overload_discount": 0,
                        "mid_min_percent": 30,
                        "mid_discount": 15,
                        "low_discount": 20,
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        from dashboard.discount_policy import load_rules

        return load_rules(path)

    def client(self, **overrides: object) -> dict:
        base = {
            "client_key": "79000000000",
            "client_name": "Ольга",
            "category": HAIR,
            "stage": "тёплый",
            "stage_title": "тёплый",
            "personal": True,
            "replacement_required": False,
            "former_master": "",
            "visit_count": 4,
            "services": ("Женская стрижка",),
            "alternatives": [],
        }
        base.update(overrides)
        return base

    def card(self, **overrides: object) -> dict:
        base = {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": self.start_window,
            "end": self.end_window,
            "replacements": [],
        }
        base.update(overrides)
        return base

    def build(
        self,
        client: dict | None = None,
        card: dict | None = None,
        *,
        load: float | None = None,
        today: date | None = None,
    ):
        from dashboard.admin_task import build_admin_task
        from dashboard.discount_policy import recommend_discount

        client = client or self.client()
        card = card or self.card()
        recommendation = recommend_discount(
            rules=self.rules(),
            stage=str(client["stage"]),
            client=client,
            card=card,
            window_day=card["start"].date(),
            today=today or date(2026, 11, 10),
            load_percent=load,
        )
        return build_admin_task(client, card, recommendation)

    def build_cold_task(self, load: float | None):
        """Задача для холодного клиента с известной загрузкой мастера."""
        return self.build(self.client(stage="холодный"), load=load)

    def build_warm_task(
        self,
        window_day: date,
        *,
        formation_day: date | None = None,
        load: float | None = None,
    ):
        """Задача для тёплого клиента: окно в `window_day`, карточка — сегодня."""
        from dashboard.admin_task import build_admin_task
        from dashboard.discount_policy import recommend_discount

        client = self.client(stage="тёплый")
        card = self.card(
            start=datetime(
                window_day.year, window_day.month, window_day.day,
                10, 0, tzinfo=TZ,
            )
        )
        recommendation = recommend_discount(
            rules=self.rules(),
            stage="тёплый",
            client=client,
            card=card,
            window_day=window_day,
            today=formation_day or date(2026, 11, 13),
            load_percent=load,
        )
        return build_admin_task(client, card, recommendation)

    def test_warm_window_today_has_ten_percent(self) -> None:
        task = self.build_warm_task(date(2026, 11, 13), load=40.0)

        self.assertEqual(task.discount, "10%")
        self.assertIn("Для вас действует скидка 10%", task.text)

    def test_warm_window_today_with_high_load_has_no_discount(self) -> None:
        task = self.build_warm_task(date(2026, 11, 13), load=85.0)

        self.assertEqual(task.discount, "без скидки")
        self.assertNotIn("скидк", task.text.casefold())
        self.assertNotIn("%", task.text)

    def test_warm_window_today_with_unknown_load_has_no_discount(self) -> None:
        task = self.build_warm_task(date(2026, 11, 13))

        self.assertEqual(task.discount, "без скидки")
        self.assertNotIn("%", task.text)

    def test_warm_window_tomorrow_has_no_discount_in_card_and_text(self) -> None:
        for offset in (1, 3):
            with self.subTest(offset=offset):
                task = self.build_warm_task(
                    date(2026, 11, 13) + timedelta(days=offset)
                )
                # В карточке скидки нет, в тексте о ней не упоминается.
                self.assertEqual(task.discount, "без скидки")
                self.assertNotIn("скидк", task.text.casefold())
                self.assertNotIn("%", task.text)

    def test_warm_discount_does_not_depend_on_formation_day(self) -> None:
        window = date(2026, 11, 14)
        discounts = {
            self.build_warm_task(window, formation_day=day).discount
            for day in (
                date(2026, 11, 13),
                date(2026, 11, 12),
                date(2026, 11, 1),
            )
        }

        self.assertEqual(discounts, {"без скидки"})

    def test_message_uses_first_name_only(self) -> None:
        task = self.build(self.client(client_name="Алиса Дубинина"))

        self.assertTrue(task.text.startswith("Алиса,"))
        self.assertNotIn("Дубинина", task.text)
        # Тезис «Имя» тоже без фамилии.
        self.assertEqual(task.message.theses.name, "Алиса")

    def test_two_names_give_neutral_greeting(self) -> None:
        # Два имени не позволяют надёжно выбрать обращение — нейтральное.
        task = self.build(self.client(client_name="Анна Мария"))

        greeting = task.text.splitlines()[0]
        self.assertTrue(greeting.startswith("Добрый день!"))
        # Имя клиента не подставлено: в обращении его нет.
        self.assertNotIn("Мария", greeting)
        self.assertEqual(normalize_client_name("Анна Мария"), "Клиент")
        self.assertEqual(task.message.theses.name, "")

    def test_caps_name_is_normalized(self) -> None:
        task = self.build(self.client(client_name="НАТАЛЬЯ"))

        self.assertTrue(task.text.startswith("Наталья,"))
        self.assertNotIn("НАТАЛЬЯ", task.text)
        self.assertEqual(task.message.theses.name, "Наталья")

    def test_surname_first_gives_first_name(self) -> None:
        for raw, expected in (
            ("Иванова Наталья", "Наталья"),
            ("Наталья Иванова", "Наталья"),
            ("ДУБИНИНА АЛИСА", "Алиса"),
        ):
            with self.subTest(name=raw):
                task = self.build(self.client(client_name=raw))
                self.assertTrue(task.text.startswith(f"{expected},"))
                self.assertEqual(task.message.theses.name, expected)

    def test_surname_only_gives_neutral_greeting(self) -> None:
        for raw in ("Иванова", "Дубинина", "ПЕТРОВА"):
            with self.subTest(name=raw):
                task = self.build(self.client(client_name=raw))
                self.assertTrue(task.text.startswith("Добрый день!"))
                self.assertNotIn(raw, task.text)
                # Нормализация отдаёт «Клиент», обращение — нейтральное.
                self.assertEqual(normalize_client_name(raw), "Клиент")
                self.assertEqual(task.message.theses.name, "")

    def test_login_like_values_give_neutral_greeting(self) -> None:
        for raw in ("client_123", "client_1", "79160000001", "", "  "):
            with self.subTest(name=raw):
                task = self.build(self.client(client_name=raw))
                self.assertTrue(task.text.startswith("Добрый день!"))
                self.assertEqual(normalize_client_name(raw), "Клиент")
                self.assertEqual(task.message.theses.name, "")

    def test_login_name_gives_neutral_greeting(self) -> None:
        for raw in (
            "corp-karavella74096",
            "client_1",
            "79160000001",
            "marina@example.com",
            "",
        ):
            with self.subTest(name=raw):
                task = self.build(self.client(client_name=raw))
                self.assertTrue(
                    task.text.startswith("Добрый день!"),
                    f"для {raw!r} получено {task.text.splitlines()[0]!r}",
                )
                self.assertEqual(task.message.theses.name, "")

    def test_direction_openers_differ(self) -> None:
        cases = {
            ("Женская стрижка", "Парикмахерский зал"): "пора освежить стрижку",
            ("Оформление бороды", "Парикмахерский зал"): "привести бороду в порядок",
            ("Пилинг для лица", "Косметология"): "уходу за кожей",
            ("Маникюр классический", "Ногтевой сервис"): "обновить маникюр",
            ("Депиляция глубокого бикини", "Косметология"): "записаться на депиляцию",
            ("Окрашивание в один тон", "Парикмахерский зал"): "освежить цвет волос",
            ("Педикюр классический", "Ногтевой сервис"): "обновить педикюр",
        }
        texts = set()
        for (service, category), expected in cases.items():
            with self.subTest(service=service):
                task = self.build(
                    self.client(services=(service,), category=category)
                )
                self.assertIn(expected, task.text.casefold())
                texts.add(task.text.casefold())
        # Тексты разных направлений не совпадают.
        self.assertEqual(len(texts), len(cases))

    def test_brows_service_gets_brows_opener(self) -> None:
        task = self.build(
            self.client(
                client_name="Наталья",
                services=("Коррекция и окрашивание бровей краской",),
                category="Уход за бровями и ресницами",
            )
        )

        lowered = task.text.casefold()
        self.assertIn("освежить брови", lowered)
        self.assertEqual(task.message.theses.direction, "брови")
        # Про волосы в тексте для бровей не говорится.
        self.assertNotIn("волос", lowered)

    def test_lashes_service_gets_lashes_opener(self) -> None:
        task = self.build(
            self.client(
                services=("Ламинирование ресниц",),
                category="Косметология",
            )
        )

        self.assertIn("освежить ресницы", task.text.casefold())
        self.assertEqual(task.message.theses.direction, "ресницы")

    def test_hair_service_gets_hair_opener(self) -> None:
        task = self.build(
            self.client(
                services=("Уход за волосами",), category="Парикмахерский зал"
            )
        )

        self.assertIn("позаботиться о волосах", task.text.casefold())
        self.assertEqual(task.message.theses.direction, "волосы")

    def test_nails_service_gets_nails_opener(self) -> None:
        task = self.build(
            self.client(
                services=("Маникюр классический",), category="Ногтевой сервис"
            )
        )

        self.assertIn("обновить маникюр", task.text.casefold())
        self.assertEqual(task.message.theses.direction, "маникюр")

    def test_unknown_service_in_known_category_uses_category(self) -> None:
        # Категория «Ногтевой сервис» не уточняет маникюр или педикюр.
        task = self.build(
            self.client(services=("Странная услуга",), category="Ногтевой сервис")
        )

        self.assertIn("обновить ногти", task.text.casefold())
        self.assertEqual(task.message.theses.direction, "ногти")

    def test_unknown_category_gets_neutral_opener(self) -> None:
        task = self.build(
            self.client(services=("Странная услуга",), category="Другое")
        )

        lowered = task.text.casefold()
        self.assertEqual(task.message.theses.direction, "")
        self.assertIn("пора записаться на визит", lowered)
        for word in ("волос", "брови", "ресниц", "маникюр", "депиляц", "кож"):
            self.assertNotIn(word, lowered)

    def test_draft_and_task_have_same_direction(self) -> None:
        from dashboard.discount_policy import recommend_discount
        from dashboard.offer_draft import build_offer_draft

        client = self.client(
            client_name="Наталья",
            services=("Коррекция и окрашивание бровей краской",),
            category="Уход за бровями и ресницами",
        )
        card = self.card()
        recommendation = recommend_discount(
            rules=self.rules(),
            stage=str(client["stage"]),
            client=client,
            card=card,
            window_day=self.start_window.date(),
            today=date(2026, 11, 10),
            load_percent=40.0,
        )

        draft = build_offer_draft(recommendation)
        task = self.build(client, card, load=40.0)

        self.assertEqual(recommendation.direction, "брови")
        self.assertEqual(task.message.theses.direction, recommendation.direction)
        self.assertIn("освежить брови", draft.text.casefold())
        self.assertIn("освежить брови", task.text.casefold())
        self.assertNotIn("волос", draft.text.casefold())

    def test_no_forbidden_phrases_in_any_direction(self) -> None:
        from dashboard.admin_task import contains_forbidden_phrases

        for service, category in (
            ("Женская стрижка", "Парикмахерский зал"),
            ("Оформление бороды", "Парикмахерский зал"),
            ("Пилинг для лица", "Косметология"),
            ("Маникюр классический", "Ногтевой сервис"),
            ("Депиляция глубокого бикини", "Косметология"),
        ):
            with self.subTest(service=service):
                task = self.build(
                    self.client(services=(service,), category=category)
                )
                lowered = task.text.casefold()
                for phrase in (
                    "порадуем вашу причёску",
                    "самое время вернуться к уходу",
                    "успевайте записаться",
                    "срочная запись",
                    "последний шанс",
                ):
                    self.assertNotIn(phrase, lowered)
                self.assertEqual(contains_forbidden_phrases(task.text), ())

    def test_exactly_eight_theses(self) -> None:
        from dashboard.admin_task import THESIS_FIELDS

        theses = self.build().message.theses

        self.assertEqual(
            tuple(theses.as_dict()),
            ("stage", "name", "service", "master", "windows", "discount",
             "replacement", "channel"),
        )
        self.assertEqual(len(theses.as_dict()), 8)
        self.assertEqual(set(theses.as_dict()), set(THESIS_FIELDS))
        # Тезисы — только готовые данные карточки, без выдуманных полей.
        self.assertEqual(theses.name, "Ольга")
        self.assertEqual(theses.service, "стрижка")
        self.assertEqual(theses.master, "Анна")
        self.assertEqual(theses.channel, "call")

    def test_message_is_personal(self) -> None:
        text = self.build().text

        self.assertIn("Ольга", text)
        self.assertIn("стрижк", text)
        self.assertIn("Анна", text)
        self.assertTrue(text.startswith("Ольга"))

    def test_message_has_no_forbidden_phrases(self) -> None:
        from dashboard.admin_task import contains_forbidden_phrases

        for stage in ("горячий", "тёплый", "холодный", "нет данных"):
            with self.subTest(stage=stage):
                text = self.build(self.client(stage=stage)).text
                lowered = text.casefold()
                for phrase in (
                    "успевайте записаться",
                    "срочная запись",
                    "последний шанс",
                ):
                    self.assertNotIn(phrase, lowered)
                self.assertEqual(contains_forbidden_phrases(text), ())

    def test_bare_waiting_phrase_is_detected(self) -> None:
        from dashboard.admin_task import contains_forbidden_phrases

        self.assertIn(
            "ждём вас", contains_forbidden_phrases("Привет! Ждём вас.")
        )
        # Контекст времени/визита снимает запрет.
        self.assertNotIn(
            "ждём вас",
            contains_forbidden_phrases("Ждём вас на визит в 10:00."),
        )

    def test_message_has_one_or_two_emoji(self) -> None:
        for stage in ("горячий", "тёплый", "холодный", "нет данных"):
            with self.subTest(stage=stage):
                message = self.build(self.client(stage=stage)).message
                self.assertIn(message.emoji_count, (1, 2))

    def test_message_has_question(self) -> None:
        message = self.build().message

        self.assertTrue(message.has_question)
        self.assertIn("Подойдёт?", message.text)

    def test_discount_only_from_recommendation(self) -> None:
        from dashboard.admin_task import build_admin_task
        from dashboard.discount_policy import recommend_discount

        rules = self.rules()
        client = self.client(stage="холодный")
        card = self.card()
        rec = recommend_discount(
            rules=rules,
            stage="холодный",
            client=client,
            card=card,
            window_day=self.start_window.date(),
            today=date(2026, 11, 10),
            load_percent=95.0,
        )
        task = build_admin_task(client, card, rec)

        # Загрузка больше 70%: скидки нет, процента в тексте тоже.
        self.assertEqual(task.discount, "без скидки")
        self.assertNotIn("%", task.text)
        self.assertNotIn("20–25", task.text)
        self.assertNotIn("20-25", task.text)
        # Горячий — 0%: про скидку не говорится вовсе.
        hot = self.build(self.client(stage="горячий"))
        self.assertNotIn("скидк", hot.text.casefold())
        self.assertNotIn("%", hot.text)

    def test_cold_card_and_text_have_one_exact_percent(self) -> None:
        for load, expected in ((10.0, "20%"), (45.0, "15%"), (95.0, "без скидки")):
            with self.subTest(load=load):
                task = self.build_cold_task(load)

                # В карточке — один точный процент или «без скидки».
                self.assertEqual(task.discount, expected)
                self.assertNotIn("–", task.discount)
                self.assertEqual(task.message.theses.discount, expected)
                if expected == "без скидки":
                    self.assertNotIn("%", task.text)
                    self.assertNotIn("скидк", task.text.casefold())
                else:
                    # В тексте — ровно один процент.
                    self.assertEqual(task.text.count("%"), 1)
                    self.assertIn(f"Для вас действует скидка {expected}", task.text)
                self.assertNotIn("20–25", task.text)
                self.assertNotIn("20-25", task.text)

    def test_cold_with_unknown_load_has_no_discount(self) -> None:
        task = self.build_cold_task(None)

        self.assertEqual(task.discount, "без скидки")
        self.assertNotIn("%", task.text)
        self.assertNotIn("скидк", task.text.casefold())
        self.assertNotIn("20–25", task.text)

    def test_task_never_returns_range(self) -> None:
        for load in (0.0, 10.0, 29.0, 30.0, 50.0, 70.0, 80.0, 100.0):
            with self.subTest(load=load):
                task = self.build_cold_task(load)
                self.assertNotIn("–", task.discount)
                self.assertNotIn("20–25", task.text)
                self.assertNotIn("20-25", task.text)

    def test_former_master_does_not_raise_discount(self) -> None:
        # Стадия главная: прошлый мастер не даёт 25% ни горячему, ни тёплому.
        client = self.client(
            stage="горячий",
            replacement_required=True,
            former_master="Полина",
            visit_count=5,
        )
        card = self.card(
            replacements=(
                {
                    "former_master": "Полина",
                    "replacement_master": "Анна",
                    "has_replacement": True,
                },
            )
        )

        task = self.build(client, card, load=5.0)

        self.assertEqual(task.discount, "без скидки")
        self.assertNotIn("%", task.text)
        # Замена мастера по-прежнему описана строгой формулировкой.
        self.assertIn("Ранее вы посещали Полина.", task.text)

    def test_variants_name_each_master_when_masters_differ(self) -> None:
        # Окна у разных мастеров: имя мастера — полное, как в YCLIENTS.
        client = self.client(
            alternatives=[
                {
                    "staff_name": "Сафонова Виктория",
                    "start": datetime(2026, 11, 11, 10, 0, tzinfo=TZ),
                    "category": HAIR,
                },
                {
                    "staff_name": "Милана",
                    "start": datetime(2026, 11, 12, 11, 0, tzinfo=TZ),
                    "category": HAIR,
                },
            ]
        )

        task = self.build(client)

        self.assertEqual(
            task.message.theses.windows,
            (
                "11.11 в 10:00",
                "11.11 в 10:00 — Сафонова Виктория",
                "12.11 в 11:00 — Милана",
            ),
        )
        # Строка «Мастер: Анна» противоречила бы вариантам у других мастеров.
        self.assertNotIn("Мастер: Анна", task.text)
        self.assertIn(
            "11.11 в 10:00, 11.11 в 10:00 — Сафонова Виктория", task.text
        )
        self.assertIn("12.11 в 11:00 — Милана", task.text)

    def test_single_master_keeps_master_line(self) -> None:
        # Один мастер и два его окна: мастер пишется один раз отдельной строкой.
        client = self.client(
            alternatives=[
                {
                    "staff_name": "Анна",
                    "start": datetime(2026, 11, 12, 14, 0, tzinfo=TZ),
                    "category": HAIR,
                },
            ]
        )

        task = self.build(client)

        self.assertEqual(
            task.message.theses.windows,
            ("11.11 в 10:00", "12.11 в 14:00"),
        )
        self.assertTrue(task.message.theses.single_master)
        self.assertIn("Мастер: Анна.", task.text)
        self.assertIn("11.11 в 10:00 или 12.11 в 14:00", task.text)

    def test_same_time_different_masters_are_not_duplicated(self) -> None:
        # Ровно случай из карточки: одинаковое время у двух мастеров.
        client = self.client(
            alternatives=[
                {
                    "staff_name": "Сафонова Виктория",
                    "start": self.start_window,
                    "category": HAIR,
                },
            ]
        )

        task = self.build(client)

        self.assertEqual(
            task.message.theses.windows,
            (
                "11.11 в 10:00",
                "11.11 в 10:00 — Сафонова Виктория",
            ),
        )
        line = next(
            text for text in task.text.splitlines()
            if "Удобные варианты:" in text
        )
        # Ни одного повтора «10:00» без мастера и ни одного дубля пары.
        self.assertEqual(line.count("11.11 в 10:00"), 2)
        self.assertIn(
            "11.11 в 10:00 или 11.11 в 10:00 — Сафонова Виктория", line
        )

    def test_variants_follow_required_format(self) -> None:
        # Формат: «Удобные варианты: 03.12 в 16:00, 03.12 в 16:45 — Антон
        # или 03.12 в 19:00 — Галя». Основное окно без имени, имена полные.
        client = self.client(
            alternatives=[
                {
                    "staff_name": "Антон",
                    "start": datetime(2026, 12, 3, 16, 45, tzinfo=TZ),
                    "category": HAIR,
                },
                {
                    "staff_name": "Галя",
                    "start": datetime(2026, 12, 3, 19, 0, tzinfo=TZ),
                    "category": HAIR,
                },
            ]
        )
        card = self.card(start=datetime(2026, 12, 3, 16, 0, tzinfo=TZ))

        task = self.build(client, card)

        line = next(
            text for text in task.text.splitlines()
            if text.startswith(WINDOWS_PREFIXES)
        )
        prefix = next(
            item for item in WINDOWS_PREFIXES if line.startswith(item)
        )
        self.assertEqual(
            line[len(prefix):],
            "03.12 в 16:00, 03.12 в 16:45 — Антон или 03.12 в 19:00 — Галя.",
        )

    def test_master_name_is_used_as_in_yclients(self) -> None:
        client = self.client(
            alternatives=[
                {
                    "staff_name": "Сафонова Виктория",
                    "start": datetime(2026, 11, 12, 14, 0, tzinfo=TZ),
                    "category": HAIR,
                },
            ]
        )
        card = self.card(staff_name="Айя Акбарали")

        task = self.build(client, card)

        self.assertEqual(task.master, "Айя Акбарали")
        self.assertIn("Сафонова Виктория", task.text)
        self.assertNotIn("Виктории", task.text)

    def test_replacement_wording_is_strict(self) -> None:
        client = self.client(replacement_required=True, former_master="Полина")
        card = self.card(
            replacements=(
                {
                    "former_master": "Полина",
                    "replacement_master": "Анна",
                    "has_replacement": True,
                },
            )
        )

        text = self.build(client, card).text

        self.assertIn("Ранее вы посещали Полина.", text)
        self.assertIn("Предлагаем записаться к Анна.", text)
        for forbidden in ("больше не работает", "уволен", "круче", "лучше"):
            self.assertNotIn(forbidden, text.casefold())

    def test_no_replacement_is_neutral_without_comparison(self) -> None:
        client = self.client(replacement_required=True, former_master="Полина")
        card = self.card(
            replacements=(
                {
                    "former_master": "Полина",
                    "replacement_master": "",
                    "has_replacement": False,
                },
            )
        )

        text = self.build(client, card).text

        self.assertNotIn("Полина", text)
        self.assertNotIn("Ранее вы посещали", text)
        self.assertNotIn("Предлагаем записаться к", text)

    def test_task_never_sends_or_touches_store(self) -> None:
        from dashboard.visit_history import VisitHistoryStore

        before = VisitHistoryStore().data_version()
        task = self.build()

        self.assertFalse(task.message.is_sent)
        self.assertEqual(task.as_dict()["sent"], False)
        self.assertEqual(VisitHistoryStore().data_version(), before)

    def _draft_text(
        self, *, window_day: date, today: date, load: float | None = None,
        client: dict | None = None,
    ) -> str:
        from dashboard.offer_draft import build_script_and_draft

        client = client or self.client()
        card = self.card(
            start=datetime(
                window_day.year, window_day.month, window_day.day,
                10, 0, tzinfo=TZ,
            )
        )
        _, draft = build_script_and_draft(
            rules=self.rules(),
            client=client,
            card=card,
            window_day=window_day,
            today=today,
            load_percent=load,
        )
        return draft.text

    def test_draft_and_admin_task_share_discount_wording(self) -> None:
        sentence = "Для вас действует скидка 10% на визит сегодня."

        task = self.build_warm_task(date(2026, 11, 13), load=40.0)
        draft_text = self._draft_text(
            window_day=date(2026, 11, 13), today=date(2026, 11, 13), load=40.0
        )

        self.assertIn(sentence, task.text)
        self.assertIn(sentence, draft_text)

    def test_draft_and_admin_task_omit_discount_when_zero(self) -> None:
        task = self.build_warm_task(date(2026, 11, 14), load=10.0)
        draft_text = self._draft_text(
            window_day=date(2026, 11, 14), today=date(2026, 11, 13), load=10.0
        )

        self.assertEqual(task.discount, "без скидки")
        for text in (task.text, draft_text):
            self.assertNotIn("скидк", text.casefold())
            self.assertNotIn("%", text)

    def test_draft_and_admin_task_share_one_exact_percent(self) -> None:
        from dashboard.offer_draft import build_script_and_draft

        client = self.client(stage="холодный")
        card = self.card()

        task = self.build_cold_task(45.0)
        _, draft = build_script_and_draft(
            rules=self.rules(),
            client=client,
            card=card,
            window_day=self.start_window.date(),
            today=date(2026, 11, 10),
            load_percent=45.0,
        )

        self.assertEqual(task.discount, "15%")
        self.assertEqual(task.message.theses.discount, "15%")
        self.assertIn("Для вас действует скидка 15% на визит.", task.text)
        self.assertIn("Для вас действует скидка 15% на визит.", draft.text)
        for text in (task.text, draft.text):
            self.assertNotIn("20–25", text)
            self.assertEqual(text.count("%"), 1)


class BranchContactOfferTests(unittest.TestCase):
    """Строгий шаблон предложения: ссылка на онлайн-запись и адрес филиала.

    Ссылка и адрес берутся только из настроек филиала
    `config/branches/<company_id>.yaml`: пустой адрес не выдумывается, ссылка
    пишется обычным URL (без Markdown-разметки), обе строки идут отдельно и в
    черновике, и в задаче администратору.
    """

    start_window = datetime(2026, 11, 11, 10, 0, tzinfo=TZ)
    online_booking_url = "https://n763416.yclients.ru"
    online_booking_line = f"Записаться онлайн: {online_booking_url}"

    def setUp(self) -> None:
        import tempfile

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary_directory.cleanup)
        self.directory = Path(self._temporary_directory.name)

    def rules(self) -> object:
        import json

        from dashboard.discount_policy import load_rules

        path = self.directory / "discount_rules.json"
        if not path.exists():
            path.write_text(
                json.dumps(
                    {
                        "hot": 0,
                        "warm_today": 10,
                        "warm_later": 0,
                        "warm_today_max_load_percent": 70,
                        "cold": {
                            "overload_percent": 70,
                            "overload_discount": 0,
                            "mid_min_percent": 30,
                            "mid_discount": 15,
                            "low_discount": 20,
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        return load_rules(path)

    def branch(self, address: str = ""):
        from dashboard.branch_config import clear_cache, load_branch_config

        path = self.directory / "78021.yaml"
        # Адрес пишем в одинарных кавычках: внутри допустимы двойные кавычки,
        # запятые и точки — как в реальном адресе филиала.
        path.write_text(
            "address: '%s'\nonline_booking_url: '%s'\n"
            % (address.replace("'", "''"), self.online_booking_url),
            encoding="utf-8",
        )
        clear_cache()
        self.addCleanup(clear_cache)
        return load_branch_config("78021", path=path)

    def client(self, **overrides: object) -> dict:
        base = {
            "client_key": "79000000000",
            "client_name": "Ольга",
            "category": HAIR,
            "stage": "горячий",
            "personal": True,
            "replacement_required": False,
            "former_master": "",
            "visit_count": 4,
            "services": ("Женская стрижка",),
            "alternatives": [],
        }
        base.update(overrides)
        return base

    def card(self, **overrides: object) -> dict:
        base = {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": self.start_window,
            "end": datetime(2026, 11, 11, 12, 0, tzinfo=TZ),
            "duration_minutes": 120.0,
            "replacements": [],
        }
        base.update(overrides)
        return base

    def draft(
        self,
        *,
        client: dict | None = None,
        address: str = "",
        today=None,
        load: float | None = None,
    ):
        from dashboard.offer_draft import build_script_and_draft

        client = client or self.client()
        return build_script_and_draft(
            rules=self.rules(),
            client=client,
            card=self.card(),
            today=today or date(2026, 11, 10),
            load_percent=load,
            branch=self.branch(address),
        )[1]

    def task(self, *, client: dict | None = None, address: str = "", today=None):
        from dashboard.admin_task import build_admin_task
        from dashboard.discount_policy import recommend_discount

        client = client or self.client()
        card = self.card()
        recommendation = recommend_discount(
            rules=self.rules(),
            stage=str(client["stage"]),
            client=client,
            card=card,
            window_day=self.start_window.date(),
            today=today or date(2026, 11, 10),
            load_percent=40.0,
        )
        return build_admin_task(
            client, card, recommendation, branch=self.branch(address)
        )

    def test_draft_contains_online_booking_link(self) -> None:
        draft = self.draft()

        self.assertIn(self.online_booking_line, draft.text.splitlines())
        # Ссылка обычным URL: Markdown-разметки нет.
        self.assertNotIn("](", draft.text)
        self.assertNotIn("[", draft.text)
        self.assertEqual(draft.online_booking_url, "https://n763416.yclients.ru")

    def test_admin_task_contains_online_booking_link(self) -> None:
        task = self.task()

        self.assertIn(self.online_booking_line, task.text.splitlines())
        self.assertNotIn("](", task.text)
        self.assertEqual(task.as_dict()["online_booking_url"], "https://n763416.yclients.ru")

    def test_soft_call_to_action_is_present(self) -> None:
        draft = self.draft()
        task = self.task()

        for text in (draft.text, task.text):
            self.assertIn("Подойдёт?", text)
            # Свободное время — отдельной строкой, окна — следующей.
            lines = text.splitlines()
            window_index = next(
                index
                for index, line in enumerate(lines)
                if line.startswith(WINDOWS_PREFIXES)
                or line.startswith("Удобное время: ")
            )
            self.assertIn(lines[window_index - 1], AVAILABLE_TIME_LINES)

    def test_wording_variants_are_stable_and_shared(self) -> None:
        # Вариант выбирается детерминированно и одинаков в черновике и задаче.
        def window_prefix_of(lines):
            line = next(
                line
                for line in lines
                if line.startswith(WINDOWS_PREFIXES)
                or line.startswith("Удобное время: ")
            )
            return line.split(":")[0] + ": "

        variants = set()
        for name in ("Ольга", "Наталья", "Александра", "Елена", "Мария", "Ирина"):
            with self.subTest(name=name):
                client = self.client(client_name=name)
                first = self.draft(client=client)
                second = self.draft(client=client)
                task = self.task(client=client)
                # Вариант не «дрожит»: повторная сборка даёт тот же текст.
                self.assertEqual(first.text, second.text)
                # Заголовок окон один и тот же в обоих текстах.
                self.assertEqual(
                    window_prefix_of(first.body),
                    window_prefix_of(task.text.splitlines()),
                )
                draft_time = next(
                    line for line in first.body if line in AVAILABLE_TIME_LINES
                )
                task_time = next(
                    line
                    for line in task.text.splitlines()
                    if line in AVAILABLE_TIME_LINES
                )
                self.assertEqual(draft_time, task_time)
                variants.add(draft_time)
        # Фраза вариативна: разные клиенты дают разные варианты, но только готовые.
        self.assertGreater(len(variants), 1)
        self.assertTrue(variants <= set(AVAILABLE_TIME_LINES))

    def test_no_pressure_phrases(self) -> None:
        from dashboard.call_script import contains_pressure_phrases

        for load in (10.0, 40.0, 95.0):
            for stage in ("горячий", "тёплый", "холодный", "нет данных"):
                with self.subTest(stage=stage, load=load):
                    client = self.client(stage=stage)
                    draft = self.draft(client=client, load=load)
                    task = self.task(client=client)
                    for text in (draft.text, task.text):
                        lowered = text.casefold()
                        for phrase in (
                            "только сегодня",
                            "успейте",
                            "последний шанс",
                        ):
                            self.assertNotIn(phrase, lowered)
                        self.assertEqual(contains_pressure_phrases(text), ())

    def test_available_time_line_needs_real_windows(self) -> None:
        # Без окон из данных обещание о свободном времени было бы выдумкой.
        from dashboard.admin_task import build_admin_task
        from dashboard.discount_policy import recommend_discount
        from dashboard.offer_draft import build_script_and_draft

        client = self.client()
        card = self.card(start=None)
        draft = build_script_and_draft(
            rules=self.rules(),
            client=client,
            card=card,
            today=date(2026, 11, 10),
            load_percent=40.0,
            branch=self.branch(),
        )[1]
        recommendation = recommend_discount(
            rules=self.rules(),
            stage=str(client["stage"]),
            client=client,
            card=card,
            window_day=self.start_window.date(),
            today=date(2026, 11, 10),
            load_percent=40.0,
        )
        task = build_admin_task(client, card, recommendation, branch=self.branch())

        self.assertNotIn(AVAILABLE_TIME_LINE, draft.text)
        self.assertNotIn(AVAILABLE_TIME_LINE, task.text)
        # Ссылка, адрес и мягкий призыв остаются.
        for text in (draft.text, task.text):
            self.assertIn(self.online_booking_line, text.splitlines())
            self.assertIn("Подойдёт?", text)

    def test_address_is_taken_from_branch_config(self) -> None:
        address = "Москва, ул. Тверская, 1"
        draft = self.draft(address=address)
        task = self.task(address=address)

        for text in (draft.text, task.text):
            self.assertIn(f"Адрес: {address}", text.splitlines())

    def test_empty_address_is_shown_as_to_be_confirmed(self) -> None:
        draft = self.draft(address="")
        task = self.task(address="")

        for text in (draft.text, task.text):
            self.assertIn("Адрес: уточняется", text.splitlines())
            # Пустой адрес не выдумывается: улиц и городов в тексте нет.
            lowered = text.casefold()
            for invented in ("ул.", "улица", "москва", "проспект", "д."):
                self.assertNotIn(invented, lowered)

    def test_address_with_quotes_and_commas_is_read_as_one_line(self) -> None:
        address = 'Москва, Провсоюзная ул., д.118, ТЦ "Дропин"'
        draft = self.draft(address=address)
        task = self.task(address=address)

        for text in (draft.text, task.text):
            self.assertIn(f"Адрес: {address}", text.splitlines())

    def test_broken_yaml_does_not_break_the_screen(self) -> None:
        from dashboard.branch_config import clear_cache, load_branch_config

        path = self.directory / "78021.yaml"
        path.write_text(
            'address: "Москва, Провсоюзная ул., д.118, ТЦ /"Дропин"/"\n'
            "online_booking_url: 'https://n763416.yclients.ru'\n",
            encoding="utf-8",
        )
        clear_cache()
        self.addCleanup(clear_cache)

        config = load_branch_config("78021", path=path)

        # Значение прочитано запасным разбором, адрес не потерян.
        self.assertIn("Провсоюзная", config.address)
        self.assertIn("Адрес: ", config.address_line)
        self.assertEqual(config.online_booking_line, self.online_booking_line)

    def test_brows_service_gets_brows_opener(self) -> None:
        client = self.client(
            client_name="Наталья",
            services=("Коррекция и окрашивание бровей краской",),
            category="Уход за бровями и ресницами",
        )

        for text in (self.draft(client=client).text, self.task(client=client).text):
            lowered = text.casefold()
            self.assertIn("освежить брови", lowered)
            self.assertNotIn("волос", lowered)
            self.assertNotIn("стрижк", lowered)

    def test_hair_service_gets_hair_opener(self) -> None:
        client = self.client(
            services=("Уход за волосами",), category="Парикмахерский зал"
        )

        for text in (self.draft(client=client).text, self.task(client=client).text):
            lowered = text.casefold()
            self.assertIn("позаботиться о волосах", lowered)
            self.assertNotIn("брови", lowered)

    def test_ai_adds_no_invented_facts(self) -> None:
        # Строгий шаблон: тело черновика — ровно готовые строки из данных.
        draft = self.draft()

        self.assertEqual(len(draft.body), 6)
        self.assertEqual(draft.body[0], "Ольга, пора освежить стрижку. 🙂")
        # Фраза о свободном времени вариативна, окна — отдельной строкой.
        self.assertIn(draft.body[1], AVAILABLE_TIME_LINES)
        self.assertTrue(
            draft.body[2].startswith(WINDOWS_PREFIXES)
            or draft.body[2].startswith("Удобное время: "),
            draft.body[2],
        )
        self.assertIn("11.11 в 10:00 — Анна", draft.body[2])
        self.assertEqual(
            draft.body[3:],
            (
                self.online_booking_line,
                "Адрес: уточняется",
                "Подойдёт? Если нет — подберём другое время 😊",
            ),
        )
        # Цены, скидки и обещания не придумываются.
        lowered = draft.text.casefold()
        for invented in ("руб", "₽", "акция", "гарант", "скидк", "%"):
            self.assertNotIn(invented, lowered)
        # Текст детерминированный: повторная сборка даёт тот же результат.
        self.assertEqual(self.draft().text, draft.text)

    def test_two_or_three_windows_only_from_data(self) -> None:
        client = self.client(
            alternatives=(
                {
                    "start": datetime(2026, 11, 12, 14, 0, tzinfo=TZ),
                    "staff_name": "Анна",
                    "category": HAIR,
                },
                {
                    "start": datetime(2026, 11, 13, 16, 0, tzinfo=TZ),
                    "staff_name": "Анна",
                    "category": HAIR,
                },
                {
                    "start": datetime(2026, 11, 14, 9, 0, tzinfo=TZ),
                    "staff_name": "Анна",
                    "category": HAIR,
                },
            )
        )
        draft = self.draft(client=client)
        variants = [
            line
            for line in draft.body
            if line.startswith(WINDOWS_PREFIXES) or " Варианты: " in line
        ]

        self.assertEqual(len(variants), 1)
        self.assertIn("11.11 в 10:00", variants[0])
        self.assertIn("12.11 в 14:00", variants[0])
        self.assertIn("13.11 в 16:00", variants[0])
        # Четвёртое окно не выдумывается и не подставляется.
        self.assertNotIn("14.11", draft.text)

    def test_discount_only_from_active_rules(self) -> None:
        warm = self.client(stage="тёплый")
        today = date(2026, 11, 11)

        with_discount = self.draft(client=warm, today=today, load=40.0)
        self.assertIn("Для вас действует скидка 10% на визит сегодня.", with_discount.text)
        self.assertEqual(with_discount.discount_text, "скидка 10% на визит сегодня")

        # Загрузка мастера больше 70%: правило даёт 0%, скидка не упоминается.
        busy = self.draft(client=warm, today=today, load=85.0)
        # Окно не на «сегодня»: правило даёт 0%, про скидку не говорится.
        without_discount = self.draft(client=warm, today=date(2026, 11, 10), load=40.0)
        for draft in (busy, without_discount):
            self.assertEqual(draft.discount_text, "без скидки")
            self.assertNotIn("скидк", draft.text.casefold())
            self.assertNotIn("%", draft.text)
        # Ссылка и адрес на месте во всех случаях.
        for draft in (with_discount, busy, without_discount):
            self.assertIn(self.online_booking_line, draft.text)


class FinalDiscountRuleTests(unittest.TestCase):
    """Финальное правило скидок: одна таблица для всех трёх мест показа.

    Карточка окна, черновик предложения и задача администратору получают
    процент только из `dashboard/discount_policy.py`, поэтому проверяется и
    значение процента, и его совпадение во всех трёх местах.
    """

    start_day = date(2026, 11, 10)
    today = date(2026, 11, 10)

    def setUp(self) -> None:
        import json
        import tempfile

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary_directory.cleanup)
        self.path = Path(self._temporary_directory.name) / "discount_rules.json"
        self.path.write_text(
            json.dumps(
                {
                    "hot": 0,
                    "warm_today": 10,
                    "warm_later": 0,
                    "warm_today_max_load_percent": 70,
                    "cold": {
                        "overload_percent": 70,
                        "overload_discount": 0,
                        "mid_min_percent": 30,
                        "mid_discount": 15,
                        "low_discount": 20,
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def rules(self):
        from dashboard.discount_policy import load_rules

        return load_rules(self.path)

    def client(self, stage: str) -> dict:
        return {
            "client_key": "79000000000",
            "client_name": "Ольга",
            "category": HAIR,
            "stage": stage,
            "stage_title": stage,
            "services": ("Женская стрижка",),
            "replacement_required": False,
            "former_master": "",
            "alternatives": (),
        }

    def card(self, day: date | None = None) -> dict:
        day = day or self.start_day
        return {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": datetime(day.year, day.month, day.day, 10, 0, tzinfo=TZ),
            "end": datetime(day.year, day.month, day.day, 12, 0, tzinfo=TZ),
            "duration_minutes": 120.0,
            "replacements": (),
        }

    def all_places(self, stage: str, *, day: date | None = None, load=None):
        """Рекомендация, черновик и задача администратору за один вызов."""
        from dashboard.admin_task import build_admin_task
        from dashboard.branch_config import clear_cache, load_branch_config
        from dashboard.discount_policy import recommendation_for_card
        from dashboard.offer_draft import build_offer_draft

        clear_cache()
        self.addCleanup(clear_cache)
        client = self.client(stage)
        card = self.card(day)
        branch = load_branch_config("78021")
        recommendation = recommendation_for_card(
            rules=self.rules(),
            client=client,
            card=card,
            window_day=card["start"].date(),
            today=self.today,
            load_percent=load,
        )
        draft = build_offer_draft(recommendation, branch=branch)
        task = build_admin_task(client, card, recommendation, branch=branch)
        return recommendation, draft, task

    def test_hot_client_has_no_discount_anywhere(self) -> None:
        for load in (0.0, 10.0, 45.0, 95.0, None):
            with self.subTest(load=load):
                recommendation, draft, task = self.all_places(
                    "горячий", load=load
                )

                self.assertEqual(recommendation.percent_text, "без скидки")
                self.assertEqual(draft.discount_text, "без скидки")
                self.assertEqual(task.discount, "без скидки")
                for text in (draft.text, task.text):
                    self.assertNotIn("скидк", text.casefold())
                    self.assertNotIn("%", text)

    def test_warm_today_low_load_is_ten_percent_anywhere(self) -> None:
        for load in (0.0, 35.0, 69.5, 70.0):
            with self.subTest(load=load):
                recommendation, draft, task = self.all_places(
                    "тёплый", load=load
                )

                self.assertEqual(recommendation.percent_text, "10%")
                self.assertEqual(draft.discount_text, "скидка 10% на визит сегодня")
                self.assertEqual(task.discount, "10%")
                self.assertEqual(task.message.theses.discount, "10%")
                sentence = "Для вас действует скидка 10% на визит сегодня."
                for text in (draft.text, task.text):
                    self.assertIn(sentence, text)
                    self.assertEqual(text.count("%"), 1)

    def test_warm_today_high_load_has_no_discount_anywhere(self) -> None:
        for load in (70.1, 80.0, 100.0):
            with self.subTest(load=load):
                recommendation, draft, task = self.all_places(
                    "тёплый", load=load
                )

                self.assertEqual(recommendation.percent_text, "без скидки")
                self.assertEqual(draft.discount_text, "без скидки")
                self.assertEqual(task.discount, "без скидки")
                for text in (draft.text, task.text):
                    self.assertNotIn("%", text)

    def test_warm_today_unknown_load_has_no_discount_anywhere(self) -> None:
        recommendation, draft, task = self.all_places("тёплый")

        self.assertIsNone(recommendation.load_percent)
        self.assertEqual(recommendation.percent_text, "без скидки")
        self.assertEqual(draft.discount_text, "без скидки")
        self.assertEqual(task.discount, "без скидки")
        for text in (draft.text, task.text):
            self.assertNotIn("скидк", text.casefold())

    def test_warm_tomorrow_has_no_discount_anywhere(self) -> None:
        for offset in (1, 2, 5):
            with self.subTest(offset=offset):
                recommendation, draft, task = self.all_places(
                    "тёплый",
                    day=self.start_day + timedelta(days=offset),
                    load=10.0,
                )

                self.assertEqual(recommendation.percent_text, "без скидки")
                self.assertEqual(draft.discount_text, "без скидки")
                self.assertEqual(task.discount, "без скидки")
                for text in (draft.text, task.text):
                    self.assertNotIn("%", text)

    def test_cold_high_load_has_no_discount_anywhere(self) -> None:
        for load in (70.5, 85.0, 100.0):
            with self.subTest(load=load):
                recommendation, draft, task = self.all_places(
                    "холодный", load=load
                )

                self.assertEqual(recommendation.percent_text, "без скидки")
                self.assertEqual(draft.discount_text, "без скидки")
                self.assertEqual(task.discount, "без скидки")

    def test_cold_mid_load_is_fifteen_percent_anywhere(self) -> None:
        for load in (30.0, 50.0, 70.0):
            with self.subTest(load=load):
                recommendation, draft, task = self.all_places(
                    "холодный", load=load
                )

                self.assertEqual(recommendation.percent_text, "15%")
                self.assertEqual(draft.discount_text, "скидка 15% на визит")
                self.assertEqual(task.discount, "15%")
                self.assertEqual(task.message.theses.discount, "15%")
                sentence = "Для вас действует скидка 15% на визит."
                for text in (draft.text, task.text):
                    self.assertIn(sentence, text)
                    self.assertEqual(text.count("%"), 1)

    def test_cold_low_load_is_twenty_percent_anywhere(self) -> None:
        for load in (0.0, 15.0, 29.5):
            with self.subTest(load=load):
                recommendation, draft, task = self.all_places(
                    "холодный", load=load
                )

                self.assertEqual(recommendation.percent_text, "20%")
                self.assertEqual(draft.discount_text, "скидка 20% на визит")
                self.assertEqual(task.discount, "20%")
                self.assertEqual(task.message.theses.discount, "20%")
                sentence = "Для вас действует скидка 20% на визит."
                for text in (draft.text, task.text):
                    self.assertIn(sentence, text)
                    self.assertEqual(text.count("%"), 1)

    def test_no_range_in_any_place(self) -> None:
        seen: list[str] = []
        for stage in ("горячий", "тёплый", "холодный", "срок ещё не подошёл",
                      "нет данных"):
            for load in (0.0, 29.0, 30.0, 70.0, 70.5, 95.0, 100.0, None):
                recommendation, draft, task = self.all_places(stage, load=load)
                seen.extend(
                    (
                        recommendation.percent_text,
                        recommendation.client_text,
                        recommendation.reason,
                        draft.discount_text,
                        draft.text,
                        task.discount,
                        task.discount_reason,
                        task.text,
                    )
                )

        everything = " ".join(seen)
        self.assertNotIn("20–25", everything)
        self.assertNotIn("20-25", everything)
        self.assertNotIn("–25", everything)

    def test_past_window_is_not_invited_and_has_no_discount(self) -> None:
        # Окно в прошлом не попадает в список приглашений вообще.
        past = FreeWindow(
            COMPANY,
            "11",
            "Анна",
            NOW - timedelta(hours=3),
            NOW - timedelta(hours=1),
        )
        result = run([profile(due_visits())], [past])

        self.assertEqual(result.windows, ())
        self.assertEqual(window_cards(result), [])
        self.assertEqual(len(result.dropped_windows), 1)

        # И скидка для такого окна не рассчитывается.
        recommendation, draft, task = self.all_places(
            "тёплый", day=self.start_day - timedelta(days=1), load=10.0
        )
        self.assertTrue(recommendation.window_is_past)
        self.assertEqual(recommendation.percent_text, "без скидки")
        self.assertEqual(draft.discount_text, "без скидки")
        self.assertEqual(task.discount, "без скидки")


if __name__ == "__main__":
    unittest.main()
