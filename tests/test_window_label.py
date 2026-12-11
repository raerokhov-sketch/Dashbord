"""Подписи окон: полночь — ключ очереди дня, а не время «00:00»."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from dashboard.window_label import (
    DAY_START_TEXT,
    is_day_start,
    message_label,
    window_label,
)

TZ = timezone.utc


def moment(hour: int, minute: int = 0, day: int = 10) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


class WindowLabelTests(unittest.TestCase):
    def test_midnight_is_day_queue(self) -> None:
        self.assertTrue(is_day_start(moment(0)))
        self.assertFalse(is_day_start(moment(0, 15)))
        self.assertEqual(DAY_START_TEXT, "(на день)")

    def test_window_label(self) -> None:
        self.assertEqual(window_label(moment(0)), "10.12.2026 (на день)")
        self.assertEqual(window_label(moment(16, 30)), "10.12.2026 16:30")
        self.assertEqual(window_label(moment(16, 30), with_year=False), "10.12 16:30")
        self.assertEqual(window_label(moment(0), with_year=False), "10.12 (на день)")

    def test_message_label(self) -> None:
        self.assertEqual(message_label(moment(0)), "10.12 (на день)")
        self.assertEqual(message_label(moment(16, 30)), "10.12 в 16:30")
        self.assertEqual(
            message_label(moment(16, 30), with_year=True), "10.12.2026 в 16:30"
        )

    def test_never_prints_midnight_as_time(self) -> None:
        for label in (
            window_label(moment(0)),
            message_label(moment(0)),
        ):
            self.assertNotIn("00:00", label)

    def test_unknown_value_is_not_invented(self) -> None:
        self.assertEqual(window_label(None), "")
        self.assertEqual(window_label("10.12"), "10.12")
        self.assertEqual(message_label(None), "")
        self.assertEqual(message_label("10.12"), "10.12")


if __name__ == "__main__":
    unittest.main()
