from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dashboard.analytics import (
    count_non_overlapping_bookings,
    normalize_appointments,
    normalize_service_slots,
)
from dashboard.service_timings import (
    ServiceCatalogRefreshError,
    load_service_catalog,
    seconds_to_minutes,
)


class ServiceTimingsTests(unittest.TestCase):
    def test_same_service_has_master_specific_duration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            catalog = load_service_catalog(
                company_id=78021,
                staff_ids=[11, "12"],
                fetch_services=lambda staff_id: [
                    {
                        "id": 50.0,
                        "title": "Услуга",
                        "price_min": 1000,
                        "seance_length": 3600 if staff_id == "11" else 5400,
                    }
                ],
                cache_path=Path(temporary_directory) / "timings.json",
                max_age_hours=24,
                now=datetime(2026, 10, 18, tzinfo=timezone.utc),
            )

        first = catalog.timing_for("78021", "11", "50")
        second = catalog.timing_for(78021, 12, 50)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(first.duration_minutes, 60)
        self.assertEqual(second.duration_minutes, 90)
        self.assertEqual(first.company_id, "78021")
        self.assertEqual(first.service_id, "50")

    def test_same_service_has_independent_timings_in_two_companies(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            first_catalog = load_service_catalog(
                company_id="101",
                staff_ids=["11"],
                fetch_services=lambda staff_id: [
                    {"id": "50", "title": "Стрижка", "seance_length": 1800}
                ],
                cache_path=root / "101.json",
                max_age_hours=24,
                now=datetime(2026, 10, 18, tzinfo=timezone.utc),
            )
            second_catalog = load_service_catalog(
                company_id="202",
                staff_ids=["22"],
                fetch_services=lambda staff_id: [
                    {"id": "50", "title": "Стрижка", "seance_length": 5400}
                ],
                cache_path=root / "202.json",
                max_age_hours=24,
                now=datetime(2026, 10, 18, tzinfo=timezone.utc),
            )

        self.assertEqual(
            first_catalog.timing_for("101", "11", "50").duration_minutes,
            30,
        )
        self.assertEqual(
            second_catalog.timing_for("202", "22", "50").duration_minutes,
            90,
        )
        self.assertIsNone(first_catalog.timing_for("202", "22", "50"))

    def test_unknown_duration_stays_unknown_and_is_not_counted_as_a_booking(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            catalog = load_service_catalog(
                company_id=78021,
                staff_ids=[11],
                fetch_services=lambda staff_id: (
                    [{"id": 50, "title": "Услуга", "price_min": 1000}]
                    if staff_id == "11"
                    else []
                ),
                cache_path=Path(temporary_directory) / "timings.json",
                max_age_hours=24,
            )

        timing = catalog.timing_for(78021, 11, 50)
        self.assertIsNotNone(timing)
        self.assertIsNone(timing.duration_minutes)
        slots = normalize_service_slots(
            ["10:00"],
            slot_date=date(2026, 10, 18),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={"id": "50", "title": "Услуга", "duration_minutes": None},
            service_ids=("50",),
        )
        self.assertIsNone(slots[0].duration_minutes)
        self.assertIsNone(
            count_non_overlapping_bookings(
                {"11": [(datetime(2026, 10, 18, 9), datetime(2026, 10, 18, 17))]},
                slots,
                service_availability_complete=True,
                buffers_complete=True,
                resource_constraints_complete=True,
            )
        )

    def test_seconds_are_converted_explicitly_once(self) -> None:
        self.assertEqual(seconds_to_minutes(3600), 60)
        self.assertEqual(seconds_to_minutes(1200), 20)
        self.assertIsNone(seconds_to_minutes(None))
        self.assertIsNone(seconds_to_minutes(0))

    def test_fresh_disk_cache_avoids_catalog_reload_and_second_conversion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_path = Path(temporary_directory) / "timings.json"
            now = datetime(2026, 10, 18, tzinfo=timezone.utc)
            load_service_catalog(
                company_id=78021,
                staff_ids=[11],
                fetch_services=lambda staff_id: (
                    [
                        {
                            "id": 50,
                            "title": "Услуга",
                            "price_min": 1000,
                            "seance_length": 1200,
                        }
                    ]
                    if staff_id == "11"
                    else []
                ),
                cache_path=cache_path,
                max_age_hours=24,
                now=now,
            )
            def unexpected_fetch(staff_id: str) -> list[dict[str, Any]]:
                self.fail(f"fresh cache must avoid API reload for staff {staff_id}")

            cached = load_service_catalog(
                company_id=78021,
                staff_ids=[11],
                fetch_services=unexpected_fetch,
                cache_path=cache_path,
                max_age_hours=24,
                now=now + timedelta(hours=1),
            )

        timing = cached.timing_for(78021, 11, 50)
        self.assertIsNotNone(timing)
        self.assertEqual(timing.duration_minutes, 20)

    def test_record_duration_overrides_catalog_norm(self) -> None:
        appointments = normalize_appointments(
            [
                {
                    "id": 1,
                    "date": "2026-10-18",
                    "time": "10:00",
                    "staff_id": 11,
                    "seance_length": 4200,
                    "services": [{"id": 50, "title": "Услуга", "seance_length": 3600}],
                }
            ],
            {"11": "Мастер"},
        )
        self.assertEqual(appointments[0].duration_minutes, 70)
        self.assertEqual(appointments[0].ends_at, datetime(2026, 10, 18, 11, 10))

    def test_timezone_offset_is_preserved_in_api_timestamps(self) -> None:
        appointments = normalize_appointments(
            [
                {
                    "id": 1,
                    "datetime": "2026-10-18T10:00:00+03:00",
                    "staff_id": 11,
                    "seance_length": 1800,
                }
            ],
            {"11": "Мастер"},
        )
        self.assertEqual(appointments[0].starts_at.utcoffset(), timedelta(hours=3))
        slot = normalize_service_slots(
            ["10:00:00+03:00"],
            slot_date=date(2026, 10, 18),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={"id": "50", "duration_minutes": 30},
            service_ids=("50",),
        )[0]
        self.assertEqual(slot.starts_at.utcoffset(), timedelta(hours=3))

    def test_failed_refresh_keeps_last_catalog_and_reports_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_path = Path(temporary_directory) / "timings.json"
            updated_at = datetime(2026, 10, 18, tzinfo=timezone.utc)
            original = load_service_catalog(
                company_id=78021,
                staff_ids=[11],
                fetch_services=lambda staff_id: (
                    [
                        {
                            "id": 50,
                            "title": "Услуга",
                            "price_min": 1000,
                            "seance_length": 3600,
                        }
                    ]
                    if staff_id == "11"
                    else []
                ),
                cache_path=cache_path,
                max_age_hours=24,
                now=updated_at,
            )
            def failed_fetch(staff_id: str) -> list[dict[str, Any]]:
                raise ServiceCatalogRefreshError(f"HTTP 503 for staff {staff_id}")

            fallback = load_service_catalog(
                company_id=78021,
                staff_ids=[11],
                fetch_services=failed_fetch,
                cache_path=cache_path,
                max_age_hours=24,
                now=updated_at + timedelta(hours=25),
            )

        timing = fallback.timing_for(78021, 11, 50)
        self.assertIsNotNone(timing)
        self.assertEqual(timing.duration_minutes, 60)
        self.assertEqual(fallback.updated_at, original.updated_at)
        self.assertIsNotNone(fallback.error)
        self.assertIn("HTTP 503", fallback.error)
        self.assertFalse(fallback.is_fresh(updated_at + timedelta(hours=25)))


if __name__ == "__main__":
    unittest.main()
