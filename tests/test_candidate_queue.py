from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any

from dashboard.candidate_queue import (
    CROSS_HALL_MIN_VISITS,
    NO_MEDIAN_NOTE,
    OFFER_CROSS_HALL,
    OFFER_EXTRA,
    OFFER_REMINDER,
    OFFER_RETURN,
    SKIP_BOUND_OTHER_MASTER,
    SKIP_CROSS_TOO_FEW,
    SKIP_DUE_NOT_REACHED,
    SKIP_ELIGIBILITY,
    SKIP_NO_MEDIAN,
    SKIP_TARGET_BOOKING,
    Candidate,
    build_candidate_queue,
    sort_candidates,
)
from dashboard.client_profiles import (
    BOOKING_CONFIRMED,
    BOOKING_PENDING,
    CHURN_STOPPED,
    CHURN_SWITCHED,
    STAFF_ACTIVE,
    STAFF_DISMISSED,
    STATUS_PERSONAL,
    STATUS_ANY_MASTER,
    CategoryProfile,
    ClientProfile,
    FutureBooking,
    MasterShare,
    PlannedService,
)
from dashboard.load_check import MinuteInterval
from dashboard.master_need import MasterDayNeed, MasterNeed
from dashboard.service_categories import (
    GROUP_HAIR,
    GROUP_NAILS,
    GROUP_OTHER,
)
from dashboard.who_to_invite import (
    PRIORITY_AFTER_DISMISSAL,
    PRIORITY_DUE,
    PRIORITY_LONG_ABSENT,
    PRIORITY_PERSONAL,
    PRIORITY_RISK,
)

COMPANY = "78021"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))


def booking(
    day: date,
    hour: int,
    category: str,
    *,
    pending: bool = False,
    service: str = "Услуга",
) -> FutureBooking:
    return FutureBooking(
        kind=BOOKING_PENDING if pending else BOOKING_CONFIRMED,
        starts_at=datetime(day.year, day.month, day.day, hour, 0, tzinfo=TZ),
        service_name=service,
        category=category,
    )


def master(
    staff_id: str = "11",
    staff_name: str = "Анна",
    *,
    share: float = 0.8,
    status: str = STAFF_ACTIVE,
    visits: int = 5,
) -> MasterShare:
    return MasterShare(
        staff_id=staff_id,
        staff_name=staff_name,
        visit_count=visits,
        share=share,
        status=status,
    )


def category(
    name: str = GROUP_HAIR,
    *,
    visits: int = 5,
    last_visit: date | None = None,
    median: float | None = 30.0,
    last_interval: int | None = 30,
    affinity: str = STATUS_ANY_MASTER,
    main: MasterShare | None = None,
    history: MasterShare | None = None,
    churn: str = CHURN_SWITCHED,
    bookings: tuple[FutureBooking, ...] = (),
    pending: tuple[FutureBooking, ...] = (),
    services: tuple[PlannedService, ...] = (),
    companies: tuple[str, ...] = (COMPANY,),
) -> CategoryProfile:
    return CategoryProfile(
        category=name,
        visit_count=visits,
        last_visit=last_visit if last_visit is not None else DAY - timedelta(days=35),
        average_interval_days=median,
        median_interval_days=median,
        main_master=main,
        masters=(main,) if main else (),
        affinity_status=affinity,
        has_future_booking=bool(bookings or pending),
        history_master=history,
        recent_masters=(main,) if main else (),
        recent_visit_count=5 if main else 0,
        churn_status=churn,
        confirmed_bookings=bookings,
        pending_bookings=pending,
        last_interval_days=last_interval,
        last_services=services
        or (PlannedService(service_id="501", name="Стрижка", amount=1, company_id=COMPANY),),
        last_services_by_company=((COMPANY, services or (
            PlannedService(service_id="501", name="Стрижка", amount=1, company_id=COMPANY),
        )),),
        company_ids=companies,
    )


def profile(
    client_key: str = "79160000001",
    name: str = "Ольга",
    *categories: CategoryProfile,
) -> ClientProfile:
    items = categories or (category(),)
    return ClientProfile(
        client_key=client_key,
        client_name=name,
        categories=tuple(items),
        has_future_booking=any(item.has_future_booking for item in items),
        last_visit=max(
            (item.last_visit for item in items if item.last_visit), default=None
        ),
        visit_count=sum(item.visit_count for item in items),
    )


def need(
    staff_id: str = "11",
    staff_name: str = "Анна",
    *,
    need_days: tuple[date, ...] = (DAY,),
    intervals: tuple[MinuteInterval, ...] = (MinuteInterval(900, 1200),),
    load: float = 50.0,
) -> MasterNeed:
    day_needs = tuple(
        MasterDayNeed(
            day=day,
            staff_id=staff_id,
            has_need=day in need_days,
            effective_load_percent=load if day in need_days else 100.0,
            threshold_percent=75,
            free_minutes=300.0 if day in need_days else 0.0,
            free_intervals=intervals if day in need_days else (),
            fully_booked=day not in need_days,
            fits_at_least_one_service=day in need_days,
            reason="есть свободное время и услуга, которая в него помещается"
            if day in need_days
            else "загрузка мастера не ниже порога",
            min_service_minutes=60.0,
            staff_name=staff_name,
        )
        for day in DAYS
    )
    return MasterNeed(
        staff_id=staff_id,
        days=DAYS,
        day_needs=day_needs,
        has_need_any_day=bool(need_days),
        threshold_percent=75,
        staff_name=staff_name,
    )


def queue(*needs: MasterNeed, **profiles: Any):
    return build_candidate_queue(
        needs or (need(),),
        profiles.pop("profiles", (profile(),)),
        company_id=COMPANY,
        **profiles,
    )


def only_candidate(result) -> Candidate:
    candidates = result.candidates
    assert len(candidates) == 1, candidates
    return candidates[0]


class MasterWithoutNeedTests(unittest.TestCase):
    def test_master_without_need_gets_no_candidates(self) -> None:
        # Все дни ≥ 75% — потребности нет, очередь пуста.
        result = queue(need(need_days=()))

        self.assertEqual(result.candidates, ())
        self.assertEqual(result.masters_with_queue, ())

    def test_hot_master_day_is_skipped_but_other_day_used(self) -> None:
        result = queue(
            need(need_days=(DAYS[1],)),
            profiles=(profile(),),
        )

        self.assertEqual(result.for_day(DAYS[0]), ())
        self.assertEqual(len(result.for_day(DAYS[1])), 1)
        self.assertEqual([item.day for item in result.candidates], [DAYS[1]])


class PriorityPassthroughTests(unittest.TestCase):
    def test_personal_client_gets_priority_one(self) -> None:
        main = master(share=0.9)
        result = queue(
            profiles=(profile(
                "79160000001",
                "Ольга",
                category(
                    visits=6,
                    last_visit=DAY - timedelta(days=40),
                    main=main,
                    affinity=STATUS_PERSONAL,
                    median=30.0,
                ),
            ),),
        )
        candidate = only_candidate(result)

        self.assertEqual(candidate.priority, PRIORITY_PERSONAL)
        self.assertTrue(candidate.personal)
        self.assertIn("Персональный клиент мастера", candidate.reason)

    def test_due_priority_is_used(self) -> None:
        # Медиана 30 дней, последний визит 35 дней назад: срок наступил.
        result = queue(
            profiles=(profile("79160000002", "Пётр", category(
                visits=5, last_visit=DAY - timedelta(days=35), median=30.0,
            )),),
        )
        candidate = only_candidate(result)

        self.assertEqual(candidate.priority, PRIORITY_DUE)
        self.assertEqual(candidate.offer_type, OFFER_REMINDER)

    def test_long_absent_priority_is_used(self) -> None:
        result = queue(
            profiles=(profile("79160000003", "Иван", category(
                visits=5, last_visit=DAY - timedelta(days=200), median=30.0,
                last_interval=200,
            )),),
        )
        candidate = only_candidate(result)

        self.assertEqual(candidate.priority, PRIORITY_LONG_ABSENT)
        self.assertEqual(candidate.offer_type, OFFER_REMINDER)

    def test_risk_priority_is_used(self) -> None:
        # Пауза в 1.5 раза длиннее медианы, срок ещё не подошёл.
        result = queue(
            profiles=(profile("79160000004", "Лена", category(
                visits=5,
                last_visit=DAY - timedelta(days=20),
                median=30.0,
                last_interval=45,
            )),),
        )
        # Срок не подошёл, но риск снижения частоты — причина есть.
        candidate = only_candidate(result)
        self.assertEqual(candidate.priority, PRIORITY_RISK)
        self.assertEqual(candidate.offer_type, OFFER_EXTRA)

    def test_churn_stopped_gives_return_offer_type(self) -> None:
        dismissed = master("99", "Галина", share=1.0, status=STAFF_DISMISSED, visits=8)
        # Клиент перестал ходить после увольнения мастера. Персонального
        # мастера у направления нет (он уволен), поэтому кандидата ведёт
        # именно churn-причина, а не привязка.
        stopped = category(
            visits=4,
            last_visit=DAY - timedelta(days=100),
            median=30.0,
            last_interval=100,
            main=None,
            history=dismissed,
            affinity=STATUS_ANY_MASTER,
            churn=CHURN_STOPPED,
        )
        result = queue(profiles=(profile("79160000005", "Раиса", stopped),))
        candidate = only_candidate(result)

        self.assertEqual(candidate.offer_type, OFFER_RETURN)
        self.assertEqual(candidate.priority, PRIORITY_AFTER_DISMISSAL)
        self.assertTrue(candidate.replacement_required)
        self.assertEqual(candidate.former_master, "Галина")


class TargetDirectionConflictTests(unittest.TestCase):
    def test_booking_in_target_direction_skips_candidate(self) -> None:
        result = queue(profiles=(profile(
            "79160000006", "Мария",
            category(bookings=(booking(DAY, 14, GROUP_HAIR),)),
        ),))

        self.assertEqual(result.candidates, ())
        self.assertEqual(
            result.items[0].skip_count(SKIP_TARGET_BOOKING), 1
        )

    def test_pending_booking_in_target_direction_also_skips(self) -> None:
        result = queue(profiles=(profile(
            "79160000007", "Мария",
            category(pending=(booking(DAY, 14, GROUP_HAIR, pending=True),)),
        ),))

        self.assertEqual(result.candidates, ())
        self.assertEqual(result.items[0].skip_count(SKIP_TARGET_BOOKING), 1)

    def test_booking_in_other_direction_does_not_exclude(self) -> None:
        # Основная запись в парикмахерском зале, а предлагаем маникюр:
        # сценарий «маникюр до/после окрашивания» должен работать.
        target = category(
            GROUP_NAILS,
            visits=5,
            last_visit=DAY - timedelta(days=35),
            median=30.0,
            services=(PlannedService("601", "Маникюр", 1, COMPANY),),
        )
        hair = category(
            GROUP_HAIR,
            visits=9,
            last_visit=DAY - timedelta(days=10),
            median=60.0,
            bookings=(booking(DAY, 14, GROUP_HAIR),),
            services=(PlannedService("501", "Окрашивание", 1, COMPANY),),
        )
        result = queue(profiles=(profile("79160000008", "Вера", hair, target),))

        candidates = result.candidates
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].category, GROUP_NAILS)
        self.assertEqual(candidates[0].offer_type, OFFER_CROSS_HALL)


class BoundMasterTests(unittest.TestCase):
    def test_client_bound_to_another_master_is_skipped(self) -> None:
        other = master("12", "Борис", share=0.9)
        result = queue(profiles=(profile(
            "79160000009", "Оксана",
            category(
                visits=6, last_visit=DAY - timedelta(days=40),
                main=other, affinity=STATUS_PERSONAL, median=30.0,
            ),
        ),))

        self.assertEqual(result.candidates, ())
        self.assertEqual(
            result.items[0].skip_count(SKIP_BOUND_OTHER_MASTER), 1
        )

    def test_client_bound_to_this_master_is_kept(self) -> None:
        own = master("11", "Анна", share=0.9)
        result = queue(profiles=(profile(
            "79160000010", "Оксана",
            category(
                visits=6, last_visit=DAY - timedelta(days=40),
                main=own, affinity=STATUS_PERSONAL, median=30.0,
            ),
        ),))

        candidate = only_candidate(result)
        self.assertTrue(candidate.personal)
        self.assertEqual(candidate.priority, PRIORITY_PERSONAL)


class CrossHallTests(unittest.TestCase):
    def _pair(
        self,
        nail_visits: int,
        *,
        nail_last: date | None = None,
        nail_median: float | None = 30.0,
        nail_interval: int | None = 30,
    ) -> ClientProfile:
        hair = category(
            GROUP_HAIR, visits=10,
            last_visit=DAY - timedelta(days=5),
            median=60.0,
            last_interval=5,
            services=(PlannedService("501", "Стрижка", 1, COMPANY),),
        )
        nail = category(
            GROUP_NAILS,
            visits=nail_visits,
            last_visit=nail_last if nail_last is not None else DAY - timedelta(days=40),
            median=nail_median,
            last_interval=nail_interval,
            services=(PlannedService("601", "Маникюр", 1, COMPANY),),
        )
        return profile("79160000011", "Алина", hair, nail)

    def test_two_visits_in_target_direction_is_too_few(self) -> None:
        # Причина есть (давно не был), но визитов в целевом направлении
        # только два — для кросс-зального этого мало.
        result = queue(profiles=(self._pair(
            CROSS_HALL_MIN_VISITS - 1,
            nail_last=DAY - timedelta(days=200),
            nail_interval=200,
        ),))

        self.assertEqual(result.candidates, ())
        self.assertEqual(result.items[0].skip_count(SKIP_CROSS_TOO_FEW), 1)

    def test_three_visits_and_due_gives_cross_hall(self) -> None:
        result = queue(profiles=(self._pair(CROSS_HALL_MIN_VISITS),))

        candidate = only_candidate(result)
        self.assertEqual(candidate.category, GROUP_NAILS)
        self.assertEqual(candidate.offer_type, OFFER_CROSS_HALL)
        self.assertEqual(candidate.priority, PRIORITY_RISK)
        self.assertTrue(candidate.cross_hall)

    def test_three_visits_but_not_due_is_skipped(self) -> None:
        # Срок маникюра не подошёл, но есть причина «риск снижения частоты»:
        # до кросс-зальной проверки дело доходит.
        result = queue(profiles=(self._pair(
            CROSS_HALL_MIN_VISITS,
            nail_last=DAY - timedelta(days=20),
            nail_interval=45,
        ),))

        self.assertEqual(result.candidates, ())
        self.assertEqual(result.items[0].skip_count(SKIP_DUE_NOT_REACHED), 1)

    def test_no_median_is_not_offered_and_noted(self) -> None:
        # Медианы нет, но причина «давно не был» есть — значит проверка
        # доходит до кросс-зального уровня и фиксирует «нет медианы».
        result = queue(profiles=(self._pair(
            CROSS_HALL_MIN_VISITS,
            nail_last=DAY - timedelta(days=200),
            nail_median=None,
            nail_interval=200,
        ),))

        self.assertEqual(result.candidates, ())
        self.assertEqual(result.items[0].skip_count(SKIP_NO_MEDIAN), 1)
        self.assertIn(NO_MEDIAN_NOTE, result.notices)

    def test_primary_master_need_does_not_block_cross_hall(self) -> None:
        # Утверждённого правила «кросс-зал блокируется, если у основного
        # мастера есть потребность» нет: кросс-зал проверяется по истории
        # целевого направления и его медиане.
        own = master("12", "Борис", share=0.9)
        hair = category(
            GROUP_HAIR, visits=10,
            last_visit=DAY - timedelta(days=5),
            median=60.0,
            last_interval=5,
            main=own, affinity=STATUS_PERSONAL,
            services=(PlannedService("501", "Стрижка", 1, COMPANY),),
        )
        nail = category(
            GROUP_NAILS, visits=5,
            last_visit=DAY - timedelta(days=40), median=30.0,
            last_interval=30,
            services=(PlannedService("601", "Маникюр", 1, COMPANY),),
        )
        # У основного мастера Бориса тоже есть потребность в этот день.
        result = queue(
            need("11", "Анна"), need("12", "Борис"),
            profiles=(profile("79160000012", "Алина", hair, nail),),
        )

        offered = [c for c in result.for_staff("11", DAY) if c.category == GROUP_NAILS]
        self.assertTrue(
            offered, "кросс-зал не должен блокироваться потребностью другого мастера"
        )


class NoStarvationTests(unittest.TestCase):
    def test_second_master_of_same_day_gets_candidates(self) -> None:
        # Оба мастера нуждаются в клиентах в один день. Раньше сквозная
        # дедупликация по дню оставляла второго мастера с пустой очередью.
        result = queue(
            need("11", "Анна"),
            need("12", "Борис"),
            profiles=(profile("79160000001", "Ольга", category()),),
        )

        first = result.for_staff("11", DAY)
        second = result.for_staff("12", DAY)
        self.assertTrue(first, "первый мастер должен получить кандидата")
        self.assertTrue(second, "второй мастер того же дня тоже должен получить")

    def test_each_master_day_keeps_one_card_per_client(self) -> None:
        result = queue(
            need("11", "Анна"),
            need("12", "Борис"),
            profiles=(
                profile("79160000001", "Ольга", category()),
                profile("79160000002", "Пётр", category()),
            ),
        )

        for staff_id in ("11", "12"):
            keys = [
                (c.client_key, c.category)
                for c in result.for_staff(staff_id, DAY)
            ]
            self.assertEqual(len(keys), len(set(keys)))


class DirectionIndependenceTests(unittest.TestCase):
    def test_recent_visit_in_one_direction_does_not_block_another(self) -> None:
        hair = category(GROUP_HAIR, visits=8, last_visit=DAY - timedelta(days=3),
                        median=60.0)
        nail = category(GROUP_NAILS, visits=5, last_visit=DAY - timedelta(days=40),
                        median=30.0)
        result = queue(profiles=(profile("79160000013", "Инна", hair, nail),))

        candidate = only_candidate(result)
        self.assertEqual(candidate.category, GROUP_NAILS)


class DeduplicationTests(unittest.TestCase):
    def test_one_card_per_client_and_direction(self) -> None:
        # Один клиент — одна карточка на направление **у каждого мастера**:
        # очередь не делится между мастерами (иначе второй мастер голодает).
        result = queue(
            need("11", "Анна"),
            need("12", "Борис"),
            profiles=(profile("79160000014", "Зоя", category()),),
        )

        candidates = result.candidates
        self.assertEqual(len(candidates), 2)  # по одному на мастера
        for staff_id in ("11", "12"):
            keys = [
                (item.client_key, item.category)
                for item in result.for_staff(staff_id, DAY)
            ]
            self.assertEqual(len(keys), 1, keys)
            self.assertEqual(len(set(keys)), 1)

    def test_two_directions_keep_both_cards(self) -> None:
        hair = category(GROUP_HAIR, visits=6, last_visit=DAY - timedelta(days=40), median=30.0)
        nail = category(GROUP_NAILS, visits=6, last_visit=DAY - timedelta(days=40), median=30.0)
        result = queue(profiles=(profile("79160000015", "Дина", hair, nail),))

        categories = {item.category for item in result.candidates}
        self.assertEqual(categories, {GROUP_HAIR, GROUP_NAILS})


class ValueHintTests(unittest.TestCase):
    def test_missing_value_hint_does_not_block_or_lower_priority(self) -> None:
        without = queue(profiles=(profile("79160000016", "Кира", category(
            visits=5, last_visit=DAY - timedelta(days=35), median=30.0,
        )),))
        with_hint = queue(
            profiles=(profile("79160000016", "Кира", category(
                visits=5, last_visit=DAY - timedelta(days=35), median=30.0,
            )),),
            value_hints={("79160000016", GROUP_HAIR): 4500.0},
        )

        self.assertEqual(only_candidate(without).priority, PRIORITY_DUE)
        self.assertEqual(only_candidate(with_hint).priority, PRIORITY_DUE)
        self.assertIsNone(only_candidate(without).value_hint)
        self.assertEqual(only_candidate(with_hint).value_hint, 4500.0)


class OtherCategoryTests(unittest.TestCase):
    def test_other_direction_is_ignored(self) -> None:
        result = queue(profiles=(profile(
            "79160000017", "Лада", category(GROUP_OTHER, visits=9,
                                           last_visit=DAY - timedelta(days=40)),
        ),))

        self.assertEqual(result.candidates, ())

    def test_client_without_visits_is_ignored(self) -> None:
        result = queue(profiles=(profile("79160000018", "Нина", category(visits=0)),))

        self.assertEqual(result.candidates, ())


class EligibilityHookTests(unittest.TestCase):
    def test_eligible_filter_removes_candidate_and_counts(self) -> None:
        result = queue(
            profiles=(profile("79160000019", "Полина", category(
                visits=5, last_visit=DAY - timedelta(days=35), median=30.0,
            )),),
            eligible=lambda candidate: False,
        )

        self.assertEqual(result.candidates, ())
        self.assertEqual(result.items[0].skip_count(SKIP_ELIGIBILITY), 1)

    def test_eligible_filter_true_keeps_candidate(self) -> None:
        result = queue(
            profiles=(profile("79160000020", "Рита", category(
                visits=5, last_visit=DAY - timedelta(days=35), median=30.0,
            )),),
            eligible=lambda candidate: True,
        )

        self.assertEqual(len(result.candidates), 1)


class OrderingTests(unittest.TestCase):
    def test_candidates_ordered_by_stage_then_priority(self) -> None:
        hot = category(GROUP_HAIR, visits=5,
                       last_visit=DAY - timedelta(days=25), median=30.0)
        cold = category(GROUP_HAIR, visits=5,
                        last_visit=DAY - timedelta(days=120), median=30.0,
                        last_interval=120)
        result = queue(profiles=(
            profile("79160000022", "Холодная", cold),
            profile("79160000021", "Горячая", hot),
        ))

        ordered = sort_candidates(result.candidates)
        self.assertEqual(ordered[0].client_key, "79160000021")

    def test_deterministic_for_shuffled_profiles(self) -> None:
        items = (
            profile("79160000031", "А", category(GROUP_HAIR, visits=5,
                                                last_visit=DAY - timedelta(days=35))),
            profile("79160000032", "Б", category(GROUP_HAIR, visits=5,
                                                last_visit=DAY - timedelta(days=35))),
        )
        first = queue(profiles=items)
        second = queue(profiles=tuple(reversed(items)))

        self.assertEqual(
            [(item.client_key, item.category) for item in first.candidates],
            [(item.client_key, item.category) for item in second.candidates],
        )


class ReadOnlyTests(unittest.TestCase):
    def test_inputs_are_not_modified(self) -> None:
        source_profile = profile("79160000041", "Сара", category(
            visits=5, last_visit=DAY - timedelta(days=35), median=30.0,
        ))
        source_need = need()
        before_categories = source_profile.categories
        before_day_needs = source_need.day_needs

        build_candidate_queue(
            (source_need,), (source_profile,), company_id=COMPANY
        )

        self.assertEqual(source_profile.categories, before_categories)
        self.assertEqual(source_need.day_needs, before_day_needs)

    def test_horizon_comes_from_need(self) -> None:
        result = queue()

        self.assertEqual(result.days, DAYS)
        self.assertEqual(result.company_id, COMPANY)


if __name__ == "__main__":
    unittest.main()
