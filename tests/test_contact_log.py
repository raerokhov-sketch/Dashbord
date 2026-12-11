"""База контактов `contact_marks`: схема, идемпотентность и защита данных."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from dashboard.contact_log import (
    INDEXES,
    TABLE,
    ContactLogError,
    ContactLogStore,
    default_contact_log_path,
)

COMPANY = "78021"
OTHER = "99817"
CLIENT = "79636510368"
ADMIN = "Иванова Мария"
CATEGORY = "Парикмахерский зал"


def record(**overrides) -> dict:
    base = {
        "mark_key": f"{COMPANY}|11|2026-12-02T10:00:00+03:00|{CLIENT}|{CATEGORY}",
        "company_id": COMPANY,
        "work_date": "2026-12-02",
        "release_id": "DR-78021-20261202-01",
        "task_id": "daily-report-78021-20261202",
        "report_file": "Отчёт_78021_20261202.xlsx",
        "imported_at": "2026-12-03T09:00:00",
        "admin_id": "adm-01",
        "admin_name": ADMIN,
        "client_key": CLIENT,
        "client_name": "Романенко Ольга",
        "phone": CLIENT,
        "staff_id": "11",
        "staff_name": "Айя Акбарали",
        "category": CATEGORY,
        "service_name": "Женская стрижка",
        "window_start": "2026-12-02T10:00:00+03:00",
        "window_text": "02.12.2026 10:00",
        "contact_status": "whatsapp",
        "delivery_status": "delivered",
        "do_not_disturb": 0,
        "comment": "Отправлено, ждём ответ",
        "next_action": "Перезвонить клиенту",
        "callback_date": "2026-12-05",
        "result": "",
        "marked_at": "2026-12-02T12:00:00",
        "updated_at": "2026-12-02T12:00:00",
    }
    base.update(overrides)
    return base


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._temporary_directory.name)
        self.path = self.directory / ".data" / "contact_log.sqlite3"
        self.store = ContactLogStore(self.path)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_default_path_is_in_data_directory(self) -> None:
        self.assertEqual(
            default_contact_log_path().name, "contact_log.sqlite3"
        )
        self.assertEqual(default_contact_log_path().parent.name, ".data")

    def test_initialize_creates_table_and_indexes(self) -> None:
        self.store.initialize()
        self.store.initialize()  # повторный вызов безопасен

        self.assertTrue(self.path.exists())
        with closing(sqlite3.connect(self.path)) as connection:
            connection.row_factory = sqlite3.Row
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            indexes = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }
            columns = {
                row[1]
                for row in connection.execute(f"PRAGMA table_info({TABLE})")
            }
        self.assertIn(TABLE, tables)
        for name in INDEXES:
            self.assertIn(name, indexes)
        for expected in (
            "mark_key",
            "work_date",
            "release_id",
            "task_id",
            "report_file",
            "imported_at",
            "admin_id",
            "admin_name",
            "phone",
            "window_start",
            "window_text",
            "callback_date",
            "result",
            "marked_at",
            "updated_at",
        ):
            self.assertIn(expected, columns)

    def test_upsert_stores_record(self) -> None:
        stored = self.store.upsert_mark(record())

        self.assertEqual(stored["mark_key"], record()["mark_key"])
        self.assertEqual(stored["company_id"], COMPANY)
        self.assertEqual(stored["work_date"], "2026-12-02")
        self.assertEqual(stored["admin_name"], ADMIN)
        self.assertEqual(stored["admin_id"], "adm-01")
        self.assertEqual(stored["contact_status"], "whatsapp")
        self.assertEqual(stored["delivery_status"], "delivered")
        self.assertEqual(stored["result"], "")
        self.assertEqual(stored["callback_date"], "2026-12-05")
        rows = self.store.get_marks()
        self.assertEqual(len(rows), 1)

    def test_repeated_upsert_updates_without_duplicate(self) -> None:
        self.store.upsert_mark(record())
        self.store.upsert_mark(
            record(
                contact_status="telegram",
                delivery_status="not_delivered_telegram",
                updated_at="2026-12-02T15:00:00",
            )
        )

        rows = self.store.get_marks()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["contact_status"], "telegram")
        self.assertEqual(rows[0]["delivery_status"], "not_delivered_telegram")
        # Метка: первая осталась в marked_at, свежая — в updated_at.
        self.assertEqual(rows[0]["marked_at"], "2026-12-02T12:00:00")
        self.assertEqual(rows[0]["updated_at"], "2026-12-02T15:00:00")

    def test_empty_values_do_not_erase_saved_data(self) -> None:
        self.store.upsert_mark(record())
        self.store.upsert_mark(
            record(
                admin_name="",
                comment="",
                next_action="",
                callback_date="",
                contact_status="telegram",
            )
        )

        stored = self.store.get_marks()[0]
        self.assertEqual(stored["admin_name"], ADMIN)
        self.assertEqual(stored["comment"], "Отправлено, ждём ответ")
        self.assertEqual(stored["next_action"], "Перезвонить клиенту")
        self.assertEqual(stored["callback_date"], "2026-12-05")
        # Остальные поля обновляются как обычно.
        self.assertEqual(stored["contact_status"], "telegram")

    def test_empty_callback_keeps_saved_value(self) -> None:
        self.store.upsert_mark(record(callback_date=""))
        self.assertIsNone(self.store.get_marks()[0]["callback_date"])

        self.store.upsert_mark(record(callback_date="2026-12-06"))
        self.assertEqual(
            self.store.get_marks()[0]["callback_date"], "2026-12-06"
        )

        self.store.upsert_mark(record(callback_date=""))
        self.assertEqual(
            self.store.get_marks()[0]["callback_date"], "2026-12-06"
        )


class FilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "contact_log.sqlite3"
        self.store = ContactLogStore(self.path)
        self.store.initialize()
        self.store.upsert_mark(record())
        self.store.upsert_mark(
            record(
                mark_key=(
                    f"{COMPANY}|11|2026-12-03T10:00:00+03:00|79160000002|{CATEGORY}"
                ),
                work_date="2026-12-03",
                client_key="79160000002",
                phone="79160000002",
                window_start="2026-12-03T10:00:00+03:00",
                contact_status="call",
                admin_name="Петрова Анна",
                callback_date="",
            )
        )
        self.store.upsert_mark(
            record(
                mark_key=(
                    f"{OTHER}|22|2026-12-02T11:00:00+03:00|79160000003|{CATEGORY}"
                ),
                company_id=OTHER,
                client_key="79160000003",
                phone="79160000003",
                window_start="2026-12-02T11:00:00+03:00",
                contact_status="telegram",
            )
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_get_marks_filters_by_work_date(self) -> None:
        rows = self.store.get_marks(date_from="2026-12-02", date_to="2026-12-02")

        self.assertEqual(
            sorted(row["client_key"] for row in rows),
            ["79160000003", CLIENT],
        )

    def test_work_date_is_not_window_start(self) -> None:
        self.store.upsert_mark(
            record(
                mark_key=(
                    f"{COMPANY}|11|2026-12-09T10:00:00+03:00|79160000009|{CATEGORY}"
                ),
                work_date="2026-12-02",
                client_key="79160000009",
                phone="79160000009",
                window_start="2026-12-09T10:00:00+03:00",
            )
        )

        by_work_date = self.store.get_marks(
            date_from="2026-12-02", date_to="2026-12-02"
        )
        by_window_day = self.store.get_marks(
            date_from="2026-12-09", date_to="2026-12-09"
        )

        self.assertIn(
            "79160000009", [row["client_key"] for row in by_work_date]
        )
        self.assertNotIn(
            "79160000009", [row["client_key"] for row in by_window_day]
        )

    def test_get_marks_filters_by_admin_and_company(self) -> None:
        by_admin = self.store.get_marks(admin_name="Петрова Анна")
        by_company = self.store.get_marks(company_id=OTHER)

        self.assertEqual([row["client_key"] for row in by_admin], ["79160000002"])
        self.assertEqual([row["client_key"] for row in by_company], ["79160000003"])

    def test_get_marks_rejects_reversed_range(self) -> None:
        with self.assertRaises(ContactLogError):
            self.store.get_marks(date_from="2026-12-03", date_to="2026-12-02")

    def test_count_by_admin_and_status(self) -> None:
        self.assertEqual(
            self.store.count_by_admin("2026-12-02", "2026-12-03"),
            [("Иванова Мария", 2), ("Петрова Анна", 1)],
        )
        self.assertEqual(
            self.store.count_by_contact_status("2026-12-02", "2026-12-03"),
            [("call", 1), ("telegram", 1), ("whatsapp", 1)],
        )

    def test_counts_ignore_other_periods(self) -> None:
        self.assertEqual(
            self.store.count_by_admin("2026-12-03", "2026-12-03"),
            [("Петрова Анна", 1)],
        )

    def test_counts_require_period(self) -> None:
        with self.assertRaises(ContactLogError):
            self.store.count_by_admin("", "")


class ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "contact_log.sqlite3"
        self.store = ContactLogStore(self.path)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_required_fields_are_validated(self) -> None:
        for field, value in (
            ("mark_key", ""),
            ("client_key", ""),
            ("work_date", ""),
        ):
            with self.subTest(field=field), self.assertRaises(ContactLogError):
                self.store.upsert_mark(record(**{field: value}))

    def test_imported_at_defaults_to_now(self) -> None:
        stored = self.store.upsert_mark(record(imported_at=""))

        self.assertTrue(stored["imported_at"])

    def test_invalid_dates_and_company_are_rejected(self) -> None:
        with self.assertRaises(ContactLogError):
            self.store.upsert_mark(record(work_date="02.12.2026"))
        with self.assertRaises(ContactLogError):
            self.store.upsert_mark(record(company_id="abc"))

    def test_result_field_is_ready_for_future(self) -> None:
        self.store.upsert_mark(record())
        self.assertEqual(self.store.get_marks()[0]["result"], "")
        self.store.upsert_mark(record(result="Записан"))
        self.assertEqual(self.store.get_marks()[0]["result"], "Записан")


class AdminResolutionTests(unittest.TestCase):
    """Решения по администратору: таблица `admin_resolutions`."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "contact_log.sqlite3"
        self.store = ContactLogStore(self.path)
        self.store.initialize()

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def resolution(self, **overrides) -> dict:
        base = {
            "company_id": COMPANY,
            "work_date": "2026-12-05",
            "release_id": "DR-78021-20261205-01",
            "task_id": "daily-report-78021-20261205",
            "admin_id": "adm-02",
            "admin_name": "Михальцова Дарья",
            "resolved_by": "auto_header",
            "resolved_at": "2026-12-06T10:00:00",
        }
        base.update(overrides)
        return base

    def test_table_is_created(self) -> None:
        with closing(sqlite3.connect(self.path)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertIn("admin_resolutions", tables)

    def test_save_and_read_resolution(self) -> None:
        self.store.save_admin_resolution(self.resolution())

        stored = self.store.get_admin_resolution(
            COMPANY, "2026-12-05", "DR-78021-20261205-01",
            "daily-report-78021-20261205",
        )

        self.assertEqual(stored["admin_id"], "adm-02")
        self.assertEqual(stored["admin_name"], "Михальцова Дарья")
        self.assertEqual(stored["resolved_by"], "auto_header")

    def test_empty_values_keep_saved_resolution(self) -> None:
        self.store.save_admin_resolution(self.resolution())
        self.store.save_admin_resolution(
            self.resolution(
                admin_id="", admin_name="", resolved_by="manual",
                resolved_at="2026-12-07T10:00:00",
            )
        )

        stored = self.store.get_admin_resolution(
            COMPANY, "2026-12-05", "DR-78021-20261205-01",
            "daily-report-78021-20261205",
        )
        self.assertEqual(stored["admin_id"], "adm-02")
        self.assertEqual(stored["admin_name"], "Михальцова Дарья")
        self.assertEqual(stored["resolved_by"], "manual")

    def test_other_admin_replaces_resolution(self) -> None:
        self.store.save_admin_resolution(self.resolution())
        self.store.save_admin_resolution(
            self.resolution(
                admin_id="adm-01", admin_name="Ольшевская Екатерина",
                resolved_by="registry",
            )
        )

        stored = self.store.get_admin_resolution(
            COMPANY, "2026-12-05", "DR-78021-20261205-01",
            "daily-report-78021-20261205",
        )
        self.assertEqual(stored["admin_id"], "adm-01")
        self.assertEqual(stored["admin_name"], "Ольшевская Екатерина")

    def test_latest_resolution_for_date_without_release(self) -> None:
        self.store.save_admin_resolution(
            self.resolution(resolved_at="2026-12-06T10:00:00")
        )
        self.store.save_admin_resolution(
            self.resolution(
                release_id="", task_id="",
                admin_name="Пономаренко М.",
                admin_id="adm-02",
                resolved_by="manual",
                resolved_at="2026-12-07T11:00:00",
            )
        )

        stored = self.store.get_admin_resolution(COMPANY, "2026-12-05")

        self.assertEqual(stored["admin_name"], "Пономаренко М.")
        self.assertEqual(len(self.store.list_admin_resolutions(COMPANY)), 2)


if __name__ == "__main__":
    unittest.main()
