from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest.mock import patch

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.app import _timeline_cells, _timeline_html, _timeline_window
from dashboard.branch_settings import BranchSettings, BranchSettingsStore

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)

APP_SCRIPT = """
from dashboard.branch_settings_ui import render_branch_settings
render_branch_settings(["78021", "20202"])
"""

SUBMIT_SUFFIX = "Сохранить"


def submit_key(company_id: str) -> str:
    return f"FormSubmitter:branch-settings-form-{company_id}-{SUBMIT_SUFFIX}"


def run_settings(path: Path) -> AppTest:
    app = AppTest.from_string(APP_SCRIPT)
    with _patched_store(path):
        app.run(timeout=60)
    return app


def _patched_store(path: Path):
    return patch(
        "dashboard.branch_settings_ui.BranchSettingsStore",
        side_effect=lambda: BranchSettingsStore(path),
    )


def set_start_and_submit(
    app: AppTest,
    path: Path,
    company_id: str,
    value,
) -> AppTest:
    """Изменить начало дня и отправить форму одним прогоном.

    Внутри формы значения виджетов применяются только при отправке, поэтому
    установка значения и нажатие кнопки выполняются в одном прогоне.
    """
    app.time_input(key=f"branch-settings-start-{company_id}").set_value(value)
    app.button(key=submit_key(company_id)).click()
    with _patched_store(path):
        app.run(timeout=60)
    return app


class TimelineWindowTests(unittest.TestCase):
    def day_report(self) -> dict[str, object]:
        return {
            "date": date(2026, 10, 31),
            "work_intervals": None,
            "break_intervals": None,
            "blocked_intervals": None,
            "shifts_complete": False,
            "breaks_complete": False,
            "blocks_complete": False,
        }

    def test_default_window_is_full_day_48_cells(self) -> None:
        self.assertEqual(_timeline_window(None), (0, 1440))
        self.assertEqual(_timeline_cells(0, 1440), 48)

    def test_salon_window_changes_cell_count(self) -> None:
        # 10:00–22:00 при шаге 30 минут = 24 клетки.
        self.assertEqual(_timeline_window((600, 1320)), (600, 1320))
        self.assertEqual(_timeline_cells(600, 1320), 24)
        self.assertEqual(_timeline_cells(540, 1260), 24)
        self.assertEqual(_timeline_cells(600, 1200), 20)

    def test_invalid_window_falls_back_to_full_day(self) -> None:
        self.assertEqual(_timeline_window((1320, 600)), (0, 1440))
        self.assertEqual(_timeline_window((-60, 600)), (0, 1440))

    def test_html_starts_at_window_start_and_has_no_hardcoded_hours(self) -> None:
        html = _timeline_html(
            "11",
            self.day_report(),
            [],
            None,
            [],
            None,
            display_shift_minutes={"11": [(600, 1320)]},
            window=(600, 1320),
        )

        self.assertEqual(html.count('class="timeline-cell'), 24)
        self.assertIn("10:00", html)
        self.assertIn("repeat(24,", html)
        # Границы окна соблюдены: клеток до 10:00 и после 22:00 нет.
        self.assertNotIn("09:30–10:00", html)
        self.assertNotIn("22:00–22:30", html)

    def test_shift_inside_window_is_marked_inside_shift(self) -> None:
        html = _timeline_html(
            "11",
            self.day_report(),
            [],
            None,
            [],
            None,
            display_shift_minutes={"11": [(600, 1320)]},
            window=(600, 1320),
        )

        # Смена 10:00–22:00 заполняет всё окно целиком: нет «вне смены».
        self.assertEqual(html.count("timeline-cell off"), 0)

    def test_shift_outside_window_is_not_clipped(self) -> None:
        # Смена 9:00–23:00 шире окна 10:00–22:00: окно не расширяется,
        # но и не обрезает исходные данные.
        shift_minutes = {"11": [(9 * 60, 23 * 60)]}
        html = _timeline_html(
            "11",
            self.day_report(),
            [],
            None,
            [],
            None,
            display_shift_minutes=shift_minutes,
            window=(600, 1320),
        )

        self.assertEqual(html.count('class="timeline-cell'), 24)
        self.assertEqual(shift_minutes, {"11": [(540, 1380)]})


class BranchSettingsScreenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary.name) / "settings.sqlite3"
        self.addCleanup(self._temporary.cleanup)

    @requires_streamlit
    def test_defaults_are_shown_for_new_branch(self) -> None:
        app = run_settings(self.path)

        self.assertEqual(list(app.exception), [])
        caption = " ".join(item.value for item in app.caption)
        self.assertIn("10:00–22:00", caption)
        self.assertIn("шаг 15 мин", caption)

    @requires_streamlit
    def test_saved_settings_survive_screen_reopen(self) -> None:
        BranchSettingsStore(self.path).save(
            BranchSettings(
                company_id="78021",
                day_start_minutes=9 * 60,
                day_end_minutes=21 * 60,
                slot_step_minutes=30,
            )
        )

        app = run_settings(self.path)

        caption = " ".join(item.value for item in app.caption)
        self.assertIn("09:00–21:00", caption)
        self.assertIn("шаг 30 мин", caption)

    @requires_streamlit
    def test_invalid_range_is_rejected_and_not_saved(self) -> None:
        app = run_settings(self.path)
        set_start_and_submit(app, self.path, "78021", time(hour=22))

        errors = " ".join(item.value for item in app.error)
        self.assertIn("раньше окончания", errors)
        self.assertEqual(
            BranchSettingsStore(self.path).load("78021").day_start,
            "10:00",
        )

    @requires_streamlit
    def test_saving_one_branch_does_not_change_another(self) -> None:
        store = BranchSettingsStore(self.path)
        store.save(
            BranchSettings(
                company_id="20202",
                day_start_minutes=11 * 60,
                day_end_minutes=19 * 60,
                slot_step_minutes=5,
            )
        )

        app = run_settings(self.path)
        set_start_and_submit(app, self.path, "78021", time(hour=8))

        self.assertEqual(store.load("78021").day_start, "08:00")
        other = store.load("20202")
        self.assertEqual(other.day_start, "11:00")
        self.assertEqual(other.day_end, "19:00")
        self.assertEqual(other.slot_step_minutes, 5)


if __name__ == "__main__":
    unittest.main()
