from __future__ import annotations

import unittest
from datetime import date

from dashboard.shifts_check import (
    STATE_DAY_OFF,
    STATE_SHIFT,
    STATE_UNKNOWN,
    ShiftsCheck,
    build_shifts_check,
    select_feed_shifts,
)

COMPANY = "78021"
TZ = "Europe/Moscow"
DAY = date(2026, 10, 31)

STAFF = [
    {"id": 11, "name": "Анна"},
    {"id": 12, "name": "Борис"},
    {"id": 13, "name": "Вера"},
    {"id": 1652036, "name": "Предварительная запись"},
]


def build(schedule_rows, days=(DAY,)):
    return build_shifts_check(
        company_id=COMPANY,
        days=days,
        staff=STAFF,
        schedule_rows=schedule_rows,
        timezone_name=TZ,
    )


def row(staff_id: int, slots, busy=None, day: str = "2026-10-31"):
    payload = {
        "staff_id": staff_id,
        "date": day,
        "slots": [{"from": start, "to": end} for start, end in slots],
    }
    if busy is not None:
        payload["busy_intervals"] = busy
    return payload


def selection(check: ShiftsCheck | None, error: str | None = None):
    return select_feed_shifts(day=DAY, shifts=check, staff=STAFF, error=error)


class FeedStaffOptionsTests(unittest.TestCase):
    """Состав ленты и выбора мастеров на уровне app.py."""

    def options(
        self,
        feed_staff_ids,
        hidden=(),
        direction_map=None,
        direction="Все направления",
    ):
        from dashboard.app import _feed_staff_options

        return _feed_staff_options(
            [{"staff_id": "11", "name": "Анна"},
             {"staff_id": "12", "name": "Борис"},
             {"staff_id": "1652036", "name": "Предварительная запись"}],
            feed_staff_ids,
            hidden,
            direction_map or {},
            direction,
        )

    def test_only_staff_with_confirmed_shift_is_offered(self) -> None:
        options = self.options({"11"})

        self.assertEqual([item["staff_id"] for item in options], ["11"])

    def test_staff_without_confirmed_shift_is_not_offered(self) -> None:
        options = self.options({"11"})

        self.assertNotIn("12", [item["staff_id"] for item in options])

    def test_technical_staff_is_hidden_even_with_a_shift(self) -> None:
        options = self.options({"11", "1652036"}, hidden={"1652036"})

        self.assertEqual([item["staff_id"] for item in options], ["11"])

    def test_direction_filter_is_still_applied(self) -> None:
        options = self.options(
            {"11", "12"},
            direction_map={"12": {"маникюр"}},
            direction="маникюр",
        )

        self.assertEqual([item["staff_id"] for item in options], ["12"])


class FeedShiftSelectionTests(unittest.TestCase):
    def test_staff_with_shift_is_visible_without_any_records(self) -> None:
        # Полностью пустой busy_intervals = смена без записей.
        check = build(
            [
                row(11, [("10:00", "20:00")], busy=[]),
                row(12, [("10:00", "20:00")], busy=[]),
                row(13, [("10:00", "20:00")], busy=[]),
            ]
        )
        feed = selection(check)

        self.assertEqual(feed.staff_ids, ("11", "12", "13"))
        self.assertTrue(feed.shifts_known)
        self.assertIsNone(feed.message)

    def test_fully_booked_shift_is_still_visible(self) -> None:
        check = build(
            [
                row(
                    11,
                    [("10:00", "12:00")],
                    busy=[
                        {"entity_type": "record", "entity_id": 1,
                         "from": "10:00:00", "to": "11:00:00"},
                        {"entity_type": "record", "entity_id": 2,
                         "from": "11:00:00", "to": "12:00:00"},
                    ],
                )
            ]
        )
        feed = selection(check)

        self.assertEqual(feed.staff_ids, ("11",))

    def test_staff_without_confirmed_shift_is_not_in_feed(self) -> None:
        # У Бориса (12) строки нет, у Веры (13) строка без интервалов.
        check = build([row(11, [("10:00", "20:00")]), row(13, [])])
        feed = selection(check)

        self.assertEqual(feed.staff_ids, ("11",))
        self.assertEqual(feed.unknown_staff_ids, ("12",))
        self.assertEqual(feed.day_off_staff_ids, ("13",))

    def test_technical_staff_is_hidden_from_feed(self) -> None:
        check = build(
            [
                row(11, [("10:00", "20:00")]),
                row(1652036, [("10:00", "22:00")]),
            ]
        )
        feed = selection(check)

        self.assertEqual(feed.staff_ids, ("11",))
        self.assertNotIn("1652036", feed.staff_ids)
        self.assertEqual(feed.technical_staff_ids, ("1652036",))

    def test_unknown_shift_is_reported_and_not_called_day_off(self) -> None:
        check = build([row(11, [("10:00", "20:00")])])
        feed = selection(check)

        self.assertIn("12", feed.unknown_staff_ids)
        self.assertIn("13", feed.unknown_staff_ids)
        self.assertIn("Неизвестные данные о смене", feed.message or "")
        self.assertIn("не подтверждённый выходной", feed.message or "")
        # Выходной только у явной строки без интервалов.
        self.assertEqual(feed.day_off_staff_ids, ())

    def test_load_error_is_explicit_and_feed_keeps_previous_staff(self) -> None:
        feed = selection(None, error="HTTP 500 при запросе /staff/schedule")

        self.assertFalse(feed.shifts_known)
        self.assertEqual(feed.message, "HTTP 500 при запросе /staff/schedule")
        # Состав ленты не обнуляется: неизвестность показывается отдельно и не
        # выдаётся за «никто не работает».
        self.assertEqual(set(feed.staff_ids), {"11", "12", "13"})

    def test_missing_shifts_without_error_uses_explicit_message(self) -> None:
        feed = selection(None)

        self.assertFalse(feed.shifts_known)
        self.assertEqual(set(feed.staff_ids), {"11", "12", "13"})
        self.assertIn("не загружен", feed.message or "")
        self.assertIn("не считаются", feed.message or "")

    def test_requested_day_outside_window_is_unknown_not_day_off(self) -> None:
        check = build([row(11, [("10:00", "20:00")])])
        feed = select_feed_shifts(
            day=date(2026, 11, 5),
            shifts=check,
            staff=STAFF,
        )

        self.assertFalse(feed.shifts_known)
        self.assertEqual(feed.day_off_staff_ids, ())
        self.assertEqual(feed.confirmed_staff_ids, ())
        self.assertIn("не получен", feed.message or "")

    def test_day_off_staff_is_not_put_into_feed(self) -> None:
        check = build([row(13, [], busy=[])])
        feed = selection(check)

        self.assertEqual(feed.staff_ids, ())
        self.assertEqual(feed.day_off_staff_ids, ("13",))
        # Выходной подтверждён ответом, но это не «нет данных».
        self.assertIn("11", feed.unknown_staff_ids)
        self.assertNotIn("13", feed.unknown_staff_ids)

    def test_staff_ids_coming_from_shift_only_are_not_in_selection(self) -> None:
        # Смена есть у сотрудника вне списка staff, но технический мастер
        # по-прежнему исключён.
        check = build([row(999, [("10:00", "20:00")])])
        feed = selection(check)

        self.assertEqual(feed.staff_ids, ("999",))


if __name__ == "__main__":
    unittest.main()
