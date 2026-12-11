from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook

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
    STAFF_ACTIVE_COLUMN,
    STAFF_DISMISSED_COLUMN,
    STAFF_FULL_NAME_COLUMN,
    STAFF_SHEET_NAME,
    ServiceCatalogSourceError,
    filter_catalog_rows,
    format_duration,
    format_price,
    format_text,
    read_export_catalog,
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


def write_export(path: Path, rows: list[list[object]]) -> Path:
    """Записать выгрузку в формате export_yclients.py (лист «Услуги и тайминг»)."""
    workbook = Workbook()
    staff_sheet = workbook.active
    staff_sheet.title = "Сотрудники"
    staff_sheet.append(["ID сотрудника", "ФИО"])
    services_sheet = workbook.create_sheet(SHEET_NAME)
    services_sheet.append(HEADER)
    for row in rows:
        services_sheet.append(row)
    price_sheet = workbook.create_sheet("Прайс-лист")
    price_sheet.append(["Сотрудник", "Услуга"])
    workbook.save(path)
    return path


class ServicesCatalogReadTests(unittest.TestCase):
    def test_reads_existing_export_format(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [
                    [11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"],
                    [12, "Борис", "Стрижки", 502, "Стрижка женская", 2000, 2500, 45, 2700, "да"],
                ],
            )

            catalog = read_export_catalog(path)

        self.assertEqual(catalog.sheet_name, SHEET_NAME)
        self.assertEqual(catalog.company_id, "78021")
        self.assertIsNotNone(catalog.updated_at)
        self.assertEqual(len(catalog.rows), 2)

        first, second = catalog.rows
        self.assertEqual(first.service_name, "Маникюр классический")
        self.assertEqual(first.service_id, "501")
        self.assertEqual(first.staff_name, "Анна")
        self.assertEqual(first.staff_id, "11")
        self.assertEqual(first.company_id, "78021")
        self.assertEqual(first.price_min, 1500)
        self.assertEqual(first.price_max, 1500)
        self.assertEqual(first.duration_minutes, 60)
        self.assertEqual(second.service_name, "Стрижка женская")
        self.assertEqual(second.duration_minutes, 45)

    def test_one_service_for_different_masters_with_different_timings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [
                    [11, "Анна", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 60, 3600, "да"],
                    [12, "Борис", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 90, 5400, "да"],
                    [13, "Вера", "Педикюр", 900, "Педикюр комбинированный", 1700, 1700, 120, 7200, "да"],
                ],
            )

            catalog = read_export_catalog(path)

        rows = [row for row in catalog.rows if row.service_id == "900"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            [(row.staff_name, row.duration_minutes) for row in rows],
            [("Анна", 60), ("Борис", 90), ("Вера", 120)],
        )
        # Один и тот же service_id не схлопывается в одну строку.
        self.assertEqual({row.service_name for row in rows}, {"Педикюр комбинированный"})

    def test_missing_duration_stays_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [
                    [11, "Анна", "Педикюр", 900, "Педикюр без длительности", 1700, 1700, None, None, "да"],
                    [11, "Анна", "Педикюр", 901, "Педикюр только в секундах", 1700, 1700, None, 5400, "да"],
                    [11, "Анна", "Педикюр", 902, "Педикюр с нулевой длительностью", 1700, 1700, 0, 0, "да"],
                ],
            )

            catalog = read_export_catalog(path)

        by_id = {row.service_id: row for row in catalog.rows}
        self.assertIsNone(by_id["900"].duration_minutes)
        self.assertEqual(format_duration(by_id["900"].duration_minutes), NO_DATA)
        # Секунды используются только когда минуты отсутствуют.
        self.assertEqual(by_id["901"].duration_minutes, 90)
        # Ноль — не длительность, значение не подставляется.
        self.assertIsNone(by_id["902"].duration_minutes)

    def test_unavailable_source_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "yclients_78021_staff_services_price.xlsx"

            with self.assertRaisesRegex(
                ServiceCatalogSourceError, "файл выгрузки не найден"
            ):
                read_export_catalog(missing)

    def test_broken_file_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            broken = Path(directory) / "yclients_78021_staff_services_price.xlsx"
            broken.write_bytes(b"not an excel workbook")

            with self.assertRaisesRegex(ServiceCatalogSourceError, "Не удалось прочитать"):
                read_export_catalog(broken)

    def test_missing_sheet_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "yclients_78021_staff_services_price.xlsx"
            workbook = Workbook()
            workbook.active.title = "Сотрудники"
            workbook.save(path)

            with self.assertRaisesRegex(ServiceCatalogSourceError, "не содержит лист"):
                read_export_catalog(path)

    def test_missing_required_column_raises_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "yclients_78021_staff_services_price.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = SHEET_NAME
            sheet.append([SERVICE_NAME_COLUMN, PRICE_MIN_COLUMN])
            sheet.append(["Услуга", 1000])
            workbook.save(path)

            with self.assertRaisesRegex(ServiceCatalogSourceError, "нет обязательных колонок"):
                read_export_catalog(path)

    def test_source_without_optional_columns_shows_no_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "yclients_78021_staff_services_price.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = SHEET_NAME
            sheet.append([SERVICE_NAME_COLUMN, SERVICE_ID_COLUMN])
            sheet.append(["Услуга без цены и мастера", 501])
            workbook.save(path)

            catalog = read_export_catalog(path)

        row = catalog.rows[0]
        self.assertEqual(row.service_name, "Услуга без цены и мастера")
        self.assertIsNone(row.staff_name)
        self.assertIsNone(row.price_min)
        self.assertIsNone(row.duration_minutes)
        self.assertEqual(format_text(row.staff_name), NO_DATA)
        self.assertEqual(format_price(row.price_min, row.price_max), NO_DATA)
        self.assertEqual(format_duration(row.duration_minutes), NO_DATA)

    def test_staff_dismissal_column_is_read_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "yclients_78021_staff_services_price.xlsx"
            workbook = Workbook()
            staff_sheet = workbook.active
            staff_sheet.title = STAFF_SHEET_NAME
            staff_sheet.append(
                [STAFF_ID_COLUMN, STAFF_FULL_NAME_COLUMN, STAFF_ACTIVE_COLUMN,
                 STAFF_DISMISSED_COLUMN]
            )
            staff_sheet.append([11, "Анна", "да", "нет"])
            staff_sheet.append([22, "Борис", "нет", "да"])
            staff_sheet.append([33, "Вера", "да", None])
            services_sheet = workbook.create_sheet(SHEET_NAME)
            services_sheet.append(HEADER)
            services_sheet.append(
                [11, "Анна", "Маникюр", 501, "Маникюр", 1000, 1000, 60, 3600, "да"]
            )
            workbook.save(path)

            catalog = read_export_catalog(path)

        statuses = {record.staff_id: record for record in catalog.staff}
        self.assertFalse(statuses["11"].dismissed)
        # Уволенный остаётся в выгрузке со своим статусом.
        self.assertTrue(statuses["22"].dismissed)
        self.assertFalse(statuses["33"].dismissed)

    def test_staff_dismissal_defaults_to_false_without_column(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [[11, "Анна", "Маникюр", 501, "Маникюр", 1000, 1000, 60, 3600, "да"]],
            )

            catalog = read_export_catalog(path)

        self.assertTrue(all(not record.dismissed for record in catalog.staff))

    def test_branch_comes_from_file_name_and_stays_unknown_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            known = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [[11, "Анна", "Маникюр", 501, "Маникюр", 1000, 1000, 60, 3600, "да"]],
            )
            unknown = write_export(
                Path(directory) / "export_services.xlsx",
                [[11, "Анна", "Маникюр", 501, "Маникюр", 1000, 1000, 60, 3600, "да"]],
            )

            self.assertEqual(read_export_catalog(known).company_id, "78021")
            self.assertIsNone(read_export_catalog(unknown).company_id)
            self.assertIsNone(read_export_catalog(unknown).rows[0].company_id)

    def test_missing_price_stays_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [[11, "Анна", "Маникюр", 501, "Маникюр", None, None, 60, 3600, "да"]],
            )

            catalog = read_export_catalog(path)

        row = catalog.rows[0]
        self.assertIsNone(row.price_min)
        self.assertIsNone(row.price_max)
        self.assertEqual(format_price(row.price_min, row.price_max), NO_DATA)

    def test_updated_at_reflects_source_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [[11, "Анна", "Маникюр", 501, "Маникюр", 1000, 1000, 60, 3600, "да"]],
            )

            catalog = read_export_catalog(path)
            source_mtime = path.stat().st_mtime

        self.assertIsInstance(catalog.updated_at, datetime)
        self.assertEqual(catalog.updated_at.tzinfo, timezone.utc)
        self.assertAlmostEqual(catalog.updated_at.timestamp(), source_mtime, places=3)


class ServicesCatalogSearchTests(unittest.TestCase):
    def _catalog(self, path: Path):
        return read_export_catalog(path)

    def test_search_matches_service_name_case_insensitively(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [
                    [11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"],
                    [12, "Борис", "Стрижки", 502, "Стрижка женская", 2000, 2000, 45, 2700, "да"],
                    [13, "Вера", "Маникюр", 503, "МАНИКЮР с покрытием", 2500, 2500, 90, 5400, "да"],
                ],
            )
            rows = self._catalog(path).rows

        self.assertEqual(len(filter_catalog_rows(rows, "")), 3)
        self.assertEqual(len(filter_catalog_rows(rows, "   ")), 3)
        self.assertEqual(
            [row.service_id for row in filter_catalog_rows(rows, "маникюр")],
            ["501", "503"],
        )
        self.assertEqual(len(filter_catalog_rows(rows, "стрижка")), 1)
        self.assertEqual(filter_catalog_rows(rows, "массаж"), [])

    def test_search_does_not_fall_back_to_other_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_export(
                Path(directory) / "yclients_78021_staff_services_price.xlsx",
                [[11, "Анна", "Маникюр", 501, "Маникюр классический", 1500, 1500, 60, 3600, "да"]],
            )
            rows = self._catalog(path).rows

        self.assertEqual(filter_catalog_rows(rows, "Анна"), [])
        self.assertEqual(filter_catalog_rows(rows, "501"), [])


class ServicesCatalogFormattingTests(unittest.TestCase):
    def test_price_formatting_marks_unknowns(self) -> None:
        self.assertEqual(format_price(1500, 1500), "1 500 ₽")
        self.assertEqual(format_price(1000, 2500), "от 1 000 до 2 500 ₽")
        self.assertEqual(format_price(1000, None), "от 1 000 ₽")
        self.assertEqual(format_price(None, 2500), "до 2 500 ₽")
        self.assertEqual(format_price(None, None), NO_DATA)

    def test_duration_formatting_marks_unknowns(self) -> None:
        self.assertEqual(format_duration(60), "60 мин")
        self.assertEqual(format_duration(62.5), "62,5 мин")
        self.assertEqual(format_duration(None), NO_DATA)


if __name__ == "__main__":
    unittest.main()
