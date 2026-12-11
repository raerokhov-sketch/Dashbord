from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dashboard.service_categories import (
    GROUP_COSMETOLOGY,
    GROUP_HAIR,
    GROUP_NAILS,
)
from dashboard.visit_history_read import (
    DEFAULT_LIMIT,
    VisitHistoryReadError,
    count_direction_visits,
    last_direction_visit_date,
    visit_direction_history,
)

COMPANY = "78021"
OTHER_COMPANY = "78022"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)

SCHEMA = """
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
)
"""


def services(*pairs: tuple[str, str]) -> str:
    import json

    return json.dumps(
        [{"service_id": service_id, "name": name} for service_id, name in pairs]
    )


def insert(
    connection: sqlite3.Connection,
    *,
    company_id: str = COMPANY,
    record_id: str = "1",
    client_key: str = "79160000001",
    day: date = DAY,
    attendance: int = 1,
    staff_id: str = "11",
    payload: str | None = None,
    is_technical: int = 0,
) -> None:
    connection.execute(
        "INSERT INTO visit_history_records (company_id, record_id, client_key, "
        "staff_id, staff_name, starts_at, starts_date, attendance, status, "
        "services, is_technical, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            company_id,
            record_id,
            client_key,
            staff_id,
            "Анна",
            f"{day.isoformat()}T10:00:00+03:00",
            day.isoformat(),
            attendance,
            "Состоялся",
            payload
            if payload is not None
            else services(("501", "Стрижка женская")),
            is_technical,
            "2026-11-01T00:00:00+00:00",
        ),
    )


class ReadOnlyHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.path = Path(self._dir.name) / "history.sqlite3"
        self.connection = sqlite3.connect(self.path)
        self.connection.executescript(SCHEMA)
        self.connection.commit()

    def tearDown(self) -> None:
        self.connection.close()
        self._dir.cleanup()

    def test_visit_in_direction_is_found(self) -> None:
        insert(self.connection, payload=services(("501", "Стрижка")))
        insert(
            self.connection,
            record_id="2",
            day=DAY - timedelta(days=30),
            payload=services(("601", "Маникюр")),
        )
        self.connection.commit()

        hair = visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_HAIR
        )
        nails = visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_NAILS
        )

        self.assertEqual([item.record_id for item in hair], ["1"])
        self.assertEqual([item.record_id for item in nails], ["2"])

    def test_attendance_other_than_one_is_ignored(self) -> None:
        insert(self.connection, attendance=0)
        insert(self.connection, record_id="2", attendance=-1)
        self.connection.commit()

        visits = visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_HAIR
        )

        self.assertEqual(visits, ())

    def test_technical_master_is_excluded(self) -> None:
        insert(self.connection, is_technical=1)
        self.connection.commit()

        visits = visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_HAIR
        )

        self.assertEqual(visits, ())

    def test_since_and_until_boundaries(self) -> None:
        insert(self.connection, record_id="1", day=DAY - timedelta(days=60))
        insert(self.connection, record_id="2", day=DAY - timedelta(days=30))
        insert(self.connection, record_id="3", day=DAY)
        self.connection.commit()

        visits = visit_direction_history(
            self.path,
            client_key="79160000001",
            direction=GROUP_HAIR,
            since=DAY - timedelta(days=40),
            until=DAY - timedelta(days=10),
        )

        self.assertEqual([item.record_id for item in visits], ["2"])

    def test_company_filter(self) -> None:
        insert(self.connection, record_id="1", company_id=COMPANY)
        insert(self.connection, record_id="2", company_id=OTHER_COMPANY)
        self.connection.commit()

        all_visits = visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_HAIR
        )
        one_branch = visit_direction_history(
            self.path,
            client_key="79160000001",
            direction=GROUP_HAIR,
            company_id=COMPANY,
        )

        self.assertEqual(len(all_visits), 2)
        self.assertEqual(len(one_branch), 1)
        self.assertEqual(one_branch[0].company_id, COMPANY)

    def test_count_and_last_date(self) -> None:
        insert(self.connection, record_id="1", day=DAY - timedelta(days=60))
        insert(self.connection, record_id="2", day=DAY - timedelta(days=5))
        self.connection.commit()

        self.assertEqual(
            count_direction_visits(
                self.path, client_key="79160000001", direction=GROUP_HAIR
            ),
            2,
        )
        self.assertEqual(
            last_direction_visit_date(
                self.path, client_key="79160000001", direction=GROUP_HAIR
            ),
            DAY - timedelta(days=5),
        )

    def test_broken_services_json_does_not_crash(self) -> None:
        insert(self.connection, payload="{not json")
        self.connection.commit()

        visits = visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_HAIR
        )

        self.assertEqual(visits, ())

    def test_unknown_client_returns_empty(self) -> None:
        insert(self.connection)
        self.connection.commit()

        self.assertEqual(
            visit_direction_history(
                self.path, client_key="79999999999", direction=GROUP_HAIR
            ),
            (),
        )

    def test_missing_database_raises_clear_error(self) -> None:
        missing = Path(self._dir.name) / "nope.sqlite3"
        with self.assertRaises(VisitHistoryReadError):
            visit_direction_history(
                missing, client_key="79160000001", direction=GROUP_HAIR
            )

    def test_connection_is_read_only(self) -> None:
        from dashboard.visit_history_read import _connect_read_only

        connection = _connect_read_only(self.path)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute(
                    "INSERT INTO visit_history_records (company_id, record_id, "
                    "staff_name, starts_at, starts_date, status, services, "
                    "updated_at) VALUES ('x','y','z','t','d','s','{}','u')"
                )
        finally:
            connection.close()

    def test_schema_is_not_changed(self) -> None:
        insert(self.connection)
        self.connection.commit()
        before = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='visit_history_records'"
        ).fetchone()[0]

        visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_HAIR
        )

        after = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='visit_history_records'"
        ).fetchone()[0]
        self.assertEqual(before, after)

    def test_default_limit_is_used(self) -> None:
        for index in range(5):
            insert(
                self.connection,
                record_id=str(index + 1),
                day=DAY - timedelta(days=index * 10),
            )
        self.connection.commit()

        visits = visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_HAIR, limit=3
        )

        self.assertEqual(len(visits), 3)
        self.assertLessEqual(len(visits), DEFAULT_LIMIT)

    def test_direction_from_catalog_is_respected(self) -> None:
        # Услуга без названия, но каталог знает её направление.
        insert(self.connection, payload=services(("777", "")))
        self.connection.commit()

        nails = visit_direction_history(
            self.path,
            client_key="79160000001",
            direction=GROUP_NAILS,
            catalog={"777": GROUP_NAILS},
        )

        self.assertEqual(len(nails), 1)
        self.assertEqual(nails[0].service_ids, ("777",))

    def test_cosmetology_direction(self) -> None:
        insert(self.connection, payload=services(("801", "Чистка лица")))
        self.connection.commit()

        visits = visit_direction_history(
            self.path, client_key="79160000001", direction=GROUP_COSMETOLOGY
        )

        self.assertEqual(len(visits), 1)


if __name__ == "__main__":
    unittest.main()
