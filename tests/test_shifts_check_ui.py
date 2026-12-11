from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.shifts_check import (
    STATE_DAY_OFF,
    STATE_SHIFT,
    STATE_UNKNOWN,
    BusyInterval,
    ShiftInterval,
    StaffShiftRow,
    ShiftsCheck,
    ShiftsCheckError,
)
from dashboard.shifts_check_ui import SHIFT_STATE_KEY

APP_SCRIPT = """
from dashboard.shifts_check_ui import render_shifts_check
render_shifts_check("78021")
"""

DISPLAY_COLUMNS = [
    "Дата",
    "staff_id",
    "Мастер",
    "Рабочие интервалы",
    "Длительность смены",
    "Перерывы",
    "Состояние",
    "Примечание",
]

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)


def shift_row(
    staff_id: str = "11",
    staff: str = "Анна",
    state: str = STATE_SHIFT,
    intervals: tuple[tuple[int, int], ...] = ((600, 1200),),
    busy: tuple[tuple[str, int, int], ...] = (),
    note: str | None = None,
) -> StaffShiftRow:
    return StaffShiftRow(
        day=date(2026, 10, 31),
        staff_id=staff_id,
        staff_name=staff,
        state=state,
        intervals=tuple(
            ShiftInterval(start_minutes=start, end_minutes=end)
            for start, end in intervals
        ),
        busy=tuple(
            BusyInterval(
                entity_type=entity_type,
                entity_id="1",
                start_minutes=start,
                end_minutes=end,
            )
            for entity_type, start, end in busy
        ),
        note=note,
    )


def check_with(rows: list[StaffShiftRow], busy_included: bool = True) -> ShiftsCheck:
    return ShiftsCheck(
        company_id="78021",
        timezone_name="Europe/Moscow",
        days=(date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)),
        loaded_at=datetime(2026, 10, 31, 13, 45, 0, tzinfo=timezone.utc),
        rows=tuple(rows),
        technical_staff_ids=("1652036",),
        busy_included=busy_included,
        off_day_type_included=True,
    )


def run_screen(load_result=None, load_error: Exception | None = None) -> AppTest:
    app = AppTest.from_string(APP_SCRIPT)
    app.run(timeout=60)
    patcher = (
        patch("dashboard.shifts_check_ui._load", side_effect=load_error)
        if load_error is not None
        else patch("dashboard.shifts_check_ui._load", return_value=load_result)
    )
    with patcher:
        app.button(key="shifts-check-load-78021").click().run(timeout=60)
    return app


class ShiftsCheckScreenTests(unittest.TestCase):
    @requires_streamlit
    def test_table_shows_required_columns_and_success_time(self) -> None:
        app = run_screen(check_with([shift_row()]))

        self.assertEqual(list(app.exception), [])
        frame = app.dataframe[0].value
        self.assertEqual(list(frame.columns), DISPLAY_COLUMNS)
        record = frame.to_dict("records")[0]
        self.assertEqual(record["staff_id"], "11")
        self.assertEqual(record["Рабочие интервалы"], "10:00—20:00")
        self.assertEqual(record["Длительность смены"], "600 мин")
        caption_text = " ".join(item.value for item in app.caption)
        self.assertIn("Успешная загрузка", caption_text)
        self.assertIn("31.10.2026", caption_text)

    @requires_streamlit
    def test_several_intervals_and_break_are_shown(self) -> None:
        app = run_screen(
            check_with(
                [
                    shift_row(
                        intervals=((600, 900), (1050, 1320)),
                        busy=(("activity", 900, 960), ("record", 1000, 1020)),
                    )
                ]
            )
        )
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Рабочие интервалы"], "10:00—15:00, 17:30—22:00")
        self.assertEqual(record["Длительность смены"], "570 мин")
        # Перерыв — только незаписная занятость, с типом сущности из ответа.
        self.assertEqual(record["Перерывы"], "15:00—16:00 (activity)")

    @requires_streamlit
    def test_day_off_and_unknown_states_are_distinct(self) -> None:
        app = run_screen(
            check_with(
                [
                    shift_row("11", "Анна", STATE_DAY_OFF, intervals=(),
                              note="Ответ содержит строку без рабочих интервалов."),
                    shift_row("12", "Борис", STATE_UNKNOWN, intervals=(),
                              note="Нет строки в ответе метода: отсутствие смены "
                                   "не подтверждено."),
                ]
            )
        )
        records = app.dataframe[0].value.to_dict("records")

        by_staff = {item["staff_id"]: item for item in records}
        self.assertEqual(by_staff["11"]["Рабочие интервалы"], "—")
        self.assertEqual(by_staff["11"]["Состояние"], "Выходной (подтверждён ответом)")
        self.assertEqual(by_staff["12"]["Рабочие интервалы"], "нет данных")
        self.assertEqual(by_staff["12"]["Состояние"], "нет данных")
        self.assertEqual(by_staff["12"]["Длительность смены"], "нет данных")

    @requires_streamlit
    def test_missing_busy_data_shows_no_data_for_breaks(self) -> None:
        row = StaffShiftRow(
            day=date(2026, 10, 31),
            staff_id="11",
            staff_name="Анна",
            state=STATE_SHIFT,
            intervals=(ShiftInterval(600, 1200),),
            busy=None,
        )
        app = run_screen(check_with([row], busy_included=False))
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Перерывы"], "нет данных")
        self.assertIn(
            "без занятости",
            " ".join(item.value for item in app.caption),
        )

    @requires_streamlit
    def test_api_error_is_not_shown_as_empty_schedule(self) -> None:
        app = run_screen(
            load_error=ShiftsCheckError(
                "HTTP 500 при запросе /company/78021/staff/schedule"
            )
        )

        self.assertEqual(len(app.error), 1)
        self.assertIn("HTTP 500", app.error[0].value)
        self.assertEqual(len(app.dataframe), 0)
        self.assertNotIn("без активных мастеров", " ".join(item.value for item in app.info))

    @requires_streamlit
    def test_api_error_keeps_previous_rows_visible(self) -> None:
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=60)
        with patch("dashboard.shifts_check_ui._load", return_value=check_with([shift_row()])):
            app.button(key="shifts-check-load-78021").click().run(timeout=60)
        with patch(
            "dashboard.shifts_check_ui._load",
            side_effect=ShiftsCheckError(
                "Неполный ответ графиков сотрудников: получено 3 из 9."
            ),
        ):
            app.button(key="shifts-check-load-78021").click().run(timeout=60)

        self.assertIn("Неполный ответ", app.error[0].value)
        self.assertEqual(len(app.dataframe), 1)
        self.assertIn(SHIFT_STATE_KEY, list(app.session_state))

    @requires_streamlit
    def test_state_filter_limits_rows(self) -> None:
        app = run_screen(
            check_with(
                [
                    shift_row("11", "Анна", STATE_SHIFT),
                    shift_row("12", "Борис", STATE_DAY_OFF, intervals=()),
                ]
            )
        )
        self.assertEqual(len(app.dataframe[0].value), 2)

        app.selectbox(key="shifts-check-state-78021").select(
            "Выходной (подтверждён ответом)"
        ).run(timeout=60)

        records = app.dataframe[0].value.to_dict("records")
        self.assertEqual([item["staff_id"] for item in records], ["12"])

    @requires_streamlit
    def test_technical_staff_exclusion_is_explained(self) -> None:
        app = run_screen(check_with([shift_row()]))
        caption_text = " ".join(item.value for item in app.caption)

        self.assertIn("Предварительная запись", caption_text)
        self.assertIn("1652036", caption_text)


if __name__ == "__main__":
    unittest.main()
