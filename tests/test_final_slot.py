from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any

from dashboard.candidate_queue import Candidate
from dashboard.final_slot import (
    CONFLICT_REASON,
    MASTER_NO_SERVICE_REASON,
    NO_CATALOG_REASON,
    NO_POSITIONS_REASON,
    NO_WINDOW_REASON,
    UNKNOWN_DURATION_REASON,
    ClientBooking,
    FinalSlotError,
    match_final_slots,
    match_queue_slots,
    windows_from_master_load,
)
from dashboard.load_check import MinuteInterval
from dashboard.master_load import MasterDayLoad, MasterLoad
from dashboard.service_timings import ServiceCatalog, ServiceTiming

COMPANY = "78021"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))


def catalog(*entries: tuple[str, str, float | None]) -> ServiceCatalog:
    timings: dict[tuple[str, str, str], ServiceTiming] = {}
    services_by_staff: dict[str, list[dict[str, Any]]] = {}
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


def candidate(
    *,
    client_key: str = "79160000001",
    category: str = "Парикмахерский зал",
    day: date = DAY,
    staff_id: str = "11",
    staff_name: str = "Анна",
    positions: tuple[tuple[str, int | None], ...] = (("501", 1),),
) -> Candidate:
    return Candidate(
        client_key=client_key,
        client_name="Ольга",
        category=category,
        day=day,
        staff_id=staff_id,
        staff_name=staff_name,
        priority=3,
        reasons=("Подошёл срок",),
        offer_type="напоминание",
        service_ids=tuple(item[0] for item in positions),
        service_names=("Стрижка",),
        service_positions=positions,
    )


class WindowFitTests(unittest.TestCase):
    def test_window_exactly_matching_normative_is_taken(self) -> None:
        decision = match_final_slots(
            candidate(positions=(("501", 1),)),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 960),)},
            timing_catalog=catalog(("11", "501", 60)),
        )

        self.assertTrue(decision.has_slot)
        self.assertEqual(decision.slot.start_minutes, 900)
        self.assertEqual(decision.slot.end_minutes, 960)
        self.assertEqual(decision.slot.normative_minutes, 60)

    def test_window_smaller_than_normative_is_rejected(self) -> None:
        decision = match_final_slots(
            candidate(positions=(("501", 1),)),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 950),)},
            timing_catalog=catalog(("11", "501", 60)),
        )

        self.assertFalse(decision.has_slot)
        self.assertEqual(decision.reason, NO_WINDOW_REASON)

    def test_amount_multiplies_only_its_own_service(self) -> None:
        # Услуга 30 минут × 2 = 60: окно 60 подходит, окно 59 — нет.
        fits = match_final_slots(
            candidate(positions=(("501", 2),)),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 960),)},
            timing_catalog=catalog(("11", "501", 30)),
        )
        too_small = match_final_slots(
            candidate(positions=(("501", 2),)),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 959),)},
            timing_catalog=catalog(("11", "501", 30)),
        )

        self.assertTrue(fits.has_slot)
        self.assertFalse(too_small.has_slot)

    def test_normative_is_sum_of_all_services(self) -> None:
        decision = match_final_slots(
            candidate(positions=(("501", 1), ("502", 1))),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 1050),)},
            timing_catalog=catalog(("11", "501", 60), ("11", "502", 90)),
        )

        self.assertTrue(decision.has_slot)
        self.assertEqual(decision.slot.normative_minutes, 150)


class NoInventionTests(unittest.TestCase):
    def test_unknown_duration_requires_clarification(self) -> None:
        decision = match_final_slots(
            candidate(positions=(("501", 1),)),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 1200),)},
            timing_catalog=catalog(("11", "501", None)),
        )

        self.assertFalse(decision.has_slot)
        self.assertEqual(decision.reason, UNKNOWN_DURATION_REASON)
        self.assertTrue(decision.needs_clarification)

    def test_unreliable_amount_requires_clarification(self) -> None:
        decision = match_final_slots(
            candidate(positions=(("501", None),)),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 1200),)},
            timing_catalog=catalog(("11", "501", 60)),
        )

        self.assertFalse(decision.has_slot)
        self.assertEqual(decision.reason, UNKNOWN_DURATION_REASON)

    def test_missing_catalog_is_not_invented(self) -> None:
        decision = match_final_slots(
            candidate(),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 1200),)},
            timing_catalog=None,
        )

        self.assertFalse(decision.has_slot)
        self.assertEqual(decision.reason, NO_CATALOG_REASON)

    def test_no_positions_is_not_invented(self) -> None:
        decision = match_final_slots(
            candidate(positions=()),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 1200),)},
            timing_catalog=catalog(("11", "501", 60)),
        )

        self.assertFalse(decision.has_slot)
        self.assertEqual(decision.reason, NO_POSITIONS_REASON)

    def test_master_without_service_timing_is_not_matched(self) -> None:
        decision = match_final_slots(
            candidate(positions=(("777", 1),)),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 1200),)},
            timing_catalog=catalog(("11", "501", 60)),
        )

        self.assertFalse(decision.has_slot)
        self.assertEqual(decision.reason, MASTER_NO_SERVICE_REASON)


class ConflictTests(unittest.TestCase):
    def test_window_overlapping_client_booking_is_rejected(self) -> None:
        # Окно 14:00–15:00 пересекается с записью клиента 14:30–15:30.
        decision = match_final_slots(
            candidate(positions=(("501", 1),)),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(840, 900),)},
            timing_catalog=catalog(("11", "501", 60)),
            client_bookings={DAY: (ClientBooking(870, 930, label="Окрашивание"),)},
        )

        self.assertFalse(decision.has_slot)
        self.assertIn(CONFLICT_REASON, decision.reason)

    def test_window_not_overlapping_is_taken_even_with_other_hall_booking(self) -> None:
        # Запись клиента в 14:00–15:30 (другой зал), маникюр 12:30–13:30.
        decision = match_final_slots(
            candidate(
                category="Ногтевой сервис",
                positions=(("601", 1),),
            ),
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(750, 810),)},
            timing_catalog=catalog(("11", "601", 60)),
            client_bookings={DAY: (ClientBooking(840, 930, label="Окрашивание"),)},
        )

        self.assertTrue(decision.has_slot)
        self.assertEqual(decision.slot.start_minutes, 750)
        self.assertEqual(decision.slot.end_minutes, 810)

    def test_alternative_window_is_kept_when_one_conflicts(self) -> None:
        decision = match_final_slots(
            candidate(positions=(("501", 1),)),
            company_id=COMPANY,
            free_intervals={
                DAY: (MinuteInterval(840, 900), MinuteInterval(1020, 1080))
            },
            timing_catalog=catalog(("11", "501", 60)),
            client_bookings={DAY: (ClientBooking(870, 930),)},
        )

        self.assertTrue(decision.has_slot)
        self.assertEqual(decision.slot.start_minutes, 1020)


class HorizonTests(unittest.TestCase):
    def test_other_horizon_is_rejected(self) -> None:
        for bad in (1, 2, 4, 7):
            with self.subTest(horizon=bad):
                with self.assertRaises(FinalSlotError):
                    match_final_slots(
                        candidate(),
                        company_id=COMPANY,
                        free_intervals={DAY: (MinuteInterval(900, 1200),)},
                        timing_catalog=catalog(("11", "501", 60)),
                        horizon_days=bad,
                    )

    def test_queue_horizon_is_rejected(self) -> None:
        with self.assertRaises(FinalSlotError):
            match_queue_slots(
                (candidate(),),
                company_id=COMPANY,
                windows={(DAY, "11"): (MinuteInterval(900, 1200),)},
                timing_catalog=catalog(("11", "501", 60)),
                horizon_days=4,
            )

    def test_fourth_day_window_is_not_used(self) -> None:
        fourth = DAYS[2] + timedelta(days=1)
        decision = match_final_slots(
            candidate(),
            company_id=COMPANY,
            free_intervals={
                DAY: ((MinuteInterval(900, 1200),)),
                fourth: (MinuteInterval(900, 1200),),
            },
            timing_catalog=catalog(("11", "501", 60)),
        )

        # Окно берётся только из дня кандидата (в пределах трёхдневного
        # горизонта); четвёртый день не участвует.
        self.assertTrue(decision.has_slot)
        self.assertEqual(decision.slot.day, DAY)

    def test_alternative_days_stay_inside_three_day_horizon(self) -> None:
        decision = match_final_slots(
            candidate(day=DAY, positions=(("501", 1),)),
            company_id=COMPANY,
            free_intervals={
                DAY: (),
                DAYS[1]: (MinuteInterval(900, 960),),
                DAYS[2]: (MinuteInterval(1020, 1080),),
            },
            timing_catalog=catalog(("11", "501", 60)),
            allow_alternative_days=True,
        )

        self.assertTrue(decision.has_slot)
        self.assertEqual(decision.slot.day, DAYS[1])
        self.assertEqual(
            [item.day for item in decision.alternatives], [DAYS[2]]
        )


class NoWindowKeepsCandidateTests(unittest.TestCase):
    def test_candidate_stays_in_queue_without_slot(self) -> None:
        result = match_queue_slots(
            (candidate(),),
            company_id=COMPANY,
            windows={(DAY, "11"): ()},
            timing_catalog=catalog(("11", "501", 60)),
        )

        self.assertEqual(len(result.decisions), 1)
        self.assertFalse(result.decisions[0].has_slot)
        self.assertEqual(len(result.unplaced), 1)
        self.assertEqual(len(result.placed), 0)
        # Кандидат не потерян.
        self.assertEqual(result.decisions[0].candidate.client_key, "79160000001")


class ReadOnlyTests(unittest.TestCase):
    def test_windows_are_not_split_or_merged(self) -> None:
        intervals = (
            MinuteInterval(600, 660),
            MinuteInterval(700, 760),
        )
        decision = match_final_slots(
            candidate(positions=(("501", 1),)),
            company_id=COMPANY,
            free_intervals={DAY: intervals},
            timing_catalog=catalog(("11", "501", 60)),
        )

        # Два окна по 60 минут: берётся первое, склейки в 160 минут нет.
        self.assertTrue(decision.has_slot)
        self.assertEqual(decision.slot.duration_minutes, 60)

    def test_windows_from_master_load_reads_rows_as_is(self) -> None:
        rows = (
            MasterDayLoad(
                day=DAY, staff_id="11", staff_name="Анна", reliable=True,
                available_minutes=600, occupied_minutes=300, free_minutes=300,
                free_intervals=(MinuteInterval(900, 1200),),
                load_percent=50, effective_load_percent=50.0,
                has_free_resource=True, fully_booked=False,
            ),
            MasterDayLoad(
                day=DAYS[1], staff_id="11", staff_name="Анна", reliable=False,
                available_minutes=0, occupied_minutes=None, free_minutes=None,
                free_intervals=None, load_percent=None,
                effective_load_percent=None, has_free_resource=False,
                fully_booked=False,
            ),
        )
        load = MasterLoad(company_id=COMPANY, days=DAYS, rows=rows, by_staff={})

        windows = windows_from_master_load(load)

        self.assertEqual(windows[(DAY, "11")], (MinuteInterval(900, 1200),))
        # Недостоверная строка не превращается в пустой список окон.
        self.assertNotIn((DAYS[1], "11"), windows)

    def test_source_candidate_is_not_modified(self) -> None:
        source = candidate(positions=(("501", 1),))
        before = (source.service_positions, source.day, source.staff_id)

        match_final_slots(
            source,
            company_id=COMPANY,
            free_intervals={DAY: (MinuteInterval(900, 1200),)},
            timing_catalog=catalog(("11", "501", 60)),
        )

        self.assertEqual(
            (source.service_positions, source.day, source.staff_id), before
        )


if __name__ == "__main__":
    unittest.main()
