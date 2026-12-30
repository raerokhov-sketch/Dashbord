"""XLSX ежедневного отчёта: два листа, защиты, списки, скрытые техколонки."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from dashboard.admin_registry import Administrator
from dashboard.analytics import Appointment
from dashboard.daily_report import (
    CALL_ADMIN_COLUMNS,
    CALL_CHANNEL_CHOICES,
    CALL_CHANNEL_COLUMN,
    CALL_TECHNICAL_COLUMNS,
    GanttRow,
    NO_DATA,
    build_daily_report,
    call_sheet_header,
)
from dashboard.daily_report_xlsx import (
    CALL_SHEET,
    GANTT_WINDOWS_CHART_TITLE,
    PROBLEM_COLOR,
    SUMMARY_COLUMN_WIDTHS,
    SUMMARY_SHEET,
    write_daily_report_xlsx,
)
from dashboard.discount_policy import DiscountRule, DiscountRules
from dashboard.load_check import LoadCheck, MinuteInterval, StaffLoadRow
from dashboard.move_check import STATUS_PRELIMINARY, MoveCheck, MoveScenario
from dashboard.records_quality import build_records_quality
from dashboard.service_timings import ServiceCatalog, ServiceTiming
from dashboard.shifts_check import STATE_SHIFT, ShiftInterval, ShiftsCheck, StaffShiftRow
from dashboard.who_to_invite import Invitee, WhoToInvite, WindowSuggestion

COMPANY = "78021"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 18)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))
ADMIN = Administrator(id="adm-01", name="Иванова Мария")


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def _appointment(**overrides) -> Appointment:
    values = dict(
        record_id="1",
        staff_id="11",
        staff_name="Анна",
        starts_at=at(DAY, 10),
        duration_minutes=90,
        planned_revenue=1500.0,
        service_ids=("501",),
        service_names=("Стрижка",),
        client_id=None,
        service_amounts=(1,),
        attendance=0,
    )
    values.update(overrides)
    return Appointment(**values)


def _report():
    three_days = [
        {
            "date": DAY,
            "company_id": COMPANY,
            "appointments": [_appointment(record_id="1", attendance=0)],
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
    shifts = ShiftsCheck(
        company_id=COMPANY,
        timezone_name="Europe/Moscow",
        days=DAYS,
        loaded_at=datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc),
        rows=(
            StaffShiftRow(
                day=DAY,
                staff_id="11",
                staff_name="Анна",
                state=STATE_SHIFT,
                intervals=(ShiftInterval(600, 1200),),
            ),
        ),
        technical_staff_ids=("1652036",),
        busy_included=True,
        off_day_type_included=True,
    )
    load = LoadCheck(
        company_id=COMPANY,
        days=DAYS,
        rows=(
            StaffLoadRow(
                day=DAY,
                staff_id="11",
                staff_name="Анна",
                work_intervals=(MinuteInterval(600, 1200),),
                available_minutes=600,
                occupied_minutes=180,
                load_percent=30,
                free_intervals=(MinuteInterval(780, 1200),),
                free_minutes=420,
                breaks_applied=(),
                reliable=True,
            ),
        ),
        technical_staff_ids=("1652036",),
        busy_included=True,
    )
    catalog = ServiceCatalog(
        company_id=COMPANY,
        services_by_staff={},
        timings={
            (COMPANY, "11", "501"): ServiceTiming(
                company_id=COMPANY,
                staff_id="11",
                service_id="501",
                duration_minutes=60,
                source="test",
                updated_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
            )
        },
        updated_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
        max_age_hours=24,
    )
    quality = build_records_quality(
        company_id=COMPANY,
        days=DAYS,
        appointments=[_appointment(record_id="1", duration_minutes=90, client_id=None)],
        staff=[{"id": 11, "name": "Анна"}],
        timing_catalog=catalog,
    )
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
    move = MoveCheck(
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
    result = WhoToInvite(
        windows=(
            WindowSuggestion(
                company_id=COMPANY,
                staff_id="11",
                staff_name="Антон",
                staff_status="активный",
                start=at(DAY, 10),
                end=at(DAY, 11),
                duration_minutes=60,
                others=(
                    Invitee(
                        client_key="79161234567",
                        client_name="Наталья",
                        category="Парикмахерский зал",
                        priority=3,
                        reasons=("Подошёл срок",),
                        normative_minutes=60,
                        services=("Стрижка",),
                        personal=False,
                        stage="тёплый",
                        visit_count=5,
                    ),
                ),
            ),
        )
    )
    rules = DiscountRules(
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
    from dashboard.branch_config import BranchConfig

    return build_daily_report(
        company_id=COMPANY,
        company_title="Точка красоты",
        work_date=DAY,
        administrator=ADMIN,
        report=three_days,
        shifts=shifts,
        load_check=load,
        quality=quality,
        result=result,
        store=None,
        rules=rules,
        move_checks=(move,),
        branch_settings=None,
        branch=BranchConfig(
            company_id=COMPANY,
            address="Москва, Профсоюзная ул., д.118",
            online_booking_url="https://n763416.yclients.ru",
        ),
        explanations={},
        now=at(DAY, 12),
        task_id="daily-report-78021-20261118",
    )


class WorkbookStructureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.path = Path(self._temp.name) / "report.xlsx"
        write_daily_report_xlsx(
            _report(),
            self.path,
            administrators=(
                ADMIN,
                Administrator(id="adm-02", name="Петрова Ольга"),
            ),
        )
        self.workbook = load_workbook(self.path)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _call_sheet(self):
        return self.workbook[CALL_SHEET]

    def _header_row(self) -> int:
        expected = call_sheet_header()
        for row in self._call_sheet().iter_rows():
            values = tuple(cell.value for cell in row[: len(expected)])
            if values == expected:
                return row[0].row
        raise AssertionError("Строка заголовков листа «Кого позвать» не найдена")

    def _call_row(self, offset: int = 1) -> dict:
        calls = self._call_sheet()
        header_index = self._header_row()
        header = list(
            next(
                calls.iter_rows(
                    min_row=header_index, max_row=header_index, values_only=True
                )
            )
        )
        values = list(
            next(
                calls.iter_rows(
                    min_row=header_index + offset,
                    max_row=header_index + offset,
                    values_only=True,
                )
            )
        )
        return dict(zip(header, values))

    def test_sheet_names_and_order(self) -> None:
        self.assertEqual(self.workbook.sheetnames, [SUMMARY_SHEET, CALL_SHEET])

    def test_header_is_written_once_on_summary(self) -> None:
        summary = self.workbook[SUMMARY_SHEET]
        values = [cell.value for row in summary.iter_rows() for cell in row]
        self.assertIn("Дата работы", values)
        self.assertIn("Администратор", values)
        text = " ".join(str(value) for value in values if value)
        self.assertIn("Иванова Мария", text)
        self.assertIn("18.11.2026", text)
        self.assertNotIn("Дата работы", self._call_values())
        # B2:B5 — без переноса, чтобы строки шапки были одной высоты.
        for row in range(2, 6):
            self.assertFalse(
                summary.cell(row=row, column=2).alignment.wrap_text,
                f"B{row}: перенос текста должен быть отключён",
            )

    def test_revenue_block_has_three_days_and_no_forecast_value(self) -> None:
        summary = self.workbook[SUMMARY_SHEET]
        rows = list(summary.iter_rows(values_only=True))
        header_index = next(
            index
            for index, row in enumerate(rows)
            if row and row[0] == "День" and "Прогноз выручки" in row
        )
        header = rows[header_index]
        data = rows[header_index + 1: header_index + 4]
        self.assertEqual([row[0] for row in data], ["Сегодня", "Завтра", "Послезавтра"])
        forecast_column = header.index("Прогноз выручки")
        self.assertTrue(all(row[forecast_column] == "не готов" for row in data))

    def test_problem_and_window_blocks_are_present(self) -> None:
        text = " ".join(
            str(cell.value)
            for row in self.workbook[SUMMARY_SHEET].iter_rows()
            for cell in row
            if cell.value
        )
        self.assertIn("Проблемные записи", text)
        self.assertIn("Переносы", text)
        self.assertIn("Предварительный", text)
        # Свободные окна без действия в отчёт не попадают.
        self.assertNotIn("Рекомендации нет", text)
        self.assertNotIn("Сценарий переноса есть ниже", text)

    def test_charts_are_attached_to_summary(self) -> None:
        charts = getattr(self.workbook[SUMMARY_SHEET], "_charts", [])
        self.assertEqual(len(charts), 2)
        timeline = next(chart for chart in charts if chart.type == "bar")
        load_chart = next(chart for chart in charts if chart.type == "col")
        # Полосовая — окна мастера по времени: по серии на получасовой слот.
        self.assertEqual(timeline.grouping, "stacked")
        self.assertGreater(len(timeline.series), 1)
        # Столбчатая — загрузка за день: одна серия и один столбец на мастера.
        self.assertEqual(load_chart.grouping, "clustered")
        self.assertEqual(len(load_chart.series), 1)
        # Источник данных — скрытые столбцы: без этого Excel не рисует диаграмму.
        self.assertFalse(load_chart.visible_cells_only)
        self.assertFalse(timeline.visible_cells_only)

    def test_timeline_chart_has_slot_series_and_legend(self) -> None:
        charts = getattr(self.workbook[SUMMARY_SHEET], "_charts", [])
        timeline = next(chart for chart in charts if chart.type == "bar")
        title = timeline.title.tx.rich.p[0].r[0].t
        self.assertEqual(title, GANTT_WINDOWS_CHART_TITLE)
        masters = len(_report().gantt)
        # Цвет сегмента — статус слота: у каждого мастера своя точка в серии.
        for series in timeline.series:
            self.assertEqual(len(series.dPt), masters)
            self.assertTrue(series.dPt[0].spPr.solidFill)
        text = " ".join(
            str(cell.value)
            for row in self.workbook[SUMMARY_SHEET].iter_rows()
            for cell in row
            if cell.value
        )
        self.assertIn("Легенда:", text)
        self.assertIn("Нет данных (не свободно)", text)

    def test_summary_column_widths_are_applied(self) -> None:
        summary = self.workbook[SUMMARY_SHEET]
        for letter, width in SUMMARY_COLUMN_WIDTHS.items():
            self.assertEqual(
                summary.column_dimensions[letter].width,
                width,
                f"Ширина столбца {letter}",
            )
        self.assertEqual(summary.freeze_panes, "A6")

    def test_notes_are_merged_across_summary(self) -> None:
        summary = self.workbook[SUMMARY_SHEET]
        merged = {str(item) for item in summary.merged_cells.ranges}
        note_row = next(
            cell.row
            for cell in summary["A"]
            if isinstance(cell.value, str)
            and cell.value.startswith("Дата работы, салон")
        )
        self.assertIn(f"A{note_row}:J{note_row}", merged)

    def test_master_load_table_is_hidden(self) -> None:
        summary = self.workbook[SUMMARY_SHEET]
        rows = list(summary.iter_rows(values_only=True))
        header_index = next(
            index
            for index, row in enumerate(rows)
            if row and row[0] == "Мастер" and row[1] == "Смена подтверждена"
        )
        header_row = header_index + 1
        self.assertTrue(summary.row_dimensions[header_row].hidden)
        self.assertTrue(summary.row_dimensions[header_row + 1].hidden)

    def test_problem_block_is_red(self) -> None:
        summary = self.workbook[SUMMARY_SHEET]
        title = next(
            cell
            for cell in summary["A"]
            if isinstance(cell.value, str)
            and cell.value.startswith("3. Проблемные записи")
        )
        self.assertTrue(str(title.font.color.rgb).endswith(PROBLEM_COLOR))
        header = summary.cell(row=title.row + 1, column=1)
        self.assertTrue(str(header.fill.fgColor.rgb).endswith(PROBLEM_COLOR))

    def test_unknown_shift_shows_no_data_instead_of_zero(self) -> None:
        report = _report()
        unknown = GanttRow(
            day=DAY,
            staff_id="99",
            staff_name="Борис",
            cells=(),
            shift_known=False,
        )
        report = replace(report, gantt=(*report.gantt, unknown))
        path = Path(self._temp.name) / "unknown_shift.xlsx"
        write_daily_report_xlsx(report, path, administrators=(ADMIN,))
        summary = load_workbook(path)[SUMMARY_SHEET]
        rows = list(summary.iter_rows(values_only=True))
        header_index = next(
            index
            for index, row in enumerate(rows)
            if row and row[0] == "Мастер" and "Смена подтверждена" in row
        )
        header = list(rows[header_index])
        data = {
            row[0]: row
            for row in rows[header_index + 1: header_index + 3]
            if row
        }
        load_cell = data["Борис"][header.index("Загрузка")]
        minutes_cell = data["Борис"][header.index("Минуты")]
        free_cell = data["Борис"][header.index("Свободные интервалы")]
        self.assertEqual(load_cell, NO_DATA)
        self.assertEqual(
            minutes_cell,
            f"доступно {NO_DATA}, занято {NO_DATA}, свободно {NO_DATA}",
        )
        # Прочерк читался бы как «окон нет»: у неизвестной смены — «нет данных».
        self.assertEqual(free_cell, NO_DATA)
        text = " ".join(
            str(value) for row in rows for value in row if value is not None
        )
        self.assertIn("Без данных о загрузке", text)
        # В столбчатой диаграмме только мастер в смене: строка 2.
        charts = getattr(summary, "_charts", [])
        self.assertEqual(len(charts), 2)
        load_chart = next(chart for chart in charts if chart.type == "col")
        series = load_chart.series[0]
        self.assertTrue(series.val.numRef.f.endswith("$2"), series.val.numRef.f)
        self.assertTrue(series.cat.numRef.f.endswith("$2"), series.cat.numRef.f)

    def test_confirmed_full_shift_keeps_zero_free_minutes(self) -> None:
        report = _report()
        busy = GanttRow(
            day=DAY,
            staff_id="77",
            staff_name="Вера",
            cells=(),
            free_intervals=(),
            free_minutes=0.0,
            available_minutes=600.0,
            occupied_minutes=600.0,
            load_percent=100,
            shift_known=True,
        )
        report = replace(report, gantt=(*report.gantt, busy))
        path = Path(self._temp.name) / "full_shift.xlsx"
        write_daily_report_xlsx(report, path, administrators=(ADMIN,))
        summary = load_workbook(path)[SUMMARY_SHEET]
        rows = list(summary.iter_rows(values_only=True))
        header_index = next(
            index
            for index, row in enumerate(rows)
            if row and row[0] == "Мастер" and "Смена подтверждена" in row
        )
        header = list(rows[header_index])
        data = {
            row[0]: row
            for row in rows[header_index + 1: header_index + 3]
            if row
        }
        # Смена подтверждена и полностью занята: ноль свободных минут честен.
        self.assertEqual(
            data["Вера"][header.index("Минуты")],
            "доступно 600, занято 600, свободно 0",
        )
        self.assertEqual(data["Вера"][header.index("Свободные интервалы")], "—")

    def test_technical_columns_are_hidden(self) -> None:
        calls = self._call_sheet()
        header = self._call_row(offset=0)
        for name in CALL_TECHNICAL_COLUMNS:
            self.assertIn(name, header)
            column = list(header).index(name) + 1
            letter = calls.cell(row=self._header_row(), column=column).column_letter
            self.assertTrue(
                calls.column_dimensions[letter].hidden,
                f"Колонка {name} должна быть скрыта",
            )

    def test_admin_fields_are_unlocked_and_system_fields_locked(self) -> None:
        calls = self._call_sheet()
        header = list(self._call_row(offset=0))
        data_row = self._header_row() + 1
        for name in CALL_ADMIN_COLUMNS:
            column = header.index(name) + 1
            cell = calls.cell(row=data_row, column=column)
            self.assertFalse(
                cell.protection.locked, f"{name} должно быть открыто администратору"
            )
        for name in (*CALL_ADMIN_COLUMNS, "Телефон", "Сообщение клиенту"):
            column = header.index(name) + 1
            cell = calls.cell(row=data_row, column=column)
            self.assertFalse(
                cell.protection.locked,
                f"{name} должно быть открыто администратору",
            )
        for name in (
            "Клиент",
            "Категория",
            "Стадия",
            "Сегмент",
            "Мастер",
            "Окно",
            "№",
        ):
            column = header.index(name) + 1
            cell = calls.cell(row=data_row, column=column)
            self.assertTrue(
                cell.protection.locked,
                f"{name} должно быть защищено от правки",
            )

    def test_sheet_protection_is_enabled(self) -> None:
        self.assertTrue(self._call_sheet().protection.sheet)

    def test_dropdowns_exist_for_channel_and_action(self) -> None:
        calls = self._call_sheet()
        formulas = [item.formula1 for item in calls.data_validations.dataValidation]
        joined = " ".join(str(formula) for formula in formulas)
        self.assertIn("WhatsApp", joined)
        self.assertIn("Не беспокоить", joined)

    def test_single_channel_list_and_functional_formats(self) -> None:
        calls = self._call_sheet()
        header = list(self._call_row(offset=0))
        data_row = self._header_row() + 1
        self.assertNotIn("Как связались", header)
        rules = list(calls.data_validations.dataValidation)
        channel_rule = next(
            rule
            for rule in rules
            if rule.formula1 == '"' + ",".join(CALL_CHANNEL_CHOICES) + '"'
        )
        self.assertEqual(channel_rule.promptTitle, CALL_CHANNEL_COLUMN)
        self.assertIn("SMS", channel_rule.formula1)
        self.assertIn("MAX", channel_rule.formula1)
        # Проверка данных типа «дата» для «Когда перезвонить» сохраняется.
        self.assertTrue([rule for rule in rules if rule.type == "date"])
        phone_cell = calls.cell(
            row=data_row, column=header.index("Телефон") + 1
        )
        self.assertEqual(phone_cell.number_format, "@")
        callback_cell = calls.cell(
            row=data_row, column=header.index("Когда перезвонить") + 1
        )
        self.assertEqual(callback_cell.number_format, "DD.MM.YYYY")

    def test_release_and_task_ids_are_written_for_import(self) -> None:
        record = self._call_row()
        self.assertEqual(record["release_id"], "DR-78021-20261118-01")
        self.assertEqual(record["task_id"], "daily-report-78021-20261118")
        self.assertEqual(record["company_id"], COMPANY)
        self.assertEqual(record["client_key"], "79161234567")
        self.assertTrue(record["row_key"])
        self.assertTrue(record["mark_key"])

    def test_admin_columns_are_empty_in_the_release(self) -> None:
        record = self._call_row()
        for name in CALL_ADMIN_COLUMNS:
            self.assertIn(record[name], (None, ""))

    def test_call_sheet_header_matches_the_model(self) -> None:
        calls = self._call_sheet()
        header_index = self._header_row()
        header = list(
            next(
                calls.iter_rows(
                    min_row=header_index, max_row=header_index, values_only=True
                )
            )
        )
        self.assertEqual(tuple(header), call_sheet_header())

    def test_call_sheet_rows_outline_and_freeze(self) -> None:
        calls = self._call_sheet()

        self.assertEqual(self._header_row(), 9)
        for row in range(2, 9):
            dimension = calls.row_dimensions[row]
            self.assertTrue(dimension.hidden, f"Строка {row} должна быть скрыта")
            self.assertEqual(
                dimension.outlineLevel,
                1,
                f"Строка {row} должна быть в свёрнутой группе",
            )
        self.assertFalse(calls.sheet_properties.outlinePr.summaryBelow)
        self.assertEqual(calls.freeze_panes, "A9")

    def test_auto_filter_covers_the_whole_table(self) -> None:
        calls = self._call_sheet()
        report = _report()
        last_row = 9 + len(report.calls)
        last_column = get_column_letter(len(call_sheet_header()))

        self.assertEqual(calls.auto_filter.ref, f"A9:{last_column}{last_row}")

    def test_column_widths_match_the_specification(self) -> None:
        calls = self._call_sheet()
        header = list(self._call_row(offset=0))
        expected = {
            "№": 5,
            "Клиент": 22,
            "Телефон": 16,
            "Сообщение клиенту": 55,
            "Категория": 18,
            "Стадия": 14,
            "Сегмент": 18,
            "Мастер": 22,
            "Окно": 18,
            "Канал": 14,
            "Следующее действие": 24,
            "Когда перезвонить": 18,
            "Комментарий": 40,
        }
        self.assertNotIn("Как связались", header)
        for name, width in expected.items():
            column = header.index(name) + 1
            letter = calls.cell(row=9, column=column).column_letter
            self.assertEqual(
                calls.column_dimensions[letter].width,
                width,
                f"Ширина столбца {name}",
            )

    def test_long_text_fields_have_wrap_text(self) -> None:
        calls = self._call_sheet()
        header = list(self._call_row(offset=0))
        data_row = self._header_row() + 1
        for name in ("Сообщение клиенту", "Комментарий", "Следующее действие"):
            column = header.index(name) + 1
            cell = calls.cell(row=data_row, column=column)
            self.assertTrue(cell.alignment.wrap_text, name)

    def test_sheet_protection_has_no_password(self) -> None:
        protection = self._call_sheet().protection

        self.assertTrue(protection.sheet)
        self.assertFalse(protection.password)

    def test_summary_administrator_dropdown(self) -> None:
        summary = self.workbook[SUMMARY_SHEET]
        admin_row = None
        for row in summary.iter_rows(min_col=1, max_col=2):
            if row[0].value == "Администратор":
                admin_row = row[0].row
                self.assertEqual(row[1].value, ADMIN.name)
                break
        self.assertIsNotNone(admin_row)

        validations = [
            item
            for item in summary.data_validations.dataValidation
            if item.type == "list"
        ]
        self.assertTrue(validations)
        self.assertEqual(validations[0].formula1, "$AA$1:$AA$2")
        target = summary.cell(row=admin_row, column=2).coordinate
        self.assertTrue(
            any(target in str(item.sqref) for item in validations),
            [str(item.sqref) for item in validations],
        )

        names = {
            summary.cell(row=index, column=27).value
            for index in range(1, 4)
        }
        self.assertIn(ADMIN.name, names)
        self.assertIn("Петрова Ольга", names)
        self.assertEqual(
            summary.cell(row=admin_row, column=29).value, "adm-01"
        )
        for letter in ("AA", "AB", "AC"):
            self.assertTrue(summary.column_dimensions[letter].hidden, letter)

    def test_administrator_id_is_stored_in_workbook_metadata(self) -> None:
        self.assertEqual(
            self.workbook.properties.keywords,
            "administrator_id=adm-01",
        )

    def test_import_reads_marks_from_the_generated_call_sheet(self) -> None:
        from dashboard.admin_task_import import read_report

        report = _report()
        imported = read_report(self.path, company_id=COMPANY)

        self.assertEqual(len(imported.rows), len(report.calls))
        self.assertEqual(imported.release_id, report.header.release_id)
        self.assertEqual(imported.task_id, report.header.task_id)

    def _call_values(self):
        return [
            cell.value
            for row in self._call_sheet().iter_rows()
            for cell in row
            if cell.value
        ]


if __name__ == "__main__":
    unittest.main()
