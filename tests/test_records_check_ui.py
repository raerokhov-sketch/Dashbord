from __future__ import annotations

import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.records_check import RecordCheckRow, RecordsCheck, RecordsCheckError
from dashboard.records_check_ui import CHECK_STATE_KEY

APP_SCRIPT = """
from dashboard.records_check_ui import render_records_check
render_records_check("78021")
"""

DISPLAY_COLUMNS = [
    "Дата",
    "record_id",
    "Мастер",
    "client_id",
    "Услуги",
    "Начало",
    "Окончание",
    "Длительность",
    "Сумма",
    "Статус",
]

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)


def check_with(rows: list[RecordCheckRow]) -> RecordsCheck:
    return RecordsCheck(
        company_id="78021",
        timezone_name="Europe/Moscow",
        days=(date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)),
        loaded_at=datetime(2026, 10, 31, 12, 34, 56, tzinfo=timezone.utc),
        rows=tuple(rows),
        technical_staff_ids=("1652036",),
    )


def row(record_id: str = "1", staff: str = "Анна") -> RecordCheckRow:
    starts_at = datetime(2026, 10, 31, 10, 0, tzinfo=timezone.utc)
    return RecordCheckRow(
        day=date(2026, 10, 31),
        record_id=record_id,
        staff_name=staff,
        client_id="4242",
        services="Стрижка",
        starts_at=starts_at,
        ends_at=None,
        duration_minutes=None,
        amount=None,
        status="Состоялся",
    )


def run_screen(load_result=None, load_error: Exception | None = None) -> AppTest:
    app = AppTest.from_string(APP_SCRIPT)
    app.run(timeout=60)
    patcher = (
        patch("dashboard.records_check_ui._load", side_effect=load_error)
        if load_error is not None
        else patch("dashboard.records_check_ui._load", return_value=load_result)
    )
    with patcher:
        app.button(key="records-check-load-78021").click().run(timeout=60)
    return app


class RecordsCheckScreenTests(unittest.TestCase):
    @requires_streamlit
    def test_table_shows_required_columns_and_success_time(self) -> None:
        app = run_screen(check_with([row()]))

        self.assertEqual(list(app.exception), [])
        frame = app.dataframe[0].value
        self.assertEqual(list(frame.columns), DISPLAY_COLUMNS)
        self.assertEqual(app.dataframe[0].value.to_dict("records")[0]["record_id"], "1")
        caption_text = " ".join(item.value for item in app.caption)
        self.assertIn("Успешная загрузка", caption_text)
        self.assertIn("31.10.2026", caption_text)

    @requires_streamlit
    def test_missing_duration_and_amount_are_no_data(self) -> None:
        app = run_screen(check_with([row()]))
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Длительность"], "нет данных")
        self.assertEqual(record["Окончание"], "нет данных")
        self.assertEqual(record["Сумма"], "нет данных")

    @requires_streamlit
    def test_api_error_is_not_shown_as_empty_records(self) -> None:
        app = run_screen(load_error=RecordsCheckError("HTTP 500 при запросе /records/78021"))

        self.assertEqual(len(app.error), 1)
        self.assertIn("HTTP 500", app.error[0].value)
        self.assertEqual(len(app.dataframe), 0)
        self.assertNotIn("пустой список", " ".join(item.value for item in app.info))

    @requires_streamlit
    def test_complete_empty_answer_shows_info(self) -> None:
        app = run_screen(check_with([]))

        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(app.error), 0)
        self.assertEqual(len(app.dataframe), 0)
        self.assertIn("пустой список записей", " ".join(item.value for item in app.info))

    @requires_streamlit
    def test_api_error_keeps_previous_rows_visible(self) -> None:
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=60)
        with patch("dashboard.records_check_ui._load", return_value=check_with([row()])):
            app.button(key="records-check-load-78021").click().run(timeout=60)
        with patch(
            "dashboard.records_check_ui._load",
            side_effect=RecordsCheckError("HTTP 502 при запросе /records/78021"),
        ):
            app.button(key="records-check-load-78021").click().run(timeout=60)

        self.assertIn("HTTP 502", app.error[0].value)
        self.assertEqual(len(app.dataframe), 1)
        self.assertIn(CHECK_STATE_KEY, list(app.session_state))

    @requires_streamlit
    def test_staff_filter_limits_rows(self) -> None:
        app = run_screen(
            check_with([row("1", "Анна"), row("2", "Борис")])
        )
        self.assertEqual(len(app.dataframe[0].value), 2)

        app.selectbox(key="records-check-staff-78021").select("Борис").run(timeout=60)

        records = app.dataframe[0].value.to_dict("records")
        self.assertEqual([item["record_id"] for item in records], ["2"])


if __name__ == "__main__":
    unittest.main()
