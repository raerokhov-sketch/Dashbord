"""Модель ежедневного отчёта: выручка, загрузка, проблемы, окна, «кого позвать»."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from dashboard.admin_registry import Administrator
from dashboard.analytics import Appointment
from dashboard.daily_report import (
    CALL_CHANNEL_CHOICES,
    CALL_CHANNEL_COLUMN,
    CALL_CHANNEL_LINK_COLUMNS,
    CALL_CHANNEL_LINKS,
    CALL_LINK_COLUMNS,
    CALL_OPEN_COLUMN,
    CALL_OPEN_PROMPT,
    FORECAST_NOT_READY,
    NEXT_ACTIONS,
    NEXT_ACTION_NEW_STATE,
    NO_DATA,
    TELEGRAM_COLUMN,
    build_call_rows,
    build_daily_report,
    build_gantt_rows,
    build_problem_rows,
    build_release_id,
    build_revenue_block,
    build_window_rows,
    call_row_values,
    call_sheet_header,
)
from dashboard.discount_policy import DiscountRule, DiscountRules
from dashboard.gap_hints import DIRECTION_TITLES, STATUS_HINT
from dashboard.load_check import LoadCheck, MinuteInterval, StaffLoadRow
from dashboard.move_check import STATUS_PRELIMINARY, MoveCheck, MoveScenario
from dashboard.records_quality import build_records_quality
from dashboard.service_timings import ServiceCatalog, ServiceTiming
from dashboard.shifts_check import STATE_SHIFT, ShiftInterval, ShiftsCheck, StaffShiftRow
from dashboard.timeline import STATUS_BUSY, STATUS_FREE, STATUS_UNKNOWN
from dashboard.who_to_invite import (
    PRIORITY_DUE,
    STAGE_WARM,
    Invitee,
    WhoToInvite,
    WindowSuggestion,
)

COMPANY = "78021"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 18)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))
ADMIN = Administrator(id="adm-01", name="Иванова Мария")


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def appointment(
    *,
    record_id: str = "1",
    staff_id: str = "11",
    staff_name: str = "Анна",
    day: date = DAY,
    hour: int = 10,
    minutes: float | None = 60,
    revenue: float = 1000.0,
    attendance: int | None = 0,
    client_id: str | None = "4242",
    service_ids: tuple[str, ...] = ("501",),
) -> Appointment:
    return Appointment(
        record_id=record_id,
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=at(day, hour),
        duration_minutes=minutes,
        planned_revenue=revenue,
        service_ids=service_ids,
        service_names=("Стрижка",),
        client_id=client_id,
        service_amounts=tuple(1 for _ in service_ids),
        attendance=attendance,
    )


def shifts(*rows: StaffShiftRow) -> ShiftsCheck:
    return ShiftsCheck(
        company_id=COMPANY,
        timezone_name="Europe/Moscow",
        days=DAYS,
        loaded_at=datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc),
        rows=tuple(rows),
        technical_staff_ids=("1652036",),
        busy_included=True,
        off_day_type_included=True,
    )


def shift_row(
    staff_id: str = "11",
    staff_name: str = "Анна",
    intervals: tuple[tuple[int, int], ...] = ((600, 1200),),
    day: date = DAY,
) -> StaffShiftRow:
    return StaffShiftRow(
        day=day,
        staff_id=staff_id,
        staff_name=staff_name,
        state=STATE_SHIFT,
        intervals=tuple(
            ShiftInterval(start_minutes=start, end_minutes=end)
            for start, end in intervals
        ),
    )


def load_row(
    *,
    day: date = DAY,
    staff_id: str = "11",
    staff_name: str = "Анна",
    free: tuple[tuple[float, float], ...] | None = ((780, 1200),),
    available: float | None = 600,
    occupied: float | None = 180,
    percent: int | None = 30,
    reliable: bool = True,
) -> StaffLoadRow:
    free_minutes = None if free is None else sum(end - start for start, end in free)
    return StaffLoadRow(
        day=day,
        staff_id=staff_id,
        staff_name=staff_name,
        work_intervals=(MinuteInterval(600, 1200),),
        available_minutes=available or 0,
        occupied_minutes=occupied,
        load_percent=percent,
        free_intervals=(
            None if free is None else tuple(MinuteInterval(a, b) for a, b in free)
        ),
        free_minutes=free_minutes,
        breaks_applied=(),
        reliable=reliable,
    )


def load_check(*rows: StaffLoadRow) -> LoadCheck:
    return LoadCheck(
        company_id=COMPANY,
        days=DAYS,
        rows=tuple(rows),
        technical_staff_ids=("1652036",),
        busy_included=True,
    )


def timing_catalog(*items: ServiceTiming) -> ServiceCatalog:
    return ServiceCatalog(
        company_id=COMPANY,
        services_by_staff={},
        timings={(i.company_id, i.staff_id, i.service_id): i for i in items},
        updated_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
        max_age_hours=24,
    )


def timing(staff_id: str, service_id: str, minutes: float) -> ServiceTiming:
    return ServiceTiming(
        company_id=COMPANY,
        staff_id=staff_id,
        service_id=service_id,
        duration_minutes=minutes,
        source="test",
        updated_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
    )


def invitee(
    *,
    client_key: str = "79161234567",
    client_name: str = "Наталья",
    category: str = "Парикмахерский зал",
    stage: str = STAGE_WARM,
    priority: int = PRIORITY_DUE,
) -> Invitee:
    return Invitee(
        client_key=client_key,
        client_name=client_name,
        category=category,
        priority=priority,
        reasons=("Подошёл срок",),
        normative_minutes=60,
        services=("Стрижка",),
        personal=False,
        stage=stage,
        visit_count=5,
    )


def invite_result(*cards: WindowSuggestion) -> WhoToInvite:
    return WhoToInvite(windows=tuple(cards))


def window_card(
    *,
    start: datetime = at(DAY, 10),
    end: datetime = at(DAY, 11),
    staff_id: str = "11",
    staff_name: str = "Антон",
    personal: tuple[Invitee, ...] = (),
    others: tuple[Invitee, ...] = (),
) -> WindowSuggestion:
    return WindowSuggestion(
        company_id=COMPANY,
        staff_id=staff_id,
        staff_name=staff_name,
        staff_status="активный",
        start=start,
        end=end,
        duration_minutes=(end - start).total_seconds() / 60,
        personal=personal,
        others=others,
    )


def rules() -> DiscountRules:
    return DiscountRules(
        hot=DiscountRule(0),
        warm_today=DiscountRule(10),
        warm_later=DiscountRule(0),
        warm_today_max_load_percent=70,
        cold_overload_percent=70,
        cold_overload_discount=DiscountRule(0),
        cold_mid_min_percent=30,
        cold_mid_discount=DiscountRule(15),
        cold_low_discount=DiscountRule(20),
    )


def report_stub(**header: object):
    """Заглушка отчёта: `call_row_values` нужна только шапка выпуска."""
    fields = {"release_id": "DR-1", "task_id": "t", "company_id": COMPANY}
    fields.update(header)
    return type("Stub", (), {"header": type("Header", (), fields)})()


class ReleaseIdTests(unittest.TestCase):
    def test_release_id_has_company_date_and_sequence(self) -> None:
        self.assertEqual(
            build_release_id("78021", DAY), "DR-78021-20261118-01"
        )
        self.assertEqual(
            build_release_id("78021", DAY, sequence=3), "DR-78021-20261118-03"
        )


class RevenueTests(unittest.TestCase):
    def test_cancelled_records_do_not_count_but_are_shown(self) -> None:
        block = build_revenue_block(
            (
                (
                    DAY,
                    [
                        appointment(record_id="1", revenue=1000, attendance=0),
                        appointment(record_id="2", revenue=2000, attendance=2),
                        appointment(record_id="3", revenue=500, attendance=1),
                        appointment(record_id="4", revenue=9000, attendance=-1),
                    ],
                ),
            ),
            work_date=DAY,
        )
        day = block.days[0]

        self.assertEqual(day.records_total, 4)
        self.assertEqual(day.cancelled, 1)
        self.assertEqual(day.active, 3)
        self.assertEqual(day.pending, 1)
        self.assertEqual(day.confirmed, 1)
        self.assertEqual(day.visited, 1)
        self.assertEqual(day.amount, 3500.0)
        self.assertEqual(day.cancelled_amount, 9000.0)
        self.assertEqual(day.forecast, FORECAST_NOT_READY)

    def test_labels_follow_work_date(self) -> None:
        block = build_revenue_block(
            ((DAY, []), (DAY + timedelta(days=1), []), (DAY + timedelta(days=2), [])),
            work_date=DAY,
        )
        self.assertEqual(
            [day.label for day in block.days], ["Сегодня", "Завтра", "Послезавтра"]
        )


class GanttTests(unittest.TestCase):
    def test_master_without_shift_is_unknown_not_free(self) -> None:
        rows = build_gantt_rows(
            day=DAY,
            day_report={
                "date": DAY,
                "work_intervals": None,
                "break_intervals": None,
                "blocked_intervals": None,
                "breaks_complete": False,
                "blocks_complete": False,
            },
            load_check=None,
            window=None,
            appointments=[],
            free_intervals=None,
            staff=[{"staff_id": "12", "name": "Борис"}],
        )

        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].shift_known)
        self.assertTrue(all(cell.status == STATUS_UNKNOWN for cell in rows[0].cells))
        self.assertEqual(rows[0].free_text, "—")

    def test_confirmed_shift_and_free_time_are_shown(self) -> None:
        rows = build_gantt_rows(
            day=DAY,
            day_report={
                "date": DAY,
                "work_intervals": {"11": [(at(DAY, 10), at(DAY, 20))]},
                "break_intervals": {},
                "blocked_intervals": {},
                "breaks_complete": True,
                "blocks_complete": True,
            },
            load_check=load_check(load_row()),
            window=(600, 1200),
            appointments=[appointment(minutes=60)],
            free_intervals={"11": [(at(DAY, 13), at(DAY, 20))]},
            staff=[],
        )

        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].shift_known)
        self.assertEqual(rows[0].load_text, "30%")
        statuses = {cell.status for cell in rows[0].cells}
        self.assertIn(STATUS_BUSY, statuses)
        self.assertIn(STATUS_FREE, statuses)

    def test_technical_master_is_excluded(self) -> None:
        rows = build_gantt_rows(
            day=DAY,
            day_report={
                "date": DAY,
                "work_intervals": {},
                "break_intervals": {},
                "blocked_intervals": {},
                "breaks_complete": True,
                "blocks_complete": True,
            },
            load_check=None,
            window=None,
            appointments=[],
            free_intervals=None,
            staff=[
                {"staff_id": "1652036", "name": "Предварительная запись"},
                {"staff_id": "12", "name": "Борис"},
            ],
        )

        self.assertEqual([row.staff_name for row in rows], ["Борис"])


class ProblemTests(unittest.TestCase):
    def test_defects_and_review_rows_are_listed_with_reasons(self) -> None:
        quality = build_records_quality(
            company_id=COMPANY,
            days=DAYS,
            appointments=[
                appointment(record_id="1", minutes=90, service_ids=("501",)),
                appointment(record_id="2", minutes=30, client_id=None),
            ],
            staff=[{"id": 11, "name": "Анна"}],
            timing_catalog=timing_catalog(timing("11", "501", 60)),
        )
        rows = build_problem_rows(
            quality=quality,
            client_names={"1": "Наталья"},
            explanations={},
        )

        by_id = {row.client_id: row for row in rows}
        self.assertEqual(by_id["4242"].client_name, "Наталья")
        self.assertTrue(by_id["4242"].is_defect)
        self.assertIn("Фактическая длительность", by_id["4242"].reasons_text)
        self.assertEqual(by_id["не указан"].reasons_text, "Нет client_id")

    def test_explanation_does_not_remove_the_reason(self) -> None:
        from dashboard.record_explanations import (
            EXPLAINED,
            RecordExplanation,
            RecordSnapshot,
            snapshot_from_row,
        )

        quality = build_records_quality(
            company_id=COMPANY,
            days=DAYS,
            appointments=[appointment(record_id="1", minutes=90)],
            staff=[{"id": 11, "name": "Анна"}],
            timing_catalog=timing_catalog(timing("11", "501", 60)),
        )
        row = quality.rows[0]
        explanation = RecordExplanation(
            company_id=COMPANY,
            record_id="1",
            text="Опоздание клиента 20 минут",
            status=EXPLAINED,
            snapshot=snapshot_from_row(row),
            created_at="2026-11-18T09:00:00+03:00",
            updated_at="2026-11-18T09:00:00+03:00",
        )
        rows = build_problem_rows(
            quality=quality,
            client_names={},
            explanations={"1": explanation},
        )

        self.assertTrue(rows[0].is_defect)
        self.assertEqual(rows[0].explanation, "Опоздание клиента 20 минут")
        self.assertEqual(rows[0].explanation_status, EXPLAINED)


class WindowTests(unittest.TestCase):
    def test_free_window_without_scenario_has_no_recommendation(self) -> None:
        rows = build_window_rows(
            load_check=load_check(load_row()),
            move_checks=(),
            days=[DAY],
        )

        self.assertTrue(rows)
        self.assertTrue(all(row.kind == "Окно" for row in rows))
        self.assertEqual(rows[0].recommendation, "Рекомендации нет")
        self.assertEqual(rows[0].interval_text, "13:00–20:00")

    def test_existing_scenario_is_marked_preliminary(self) -> None:
        scenario = MoveScenario(
            staff_id="11",
            staff_name="Анна",
            record_id="1",
            appointment_service="Стрижка",
            old_start=at(DAY, 15),
            new_start=at(DAY, 14, 30),
            shift_minutes=-30,
            free_before=(),
            free_after=(),
            target_service_id="501",
            target_service_name="Стрижка",
            target_normative_minutes=30,
            capacity_before=1,
            capacity_after=2,
            capacity_gain=1,
            reason="Освобождается окно",
            scenario_type="Основной сценарий",
            status=STATUS_PRELIMINARY,
        )
        check = MoveCheck(
            company_id=COMPANY,
            day=DAY,
            timezone_name="Europe/Moscow",
            scenarios=(scenario,),
            status=STATUS_PRELIMINARY,
            constraints_confirmed=False,
            technical_staff_ids=(),
            candidates_considered=1,
            excluded_record_ids=(),
        )
        rows = build_window_rows(load_check=None, move_checks=(check,), days=[DAY])

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kind, "Рекомендация переноса")
        self.assertEqual(rows[0].status, STATUS_PRELIMINARY)
        self.assertIn("Освобождается окно", rows[0].recommendation)


class CallRowTests(unittest.TestCase):
    def test_row_uses_full_phone_and_ready_message(self) -> None:
        result = invite_result(
            window_card(
                others=(invitee(),),
            )
        )
        rows = build_call_rows(
            result=result,
            day=DAY,
            company_id=COMPANY,
            rules=rules(),
        )

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.phone, "79161234567")
        self.assertEqual(row.client_name, "Наталья")
        self.assertEqual(row.category, "Парикмахерский зал")
        self.assertEqual(row.stage, "тёплый")
        self.assertEqual(row.segment, "подошёл срок по категории")
        self.assertTrue(row.message)
        self.assertIn(COMPANY, row.row_key)
        self.assertIn("79161234567", row.mark_key)

    def test_rows_are_limited_to_the_report_day(self) -> None:
        result = invite_result(
            window_card(start=at(DAY, 10), end=at(DAY, 11), others=(invitee(),)),
            window_card(
                start=at(DAY + timedelta(days=1), 10),
                end=at(DAY + timedelta(days=1), 11),
                others=(invitee(client_key="79037654321", client_name="Пётр"),),
            ),
        )
        rows = build_call_rows(
            result=result, day=DAY, company_id=COMPANY, rules=rules()
        )

        self.assertEqual([row.client_key for row in rows], ["79161234567"])

    def test_rows_cover_three_horizon_days(self) -> None:
        result = invite_result(
            window_card(start=at(DAY, 10), end=at(DAY, 11), others=(invitee(),)),
            window_card(
                start=at(DAY + timedelta(days=1), 10),
                end=at(DAY + timedelta(days=1), 11),
                others=(invitee(client_key="79037654321", client_name="Пётр"),),
            ),
            window_card(
                start=at(DAY + timedelta(days=2), 10),
                end=at(DAY + timedelta(days=2), 11),
                others=(invitee(client_key="79037654322", client_name="Ольга"),),
            ),
            window_card(
                start=at(DAY + timedelta(days=3), 10),
                end=at(DAY + timedelta(days=3), 11),
                others=(invitee(client_key="79037654323", client_name="Иван"),),
            ),
        )
        days = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))

        rows = build_call_rows(
            result=result,
            day=DAY,
            company_id=COMPANY,
            rules=rules(),
            days=days,
        )

        self.assertEqual(
            [row.client_key for row in rows],
            ["79161234567", "79037654321", "79037654322"],
        )
        self.assertEqual({row.window_start.date() for row in rows}, set(days))

    def test_admin_columns_are_empty_in_the_release(self) -> None:
        result = invite_result(window_card(others=(invitee(),)))
        rows = build_call_rows(
            result=result, day=DAY, company_id=COMPANY, rules=rules()
        )
        report_stub = type(
            "Stub",
            (),
            {"header": type("Header", (), {"release_id": "DR-1", "task_id": "t", "company_id": COMPANY})()},
        )()
        values = call_row_values(report_stub, rows[0])

        self.assertEqual(values["Канал"], "")
        self.assertEqual(values["Следующее действие"], "")
        self.assertEqual(values["Когда перезвонить"], "")
        self.assertEqual(values["Комментарий"], "")
        self.assertNotIn("Как связались", values)
        self.assertEqual(values["release_id"], "DR-1")
        self.assertEqual(values["schema_version"], 1)

    def test_sheet_header_keeps_system_admin_and_technical_columns(self) -> None:
        header = call_sheet_header()
        for name in (
            "Клиент",
            "Телефон",
            "Сообщение клиенту",
            "Категория",
            "Стадия",
            "Следующее действие",
            "Когда перезвонить",
            "Комментарий",
            "release_id",
            "task_id",
            "row_key",
            "mark_key",
        ):
            self.assertIn(name, header)
        # Отдельного столбца «Как связались» больше нет: канал один — «Канал».
        self.assertNotIn("Как связались", header)

    def test_link_columns_stand_next_to_the_phone(self) -> None:
        header = list(call_sheet_header())

        self.assertEqual(
            header[:12],
            [
                "№",
                "Клиент",
                "Телефон",
                CALL_CHANNEL_COLUMN,
                CALL_OPEN_COLUMN,
                *CALL_LINK_COLUMNS,
                "Сообщение клиенту",
                "Следующее действие",
                "Когда перезвонить",
            ],
        )
        # «Следующее действие» и «Когда перезвонить» — сразу после сообщения,
        # остальные столбцы в прежнем порядке.
        self.assertEqual(
            header[12:18],
            ["Категория", "Стадия", "Сегмент", "Мастер", "Окно", "Комментарий"],
        )
        self.assertEqual(header[18], "release_id")
        self.assertEqual(header[-1], "schema_version")
        self.assertEqual(len(header), 31)

    def test_channel_column_is_empty_and_open_is_the_prompt(self) -> None:
        result = invite_result(window_card(others=(invitee(),)))
        rows = build_call_rows(
            result=result, day=DAY, company_id=COMPANY, rules=rules()
        )

        values = call_row_values(report_stub(), rows[0])

        self.assertEqual(values[CALL_CHANNEL_COLUMN], "")
        self.assertEqual(values[CALL_OPEN_COLUMN], CALL_OPEN_PROMPT)

    def test_channel_choices_match_the_hidden_link_columns(self) -> None:
        header = list(call_sheet_header())

        self.assertEqual(
            CALL_CHANNEL_CHOICES,
            ("Звонок", "WhatsApp", "Telegram", "MAX", "SMS"),
        )
        self.assertEqual(
            CALL_CHANNEL_LINK_COLUMNS,
            tuple(column for _, column in CALL_CHANNEL_LINKS),
        )
        linked = {name for name, _ in CALL_CHANNEL_LINKS}
        self.assertTrue(linked <= set(CALL_CHANNEL_CHOICES))
        for name in CALL_CHANNEL_LINK_COLUMNS:
            self.assertIn(name, header)
        # Канал без ссылки (MAX) список не ломает: он в выборе, но не в ссылках.
        self.assertIn("MAX", CALL_CHANNEL_CHOICES)
        self.assertNotIn("MAX", linked)

    def test_row_links_are_built_from_phone_and_message(self) -> None:
        result = invite_result(window_card(others=(invitee(),)))
        rows = build_call_rows(
            result=result, day=DAY, company_id=COMPANY, rules=rules()
        )
        row = rows[0]

        values = call_row_values(report_stub(), row)

        self.assertEqual(values["Телефон"], "79161234567")
        self.assertEqual(values["Позвонить"], "tel:+79161234567")
        self.assertEqual(values[TELEGRAM_COLUMN], "https://t.me/+79161234567")
        self.assertEqual(
            values["WhatsApp"],
            "https://wa.me/79161234567?text=" + quote(row.message, safe=""),
        )
        self.assertEqual(
            values["SMS"],
            "sms:+79161234567?&body=" + quote(row.message, safe=""),
        )
        self.assertEqual(values["Сообщение клиенту"], row.message)

    def test_empty_phone_gives_empty_links(self) -> None:
        result = invite_result(window_card(others=(invitee(),)))
        rows = build_call_rows(
            result=result, day=DAY, company_id=COMPANY, rules=rules()
        )
        row = replace(rows[0], client_key="", message="")

        values = call_row_values(report_stub(), row)

        self.assertEqual(values["Телефон"], "")
        for name in CALL_LINK_COLUMNS:
            self.assertEqual(values[name], "", name)
        self.assertEqual(values["Сообщение клиенту"], "")


class SelectionListsTests(unittest.TestCase):
    def test_contact_choices_match_the_agreed_short_lists(self) -> None:
        self.assertEqual(
            CALL_CHANNEL_CHOICES,
            ("Звонок", "WhatsApp", "Telegram", "MAX", "SMS"),
        )
        self.assertEqual(
            NEXT_ACTIONS,
            ("Перезвонить клиенту", "Клиент перезвонит сам", "Не беспокоить"),
        )
        self.assertEqual(NEXT_ACTION_NEW_STATE, "Клиент перезвонит сам")


class FullReportTests(unittest.TestCase):
    def _report(self, **overrides):
        report_three_days = [
            {
                "date": DAY,
                "company_id": COMPANY,
                "appointments": [appointment()],
                "staff": [{"staff_id": "11", "name": "Анна"}],
                "work_intervals": {"11": [(at(DAY, 10), at(DAY, 20))]},
                "break_intervals": {},
                "blocked_intervals": {},
                "breaks_complete": True,
                "blocks_complete": True,
            },
            {
                "date": DAY + timedelta(days=1),
                "company_id": COMPANY,
                "appointments": [],
                "staff": [],
                "work_intervals": None,
                "break_intervals": None,
                "blocked_intervals": None,
                "breaks_complete": False,
                "blocks_complete": False,
            },
            {
                "date": DAY + timedelta(days=2),
                "company_id": COMPANY,
                "appointments": [],
                "staff": [],
                "work_intervals": None,
                "break_intervals": None,
                "blocked_intervals": None,
                "breaks_complete": False,
                "blocks_complete": False,
            },
        ]
        kwargs = dict(
            company_id=COMPANY,
            company_title="Точка красоты",
            work_date=DAY,
            administrator=ADMIN,
            report=report_three_days,
            shifts=shifts(shift_row()),
            load_check=load_check(load_row()),
            quality=build_records_quality(
                company_id=COMPANY,
                days=DAYS,
                appointments=[appointment()],
                staff=[{"id": 11, "name": "Анна"}],
                timing_catalog=timing_catalog(timing("11", "501", 60)),
            ),
            result=invite_result(window_card(others=(invitee(),))),
            store=None,
            rules=rules(),
            branch_settings=None,
            now=at(DAY, 12),
            task_id="daily-report-78021-20261118",
        )
        kwargs.update(overrides)
        return build_daily_report(**kwargs)

    def test_header_is_filled_once(self) -> None:
        report = self._report()

        self.assertEqual(report.header.admin_title, "Иванова Мария")
        self.assertEqual(report.header.work_date_text, "18.11.2026")
        self.assertEqual(report.header.release_id, "DR-78021-20261118-01")
        self.assertEqual(report.header.task_id, "daily-report-78021-20261118")
        self.assertEqual(report.days, DAYS)

    def test_empty_report_data_is_rejected(self) -> None:
        from dashboard.daily_report import DailyReportError

        with self.assertRaises(DailyReportError):
            self._report(report=[])


if __name__ == "__main__":
    unittest.main()
