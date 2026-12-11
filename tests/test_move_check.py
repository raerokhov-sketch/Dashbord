from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any

from dashboard.analytics import Appointment
from dashboard.branch_settings import BranchSettings
from dashboard.move_check import (
    MAX_SHIFT_MINUTES,
    NO_SCENARIOS_MESSAGE,
    PRELIMINARY_NOTICE,
    STATUS_CONFIRMED,
    STATUS_PRELIMINARY,
    appointment_may_move,
    build_move_check,
)
from dashboard.shifts_check import (
    STATE_DAY_OFF,
    STATE_SHIFT,
    BusyInterval,
    ShiftInterval,
    ShiftsCheck,
    StaffShiftRow,
)

COMPANY = "78021"
TZ_NAME = "Europe/Moscow"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
# «Сейчас» — 09:00 местного времени, чтобы записи дня были предстоящими.
NOW = datetime(2026, 11, 1, 9, 0, tzinfo=TZ)

SERVICE_TARGET = "501"
SERVICE_OTHER = "502"


def shift_row(
    staff_id: str = "11",
    staff_name: str = "Анна",
    intervals: tuple[tuple[int, int], ...] = ((600, 1200),),
    breaks: tuple[BusyInterval, ...] | None = None,
    state: str = STATE_SHIFT,
) -> StaffShiftRow:
    return StaffShiftRow(
        day=DAY,
        staff_id=staff_id,
        staff_name=staff_name,
        state=state,
        intervals=tuple(
            ShiftInterval(start_minutes=start, end_minutes=end)
            for start, end in intervals
        ),
        busy=breaks,
    )


def shifts(*rows: StaffShiftRow) -> ShiftsCheck:
    return ShiftsCheck(
        company_id=COMPANY,
        timezone_name=TZ_NAME,
        days=(DAY, DAY + timedelta(days=1)),
        loaded_at=NOW,
        rows=tuple(rows),
        technical_staff_ids=("1652036",),
        busy_included=True,
        off_day_type_included=True,
    )


def appointment(
    record_id: str = "1",
    staff_id: str = "11",
    staff_name: str = "Анна",
    hour: int = 10,
    minute: int = 0,
    minutes: float | None = 60,
    service_ids: tuple[str, ...] = ("900",),
    service_names: tuple[str, ...] = ("Стрижка",),
    status: str = "",
    attendance: int | None = None,
) -> Appointment:
    return Appointment(
        record_id=record_id,
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=datetime(DAY.year, DAY.month, DAY.day, hour, minute, tzinfo=TZ),
        duration_minutes=minutes,
        planned_revenue=0.0,
        service_ids=service_ids,
        service_names=service_names,
        status=status,
        attendance=attendance,
    )


def rules(
    target_id: str = SERVICE_TARGET,
    *,
    review_status: str = "Проверено",
    allow: bool = True,
) -> dict[str, dict[str, Any]]:
    return {
        target_id: {
            "review_status": review_status,
            "allow_reschedule_target": allow,
            "allow_gap_offer": False,
        }
    }


def services(
    staff_id: str = "11",
    *,
    service_id: str = SERVICE_TARGET,
    duration: float | None = 30.0,
) -> dict[str, list[dict[str, Any]]]:
    return {
        staff_id: [
            {
                "service_id": service_id,
                "title": "Целевая услуга",
                "duration_minutes": duration,
                "price_min": 1000.0,
            }
        ]
    }


def build(
    shift_check: ShiftsCheck,
    appointments: list[Appointment],
    *,
    service_rules: dict[str, dict[str, Any]] | None = None,
    services_by_staff: dict[str, list[dict[str, Any]]] | None = None,
    step: int = 15,
    now: datetime = NOW,
):
    return build_move_check(
        company_id=COMPANY,
        day=DAY,
        shifts=shift_check,
        appointments=appointments,
        service_rules=service_rules if service_rules is not None else rules(),
        services_by_staff=(
            services_by_staff if services_by_staff is not None else services()
        ),
        settings=BranchSettings(
            company_id=COMPANY, slot_step_minutes=step
        ),
        now=now,
    )


class CapacityGainTests(unittest.TestCase):
    def test_gain_appears_when_move_merges_free_time(self) -> None:
        # Смена 10:00–12:00, целевая услуга 90 мин. Запись 10:30–11:00 делит
        # день на 30 + 60 минут: окна 90 минут нет. Перенос записи на 10:00
        # освобождает сплошные 10:30–12:00 → появляется одно место.
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(hour=10, minute=30, minutes=30)],
            services_by_staff=services(duration=90.0),
        )

        self.assertGreater(len(result.scenarios), 0)
        scenario = result.scenarios[0]
        self.assertEqual(scenario.capacity_before, 0)
        self.assertEqual(scenario.capacity_after, 1)
        self.assertEqual(scenario.capacity_gain, 1)
        self.assertEqual(scenario.new_start.strftime("%H:%M"), "10:00")
        self.assertEqual(scenario.shift_minutes, -30)
        self.assertEqual(scenario.scenario_type, "Основной сценарий")
        self.assertEqual(scenario.target_service_id, SERVICE_TARGET)

    def test_no_scenarios_message_when_nothing_useful(self) -> None:
        result = build(shifts(shift_row()), [])

        self.assertEqual(result.scenarios, ())
        self.assertEqual(NO_SCENARIOS_MESSAGE, "Полезных сценариев переноса на "
                                               "выбранную дату не найдено.")

    def test_lengthening_without_gain_is_not_a_scenario(self) -> None:
        # Смена целиком занята одной записью и заканчивается сменой: перенос
        # внутри дня не создаёт дополнительного окна нужного размера.
        result = build(
            shifts(shift_row(intervals=((600, 660),))),
            [appointment(hour=10, minute=0, minutes=60)],
        )

        self.assertEqual(result.scenarios, ())

    def test_capacity_of_different_services_is_not_summed(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 660), (690, 720)))),
            [appointment(hour=10, minute=0, minutes=30)],
            service_rules={
                SERVICE_TARGET: {
                    "review_status": "Проверено",
                    "allow_reschedule_target": True,
                },
                SERVICE_OTHER: {
                    "review_status": "Проверено",
                    "allow_reschedule_target": True,
                },
            },
            services_by_staff={
                "11": [
                    {
                        "service_id": SERVICE_TARGET,
                        "title": "Целевая А",
                        "duration_minutes": 30.0,
                    },
                    {
                        "service_id": SERVICE_OTHER,
                        "title": "Целевая Б",
                        "duration_minutes": 30.0,
                    },
                ]
            },
        )

        for scenario in result.scenarios:
            # Каждый сценарий относится ровно к одной целевой услуге.
            self.assertEqual(
                scenario.capacity_after - scenario.capacity_before,
                scenario.capacity_gain,
            )
            self.assertIn(scenario.target_service_id, {SERVICE_TARGET, SERVICE_OTHER})


class TargetServiceTests(unittest.TestCase):
    def test_unreviewed_service_is_not_a_target(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(hour=10, minute=30, minutes=30)],
            service_rules=rules(review_status="Требует проверки"),
            services_by_staff=services(duration=90.0),
        )

        self.assertEqual(result.scenarios, ())

    def test_not_allowed_service_is_not_a_target(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(hour=10, minute=30, minutes=30)],
            service_rules=rules(allow=False),
            services_by_staff=services(duration=90.0),
        )

        self.assertEqual(result.scenarios, ())

    def test_unknown_individual_timing_is_not_a_target(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(hour=10, minute=30, minutes=30)],
            services_by_staff=services(duration=None),
        )

        self.assertEqual(result.scenarios, ())

    def test_service_unavailable_for_master_is_not_a_target(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(hour=10, minute=30, minutes=30)],
            services_by_staff={"99": services(duration=90.0)["11"]},
        )

        self.assertEqual(result.scenarios, ())


class ConstraintTests(unittest.TestCase):
    def test_shift_limit_is_thirty_minutes(self) -> None:
        self.assertEqual(MAX_SHIFT_MINUTES, 30)

    def test_unknown_duration_is_not_moved(self) -> None:
        unknown = appointment(hour=10, minute=0, minutes=None)
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [unknown],
            services_by_staff=services(duration=90.0),
        )

        self.assertFalse(
            appointment_may_move(unknown, now=NOW)
        )
        self.assertEqual(result.scenarios, ())
        self.assertIn("1", result.excluded_record_ids)

    def test_out_of_shift_move_is_not_proposed(self) -> None:
        # Смена 10:00–11:00 и запись 10:00–10:30: перенос не создаёт нового
        # окна под 90-минутную услугу, поэтому сценариев нет.
        result = build(
            shifts(shift_row(intervals=((600, 660),))),
            [appointment(hour=10, minute=0, minutes=30)],
            services_by_staff=services(duration=90.0),
        )

        self.assertEqual(result.scenarios, ())

    def test_no_scenarios_starting_in_the_past(self) -> None:
        # «Сейчас» 11:30, запись в 10:00 уже началась — не переносится.
        late_now = datetime(2026, 11, 1, 11, 30, tzinfo=TZ)
        started = appointment(hour=10, minute=0, minutes=30)
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [started],
            services_by_staff=services(duration=90.0),
            now=late_now,
        )

        self.assertFalse(appointment_may_move(started, now=late_now))
        self.assertEqual(result.scenarios, ())
        for scenario in result.scenarios:
            self.assertGreater(scenario.new_start, late_now)

    def test_step_is_respected_for_new_start(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 720),))),
            [appointment(hour=10, minute=30, minutes=30)],
            services_by_staff=services(duration=90.0),
            step=30,
        )

        self.assertGreater(len(result.scenarios), 0)
        for scenario in result.scenarios:
            minutes = scenario.new_start.hour * 60 + scenario.new_start.minute
            self.assertEqual(minutes % 30, 0)


class StatusFilterTests(unittest.TestCase):
    def test_attended_record_is_not_moved(self) -> None:
        attended = appointment(attendance=1)  # «Состоялся» по ATTENDANCE_TITLES

        self.assertFalse(appointment_may_move(attended, now=NOW))

    def test_no_show_and_cancelled_codes_are_not_moved(self) -> None:
        no_show = appointment(attendance=-1)  # «Неявка/отмена»

        self.assertFalse(appointment_may_move(no_show, now=NOW))

    def test_pending_and_confirmed_stay_candidates(self) -> None:
        for code in (0, 2):
            with self.subTest(code=code):
                self.assertTrue(
                    appointment_may_move(appointment(attendance=code), now=NOW)
                )

    def test_cancelled_status_is_not_moved(self) -> None:
        for status in ("cancelled", "canceled", "отменена", "удалена"):
            with self.subTest(status=status):
                self.assertFalse(
                    appointment_may_move(appointment(status=status), now=NOW)
                )

    def test_started_record_is_not_moved(self) -> None:
        started = appointment(hour=8, minute=0)

        self.assertFalse(appointment_may_move(started, now=NOW))

    def test_excluded_record_stays_in_occupancy(self) -> None:
        # Состоявшийся визит не переносится, но остаётся в занятости.
        attended = appointment("9", hour=10, minute=0, minutes=60, attendance=1)
        result = build(shifts(shift_row()), [attended])

        self.assertIn("9", result.excluded_record_ids)
        self.assertEqual(result.scenarios, ())

    def test_technical_staff_is_excluded_from_scenarios(self) -> None:
        technical = appointment(
            "77", staff_id="1652036", staff_name="Предварительная запись"
        )
        result = build(
            shifts(
                shift_row("11", "Анна", ((600, 720),)),
                shift_row("1652036", "Предварительная запись", ((0, 1440),)),
            ),
            [
                appointment("1", hour=10, minute=30, minutes=30),
                technical,
            ],
            services_by_staff={
                "11": services(duration=90.0)["11"],
                "1652036": services(duration=30.0)["11"],
            },
        )

        self.assertNotIn(
            "1652036", {scenario.staff_id for scenario in result.scenarios}
        )
        self.assertEqual(result.technical_staff_ids, ("1652036",))


class PreliminaryStatusTests(unittest.TestCase):
    def test_incomplete_constraints_give_only_preliminary_status(self) -> None:
        result = build(
            shifts(shift_row(intervals=((600, 660), (690, 720)))),
            [appointment(hour=10, minute=0, minutes=30)],
        )

        self.assertFalse(result.constraints_confirmed)
        self.assertEqual(result.status, STATUS_PRELIMINARY)
        self.assertTrue(result.is_preliminary)
        self.assertIn(PRELIMINARY_NOTICE, result.notices)
        for scenario in result.scenarios:
            self.assertEqual(scenario.status, STATUS_PRELIMINARY)
            self.assertNotEqual(scenario.status, STATUS_CONFIRMED)

    def test_no_confirmed_status_without_source_confirmation(self) -> None:
        result = build(shifts(shift_row()), [])

        self.assertNotEqual(result.status, STATUS_CONFIRMED)

    def test_observed_break_is_passed_as_constraint(self) -> None:
        # Полученная занятость (activity) передаётся как перерыв, но
        # подтверждения полноты всё равно нет.
        result = build(
            shifts(
                shift_row(
                    intervals=((600, 780),),
                    breaks=(
                        BusyInterval(
                            entity_type="activity",
                            entity_id="3",
                            start_minutes=690,
                            end_minutes=720,
                        ),
                    ),
                )
            ),
            [appointment(hour=10, minute=0, minutes=30)],
        )

        self.assertEqual(result.status, STATUS_PRELIMINARY)


if __name__ == "__main__":
    unittest.main()
