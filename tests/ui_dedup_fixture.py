"""Окна-дубли для экранного теста «Кого позвать» (только тесты)."""

from __future__ import annotations

from datetime import date

from dashboard.load_check import LoadCheck, MinuteInterval, StaffLoadRow

COMPANY = "78021"

# Одна смена, но два свободных интервала начинаются в одно время: подбор
# строит из них два окна с одинаковыми «мастер + начало», а значит и с
# одинаковыми ключами виджетов.
ROWS = (
    StaffLoadRow(
        day=date(2026, 11, 11),
        staff_id="11",
        staff_name="Анна",
        work_intervals=(MinuteInterval(600, 1200),),
        available_minutes=600.0,
        occupied_minutes=120.0,
        load_percent=20,
        free_intervals=(MinuteInterval(600, 720),),
        free_minutes=120.0,
        breaks_applied=(),
        reliable=True,
    ),
    StaffLoadRow(
        day=date(2026, 11, 11),
        staff_id="11",
        staff_name="Анна",
        work_intervals=(MinuteInterval(600, 1200),),
        available_minutes=600.0,
        occupied_minutes=60.0,
        load_percent=10,
        free_intervals=(MinuteInterval(600, 780),),
        free_minutes=180.0,
        breaks_applied=(),
        reliable=True,
    ),
)

load_check = LoadCheck(
    company_id=COMPANY,
    days=(date(2026, 11, 11),),
    rows=ROWS,
    technical_staff_ids=(),
    busy_included=True,
)
