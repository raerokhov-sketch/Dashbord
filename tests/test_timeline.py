"""Лента дня и ежедневный отчёт считают статусы клеток одинаково.

Тест держит вынос логики из `dashboard/app.py` в `dashboard/timeline.py`:
если правила статусов в ленте изменятся, а отчёт или общий модуль — нет,
тест упадёт.
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from dashboard.app import _timeline_html
from dashboard.timeline import (
    STATUS_BLOCKED,
    STATUS_BREAK,
    STATUS_BUSY,
    STATUS_FREE,
    STATUS_OFF,
    STATUS_UNKNOWN,
    TIMELINE_STEP_MINUTES,
    format_minutes_span,
    free_intervals_by_staff,
    timeline_cells,
    timeline_hour_labels,
    timeline_window,
    timeline_window_cells,
)

TZ = ZoneInfo("Europe/Moscow")
DAY = date(2026, 11, 18)


class _Appointment:
    def __init__(self, staff_id: str, starts_at: datetime, minutes: float | None) -> None:
        self.staff_id = staff_id
        self.starts_at = starts_at
        self.duration_minutes = minutes

    @property
    def ends_at(self) -> datetime | None:
        if self.duration_minutes is None:
            return None
        return self.starts_at + timedelta(minutes=self.duration_minutes)


class _Slot:
    def __init__(
        self,
        staff_id: str,
        service_id: str,
        starts_at: datetime,
        minutes: float,
    ) -> None:
        self.staff_id = staff_id
        self.service_id = service_id
        self.starts_at = starts_at
        self.duration_minutes = minutes
        self.start_is_allowed = True
        self.service_available = True
        self.buffer_before_minutes = 0
        self.buffer_after_minutes = 0
        self.resource_constraints_satisfied = True


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(DAY.year, DAY.month, DAY.day, hour, minute, tzinfo=TZ)


def day_report() -> dict:
    return {
        "date": DAY,
        "work_intervals": {"11": [(at(10), at(14)), (at(15), at(20))]},
        "break_intervals": {"11": [(at(12), at(12, 30))]},
        "blocked_intervals": {"11": [(at(16), at(16, 30))]},
        "breaks_complete": True,
        "blocks_complete": True,
    }


def free_intervals() -> dict:
    return {
        "11": [
            (at(11), at(12)),
            (at(15), at(20)),
        ]
    }


class WindowBehaviourTests(unittest.TestCase):
    def test_invalid_window_falls_back_to_full_day(self) -> None:
        self.assertEqual(timeline_window((1320, 600)), (0, 1440))
        self.assertEqual(timeline_window(None), (0, 1440))
        self.assertEqual(timeline_window((600, 1320)), (600, 1320))

    def test_cells_round_up_and_keep_minimum_one(self) -> None:
        self.assertEqual(timeline_cells(600, 1320), 24)
        self.assertEqual(timeline_cells(600, 610), 1)

    def test_hour_labels_cover_the_window(self) -> None:
        labels = timeline_hour_labels((600, 1320))
        self.assertEqual(labels[0], (1, 10))
        self.assertEqual(labels[-1][1], 21)


class StatusTests(unittest.TestCase):
    def test_appointment_beats_shift_and_break(self) -> None:
        cells = timeline_window_cells(
            "11",
            day_report(),
            [_Appointment("11", at(12), 30)],
            free_intervals(),
            [],
            None,
            {"11": [(600, 1200)]},
        )
        # 12:00–12:30 объявлено и перерывом, и записью: запись главнее.
        index = (12 * 60) // TIMELINE_STEP_MINUTES
        self.assertEqual(cells[index].status, STATUS_BUSY)

    def test_free_outside_shift_is_off(self) -> None:
        cells = timeline_window_cells(
            "11",
            day_report(),
            [],
            free_intervals(),
            [],
            None,
            {"11": [(600, 720)]},
        )
        last = cells[-1]
        self.assertEqual(last.status, STATUS_OFF)

    def test_break_and_blocked_are_separate_statuses(self) -> None:
        cells = timeline_window_cells(
            "11",
            day_report(),
            [],
            {},
            [],
            None,
            {"11": [(600, 1200)]},
        )
        by_start = {cell.start_minutes: cell.status for cell in cells}
        self.assertEqual(by_start[720], STATUS_BREAK)
        self.assertEqual(by_start[960], STATUS_BLOCKED)

    def test_missing_limits_stay_unknown_never_free(self) -> None:
        report = day_report()
        report["break_intervals"] = None
        report["breaks_complete"] = False
        cells = timeline_window_cells(
            "11",
            report,
            [],
            {"11": [(at(10), at(20))]},
            [],
            None,
            {"11": [(600, 1200)]},
        )
        statuses = {cell.status for cell in cells}
        self.assertIn(STATUS_UNKNOWN, statuses)
        self.assertNotIn(STATUS_FREE, statuses)
        unknown = next(cell for cell in cells if cell.status == STATUS_UNKNOWN)
        self.assertIn("Нет данных об ограничениях", unknown.title)

    def test_unknown_shift_row_is_not_free(self) -> None:
        cells = timeline_window_cells(
            "99",
            day_report(),
            [],
            {"99": [(at(10), at(20))]},
            [],
            None,
            None,
        )
        self.assertTrue(all(cell.status == STATUS_UNKNOWN for cell in cells))

    def test_target_service_marks_free_cell(self) -> None:
        cells = timeline_window_cells(
            "11",
            day_report(),
            [],
            free_intervals(),
            [_Slot("11", "501", at(17), 60)],
            "501",
            {"11": [(600, 1200)]},
        )
        highlighted = [cell for cell in cells if cell.highlighted]
        self.assertEqual(len(highlighted), 1)
        self.assertEqual(highlighted[0].status, STATUS_FREE)
        self.assertIn("Подходит для выбранной услуги", highlighted[0].title)


class ParityWithFeedTests(unittest.TestCase):
    """HTML ленты строится из тех же клеток: статусы и число клеток совпадают."""

    def html_and_cells(self, **kwargs):
        html = _timeline_html(**kwargs)
        cells = timeline_window_cells(
            kwargs["staff_id"],
            kwargs["day_report"],
            kwargs["appointments"],
            kwargs.get("free_intervals"),
            kwargs.get("target_slots") or [],
            kwargs.get("target_service_id"),
            kwargs.get("display_shift_minutes"),
            kwargs.get("window"),
        )
        return html, cells

    def test_cell_count_matches_feed(self) -> None:
        html, cells = self.html_and_cells(
            staff_id="11",
            day_report=day_report(),
            appointments=[_Appointment("11", at(10), 60)],
            free_intervals=free_intervals(),
            target_slots=[],
            target_service_id=None,
            display_shift_minutes={"11": [(600, 1200)]},
        )
        self.assertEqual(html.count('class="timeline-cell'), len(cells))

    def test_statuses_in_html_match_cells(self) -> None:
        html, cells = self.html_and_cells(
            staff_id="11",
            day_report=day_report(),
            appointments=[_Appointment("11", at(10), 60)],
            free_intervals=free_intervals(),
            target_slots=[],
            target_service_id=None,
            display_shift_minutes={"11": [(600, 1200)]},
        )
        for cell in cells:
            self.assertIn(f"timeline-cell {cell.status}", html)

    def test_highlighted_cell_gets_target_class(self) -> None:
        html, cells = self.html_and_cells(
            staff_id="11",
            day_report=day_report(),
            appointments=[],
            free_intervals=free_intervals(),
            target_slots=[_Slot("11", "501", at(17), 60)],
            target_service_id="501",
            display_shift_minutes={"11": [(600, 1200)]},
        )
        self.assertIn("timeline-cell free target", html)
        self.assertTrue(any(cell.highlighted for cell in cells))

    def test_window_limits_cells_in_feed(self) -> None:
        html, cells = self.html_and_cells(
            staff_id="11",
            day_report=day_report(),
            appointments=[],
            free_intervals=free_intervals(),
            target_slots=[],
            target_service_id=None,
            display_shift_minutes={"11": [(600, 1200)]},
            window=(600, 780),
        )
        self.assertEqual(len(cells), 6)
        self.assertNotIn("15:00–15:30", html)


class FreeIntervalGroupingTests(unittest.TestCase):
    def test_consecutive_free_cells_merge(self) -> None:
        cells = timeline_window_cells(
            "11",
            day_report(),
            [],
            free_intervals(),
            [],
            None,
            {"11": [(600, 1200)]},
        )
        spans = free_intervals_by_staff(cells)
        self.assertTrue(spans)
        for start, end in spans:
            self.assertLess(start, end)

    def test_format_minutes_span(self) -> None:
        self.assertEqual(format_minutes_span(600, 720), "10:00–12:00")
        self.assertEqual(format_minutes_span(0, 1440), "00:00–24:00")


if __name__ == "__main__":
    unittest.main()
