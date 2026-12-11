from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from dashboard.analytics import ServiceSlot
from dashboard.client_gap_offers import (
    build_client_gap_tasks,
    load_client_gap_offers,
    remove_confirmed_need,
    save_confirmed_need,
)


NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
ZONE = "Europe/Moscow"
COMPANY = "101"
CLIENT = "500"
GROUP = "Стрижки"


def _record(
    *,
    service_id: str = "10",
    attendance: int = 1,
    starts_at: str = "2026-09-01T10:00:00+03:00",
) -> dict[str, object]:
    return {
        "company_id": COMPANY,
        "record_id": f"record-{service_id}-{attendance}-{starts_at}",
        "client_id": CLIENT,
        "client_name": "Клиент",
        "starts_at": starts_at,
        "attendance": attendance,
        "deleted": False,
        "status": "",
        "services": [{"service_id": service_id, "service_group": GROUP}],
    }


def _slot(
    *,
    service_id: str = "10",
    staff_id: str = "20",
    start_hour: int = 10,
    start_allowed: bool | None = True,
    available: bool | None = True,
    resources_ok: bool | None = True,
    duration: float | None = 60,
) -> ServiceSlot:
    return ServiceSlot(
        company_id=COMPANY,
        staff_id=staff_id,
        staff_name=f"Мастер {staff_id}",
        service_id=service_id,
        service_name=f"Услуга {service_id}",
        starts_at=datetime(2026, 10, 30, start_hour, tzinfo=timezone.utc),
        duration_minutes=duration,
        price=1000,
        service_ids=(service_id,),
        start_is_allowed=start_allowed,
        service_available=available,
        buffer_before_minutes=0,
        buffer_after_minutes=0,
        resource_constraints_satisfied=resources_ok,
    )


def _inputs(**overrides: object) -> dict[str, object]:
    inputs: dict[str, object] = {
        "records": [_record()],
        "invitation_candidates": [
            {
                "company_id": COMPANY,
                "client_id": CLIENT,
                "client_name": "Клиент",
                "service_group": GROUP,
                "status": "overdue",
                "timing_status": "overdue",
                "expected_date": "2026-10-20",
                "reason": "срок рассчитан по истории",
            }
        ],
        "master_preferences": [
            {
                "company_id": COMPANY,
                "client_id": CLIENT,
                "service_group": GROUP,
                "status": "bound",
                "candidate_master_ids": ["20"],
                "reason": "последние три визита у мастера",
            }
        ],
        "service_rules": {
            "10": {"service_group": GROUP, "allow_gap_offer": True},
        },
        "services_by_staff": {
            "20": [{"service_id": "10", "duration_minutes": 60}],
        },
        "free_intervals": {
            "20": [
                (
                    datetime(2026, 10, 30, 9, tzinfo=timezone.utc),
                    datetime(2026, 10, 30, 12, tzinfo=timezone.utc),
                )
            ]
        },
        "service_slots": [_slot()],
        "coverage_by_company": {
            COMPANY: {"complete": True, "end_date": "2026-10-31"}
        },
        "timezone_by_company": {COMPANY: ZONE},
        "now": NOW,
        "history_updated_at": "2026-10-29T10:00:00+00:00",
        "schedule_updated_at": "2026-10-29T11:55:00+00:00",
    }
    inputs.update(overrides)
    return inputs


class ClientGapOffersTests(unittest.TestCase):
    def test_builds_task_for_matching_service_in_confirmed_slot(self) -> None:
        tasks = build_client_gap_tasks(**_inputs())

        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["client_id"], CLIENT)
        self.assertEqual(len(tasks[0]["options"]), 1)
        option = tasks[0]["options"][0]
        self.assertEqual(option["service_id"], "10")
        self.assertEqual(option["master_id"], "20")
        self.assertEqual(option["duration_minutes"], 60)
        self.assertEqual(option["why_invite"], "срок рассчитан по истории")
        self.assertEqual(option["master_basis"], "последние три визита у мастера")

    def test_short_complete_service_is_allowed_without_minimum_duration(self) -> None:
        inputs = _inputs(
            services_by_staff={
                "20": [{"service_id": "10", "duration_minutes": 15}]
            },
            service_slots=[_slot(duration=15)],
        )

        option = build_client_gap_tasks(**inputs)[0]["options"][0]

        self.assertEqual(option["duration_minutes"], 15)

    def test_group_history_does_not_authorize_an_unvisited_group_service(self) -> None:
        inputs = _inputs(
            service_rules={
                "11": {"service_group": GROUP, "allow_gap_offer": True}
            },
            services_by_staff={
                "20": [{"service_id": "11", "duration_minutes": 60}]
            },
            service_slots=[_slot(service_id="11")],
        )

        self.assertEqual(build_client_gap_tasks(**inputs), [])

    def test_manicure_only_history_does_not_create_haircut_offer(self) -> None:
        manicure = _record()
        manicure["services"] = [
            {"service_id": "30", "service_group": "Ногтевой сервис"}
        ]

        self.assertEqual(
            build_client_gap_tasks(**_inputs(records=[manicure])),
            [],
        )

    def test_explicit_confirmed_need_allows_another_service_in_same_group(self) -> None:
        inputs = _inputs(
            service_rules={
                "11": {"service_group": GROUP, "allow_gap_offer": True}
            },
            services_by_staff={
                "20": [{"service_id": "11", "duration_minutes": 60}]
            },
            service_slots=[_slot(service_id="11")],
            confirmed_needs=[
                {"company_id": COMPANY, "client_id": CLIENT, "service_id": "11"}
            ],
        )

        self.assertEqual(
            build_client_gap_tasks(**inputs)[0]["options"][0]["service_id"],
            "11",
        )

    def test_affinity_does_not_allow_another_master(self) -> None:
        inputs = _inputs(service_slots=[_slot(staff_id="21")])
        inputs["services_by_staff"] = {
            "21": [{"service_id": "10", "duration_minutes": 60}]
        }

        self.assertEqual(build_client_gap_tasks(**inputs), [])

    def test_unknown_preference_does_not_allow_any_master(self) -> None:
        inputs = _inputs(
            master_preferences=[
                {
                    "company_id": COMPANY,
                    "client_id": CLIENT,
                    "service_group": GROUP,
                    "status": "unknown",
                    "candidate_master_ids": [],
                }
            ]
        )

        self.assertEqual(build_client_gap_tasks(**inputs), [])

    def test_explicit_any_master_preference_is_honored(self) -> None:
        inputs = _inputs(
            master_preferences=[
                {
                    "company_id": COMPANY,
                    "client_id": CLIENT,
                    "service_group": GROUP,
                    "status": "any_master",
                    "candidate_master_ids": [],
                }
            ],
            service_slots=[_slot(staff_id="21")],
            services_by_staff={
                "21": [{"service_id": "10", "duration_minutes": 60}]
            },
            free_intervals={
                "21": [
                    (
                        datetime(2026, 10, 30, 9, tzinfo=timezone.utc),
                        datetime(2026, 10, 30, 12, tzinfo=timezone.utc),
                    )
                ]
            },
        )

        self.assertEqual(len(build_client_gap_tasks(**inputs)), 1)

    def test_active_future_booking_blocks_client(self) -> None:
        inputs = _inputs(
            records=[
                _record(),
                _record(
                    service_id="10",
                    attendance=2,
                    starts_at="2026-10-31T10:00:00+03:00",
                ),
            ]
        )

        self.assertEqual(build_client_gap_tasks(**inputs), [])

    def test_unknown_slot_confirmation_and_duration_overrun_are_rejected(self) -> None:
        for slot in (
            _slot(start_allowed=None),
            _slot(available=None),
            _slot(resources_ok=None),
            _slot(duration=200),
        ):
            with self.subTest(slot=slot):
                self.assertEqual(
                    build_client_gap_tasks(**_inputs(service_slots=[slot])),
                    [],
                )

    def test_unconfirmed_or_move_dependent_window_is_not_free(self) -> None:
        self.assertEqual(
            build_client_gap_tasks(**_inputs(free_intervals=None)),
            [],
        )

    def test_no_matching_clients_does_not_relax_service_or_timing_filters(self) -> None:
        inputs = _inputs(
            invitation_candidates=[
                {
                    "company_id": COMPANY,
                    "client_id": CLIENT,
                    "client_name": "Клиент",
                    "service_group": GROUP,
                    "status": "not_due",
                    "timing_status": "upcoming",
                    "reason": "срок ещё не подошёл",
                }
            ]
        )

        self.assertEqual(build_client_gap_tasks(**inputs), [])

    def test_incomplete_forward_history_does_not_prove_no_future_booking(self) -> None:
        inputs = _inputs(
            coverage_by_company={
                COMPANY: {"complete": True, "end_date": "2026-10-29"}
            }
        )

        self.assertEqual(build_client_gap_tasks(**inputs), [])

    def test_one_task_has_at_most_three_alternative_options(self) -> None:
        inputs = _inputs(
            service_slots=[
                _slot(start_hour=9),
                _slot(start_hour=10),
                _slot(start_hour=11),
                _slot(start_hour=12),
            ]
        )

        tasks = build_client_gap_tasks(**inputs)

        self.assertEqual(len(tasks), 1)
        self.assertEqual(len(tasks[0]["options"]), 3)

    def test_needs_are_saved_and_can_be_removed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "offers.json"
            save_confirmed_need(
                path,
                company_id=COMPANY,
                client_id=CLIENT,
                service_id="11",
                note="Подтверждено клиентом",
                now=NOW,
            )
            self.assertEqual(
                load_client_gap_offers(path)["confirmed_needs"][0]["service_id"],
                "11",
            )
            remove_confirmed_need(
                path,
                company_id=COMPANY,
                client_id=CLIENT,
                service_id="11",
            )
            self.assertEqual(load_client_gap_offers(path)["confirmed_needs"], [])


if __name__ == "__main__":
    unittest.main()
