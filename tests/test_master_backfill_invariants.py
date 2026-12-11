from __future__ import annotations

"""Инварианты новой логики дозагрузки: сквозные проверки утверждённых правил.

Каждый тест ловит регресс одного правила. Проверки идут по цепочке
Stage 1 → 2 → 3 → 5 → 6 на одних и тех же данных, без сети и без записи
в локальные файлы.
"""

import unittest
from datetime import date, datetime, timedelta, timezone

from dashboard.analytics import Appointment
from dashboard.candidate_queue import (
    OFFER_CROSS_HALL,
    build_candidate_queue,
)
from dashboard.client_profiles import (
    CHURN_SWITCHED,
    STAFF_ACTIVE,
    STATUS_ANY_MASTER,
    CategoryProfile,
    ClientProfile,
    MasterShare,
    PlannedService,
)
from dashboard.final_slot import (
    REQUIRED_HORIZON_DAYS,
    FinalSlotError,
    match_queue_slots,
)
from dashboard.load_check import MinuteInterval, build_load_check
from dashboard.master_hint import STATUS_NO_SLOT, STATUS_READY, build_hint
from dashboard.master_load import build_master_load
from dashboard.master_need import (
    DEFAULT_NEED_THRESHOLD_PERCENT,
    build_master_need,
)
from dashboard.offer_eligibility import (
    ClientContactState,
    EligibilityContext,
    evaluate_candidate,
)
from dashboard.service_categories import GROUP_HAIR, GROUP_NAILS
from dashboard.service_timings import ServiceCatalog, ServiceTiming
from dashboard.shifts_check import STATE_SHIFT, ShiftInterval, ShiftsCheck, StaffShiftRow

COMPANY = "78021"
TZ_NAME = "Europe/Moscow"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))
NOW = datetime(2026, 11, 1, 9, 0, tzinfo=TZ)


def catalog(*entries: tuple[str, str, float | None]) -> ServiceCatalog:
    timings: dict[tuple[str, str, str], ServiceTiming] = {}
    services_by_staff: dict[str, list[dict]] = {}
    for staff_id, service_id, minutes in entries:
        timings[(COMPANY, staff_id, service_id)] = ServiceTiming(
            company_id=COMPANY,
            staff_id=staff_id,
            service_id=service_id,
            duration_minutes=minutes,
            source="test",
            updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        )
        services_by_staff.setdefault(staff_id, []).append({"service_id": service_id})
    return ServiceCatalog(
        company_id=COMPANY,
        services_by_staff=services_by_staff,
        timings=timings,
        updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        max_age_hours=24.0,
    )


def shift_row(
    staff_id: str = "11",
    intervals: tuple[tuple[int, int], ...] = ((600, 1200),),
    day: date = DAY,
) -> StaffShiftRow:
    return StaffShiftRow(
        day=day,
        staff_id=staff_id,
        staff_name="Анна",
        state=STATE_SHIFT,
        intervals=tuple(
            ShiftInterval(start_minutes=start, end_minutes=end)
            for start, end in intervals
        ),
    )


def shifts(*rows: StaffShiftRow, busy_included: bool = True) -> ShiftsCheck:
    return ShiftsCheck(
        company_id=COMPANY,
        timezone_name=TZ_NAME,
        days=DAYS,
        loaded_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
        rows=tuple(rows),
        technical_staff_ids=(),
        busy_included=busy_included,
        off_day_type_included=True,
    )


def appointment(
    minutes: float | None = 300,
    *,
    start_hour: int = 14,
    record_id: str = "1",
    staff_id: str = "11",
) -> Appointment:
    return Appointment(
        record_id=record_id,
        staff_id=staff_id,
        staff_name="Анна",
        starts_at=datetime(DAY.year, DAY.month, DAY.day, start_hour, 0, tzinfo=TZ),
        duration_minutes=minutes,
        planned_revenue=0.0,
        service_ids=("501",),
        service_names=("Стрижка",),
    )


def master_load_of(*appointments: Appointment, shift_check: ShiftsCheck | None = None):
    check = shift_check or shifts(shift_row())
    return build_master_load(
        build_load_check(
            company_id=COMPANY, shifts=check, appointments=list(appointments)
        )
    )


def category(
    name: str = GROUP_HAIR,
    *,
    visits: int = 5,
    last_visit: date | None = None,
    median: float | None = 30.0,
    service_id: str = "501",
) -> CategoryProfile:
    main = MasterShare(
        staff_id="11", staff_name="Анна", visit_count=visits, share=0.8,
        status=STAFF_ACTIVE,
    )
    service = PlannedService(service_id=service_id, name="Стрижка", amount=1, company_id=COMPANY)
    return CategoryProfile(
        category=name,
        visit_count=visits,
        last_visit=last_visit if last_visit is not None else DAY - timedelta(days=40),
        average_interval_days=median,
        median_interval_days=median,
        main_master=main,
        masters=(main,),
        affinity_status=STATUS_ANY_MASTER,
        has_future_booking=False,
        churn_status=CHURN_SWITCHED,
        last_interval_days=30,
        last_services=(service,),
        last_services_by_company=((COMPANY, (service,)),),
        company_ids=(COMPANY,),
    )


def profile(client_key: str = "79160000001", *categories: CategoryProfile) -> ClientProfile:
    items = categories or (category(),)
    return ClientProfile(
        client_key=client_key,
        client_name="Ольга",
        categories=tuple(items),
        last_visit=max((item.last_visit for item in items if item.last_visit), default=None),
        visit_count=sum(item.visit_count for item in items),
    )


def pipeline(*, appointments=(), shift_check=None, profiles=(), timing=None):
    """Stage 1 → 2 → 3 → 5 для одних данных."""
    timing = timing or catalog(("11", "501", 60))
    load = master_load_of(*appointments, shift_check=shift_check)
    needs = build_master_need(
        load,
        company_id=COMPANY,
        timing_catalog=timing,
        services_by_staff=timing.services_by_staff,
    )
    queue = build_candidate_queue(needs, profiles, company_id=COMPANY)
    windows = {
        (row.day, row.staff_id): tuple(row.free_intervals or ())
        for row in load.rows
        if row.free_intervals is not None
    }
    decisions = match_queue_slots(
        queue.candidates,
        company_id=COMPANY,
        windows=windows,
        timing_catalog=timing,
        horizon_days=REQUIRED_HORIZON_DAYS,
    )
    return load, needs, queue, decisions


class ThresholdInvariantTests(unittest.TestCase):
    def test_master_at_or_above_75_gets_no_candidates(self) -> None:
        # 480 из 600 занято = 80% загрузки (запись 10:00–18:00 внутри смены).
        _, needs, queue, _ = pipeline(
            appointments=(appointment(480, start_hour=10),), profiles=(profile(),)
        )

        self.assertFalse(needs[0].has_need_any_day)
        self.assertEqual(queue.candidates, ())

    def test_master_below_75_gets_candidates(self) -> None:
        _, needs, queue, _ = pipeline(
            appointments=(appointment(300),), profiles=(profile(),)
        )

        self.assertTrue(needs[0].has_need_any_day)
        self.assertEqual(len(queue.candidates), 1)

    def test_default_threshold_is_75(self) -> None:
        self.assertEqual(DEFAULT_NEED_THRESHOLD_PERCENT, 75)


class ReliableInvariantTests(unittest.TestCase):
    def test_unreliable_load_never_becomes_free(self) -> None:
        # Источник не вернул занятость: расчёт недостоверен.
        load = master_load_of(shift_check=shifts(shift_row(), busy_included=False))
        row = load.rows[0]

        self.assertFalse(row.reliable)
        self.assertIsNone(row.free_intervals)
        self.assertIsNone(row.free_minutes)
        self.assertFalse(row.has_free_resource)

        needs = build_master_need(
            load,
            company_id=COMPANY,
            timing_catalog=catalog(("11", "501", 60)),
            services_by_staff={"11": [{"service_id": "501"}]},
        )
        self.assertFalse(needs[0].has_need_any_day)

    def test_unknown_duration_never_becomes_free(self) -> None:
        load = master_load_of(appointment(None))
        self.assertFalse(load.rows[0].reliable)
        self.assertIsNone(load.rows[0].free_minutes)


class HorizonInvariantTests(unittest.TestCase):
    def test_horizon_is_exactly_three_days(self) -> None:
        load, _, _, _ = pipeline(profiles=(profile(),))

        self.assertEqual(len(load.days), 3)
        self.assertEqual(load.days, DAYS)

    def test_other_horizon_is_rejected(self) -> None:
        for bad in (1, 2, 4, 7):
            with self.subTest(horizon=bad):
                with self.assertRaises(FinalSlotError):
                    match_queue_slots(
                        (),
                        company_id=COMPANY,
                        windows={},
                        timing_catalog=catalog(("11", "501", 60)),
                        horizon_days=bad,
                    )


class WindowInvariantTests(unittest.TestCase):
    def test_windows_are_not_split_or_created(self) -> None:
        load, _, queue, decisions = pipeline(
            appointments=(appointment(300),), profiles=(profile(),)
        )
        free_windows = tuple(load.rows[0].free_intervals or ())

        placed = [item for item in decisions.decisions if item.has_slot]
        self.assertTrue(placed)
        for decision in placed:
            self.assertIn(
                (
                    decision.slot.start_minutes,
                    decision.slot.end_minutes,
                ),
                {(item.start_minutes, item.end_minutes) for item in free_windows},
            )

    def test_no_window_keeps_candidate_without_message(self) -> None:
        # У мастера есть короткая услуга 502 (нужда проходит), но клиенту
        # предлагается 501 на 400 минут — в окно 300 минут она не влезает.
        timing = catalog(("11", "501", 400), ("11", "502", 60))
        _, _, queue, decisions = pipeline(
            appointments=(appointment(300),),
            profiles=(profile("79160000001", category(service_id="501")),),
            timing=timing,
        )
        self.assertEqual(len(queue.candidates), 1)

        decision = decisions.decisions[0]
        self.assertFalse(decision.has_slot)
        hint = build_hint(decision, company_id=COMPANY, today=DAY)
        self.assertEqual(hint.status, STATUS_NO_SLOT)
        self.assertEqual(hint.task_text, "")
        self.assertEqual(hint.when, "")
    def test_message_requires_concrete_time(self) -> None:
        _, _, _, decisions = pipeline(
            appointments=(appointment(300),), profiles=(profile(),)
        )
        hint = build_hint(decisions.decisions[0], company_id=COMPANY, today=DAY)

        if hint.ready:
            self.assertNotEqual(hint.when, "")
            self.assertEqual(hint.status, STATUS_READY)


class ConflictInvariantTests(unittest.TestCase):
    def test_booking_in_other_hall_does_not_block_other_direction(self) -> None:
        # Запись в парикмахерском зале не мешает маникюру в другое время.
        hair = category(GROUP_HAIR, visits=9, last_visit=DAY - timedelta(days=10), median=60.0)
        nails = category(
            GROUP_NAILS, visits=5, last_visit=DAY - timedelta(days=40),
            median=30.0, service_id="601",
        )
        timing = catalog(("11", "501", 60), ("11", "601", 60))
        _, _, queue, decisions = pipeline(
            appointments=(appointment(300),),
            profiles=(profile("79160000001", hair, nails),),
            timing=timing,
        )

        nail_candidates = [
            item for item in queue.candidates if item.category == GROUP_NAILS
        ]
        self.assertTrue(nail_candidates, "маникюр должен рассматриваться")
        self.assertEqual(nail_candidates[0].offer_type, OFFER_CROSS_HALL)


class SpamInvariantTests(unittest.TestCase):
    def test_do_not_disturb_blocks_everything(self) -> None:
        _, _, queue, decisions = pipeline(
            appointments=(appointment(300),), profiles=(profile(),)
        )
        decision = evaluate_candidate(
            queue.candidates[0],
            contacts=ClientContactState(do_not_disturb=True),
            context=EligibilityContext(now=NOW),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=60),
            visit_count=5,
        )

        self.assertFalse(decision.allowed)

    def test_recent_contact_blocks_for_21_days(self) -> None:
        _, _, queue, _ = pipeline(
            appointments=(appointment(300),), profiles=(profile(),)
        )
        blocked = evaluate_candidate(
            queue.candidates[0],
            contacts=ClientContactState(last_contact_at=NOW - timedelta(days=20)),
            context=EligibilityContext(now=NOW),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=60),
            visit_count=5,
        )
        allowed = evaluate_candidate(
            queue.candidates[0],
            contacts=ClientContactState(last_contact_at=NOW - timedelta(days=21)),
            context=EligibilityContext(now=NOW),
            median_interval_days=30.0,
            last_visit=DAY - timedelta(days=60),
            visit_count=5,
        )

        self.assertFalse(blocked.allowed)
        self.assertTrue(allowed.allowed)


class CrossHallInvariantTests(unittest.TestCase):
    def test_cross_hall_needs_three_visits_and_due_date(self) -> None:
        hair = category(GROUP_HAIR, visits=10, last_visit=DAY - timedelta(days=5), median=60.0)
        nails_two = category(
            GROUP_NAILS, visits=2, last_visit=DAY - timedelta(days=200),
            median=30.0, service_id="601",
        )
        nails_three = category(
            GROUP_NAILS, visits=3, last_visit=DAY - timedelta(days=40),
            median=30.0, service_id="601",
        )
        timing = catalog(("11", "501", 60), ("11", "601", 60))

        _, _, two_visits, _ = pipeline(
            appointments=(appointment(300),),
            profiles=(profile("79160000001", hair, nails_two),),
            timing=timing,
        )
        _, _, three_visits, _ = pipeline(
            appointments=(appointment(300),),
            profiles=(profile("79160000001", hair, nails_three),),
            timing=timing,
        )

        self.assertEqual(
            [item for item in two_visits.candidates if item.category == GROUP_NAILS],
            [],
        )
        self.assertTrue(
            [item for item in three_visits.candidates if item.category == GROUP_NAILS]
        )


class PerDayIndependenceTests(unittest.TestCase):
    """Три дня одного мастера считаются независимо: 80% / 40% / 90%."""

    def _load_with_percent(self, percents: dict):
        """Строки загрузки с заданным процентом на каждый день."""
        from dashboard.master_load import MasterDayLoad, MasterLoad

        rows = []
        for day, percent in percents.items():
            occupied = 600 * percent / 100
            free = 600 - occupied
            rows.append(
                MasterDayLoad(
                    day=day,
                    staff_id="11",
                    staff_name="Анна",
                    reliable=True,
                    available_minutes=600,
                    occupied_minutes=occupied,
                    free_minutes=free,
                    free_intervals=(
                        (MinuteInterval(600 + occupied, 1200),) if free else ()
                    ),
                    load_percent=int(percent),
                    effective_load_percent=float(percent),
                    has_free_resource=bool(free),
                    fully_booked=not free,
                )
            )
        return MasterLoad(
            company_id=COMPANY, days=DAYS, rows=tuple(rows), by_staff={"11": tuple(rows)}
        )

    def test_need_only_on_the_low_load_day(self) -> None:
        load = self._load_with_percent(
            {DAYS[0]: 80, DAYS[1]: 40, DAYS[2]: 90}
        )
        needs = build_master_need(
            load,
            company_id=COMPANY,
            timing_catalog=catalog(("11", "501", 60)),
            services_by_staff={"11": [{"service_id": "501"}]},
        )
        need = needs[0]

        self.assertTrue(need.has_need_any_day)
        self.assertEqual(need.need_days, (DAYS[1],))
        assert need.day_need(DAYS[0]) is not None
        assert need.day_need(DAYS[2]) is not None
        self.assertFalse(need.day_need(DAYS[0]).has_need)  # 80% — не приглашаем
        self.assertTrue(need.day_need(DAYS[1]).has_need)   # 40% — приглашаем
        self.assertFalse(need.day_need(DAYS[2]).has_need)  # 90% — не приглашаем

    def test_offers_only_on_the_low_load_day(self) -> None:
        load = self._load_with_percent(
            {DAYS[0]: 80, DAYS[1]: 40, DAYS[2]: 90}
        )
        timing = catalog(("11", "501", 60))
        needs = build_master_need(
            load,
            company_id=COMPANY,
            timing_catalog=timing,
            services_by_staff={"11": [{"service_id": "501"}]},
        )
        queue = build_candidate_queue(
            needs, (profile(),), company_id=COMPANY
        )

        days = {item.day for item in queue.candidates}
        self.assertEqual(days, {DAYS[1]})

        windows = {
            (row.day, row.staff_id): tuple(row.free_intervals or ())
            for row in load.rows
        }
        result = match_queue_slots(
            queue.candidates,
            company_id=COMPANY,
            windows=windows,
            timing_catalog=timing,
        )
        placed = [item for item in result.decisions if item.has_slot]
        self.assertTrue(placed)
        self.assertEqual({item.candidate.day for item in placed}, {DAYS[1]})
        self.assertEqual({item.slot.day for item in placed}, {DAYS[1]})

    def test_high_load_day_has_no_window_offered(self) -> None:
        # Даже при наличии свободного времени в «жаркий» день окна нет:
        # day_need.has_need = False исключает день из очереди.
        load = self._load_with_percent({DAYS[0]: 80, DAYS[1]: 40, DAYS[2]: 90})
        timing = catalog(("11", "501", 60))
        needs = build_master_need(
            load,
            company_id=COMPANY,
            timing_catalog=timing,
            services_by_staff={"11": [{"service_id": "501"}]},
        )
        for day in (DAYS[0], DAYS[2]):
            day_need = needs[0].day_need(day)
            self.assertIsNotNone(day_need)
            self.assertFalse(day_need.has_need)
            self.assertIsNotNone(day_need.free_intervals)  # время есть

    def test_slot_day_always_equals_candidate_day(self) -> None:
        load = self._load_with_percent({DAYS[0]: 80, DAYS[1]: 40, DAYS[2]: 90})
        timing = catalog(("11", "501", 60))
        needs = build_master_need(
            load, company_id=COMPANY, timing_catalog=timing,
            services_by_staff={"11": [{"service_id": "501"}]},
        )
        queue = build_candidate_queue(needs, (profile(),), company_id=COMPANY)
        windows = {
            (row.day, row.staff_id): tuple(row.free_intervals or ())
            for row in load.rows
        }
        result = match_queue_slots(
            queue.candidates, company_id=COMPANY, windows=windows,
            timing_catalog=timing,
        )

        for decision in result.decisions:
            if decision.has_slot:
                self.assertEqual(decision.slot.day, decision.candidate.day)


if __name__ == "__main__":
    unittest.main()
