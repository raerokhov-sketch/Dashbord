from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from typing import Any

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.analytics import Appointment
from dashboard.gap_hints import (
    HINT_CAUTION,
    MAX_GAP_MINUTES,
    MOVE_EARLIER,
    MOVE_LATER,
    REASON_CHAIN,
    REASON_SINGLE_AFTER,
    REASON_SINGLE_BEFORE,
    SCENARIO_TYPE_MAIN,
    STATUS_HINT,
    GapHint,
    GapWarning,
    build_gap_hints,
    gap_hint_notices,
    gap_hint_to_display,
    gap_warning_to_display,
)

COMPANY = "78021"
TZ_NAME = "Europe/Moscow"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
# «Сейчас» — 08:00 местного времени: все записи дня ещё предстоящие.
NOW = datetime(2026, 11, 1, 8, 0, tzinfo=TZ)

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)

STAFF = "11"
STAFF_NAME = "Анна"
TECHNICAL_STAFF = "1652036"


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(DAY.year, DAY.month, DAY.day, hour, minute, tzinfo=TZ)


def appointment(
    record_id: str,
    hour: int,
    minute: int,
    minutes: float = 30,
    *,
    staff_id: str = STAFF,
    attendance: int | None = None,
    status: str = "",
    service_ids: tuple[str, ...] = ("900",),
) -> Appointment:
    return Appointment(
        record_id=record_id,
        staff_id=staff_id,
        staff_name=STAFF_NAME,
        starts_at=at(hour, minute),
        duration_minutes=minutes,
        planned_revenue=0.0,
        service_ids=service_ids,
        service_names=("Стрижка",),
        status=status,
        attendance=attendance,
    )


def build(
    appointments: list[Appointment],
    *,
    work: tuple[tuple[int, int], ...] = ((600, 1200),),
    breaks: tuple[tuple[int, int], ...] = (),
    blocks: tuple[tuple[int, int], ...] = (),
    now: datetime = NOW,
    denied: tuple[str, ...] = (),
    technical: tuple[str, ...] = (TECHNICAL_STAFF,),
):
    def intervals(
        values: tuple[tuple[int, int], ...],
    ) -> dict[str, list[tuple[datetime, datetime]]]:
        return {
            STAFF: [
                (at(start // 60, start % 60), at(end // 60, end % 60))
                for start, end in values
            ]
        }

    return build_gap_hints(
        day=DAY,
        timezone_name=TZ_NAME,
        work_intervals=intervals(work),
        break_intervals=intervals(breaks),
        blocked_intervals=intervals(blocks),
        appointments=appointments,
        denied_record_ids=denied,
        technical_staff_ids=technical,
        now=now,
    )


class GapWindowTests(unittest.TestCase):
    def test_fifteen_minute_gap_is_found(self) -> None:
        result = build(
            [
                appointment("1", 11, 0, 60),   # 11:00–12:00
                appointment("2", 12, 15, 60),  # 12:15–13:15
            ]
        )

        # Обе стороны — одиночные и ни одна не в начале смены: два варианта.
        self.assertEqual(len(result.hints), 2)
        self.assertEqual(result.hints[0].gap_minutes, 15)

    def test_twenty_minute_gap_is_found(self) -> None:
        result = build(
            [
                appointment("1", 11, 0, 60),
                appointment("2", 12, 20, 60),
            ]
        )

        self.assertEqual(len(result.hints), 2)
        self.assertEqual(result.hints[0].gap_minutes, 20)

    def test_zero_gap_is_not_a_gap(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 60),
                appointment("2", 11, 0, 60),
            ]
        )

        self.assertEqual(result.hints, ())
        self.assertEqual(result.warnings, ())

    def test_twenty_one_minute_gap_is_not_a_gap(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 60),
                appointment("2", 11, 21, 60),
            ]
        )

        self.assertEqual(result.hints, ())

    def test_gap_across_separate_work_intervals_is_not_compacted(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 60),   # 10:00–11:00
                appointment("2", 11, 15, 30),  # 11:15–11:45
            ],
            work=((600, 660), (675, 780)),
        )

        # Второй интервал начинается в 11:15: разрыв между интервалами не
        # уплотняется, а внутри первого интервала соседней записи нет.
        self.assertEqual(result.hints, ())

class GroupDirectionTests(unittest.TestCase):
    def test_single_after_group_moves_earlier(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 30),
                appointment("2", 10, 30, 30),   # группа подряд 10:00–11:00
                appointment("3", 11, 15, 30),   # одиночная 11:15–11:45
            ]
        )

        self.assertEqual(len(result.hints), 1)
        hint = result.hints[0]
        self.assertEqual(hint.direction, MOVE_EARLIER)
        self.assertEqual(hint.record_id, "3")
        self.assertEqual(hint.new_start, at(11, 0))
        self.assertEqual(hint.old_start, at(11, 15))
        self.assertEqual(hint.before_group_size, 2)
        self.assertEqual(hint.after_group_size, 1)
        self.assertEqual(hint.reason, REASON_SINGLE_BEFORE)

    def test_single_before_group_moves_later(self) -> None:
        # Одиночная запись не в начале смены, позади — группа подряд.
        result = build(
            [
                appointment("1", 10, 45, 15),   # одиночная 10:45–11:00
                appointment("2", 11, 15, 30),   # группа подряд 11:15–12:15
                appointment("3", 11, 45, 30),
            ]
        )

        self.assertEqual(len(result.hints), 1)
        hint = result.hints[0]
        self.assertEqual(hint.direction, MOVE_LATER)
        self.assertEqual(hint.record_id, "1")
        self.assertEqual(hint.old_start, at(10, 45))
        self.assertEqual(hint.new_start, at(11, 0))
        self.assertEqual(hint.gap_minutes, 15)
        self.assertEqual(hint.reason, REASON_SINGLE_AFTER)

    def test_two_singles_give_both_directions(self) -> None:
        result = build(
            [
                appointment("1", 11, 0, 15),   # одиночная 11:00–11:15
                appointment("2", 11, 30, 30),  # одиночная 11:30–12:00
            ]
        )

        self.assertEqual(len(result.hints), 2)
        by_record = {hint.record_id: hint for hint in result.hints}
        self.assertEqual(set(by_record), {"1", "2"})
        self.assertEqual(by_record["1"].direction, MOVE_LATER)
        self.assertEqual(by_record["1"].new_start, at(11, 15))
        self.assertEqual(by_record["2"].direction, MOVE_EARLIER)
        self.assertEqual(by_record["2"].new_start, at(11, 15))

    def test_two_groups_only_warn(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 30),
                appointment("2", 10, 30, 30),  # группа 10:00–11:00
                appointment("3", 11, 10, 30),
                appointment("4", 11, 40, 30),  # группа 11:10–12:10
            ]
        )

        self.assertEqual(result.hints, ())
        self.assertEqual(len(result.warnings), 1)
        warning = result.warnings[0]
        self.assertEqual(warning.gap_minutes, 10)
        self.assertEqual(warning.before_record_ids, ("1", "2"))
        self.assertEqual(warning.after_record_ids, ("3", "4"))
        self.assertEqual(warning.reason, REASON_CHAIN)
        self.assertEqual(
            gap_warning_to_display(warning)["Разрыв"], "11:00–11:10"
        )


class ConstraintTests(unittest.TestCase):
    def test_shift_boundaries_are_respected(self) -> None:
        # Единственное примыкание требует выхода за конец смены.
        result = build(
            [
                appointment("1", 10, 0, 15),
                appointment("2", 10, 30, 30),
            ],
            work=((600, 630), (645, 660)),
        )

        self.assertEqual(result.hints, ())

    def test_started_and_attended_records_are_not_moved(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 15),
                appointment("2", 10, 30, 30, attendance=1),  # «Состоялся»
            ],
            now=datetime(2026, 11, 1, 10, 10, tzinfo=TZ),
        )

        self.assertEqual(result.hints, ())

    def test_past_time_is_not_proposed(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 15),
                appointment("2", 10, 30, 30),
            ],
            # К моменту 10:20 оба примыкания (10:15 и 10:30) ещё в будущем,
            # но сдвинуть можно только запись вперёд от 10:15.
            now=datetime(2026, 11, 1, 10, 10, tzinfo=TZ),
        )

        self.assertTrue(result.hints)
        for hint in result.hints:
            self.assertGreater(hint.new_start, datetime(
                2026, 11, 1, 10, 10, tzinfo=TZ
            ))

    def test_cancelled_and_no_show_are_not_moved(self) -> None:
        for code, status in ((-1, ""), (None, "cancelled"), (None, "отменена")):
            with self.subTest(code=code, status=status):
                result = build(
                    [
                        appointment("1", 10, 0, 15),
                        appointment(
                            "2", 10, 30, 30, attendance=code, status=status
                        ),
                    ]
                )

                moved = {hint.record_id for hint in result.hints}
                self.assertNotIn("2", moved)

    def test_blocked_interval_prevents_compaction(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 15),
                appointment("2", 10, 30, 30),
            ],
            breaks=((615, 645),),
        )

        # Примыкание 10:30 попадает в известный перерыв/блокировку.
        self.assertEqual(result.hints, ())

    def test_unknown_constraints_keep_hint_with_caution(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 15),
                appointment("2", 10, 30, 30),
            ]
        )

        self.assertTrue(result.hints)
        self.assertEqual(result.hints[0].status, STATUS_HINT)
        self.assertIn(HINT_CAUTION, gap_hint_notices(known_blocks=False))

    def test_technical_staff_is_excluded(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 15, staff_id=TECHNICAL_STAFF),
                appointment("2", 10, 30, 30, staff_id=TECHNICAL_STAFF),
            ],
            work=(),
        )

        self.assertEqual(result.hints, ())

    def test_denied_records_are_not_moved_but_keep_chain(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 15),
                appointment("2", 10, 30, 30),
            ],
            denied=("2",),
        )

        moved = {hint.record_id for hint in result.hints}
        self.assertNotIn("2", moved)


class DisplayAndLimitTests(unittest.TestCase):
    def test_exact_adjacency_is_not_rounded_to_step(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 30),   # 10:00–10:30 — начало смены
                appointment("2", 10, 37, 30),  # 10:37–11:07
            ]
        )

        # Первую запись (в начале смены) позже не двигаем: остаётся один
        # вариант, и он не округлён по шагу сетки.
        self.assertEqual(len(result.hints), 1)
        hint = result.hints[0]
        self.assertEqual(hint.direction, MOVE_EARLIER)
        self.assertEqual(hint.record_id, "2")
        self.assertEqual(hint.gap_minutes, 7)
        self.assertEqual(hint.new_start.strftime("%H:%M"), "10:30")
        self.assertEqual(hint.new_start.minute % 15, 0)
        display = gap_hint_to_display(hint)
        self.assertEqual(display["Было"], "10:37")
        self.assertEqual(display["Станет"], "10:30")
        self.assertEqual(display["Смещение, мин"], "-7")
        self.assertEqual(display["Разрыв, мин"], 7)

    def test_adjacency_keeps_exact_minute_not_aligned_to_step(self) -> None:
        # Примыкание 10:38 не делится на шаг 15: время не округляется.
        result = build(
            [
                appointment("1", 10, 0, 30),   # 10:00–10:30 — начало смены
                appointment("2", 10, 38, 30),  # 10:38–11:08
            ]
        )

        self.assertEqual(len(result.hints), 1)
        hint = result.hints[0]
        self.assertEqual(hint.record_id, "2")
        self.assertEqual(hint.new_start.strftime("%H:%M"), "10:30")
        self.assertEqual(hint.gap_minutes, 8)

    def test_max_gap_constant_is_twenty(self) -> None:
        self.assertEqual(MAX_GAP_MINUTES, 20)


class GapHintsUiTests(unittest.TestCase):
    def test_ui_module_exports_the_block_builder(self) -> None:
        # Экранный тест требует Streamlit и проверяется в test_gap_hints_ui;
        # здесь фиксируется контракт отображения без импорта Streamlit.
        from dashboard.gap_hints import gap_hint_to_display, gap_warning_to_display

        hint = GapHint(
            staff_id=STAFF,
            staff_name=STAFF_NAME,
            day=DAY,
            gap_minutes=15,
            direction=MOVE_LATER,
            record_id="1",
            appointment_service="Стрижка",
            old_start=at(10, 0),
            new_start=at(10, 15),
            duration_minutes=15,
            before_record_ids=("1",),
            after_record_ids=("2",),
            before_group_size=1,
            after_group_size=1,
            reason=REASON_SINGLE_AFTER,
            scenario_type=SCENARIO_TYPE_MAIN,
            status=STATUS_HINT,
        )

        display = gap_hint_to_display(hint)
        self.assertEqual(
            list(display),
            [
                "Мастер",
                "Разрыв, мин",
                "record_id",
                "Перемещаемая услуга",
                "Было",
                "Станет",
                "Направление",
                "Смещение, мин",
                "Длительность, мин",
                "Тип",
                "Статус",
                "Причина подсказки",
            ],
        )
        self.assertEqual(display["Направление"], "Сдвинуть позже")
        self.assertEqual(display["Статус"], STATUS_HINT)

        warning = GapWarning(
            staff_id=STAFF,
            staff_name=STAFF_NAME,
            gap_minutes=10,
            gap_start=at(11, 0),
            gap_end=at(11, 10),
            before_record_ids=("1", "2"),
            after_record_ids=("3", "4"),
            reason=REASON_CHAIN,
        )
        warning_display = gap_warning_to_display(warning)
        self.assertEqual(warning_display["Разрыв"], "11:00–11:10")
        self.assertEqual(warning_display["Причина"], REASON_CHAIN)


class MoveCheckIntegrationTests(unittest.TestCase):
    def test_build_move_check_includes_gap_hints_without_target_services(
        self,
    ) -> None:
        from dashboard.move_check import build_move_check
        from dashboard.shifts_check import (
            STATE_SHIFT,
            ShiftsCheck,
            ShiftInterval,
            StaffShiftRow,
        )

        shift = ShiftsCheck(
            company_id=COMPANY,
            timezone_name=TZ_NAME,
            days=(DAY, DAY + timedelta(days=1)),
            loaded_at=NOW,
            rows=(
                StaffShiftRow(
                    day=DAY,
                    staff_id=STAFF,
                    staff_name=STAFF_NAME,
                    state=STATE_SHIFT,
                    intervals=(ShiftInterval(start_minutes=600, end_minutes=1200),),
                ),
            ),
            technical_staff_ids=(TECHNICAL_STAFF,),
            busy_included=True,
            off_day_type_included=True,
        )

        result = build_move_check(
            company_id=COMPANY,
            day=DAY,
            shifts=shift,
            appointments=[
                        appointment("1", 10, 45, 15),
                        appointment("2", 11, 15, 30),
            ],
            # Ни одна услуга не разрешена как целевая: полезных переносов
            # быть не должно, но подсказки по разрывам обязаны остаться.
            service_rules={},
            services_by_staff={},
            settings=None,
            now=NOW,
        )

        self.assertEqual(result.scenarios, ())
        self.assertIsNotNone(result.gap_hints)
        self.assertTrue(result.gap_hints.hints)
        self.assertEqual(
            {hint.record_id for hint in result.gap_hints.hints}, {"1", "2"}
        )


class WorkStartTests(unittest.TestCase):
    def test_record_at_work_start_is_not_moved_later(self) -> None:
        # Рабочий день с 10:00: 10:00–10:45 и 11:00–11:30.
        result = build(
            [
                appointment("1966", 10, 0, 45),  # 10:00–10:45
                appointment("2769", 11, 0, 30),  # 11:00–11:30
            ],
            work=((600, 1200),),
        )

        self.assertEqual(len(result.hints), 1)
        hint = result.hints[0]
        self.assertEqual(hint.record_id, "2769")
        self.assertEqual(hint.direction, MOVE_EARLIER)
        self.assertEqual(hint.old_start.strftime("%H:%M"), "11:00")
        self.assertEqual(hint.new_start.strftime("%H:%M"), "10:45")
        self.assertEqual(hint.gap_minutes, 15)
        self.assertNotIn("1966", {item.record_id for item in result.hints})

    def test_shift_never_exceeds_the_gap(self) -> None:
        result = build(
            [
                appointment("1", 10, 0, 45),
                appointment("2", 11, 0, 30),
            ],
            work=((600, 1200),),
        )

        for hint in result.hints:
            shift = (hint.new_start - hint.old_start).total_seconds() / 60
            self.assertLessEqual(abs(shift), MAX_GAP_MINUTES)
            self.assertGreater(abs(shift), 0)
            self.assertEqual(abs(shift), hint.gap_minutes)


class RegressionGapHintTableTests(unittest.TestCase):
    """Регрессия по реальному пути: build_move_check → render_move_check."""

    def _check(self):
        from dashboard.move_check import build_move_check
        from dashboard.shifts_check import (
            STATE_SHIFT,
            ShiftsCheck,
            ShiftInterval,
            StaffShiftRow,
        )

        shift = ShiftsCheck(
            company_id=COMPANY,
            timezone_name=TZ_NAME,
            days=(DAY, DAY + timedelta(days=1)),
            loaded_at=NOW,
            rows=(
                StaffShiftRow(
                    day=DAY,
                    staff_id=STAFF,
                    staff_name=STAFF_NAME,
                    state=STATE_SHIFT,
                    intervals=(ShiftInterval(start_minutes=600, end_minutes=1200),),
                ),
            ),
            technical_staff_ids=(TECHNICAL_STAFF,),
            busy_included=True,
            off_day_type_included=True,
        )
        return build_move_check(
            company_id=COMPANY,
            day=DAY,
            shifts=shift,
            appointments=[
                appointment("2110756600", 10, 0, 45),
                appointment("2111082769", 11, 0, 30),
            ],
            service_rules={},
            services_by_staff={},
            settings=None,
            now=NOW,
        )

    def test_only_earlier_variant_is_returned(self) -> None:
        result = self._check()

        self.assertEqual(result.scenarios, ())
        rows = [
            gap_hint_to_display(item) for item in result.gap_hints.hints
        ]
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual(row["record_id"], "2111082769")
        self.assertEqual(row["Было"], "11:00")
        self.assertEqual(row["Станет"], "10:45")
        self.assertEqual(row["Смещение, мин"], "-15")
        self.assertEqual(row["Разрыв, мин"], 15)
        self.assertNotIn("2110756600", {item["record_id"] for item in rows})
        self.assertNotIn("+60", {item["Смещение, мин"] for item in rows})

    @requires_streamlit
    def test_rendered_table_contains_only_allowed_variant(self) -> None:
        from dashboard.move_check_ui import render_move_check

        app = AppTest.from_string(
            """
from dashboard.move_check_ui import render_move_check
render_move_check(__import__("streamlit").session_state["move_check"])
"""
        )
        app.session_state["move_check"] = self._check()
        app.run(timeout=60)

        self.assertEqual(list(app.exception), [])
        records = [
            record
            for table in app.dataframe
            for record in table.value.to_dict("records")
            if "record_id" in record and "Направление" in record
        ]
        self.assertEqual(len(records), 1, records)
        self.assertEqual(records[0]["record_id"], "2111082769")
        self.assertEqual(records[0]["Было"], "11:00")
        self.assertEqual(records[0]["Станет"], "10:45")
        self.assertEqual(records[0]["Смещение, мин"], "-15")


if __name__ == "__main__":
    unittest.main()
