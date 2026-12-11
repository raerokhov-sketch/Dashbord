from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

from dashboard.analytics import (
    calculate_free_intervals,
    count_non_overlapping_bookings,
    normalize_service_slots,
    normalize_appointments,
    recommend_useful_moves,
    reschedule_policy_from_env,
    workload_percent,
)


class SchedulingTests(unittest.TestCase):
    def test_workload_uses_confirmed_work_time_net_of_breaks_and_blocks(self) -> None:
        day = datetime(2026, 10, 18)
        percent = workload_percent(
            "11",
            {"11": [(day.replace(hour=9), day.replace(hour=17))]},
            {
                "11": [
                    (day.replace(hour=9), day.replace(hour=10)),
                    (day.replace(hour=12), day.replace(hour=14)),
                    (day.replace(hour=16), day.replace(hour=18)),
                ]
            },
            {"11": [(day.replace(hour=12), day.replace(hour=13))]},
            {"11": [(day.replace(hour=15), day.replace(hour=16))]},
            records_complete=True,
            shifts_complete=True,
            breaks_complete=True,
            blocks_complete=True,
        )
        self.assertEqual(percent, 50)

    def test_workload_is_unknown_when_any_source_is_incomplete(self) -> None:
        day = datetime(2026, 10, 18)
        percent = workload_percent(
            "11",
            {"11": [(day.replace(hour=9), day.replace(hour=17))]},
            {},
            {"11": []},
            {"11": []},
            records_complete=True,
            shifts_complete=True,
            breaks_complete=False,
            blocks_complete=True,
        )
        self.assertIsNone(percent)

    def _move_recommendations(
        self,
        *,
        move_times: list[str] | None = None,
        target_times: list[str] | None = None,
        target_duration: int = 30,
        target_rules: dict[str, dict[str, bool]] | None = None,
        additional_appointments: list[dict[str, object]] | None = None,
        move_status: str = "",
        denied: set[str] | None = None,
        max_shift_minutes: int = 30,
        min_notice_hours: int = 24,
    ) -> list[dict[str, object]]:
        day = datetime(2026, 10, 18)
        records: list[dict[str, object]] = [
            {
                "id": "move-me",
                "date": "2026-10-18",
                "time": "10:00",
                "staff_id": "11",
                "seance_length": 1800,
                "services": [{"id": "booked-service", "title": "Запись"}],
                "status": move_status,
            }
        ]
        records.extend(additional_appointments or [])
        appointments = normalize_appointments(records, {"11": "Мастер"})

        move_slots = normalize_service_slots(
            move_times or ["10:30"],
            slot_date=day.date(),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={"id": "booked-service", "duration_minutes": 30},
            service_ids=("booked-service",),
        )
        move_slots = [
            replace(
                slot,
                start_is_allowed=True,
                service_available=True,
                resource_constraints_satisfied=True,
            )
            for slot in move_slots
        ]
        target_service_id = "target-service"
        target_slots = normalize_service_slots(
            target_times or ["10:00"],
            slot_date=day.date(),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={
                "id": target_service_id,
                "title": "Целевая услуга",
                "duration_minutes": target_duration,
            },
            service_ids=(target_service_id,),
        )
        target_slots = [
            replace(
                slot,
                start_is_allowed=True,
                service_available=True,
                buffer_before_minutes=0,
                buffer_after_minutes=0,
                resource_constraints_satisfied=True,
            )
            for slot in target_slots
        ]
        shifts = {"11": [(day.replace(hour=9), day.replace(hour=12))]}
        return recommend_useful_moves(
            "78021",
            appointments,
            move_slots,
            target_slots,
            target_rules or {target_service_id: {"allow_reschedule_target": True}},
            work_intervals=shifts,
            break_intervals={"11": []},
            blocked_intervals={"11": []},
            now=datetime(2026, 10, 17, 8),
            records_complete=True,
            shifts_complete=True,
            breaks_complete=True,
            blocks_complete=True,
            move_start_availability_complete=True,
            target_availability_complete=True,
            buffers_complete=True,
            resource_constraints_complete=True,
            denied_record_ids=denied or set(),
            max_shift_minutes=max_shift_minutes,
            min_notice_hours=min_notice_hours,
        )

    def test_free_intervals_subtract_merged_appointments_breaks_and_blocks(self) -> None:
        day = datetime(2026, 10, 18)
        shifts = {"11": [(day.replace(hour=9), day.replace(hour=17))]}
        appointments = {
            "11": [
                (day.replace(hour=10), day.replace(hour=11)),
                (day.replace(hour=10, minute=30), day.replace(hour=12)),
            ]
        }
        breaks = {"11": [(day.replace(hour=12), day.replace(hour=13))]}
        blocks = {"11": [(day.replace(hour=15), day.replace(hour=16))]}

        free = calculate_free_intervals(
            shifts,
            appointments,
            breaks,
            blocks,
            records_complete=True,
            breaks_complete=True,
            blocks_complete=True,
        )

        self.assertEqual(
            free,
            {
                "11": [
                    (day.replace(hour=9), day.replace(hour=10)),
                    (day.replace(hour=13), day.replace(hour=15)),
                    (day.replace(hour=16), day.replace(hour=17)),
                ]
            },
        )

    def test_missing_shift_or_occupancy_coverage_is_not_free_time(self) -> None:
        self.assertIsNone(
            calculate_free_intervals(
                None,
                {},
                {},
                {},
                records_complete=True,
                breaks_complete=True,
                blocks_complete=True,
            )
        )
        self.assertIsNone(
            calculate_free_intervals(
                {"11": [(datetime(2026, 10, 18, 9), datetime(2026, 10, 18, 17))]},
                {},
                {},
                {},
                records_complete=False,
                breaks_complete=True,
                blocks_complete=True,
            )
        )

    def test_mixed_timezone_inputs_are_rejected_not_silently_converted(self) -> None:
        with self.assertRaisesRegex(ValueError, "timezone-aware and naive"):
            calculate_free_intervals(
                {
                    "11": [
                        (
                            datetime.fromisoformat("2026-10-18T09:00:00+03:00"),
                            datetime.fromisoformat("2026-10-18T17:00:00+03:00"),
                        )
                    ]
                },
                {"11": [(datetime(2026, 10, 18, 10), datetime(2026, 10, 18, 11))]},
                {"11": []},
                {"11": []},
                records_complete=True,
                breaks_complete=True,
                blocks_complete=True,
            )

    def test_count_deduplicates_start_options_and_counts_only_nonoverlap(self) -> None:
        day = datetime(2026, 10, 18)
        slots = normalize_service_slots(
            ["09:00", "09:15", "10:00", "10:00", "10:30", "11:00"],
            slot_date=day.date(),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={"id": "50", "title": "Услуга", "duration_minutes": 30},
            service_ids=("50",),
        )
        slots = [
            replace(
                slot,
                start_is_allowed=True,
                service_available=True,
                buffer_before_minutes=0,
                buffer_after_minutes=0,
                resource_constraints_satisfied=True,
            )
            for slot in slots
        ]
        free = {"11": [(day.replace(hour=9), day.replace(hour=11))]}

        counts = count_non_overlapping_bookings(
            free,
            slots,
            service_availability_complete=True,
            buffers_complete=True,
            resource_constraints_complete=True,
        )

        self.assertEqual(counts, {"11": 3})

    def test_required_buffers_must_fit_inside_the_free_interval(self) -> None:
        day = datetime(2026, 10, 18)
        slot = normalize_service_slots(
            ["09:30"],
            slot_date=day.date(),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={"id": "50", "title": "Услуга", "duration_minutes": 30},
            service_ids=("50",),
        )[0]
        slot = replace(
            slot,
            start_is_allowed=True,
            service_available=True,
            buffer_before_minutes=15,
            buffer_after_minutes=15,
            resource_constraints_satisfied=True,
        )

        counts = count_non_overlapping_bookings(
            {"11": [(day.replace(hour=9, minute=30), day.replace(hour=10, minute=15))]},
            [slot],
            service_availability_complete=True,
            buffers_complete=True,
            resource_constraints_complete=True,
        )

        self.assertEqual(counts, {})

    def test_count_is_unknown_without_buffer_or_resource_coverage(self) -> None:
        self.assertIsNone(
            count_non_overlapping_bookings(
                {"11": [(datetime(2026, 10, 18, 9), datetime(2026, 10, 18, 17))]},
                [],
                service_availability_complete=True,
                buffers_complete=False,
                resource_constraints_complete=False,
            )
        )

    def test_auxiliary_target_without_permission_never_recommends(self) -> None:
        self.assertEqual(
            self._move_recommendations(
                target_rules={"target-service": {"allow_reschedule_target": False}}
            ),
            [],
        )

    def test_longer_gap_without_capacity_gain_is_rejected(self) -> None:
        recommendations = self._move_recommendations(target_times=["09:00"])
        self.assertEqual(recommendations, [])

    def test_move_is_recommended_only_after_target_capacity_increases(self) -> None:
        recommendations = self._move_recommendations()
        self.assertEqual(len(recommendations), 1)
        self.assertEqual(recommendations[0]["capacity_before"], 0)
        self.assertEqual(recommendations[0]["capacity_after"], 1)
        self.assertEqual(recommendations[0]["target_service_id"], "target-service")

    def test_move_causing_appointment_overlap_is_rejected(self) -> None:
        recommendations = self._move_recommendations(
            move_times=["10:45"],
            additional_appointments=[
                {
                    "id": "other",
                    "date": "2026-10-18",
                    "time": "10:30",
                    "staff_id": "11",
                    "seance_length": 1800,
                    "services": [{"id": "other-service"}],
                }
            ],
        )
        self.assertEqual(recommendations, [])

    def test_move_outside_confirmed_shift_is_rejected(self) -> None:
        day = datetime(2026, 10, 18)
        appointment = normalize_appointments(
            [
                {
                    "id": "late",
                    "date": "2026-10-18",
                    "time": "11:30",
                    "staff_id": "11",
                    "seance_length": 1800,
                    "services": [{"id": "booked-service"}],
                }
            ],
            {"11": "Мастер"},
        )
        move_slot = normalize_service_slots(
            ["12:00"],
            slot_date=day.date(),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={"id": "booked-service", "duration_minutes": 30},
            service_ids=("booked-service",),
        )
        move_slot = [
            replace(
                move_slot[0],
                start_is_allowed=True,
                service_available=True,
                resource_constraints_satisfied=True,
            )
        ]
        target = normalize_service_slots(
            ["11:30"],
            slot_date=day.date(),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={"id": "target-service", "duration_minutes": 30},
            service_ids=("target-service",),
        )
        target = [
            replace(
                target[0],
                start_is_allowed=True,
                service_available=True,
                buffer_before_minutes=0,
                buffer_after_minutes=0,
                resource_constraints_satisfied=True,
            )
        ]

        recommendations = recommend_useful_moves(
            "78021",
            appointment,
            move_slot,
            target,
            {"target-service": {"allow_reschedule_target": True}},
            work_intervals={"11": [(day.replace(hour=9), day.replace(hour=12))]},
            break_intervals={"11": []},
            blocked_intervals={"11": []},
            now=datetime(2026, 10, 17, 8),
            records_complete=True,
            shifts_complete=True,
            breaks_complete=True,
            blocks_complete=True,
            move_start_availability_complete=True,
            target_availability_complete=True,
            buffers_complete=True,
            resource_constraints_complete=True,
        )
        self.assertEqual(recommendations, [])

    def test_conflicting_same_booking_scenarios_are_marked_as_alternatives(self) -> None:
        recommendations = self._move_recommendations(
            move_times=["10:10", "10:20", "10:30"],
            target_times=["10:00", "10:10", "10:20"],
            target_duration=10,
        )
        self.assertEqual(len(recommendations), 3)
        self.assertEqual(recommendations[0]["scenario_type"], "Основной сценарий")
        self.assertEqual(recommendations[1]["scenario_type"], "Альтернатива")
        self.assertEqual(recommendations[2]["scenario_type"], "Альтернатива")

    def test_higher_capacity_for_another_target_cannot_be_lost(self) -> None:
        day = datetime(2026, 10, 18)
        # The helper's candidate gains target-service capacity at 10:00, but
        # moving to 10:30 occupies another permitted target's 10:30 start.
        appointment = normalize_appointments(
            [
                {
                    "id": "move-me",
                    "date": "2026-10-18",
                    "time": "10:00",
                    "staff_id": "11",
                    "seance_length": 1800,
                    "services": [{"id": "booked-service"}],
                }
            ],
            {"11": "Мастер"},
        )
        move_slot = normalize_service_slots(
            ["10:30"],
            slot_date=day.date(),
            company_id="78021",
            staff_id="11",
            staff_name="Мастер",
            service={"id": "booked-service", "duration_minutes": 30},
            service_ids=("booked-service",),
        )
        move_slot = [
            replace(
                move_slot[0],
                start_is_allowed=True,
                service_available=True,
                resource_constraints_satisfied=True,
            )
        ]
        target_slots = []
        for service_id, slot_time in (("gain", "10:00"), ("priority", "10:30")):
            slots = normalize_service_slots(
                [slot_time],
                slot_date=day.date(),
                company_id="78021",
                staff_id="11",
                staff_name="Мастер",
                service={"id": service_id, "duration_minutes": 30},
                service_ids=(service_id,),
            )
            target_slots.append(
                replace(
                    slots[0],
                    start_is_allowed=True,
                    service_available=True,
                    buffer_before_minutes=0,
                    buffer_after_minutes=0,
                    resource_constraints_satisfied=True,
                )
            )

        recommendations = recommend_useful_moves(
            "78021",
            appointment,
            move_slot,
            target_slots,
            {
                "gain": {"allow_reschedule_target": True},
                "priority": {"allow_reschedule_target": True},
            },
            work_intervals={"11": [(day.replace(hour=9), day.replace(hour=12))]},
            break_intervals={"11": []},
            blocked_intervals={"11": []},
            now=datetime(2026, 10, 17, 8),
            records_complete=True,
            shifts_complete=True,
            breaks_complete=True,
            blocks_complete=True,
            move_start_availability_complete=True,
            target_availability_complete=True,
            buffers_complete=True,
            resource_constraints_complete=True,
        )
        self.assertEqual(recommendations, [])

    def test_manual_denial_and_minimum_notice_are_respected(self) -> None:
        self.assertEqual(self._move_recommendations(denied={"move-me"}), [])
        self.assertEqual(
            self._move_recommendations(min_notice_hours=48),
            [],
        )
        self.assertEqual(
            self._move_recommendations(max_shift_minutes=20),
            [],
        )

    def test_started_or_completed_appointments_are_not_moved(self) -> None:
        self.assertEqual(self._move_recommendations(move_status="completed"), [])

    def test_reschedule_limits_are_configurable(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "YCLIENTS_RESCHEDULE_MAX_SHIFT_MINUTES": "20",
                "YCLIENTS_RESCHEDULE_MIN_NOTICE_HOURS": "36",
            },
        ):
            self.assertEqual(reschedule_policy_from_env(), (20, 36))

        with patch.dict(
            "os.environ",
            {"YCLIENTS_RESCHEDULE_MAX_SHIFT_MINUTES": "-5"},
        ):
            with self.assertRaisesRegex(ValueError, "cannot be negative"):
                reschedule_policy_from_env()


if __name__ == "__main__":
    unittest.main()
