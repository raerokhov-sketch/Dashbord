from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.load_check import (
    LIMITATION_NOTICE,
    LoadCheck,
    MinuteInterval,
    StaffLoadRow,
    format_clock,
    format_minutes,
)
from dashboard.load_check_ui import LOAD_TABLE_KEY, row_to_display

APP_SCRIPT = """
from dashboard.load_check_ui import render_load_check
render_load_check(__import__("streamlit").session_state["load"])
"""

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)

DAY = date(2026, 11, 1)


def row(
    staff_id: str = "11",
    staff: str = "Анна",
    available: float = 600,
    occupied: float | None = 120,
    percent: int | None = 20,
    free: tuple[tuple[float, float], ...] | None = ((600, 720), (780, 1200)),
    reliable: bool = True,
    warnings: tuple[tuple[str, str], ...] = (),
) -> StaffLoadRow:
    free_minutes = (
        None if free is None else sum(end - start for start, end in free)
    )
    return StaffLoadRow(
        day=DAY,
        staff_id=staff_id,
        staff_name=staff,
        work_intervals=(MinuteInterval(600, 1200),),
        available_minutes=available,
        occupied_minutes=occupied,
        load_percent=percent,
        free_intervals=(
            None
            if free is None
            else tuple(MinuteInterval(start, end) for start, end in free)
        ),
        free_minutes=free_minutes,
        breaks_applied=(),
        reliable=reliable,
        warnings=tuple(
            _warning(kind, detail) for kind, detail in warnings
        ),
    )


def _warning(kind: str, detail: str):
    from dashboard.load_check import LoadWarning

    return LoadWarning(kind=kind, detail=detail)


def load_with(rows: list[StaffLoadRow], busy_included: bool = True) -> LoadCheck:
    return LoadCheck(
        company_id="78021",
        days=(DAY, DAY + timedelta(days=1)),
        rows=tuple(rows),
        technical_staff_ids=("1652036",),
        busy_included=busy_included,
    )


def run_screen(load: LoadCheck) -> AppTest:
    app = AppTest.from_string(APP_SCRIPT)
    app.session_state["load"] = load
    app.run(timeout=60)
    return app


class LoadCheckScreenTests(unittest.TestCase):
    @requires_streamlit
    def test_table_columns_and_values(self) -> None:
        app = run_screen(load_with([row()]))

        self.assertEqual(list(app.exception), [])
        record = app.dataframe[0].value.to_dict("records")[0]
        self.assertEqual(record["Дата"], "01.11.2026")
        self.assertEqual(record["Мастер"], "Анна")
        self.assertEqual(record["Рабочие интервалы"], "10:00–20:00")
        self.assertEqual(record["Доступно, мин"], "600")
        self.assertEqual(record["Занято, мин"], "120")
        self.assertEqual(record["Загрузка"], "20%")
        self.assertEqual(
            record["Свободные интервалы"],
            "10:00–12:00 (120 мин), 13:00–20:00 (420 мин)",
        )
        self.assertEqual(record["Свободно, мин"], "540")

    @requires_streamlit
    def test_limitation_notice_is_always_visible(self) -> None:
        app = run_screen(load_with([row()]))

        warnings = " ".join(item.value for item in app.warning)
        self.assertIn(LIMITATION_NOTICE, warnings)
        self.assertIn("неподтверждённые перерывы", warnings)
        self.assertIn("не помечены как подтверждённые", warnings)

    @requires_streamlit
    def test_unreliable_rows_are_reported(self) -> None:
        app = run_screen(
            load_with(
                [
                    row(
                        reliable=False,
                        occupied=None,
                        percent=None,
                        free=None,
                        warnings=(("Неизвестная длительность записи", "id 5"),),
                    )
                ]
            )
        )
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Занято, мин"], "нет данных")
        self.assertEqual(record["Загрузка"], "нет данных")
        self.assertEqual(record["Свободные интервалы"], "нет данных")
        self.assertIn("Неизвестная длительность", record["Предупреждения"])
        self.assertIn("недостоверен", " ".join(
            item.value for item in app.warning
        ))

    @requires_streamlit
    def test_warnings_are_shown_for_overlaps_and_outside_shift(self) -> None:
        app = run_screen(
            load_with(
                [
                    row(
                        warnings=(
                            ("Пересекающиеся записи", "1 и 2"),
                            ("Запись выходит за смену", "3"),
                        )
                    )
                ]
            )
        )
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertIn("Пересекающиеся записи", record["Предупреждения"])
        self.assertIn("выходит за смену", record["Предупреждения"])

    @requires_streamlit
    def test_zero_available_minutes_shows_no_percent(self) -> None:
        app = run_screen(
            load_with(
                [
                    row(available=0, occupied=0, percent=None, free=())
                ]
            )
        )
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Доступно, мин"], "0")
        self.assertIn("не рассчитывается", record["Загрузка"])
        self.assertEqual(record["Свободные интервалы"], "—")

    @requires_streamlit
    def test_missing_busy_source_is_warned(self) -> None:
        app = run_screen(
            load_with(
                [
                    row(
                        reliable=False,
                        occupied=None,
                        percent=None,
                        free=None,
                    )
                ],
                busy_included=False,
            )
        )

        warnings = " ".join(item.value for item in app.warning)
        self.assertIn("не вернул", warnings)

    @requires_streamlit
    def test_no_confirmed_shifts_shows_info(self) -> None:
        app = run_screen(load_with([]))

        self.assertEqual(len(app.dataframe), 0)
        self.assertIn(
            "подтверждённой сменой",
            " ".join(item.value for item in app.info),
        )

    @requires_streamlit
    def test_staff_filter_limits_rows(self) -> None:
        app = run_screen(load_with([row("11", "Анна"), row("12", "Борис")]))
        self.assertEqual(len(app.dataframe[0].value), 2)

        app.selectbox(key=f"{LOAD_TABLE_KEY}-staff-78021").select("Борис").run(
            timeout=60
        )

        records = app.dataframe[0].value.to_dict("records")
        self.assertEqual([item["Мастер"] for item in records], ["Борис"])


class DisplayHelperTests(unittest.TestCase):
    def test_display_shows_dash_for_empty_free_intervals(self) -> None:
        display = row_to_display(row(free=(), occupied=600, percent=100))

        self.assertEqual(display["Свободные интервалы"], "—")
        self.assertEqual(display["Свободно, мин"], "0")

    def test_display_keeps_fractional_minutes(self) -> None:
        display = row_to_display(
            row(available=600, occupied=29.5, percent=5, free=((629.5, 1200),))
        )

        self.assertEqual(display["Занято, мин"], "29,5")
        self.assertEqual(format_minutes(29.5), "29,5")
        self.assertEqual(format_clock(629.5), "10:29:30")


if __name__ == "__main__":
    unittest.main()
