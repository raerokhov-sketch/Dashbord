from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from dashboard.client_history import (
    build_client_profiles,
    build_future_bookings,
    load_client_history,
    selected_period,
    sync_client_history,
)


class ClientHistoryTests(unittest.TestCase):
    def test_selected_period_uses_calendar_months_and_configurable_future_days(self) -> None:
        self.assertEqual(
            selected_period(date(2024, 8, 31), history_months=6, future_days=15),
            (date(2024, 2, 29), date(2024, 9, 15)),
        )

    def test_profiles_count_only_attended_appointments_and_deduplicate_groups_per_visit(self) -> None:
        records = [
            {
                "company_id": "101",
                "record_id": str(index),
                "client_id": "5",
                "client_name": "Клиент",
                "starts_at": starts_at,
                "attendance": attendance,
                "services": services,
            }
            for index, starts_at, attendance, services in [
                (
                    1,
                    "2026-01-01T10:00:00",
                    1,
                    [
                        {"service_id": "10", "service_group": "Маникюр"},
                        {"service_id": "11", "service_group": "Маникюр"},
                        {"service_id": "12", "service_group": "Уход"},
                    ],
                ),
                (
                    2,
                    "2026-02-01T10:00:00",
                    1,
                    [{"service_id": "10", "service_group": "Маникюр"}],
                ),
                (
                    3,
                    "2026-03-01T10:00:00",
                    0,
                    [{"service_id": "10", "service_group": "Маникюр"}],
                ),
                (
                    4,
                    "2026-04-01T10:00:00",
                    2,
                    [{"service_id": "10", "service_group": "Маникюр"}],
                ),
                (
                    5,
                    "2026-05-01T10:00:00",
                    -1,
                    [{"service_id": "10", "service_group": "Маникюр"}],
                ),
            ]
        ]

        profiles = build_client_profiles(records, datetime(2026, 6, 1))

        self.assertEqual(len(profiles), 1)
        profile = profiles[0]
        self.assertEqual(profile["visit_count"], 2)
        self.assertEqual(
            profile["groups"],
            [
                {
                    "service_group": "Маникюр",
                    "visit_count": 2,
                    "last_visit": "2026-02-01",
                    "average_interval_days": 31.0,
                },
                {
                    "service_group": "Уход",
                    "visit_count": 1,
                    "last_visit": "2026-01-01",
                    "average_interval_days": None,
                },
            ],
        )

    def test_same_client_id_in_different_branches_is_not_merged(self) -> None:
        records = [
            {
                "company_id": company_id,
                "record_id": "1",
                "client_id": "77",
                "starts_at": "2026-01-01T10:00:00",
                "attendance": 1,
                "services": [],
            }
            for company_id in ("101", "202")
        ]

        profiles = build_client_profiles(records, datetime(2026, 2, 1))

        self.assertEqual(
            {(profile["company_id"], profile["client_id"]) for profile in profiles},
            {("101", "77"), ("202", "77")},
        )

    def test_only_active_future_appointments_are_kept_separately(self) -> None:
        records = [
            {
                "company_id": "101",
                "record_id": str(attendance),
                "client_id": "5",
                "starts_at": "2026-06-02T10:00:00",
                "attendance": attendance,
                "deleted": deleted,
                "status": status,
                "services": [],
            }
            for attendance, deleted, status in [
                (0, False, ""),
                (2, False, ""),
                (-1, False, ""),
                (1, False, ""),
                (0, True, ""),
                (0, False, "cancelled"),
            ]
        ]

        future = build_future_bookings(records, datetime(2026, 6, 1))

        self.assertEqual([item["attendance"] for item in future], [0, 2])

    def test_sync_replaces_branch_snapshot_and_updates_changed_visit_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "client_history.json"
            source = {
                "id": 8,
                "date": "2026-01-10",
                "time": "10:00",
                "attendance": 1,
                "client": {"id": 5, "name": "Клиент"},
                "services": [{"id": 12, "title": "Услуга"}],
            }

            first = sync_client_history(
                path,
                ["101"],
                date(2025, 1, 10),
                date(2026, 2, 10),
                lambda company_id, start, end: [source],
                {"12": "Маникюр"},
                now=datetime(2026, 2, 10),
            )
            source["attendance"] = 2
            source["services"] = [{"id": 13, "title": "Другая услуга"}]
            updated = sync_client_history(
                path,
                ["101"],
                date(2025, 1, 10),
                date(2026, 2, 10),
                lambda company_id, start, end: [source],
                {"13": "Уход"},
                now=datetime(2026, 2, 11),
            )
            reloaded = load_client_history(path)

        self.assertTrue(first["complete"])
        self.assertEqual(len(first["profiles"]), 1)
        self.assertEqual(updated["records"][0]["attendance"], 2)
        self.assertEqual(updated["records"][0]["services"][0]["service_group"], "Уход")
        self.assertEqual(updated["profiles"], [])
        self.assertEqual(reloaded["records"], updated["records"])
        self.assertEqual(reloaded["coverage"]["101"]["record_count"], 1)

    def test_records_without_stable_client_id_do_not_create_named_profiles(self) -> None:
        profiles = build_client_profiles(
            [
                {
                    "company_id": "101",
                    "record_id": "1",
                    "client_id": None,
                    "client_name": "Одинаковое имя",
                    "starts_at": "2026-01-01T10:00:00",
                    "attendance": 1,
                    "services": [],
                }
            ],
            datetime(2026, 2, 1),
        )

        self.assertEqual(profiles, [])


if __name__ == "__main__":
    unittest.main()
