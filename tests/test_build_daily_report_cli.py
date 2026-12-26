from __future__ import annotations

import io
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build_daily_report as cli  # noqa: E402
from dashboard.admin_registry import AdminRegistry, Administrator  # noqa: E402
from dashboard.contact_log import ContactLogStore  # noqa: E402
from dashboard.daily_report import (  # noqa: E402
    DailyReport,
    ReportHeader,
    RevenueBlock,
    RevenueDay,
    call_sheet_header,
)
from dashboard.daily_report_sheets import (  # noqa: E402
    CALL_HEADER_ROW,
    CALL_TITLE,
    SUMMARY_TITLE,
    write_report_to_sheets,
)
from dashboard.daily_report_xlsx import CALL_SHEET, SUMMARY_SHEET  # noqa: E402
from dashboard.invite_marks import mark_key  # noqa: E402
from dashboard.sheets.client import GoogleSheetsClient  # noqa: E402
from dashboard.who_to_invite import WhoToInvite  # noqa: E402

COMPANIES = "78021,99817,183947,578943"


class _FailingRequest:
    def execute(self):
        raise RuntimeError("Google недоступен")


class _FailingValues:
    def get(self, **kwargs):
        return _FailingRequest()

    def append(self, **kwargs):
        return _FailingRequest()

    def update(self, **kwargs):
        return _FailingRequest()


class _FailingSpreadsheets:
    def get(self, **kwargs):
        return _FailingRequest()

    def batchUpdate(self, **kwargs):
        return _FailingRequest()

    def values(self):
        return _FailingValues()


class FailingService:
    """Поддельный сервис Google API: любой запрос падает без сети."""

    def spreadsheets(self):
        return _FailingSpreadsheets()


def _minimal_report(*, release_id: str = "DR-78021-20261118-01") -> DailyReport:
    day = date(2026, 11, 18)
    header = ReportHeader(
        company_id="78021",
        company_title="Точка красоты",
        work_date=day,
        administrator=Administrator(id="adm-01", name="Иванова Мария"),
        release_id=release_id,
        task_id="daily-report-78021-20261118",
        generated_at=datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc),
        timezone_name="Europe/Moscow",
    )
    revenue = RevenueBlock(
        days=(
            RevenueDay(
                day=day,
                label="Сегодня",
                records_total=1,
                cancelled=0,
                pending=0,
                confirmed=1,
                visited=0,
                amount=1500.0,
                cancelled_amount=0.0,
            ),
        )
    )
    return DailyReport(
        header=header,
        revenue=revenue,
        gantt=(),
        problems=(),
        windows=(),
        calls=(),
    )


class CompanyIdParsingTests(unittest.TestCase):
    def test_single_company(self) -> None:
        self.assertEqual(cli.parse_company_ids("78021"), (("78021",), ()))

    def test_four_companies_keep_order(self) -> None:
        self.assertEqual(
            cli.parse_company_ids(COMPANIES),
            (("78021", "99817", "183947", "578943"), ()),
        )

    def test_spaces_semicolons_and_duplicates(self) -> None:
        self.assertEqual(
            cli.parse_company_ids(" 78021 , 99817;183947,,78021 "),
            (("78021", "99817", "183947"), ()),
        )

    def test_invalid_values_are_collected(self) -> None:
        ids, invalid = cli.parse_company_ids("78021,abc,99817,54-8943")

        self.assertEqual(ids, ("78021", "99817"))
        self.assertEqual(invalid, ("abc", "54-8943"))

    def test_empty_value_uses_default_company(self) -> None:
        self.assertEqual(cli.resolve_company_ids(None), (("78021",), ()))
        self.assertEqual(cli.resolve_company_ids(""), (("78021",), ()))


class OutputPathTests(unittest.TestCase):
    def test_single_company_with_output(self) -> None:
        path = cli._output_path(
            "78021",
            date(2026, 11, 30),
            output="custom.xlsx",
            output_dir=Path("reports"),
            single=True,
        )

        self.assertEqual(path, Path("custom.xlsx"))

    def test_single_company_default_name(self) -> None:
        path = cli._output_path(
            "78021",
            date(2026, 11, 30),
            output=None,
            output_dir=Path("reports"),
            single=True,
        )

        self.assertEqual(path.name, "Отчёт_78021_20261130.xlsx")
        self.assertEqual(path.parent, Path("reports"))

    def test_multi_company_uses_output_dir(self) -> None:
        path = cli._output_path(
            "578943",
            date(2026, 11, 30),
            output=None,
            output_dir=Path("reports"),
            single=False,
        )

        self.assertEqual(path.name, "Отчёт_578943_20261130.xlsx")
        self.assertEqual(path.parent, Path("reports"))

    def test_multi_company_ignores_single_output(self) -> None:
        path = cli._output_path(
            "99817",
            date(2026, 11, 30),
            output="custom.xlsx",
            output_dir=Path("reports"),
            single=False,
        )

        self.assertEqual(path.name, "Отчёт_99817_20261130.xlsx")


def _ok_builder(company_id, work_date, **kwargs):
    return cli.BranchResult(
        company_id=company_id, output=kwargs["output"], daily=None
    )


def _run_main(argv, builder):
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        mock.patch.object(cli, "VisitHistoryStore", return_value=object()),
        mock.patch.object(cli, "load_rules", return_value=None),
        mock.patch.object(cli, "_load_service_rules", return_value={}),
        mock.patch.object(cli, "configured_company_ids", return_value=[]),
        mock.patch.object(
            cli,
            "branch_timezone",
            side_effect=lambda company_id: ZoneInfo("Europe/Moscow"),
        ),
        mock.patch.object(
            cli, "build_report_for_company", side_effect=builder
        ),
        mock.patch.object(cli, "_print_summary"),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class ArgumentValidationTests(unittest.TestCase):
    def test_output_with_multiple_companies_is_rejected(self) -> None:
        calls: list[str] = []

        def builder(company_id, work_date, **kwargs):
            calls.append(company_id)
            return _ok_builder(company_id, work_date, **kwargs)

        code, _stdout, stderr = _run_main(
            [
                "--company",
                "78021,99817",
                "--output",
                "report.xlsx",
            ],
            builder,
        )

        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("--output-dir", stderr)
        self.assertEqual(calls, [])

    def test_admin_registry_with_multiple_companies_is_rejected(self) -> None:
        code, _stdout, stderr = _run_main(
            [
                "--company",
                "78021,99817",
                "--admin-registry",
                "users.yaml",
            ],
            _ok_builder,
        )

        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("одного филиала", stderr)

    def test_invalid_company_id_is_rejected(self) -> None:
        code, _stdout, stderr = _run_main(
            ["--company", "78021,abc"], _ok_builder
        )

        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("abc", stderr)

    def test_output_dir_pointing_to_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "file.txt"
            target.write_text("x", encoding="utf-8")
            code, _stdout, stderr = _run_main(
                ["--company", "78021", "--output-dir", str(target)],
                _ok_builder,
            )

        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("указывает на файл", stderr)

    def test_output_dir_is_created(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory) / "reports"
            seen: dict[str, Path] = {}

            def builder(company_id, work_date, **kwargs):
                seen[company_id] = kwargs["output"]
                return _ok_builder(company_id, work_date, **kwargs)

            code, _stdout, _stderr = _run_main(
                [
                    "--company",
                    "78021,99817",
                    "--date",
                    "2026-11-30",
                    "--output-dir",
                    str(output_dir),
                ],
                builder,
            )

            self.assertEqual(code, cli.EXIT_OK)
            self.assertTrue(output_dir.is_dir())
            self.assertEqual(
                seen["78021"], output_dir / "Отчёт_78021_20261130.xlsx"
            )
            self.assertEqual(
                seen["99817"], output_dir / "Отчёт_99817_20261130.xlsx"
            )

    def test_single_company_output_is_used_as_path(self) -> None:
        seen: dict[str, Path] = {}

        def builder(company_id, work_date, **kwargs):
            seen[company_id] = kwargs["output"]
            return _ok_builder(company_id, work_date, **kwargs)

        code, _stdout, _stderr = _run_main(
            ["--company", "78021", "--output", "custom.xlsx"],
            builder,
        )

        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(seen["78021"], Path("custom.xlsx"))


class RunIsolationTests(unittest.TestCase):
    def test_one_branch_failure_does_not_stop_others(self) -> None:
        calls: list[str] = []

        def builder(company_id, work_date, **kwargs):
            calls.append(company_id)
            if company_id == "99817":
                raise cli.BranchReportError("нет активных администраторов")
            if company_id == "578943":
                raise RuntimeError("сеть недоступна")
            return _ok_builder(company_id, work_date, **kwargs)

        code, stdout, stderr = _run_main(
            ["--company", COMPANIES, "--date", "2026-11-30"], builder
        )

        self.assertEqual(code, cli.EXIT_PARTIAL)
        self.assertEqual(calls, ["78021", "99817", "183947", "578943"])
        self.assertIn("создано 2 из 4", stdout)
        self.assertIn("78021", stdout)
        self.assertIn("183947", stdout)
        self.assertIn("99817 — нет активных администраторов", stdout)
        self.assertIn("578943 — RuntimeError: сеть недоступна", stdout)
        self.assertIn("Ошибка по филиалу 99817", stderr)
        self.assertIn(
            "Ошибка по филиалу 578943 (RuntimeError)", stderr
        )

    def test_all_branches_failed_returns_3(self) -> None:
        def builder(company_id, work_date, **kwargs):
            raise cli.BranchReportError("данных нет")

        code, stdout, stderr = _run_main(
            ["--company", "78021,99817"], builder
        )

        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertIn("создано 0 из 2", stdout)
        self.assertIn("78021 — данных нет", stdout)
        self.assertIn("99817 — данных нет", stdout)
        self.assertIn("Ошибка по филиалу 78021", stderr)

    def test_all_branches_success_returns_0(self) -> None:
        code, stdout, stderr = _run_main(
            ["--company", "78021,99817"], _ok_builder
        )

        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("создано 2 из 2", stdout)
        self.assertIn("Ошибок нет.", stdout)
        self.assertNotIn("Ошибка по филиалу", stderr)

    def test_branch_order_matches_command_line(self) -> None:
        calls: list[str] = []

        def builder(company_id, work_date, **kwargs):
            calls.append(company_id)
            return _ok_builder(company_id, work_date, **kwargs)

        _run_main(["--company", "578943,78021,99817"], builder)

        self.assertEqual(calls, ["578943", "78021", "99817"])


class HistoryFreshnessTests(unittest.TestCase):
    """Этап «Обновляю историю»: файл не формируется на устаревшей истории."""

    def row(
        self,
        *,
        status: str | None,
        updated_at: str | None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict:
        work_date = date(2026, 12, 2)
        return {
            "company_id": "78021",
            "company_title": "Салон",
            "start_date": (start_date or work_date - timedelta(days=600)).isoformat(),
            "end_date": (end_date or work_date + timedelta(days=30)).isoformat(),
            "status": status,
            "fetched_count": 0,
            "stored_count": 0,
            "technical_excluded": 0,
            "error": None,
            "updated_at": updated_at,
        }

    def store(self, row):
        class Store:
            def latest_coverage(self, company_id):
                return row

        return Store()

    def test_stale_history_stops_the_stage(self) -> None:
        stale = self.store(
            self.row(status="complete", updated_at="2026-12-01T10:00:00+00:00")
        )

        with self.assertRaises(cli.BranchReportError) as caught:
            cli.ensure_fresh_history(stale, "78021", date(2026, 12, 2))

        self.assertIn(cli.STAGE_HISTORY, str(caught.exception))
        self.assertIn("устарела", str(caught.exception))

    def test_incomplete_history_stops_the_stage(self) -> None:
        incomplete = self.store(
            self.row(status="partial", updated_at="2026-12-02T10:00:00+00:00")
        )

        with self.assertRaises(cli.BranchReportError) as caught:
            cli.ensure_fresh_history(incomplete, "78021", date(2026, 12, 2))

        self.assertIn(cli.STAGE_HISTORY, str(caught.exception))
        self.assertIn("не загружена полностью", str(caught.exception))

    def test_missing_history_stops_the_stage(self) -> None:
        with self.assertRaises(cli.BranchReportError) as caught:
            cli.ensure_fresh_history(self.store(None), "78021", date(2026, 12, 2))

        self.assertIn("ещё не загружалась", str(caught.exception))

    def test_narrow_period_stops_the_stage(self) -> None:
        narrow = self.store(
            self.row(
                status="complete",
                updated_at="2026-12-02T10:00:00+00:00",
                start_date=date(2026, 1, 1),
                end_date=date(2027, 1, 1),
            )
        )

        with self.assertRaises(cli.BranchReportError) as caught:
            cli.ensure_fresh_history(narrow, "78021", date(2026, 12, 2))

        self.assertIn("не покрывает окно", str(caught.exception))

    def test_fresh_history_passes(self) -> None:
        fresh = self.store(
            self.row(status="complete", updated_at="2026-12-02T10:00:00+00:00")
        )

        cli.ensure_fresh_history(fresh, "78021", date(2026, 12, 2))


class FormatArgumentTests(unittest.TestCase):
    def test_default_format_is_xlsx(self) -> None:
        args = cli.parse_args([])

        self.assertEqual(args.format, "xlsx")

    def test_format_choices_are_accepted(self) -> None:
        for value in ("xlsx", "sheets", "both"):
            self.assertEqual(cli.parse_args(["--format", value]).format, value)

    def test_invalid_format_is_usage_error(self) -> None:
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                cli.parse_args(["--format", "docx"])

        self.assertEqual(caught.exception.code, 2)


class WriteOutputsTests(unittest.TestCase):
    def test_default_xlsx_writes_file_without_sheets(self) -> None:
        seen: list[DailyReport] = []
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            outputs = cli.write_report_outputs(
                _minimal_report(),
                output,
                sheets_writer=seen.append,
            )

            self.assertTrue(output.exists())
            self.assertEqual(outputs.xlsx_path, output)
            self.assertFalse(outputs.sheets_written)
            self.assertIsNone(outputs.sheets_error)
        self.assertEqual(seen, [])

    def test_both_writes_xlsx_first_and_keeps_file_on_google_error(self) -> None:
        seen: list[tuple[str, bool]] = []
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            def failing_sheets(daily: DailyReport) -> None:
                seen.append(("sheets", output.exists()))
                raise RuntimeError("Google недоступен")

            outputs = cli.write_report_outputs(
                _minimal_report(),
                output,
                report_format="both",
                administrators=(),
                sheets_writer=failing_sheets,
            )

            self.assertTrue(output.exists())
            self.assertEqual(outputs.xlsx_path, output)
            self.assertFalse(outputs.sheets_written)
            self.assertIn("Google недоступен", outputs.sheets_error or "")
        self.assertEqual(seen, [("sheets", True)])

    def test_both_success_keeps_xlsx_and_marks_sheets_written(self) -> None:
        seen: list[DailyReport] = []
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            outputs = cli.write_report_outputs(
                _minimal_report(),
                output,
                report_format="both",
                administrators=(),
                sheets_writer=seen.append,
            )

            self.assertTrue(output.exists())
            self.assertTrue(outputs.sheets_written)
            self.assertIsNone(outputs.sheets_error)
        self.assertEqual(len(seen), 1)

    def test_sheets_only_success_skips_xlsx(self) -> None:
        seen: list[DailyReport] = []
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            outputs = cli.write_report_outputs(
                _minimal_report(),
                output,
                report_format="sheets",
                sheets_writer=seen.append,
            )

            self.assertFalse(output.exists())
            self.assertIsNone(outputs.xlsx_path)
            self.assertTrue(outputs.sheets_written)
        self.assertEqual(len(seen), 1)

    def test_sheets_only_error_raises_branch_sheets_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            def failing_sheets(daily: DailyReport) -> None:
                raise RuntimeError("нет доступа к таблице")

            with self.assertRaises(cli.BranchSheetsError) as caught:
                cli.write_report_outputs(
                    _minimal_report(),
                    output,
                    report_format="sheets",
                    sheets_writer=failing_sheets,
                )

            self.assertFalse(output.exists())
        self.assertIn("нет доступа к таблице", str(caught.exception))

    def test_google_api_error_keeps_xlsx(self) -> None:
        client = GoogleSheetsClient(
            service_account_json="missing-key.json",
            spreadsheet_id="test-table",
            retries=0,
            timeout=1.0,
            sleep=lambda _seconds: None,
            service=FailingService(),
        )
        settings = {"sheet_summary": "Сводка", "sheet_calls": "Кого позвать"}
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            outputs = cli.write_report_outputs(
                _minimal_report(),
                output,
                report_format="both",
                administrators=(),
                sheets_writer=lambda daily: write_report_to_sheets(
                    daily, settings=settings, client=client
                ),
            )

            self.assertTrue(output.exists())
            self.assertEqual(outputs.xlsx_path, output)
            self.assertFalse(outputs.sheets_written)
            self.assertIn("Google недоступен", outputs.sheets_error or "")

    def test_dry_run_writes_no_file_and_no_sheets(self) -> None:
        seen: list[DailyReport] = []
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            outputs = cli.write_report_outputs(
                _minimal_report(),
                output,
                report_format="both",
                administrators=(),
                sheets_writer=seen.append,
                dry_run=True,
            )

            self.assertFalse(output.exists())
            self.assertIsNone(outputs.xlsx_path)
            self.assertFalse(outputs.sheets_written)
            self.assertIsNone(outputs.sheets_error)
        self.assertEqual(len(seen), 1)

    def test_dry_run_without_writer_skips_old_sheets_export(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            with mock.patch.object(cli, "write_report_to_sheets") as old:
                outputs = cli.write_report_outputs(
                    _minimal_report(),
                    output,
                    report_format="sheets",
                    sheets_settings={"sheet_calls": "Кого позвать"},
                    dry_run=True,
                )

            old.assert_not_called()
        self.assertFalse(outputs.sheets_written)
        self.assertFalse(output.exists())

    def test_custom_writer_replaces_old_sheets_export(self) -> None:
        seen: list[DailyReport] = []
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "report.xlsx"

            with mock.patch.object(cli, "write_report_to_sheets") as old:
                outputs = cli.write_report_outputs(
                    _minimal_report(),
                    output,
                    report_format="sheets",
                    sheets_writer=seen.append,
                )

            old.assert_not_called()
        self.assertTrue(outputs.sheets_written)
        self.assertEqual(len(seen), 1)
        self.assertFalse(output.exists())


class MainFormatTests(unittest.TestCase):
    def test_sheets_only_success_returns_0(self) -> None:
        seen: list[str] = []

        def builder(company_id, work_date, **kwargs):
            seen.append(kwargs["report_format"])
            return cli.BranchResult(
                company_id=company_id,
                output=None,
                daily=None,
                sheets_written=True,
            )

        code, stdout, stderr = _run_main(
            ["--company", "78021", "--format", "sheets"], builder
        )

        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(seen, ["sheets"])
        self.assertIn("78021 — Google Таблицы", stdout)
        self.assertIn("Ошибок нет.", stdout)
        self.assertNotIn("Ошибка", stderr)

    def test_sheets_only_error_returns_4(self) -> None:
        def builder(company_id, work_date, **kwargs):
            raise cli.BranchSheetsError("нет доступа к таблице")

        code, stdout, stderr = _run_main(
            ["--company", "78021", "--format", "sheets"], builder
        )

        self.assertEqual(code, cli.EXIT_SHEETS)
        self.assertIn("создано 0 из 1", stdout)
        self.assertIn("Ошибки Google Таблиц", stdout)
        self.assertIn("нет доступа к таблице", stdout)
        self.assertIn("Ошибка Google Таблиц по филиалу 78021", stderr)

    def test_both_with_google_error_keeps_xlsx_and_returns_4(self) -> None:
        seen: list[str] = []

        def builder(company_id, work_date, **kwargs):
            seen.append(kwargs["report_format"])
            return cli.BranchResult(
                company_id=company_id,
                output=kwargs["output"],
                daily=None,
                sheets_error="Google недоступен",
            )

        code, stdout, _stderr = _run_main(
            ["--company", "78021", "--format", "both"], builder
        )

        self.assertEqual(code, cli.EXIT_SHEETS)
        self.assertEqual(seen, ["both"])
        self.assertIn("Отчёт_78021_", stdout)
        self.assertIn("Ошибки Google Таблиц", stdout)
        self.assertIn("Google недоступен", stdout)

    def test_build_error_and_google_error_is_not_only_sheets(self) -> None:
        def builder(company_id, work_date, **kwargs):
            if company_id == "78021":
                raise cli.BranchSheetsError("нет доступа к таблице")
            raise cli.BranchReportError("данных нет")

        code, stdout, _stderr = _run_main(
            ["--company", "78021,99817", "--format", "sheets"], builder
        )

        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertIn("создано 0 из 2", stdout)
        self.assertIn("Ошибки Google Таблиц", stdout)
        self.assertIn("данных нет", stdout)


class _CycleSheetsClient:
    """Минимальный поддельный клиент Google Sheets для суточного цикла."""

    def __init__(
        self,
        sheets: dict[str, list[list[str]]],
        *,
        fail_on: str | None = None,
    ) -> None:
        self.sheets = {
            name: [list(row) for row in rows]
            for name, rows in sheets.items()
        }
        self.cleared: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str]] = []
        self.requests: list[dict] = []
        self.fail_on = fail_on

    @staticmethod
    def _start_row(range_a1: str) -> int:
        digits = "".join(char for char in str(range_a1 or "") if char.isdigit())
        return max(int(digits or "1"), 1)

    def read_values(self, sheet: str, range_a1: str) -> list[list[str]]:
        del range_a1
        return [list(row) for row in self.sheets.get(sheet, [])]

    def spreadsheet_sheets(self) -> list[dict]:
        entries: list[dict] = []
        for sheet_id, name in enumerate(self.sheets):
            entries.append(
                {
                    "properties": {
                        "sheetId": sheet_id,
                        "title": name,
                        "gridProperties": {"rowCount": 1000, "columnCount": 26},
                    }
                }
            )
        return entries

    def batch_update(self, requests: list[dict]) -> dict:
        for request in requests:
            self.requests.append(request)
        return {"replies": []}

    def clear_values(self, sheet: str, range_a1: str) -> dict[str, str]:
        if self.fail_on == sheet:
            raise RuntimeError(f"Google недоступен: {sheet}")
        self.cleared.append((sheet, range_a1))
        start = self._start_row(range_a1) - 1
        existing = [list(row) for row in self.sheets.get(sheet, [])]
        # Как в Google Таблицах: очистка с N-й строки не трогает строки выше.
        self.sheets[sheet] = existing[:start]
        return {"clearedRange": range_a1}

    def write_values(
        self,
        sheet: str,
        range_a1: str,
        values: list[list[str]],
        *,
        value_input_option: str = "USER_ENTERED",
    ) -> dict[str, str]:
        del value_input_option
        if self.fail_on == sheet:
            raise RuntimeError(f"Google недоступен: {sheet}")
        self.writes.append((sheet, range_a1))
        grid = [list(row) for row in values]
        start = self._start_row(range_a1) - 1
        existing = [list(row) for row in self.sheets.get(sheet, [])]
        head = existing[:start]
        while len(head) < start:
            head.append([])
        self.sheets[sheet] = head + grid
        return {"updatedRange": range_a1}


def _cycle_sheet() -> dict[str, list[list[str]]]:
    """Лист «Кого позвать» в текущей раскладке: шапка 1–9, клиент с 10-й."""
    headers = list(call_sheet_header())
    row = [""] * len(headers)
    for name, value in {
        "mark_key": "mk-1",
        "client_key": "79001112233",
        "company_id": "78021",
        "Клиент": "Анна",
        "Как связались": "WhatsApp",
        "Комментарий": "перезвонить утром",
    }.items():
        row[headers.index(name)] = value
    return {
        CALL_SHEET: [
            [CALL_TITLE],
            ["Дата работы", "18.11.2026"],
            ["Филиал", "Точка красоты (филиал 78021)"],
            ["Администратор", "Иванова Мария"],
            ["release_id", "DR-78021-20261117-01"],
            ["Горизонт", "Сегодня 18.11"],
            ["Сводка", "клиентов 1"],
            [""],
            headers,
            row,
        ]
    }


def _echo_builder(seen: list[dict]):
    def builder(company_id, work_date, **kwargs):
        seen.append(kwargs)
        return cli.BranchResult(
            company_id=company_id,
            output=None,
            daily=None,
            sheets_written=True,
        )

    return builder


class DailyCycleArgumentTests(unittest.TestCase):
    def test_flags_default_off(self) -> None:
        args = cli.parse_args([])

        self.assertFalse(args.daily_cycle)
        self.assertFalse(args.dry_run)

    def test_dry_run_without_cycle_is_usage_error(self) -> None:
        code, _stdout, stderr = _run_main(
            ["--company", "78021", "--format", "sheets", "--dry-run"],
            _echo_builder([]),
        )

        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("--daily-cycle", stderr)

    def test_daily_cycle_requires_sheets_format(self) -> None:
        code, _stdout, stderr = _run_main(
            ["--company", "78021", "--daily-cycle"],
            _echo_builder([]),
        )

        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("--format", stderr)

    def test_daily_cycle_flags_reach_branch_builder(self) -> None:
        seen: list[dict] = []

        code, _stdout, _stderr = _run_main(
            [
                "--company",
                "78021",
                "--format",
                "sheets",
                "--daily-cycle",
                "--dry-run",
            ],
            _echo_builder(seen),
        )

        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0]["daily_cycle"])
        self.assertTrue(seen[0]["dry_run"])
        self.assertFalse(seen[0]["reset_sheet"])

    def test_reset_sheet_without_cycle_is_usage_error(self) -> None:
        code, _stdout, stderr = _run_main(
            ["--company", "78021", "--format", "sheets", "--reset-sheet"],
            _echo_builder([]),
        )

        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("--reset-sheet", stderr)

    def test_reset_sheet_requires_sheets_format(self) -> None:
        code, _stdout, stderr = _run_main(
            ["--company", "78021", "--daily-cycle", "--reset-sheet"],
            _echo_builder([]),
        )

        self.assertEqual(code, cli.EXIT_USAGE)
        self.assertIn("--format", stderr)

    def test_reset_sheet_flag_reaches_branch_builder(self) -> None:
        seen: list[dict] = []

        code, _stdout, _stderr = _run_main(
            [
                "--company",
                "78021",
                "--format",
                "both",
                "--daily-cycle",
                "--reset-sheet",
                "--dry-run",
            ],
            _echo_builder(seen),
        )

        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0]["reset_sheet"])
        self.assertTrue(seen[0]["dry_run"])
        self.assertEqual(seen[0]["report_format"], "both")


class DryRunPrintingTests(unittest.TestCase):
    def _summary(self, **kwargs) -> str:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            cli._print_summary(_minimal_report(), None, **kwargs)
        return stdout.getvalue()

    def test_dry_run_summary_says_nothing_written(self) -> None:
        text = self._summary(dry_run=True)

        self.assertIn("пробный запуск, ничего не записано", text)
        self.assertNotIn("записаны", text)
        self.assertNotIn("лист «Кого позвать» записан", text)

    def test_plain_sheets_summary_is_unchanged(self) -> None:
        text = self._summary(sheets_written=True)

        self.assertIn("листы «Сводка» и «Кого позвать» записаны", text)

    def test_final_summary_of_dry_run_says_nothing_written(self) -> None:
        created = [
            cli.BranchResult(
                company_id="78021", output=None, daily=None, dry_run=True
            )
        ]
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            cli._print_final_summary(
                ("78021",), created, [], dry_run=True
            )
        text = stdout.getvalue()

        self.assertIn("ничего не записано", text)
        self.assertIn("Собраны:", text)
        self.assertNotIn("Google Таблицы", text)


class DailyCycleOrderTests(unittest.TestCase):
    def test_history_failure_keeps_sheet_and_stores_marks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ContactLogStore(Path(directory) / "contact_log.sqlite3")
            sheets = dict(_cycle_sheet())
            sheets[SUMMARY_SHEET] = [["старая сводка"]]
            client = _CycleSheetsClient(sheets)
            registry = AdminRegistry(
                company_id="78021",
                administrators=(Administrator(id="adm-01", name="Иванова Мария"),),
            )

            def history(*args, **kwargs):
                raise cli.BranchReportError(
                    "Обновляю историю: YCLIENTS недоступен"
                )

            with (
                mock.patch.object(
                    cli, "load_admin_registry", return_value=registry
                ),
                mock.patch.object(
                    cli, "ensure_history_loaded", side_effect=history
                ),
                mock.patch.object(cli, "load_three_day_report") as load_report,
            ):
                with self.assertRaises(cli.BranchReportError) as caught:
                    cli.build_report_for_company(
                        "78021",
                        date(2026, 11, 18),
                        now=datetime(
                            2026, 11, 18, 9, 0, tzinfo=timezone.utc
                        ),
                        admin_id=None,
                        admin_registry_path=None,
                        output=Path(directory) / "report.xlsx",
                        allow_no_shifts=False,
                        store=object(),
                        rules=None,
                        service_rules={},
                        report_format="sheets",
                        sheets_settings={
                            "sheet_calls": CALL_SHEET,
                            "sheet_summary": SUMMARY_SHEET,
                        },
                        daily_cycle=True,
                        marks_store=store,
                        sheets_client=client,
                    )

            self.assertIn("YCLIENTS", str(caught.exception))
            self.assertEqual(client.cleared, [])
            self.assertEqual(client.writes, [])
            self.assertEqual(
                client.sheets[CALL_SHEET], _cycle_sheet()[CALL_SHEET]
            )
            self.assertEqual(client.sheets[SUMMARY_SHEET], [["старая сводка"]])
            stored = store.get_mark("mk-1")
            self.assertIsNotNone(stored)
            self.assertEqual(stored["contact_status"], "whatsapp")
            self.assertEqual(stored["comment"], "перезвонить утром")
            load_report.assert_not_called()

    def test_history_loader_reports_failure_as_branch_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = cli.VisitHistoryStore(Path(directory) / "history.sqlite3")

            def failing_fetcher(company_id, start, end):
                raise RuntimeError("YCLIENTS недоступен")

            with self.assertRaises(cli.BranchReportError) as caught:
                cli.ensure_history_loaded(
                    store,
                    "78021",
                    date(2026, 11, 18),
                    fetcher=failing_fetcher,
                )

        self.assertIn("YCLIENTS", str(caught.exception))


class DailyCycleGoogleWriteTests(unittest.TestCase):
    """Сколько вызовов записи в Google делает полный суточный цикл."""

    def _run_cycle(
        self,
        directory: str,
        *,
        dry_run: bool,
        client,
        expect_error: type[BaseException] | None = None,
        sheet_settings: dict[str, str] | None = None,
    ):
        day = date(2026, 11, 18)
        registry = AdminRegistry(
            company_id="78021",
            administrators=(Administrator(id="adm-01", name="Иванова Мария"),),
        )
        store = ContactLogStore(Path(directory) / "contact_log.sqlite3")
        history = cli.VisitHistoryStore(Path(directory) / "history.sqlite3")
        paused = SimpleNamespace(
            excluded_keys=frozenset(), callbacks_due=frozenset()
        )
        settings = sheet_settings or {
            "sheet_calls": CALL_SHEET,
            "sheet_summary": SUMMARY_SHEET,
        }
        with (
            mock.patch.object(
                cli, "load_admin_registry", return_value=registry
            ),
            mock.patch.object(
                cli, "load_sheet_settings", return_value=settings
            ),
            mock.patch.object(cli, "ensure_history_loaded"),
            mock.patch.object(cli, "ensure_fresh_history"),
            mock.patch.object(
                cli,
                "load_three_day_report",
                return_value=[
                    {"date": day, "appointments": [], "staff": []}
                ],
            ),
            mock.patch.object(cli, "_load_shifts", return_value=None),
            mock.patch.object(cli, "build_load_check"),
            mock.patch.object(cli, "load_branch_config", return_value=None),
            mock.patch.object(
                cli, "_resolve_company_title", return_value="Точка красоты"
            ),
            mock.patch.object(
                cli, "_paused_pairs", return_value=(paused, 21)
            ),
            mock.patch.object(
                cli, "build_invite_queue", return_value=WhoToInvite(windows=())
            ),
            mock.patch.object(cli, "BranchSettingsStore"),
            mock.patch.object(
                cli.RecordExplanationStore, "load_for", return_value={}
            ),
            mock.patch.object(cli, "write_report_to_sheets") as old_export,
        ):
            arguments = dict(
                now=datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc),
                admin_id=None,
                admin_registry_path=None,
                output=Path(directory) / "report.xlsx",
                allow_no_shifts=True,
                store=history,
                rules=None,
                service_rules={},
                report_format="sheets",
                sheets_settings=settings,
                daily_cycle=True,
                dry_run=dry_run,
                marks_store=store,
                sheets_client=client,
            )
            if expect_error is not None:
                with self.assertRaises(expect_error) as caught:
                    cli.build_report_for_company("78021", day, **arguments)
                old_export.assert_not_called()
                return caught.exception
            result = cli.build_report_for_company("78021", day, **arguments)
        old_export.assert_not_called()
        return result

    def test_daily_cycle_dry_run_makes_no_write_calls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            client = _CycleSheetsClient({CALL_SHEET: [], SUMMARY_SHEET: []})

            result = self._run_cycle(directory, dry_run=True, client=client)

            self.assertEqual(client.writes, [])
            self.assertEqual(client.cleared, [])
            self.assertEqual(client.sheets[CALL_SHEET], [])
            self.assertEqual(client.sheets[SUMMARY_SHEET], [])
            self.assertFalse(result.sheets_written)
            self.assertTrue(result.dry_run)
            self.assertTrue(result.daily_cycle)
            self.assertIsNone(result.output)
            self.assertFalse((Path(directory) / "report.xlsx").exists())

    def test_daily_cycle_writes_both_sheets_without_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            client = _CycleSheetsClient({CALL_SHEET: [], SUMMARY_SHEET: []})

            result = self._run_cycle(directory, dry_run=False, client=client)

            self.assertEqual(
                [item[:2] for item in client.writes],
                [(CALL_SHEET, "A1"), (SUMMARY_SHEET, "A1")],
            )
            self.assertEqual(client.cleared, [])
            calls = client.sheets[CALL_SHEET]
            self.assertEqual(calls[0][0], CALL_TITLE)
            self.assertEqual(
                calls[CALL_HEADER_ROW - 1], list(call_sheet_header())
            )
            self.assertEqual(len(calls), CALL_HEADER_ROW)
            summary = client.sheets[SUMMARY_SHEET]
            self.assertEqual(summary[0][0], SUMMARY_TITLE)
            self.assertEqual(
                sum(1 for row in summary if row and row[0] == SUMMARY_TITLE),
                1,
            )
            self.assertTrue(result.sheets_written)
            self.assertTrue(result.daily_cycle)
            self.assertFalse(result.dry_run)
            self.assertFalse((Path(directory) / "report.xlsx").exists())

    def test_daily_cycle_twice_keeps_row_count_on_both_sheets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            client = _CycleSheetsClient({CALL_SHEET: [], SUMMARY_SHEET: []})

            self._run_cycle(directory, dry_run=False, client=client)
            calls_rows = len(client.sheets[CALL_SHEET])
            summary_rows = len(client.sheets[SUMMARY_SHEET])
            self._run_cycle(directory, dry_run=False, client=client)

            self.assertEqual(len(client.sheets[CALL_SHEET]), calls_rows)
            self.assertEqual(len(client.sheets[SUMMARY_SHEET]), summary_rows)
            self.assertEqual(
                sum(
                    1
                    for row in client.sheets[SUMMARY_SHEET]
                    if row and row[0] == SUMMARY_TITLE
                ),
                1,
            )

    def test_same_sheet_names_stop_before_write(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            client = _CycleSheetsClient({CALL_SHEET: [], SUMMARY_SHEET: []})

            error = self._run_cycle(
                directory,
                dry_run=False,
                client=client,
                expect_error=cli.BranchReportError,
                sheet_settings={
                    "sheet_calls": "Сводка",
                    "sheet_summary": "Сводка",
                },
            )

            self.assertIn("разные названия", str(error))
            self.assertEqual(client.writes, [])
            self.assertEqual(client.cleared, [])

    def test_summary_write_error_keeps_calls_sheet_written(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            client = _CycleSheetsClient(
                {CALL_SHEET: [], SUMMARY_SHEET: []}, fail_on=SUMMARY_SHEET
            )

            error = self._run_cycle(
                directory,
                dry_run=False,
                client=client,
                expect_error=cli.BranchSheetsError,
            )

            self.assertIsInstance(error, cli.BranchSheetsError)
            self.assertIn("Кого позвать", str(error))
            self.assertIn("Сводка", str(error))
            self.assertEqual(
                [item[:2] for item in client.writes], [(CALL_SHEET, "A1")]
            )
            self.assertEqual(
                client.sheets[CALL_SHEET][CALL_HEADER_ROW - 1],
                list(call_sheet_header()),
            )
            self.assertEqual(client.sheets[SUMMARY_SHEET], [])


    def test_marks_with_admin_and_date_are_loaded_before_rewrite(self) -> None:
        """Шапка прошлого выпуска читается до перезаписи листов."""
        with tempfile.TemporaryDirectory() as directory:
            headers = list(call_sheet_header())
            key = mark_key(
                "11",
                "2026-11-18T10:00:00+03:00",
                "79001112233",
                "Парикмахерский зал",
                company_id="78021",
            )
            data = [""] * len(headers)
            for name, value in {
                "mark_key": key,
                "client_key": "79001112233",
                "company_id": "78021",
                "Клиент": "Анна",
                "Телефон": "79001112233",
                "Как связались": "WhatsApp",
            }.items():
                data[headers.index(name)] = value
            sheets = dict(_cycle_sheet())
            sheets[CALL_SHEET] = [*sheets[CALL_SHEET][:8], headers, data]
            sheets[SUMMARY_SHEET] = [
                ["Ежедневный рабочий отчёт"],
                ["Дата работы", "18.11.2026 (среда)"],
                ["Филиал", "Точка красоты (филиал 78021)"],
                ["Администратор", "Иванова Мария"],
                [
                    "Выпуск",
                    "DR-78021-20261117-01 · задача daily-report-78021-20261117 · "
                    "сформирован 17.11.2026 09:00 (Europe/Moscow)",
                ],
            ]
            client = _CycleSheetsClient(sheets)

            self._run_cycle(directory, dry_run=False, client=client)

            # Листы уже перезаписаны новым выпуском: строки «Выпуск» в шапке
            # больше нет, значит отметки прочитаны до перезаписи.
            self.assertTrue(client.writes)
            self.assertFalse(
                any(
                    row and row[0] == "Выпуск"
                    for row in client.sheets[SUMMARY_SHEET]
                )
            )
            connection = sqlite3.connect(
                Path(directory) / "contact_log.sqlite3"
            )
            try:
                connection.row_factory = sqlite3.Row
                events = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT client_key, contacted_at, channel, admin_name,"
                        " release_id FROM contact_events"
                    ).fetchall()
                ]
            finally:
                connection.close()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["contacted_at"], "2026-11-18")
            self.assertEqual(events[0]["admin_name"], "Иванова Мария")
            self.assertEqual(events[0]["release_id"], "DR-78021-20261117-01")
            self.assertEqual(events[0]["channel"], "whatsapp")


if __name__ == "__main__":
    unittest.main()
