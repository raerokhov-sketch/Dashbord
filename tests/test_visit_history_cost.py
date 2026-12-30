"""Момент создания записи и суммы в локальной истории визитов.

Проверяется аддитивная миграция старой базы, запись новых полей при загрузке,
дозаполнение уже сохранённых строк и read-only чтение за период.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dashboard.records_check import _record_amount
from dashboard.visit_history import (
    VisitHistoryStore,
    normalize_visit_record,
    sync_visit_history,
)
from dashboard.visit_history_read import VisitHistoryReadError, records_between

COMPANY = "78021"
OTHER_COMPANY = "78022"
START = date(2026, 5, 1)
END = date(2026, 5, 31)
CREATED = "2026-04-20T12:30:00+0300"
CREATED_ISO = "2026-04-20T12:30:00+03:00"

# Схема первой версии: без `created_at`, `created_user_id`, `cost`,
# `cost_to_pay`, `deleted`. Именно такую базу нужно уметь домигрировать.
LEGACY_SCHEMA = """
CREATE TABLE visit_history_records (
    company_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    company_title TEXT NOT NULL DEFAULT '',
    client_id TEXT,
    client_key TEXT,
    client_name TEXT NOT NULL DEFAULT '',
    staff_id TEXT,
    staff_name TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    starts_date TEXT NOT NULL,
    attendance INTEGER,
    status TEXT NOT NULL,
    services TEXT NOT NULL,
    is_technical INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (company_id, record_id)
);
CREATE TABLE visit_history_coverage (
    company_id TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL,
    company_title TEXT NOT NULL DEFAULT '',
    fetched_count INTEGER NOT NULL DEFAULT 0,
    stored_count INTEGER NOT NULL DEFAULT 0,
    technical_excluded INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (company_id, start_date, end_date)
);
"""

NEW_COLUMNS = ("created_at", "created_user_id", "cost", "cost_to_pay", "deleted")


def record(
    record_id: int = 1,
    *,
    day: str = "2026-05-01",
    phone: str = "79163114859",
    **extra: object,
) -> dict:
    """Сырая запись журнала в том виде, в каком её отдаёт `/records`."""
    payload: dict[str, object] = {
        "id": record_id,
        "date": day,
        "time": "10:00",
        "attendance": 1,
        "staff": {"id": 11, "name": "Анна"},
        "services": [{"id": 12, "title": "Услуга"}],
        "client": {"id": 5, "phone": phone},
    }
    payload.update(extra)
    return payload


def fetcher(page: list[dict]):
    """Поддельная загрузка: всегда отдаёт заранее заданный список записей."""
    calls: list[tuple[str, date, date]] = []

    def fetch(company_id: str, start: date, end: date) -> list[dict]:
        calls.append((company_id, start, end))
        return page

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def columns(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        return {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(visit_history_records)"
            ).fetchall()
        }
    finally:
        connection.close()


def stored_row(path: Path, record_id: str = "1") -> dict:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "SELECT * FROM visit_history_records"
            " WHERE company_id = ? AND record_id = ?",
            (COMPANY, record_id),
        ).fetchone()
    finally:
        connection.close()
    return dict(row) if row is not None else {}


class LegacyDatabaseMigrationTests(unittest.TestCase):
    """Старая база без новых столбцов: данные целы, миграция идемпотентна."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "history.sqlite3"
        connection = sqlite3.connect(self.path)
        connection.executescript(LEGACY_SCHEMA)
        connection.execute(
            "INSERT INTO visit_history_records (company_id, record_id,"
            " company_title, client_id, client_key, client_name, staff_id,"
            " staff_name, starts_at, starts_date, attendance, status, services,"
            " is_technical, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                COMPANY,
                "777",
                "Салон",
                "5",
                "79163114859",
                "Клиент",
                "11",
                "Анна",
                "2026-05-01T10:00:00+03:00",
                "2026-05-01",
                1,
                "Состоялся",
                "[]",
                0,
                "2026-05-01T00:00:00+00:00",
            ),
        )
        connection.commit()
        connection.close()

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_migration_adds_columns_and_keeps_rows(self) -> None:
        VisitHistoryStore(self.path).initialize()

        found = columns(self.path)
        for name in NEW_COLUMNS:
            self.assertIn(name, found)
        row = stored_row(self.path, "777")
        self.assertEqual(row["staff_name"], "Анна")
        self.assertEqual(row["starts_date"], "2026-05-01")
        for name in NEW_COLUMNS:
            self.assertIsNone(row[name], name)

    def test_repeated_migration_does_not_break_storage(self) -> None:
        VisitHistoryStore(self.path).initialize()
        VisitHistoryStore(self.path).initialize()

        self.assertIn("cost", columns(self.path))
        self.assertEqual(
            stored_row(self.path, "777")["client_key"], "79163114859"
        )

    def test_reading_before_migration_reports_error(self) -> None:
        with self.assertRaises(VisitHistoryReadError):
            records_between(self.path, company_id=COMPANY)


class NormalizationTests(unittest.TestCase):
    """`normalize_visit_record` переносит сырые значения без пересчёта."""

    def test_created_at_and_money_are_kept(self) -> None:
        normalized = normalize_visit_record(
            record(
                create_date=CREATED,
                created_user_id=1579460,
                cost=2500,
                cost_to_pay=2250,
                deleted=False,
            ),
            COMPANY,
        )

        assert normalized is not None
        self.assertEqual(normalized["created_at"], CREATED_ISO)
        self.assertEqual(normalized["created_user_id"], 1579460)
        self.assertEqual(normalized["cost"], 2500.0)
        self.assertEqual(normalized["cost_to_pay"], 2250.0)
        self.assertEqual(normalized["deleted"], 0)

    def test_missing_fields_are_none_not_zero(self) -> None:
        normalized = normalize_visit_record(record(), COMPANY)

        assert normalized is not None
        self.assertIsNone(normalized["created_at"])
        self.assertIsNone(normalized["created_user_id"])
        self.assertIsNone(normalized["cost"])
        self.assertIsNone(normalized["cost_to_pay"])
        self.assertIsNone(normalized["deleted"])

    def test_online_record_keeps_zero_author(self) -> None:
        normalized = normalize_visit_record(
            record(created_user_id=0, create_date=CREATED), COMPANY
        )

        assert normalized is not None
        self.assertEqual(normalized["created_user_id"], 0)

    def test_deleted_flag_is_saved_as_one(self) -> None:
        normalized = normalize_visit_record(record(deleted=True), COMPANY)

        assert normalized is not None
        self.assertEqual(normalized["deleted"], 1)

    def test_unreadable_create_date_is_kept_as_text(self) -> None:
        normalized = normalize_visit_record(record(create_date="не дата"), COMPANY)

        assert normalized is not None
        self.assertEqual(normalized["created_at"], "не дата")


class RecordCostTests(unittest.TestCase):
    """Сумма записи `cost`: поле записи, иначе сумма по услугам (`services[]`).

    В живом ответе `GET /records` денег на уровне записи нет вовсе — только
    `services[]` (`cost`, `cost_to_pay`, `discount`, ...). Правило должно
    совпадать с `records_check._record_amount`, чтобы суммы сходились со
    «Сводкой».
    """

    def test_record_level_cost_wins_over_services(self) -> None:
        normalized = normalize_visit_record(
            record(
                cost=2000,
                services=[
                    {"id": 12, "title": "Услуга", "cost": 1500, "cost_to_pay": 1500}
                ],
            ),
            COMPANY,
        )

        assert normalized is not None
        self.assertEqual(normalized["cost"], 2000.0)

    def test_cost_is_sum_of_service_cost_to_pay(self) -> None:
        normalized = normalize_visit_record(
            record(
                services=[
                    {"id": 12, "title": "Стрижка", "cost": 1000, "cost_to_pay": 1000},
                    {"id": 13, "title": "Укладка", "cost": 950, "cost_to_pay": 950},
                ]
            ),
            COMPANY,
        )

        assert normalized is not None
        self.assertEqual(normalized["cost"], 1950.0)
        # Сумма к оплате на уровне записи остаётся сырым полем ответа.
        self.assertIsNone(normalized["cost_to_pay"])

    def test_discounted_service_uses_cost_to_pay(self) -> None:
        normalized = normalize_visit_record(
            record(
                services=[
                    {
                        "id": 12,
                        "title": "Окрашивание",
                        "cost": 950,
                        "cost_to_pay": 807.5,
                        "cost_per_unit": 950,
                        "manual_cost": 807.5,
                        "first_cost": 950,
                        "discount": 15,
                        "amount": 1,
                    }
                ]
            ),
            COMPANY,
        )

        assert normalized is not None
        self.assertEqual(normalized["cost"], 807.5)

    def test_service_without_cost_to_pay_uses_cost(self) -> None:
        normalized = normalize_visit_record(
            record(services=[{"id": 12, "title": "Услуга", "cost": 600}]),
            COMPANY,
        )

        assert normalized is not None
        self.assertEqual(normalized["cost"], 600.0)

    def test_no_money_anywhere_is_null_not_zero(self) -> None:
        normalized = normalize_visit_record(
            record(services=[{"id": 12, "title": "Услуга"}]), COMPANY
        )

        assert normalized is not None
        self.assertIsNone(normalized["cost"])
        self.assertIsNone(normalized["cost_to_pay"])

    def test_record_without_services_has_no_cost(self) -> None:
        normalized = normalize_visit_record(record(services=[]), COMPANY)

        assert normalized is not None
        self.assertIsNone(normalized["cost"])

    def test_cost_matches_records_check_amount(self) -> None:
        raw = record(
            services=[
                {"id": 12, "title": "Стрижка", "cost": 1000, "cost_to_pay": 1000},
                {
                    "id": 13,
                    "title": "Окрашивание",
                    "cost": 950,
                    "cost_to_pay": 807.5,
                    "discount": 15,
                    "amount": 1,
                },
            ]
        )

        normalized = normalize_visit_record(raw, COMPANY)

        assert normalized is not None
        self.assertEqual(
            normalized["cost"], _record_amount(raw, raw["services"])
        )
        self.assertEqual(normalized["cost"], 1807.5)


class StoreSyncTests(unittest.TestCase):
    """Загрузка истории сохраняет новые поля и дозаполняет старые строки."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "history.sqlite3"

    def tearDown(self) -> None:
        self._dir.cleanup()

    def sync(self, *records: dict) -> None:
        sync_visit_history(
            self.path,
            COMPANY,
            START,
            END,
            fetcher(list(records)),
            now=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
            company_title="Салон",
        )

    def test_record_with_created_at_and_cost_is_stored(self) -> None:
        self.sync(
            record(
                create_date=CREATED,
                created_user_id=1579460,
                cost=2500,
                cost_to_pay=2250,
                deleted=False,
            )
        )

        row = stored_row(self.path)
        self.assertEqual(row["created_at"], CREATED_ISO)
        self.assertEqual(row["created_user_id"], 1579460)
        self.assertEqual(row["cost"], 2500.0)
        self.assertEqual(row["cost_to_pay"], 2250.0)
        self.assertEqual(row["deleted"], 0)

    def test_record_without_fields_is_stored_as_null(self) -> None:
        self.sync(record())

        row = stored_row(self.path)
        for name in NEW_COLUMNS:
            self.assertIsNone(row[name], name)

    def test_repeated_sync_fills_existing_row(self) -> None:
        self.sync(record())
        self.assertIsNone(stored_row(self.path)["cost"])

        self.sync(record(create_date=CREATED, created_user_id=42, cost=3100))

        row = stored_row(self.path)
        self.assertEqual(row["created_at"], CREATED_ISO)
        self.assertEqual(row["created_user_id"], 42)
        self.assertEqual(row["cost"], 3100.0)

    def test_repeated_sync_keeps_known_values(self) -> None:
        self.sync(record(create_date=CREATED, cost=3100))
        self.sync(record())

        row = stored_row(self.path)
        self.assertEqual(row["created_at"], CREATED_ISO)
        self.assertEqual(row["cost"], 3100.0)

    def test_online_record_author_is_zero(self) -> None:
        self.sync(record(created_user_id=0, create_date=CREATED))

        self.assertEqual(stored_row(self.path)["created_user_id"], 0)

    def test_service_money_is_stored_as_record_cost(self) -> None:
        self.sync(
            record(
                services=[
                    {"id": 12, "title": "Стрижка", "cost": 1000, "cost_to_pay": 1000},
                    {
                        "id": 13,
                        "title": "Окрашивание",
                        "cost": 950,
                        "cost_to_pay": 807.5,
                        "discount": 15,
                        "amount": 1,
                    },
                ]
            )
        )

        row = stored_row(self.path)
        self.assertEqual(row["cost"], 1807.5)
        # Сырого поля записи в ответе нет — остаётся «нет данных».
        self.assertIsNone(row["cost_to_pay"])

    def test_services_without_money_keep_cost_null(self) -> None:
        self.sync(record(services=[{"id": 12, "title": "Услуга"}]))

        row = stored_row(self.path)
        self.assertIsNone(row["cost"])
        self.assertIsNone(row["cost_to_pay"])


class RecordsBetweenTests(unittest.TestCase):
    """Read-only чтение записей филиала за период."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "history.sqlite3"
        sync_visit_history(
            self.path,
            COMPANY,
            START,
            END,
            fetcher(
                [
                    record(
                        1,
                        day="2026-05-01",
                        create_date="2026-04-20T12:30:00+0300",
                        created_user_id=1579460,
                        cost=2500,
                        cost_to_pay=2250,
                    ),
                    record(
                        2,
                        day="2026-05-10",
                        phone="79163114777",
                        create_date="2026-05-03T09:00:00+0300",
                        created_user_id=0,
                        cost=1800,
                    ),
                    record(3, day="2026-05-20", phone="79163114666"),
                ]
            ),
            now=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
            company_title="Салон",
        )
        sync_visit_history(
            self.path,
            OTHER_COMPANY,
            START,
            END,
            fetcher([record(4, day="2026-05-01", create_date=CREATED, cost=999)]),
            now=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
        )

    def tearDown(self) -> None:
        self._dir.cleanup()

    def test_created_range_bounds_are_inclusive(self) -> None:
        rows = records_between(
            self.path,
            company_id=COMPANY,
            created_from=date(2026, 4, 20),
            created_to=date(2026, 5, 3),
        )

        self.assertEqual([item.record_id for item in rows], ["1", "2"])

    def test_record_without_created_at_is_outside_created_range(self) -> None:
        rows = records_between(
            self.path, company_id=COMPANY, created_from=date(2020, 1, 1)
        )

        self.assertEqual([item.record_id for item in rows], ["1", "2"])

    def test_no_filter_returns_all_branch_records(self) -> None:
        rows = records_between(self.path, company_id=COMPANY)

        self.assertEqual([item.record_id for item in rows], ["1", "2", "3"])

    def test_start_date_and_attendance_filters(self) -> None:
        rows = records_between(
            self.path,
            company_id=COMPANY,
            starts_from=date(2026, 5, 10),
            attendance=1,
        )

        self.assertEqual([item.record_id for item in rows], ["2", "3"])

    def test_new_fields_are_returned(self) -> None:
        rows = records_between(
            self.path,
            company_id=COMPANY,
            created_from=date(2026, 5, 3),
            created_to=date(2026, 5, 3),
        )

        self.assertEqual(len(rows), 1)
        item = rows[0]
        self.assertEqual(
            item.created_at,
            datetime(2026, 5, 3, 9, 0, tzinfo=timezone(timedelta(hours=3))),
        )
        self.assertEqual(item.created_user_id, 0)
        self.assertEqual(item.cost, 1800.0)
        self.assertIsNone(item.cost_to_pay)

    def test_missing_values_are_none(self) -> None:
        rows = records_between(
            self.path, company_id=COMPANY, starts_from=date(2026, 5, 20)
        )

        item = rows[0]
        self.assertIsNone(item.created_at)
        self.assertIsNone(item.created_user_id)
        self.assertIsNone(item.cost)
        self.assertIsNone(item.deleted)

    def test_zero_limit_returns_nothing(self) -> None:
        self.assertEqual(
            records_between(self.path, company_id=COMPANY, limit=0), ()
        )


if __name__ == "__main__":
    unittest.main()
