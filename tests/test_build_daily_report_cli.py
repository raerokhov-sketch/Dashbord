from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build_daily_report as cli  # noqa: E402

COMPANIES = "78021,99817,183947,578943"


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


if __name__ == "__main__":
    unittest.main()
