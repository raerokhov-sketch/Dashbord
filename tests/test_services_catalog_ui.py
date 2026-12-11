from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану; каталог читается без него.
    AppTest = None

from dashboard.service_rules import (
    REVIEW_REQUIRED,
    REVIEWED,
    ServiceRulesStore,
)
from dashboard.services_catalog import (
    DURATION_MINUTES_COLUMN,
    DURATION_SECONDS_COLUMN,
    NO_DATA,
    PRICE_MAX_COLUMN,
    PRICE_MIN_COLUMN,
    SERVICE_ID_COLUMN,
    SERVICE_NAME_COLUMN,
    SHEET_NAME,
    STAFF_ID_COLUMN,
    STAFF_NAME_COLUMN,
)

HEADER = [
    STAFF_ID_COLUMN,
    STAFF_NAME_COLUMN,
    "Категория",
    SERVICE_ID_COLUMN,
    SERVICE_NAME_COLUMN,
    PRICE_MIN_COLUMN,
    PRICE_MAX_COLUMN,
    DURATION_MINUTES_COLUMN,
    DURATION_SECONDS_COLUMN,
    "Онлайн-запись",
]

APP_SCRIPT = """
from pathlib import Path
from dashboard.services_catalog_ui import render_services_catalog
render_services_catalog(
    source_path=Path(r"__PATH__"),
    rules_path=Path(r"__RULES__"),
)
"""

DISPLAY_COLUMNS = [
    "Услуга",
    "service_id",
    "Филиал",
    "Мастер",
    "Цена",
    "Длительность",
    "Обновлено",
]

RULES_COLUMNS = [
    "service_id",
    "Услуга",
    "Цель переноса",
    "Заполнение окна",
    "Статус",
]

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)


def write_export(path: Path, rows: list[list[object]]) -> Path:
    workbook = Workbook()
    staff_sheet = workbook.active
    staff_sheet.title = "Сотрудники"
    staff_sheet.append(["ID сотрудника", "ФИО"])
    services_sheet = workbook.create_sheet(SHEET_NAME)
    services_sheet.append(HEADER)
    for row in rows:
        services_sheet.append(row)
    workbook.create_sheet("Прайс-лист").append(["Сотрудник", "Услуга"])
    workbook.save(path)
    return path


def catalog_path(directory: str) -> Path:
    return Path(directory) / "yclients_78021_staff_services_price.xlsx"


def rules_path(directory: str) -> Path:
    return Path(directory) / "service_rules.sqlite3"


def run_screen(path: Path, storage: Path) -> AppTest:
    script = APP_SCRIPT.replace("__PATH__", str(path)).replace(
        "__RULES__", str(storage)
    )
    return AppTest.from_string(script).run(timeout=60)


def timings_frame(app: AppTest) -> object:
    for frame in app.dataframe:
        if list(frame.value.columns) == DISPLAY_COLUMNS:
            return frame
    raise AssertionError("Таблица таймингов мастеров не отображена.")


def timings_rows(app: AppTest) -> list[dict[str, object]]:
    return timings_frame(app).value.to_dict("records")


def rules_frame(app: AppTest) -> object:
    for frame in app.dataframe:
        if list(frame.value.columns) == RULES_COLUMNS:
            return frame
    raise AssertionError("Таблица правил услуг не отображена.")


def rules_rows(app: AppTest) -> list[dict[str, object]]:
    return rules_frame(app).value.to_dict("records")


def save_rules(
    app: AppTest,
    edited_rows: dict[int, dict[str, object]],
) -> None:
    # AppTest сбрасывает состояние редактора при нажатии кнопки, поэтому правка
    # и сохранение отправляются одним перезапуском, как в браузере.
    app.session_state[rules_frame(app).key] = {
        "edited_rows": edited_rows,
        "added_rows": [],
        "deleted_rows": [],
    }
    app.button(key="services-catalog-rules-save").click().run(timeout=60)


class ServicesCatalogScreenTests(unittest.TestCase):
    @requires_streamlit
    def test_screen_shows_columns_of_the_requested_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                catalog_path(directory),
                [
                    [11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"],
                    [12, "Борис", "Стрижки", 502, "Стрижка женская", 2000, 2000, 45, 2700, "да"],
                ],
            )
            app = run_screen(path, rules_path(directory))

            self.assertEqual(list(app.exception), [])
            frame = timings_frame(app).value
            self.assertEqual(list(frame.columns), DISPLAY_COLUMNS)
            self.assertEqual(len(frame.to_dict("records")), 2)

    @requires_streamlit
    def test_screen_renders_existing_export_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                catalog_path(directory),
                [[11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"]],
            )
            app = run_screen(path, rules_path(directory))
            row = timings_rows(app)[0]

        self.assertEqual(row["Услуга"], "Маникюр классический")
        self.assertEqual(row["service_id"], "501")
        self.assertEqual(row["Филиал"], "Филиал 78021")
        self.assertEqual(row["Мастер"], "Анна")
        self.assertEqual(row["Цена"], "1 500 ₽")
        self.assertEqual(row["Длительность"], "60 мин")
        self.assertNotEqual(row["Обновлено"], NO_DATA)

    @requires_streamlit
    def test_screen_shows_missing_duration_as_no_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                catalog_path(directory),
                [[11, "Анна", "Прочее", 501, "Услуга без длительности", 1000, 1000, None, None, "да"]],
            )
            app = run_screen(path, rules_path(directory))
            row = timings_rows(app)[0]

        self.assertEqual(row["Длительность"], NO_DATA)
        self.assertEqual(row["Цена"], "1 000 ₽")

    @requires_streamlit
    def test_screen_keeps_one_service_with_different_master_timings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                catalog_path(directory),
                [
                    [11, "Анна", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 60, 3600, "да"],
                    [12, "Борис", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 90, 5400, "да"],
                ],
            )
            app = run_screen(path, rules_path(directory))
            rows = timings_rows(app)

        self.assertEqual(
            [(row["Мастер"], row["Длительность"]) for row in rows],
            [("Анна", "60 мин"), ("Борис", "90 мин")],
        )
        self.assertEqual({row["service_id"] for row in rows}, {"900"})

    @requires_streamlit
    def test_screen_search_filters_by_service_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                catalog_path(directory),
                [
                    [11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"],
                    [12, "Борис", "Стрижки", 502, "Стрижка женская", 2000, 2000, 45, 2700, "да"],
                ],
            )
            app = run_screen(path, rules_path(directory))
            app.text_input(key="services-catalog-search").input("МАНИКЮР").run(timeout=60)
            rows = timings_rows(app)

        self.assertEqual(list(app.exception), [])
        self.assertEqual([row["service_id"] for row in rows], ["501"])

    @requires_streamlit
    def test_screen_reports_unavailable_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = run_screen(catalog_path(directory), rules_path(directory))

        self.assertEqual(len(app.error), 1)
        self.assertIn("файл выгрузки не найден", app.error[0].value)
        self.assertIn("python export_yclients.py", app.error[0].value)
        self.assertEqual(len(app.dataframe), 0)

    @requires_streamlit
    def test_screen_shows_warning_for_empty_export(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(catalog_path(directory), [])
            app = run_screen(path, rules_path(directory))

            self.assertEqual(len(app.warning), 1)
            self.assertIn("нет строк услуг", app.warning[0].value)
            self.assertEqual(len(app.dataframe), 0)
            self.assertIn(
                "правила появятся после чтения выгрузки",
                " ".join(item.value for item in app.info),
            )


class ServiceRulesScreenTests(unittest.TestCase):
    @requires_streamlit
    def test_rules_are_shared_for_one_service_across_staff_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                catalog_path(directory),
                [
                    [11, "Анна", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 60, 3600, "да"],
                    [12, "Борис", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 90, 5400, "да"],
                ],
            )
            app = run_screen(path, rules_path(directory))
            rows = rules_rows(app)
            timings = timings_rows(app)

        self.assertEqual(len(timings), 2)
        self.assertEqual([row["service_id"] for row in rows], ["900"])
        self.assertEqual(list(rows[0]), RULES_COLUMNS)

    @requires_streamlit
    def test_new_service_is_disabled_and_requires_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                catalog_path(directory),
                [[11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"]],
            )
            app = run_screen(path, rules_path(directory))
            row = rules_rows(app)[0]

        self.assertFalse(row["Цель переноса"])
        self.assertFalse(row["Заполнение окна"])
        self.assertEqual(row["Статус"], REVIEW_REQUIRED)

    @requires_streamlit
    def test_permissions_can_be_saved_independently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = rules_path(directory)
            path = write_export(
                catalog_path(directory),
                [
                    [11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"],
                    [12, "Борис", "Стрижки", 502, "Стрижка женская", 2000, 2000, 45, 2700, "да"],
                ],
            )
            app = run_screen(path, storage)
            save_rules(app, {0: {"Цель переноса": True}})
            saved = {rule.service_id: rule for rule in ServiceRulesStore(storage).load_rules()}

        self.assertTrue(saved["501"].allow_reschedule_target)
        self.assertFalse(saved["501"].allow_gap_offer)
        self.assertFalse(saved["502"].allow_reschedule_target)
        self.assertFalse(saved["502"].allow_gap_offer)

    @requires_streamlit
    def test_saved_rules_are_visible_after_reopening_the_app(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = rules_path(directory)
            path = write_export(
                catalog_path(directory),
                [[11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"]],
            )
            app = run_screen(path, storage)
            save_rules(app, {0: {"Заполнение окна": True, "Статус": REVIEWED}})
            saved_message = " ".join(message.value for message in app.success)
            restarted = run_screen(path, storage)
            row = rules_rows(restarted)[0]

        self.assertFalse(row["Цель переноса"])
        self.assertTrue(row["Заполнение окна"])
        self.assertEqual(row["Статус"], REVIEWED)
        self.assertIn("Правила сохранены", saved_message)

    @requires_streamlit
    def test_saved_rules_survive_catalog_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = rules_path(directory)
            path = write_export(
                catalog_path(directory),
                [[11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"]],
            )
            app = run_screen(path, storage)
            save_rules(app, {0: {"Цель переноса": True, "Статус": REVIEWED}})

            write_export(
                path,
                [
                    [11, "Анна", "Маникюр", 501, "Маникюр классический", 1600, 1600, 60, 3600, "да"],
                    [12, "Борис", "Стрижки", 777, "Новая услуга", 2000, 2000, 45, 2700, "да"],
                ],
            )
            refreshed = run_screen(path, storage)
            rows = {row["service_id"]: row for row in rules_rows(refreshed)}

        self.assertTrue(rows["501"]["Цель переноса"])
        self.assertEqual(rows["501"]["Статус"], REVIEWED)
        self.assertFalse(rows["777"]["Цель переноса"])
        self.assertFalse(rows["777"]["Заполнение окна"])
        self.assertEqual(rows["777"]["Статус"], REVIEW_REQUIRED)

    @requires_streamlit
    def test_unreviewed_filter_and_search(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = rules_path(directory)
            path = write_export(
                catalog_path(directory),
                [
                    [11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"],
                    [12, "Борис", "Стрижки", 502, "Стрижка женская", 2000, 2000, 45, 2700, "да"],
                ],
            )
            app = run_screen(path, storage)
            save_rules(app, {0: {"Статус": REVIEWED}})

            app.checkbox(key="services-catalog-rules-unreviewed").check().run(timeout=60)
            unreviewed = rules_rows(app)

            app.checkbox(key="services-catalog-rules-unreviewed").uncheck().run(timeout=60)
            app.text_input(key="services-catalog-rules-search").input("маникюр").run(timeout=60)
            found = rules_rows(app)

        self.assertEqual([row["service_id"] for row in unreviewed], ["502"])
        self.assertEqual([row["service_id"] for row in found], ["501"])

    @requires_streamlit
    def test_timings_table_stays_read_only_and_separate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = rules_path(directory)
            path = write_export(
                catalog_path(directory),
                [
                    [11, "Анна", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 60, 3600, "да"],
                    [12, "Борис", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 90, 5400, "да"],
                ],
            )
            app = run_screen(path, storage)
            save_rules(app, {0: {"Цель переноса": True, "Статус": REVIEWED}})
            timings = timings_rows(app)

            connection = sqlite3.connect(storage)
            rows = connection.execute(
                "SELECT service_id, name, allow_reschedule_target,"
                " allow_gap_offer, review_status FROM service_rules"
            ).fetchall()
            connection.close()

        self.assertEqual(
            rows,
            [("900", "Педикюр комбинированный", 1, 0, REVIEWED)],
        )
        self.assertEqual(
            sorted(row["Длительность"] for row in timings),
            ["60 мин", "90 мин"],
        )


if __name__ == "__main__":
    unittest.main()
