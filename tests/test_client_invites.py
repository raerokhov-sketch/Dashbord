from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from dashboard.client_invites import (
    DEFAULT_INVITE_SETTINGS,
    build_invitation_candidates,
    load_client_invites,
    record_contact_event,
    save_invitation_results,
    save_invite_settings,
)


ZONE = "Europe/Moscow"
NOW = datetime(2026, 5, 31, 12, 0, tzinfo=timezone.utc)
SETTINGS = dict(DEFAULT_INVITE_SETTINGS)
COVERAGE = {
    "101": {
        "complete": True,
        "start_date": "2025-01-01",
        "end_date": "2026-06-30",
        "timezone": ZONE,
    }
}


def _records(
    visit_dates: list[str],
    *,
    future_booking: tuple[str, int] | None = None,
) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for index, visit_date in enumerate(visit_dates, start=1):
        records.append(
            {
                "company_id": "101",
                "record_id": str(index),
                "client_id": "500",
                "client_name": "Клиент",
                "starts_at": f"{visit_date}T10:00:00",
                "attendance": 1,
                "deleted": False,
                "status": "",
                "services": [
                    {"service_group": "Стрижки"},
                    {"service_group": "Стрижки"},
                ],
            }
        )
    if future_booking is not None:
        booking_date, attendance = future_booking
        records.append(
            {
                "company_id": "101",
                "record_id": "future",
                "client_id": "500",
                "client_name": "Клиент",
                "starts_at": f"{booking_date}T10:00:00",
                "attendance": attendance,
                "deleted": False,
                "status": "",
                "services": [{"service_group": "Ногтевой сервис"}],
            }
        )
    return records


def _candidates(
    records: list[dict[str, object]],
    *,
    coverage: dict[str, dict[str, object]] | None = None,
    settings: dict[str, int] | None = None,
    contact_history: list[dict[str, object]] | None = None,
    now: datetime = NOW,
) -> list[dict[str, object]]:
    return build_invitation_candidates(
        records,
        coverage or COVERAGE,
        {"101": ZONE},
        settings or SETTINGS,
        contact_history or [],
        now=now,
    )


class ClientInvitesTests(unittest.TestCase):
    def test_median_interval_and_lead_window_select_candidate(self) -> None:
        candidates = _candidates(_records(["2026-03-01", "2026-04-01", "2026-05-01"]))

        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["status"], "due")
        self.assertEqual(candidate["interval_days"], 30.5)
        self.assertEqual(candidate["expected_date"], "2026-05-31")
        self.assertEqual(candidate["candidate_from"], "2026-05-26")
        self.assertEqual(candidate["timezone"], ZONE)
        self.assertEqual(candidate["visit_count"], 3)

    def test_overdue_candidates_are_separate(self) -> None:
        candidates = _candidates(
            _records(["2026-01-01", "2026-02-01", "2026-03-01"]),
        )

        self.assertEqual(candidates[0]["status"], "overdue")
        self.assertEqual(candidates[0]["timing_status"], "overdue")
        self.assertEqual(candidates[0]["expected_date"], "2026-03-30")

    def test_overdue_timing_is_preserved_when_active_booking_excludes_invite(self) -> None:
        records = _records(
            ["2026-01-01", "2026-02-01", "2026-03-01"],
            future_booking=("2026-06-14", 2),
        )

        candidate = _candidates(records)[0]

        self.assertEqual(candidate["status"], "excluded_active_booking")
        self.assertEqual(candidate["timing_status"], "overdue")

    def test_fewer_than_three_visits_have_no_guessed_interval(self) -> None:
        candidates = _candidates(_records(["2026-04-01", "2026-05-01"]))

        self.assertEqual(candidates[0]["status"], "unknown")
        self.assertIsNone(candidates[0]["interval_days"])
        self.assertIsNone(candidates[0]["expected_date"])

    def test_active_booking_today_or_within_fourteen_days_excludes_any_group(self) -> None:
        records = _records(
            ["2026-03-01", "2026-04-01", "2026-05-01"],
            future_booking=("2026-06-14", 2),
        )
        candidates = _candidates(records)

        self.assertEqual(candidates[0]["status"], "excluded_active_booking")

    def test_active_booking_after_window_does_not_exclude(self) -> None:
        records = _records(
            ["2026-03-01", "2026-04-01", "2026-05-01"],
            future_booking=("2026-06-15", 0),
        )
        candidates = _candidates(records)

        self.assertEqual(candidates[0]["status"], "due")

    def test_pending_booking_occupies_client_but_is_not_a_visit(self) -> None:
        # «Ожидание» не подтверждено, но клиент занят: приглашение исключается,
        # а число визитов от будущей записи не растёт.
        records = _records(
            ["2026-03-01", "2026-04-01", "2026-05-01"],
            future_booking=("2026-06-14", 0),
        )

        candidate = _candidates(records)[0]

        self.assertEqual(candidate["status"], "excluded_active_booking")
        self.assertEqual(candidate["visit_count"], 3)

    def test_confirmed_booking_occupies_client_the_same_way(self) -> None:
        records = _records(
            ["2026-03-01", "2026-04-01", "2026-05-01"],
            future_booking=("2026-06-14", 2),
        )

        candidate = _candidates(records)[0]

        self.assertEqual(candidate["status"], "excluded_active_booking")
        self.assertEqual(candidate["visit_count"], 3)

    def test_timezone_local_date_controls_active_booking_window(self) -> None:
        records = _records(
            ["2026-03-01", "2026-04-01", "2026-05-01"],
            future_booking=("2026-06-14", 0),
        )
        # 2026-05-31 12:00 UTC is 15:00 in Moscow; the 14-day window ends June 14.
        candidates = _candidates(records)
        self.assertEqual(candidates[0]["status"], "excluded_active_booking")

    def test_incomplete_history_is_unknown(self) -> None:
        candidates = _candidates(
            _records(["2026-03-01", "2026-04-01", "2026-05-01"]),
            coverage={"101": {"complete": False}},
        )
        self.assertEqual(candidates[0]["status"], "unknown")
        self.assertEqual(candidates[0]["reason"], "полнота истории не подтверждена")

    def test_contact_ban_and_refusal_suppress_invitation(self) -> None:
        for event_type in ("contact_prohibited", "refused"):
            candidates = _candidates(
                _records(["2026-03-01", "2026-04-01", "2026-05-01"]),
                contact_history=[
                    {
                        "company_id": "101",
                        "client_id": "500",
                        "event_type": event_type,
                        "created_at": "2026-05-31T12:00:00+00:00",
                    }
                ],
            )
            self.assertEqual(candidates[0]["status"], "excluded_contact")

    def test_recent_invitation_and_unfinished_task_suppress_invitation(self) -> None:
        records = _records(["2026-03-01", "2026-04-01", "2026-05-01"])
        recent_contact = [
            {
                "company_id": "101",
                "client_id": "500",
                "service_group": "Стрижки",
                "event_type": "invitation",
                "created_at": "2026-05-20T12:00:00+00:00",
            }
        ]
        pending_task = [
            {
                "company_id": "101",
                "client_id": "500",
                "service_group": "Стрижки",
                "event_type": "task_started",
                "created_at": "2026-05-20T12:00:00+00:00",
            }
        ]

        self.assertEqual(
            _candidates(records, contact_history=recent_contact)[0]["status"],
            "excluded_recent_contact",
        )
        self.assertEqual(
            _candidates(records, contact_history=pending_task)[0]["status"],
            "excluded_pending_task",
        )

    def test_old_invitation_and_completed_task_do_not_suppress(self) -> None:
        events = [
            {
                "company_id": "101",
                "client_id": "500",
                "service_group": "Стрижки",
                "event_type": "invitation",
                "created_at": "2026-04-01T12:00:00+00:00",
            },
            {
                "company_id": "101",
                "client_id": "500",
                "service_group": "Стрижки",
                "event_type": "task_started",
                "created_at": "2026-05-20T12:00:00+00:00",
            },
            {
                "company_id": "101",
                "client_id": "500",
                "service_group": "Стрижки",
                "event_type": "task_completed",
                "created_at": "2026-05-21T12:00:00+00:00",
            },
        ]

        self.assertEqual(
            _candidates(
                _records(["2026-03-01", "2026-04-01", "2026-05-01"]),
                contact_history=events,
            )[0]["status"],
            "due",
        )

    def test_contact_history_survives_recalculation_and_settings_are_persistent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "invites.json"
            record_contact_event(
                path,
                company_id="101",
                client_id="500",
                event_type="invitation",
                service_group="Стрижки",
                outcome="Связались",
                now=NOW,
            )
            saved = load_client_invites(path)
            configured = save_invite_settings(
                path,
                lead_days=7,
                exclude_active_booking_days=21,
                repeat_contact_days=45,
            )
            result = _candidates(
                _records(["2026-03-01", "2026-04-01", "2026-05-01"]),
                contact_history=configured["contact_history"],
            )
            saved_results = save_invitation_results(path, result)
            reloaded = load_client_invites(path)

        self.assertEqual(len(saved["contact_history"]), 1)
        self.assertEqual(len(saved_results["contact_history"]), 1)
        self.assertEqual(len(reloaded["contact_history"]), 1)
        self.assertEqual(reloaded["settings"]["lead_days"], 7)
        self.assertEqual(reloaded["settings"]["exclude_active_booking_days"], 21)
        self.assertEqual(reloaded["settings"]["repeat_contact_days"], 45)
        self.assertEqual(len(reloaded["results"]), 1)

    def test_missing_timezone_does_not_guess_local_date(self) -> None:
        candidates = build_invitation_candidates(
            _records(["2026-03-01", "2026-04-01", "2026-05-01"]),
            COVERAGE,
            {},
            SETTINGS,
            [],
            now=NOW,
        )
        self.assertEqual(candidates[0]["status"], "unknown_timezone")
        self.assertIsNone(candidates[0]["expected_date"])


if __name__ == "__main__":
    unittest.main()
