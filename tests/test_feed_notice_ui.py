from __future__ import annotations

import unittest
from datetime import date

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.shifts_check import build_shifts_check

APP_SCRIPT = """
import streamlit as st
from datetime import date

from dashboard.app import _render_feed_shifts_notice
from dashboard.shifts_check import select_feed_shifts

state = st.session_state
feed = select_feed_shifts(
    day=date(2026, 10, 31),
    shifts=state.get("shifts"),
    staff=[
        {"id": 11, "name": "Анна"},
        {"id": 12, "name": "Борис"},
        {"id": 1652036, "name": "Предварительная запись"},
    ],
    error=state.get("shift_error"),
)
_render_feed_shifts_notice(feed)
"""

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)

STAFF = [
    {"id": 11, "name": "Анна"},
    {"id": 12, "name": "Борис"},
    {"id": 1652036, "name": "Предварительная запись"},
]


def shifts_with(rows: list[dict[str, object]]):
    return build_shifts_check(
        company_id="78021",
        days=(date(2026, 10, 31),),
        staff=STAFF,
        schedule_rows=rows,
        timezone_name="Europe/Moscow",
    )


def run_notice(**session) -> AppTest:
    app = AppTest.from_string(APP_SCRIPT)
    for key, value in session.items():
        app.session_state[key] = value
    app.run(timeout=60)
    return app


class FeedNoticeTests(unittest.TestCase):
    @requires_streamlit
    def test_load_error_is_warning_and_not_nobody_works(self) -> None:
        app = run_notice(shift_error="HTTP 500 при запросе /staff/schedule")

        self.assertEqual(list(app.exception), [])
        warnings = " ".join(item.value for item in app.warning)
        self.assertIn("HTTP 500", warnings)
        infos = " ".join(item.value for item in app.info).lower()
        self.assertNotIn("нет мастеров", infos)
        self.assertNotIn("никто не работает", infos)

    @requires_streamlit
    def test_missing_shifts_are_warned_without_blaming_day_off(self) -> None:
        app = run_notice()

        warnings = " ".join(item.value for item in app.warning).lower()
        self.assertIn("не загружен", warnings)
        self.assertNotIn("выходной", warnings)
        self.assertEqual(list(app.info), [])

    @requires_streamlit
    def test_unknown_rows_are_reported_compactly(self) -> None:
        shifts = shifts_with(
            [
                {
                    "staff_id": 11,
                    "date": "2026-10-31",
                    "slots": [{"from": "10:00", "to": "20:00"}],
                    "busy_intervals": [],
                }
            ]
        )
        app = run_notice(shifts=shifts)

        warnings = " ".join(item.value for item in app.warning)
        self.assertIn("Неизвестные данные о смене", warnings)
        self.assertIn("Борис", warnings)
        self.assertIn("не подтверждённый выходной", warnings)
        self.assertLess(len(warnings), 400)

    @requires_streamlit
    def test_day_off_row_is_not_reported_as_unknown(self) -> None:
        shifts = shifts_with(
            [
                {
                    "staff_id": 12,
                    "date": "2026-10-31",
                    "slots": [],
                    "busy_intervals": [],
                }
            ]
        )
        app = run_notice(shifts=shifts)

        warnings = " ".join(item.value for item in app.warning)
        self.assertIn("Анна", warnings)
        # Подтверждённый выходной в предупреждении не упоминается.
        self.assertNotIn("Борис", warnings)

    @requires_streamlit
    def test_technical_staff_is_absent_from_notice(self) -> None:
        app = run_notice()

        warnings = " ".join(item.value for item in app.warning)
        self.assertNotIn("Предварительная запись", warnings)


if __name__ == "__main__":
    unittest.main()
