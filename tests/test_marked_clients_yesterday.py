"""Выгрузка «Клиенты с меткой»: только база contact_log.sqlite3."""

from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from openpyxl import load_workbook

from dashboard.contact_log import ContactLogStore
from dashboard.invite_marks import mark_key

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import marked_clients_yesterday as report  # noqa: E402

COMPANY = "78021"
OTHER = "183947"
CATEGORY = "Парикмахерский зал"


def record(
    *,
    company: str = COMPANY,
    day: str = "2026-12-05",
    client: str = "79636510368",
    name: str = "Романенко Ольга",
    admin: str = "Михальцова Дарья",
    contact: str = "whatsapp",
    delivery: str = "delivered",
    dnd: int = 0,
    comment: str = "не берет",
) -> dict:
    window = f"{day}T10:00:00+03:00"
    return {
        "mark_key": mark_key("11", window, client, CATEGORY, company_id=company),
        "company_id": company,
        "work_date": day,
        "imported_at": f"{day}T11:00:00",
        "admin_id": "adm-02",
        "admin_name": admin,
        "client_key": client,
        "client_name": name,
        "phone": client,
        "staff_id": "11",
        "staff_name": "Айя Акбарали",
        "category": CATEGORY,
        "window_start": window,
        "window_text": f"{day[8:10]}.{day[5:7]}.{day[:4]} 10:00",
        "contact_status": contact,
        "delivery_status": delivery,
        "do_not_disturb": dnd,
        "comment": comment,
        "marked_at": f"{day}T11:00:00",
        "updated_at": f"{day}T11:00:00",
    }


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._temporary_directory.name)
        self.output = self.directory / "out"
        self.db = self.directory / "contact_log.sqlite3"
        self.store = ContactLogStore(self.db)
        for item in (
            record(),
            record(
                day="2026-12-06",
                company=OTHER,
                client="79160000002",
                name="Клиент Два",
                admin="Зимилова О.",
                contact="call",
                delivery="",
                comment="уже подстригся",
            ),
        ):
            self.store.upsert_mark(item)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def run_main(self, argv) -> tuple[int, str]:
        output = StringIO()
        with redirect_stdout(output):
            code = report.main(argv)
        return code, output.getvalue()

    def files(self) -> list[Path]:
        return sorted(self.output.glob("Клиенты_с_меткой_*.xlsx"))

    def test_all_writes_timestamped_file_with_columns(self) -> None:
        code, output = self.run_main(
            ["--all", "--db", str(self.db), "--output-dir", str(self.output)]
        )

        self.assertEqual(code, 0)
        self.assertIn("Найдено клиентов с меткой: 2", output)
        files = self.files()
        self.assertEqual(len(files), 1)
        self.assertRegex(
            files[0].name, r"^Клиенты_с_меткой_\d{8}_\d{6}\.xlsx$"
        )
        workbook = load_workbook(files[0])
        sheet = workbook.active
        header = [cell.value for cell in next(sheet.iter_rows(max_row=1))]
        self.assertEqual(tuple(header), report.COLUMNS)
        rows = list(sheet.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(rows), 2)
        values = {row[1]: row for row in rows}
        first = values[COMPANY]
        self.assertEqual(first[0], "05.12.2026")
        self.assertEqual(first[2], "Михальцова Дарья")
        self.assertEqual(first[5], "Отправил WhatsApp · Доставлено")
        self.assertEqual(first[6], "не берет")
        self.assertEqual(first[7], "Айя Акбарали")
        self.assertEqual(first[8], CATEGORY)
        self.assertIn(first[10], (None, ""))
        workbook.close()

    def test_date_filter_uses_work_date(self) -> None:
        code, _output = self.run_main(
            [
                "--date",
                "2026-12-05",
                "--db",
                str(self.db),
                "--output-dir",
                str(self.output),
            ]
        )

        self.assertEqual(code, 0)
        self.assertRegex(self.files()[0].name, r"_20261205_\d{6}\.xlsx$")
        workbook = load_workbook(self.files()[0])
        rows = list(workbook.active.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], COMPANY)
        workbook.close()

    def test_company_filter(self) -> None:
        code, _output = self.run_main(
            [
                "--all",
                "--company",
                OTHER,
                "--db",
                str(self.db),
                "--output-dir",
                str(self.output),
            ]
        )

        self.assertEqual(code, 0)
        workbook = load_workbook(self.files()[0])
        rows = list(workbook.active.iter_rows(min_row=2, values_only=True))
        self.assertEqual([row[1] for row in rows], [OTHER])
        self.assertEqual(rows[0][5], "Позвонил")
        workbook.close()

    def test_no_marks_prints_message_without_file(self) -> None:
        empty_db = self.directory / "empty.sqlite3"

        code, output = self.run_main(
            [
                "--date",
                "2026-12-01",
                "--db",
                str(empty_db),
                "--output-dir",
                str(self.output),
            ]
        )

        self.assertEqual(code, 0)
        self.assertIn("метки не найдены", output)
        self.assertEqual(self.files(), [])

    def test_do_not_disturb_and_delivery_are_in_mark(self) -> None:
        self.store.upsert_mark(
            record(
                client="79160000003",
                name="Клиент Три",
                contact="telegram",
                delivery="not_delivered_telegram",
                dnd=1,
            )
        )

        code, _output = self.run_main(
            [
                "--date",
                "2026-12-05",
                "--db",
                str(self.db),
                "--output-dir",
                str(self.output),
            ]
        )

        self.assertEqual(code, 0)
        workbook = load_workbook(self.files()[0])
        rows = list(workbook.active.iter_rows(min_row=2, values_only=True))
        marks = {row[4]: row[5] for row in rows}
        self.assertEqual(
            marks["79636510368"], "Отправил WhatsApp · Доставлено"
        )
        self.assertEqual(
            marks["79160000003"],
            "Отправил Telegram · Не доставлено Telegram · Не беспокоить",
        )
        workbook.close()


    def test_rows_without_mark_are_skipped_by_default(self) -> None:
        self.store.upsert_mark(
            record(
                client="79160000004",
                name="Клиент Четыре",
                contact="",
                delivery="",
                comment="",
            )
        )

        code, output = self.run_main(
            [
                "--date",
                "2026-12-05",
                "--db",
                str(self.db),
                "--output-dir",
                str(self.output),
            ]
        )

        self.assertEqual(code, 0)
        self.assertIn("Найдено клиентов с меткой: 1", output)
        workbook = load_workbook(self.files()[0])
        rows = list(workbook.active.iter_rows(min_row=2, values_only=True))
        self.assertEqual([row[4] for row in rows], ["79636510368"])
        workbook.close()

    def test_include_unmarked_returns_all_rows(self) -> None:
        self.store.upsert_mark(
            record(
                client="79160000004",
                name="Клиент Четыре",
                contact="",
                delivery="",
                comment="",
            )
        )

        code, output = self.run_main(
            [
                "--date",
                "2026-12-05",
                "--include-unmarked",
                "--db",
                str(self.db),
                "--output-dir",
                str(self.output),
            ]
        )

        self.assertEqual(code, 0)
        self.assertIn("Найдено клиентов с меткой: 2", output)
        workbook = load_workbook(self.files()[0])
        rows = list(workbook.active.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(rows), 2)
        workbook.close()


if __name__ == "__main__":
    unittest.main()

