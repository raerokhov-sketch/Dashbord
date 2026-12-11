from __future__ import annotations

import os
import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any

from dashboard.analytics import Appointment
from dashboard.load_check import LoadCheck, MinuteInterval, build_load_check
from dashboard.master_load import MasterDayLoad, MasterLoad, build_master_load
from dashboard.master_need import (
    DEFAULT_NEED_THRESHOLD_PERCENT,
    NEED_THRESHOLD_ENV,
    REASON_BUSY,
    REASON_HAS_NEED,
    REASON_NO_FREE,
    REASON_NO_SERVICES,
    REASON_NO_TIMING,
    REASON_TOO_SHORT,
    REASON_UNKNOWN_LOAD,
    REASON_UNRELIABLE,
    MasterNeedConfigError,
    MasterNeed,
    build_master_need,
    need_threshold_from_env,
)
from dashboard.records_quality import services_normative
from dashboard.service_timings import ServiceCatalog, ServiceTiming
from dashboard.shifts_check import (
    STATE_SHIFT,
    ShiftInterval,
    ShiftsCheck,
    StaffShiftRow,
)

COMPANY = "78021"
TZ_NAME = "Europe/Moscow"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))


def timing(
    staff_id: str, service_id: str, minutes: float | None
) -> ServiceTiming:
    return ServiceTiming(
        company_id=COMPANY,
        staff_id=staff_id,
        service_id=service_id,
        duration_minutes=minutes,
        source="test",
        updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )


def catalog(*entries: tuple[str, str, float | None]) -> ServiceCatalog:
    """Каталог таймингов: (staff_id, service_id, minutes)."""
    timings: dict[tuple[str, str, str], ServiceTiming] = {}
    services_by_staff: dict[str, list[dict[str, Any]]] = {}
    for staff_id, service_id, minutes in entries:
        timings[(COMPANY, staff_id, service_id)] = timing(staff_id, service_id, minutes)
        services_by_staff.setdefault(staff_id, []).append({"service_id": service_id})
    return ServiceCatalog(
        company_id=COMPANY,
        services_by_staff=services_by_staff,
        timings=timings,
        updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        max_age_hours=24.0,
    )


def services_map(*entries: tuple[str, str]) -> dict[str, list[dict[str, Any]]]:
    """services_by_staff без каталога: (staff_id, service_id)."""
    result: dict[str, list[dict[str, Any]]] = {}
    for staff_id, service_id in entries:
        result.setdefault(staff_id, []).append({"service_id": service_id})
    return result


def shift_row(
    staff_id: str = "11",
    staff_name: str = "Анна",
    intervals: tuple[tuple[int, int], ...] = ((600, 1200),),
    state: str = STATE_SHIFT,
    day: date = DAY,
) -> StaffShiftRow:
    return StaffShiftRow(
        day=day,
        staff_id=staff_id,
        staff_name=staff_name,
        state=state,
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
    start: tuple[int, int],
    minutes: float,
    *,
    staff_id: str = "11",
    record_id: str = "1",
    day: date = DAY,
) -> Appointment:
    return Appointment(
        record_id=record_id,
        staff_id=staff_id,
        staff_name="Анна",
        starts_at=datetime(day.year, day.month, day.day, start[0], start[1], tzinfo=TZ),
        duration_minutes=minutes,
        planned_revenue=0.0,
        service_ids=("501",),
        service_names=("Стрижка",),
    )


def master_load(
    shift_check: ShiftsCheck, appointments: list[Appointment]
) -> MasterLoad:
    return build_master_load(
        build_load_check(
            company_id=COMPANY, shifts=shift_check, appointments=appointments
        )
    )


def one_master(
    load: MasterLoad,
    timing_catalog: ServiceCatalog | None,
    *,
    services: dict[str, list[dict[str, Any]]] | None = None,
    threshold: int | None = None,
) -> MasterNeed:
    if services is None and timing_catalog is not None:
        services = timing_catalog.services_by_staff
    needs = build_master_need(
        load,
        timing_catalog=timing_catalog,
        services_by_staff=services,
        threshold_percent=threshold,
    )
    assert len(needs) == 1
    return needs[0]


def day_load(
    *,
    day: date = DAY,
    staff_id: str = "11",
    available: float = 600,
    load_percent: int | None = 50,
    free_intervals: tuple[MinuteInterval, ...] | None = None,
    reliable: bool = True,
) -> MasterDayLoad:
    """Согласованная строка загрузки: занятость выводится из процента.

    ``available`` — рабочие минуты дня; ``occupied``/``free_minutes``
    считаются из ``load_percent``, поэтому данные не противоречат друг другу.
    ``free_intervals=None`` моделирует один свободный интервал в конце дня.
    """
    from dashboard.discount_policy import master_load_percent

    if not reliable or load_percent is None:
        occupied: float | None = None
        free_minutes: float | None = None
        intervals: tuple[MinuteInterval, ...] | None = None
    else:
        occupied = available * load_percent / 100
        free_minutes = available - occupied
        if free_intervals is not None:
            intervals = free_intervals
        elif free_minutes > 0:
            intervals = (MinuteInterval(600 + occupied, 600 + available),)
        else:
            intervals = ()
    effective = master_load_percent(load_percent, free_minutes, available)
    has_free = reliable and bool(intervals) and (free_minutes or 0) > 0
    fully_booked = reliable and available > 0 and (free_minutes or 0) == 0
    return MasterDayLoad(
        day=day,
        staff_id=staff_id,
        staff_name="Анна",
        reliable=reliable,
        available_minutes=available,
        occupied_minutes=occupied,
        free_minutes=free_minutes,
        free_intervals=intervals,
        load_percent=load_percent,
        effective_load_percent=effective,
        has_free_resource=has_free,
        fully_booked=fully_booked,
    )


def load_from_days(*rows: MasterDayLoad) -> MasterLoad:
    grouped: dict[str, list[MasterDayLoad]] = {}
    for row in rows:
        grouped.setdefault(row.staff_id, []).append(row)
    return MasterLoad(
        company_id=COMPANY,
        days=DAYS,
        rows=tuple(rows),
        by_staff={key: tuple(value) for key, value in grouped.items()},
    )


class ThresholdBoundaryTests(unittest.TestCase):
    def test_exactly_75_is_busy(self) -> None:
        # 75% загрузки: 450 занято, 150 свободно, один интервал 150 мин.
        load = load_from_days(
            day_load(load_percent=75, free_intervals=(MinuteInterval(1050, 1200),))
        )
        need = one_master(load, catalog(("11", "501", 60)), threshold=75)

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_BUSY)
        self.assertFalse(need.day_needs[0].has_need)

    def test_74_percent_has_need(self) -> None:
        # 74%: 444 занято, 156 свободно — порог не достигнут.
        load = load_from_days(
            day_load(load_percent=74, free_intervals=(MinuteInterval(1044, 1200),))
        )
        need = one_master(load, catalog(("11", "501", 60)), threshold=75)

        self.assertTrue(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_HAS_NEED)
        self.assertTrue(need.day_needs[0].fits_at_least_one_service)

    def test_default_threshold_is_75(self) -> None:
        self.assertEqual(DEFAULT_NEED_THRESHOLD_PERCENT, 75)
        os.environ.pop(NEED_THRESHOLD_ENV, None)
        self.assertEqual(need_threshold_from_env(), 75)

    def test_env_threshold_changes_result(self) -> None:
        load = load_from_days(
            day_load(load_percent=60, free_intervals=(MinuteInterval(960, 1200),))
        )
        small = catalog(("11", "501", 60))
        # 60% ниже порога 70 — мастер нужен; порог 50 уже перекрыт.
        self.assertTrue(one_master(load, small, threshold=70).has_need_any_day)
        self.assertFalse(one_master(load, small, threshold=50).has_need_any_day)

    def test_env_value_is_read(self) -> None:
        os.environ[NEED_THRESHOLD_ENV] = "60"
        try:
            self.assertEqual(need_threshold_from_env(), 60)
            self.assertEqual(need_threshold_from_env("80"), 80)
        finally:
            os.environ.pop(NEED_THRESHOLD_ENV, None)

    def test_invalid_env_value_is_rejected(self) -> None:
        for bad in ("abc", "0", "101", "-5"):
            with self.subTest(bad=bad):
                with self.assertRaises(MasterNeedConfigError):
                    need_threshold_from_env(bad)

    def test_invalid_argument_is_rejected(self) -> None:
        load = load_from_days(day_load())
        with self.assertRaises(MasterNeedConfigError):
            build_master_need(
                load, timing_catalog=catalog(("11", "501", 60)), threshold_percent=0
            )


class PerDayThresholdTests(unittest.TestCase):
    def test_threshold_is_checked_per_day(self) -> None:
        today = day_load(
            day=DAYS[0], load_percent=80, free_intervals=(MinuteInterval(1080, 1200),)
        )
        tomorrow = day_load(
            day=DAYS[1], load_percent=60, free_intervals=(MinuteInterval(960, 1200),)
        )
        need = one_master(load_from_days(today, tomorrow), catalog(("11", "501", 60)))

        self.assertTrue(need.has_need_any_day)
        assert need.day_need(DAYS[0]) is not None
        assert need.day_need(DAYS[1]) is not None
        self.assertFalse(need.day_need(DAYS[0]).has_need)  # 80% — не трогаем
        self.assertTrue(need.day_need(DAYS[1]).has_need)  # 60% — нужен
        self.assertEqual(need.need_days, (DAYS[1],))

    def test_all_three_days_busy_excludes_master(self) -> None:
        rows = tuple(
            day_load(
                day=day, load_percent=90, free_intervals=(MinuteInterval(1140, 1200),)
            )
            for day in DAYS
        )
        need = one_master(load_from_days(*rows), catalog(("11", "501", 60)))

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.need_days, ())
        self.assertTrue(all(item.reason == REASON_BUSY for item in need.day_needs))

    def test_missing_day_is_not_need(self) -> None:
        only_today = day_load(
            day=DAYS[0], load_percent=40, free_intervals=(MinuteInterval(840, 1200),)
        )
        need = one_master(load_from_days(only_today), catalog(("11", "501", 60)))

        self.assertEqual([item.day for item in need.day_needs], [DAYS[0]])
        self.assertTrue(need.has_need_any_day)


class UnreliableAndUnknownTests(unittest.TestCase):
    def test_unreliable_day_has_no_need(self) -> None:
        load = load_from_days(day_load(reliable=False, load_percent=None))
        need = one_master(load, catalog(("11", "501", 60)))

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_UNRELIABLE)

    def test_unknown_load_is_not_need(self) -> None:
        # Процент загрузки неизвестен и свободное время не посчитано:
        # «неизвестно» не превращается в «свободно».
        unknown = load_from_days(day_load(load_percent=None))
        need = one_master(unknown, catalog(("11", "501", 60)))

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_UNKNOWN_LOAD)

    def test_missing_catalog_is_not_invented_time(self) -> None:
        load = load_from_days(day_load())
        need = one_master(
            load, None, services=services_map(("11", "501"))
        )

        self.assertFalse(need.has_need_any_day)
        self.assertFalse(need.catalog_available)
        self.assertEqual(need.day_needs[0].reason, REASON_NO_TIMING)

    def test_master_without_timed_services(self) -> None:
        load = load_from_days(day_load())
        # Каталог есть, но у мастера только услуга без тайминга.
        need = one_master(
            load,
            catalog(("11", "999", None)),
            services=services_map(("11", "999")),
        )

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_NO_SERVICES)


class IntervalFitTests(unittest.TestCase):
    def test_total_free_time_without_a_fitting_interval_has_no_need(self) -> None:
        # Свободно 300 минут, но разбито на шесть окон по 50 минут: услуга
        # на 60 минут не помещается ни в одно — окна не дробим и не склеиваем.
        fragments = tuple(
            MinuteInterval(600 + index * 100, 650 + index * 100)
            for index in range(6)
        )
        load = load_from_days(day_load(load_percent=50, free_intervals=fragments))
        need = one_master(load, catalog(("11", "501", 60)))

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_TOO_SHORT)
        self.assertEqual(need.day_needs[0].min_service_minutes, 60)

    def test_interval_exactly_matching_service_fits(self) -> None:
        # Два окна: 120 и 60 минут; услуга на 120 минут влезает ровно.
        load = load_from_days(
            day_load(
                load_percent=70,
                free_intervals=(MinuteInterval(900, 1020), MinuteInterval(1140, 1200)),
            )
        )
        need = one_master(load, catalog(("11", "501", 120)))

        self.assertTrue(need.has_need_any_day)
        self.assertTrue(need.day_needs[0].fits_at_least_one_service)

    def test_shortest_service_decides_fit(self) -> None:
        # Четыре окна по 50 минут (сумма 200, загрузка ~67%): услуга на 60
        # минут не влезает, а 30-минутная — влезает.
        fragments = tuple(
            MinuteInterval(600 + index * 100, 650 + index * 100)
            for index in range(4)
        )
        load = load_from_days(day_load(load_percent=67, free_intervals=fragments))
        need = one_master(
            load,
            catalog(("11", "501", 60), ("11", "502", 30)),
            services=services_map(("11", "501"), ("11", "502")),
        )

        self.assertTrue(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].min_service_minutes, 30)

    def test_no_free_intervals_has_no_need(self) -> None:
        load = load_from_days(day_load(load_percent=100))
        need = one_master(load, catalog(("11", "501", 60)))

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_BUSY)


class RealisticBuildTests(unittest.TestCase):
    def test_real_load_check_produces_need(self) -> None:
        load = master_load(shifts(shift_row()), [appointment((14, 0), 60)])
        need = one_master(
            load,
            catalog(("11", "501", 60)),
            services=services_map(("11", "501")),
        )

        self.assertTrue(need.has_need_any_day)
        self.assertEqual(need.need_days, (DAY,))
        self.assertEqual(need.threshold_percent, 75)

    def test_real_fully_booked_shift_has_no_need(self) -> None:
        load = master_load(shifts(shift_row()), [appointment((10, 0), 600)])
        need = one_master(
            load,
            catalog(("11", "501", 60)),
            services=services_map(("11", "501")),
        )

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_BUSY)

    def test_day_off_master_absent_from_result(self) -> None:
        load = master_load(shifts(shift_row(state="no_intervals")), [])
        needs = build_master_need(load, timing_catalog=catalog(("11", "501", 60)))

        self.assertEqual(needs, ())

    def test_no_free_resource_day_reason(self) -> None:
        # 100% загрузки: свободных минут нет вовсе.
        load = load_from_days(day_load(load_percent=100))
        need = one_master(load, catalog(("11", "501", 60)))

        self.assertFalse(need.has_need_any_day)
        self.assertEqual(need.day_needs[0].reason, REASON_BUSY)


class MultipleMastersTests(unittest.TestCase):
    def test_each_master_gets_separate_need(self) -> None:
        rows = (
            day_load(day=DAY, staff_id="11", load_percent=50,
                     free_intervals=(MinuteInterval(900, 1200),)),
            day_load(day=DAY, staff_id="12", load_percent=90,
                     free_intervals=(MinuteInterval(1140, 1200),)),
        )
        load = load_from_days(*rows)
        needs = build_master_need(
            load,
            timing_catalog=catalog(("11", "501", 60), ("12", "501", 60)),
            services_by_staff=services_map(("11", "501"), ("12", "501")),
        )
        by_id = {item.staff_id: item for item in needs}

        self.assertTrue(by_id["11"].has_need_any_day)
        self.assertFalse(by_id["12"].has_need_any_day)
        self.assertEqual(by_id["12"].day_needs[0].reason, REASON_BUSY)


class NeedsFilterTests(unittest.TestCase):
    def test_needed_services_filter_narrows_fit(self) -> None:
        # Свободно 45 минут: с фильтром только на 60-минутную услугу места нет.
        load = load_from_days(
            day_load(load_percent=50, free_intervals=(MinuteInterval(1155, 1200),))
        )
        full = one_master(
            load,
            catalog(("11", "501", 60), ("11", "502", 30)),
            services=services_map(("11", "501"), ("11", "502")),
        )
        self.assertTrue(full.has_need_any_day)

        needs = build_master_need(
            load,
            timing_catalog=catalog(("11", "501", 60), ("11", "502", 30)),
            services_by_staff=services_map(("11", "501"), ("11", "502")),
            needed_services=("501",),
        )
        self.assertFalse(needs[0].has_need_any_day)
        self.assertEqual(needs[0].day_needs[0].reason, REASON_TOO_SHORT)


class ReadOnlyTests(unittest.TestCase):
    def test_master_load_is_not_modified(self) -> None:
        source = master_load(shifts(shift_row()), [appointment((14, 0), 60)])
        before = (source.company_id, source.days, source.rows, dict(source.by_staff))

        build_master_need(source, timing_catalog=catalog(("11", "501", 60)))

        self.assertEqual(
            (source.company_id, source.days, source.rows, dict(source.by_staff)),
            before,
        )


if __name__ == "__main__":
    unittest.main()
