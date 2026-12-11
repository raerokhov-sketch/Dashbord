from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.gap_hints import (
    HINT_CAUTION,
    MOVE_LATER,
    STATUS_HINT,
    GapHint,
    GapHintCheck,
)
from dashboard.move_check import STATUS_PRELIMINARY, MoveCheck
from dashboard.move_check_ui import GAP_HINTS_EMPTY, GAP_HINTS_TITLE

APP_SCRIPT = """
from dashboard.move_check_ui import render_gap_hints
render_gap_hints(__import__("streamlit").session_state["gap_hints"])
"""

TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)


def hint() -> GapHint:
    return GapHint(
        staff_id="11",
        staff_name="Анна",
        day=DAY,
        gap_minutes=15,
        direction=MOVE_LATER,
        record_id="1",
        appointment_service="Стрижка",
        old_start=datetime(2026, 11, 1, 10, 0, tzinfo=TZ),
        new_start=datetime(2026, 11, 1, 10, 15, tzinfo=TZ),
        duration_minutes=15,
        before_record_ids=("1",),
        after_record_ids=("2",),
        before_group_size=1,
        after_group_size=1,
        reason="Одиночная запись перед группой подряд",
        scenario_type="Основной сценарий",
        status=STATUS_HINT,
    )


def check(*hints: GapHint) -> GapHintCheck:
    return GapHintCheck(
        day=DAY,
        timezone_name="Europe/Moscow",
        hints=tuple(hints),
        warnings=(),
        max_gap_minutes=20,
    )


def run_screen(gap_hints: GapHintCheck | None) -> AppTest:
    app = AppTest.from_string(APP_SCRIPT)
    app.session_state["gap_hints"] = gap_hints
    app.run(timeout=60)
    return app


class GapHintsScreenTests(unittest.TestCase):
    @requires_streamlit
    def test_hint_is_shown_with_caution_even_when_preliminary(self) -> None:
        app = run_screen(check(hint()))

        self.assertEqual(list(app.exception), [])
        warnings = " ".join(item.value for item in app.warning)
        self.assertIn(HINT_CAUTION, warnings)
        record = app.dataframe[0].value.to_dict("records")[0]
        self.assertEqual(record["Мастер"], "Анна")
        self.assertEqual(record["record_id"], "1")
        self.assertEqual(record["Разрыв, мин"], 15)
        self.assertEqual(record["Было"], "10:00")
        self.assertEqual(record["Станет"], "10:15")
        self.assertEqual(record["Направление"], "Сдвинуть позже")

    @requires_streamlit
    def test_empty_state_is_stated(self) -> None:
        app = run_screen(None)

        infos = " ".join(item.value for item in app.info)
        self.assertIn(GAP_HINTS_EMPTY, infos)
        self.assertEqual(len(app.dataframe), 0)

    @requires_streamlit
    def test_block_title_is_present(self) -> None:
        app = run_screen(check(hint()))

        captions = " ".join(item.value for item in app.caption)
        self.assertIn("примыкание", captions)
        self.assertEqual(GAP_HINTS_TITLE, "Разрывы до 20 минут")


class MoveCheckDefaultTests(unittest.TestCase):
    def test_gap_hints_default_to_none(self) -> None:
        check_without_hints = MoveCheck(
            company_id="78021",
            day=DAY,
            timezone_name="Europe/Moscow",
            scenarios=(),
            status=STATUS_PRELIMINARY,
            constraints_confirmed=False,
            technical_staff_ids=(),
            candidates_considered=0,
            excluded_record_ids=(),
        )

        self.assertIsNone(check_without_hints.gap_hints)


if __name__ == "__main__":
    unittest.main()
