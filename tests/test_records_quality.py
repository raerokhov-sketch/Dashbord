from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any

from dashboard.analytics import Appointment, normalize_appointments
from dashboard.records_quality import (
    NO_DATA,
    REASON_DURATION_EXCEEDS,
    REASON_NO_CLIENT,
    REASON_NO_SERVICES,
    STATUS_EXCEEDS,
    STATUS_NEEDS_REVIEW,
    STATUS_NO_ACTUAL,
    STATUS_NO_NORMATIVE,
    STATUS_OK,
    build_records_quality,
)
from dashboard.service_timings import ServiceCatalog, ServiceTiming

COMPANY = "78021"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 10, 31)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))

STAFF = [
    {"id": 11, "name": "Анна"},
    {"id": 12, "name": "Борис"},
    {"id": 1652036, "name": "Предварительная запись"},
]


def timing(staff_id: str, service_id: str, minutes: float | None) -> ServiceTiming:
    return ServiceTiming(
        company_id=COMPANY,
        staff_id=staff_id,
        service_id=service_id,
        duration_minutes=minutes,
        source="test",
        updated_at=datetime(2026, 10, 31, tzinfo=timezone.utc),
    )


def catalog(*timings: ServiceTiming) -> ServiceCatalog:
    return ServiceCatalog(
        company_id=COMPANY,
        services_by_staff={},
        timings={
            (item.company_id, item.staff_id, item.service_id): item
            for item in timings
        },
        updated_at=datetime(2026, 10, 31, tzinfo=timezone.utc),
        max_age_hours=24,
    )


def appointment(
    *,
    record_id: str = "1",
    staff_id: str = "11",
    staff_name: str = "Анна",
    minutes: float | None = 60,
    service_ids: tuple[str, ...] = ("501",),
    service_names: tuple[str, ...] = ("Стрижка",),
    client_id: str | None = "4242",
    day: date = DAY,
    hour: int = 10,
    amounts: tuple[int | None, ...] | None = None,
) -> Appointment:
    return Appointment(
        record_id=record_id,
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=datetime.combine(day, datetime.min.time(), tzinfo=TZ).replace(
            hour=hour
        ),
        duration_minutes=minutes,
        planned_revenue=1000.0,
        service_ids=service_ids,
        service_names=service_names,
        client_id=client_id,
        service_amounts=(
            amounts
            if amounts is not None
            else tuple(1 for _ in service_ids)
        ),
    )


def build(appointments: list[Appointment], timings: ServiceCatalog | None = None):
    return build_records_quality(
        company_id=COMPANY,
        days=DAYS,
        appointments=appointments,
        staff=STAFF,
        timing_catalog=timings,
    )


class DurationComparisonTests(unittest.TestCase):
    def test_actual_longer_than_normative_is_flagged(self) -> None:
        quality = build(
            [appointment(minutes=75)],
            catalog(timing("11", "501", 60)),
        )
        row = quality.rows[0]

        self.assertEqual(row.status, STATUS_EXCEEDS)
        self.assertEqual(row.normative_minutes, 60)
        self.assertEqual(row.actual_minutes, 75)
        self.assertEqual(row.overrun_minutes, 15)
        self.assertTrue(row.is_problem)
        self.assertEqual(row.reasons, (REASON_DURATION_EXCEEDS,))

    def test_actual_equal_to_normative_is_not_flagged(self) -> None:
        quality = build(
            [appointment(minutes=60)],
            catalog(timing("11", "501", 60)),
        )
        row = quality.rows[0]

        self.assertEqual(row.status, STATUS_OK)
        self.assertFalse(row.is_problem)
        self.assertEqual(row.reasons, ())
        # Ровно по нормативу: превышения нет (отображается как «—»).
        self.assertEqual(row.overrun_minutes, 0)

    def test_actual_shorter_than_normative_is_not_flagged(self) -> None:
        quality = build(
            [appointment(minutes=45)],
            catalog(timing("11", "501", 60)),
        )
        row = quality.rows[0]

        self.assertEqual(row.status, STATUS_OK)
        self.assertFalse(row.is_problem)
        self.assertEqual(row.overrun_minutes, -15)
        self.assertNotIn(REASON_DURATION_EXCEEDS, row.reasons)

    def test_same_service_has_different_normatives_per_master(self) -> None:
        quality = build(
            [
                appointment(record_id="1", staff_id="11", staff_name="Анна", minutes=45),
                appointment(record_id="2", staff_id="12", staff_name="Борис", minutes=45),
            ],
            catalog(
                timing("11", "501", 30),  # у Анны норматив 30 -> превышение
                timing("12", "501", 60),  # у Бориса норматив 60 -> норма
            ),
        )
        by_record = {row.record_id: row for row in quality.rows}

        self.assertEqual(by_record["1"].normative_minutes, 30)
        self.assertEqual(by_record["1"].status, STATUS_EXCEEDS)
        self.assertEqual(by_record["2"].normative_minutes, 60)
        self.assertEqual(by_record["2"].status, STATUS_OK)
        self.assertFalse(by_record["2"].is_problem)


class MissingDataTests(unittest.TestCase):
    def test_record_without_services_is_flagged(self) -> None:
        quality = build(
            [appointment(service_ids=(), service_names=(), minutes=60)],
            catalog(timing("11", "501", 60)),
        )
        row = quality.rows[0]

        self.assertIn(REASON_NO_SERVICES, row.reasons)
        self.assertTrue(row.is_problem)
        self.assertEqual(row.services, NO_DATA)
        # Норматив не подбирается: это отдельный статус, а не превышение.
        self.assertEqual(row.status, STATUS_NO_NORMATIVE)
        self.assertNotEqual(row.status, STATUS_EXCEEDS)

    def test_record_without_client_id_is_flagged(self) -> None:
        quality = build(
            [appointment(client_id=None)],
            catalog(timing("11", "501", 60)),
        )
        row = quality.rows[0]

        self.assertIn(REASON_NO_CLIENT, row.reasons)
        self.assertTrue(row.is_problem)
        # Длительность в норме, поэтому красный цвет только из-за client_id.
        self.assertEqual(row.status, STATUS_OK)

    def test_missing_timing_is_separate_status_not_overrun(self) -> None:
        quality = build(
            [appointment(minutes=90)],
            catalog(),  # каталог без тайминга для услуги
        )
        row = quality.rows[0]

        # Длительность услуги неизвестна: время не выдумывается, запись
        # помечается как требующая уточнения, а не «Превышение».
        self.assertEqual(row.status, STATUS_NEEDS_REVIEW)
        self.assertIsNone(row.normative_minutes)
        self.assertIsNone(row.overrun_minutes)
        self.assertNotIn(REASON_DURATION_EXCEEDS, row.reasons)
        self.assertFalse(row.is_problem)
        self.assertIn("нет тайминга", (row.note or "").lower())

    def test_missing_catalog_is_no_normative(self) -> None:
        quality = build([appointment(minutes=90)], None)
        row = quality.rows[0]

        self.assertEqual(row.status, STATUS_NO_NORMATIVE)
        self.assertIsNone(row.normative_minutes)

    def test_missing_actual_duration_is_no_actual(self) -> None:
        quality = build(
            [appointment(minutes=None)],
            catalog(timing("11", "501", 60)),
        )
        row = quality.rows[0]

        self.assertEqual(row.status, STATUS_NO_ACTUAL)
        self.assertIsNone(row.actual_minutes)
        self.assertIsNone(row.overrun_minutes)
        self.assertFalse(row.is_problem)


class ComplexDurationTests(unittest.TestCase):
    def test_several_services_normative_is_the_sum(self) -> None:
        quality = build(
            [
                appointment(
                    minutes=130,
                    service_ids=("501", "502"),
                    service_names=("Стрижка", "Укладка"),
                )
            ],
            # Норматив записи = 60 + 60 = 120 минут.
            catalog(timing("11", "501", 60), timing("11", "502", 60)),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 120)
        self.assertEqual(row.overrun_minutes, 10)
        self.assertEqual(row.status, STATUS_EXCEEDS)
        self.assertIn("60 мин + 60 мин", row.note or "")

    def test_several_services_within_normative_are_ok(self) -> None:
        quality = build(
            [
                appointment(
                    minutes=90,
                    service_ids=("501", "502"),
                    service_names=("Стрижка", "Укладка"),
                )
            ],
            catalog(timing("11", "501", 60), timing("11", "502", 60)),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 120)
        self.assertEqual(row.overrun_minutes, -30)
        self.assertEqual(row.status, STATUS_OK)
        self.assertFalse(row.is_problem)

    def test_three_services_sum_exactly(self) -> None:
        # Пример из требований: 60 + 120 + 30 = 210 минут.
        quality = build(
            [
                appointment(
                    minutes=210,
                    service_ids=("501", "502", "503"),
                    service_names=("Стрижка", "Окрашивание", "Уход"),
                    amounts=(1, 1, 1),
                )
            ],
            catalog(
                timing("11", "501", 60),
                timing("11", "502", 120),
                timing("11", "503", 30),
            ),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 210)
        self.assertEqual(row.status, STATUS_OK)
        self.assertFalse(row.is_problem)

    def test_missing_timing_in_complex_record_requires_review(self) -> None:
        # Длительность одной услуги неизвестна: время не выдумывается.
        quality = build(
            [
                appointment(
                    minutes=500,
                    service_ids=("501", "502"),
                    service_names=("Стрижка", "Укладка"),
                )
            ],
            catalog(timing("11", "501", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.status, STATUS_NEEDS_REVIEW)
        self.assertIsNone(row.normative_minutes)
        self.assertIsNone(row.overrun_minutes)
        self.assertFalse(row.is_problem)
        self.assertIn("502", row.note or "")


class MultipleReasonsTests(unittest.TestCase):
    def test_one_record_can_have_several_reasons(self) -> None:
        quality = build(
            [appointment(minutes=90, client_id=None)],
            catalog(timing("11", "501", 60)),
        )
        row = quality.rows[0]

        self.assertEqual(
            row.reasons,
            (REASON_NO_CLIENT, REASON_DURATION_EXCEEDS),
        )
        self.assertIn("Фактическая длительность", row.reasons_text)
        self.assertIn("Нет client_id", row.reasons_text)

    def test_no_services_and_no_client_are_both_listed(self) -> None:
        quality = build(
            [appointment(service_ids=(), service_names=(), client_id=None)],
            catalog(),
        )
        row = quality.rows[0]

        self.assertEqual(row.reasons, (REASON_NO_SERVICES, REASON_NO_CLIENT))
        self.assertTrue(row.is_problem)


class TechnicalStaffTests(unittest.TestCase):
    def test_technical_staff_is_excluded_from_quality_check_only(self) -> None:
        appointments = [
            appointment(record_id="1", staff_id="11"),
            appointment(
                record_id="2",
                staff_id="1652036",
                staff_name="Предварительная запись",
                minutes=200,
            ),
        ]
        quality = build(appointments, catalog(timing("11", "501", 60)))

        self.assertEqual([row.record_id for row in quality.rows], ["1"])
        self.assertEqual(quality.technical_staff_ids, ("1652036",))
        # Исходный список записей не изменён.
        self.assertEqual([item.record_id for item in appointments], ["1", "2"])

    def test_all_three_days_are_covered(self) -> None:
        appointments = [
            appointment(record_id="1"),
            appointment(record_id="2", day=DAY + timedelta(days=1)),
            appointment(record_id="3", day=DAY + timedelta(days=2)),
            appointment(record_id="4", day=DAY + timedelta(days=3)),
        ]
        quality = build(appointments, catalog(timing("11", "501", 60)))

        self.assertEqual([row.record_id for row in quality.rows], ["1", "2", "3"])
        self.assertEqual(quality.days, DAYS)


class ClientIdPropagationTests(unittest.TestCase):
    def test_client_id_is_taken_from_record(self) -> None:
        record = {
            "id": 1,
            "datetime": "2026-10-31T10:00:00+03:00",
            "staff_id": 11,
            "seance_length": 3600,
            "client_id": 4242,
            "services": [{"id": 501, "title": "Стрижка"}],
        }

        parsed = normalize_appointments([record], {"11": "Анна"})

        self.assertEqual(parsed[0].client_id, "4242")

    def test_client_id_is_taken_from_nested_client(self) -> None:
        record = {
            "id": 2,
            "datetime": "2026-10-31T10:00:00+03:00",
            "staff_id": 11,
            "seance_length": 3600,
            "client": {"id": 777},
            "services": [{"id": 501, "title": "Стрижка"}],
        }

        parsed = normalize_appointments([record], {"11": "Анна"})

        self.assertEqual(parsed[0].client_id, "777")

    def test_client_id_absent_stays_none(self) -> None:
        record = {
            "id": 3,
            "datetime": "2026-10-31T10:00:00+03:00",
            "staff_id": 11,
            "seance_length": 3600,
            "services": [{"id": 501, "title": "Стрижка"}],
        }

        quality = build(
            normalize_appointments([record], {"11": "Анна"}),
            catalog(timing("11", "501", 60)),
        )

        self.assertIn(REASON_NO_CLIENT, quality.rows[0].reasons)


class QuantityTests(unittest.TestCase):
    """Количество из структурного поля `amount` применяется только к нормативу."""

    def test_quantity_two_at_exact_duration_is_not_exceeded(self) -> None:
        # 30 мин × 2 = 60; запись 60 минут — превышения нет.
        quality = build(
            [appointment(minutes=60, amounts=(2,))],
            catalog(timing("11", "501", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 60)
        self.assertEqual(row.actual_minutes, 60)
        self.assertEqual(row.status, STATUS_OK)
        self.assertFalse(row.is_problem)
        self.assertNotIn(REASON_DURATION_EXCEEDS, row.reasons)
        self.assertIn("30 мин × 2", row.note or "")

    def test_quantity_two_at_longer_duration_is_exceeded_by_15(self) -> None:
        quality = build(
            [appointment(minutes=75, amounts=(2,))],
            catalog(timing("11", "501", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 60)
        self.assertEqual(row.overrun_minutes, 15)
        self.assertEqual(row.status, STATUS_EXCEEDS)
        self.assertTrue(row.is_problem)

    def test_quantity_does_not_multiply_actual_duration(self) -> None:
        quality = build(
            [appointment(minutes=60, amounts=(2,))],
            catalog(timing("11", "501", 30)),
        )

        # Фактическая длительность записи остаётся 60, а не 120.
        self.assertEqual(quality.rows[0].actual_minutes, 60)
        self.assertEqual(quality.rows[0].overrun_minutes, 0)

    def test_single_service_keeps_previous_result(self) -> None:
        quality = build(
            [appointment(minutes=45)],
            catalog(timing("11", "501", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 30)
        self.assertEqual(row.overrun_minutes, 15)
        self.assertEqual(row.status, STATUS_EXCEEDS)

    def test_three_units_are_multiplied(self) -> None:
        quality = build(
            [appointment(minutes=95, amounts=(3,))],
            catalog(timing("11", "501", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 90)
        self.assertEqual(row.overrun_minutes, 5)
        self.assertEqual(row.status, STATUS_EXCEEDS)

    def test_unreliable_quantity_requires_review_without_guessing(self) -> None:
        quality = build(
            [appointment(minutes=90, amounts=(None,))],
            catalog(timing("11", "501", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.status, STATUS_NEEDS_REVIEW)
        self.assertIsNone(row.normative_minutes)
        self.assertIsNone(row.overrun_minutes)
        self.assertNotIn(REASON_DURATION_EXCEEDS, row.reasons)
        self.assertFalse(row.is_problem)
        self.assertIn("Количество", row.note or "")

    def test_missing_amounts_entirely_requires_review(self) -> None:
        # Данные пришли без количества (пустой кортеж) — не догадываемся.
        quality = build(
            [appointment(minutes=90, amounts=())],
            catalog(timing("11", "501", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.status, STATUS_NEEDS_REVIEW)
        self.assertIsNone(row.normative_minutes)

    def test_repeated_identical_rows_are_not_double_counted(self) -> None:
        # Та же услуга двумя строками с тем же количеством — не ×2 повторно.
        quality = build(
            [
                appointment(
                    minutes=60,
                    service_ids=("501", "501"),
                    service_names=("Стрижка", "Стрижка"),
                    amounts=(2, 2),
                )
            ],
            catalog(timing("11", "501", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 60)
        self.assertEqual(row.status, STATUS_OK)
        self.assertFalse(row.is_problem)

    def test_quantity_applies_per_service_in_complex_record(self) -> None:
        # Количество умножает норматив своей услуги: 30×2 + 30 = 90 минут.
        quality = build(
            [
                appointment(
                    minutes=120,
                    service_ids=("501", "502"),
                    service_names=("Стрижка", "Укладка"),
                    amounts=(2, 1),
                )
            ],
            catalog(timing("11", "501", 30), timing("11", "502", 30)),
        )
        row = quality.rows[0]

        self.assertEqual(row.normative_minutes, 90)
        self.assertEqual(row.overrun_minutes, 30)
        self.assertEqual(row.status, STATUS_EXCEEDS)


class ServiceAmountParsingTests(unittest.TestCase):
    """`services[].amount` — структурное поле количества в журнале YCLIENTS."""

    def record(self, services: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "id": 1,
            "datetime": "2026-11-01T10:00:00+03:00",
            "staff_id": 11,
            "seance_length": 3600,
            "client_id": 5,
            "services": services,
        }

    def parse(self, services: list[dict[str, Any]]) -> Appointment:
        return normalize_appointments([self.record(services)], {"11": "Анна"})[0]

    def test_amount_two_is_kept(self) -> None:
        parsed = self.parse(
            [
                {
                    "id": 25205730,
                    "title": "Мужская стрижка",
                    "amount": 2,
                    "cost_per_unit": 1200,
                    "cost": 2400,
                }
            ]
        )

        self.assertEqual(parsed.service_amounts, (2,))
        self.assertEqual(parsed.duration_minutes, 60)

    def test_amount_missing_is_none(self) -> None:
        parsed = self.parse([{"id": 501, "title": "Стрижка"}])

        self.assertEqual(parsed.service_amounts, (None,))

    def test_inconsistent_cost_per_unit_makes_amount_unreliable(self) -> None:
        parsed = self.parse(
            [
                {
                    "id": 501,
                    "title": "Стрижка",
                    "amount": 2,
                    "cost_per_unit": 1200,
                    "cost": 1300,
                }
            ]
        )

        self.assertEqual(parsed.service_amounts, (None,))

    def test_non_positive_or_fractional_amount_is_unreliable(self) -> None:
        for raw in (0, -2, 1.5, "abc", True):
            with self.subTest(raw=raw):
                parsed = self.parse([{"id": 501, "amount": raw}])
                self.assertEqual(parsed.service_amounts, (None,))

    def test_amounts_stay_aligned_with_sorted_service_ids(self) -> None:
        parsed = self.parse(
            [
                {"id": 900, "title": "Вторая", "amount": 3},
                {"id": 100, "title": "Первая", "amount": 2},
            ]
        )

        self.assertEqual(parsed.service_ids, ("100", "900"))
        self.assertEqual(parsed.service_amounts, (2, 3))

    def test_duplicate_rows_are_not_summed(self) -> None:
        parsed = self.parse(
            [
                {"id": 501, "title": "Стрижка", "amount": 2},
                {"id": 501, "title": "Стрижка", "amount": 2},
            ]
        )

        from dashboard.records_quality import _service_positions

        positions = _service_positions(parsed)
        self.assertEqual(positions, {"501": 2})


if __name__ == "__main__":
    unittest.main()
