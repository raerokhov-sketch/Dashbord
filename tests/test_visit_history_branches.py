from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from dashboard.visit_history import (
    ALL_COMPANIES,
    STATUS_COMPLETE,
    STATUS_ERROR,
    STATUS_PARTIAL,
    VisitHistoryStore,
    sync_all_visit_history,
    sync_all_visit_history_paged,
)

import export_yclients


START = date(2025, 5, 1)
END = date(2026, 11, 1)

# Те же четыре филиала, что отдаёт /companies?my=1 для текущего токена.
COMPANIES = [
    {"id": 78021, "public_title": "Салон на Ленина"},
    {"id": 99817, "public_title": "Салон на Мира"},
    {"id": 183947, "public_title": "Салон Восточный"},
    {"id": 578943, "public_title": "Салон Западный"},
]
COMPANY_IDS = [str(item["id"]) for item in COMPANIES]


def record(
    record_id: int,
    *,
    attendance: int = 1,
    client_id: int = 5,
    phone: str | None = "79163114859",
    staff_id: int = 11,
    staff_name: str = "Анна",
    day: str = "2026-05-01",
) -> dict:
    client: dict = {"id": client_id}
    if phone is not None:
        client["phone"] = phone
    return {
        "id": record_id,
        "date": day,
        "time": "10:00",
        "attendance": attendance,
        "staff": {"id": staff_id, "name": staff_name},
        "services": [{"id": 12, "title": "Услуга"}],
        "client": client,
    }


class MultiBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def load_all(self, records_by_company, **kwargs):
        def fetch(company_id: str, start: date, end: date) -> list[dict]:
            return records_by_company.get(company_id, [])

        return sync_all_visit_history(
            self.path,
            kwargs.pop("companies", COMPANIES),
            START,
            END,
            fetch,
            **kwargs,
        )

    def test_all_four_branches_are_loaded_and_stored(self) -> None:
        payload = {company_id: [record(1)] for company_id in COMPANY_IDS}

        result = self.load_all(payload)
        store = VisitHistoryStore(self.path)

        self.assertEqual(result.loaded_companies, tuple(COMPANY_IDS))
        self.assertEqual(sorted(result.loaded_companies), sorted(COMPANY_IDS))
        self.assertTrue(result.complete)
        self.assertEqual(result.total_stored, 4)
        for company_id in COMPANY_IDS:
            coverage = store.coverage(company_id, START, END)
            self.assertEqual(coverage["status"], STATUS_COMPLETE)
            self.assertEqual(coverage["stored_count"], 1)
        self.assertEqual(len(store.branches(START, END)), 4)

    def test_same_record_id_in_different_branches_is_not_overwritten(self) -> None:
        payload = {
            company_id: [record(777)]
            for company_id in COMPANY_IDS
        }

        self.load_all(payload)
        store = VisitHistoryStore(self.path)
        summary = store.summary(ALL_COMPANIES, START, END)
        visits = store.client_visits(ALL_COMPANIES, "5", START, END)

        self.assertEqual(summary.visit_count, 4)
        self.assertEqual(
            sorted(visit.company_id for visit in visits),
            sorted(COMPANY_IDS),
        )
        self.assertEqual({visit.record_id for visit in visits}, {"777"})
        companies = store.client_branches("5", START, END)
        self.assertEqual(len(companies), 4)

    def test_client_history_merges_visits_from_all_branches(self) -> None:
        payload = {
            "78021": [record(1, day="2026-01-10")],
            "99817": [record(2, day="2026-02-10")],
            "183947": [record(3, day="2026-03-10")],
            "578943": [record(4, day="2026-04-10")],
        }

        self.load_all(payload)
        store = VisitHistoryStore(self.path)
        summary = store.summary(ALL_COMPANIES, START, END)
        visits = store.client_visits(ALL_COMPANIES, "5", START, END)

        self.assertEqual(summary.visit_count, 4)
        self.assertEqual(summary.client_count, 1)
        self.assertEqual([visit.record_id for visit in visits], ["4", "3", "2", "1"])
        self.assertEqual(
            [visit.company_id for visit in visits],
            ["578943", "183947", "99817", "78021"],
        )

    def test_record_id_is_unique_per_branch_not_globally(self) -> None:
        payload = {
            "78021": [record(555), record(556)],
            "99817": [record(555)],
        }

        self.load_all(payload, companies=COMPANIES[:2])
        store = VisitHistoryStore(self.path)

        self.assertEqual(store.summary(ALL_COMPANIES, START, END).visit_count, 3)
        self.assertEqual(store.summary("78021", START, END).visit_count, 2)
        self.assertEqual(store.summary("99817", START, END).visit_count, 1)

    def test_error_in_one_branch_does_not_break_the_others(self) -> None:
        def fetch(company_id: str, start: date, end: date) -> list[dict]:
            if company_id == "183947":
                raise export_yclients.YClientsError("HTTP 500")
            return [record(1)]

        result = sync_all_visit_history(
            self.path, COMPANIES, START, END, fetch
        )
        store = VisitHistoryStore(self.path)
        summary = store.summary(ALL_COMPANIES, START, END)

        self.assertFalse(result.complete)
        self.assertEqual(result.failed_companies, ("183947",))
        self.assertEqual(len(result.branches), 4)
        self.assertEqual(summary.visit_count, 3)
        self.assertEqual(summary.coverage_status, STATUS_PARTIAL)
        self.assertFalse(summary.complete)
        failed = store.coverage("183947", START, END)
        self.assertEqual(failed["status"], STATUS_ERROR)
        self.assertIn("HTTP 500", failed["error"])

    def test_branch_filter_does_not_reduce_loaded_data(self) -> None:
        payload = {company_id: [record(1)] for company_id in COMPANY_IDS}

        self.load_all(payload)
        store = VisitHistoryStore(self.path)

        # Фильтр влияет только на чтение: объём сохранённых данных не меняется.
        filtered = store.summary("99817", START, END)
        everything = store.summary(ALL_COMPANIES, START, END)

        self.assertEqual(filtered.visit_count, 1)
        self.assertEqual(everything.visit_count, 4)
        self.assertEqual(
            store.summary(None, START, END).visit_count,
            everything.visit_count,
        )
        self.assertEqual(len(store.branches(START, END)), 4)
        self.assertEqual(
            len(store.client_ids("99817", START, END)),
            1,
        )

    def test_paged_load_saves_each_page_and_marks_partial_on_failure(self) -> None:
        pages = {
            "78021": [[record(1)], [record(2)]],
            "99817": [[record(3)]],
            "183947": [[record(4)]],
        }

        def iter_pages(company_id: str, start: date, end: date):
            for page in pages.get(company_id, []):
                yield page
            if company_id == "183947":
                raise export_yclients.YClientsError("HTTP 503 на второй странице")

        result = sync_all_visit_history_paged(
            self.path,
            COMPANIES,
            START,
            END,
            iter_pages,
        )
        store = VisitHistoryStore(self.path)

        self.assertFalse(result.complete)
        # Первая страница филиала с ошибкой уже сохранена.
        self.assertEqual(store.summary("183947", START, END).visit_count, 1)
        self.assertEqual(store.coverage("183947", START, END)["status"], STATUS_PARTIAL)
        for company_id in ("78021", "99817"):
            self.assertEqual(
                store.coverage(company_id, START, END)["status"],
                STATUS_COMPLETE,
            )
        self.assertEqual(store.summary(ALL_COMPANIES, START, END).visit_count, 4)

    def test_paged_load_reports_progress_per_branch(self) -> None:
        seen: list[tuple[str, str]] = []

        def iter_pages(company_id: str, start: date, end: date):
            return iter([[record(1)]])

        result = sync_all_visit_history_paged(
            self.path,
            COMPANIES,
            START,
            END,
            iter_pages,
            on_branch_done=lambda branch: seen.append(
                (branch.company_id, branch.status)
            ),
        )

        self.assertEqual(
            [company_id for company_id, _ in seen],
            COMPANY_IDS,
        )
        self.assertTrue(all(status == STATUS_COMPLETE for _, status in seen))
        self.assertEqual(result.total_fetched, 4)

    def test_late_status_change_updates_only_its_own_branch(self) -> None:
        def fetch_first(company_id: str, start: date, end: date) -> list[dict]:
            return [record(1, attendance=1)]

        sync_all_visit_history(
            self.path, COMPANIES[:2], START, END, fetch_first
        )

        def fetch_second(company_id: str, start: date, end: date) -> list[dict]:
            attendance = -1 if company_id == "99817" else 1
            return [record(1, attendance=attendance)]

        sync_all_visit_history(
            self.path, COMPANIES[:2], START, END, fetch_second
        )
        store = VisitHistoryStore(self.path)

        self.assertEqual(store.summary("78021", START, END).visit_count, 1)
        self.assertEqual(store.summary("99817", START, END).visit_count, 0)
        self.assertEqual(store.summary(ALL_COMPANIES, START, END).visit_count, 1)

    def test_branch_titles_are_stored_and_shown(self) -> None:
        self.load_all({"78021": [record(1)]})

        store = VisitHistoryStore(self.path)
        branches = store.branches(START, END)
        visits = store.client_visits(ALL_COMPANIES, "5", START, END)

        self.assertEqual(branches[0].company_title, "Салон на Ленина")
        self.assertEqual(visits[0].company_title, "Салон на Ленина")

    def test_duplicate_company_id_in_input_is_not_loaded_twice(self) -> None:
        calls: list[str] = []

        def fetch(company_id: str, start: date, end: date) -> list[dict]:
            calls.append(company_id)
            return [record(1)]

        sync_all_visit_history(
            self.path,
            [COMPANIES[0], COMPANIES[0], COMPANIES[1]],
            START,
            END,
            fetch,
        )

        self.assertEqual(calls, ["78021", "99817"])

    def test_stop_before_start_marks_nothing_complete(self) -> None:
        result = sync_all_visit_history_paged(
            self.path,
            COMPANIES,
            START,
            END,
            lambda company_id, start, end: iter([[record(1)]]),
            should_stop=lambda: True,
        )

        self.assertEqual(result.branches, ())
        self.assertFalse(result.complete)
        self.assertIsNotNone(result.interrupted)
        self.assertEqual(
            VisitHistoryStore(self.path).summary(ALL_COMPANIES, START, END).visit_count,
            0,
        )


class CompletedCompaniesTests(unittest.TestCase):
    """Догрузка прерванной загрузки: готовые филиалы не запрашиваются снова."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_completed_companies_lists_only_complete_period(self) -> None:
        store = VisitHistoryStore(self.path)
        store.initialize()
        store.apply_load(
            "78021",
            [],
            START,
            END,
            fetched_count=0,
            technical_excluded=0,
            updated_at="2026-11-05T10:00:00+00:00",
        )
        store.record_failure(
            "99817",
            START,
            END,
            status=STATUS_PARTIAL,
            fetched_count=1,
            error="обрыв",
            updated_at="2026-11-05T10:00:00+00:00",
        )

        self.assertEqual(store.completed_companies(START, END), ["78021"])

    def test_completed_companies_ignores_other_period(self) -> None:
        store = VisitHistoryStore(self.path)
        store.initialize()
        store.apply_load(
            "78021",
            [],
            START,
            END,
            fetched_count=0,
            technical_excluded=0,
            updated_at="2026-11-05T10:00:00+00:00",
        )

        self.assertEqual(store.completed_companies(date(2025, 1, 1), END), [])

    def test_skip_companies_does_not_fetch_skipped_branch(self) -> None:
        requested: list[str] = []

        def iter_pages(company_id: str, start: date, end: date):
            requested.append(company_id)
            return iter([[record(1)]])

        result = sync_all_visit_history_paged(
            self.path,
            COMPANIES,
            START,
            END,
            iter_pages,
            skip_companies=["99817"],
        )

        self.assertNotIn("99817", requested)
        self.assertEqual(
            [branch.company_id for branch in result.branches],
            ["78021", "183947", "578943"],
        )

    def test_skip_all_leaves_no_branches_and_not_complete(self) -> None:
        result = sync_all_visit_history_paged(
            self.path,
            COMPANIES,
            START,
            END,
            lambda company_id, start, end: iter([[record(1)]]),
            skip_companies=COMPANY_IDS,
        )

        self.assertEqual(result.branches, ())
        self.assertFalse(result.complete)

    def test_empty_skip_keeps_previous_behaviour(self) -> None:
        requested: list[str] = []

        def iter_pages(company_id: str, start: date, end: date):
            requested.append(company_id)
            return iter([[record(1)]])

        result = sync_all_visit_history_paged(
            self.path, COMPANIES, START, END, iter_pages
        )

        self.assertEqual(requested, COMPANY_IDS)
        self.assertTrue(result.complete)

    def test_skipped_branch_keeps_its_completion_mark(self) -> None:
        sync_all_visit_history_paged(
            self.path,
            COMPANIES[:1],
            START,
            END,
            lambda company_id, start, end: iter([[record(1)]]),
        )
        store = VisitHistoryStore(self.path)

        sync_all_visit_history_paged(
            self.path,
            COMPANIES[:1],
            START,
            END,
            lambda company_id, start, end: iter([[record(2)]]),
            skip_companies=["78021"],
        )

        # Пропуск не стирает отметку полноты прошлой загрузки.
        self.assertEqual(store.completed_companies(START, END), ["78021"])


class PageProgressTests(unittest.TestCase):
    """Прогресс по страницам: виден на длинном филиале, а не только на смене."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_page_callback_called_after_each_page(self) -> None:
        pages = [
            [record(1), record(2)],
            [record(3)],
        ]
        seen: list[tuple[str, int, int]] = []

        sync_all_visit_history_paged(
            self.path,
            COMPANIES[:1],
            START,
            END,
            lambda company_id, start, end: iter(pages),
            on_page_done=lambda company, count, records: seen.append(
                (company, count, records)
            ),
        )

        self.assertEqual(seen, [("78021", 1, 2), ("78021", 2, 3)])

    def test_page_callback_receives_each_company(self) -> None:
        seen: list[str] = []

        sync_all_visit_history_paged(
            self.path,
            COMPANIES[:2],
            START,
            END,
            lambda company_id, start, end: iter([[record(1)]]),
            on_page_done=lambda company, count, records: seen.append(company),
        )

        self.assertEqual(seen, ["78021", "99817"])

    def test_page_callback_not_required(self) -> None:
        result = sync_all_visit_history_paged(
            self.path,
            COMPANIES[:1],
            START,
            END,
            lambda company_id, start, end: iter([[record(1)]]),
        )

        self.assertTrue(result.complete)


if __name__ == "__main__":
    unittest.main()
