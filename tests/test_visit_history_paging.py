from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from dashboard.client_periodicity import (
    build_client_periodicity,
    load_client_periodicity_page,
    sort_by_recency,
)
from dashboard.visit_history import (
    ALL_COMPANIES,
    DEFAULT_CLIENT_PAGE_SIZE,
    MAX_CLIENT_PAGE_SIZE,
    NEEDS_REVIEW,
    ORDER_KEY,
    VisitHistoryError,
    VisitHistoryStore,
    sync_all_visit_history_paged,
)


START = date(2025, 1, 1)
END = date(2026, 12, 31)
TODAY = date(2026, 11, 5)

COMPANIES = [
    {"id": 78021, "public_title": "Салон на Ленина"},
    {"id": 99817, "public_title": "Салон на Мира"},
]


def record(
    record_id: int,
    day: str,
    *,
    phone: str = "79163114859",
    client_id: int = 5,
    client_name: str = "Иван",
    attendance: int = 1,
    staff_id: int = 11,
    service: str = "Стрижка",
) -> dict:
    return {
        "id": record_id,
        "date": day,
        "time": "10:00",
        "attendance": attendance,
        "staff": {"id": staff_id, "name": "Анна"},
        "services": [{"id": 12, "title": service}],
        "client": {"id": client_id, "name": client_name, "phone": phone},
    }


class PagingTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def load(self, pages_by_company: dict[str, list[list[dict]]]) -> VisitHistoryStore:
        def iter_pages(company_id: str, start: date, end: date):
            return iter(pages_by_company.get(company_id, []))

        sync_all_visit_history_paged(
            self.path,
            COMPANIES,
            START,
            END,
            iter_pages,
        )
        return VisitHistoryStore(self.path)


class FutureBookingHorizonStoreTests(PagingTestBase):
    """Горизонт 30 дней проверяется и на уровне SQL-запросов хранилища."""

    def _store_with_booking(self, days_ahead: int, attendance: int = 2):
        booking_day = TODAY + timedelta(days=days_ahead)
        return self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", phone="79160000011", client_id=11),
                        record(
                            2,
                            booking_day.isoformat(),
                            phone="79160000011",
                            client_id=11,
                            attendance=attendance,
                        ),
                    ]
                ]
            }
        )

    def test_booking_inside_horizon_appears_in_list(self) -> None:
        store = self._store_with_booking(29)
        page = store.client_list(ALL_COMPANIES, START, END, today=TODAY)

        self.assertTrue(page.clients[0].has_future_booking)
        self.assertEqual(page.clients[0].visit_count, 1)

    def test_booking_beyond_horizon_is_not_future(self) -> None:
        store = self._store_with_booking(31)
        page = store.client_list(ALL_COMPANIES, START, END, today=TODAY)

        self.assertFalse(page.clients[0].has_future_booking)
        self.assertEqual(page.clients[0].visit_count, 1)

    def test_bookings_query_respects_horizon(self) -> None:
        inside = self._store_with_booking(29)
        found_in = inside.client_key_bookings_many(
            ALL_COMPANIES, ["79160000011"], today=TODAY
        )

        beyond = self._store_with_booking(31)
        found_out = beyond.client_key_bookings_many(
            ALL_COMPANIES, ["79160000011"], today=TODAY
        )

        self.assertEqual(len(found_in.get("79160000011", ())), 1)
        self.assertEqual(found_out.get("79160000011", ()), ())

    def test_pending_booking_is_kept_with_its_attendance_code(self) -> None:
        store = self._store_with_booking(29, attendance=0)
        found = store.client_key_bookings_many(
            ALL_COMPANIES, ["79160000011"], today=TODAY
        )

        booking = found["79160000011"][0]
        # «Ожидание» остаётся в данных, но код 0 не превращается в 2.
        self.assertEqual(booking.future_attendance, 0)

    def test_bookings_horizon_constant_matches_profiles(self) -> None:
        from dashboard.visit_history import FUTURE_BOOKING_HORIZON_DAYS as store_days
        from dashboard.client_profiles import (
            FUTURE_BOOKING_HORIZON_DAYS as profile_days,
        )

        self.assertEqual(store_days, 30)
        self.assertEqual(profile_days, 30)


class ActiveBookingDayTests(PagingTestBase):
    """Активная запись занимает клиента на весь свой день."""

    def _store_with_booking(self, day: str, attendance: int):
        return self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", phone="79160000011", client_id=11),
                        record(
                            2,
                            day,
                            phone="79160000011",
                            client_id=11,
                            attendance=attendance,
                        ),
                    ]
                ]
            }
        )

    def test_booking_today_with_passed_time_still_blocks(self) -> None:
        # Запись сегодня в 10:00, «сейчас» — 14:00 того же дня: время начала
        # уже прошло, но запись не закрыта, поэтому клиент ещё занят.
        store = self._store_with_booking("2026-11-05", attendance=0)
        found = store.client_key_bookings_many(
            ALL_COMPANIES,
            ["79160000011"],
            today=datetime(2026, 11, 5, 14, 0),
        )

        self.assertEqual(len(found.get("79160000011", ())), 1)

    def test_confirmed_booking_today_with_passed_time_still_blocks(self) -> None:
        store = self._store_with_booking("2026-11-05", attendance=2)
        found = store.client_key_bookings_many(
            ALL_COMPANIES,
            ["79160000011"],
            today=datetime(2026, 11, 5, 14, 0),
        )

        self.assertEqual(len(found.get("79160000011", ())), 1)

    def test_cancelled_booking_does_not_block(self) -> None:
        store = self._store_with_booking("2026-11-20", attendance=-1)
        found = store.client_key_bookings_many(
            ALL_COMPANIES, ["79160000011"], today=TODAY
        )

        self.assertEqual(found.get("79160000011", ()), ())

    def test_past_booking_does_not_block(self) -> None:
        store = self._store_with_booking("2026-11-01", attendance=0)
        found = store.client_key_bookings_many(
            ALL_COMPANIES, ["79160000011"], today=TODAY
        )

        self.assertEqual(found.get("79160000011", ()), ())


class ClientListPagingTests(PagingTestBase):
    def seed_many(self, count: int) -> VisitHistoryStore:
        records = [
            record(
                1000 + index,
                f"2026-01-{(index % 28) + 1:02d}",
                phone=f"7916{index:07d}",
                client_id=500 + index,
                client_name=f"Клиент {index}",
            )
            for index in range(count)
        ]
        # Одна страница на филиал: проверяем именно чтение из SQLite.
        return self.load({"78021": [records]})

    def test_first_page_uses_limit(self) -> None:
        store = self.seed_many(120)
        page = store.client_list(
            ALL_COMPANIES, START, END, limit=10, offset=0, today=TODAY
        )

        self.assertEqual(len(page.clients), 10)
        self.assertEqual(page.total, 120)
        self.assertEqual(page.limit, 10)
        self.assertEqual(page.offset, 0)
        self.assertTrue(page.has_more)

    def test_offset_returns_next_page_without_overlap(self) -> None:
        store = self.seed_many(30)
        first = store.client_list(
            ALL_COMPANIES, START, END, limit=10, offset=0, today=TODAY
        )
        second = store.client_list(
            ALL_COMPANIES, START, END, limit=10, offset=10, today=TODAY
        )

        first_keys = {group.client_key for group in first.clients}
        second_keys = {group.client_key for group in second.clients}
        self.assertEqual(len(second.clients), 10)
        self.assertFalse(first_keys & second_keys)
        self.assertEqual(first.total, second.total)

    def test_last_page_has_no_more(self) -> None:
        store = self.seed_many(25)
        page = store.client_list(
            ALL_COMPANIES, START, END, limit=10, offset=20, today=TODAY
        )

        self.assertEqual(len(page.clients), 5)
        self.assertFalse(page.has_more)
        self.assertEqual(page.total, 25)

    def test_page_beyond_end_is_empty(self) -> None:
        store = self.seed_many(5)
        page = store.client_list(
            ALL_COMPANIES, START, END, limit=10, offset=100, today=TODAY
        )

        self.assertEqual(page.clients, ())
        self.assertEqual(page.total, 5)

    def test_search_finds_client_by_partial_key(self) -> None:
        store = self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", phone="79163114859", client_id=5),
                        record(2, "2026-02-10", phone="79001112233", client_id=7),
                    ]
                ]
            }
        )
        page = store.client_list(
            ALL_COMPANIES, START, END, search="0011", today=TODAY
        )

        self.assertEqual([group.client_key for group in page.clients], ["79001112233"])
        self.assertEqual(page.total, 1)
        self.assertEqual(page.search, "0011")

    def test_search_ignores_non_digits_and_matches_client_key(self) -> None:
        store = self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", phone="79163114859"),
                        record(2, "2026-02-10", phone="79001112233", client_id=7),
                    ]
                ]
            }
        )
        page = store.client_list(
            ALL_COMPANIES, START, END, search="+7 (916) 311", today=TODAY
        )

        self.assertEqual([group.client_key for group in page.clients], ["79163114859"])

    def test_search_without_matches_returns_empty_page(self) -> None:
        store = self.seed_many(5)
        page = store.client_list(
            ALL_COMPANIES, START, END, search="99999999999", today=TODAY
        )

        self.assertEqual(page.clients, ())
        self.assertEqual(page.total, 0)

    def test_branch_filter_narrows_page_and_total(self) -> None:
        store = self.load(
            {
                "78021": [[record(1, "2026-01-10", phone="79163114859")]],
                "99817": [[record(2, "2026-02-10", phone="79001112233")]],
            }
        )
        everything = store.client_list(
            ALL_COMPANIES, START, END, today=TODAY
        )
        branch = store.client_list("99817", START, END, today=TODAY)

        self.assertEqual(everything.total, 2)
        self.assertEqual(branch.total, 1)
        self.assertEqual(branch.clients[0].client_key, "79001112233")
        self.assertEqual(branch.clients[0].company_ids, ("99817",))

    def test_recency_order_matches_sort_by_recency(self) -> None:
        store = self.load(
            {
                "78021": [
                    [
                        # Регулярный клиент, последний визит давно.
                        record(1, "2025-02-01", phone="79160000001", client_id=1),
                        record(2, "2025-03-01", phone="79160000001", client_id=1),
                        record(3, "2025-04-01", phone="79160000001", client_id=1),
                        # Нерегулярный клиент, последний визит свежее.
                        record(4, "2026-06-01", phone="79160000002", client_id=2),
                        # Клиент с будущей активной записью (не визит).
                        record(5, "2025-05-01", phone="79160000003", client_id=3),
                        record(6, "2025-06-01", phone="79160000003", client_id=3),
                        record(7, "2025-07-01", phone="79160000003", client_id=3),
                        record(
                            8,
                            # 20.11.2026 — в пределах горизонта 30 дней от TODAY
                            # (05.11.2026).
                            "2026-11-20",
                            phone="79160000003",
                            client_id=3,
                            attendance=2,
                        ),
                    ]
                ]
            }
        )
        page = store.client_list(ALL_COMPANIES, START, END, today=TODAY)

        # Порядок: сначала регулярные без будущей записи (давно не приходившие
        # раньше), затем нерегулярные, затем клиенты с будущей записью.
        self.assertEqual(
            [group.client_key for group in page.clients],
            ["79160000001", "79160000002", "79160000003"],
        )
        self.assertFalse(page.clients[0].has_future_booking)
        self.assertTrue(page.clients[2].has_future_booking)
        # Будущая запись не считается визитом.
        self.assertEqual(page.clients[2].visit_count, 3)

        visits = store.client_key_visits_many(
            ALL_COMPANIES,
            [group.client_key for group in page.clients],
            START,
            END,
        )
        expected = [
            item.client_key
            for item in sort_by_recency(
                [
                    build_client_periodicity(
                        visits[group.client_key],
                        group.client_key,
                        client_name=group.client_name,
                        now=datetime(2026, 11, 5, 12, 0),
                        has_future_booking=group.has_future_booking,
                    )
                    for group in page.clients
                ]
            )
        ]
        self.assertEqual(
            expected,
            [group.client_key for group in page.clients],
        )

    def test_key_order_is_available(self) -> None:
        store = self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", phone="79163114859"),
                        record(2, "2026-02-10", phone="79001112233", client_id=7),
                    ]
                ]
            }
        )
        page = store.client_list(
            ALL_COMPANIES, START, END, order=ORDER_KEY, today=TODAY
        )

        self.assertEqual(
            [group.client_key for group in page.clients],
            ["79001112233", "79163114859"],
        )

    def test_missing_phone_is_not_in_client_list(self) -> None:
        store = self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", phone="79163114859"),
                        record(2, "2026-02-10", phone="", client_id=7),
                    ]
                ]
            }
        )
        page = store.client_list(ALL_COMPANIES, START, END, today=TODAY)
        summary = store.summary(ALL_COMPANIES, START, END)

        self.assertEqual(page.total, 1)
        self.assertEqual(summary.visit_count, 2)
        self.assertEqual(summary.clients_without_phone, 1)

    def test_cancelled_only_client_is_not_in_client_list(self) -> None:
        store = self.load(
            {"78021": [[record(1, "2026-01-10", attendance=-1)]]}
        )
        page = store.client_list(ALL_COMPANIES, START, END, today=TODAY)

        self.assertEqual(page.clients, ())
        self.assertEqual(page.total, 0)

    def test_needs_review_survives_paging(self) -> None:
        store = self.load(
            {
                "78021": [[record(1, "2026-01-10", client_name="Иван")]],
                "99817": [[record(2, "2026-02-10", client_name="Пётр", client_id=7)]],
            }
        )
        page = store.client_list(ALL_COMPANIES, START, END, today=TODAY)

        self.assertEqual(len(page.clients), 1)
        self.assertEqual(page.clients[0].review_status, NEEDS_REVIEW)
        self.assertEqual(set(page.clients[0].names), {"Иван", "Пётр"})

    def test_invalid_paging_arguments_are_rejected(self) -> None:
        store = self.load({"78021": [[record(1, "2026-01-10")]]})

        with self.assertRaises(ValueError):
            store.client_list(ALL_COMPANIES, START, END, limit=0)
        with self.assertRaises(ValueError):
            store.client_list(ALL_COMPANIES, START, END, offset=-1)
        with self.assertRaises(ValueError):
            store.client_list(ALL_COMPANIES, START, END, order="unknown")
        with self.assertRaises(ValueError):
            store.client_list(ALL_COMPANIES, START, END, limit=10_000)
        self.assertEqual(
            len(
                store.client_list(
                    ALL_COMPANIES,
                    START,
                    END,
                    limit=MAX_CLIENT_PAGE_SIZE,
                    today=TODAY,
                ).clients
            ),
            1,
        )

    def test_default_page_size_is_bounded(self) -> None:
        store = self.seed_many(DEFAULT_CLIENT_PAGE_SIZE + 10)
        page = store.client_list(ALL_COMPANIES, START, END, today=TODAY)

        self.assertEqual(len(page.clients), DEFAULT_CLIENT_PAGE_SIZE)
        self.assertEqual(page.total, DEFAULT_CLIENT_PAGE_SIZE + 10)


class ClientVisitsManyTests(PagingTestBase):
    def test_visits_are_grouped_by_client_key(self) -> None:
        store = self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", phone="79163114859"),
                        record(2, "2026-02-10", phone="79001112233", client_id=7),
                    ]
                ]
            }
        )
        grouped = store.client_key_visits_many(
            ALL_COMPANIES,
            ["79163114859", "79001112233", "70000000000"],
            START,
            END,
        )

        self.assertEqual(len(grouped["79163114859"]), 1)
        self.assertEqual(len(grouped["79001112233"]), 1)
        self.assertEqual(grouped["70000000000"], [])

    def test_empty_key_list_does_not_query(self) -> None:
        store = self.load({"78021": [[record(1, "2026-01-10")]]})

        self.assertEqual(store.client_key_visits_many(ALL_COMPANIES, [], START, END), {})

    def test_cancelled_records_are_not_visits(self) -> None:
        store = self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", attendance=1),
                        record(2, "2026-01-11", attendance=-1),
                    ]
                ]
            }
        )
        grouped = store.client_key_visits_many(
            ALL_COMPANIES, ["79163114859"], START, END
        )

        self.assertEqual(len(grouped["79163114859"]), 1)


class DataVersionTests(PagingTestBase):
    def test_version_starts_at_zero(self) -> None:
        store = VisitHistoryStore(self.path)
        store.initialize()

        self.assertEqual(store.data_version(), 0)

    def test_version_grows_after_successful_load(self) -> None:
        store = VisitHistoryStore(self.path)
        store.initialize()
        before = store.data_version()
        synced = self.load({"78021": [[record(1, "2026-01-10")]]})

        self.assertGreater(synced.data_version(), before)

    def test_version_does_not_change_on_failure(self) -> None:
        store = self.load({"78021": [[record(1, "2026-01-10")]]})
        before = store.data_version()

        store.record_failure(
            "78021",
            START,
            END,
            status="error",
            fetched_count=0,
            error="HTTP 500",
            updated_at="2026-11-05T10:00:00+00:00",
        )

        self.assertEqual(store.data_version(), before)

    def test_version_does_not_change_when_pages_are_empty(self) -> None:
        store = self.load({"78021": [[record(1, "2026-01-10")]]})
        before = store.data_version()

        self.assertEqual(store.apply_page("78021", [], START, END, updated_at="t"), 0)
        self.assertEqual(store.data_version(), before)

    def test_version_grows_after_saved_page(self) -> None:
        store = VisitHistoryStore(self.path)
        store.initialize()
        before = store.data_version()

        stored = store.apply_page(
            "78021",
            [_normalized(1, "2026-01-10")],
            START,
            END,
            updated_at="2026-11-05T10:00:00+00:00",
        )

        self.assertEqual(stored, 1)
        self.assertGreater(store.data_version(), before)

    def test_version_survives_reopening_store(self) -> None:
        store = self.load({"78021": [[record(1, "2026-01-10")]]})
        version = store.data_version()

        self.assertEqual(VisitHistoryStore(self.path).data_version(), version)

    def test_failed_branch_does_not_hide_previous_version(self) -> None:
        def iter_ok(company_id: str, start: date, end: date):
            return iter([[record(1, "2026-01-10")]])

        sync_all_visit_history_paged(self.path, COMPANIES[:1], START, END, iter_ok)
        store = VisitHistoryStore(self.path)
        before = store.data_version()

        def iter_broken(company_id: str, start: date, end: date):
            raise RuntimeError("HTTP 502")

        sync_all_visit_history_paged(self.path, COMPANIES[1:], START, END, iter_broken)

        self.assertEqual(store.data_version(), before)


class IndexTests(PagingTestBase):
    def test_client_key_starts_date_index_exists(self) -> None:
        VisitHistoryStore(self.path).initialize()

        connection = sqlite3.connect(self.path)
        try:
            rows = connection.execute(
                "PRAGMA index_list(visit_history_records)"
            ).fetchall()
            names = {row[1] for row in rows}
            columns = {
                row[1]: [
                    info[2]
                    for info in connection.execute(
                        f"PRAGMA index_info('{row[1]}')"
                    ).fetchall()
                ]
                for row in rows
            }
        finally:
            connection.close()

        self.assertIn("visit_history_records_client_key", names)
        self.assertEqual(
            columns["visit_history_records_client_key"][:2],
            ["client_key", "starts_date"],
        )

    def test_client_key_index_is_used_by_client_list(self) -> None:
        store = self.load({"78021": [[record(1, "2026-01-10")]]})

        connection = sqlite3.connect(self.path)
        try:
            plan = " ".join(
                str(row[3])
                for row in connection.execute(
                    "EXPLAIN QUERY PLAN"
                    " SELECT client_key, COUNT(*) FROM visit_history_records"
                    " WHERE starts_date BETWEEN ? AND ? AND attendance = ?"
                    " AND is_technical = 0 AND client_key IS NOT NULL"
                    " AND client_key <> '' AND client_key LIKE ?"
                    " GROUP BY client_key",
                    ("2025-01-01", "2026-12-31", 1, "%"),
                ).fetchall()
            )
        finally:
            connection.close()

        self.assertIn("client_key", plan)
        self.assertNotIn("SCAN visit_history_records\n", plan)
        self.assertGreater(store.data_version(), 0)

    def test_repeated_initialize_keeps_single_index(self) -> None:
        store = VisitHistoryStore(self.path)
        store.initialize()
        store.initialize()

        connection = sqlite3.connect(self.path)
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index'"
                " AND name = 'visit_history_records_client_key'"
            ).fetchone()[0]
        finally:
            connection.close()

        self.assertEqual(count, 1)

    def test_migration_from_old_schema_creates_index(self) -> None:
        connection = sqlite3.connect(self.path)
        try:
            connection.execute(
                "CREATE TABLE visit_history_records ("
                " company_id TEXT NOT NULL, record_id TEXT NOT NULL,"
                " staff_id TEXT, staff_name TEXT NOT NULL,"
                " starts_at TEXT NOT NULL, starts_date TEXT NOT NULL,"
                " attendance INTEGER, status TEXT NOT NULL,"
                " services TEXT NOT NULL, is_technical INTEGER NOT NULL DEFAULT 0,"
                " updated_at TEXT NOT NULL, PRIMARY KEY (company_id, record_id))"
            )
            connection.execute(
                "CREATE TABLE visit_history_coverage ("
                " company_id TEXT NOT NULL, start_date TEXT NOT NULL,"
                " end_date TEXT NOT NULL, status TEXT NOT NULL,"
                " fetched_count INTEGER NOT NULL DEFAULT 0,"
                " stored_count INTEGER NOT NULL DEFAULT 0,"
                " technical_excluded INTEGER NOT NULL DEFAULT 0,"
                " error TEXT, updated_at TEXT NOT NULL,"
                " PRIMARY KEY (company_id, start_date, end_date))"
            )
            connection.commit()
        finally:
            connection.close()

        VisitHistoryStore(self.path).initialize()

        connection = sqlite3.connect(self.path)
        try:
            names = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }
        finally:
            connection.close()

        self.assertIn("visit_history_records_client_key", names)


class PeriodicityPageTests(PagingTestBase):
    def test_page_periodicity_reads_only_page_clients(self) -> None:
        records = [
            record(
                2000 + index,
                "2026-01-10",
                phone=f"7916{index:07d}",
                client_id=700 + index,
            )
            for index in range(20)
        ]
        store = self.load({"78021": [records]})

        clients, page, visits = load_client_periodicity_page(
            store,
            START,
            END,
            limit=5,
            offset=0,
            now=datetime(2026, 11, 5, 12, 0),
        )

        self.assertEqual(len(clients), 5)
        self.assertEqual(page.total, 20)
        self.assertEqual(set(visits), {group.client_key for group in page.clients})
        self.assertEqual(
            [item.client_key for item in clients],
            [group.client_key for group in page.clients],
        )

    def test_page_periodicity_respects_search(self) -> None:
        store = self.load(
            {
                "78021": [
                    [
                        record(1, "2026-01-10", phone="79163114859"),
                        record(2, "2026-01-11", phone="79001112233", client_id=7),
                    ]
                ]
            }
        )

        clients, page, _ = load_client_periodicity_page(
            store, START, END, search="0011", now=datetime(2026, 11, 5, 12, 0)
        )

        self.assertEqual([item.client_key for item in clients], ["79001112233"])
        self.assertEqual(page.total, 1)

    def test_page_periodicity_empty_search_result(self) -> None:
        store = self.load({"78021": [[record(1, "2026-01-10")]]})

        clients, page, visits = load_client_periodicity_page(
            store, START, END, search="9999999", now=datetime(2026, 11, 5, 12, 0)
        )

        self.assertEqual(clients, [])
        self.assertEqual(page.total, 0)
        self.assertEqual(visits, {})

    def test_page_periodicity_honours_branch_filter(self) -> None:
        store = self.load(
            {
                "78021": [[record(1, "2026-01-10", phone="79163114859")]],
                "99817": [[record(2, "2026-02-10", phone="79001112233")]],
            }
        )

        clients, page, _ = load_client_periodicity_page(
            store,
            START,
            END,
            branch="99817",
            now=datetime(2026, 11, 5, 12, 0),
        )

        self.assertEqual([item.client_key for item in clients], ["79001112233"])
        self.assertEqual(page.total, 1)


class NoNetworkTests(PagingTestBase):
    def test_reads_do_not_require_yclients_credentials(self) -> None:
        store = self.load({"78021": [[record(1, "2026-01-10")]]})
        from unittest.mock import patch

        with patch(
            "export_yclients.load_config",
            side_effect=AssertionError("сетевой доступ не нужен"),
        ), patch(
            "export_yclients.build_session",
            side_effect=AssertionError("сетевой доступ не нужен"),
        ):
            page = store.client_list(ALL_COMPANIES, START, END, today=TODAY)
            summary = store.summary(ALL_COMPANIES, START, END)
            clients, _, _ = load_client_periodicity_page(
                store, START, END, now=datetime(2026, 11, 5, 12, 0)
            )

        self.assertEqual(page.total, 1)
        self.assertEqual(summary.visit_count, 1)
        self.assertEqual(len(clients), 1)

    def test_closed_store_reports_error(self) -> None:
        directory = Path(self._temporary_directory.name) / "not-a-file"
        directory.mkdir()

        with self.assertRaises(VisitHistoryError):
            VisitHistoryStore(directory).client_list(ALL_COMPANIES, START, END)


def _normalized(record_id: int, day: str) -> dict:
    from dashboard.visit_history import normalize_visit_record

    normalized = normalize_visit_record(
        record(record_id, day),
        "78021",
        company_title="Салон на Ленина",
    )
    assert normalized is not None
    return normalized


if __name__ == "__main__":
    unittest.main()
