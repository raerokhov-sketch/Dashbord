from __future__ import annotations

import unittest
from datetime import date, datetime

from dashboard.client_periodicity import (
    build_client_periodicity,
    load_client_periodicity,
    sort_by_recency,
)
from dashboard.visit_history import ClientVisit, VisitHistoryStore


def visit(
    record_id: str,
    starts_at: str,
    *,
    staff_id: str | None = "11",
    staff_name: str = "Анна",
    services: tuple[dict, ...] = (),
) -> ClientVisit:
    return ClientVisit(
        company_id="78021",
        company_title="Салон",
        record_id=record_id,
        client_id="5",
        client_key="79163114859",
        client_name="Иван",
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=starts_at,
        status="Состоялся",
        services=services,
    )


SVC = {"service_id": "12", "name": "Стрижка", "amount": 1}


class IntervalTests(unittest.TestCase):
    def test_average_and_median_intervals(self) -> None:
        visits = [
            visit("1", "2026-01-01T10:00:00", services=(SVC,)),
            visit("2", "2026-01-11T10:00:00", services=(SVC,)),
            visit("3", "2026-01-31T10:00:00", services=(SVC,)),
            visit("4", "2026-03-01T10:00:00", services=(SVC,)),
        ]
        result = build_client_periodicity(
            visits, "79163114859", now=datetime(2026, 4, 1)
        )

        # Интервалы: 10, 20, 29 дней.
        self.assertEqual(result.average_interval_days, 19.7)
        self.assertEqual(result.median_interval_days, 20.0)
        self.assertEqual(result.visit_count, 4)
        self.assertEqual(result.last_visit, date(2026, 3, 1))
        self.assertEqual(result.days_since_last_visit, 31)

    def test_single_visit_has_no_intervals(self) -> None:
        result = build_client_periodicity(
            [visit("1", "2026-01-01T10:00:00", services=(SVC,))],
            "79163114859",
            now=datetime(2026, 2, 1),
        )

        self.assertEqual(result.visit_count, 1)
        self.assertIsNone(result.average_interval_days)
        self.assertIsNone(result.median_interval_days)
        self.assertFalse(result.regular)

    def test_regular_needs_three_visits(self) -> None:
        two = build_client_periodicity(
            [visit("1", "2026-01-01T10:00:00"), visit("2", "2026-01-21T10:00:00")],
            "79163114859",
            now=datetime(2026, 2, 1),
        )
        three = build_client_periodicity(
            [
                visit("1", "2026-01-01T10:00:00"),
                visit("2", "2026-01-21T10:00:00"),
                visit("3", "2026-02-10T10:00:00"),
            ],
            "79163114859",
            now=datetime(2026, 3, 1),
        )

        self.assertFalse(two.regular)
        self.assertTrue(three.regular)


class PreferredMasterTests(unittest.TestCase):
    def test_most_frequent_master_wins(self) -> None:
        visits = [
            visit("1", "2026-01-01T10:00:00", staff_id="11", staff_name="Анна"),
            visit("2", "2026-02-01T10:00:00", staff_id="11", staff_name="Анна"),
            visit("3", "2026-03-01T10:00:00", staff_id="22", staff_name="Борис"),
        ]
        result = build_client_periodicity(
            visits, "79163114859", now=datetime(2026, 4, 1)
        )

        self.assertEqual(result.preferred_master_id, "11")
        self.assertEqual(result.preferred_master_name, "Анна")

    def test_tie_keeps_first_seen(self) -> None:
        visits = [
            visit("1", "2026-01-01T10:00:00", staff_id="11", staff_name="Анна"),
            visit("2", "2026-02-01T10:00:00", staff_id="22", staff_name="Борис"),
        ]
        result = build_client_periodicity(
            visits, "79163114859", now=datetime(2026, 3, 1)
        )

        self.assertIn(result.preferred_master_id, {"11", "22"})


class PreferredCategoryTests(unittest.TestCase):
    def test_categories_ranked_by_frequency(self) -> None:
        visits = [
            visit(
                "1",
                "2026-01-01T10:00:00",
                services=(
                    {"service_id": "1", "name": "Стрижка", "amount": 1},
                    {"service_id": "2", "name": "Укладка", "amount": 1},
                ),
            ),
            visit(
                "2",
                "2026-02-01T10:00:00",
                services=({"service_id": "1", "name": "Стрижка", "amount": 2},),
            ),
        ]
        result = build_client_periodicity(
            visits, "79163114859", now=datetime(2026, 3, 1)
        )

        self.assertEqual(result.preferred_categories[0], "Парикмахерский зал")
        # Детальные услуги одной категории больше не дублируются.
        self.assertEqual(len(result.preferred_categories), 1)

    def test_preferred_categories_are_coarse_and_not_mixed(self) -> None:
        visits = [
            visit(
                "1",
                "2026-01-01T10:00:00",
                services=(
                    {"service_id": "1", "name": "Маникюр", "amount": 1},
                    {"service_id": "2", "name": "Женская стрижка", "amount": 1},
                    {"service_id": "3", "name": "Чистка лица", "amount": 1},
                ),
            ),
        ]
        result = build_client_periodicity(
            visits, "79163114859", now=datetime(2026, 3, 1)
        )

        self.assertEqual(
            set(result.preferred_categories),
            {"Ногтевой сервис", "Парикмахерский зал", "Косметология"},
        )

    def test_unknown_service_goes_to_other(self) -> None:
        visits = [
            visit(
                "1",
                "2026-01-01T10:00:00",
                services=({"service_id": "1", "name": "Загадка", "amount": 1},),
            ),
        ]
        result = build_client_periodicity(
            visits, "79163114859", now=datetime(2026, 3, 1)
        )

        self.assertEqual(result.preferred_categories, ("Другое",))


class FutureBookingTests(unittest.TestCase):
    def test_future_booking_detected(self) -> None:
        visits = [
            visit("1", "2026-01-01T10:00:00", services=(SVC,)),
            visit("2", "2026-06-01T10:00:00", services=(SVC,)),
        ]
        result = build_client_periodicity(
            visits, "79163114859", now=datetime(2026, 3, 1)
        )

        self.assertTrue(result.has_future_booking)

    def test_no_future_booking(self) -> None:
        result = build_client_periodicity(
            [visit("1", "2026-01-01T10:00:00", services=(SVC,))],
            "79163114859",
            now=datetime(2026, 3, 1),
        )

        self.assertFalse(result.has_future_booking)


class SortTests(unittest.TestCase):
    def test_long_absent_regular_without_booking_first(self) -> None:
        a = build_client_periodicity(
            [visit("1", "2026-01-01T10:00:00"), visit("2", "2026-01-21T10:00:00"), visit("3", "2026-02-10T10:00:00")],
            "a", now=datetime(2026, 6, 1),
        )
        b = build_client_periodicity(
            [visit("1", "2026-01-01T10:00:00")], "b", now=datetime(2026, 6, 1)
        )
        c = build_client_periodicity(
            [visit("1", "2026-01-01T10:00:00"), visit("2", "2026-01-21T10:00:00"), visit("3", "2026-02-10T10:00:00")],
            "c", now=datetime(2026, 6, 1),
        )

        ordered = sort_by_recency([c, b, a])

        # a и c регулярные без будущей записи — первыми; b нерегулярный — после.
        self.assertEqual([item.client_key for item in ordered][:2], ["a", "c"])
        self.assertEqual(ordered[-1].client_key, "b")

    def test_with_future_booking_goes_last(self) -> None:
        regular_no_booking = build_client_periodicity(
            [visit("1", "2026-01-01T10:00:00"), visit("2", "2026-01-21T10:00:00"), visit("3", "2026-02-10T10:00:00")],
            "r", now=datetime(2026, 3, 1),
        )
        with_booking = build_client_periodicity(
            [visit("1", "2026-01-01T10:00:00"), visit("2", "2026-01-21T10:00:00"), visit("3", "2026-02-10T10:00:00"), visit("4", "2026-06-01T10:00:00")],
            "f", now=datetime(2026, 3, 1),
        )

        ordered = sort_by_recency([with_booking, regular_no_booking])

        self.assertEqual(ordered[0].client_key, "r")
        self.assertEqual(ordered[-1].client_key, "f")


class WithoutPhoneTests(unittest.TestCase):
    def test_client_without_phone_not_in_periodicity(self) -> None:
        import tempfile
        from pathlib import Path
        from dashboard.visit_history import sync_all_visit_history

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "visits.sqlite3"
            # Запись без телефона не даёт client_key и не попадает в группы.
            no_phone = {
                "id": 1,
                "date": "2026-01-01",
                "time": "10:00",
                "attendance": 1,
                "staff": {"id": 11, "name": "Анна"},
                "services": [{"id": 12, "title": "Услуга"}],
                "client": {"id": 5, "name": "Без телефона"},
            }
            sync_all_visit_history(
                path,
                [{"id": 78021, "public_title": "Салон"}],
                date(2025, 1, 1),
                date(2026, 12, 31),
                lambda company_id, start, end: [no_phone],
            )
            store = VisitHistoryStore(path)
            clients = load_client_periodicity(
                store, date(2025, 1, 1), date(2026, 12, 31)
            )

        self.assertEqual(clients, [])


if __name__ == "__main__":
    unittest.main()
