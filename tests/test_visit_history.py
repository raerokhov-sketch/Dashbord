from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from dashboard.visit_history import (
    STATUS_COMPLETE,
    STATUS_ERROR,
    VisitHistoryError,
    VisitHistoryStore,
    normalize_visit_record,
    sync_visit_history,
)

import export_yclients


START = date(2025, 5, 1)
END = date(2026, 11, 1)
TECHNICAL_STAFF = [{"id": 900, "name": "Предварительная запись"}]


def record(
    record_id: int,
    *,
    attendance: int = 1,
    client_id: int | None = 5,
    phone: str | None = "79163114859",
    staff_id: int = 11,
    staff_name: str = "Анна",
    day: str = "2026-05-01",
    time: str = "10:00",
    services: list[dict] | None = None,
    deleted: bool = False,
) -> dict:
    payload = {
        "id": record_id,
        "date": day,
        "time": time,
        "attendance": attendance,
        "deleted": deleted,
        "staff": {"id": staff_id, "name": staff_name},
        "services": services
        if services is not None
        else [{"id": 12, "title": "Услуга"}],
    }
    if client_id is not None:
        client: dict = {"id": client_id}
        if phone is not None:
            client["phone"] = phone
        payload["client"] = client
    return payload


class VisitHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def sync(self, records: list[dict], **kwargs):
        fetch = kwargs.pop("fetch", lambda company_id, start, end: records)
        return sync_visit_history(
            self.path,
            "78021",
            START,
            END,
            fetch,
            staff=kwargs.pop("staff", TECHNICAL_STAFF),
            **kwargs,
        )

    def test_pagination_uses_existing_loader_and_fetches_every_page(self) -> None:
        pages = [
            {"data": [{"id": 1}, {"id": 2}], "meta": {"total_count": 3}},
            {"data": [{"id": 3}], "meta": {"total_count": 3}},
        ]
        requested: list[int] = []

        def fetch_page(session: object, path: str, params: dict) -> dict:
            requested.append(int(params["page"]))
            return pages[len(requested) - 1]

        with (
            patch.object(export_yclients, "PAGE_SIZE", 2),
            patch("dashboard.yclients_data.time.sleep"),
            patch("dashboard.yclients_data.yclients.api_get", side_effect=fetch_page),
        ):
            from dashboard.yclients_data import _fetch_records_range

            records = _fetch_records_range(object(), START, END, "78021")

        self.assertEqual([item["id"] for item in records], [1, 2, 3])
        self.assertEqual(requested, [1, 2])

    def test_status_filter_counts_only_completed_visits(self) -> None:
        records = [
            record(1, attendance=1),
            record(2, attendance=0),
            record(3, attendance=2),
            record(4, attendance=-1),
            record(5, attendance=1),
        ]
        result = self.sync(records)
        summary = VisitHistoryStore(self.path).summary("78021", START, END)

        self.assertEqual(result.status, STATUS_COMPLETE)
        self.assertEqual(summary.visit_count, 2)
        self.assertEqual(summary.client_count, 1)
        statuses = {
            visit.record_id: visit.status
            for visit in VisitHistoryStore(self.path).client_visits(
                "78021", "5", START, END
            )
        }
        self.assertEqual(statuses, {"1": "Состоялся", "5": "Состоялся"})

    def test_repeated_load_does_not_create_duplicates(self) -> None:
        records = [record(1), record(2, day="2026-06-01")]
        self.sync(records)
        self.sync(records)

        summary = VisitHistoryStore(self.path).summary("78021", START, END)

        self.assertEqual(summary.visit_count, 2)
        self.assertEqual(summary.client_count, 1)

    def test_status_change_updates_the_existing_record(self) -> None:
        self.sync([record(1, attendance=1)])
        self.sync([record(1, attendance=-1)])

        summary = VisitHistoryStore(self.path).summary("78021", START, END)
        visits = VisitHistoryStore(self.path).client_visits(
            "78021", "5", START, END
        )

        self.assertEqual(summary.visit_count, 0)
        self.assertEqual(visits, [])

    def test_several_services_of_one_visit_count_as_one_visit(self) -> None:
        services = [
            {"id": 12, "title": "Стрижка", "cost_per_unit": 1000, "cost": 2000, "amount": 2},
            {"id": 13, "title": "Укладка", "amount": 1},
        ]
        self.sync([record(1, services=services)])

        store = VisitHistoryStore(self.path)
        summary = store.summary("78021", START, END)
        visits = store.client_visits("78021", "5", START, END)

        self.assertEqual(summary.visit_count, 1)
        self.assertEqual(len(visits), 1)
        self.assertEqual(
            [(item["name"], item["amount"]) for item in visits[0].services],
            [("Стрижка", 2), ("Укладка", 1)],
        )

    def test_technical_staff_is_excluded_from_analysis_but_kept_in_storage(self) -> None:
        records = [
            record(1),
            record(2, staff_id=900, staff_name="Предварительная запись"),
        ]
        result = self.sync(records)
        store = VisitHistoryStore(self.path)
        summary = store.summary("78021", START, END)

        self.assertEqual(result.technical_excluded, 1)
        self.assertEqual(summary.visit_count, 1)
        self.assertEqual(summary.technical_excluded, 1)
        self.assertEqual(
            [visit.record_id for visit in store.client_visits("78021", "5", START, END)],
            ["1"],
        )
        technical = normalize_visit_record(records[1], "78021", staff=TECHNICAL_STAFF)
        self.assertTrue(technical["is_technical"])
        self.assertEqual(technical["status"], "Состоялся")

    def test_data_persists_after_store_reopen(self) -> None:
        self.sync([record(1)])

        reopened = VisitHistoryStore(self.path)
        summary = reopened.summary("78021", START, END)

        self.assertEqual(summary.visit_count, 1)
        self.assertEqual(summary.coverage_status, STATUS_COMPLETE)
        self.assertIsNotNone(summary.updated_at)

    def test_partial_and_error_loads_do_not_mark_period_complete(self) -> None:
        self.sync([record(1)])

        with self.assertRaises(VisitHistoryError):
            self.sync([record(1), record(2), record(2, day="2026-07-01")])
        store = VisitHistoryStore(self.path)
        coverage = store.coverage("78021", START, END)
        summary = store.summary("78021", START, END)

        self.assertEqual(coverage["status"], "partial")
        self.assertFalse(summary.complete)
        self.assertEqual(summary.visit_count, 1)
        self.assertIn("повторный ID", coverage["error"])

        def failing_fetch(company_id: str, start: date, end: date) -> list[dict]:
            raise export_yclients.YClientsError("HTTP 500")

        with self.assertRaises(VisitHistoryError):
            self.sync([], fetch=failing_fetch)

        coverage = store.coverage("78021", START, END)
        summary = store.summary("78021", START, END)
        self.assertEqual(coverage["status"], STATUS_ERROR)
        self.assertFalse(summary.complete)
        self.assertEqual(summary.visit_count, 1)

    def test_record_beyond_period_is_rejected_without_data_loss(self) -> None:
        self.sync([record(1)])
        outside = record(2, day="2020-01-01")

        with self.assertRaises(VisitHistoryError):
            self.sync([record(1), outside])

        summary = VisitHistoryStore(self.path).summary("78021", START, END)
        self.assertEqual(summary.visit_count, 1)

    def test_phone_and_client_name_are_not_stored(self) -> None:
        source = record(1)
        source["client"] = {"id": 5, "name": "Клиент", "phone": "+70000000000"}
        self.sync([source])

        store = VisitHistoryStore(self.path)
        visits = store.client_visits("78021", "5", START, END)
        payload = repr(visits) + repr(store.summary("78021", START, END))

        # Сырой номер не сохраняется: хранится только нормализованный ключ.
        self.assertNotIn("+70000000000", payload)
        self.assertEqual(visits[0].client_key, "70000000000")


if __name__ == "__main__":
    unittest.main()
