from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.client_history import selected_period
from dashboard.visit_history import (
    ALL_COMPANIES,
    VisitHistoryStore,
    sync_all_visit_history,
)


START, END = selected_period()

COMPANIES = [
    {"id": 78021, "public_title": "Салон на Ленина"},
    {"id": 99817, "public_title": "Салон на Мира"},
    {"id": 183947, "public_title": "Салон Восточный"},
    {"id": 578943, "public_title": "Салон Западный"},
]
COMPANY_IDS = [str(item["id"]) for item in COMPANIES]

APP_SCRIPT = """
from dashboard.client_visit_history_ui import render_visit_history
render_visit_history()
"""

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)


def visit(record_id: int, client_id: int = 5, day: str = "") -> dict:
    if not day:
        day = START.isoformat()
    return {
        "id": record_id,
        "date": day,
        "time": "10:00",
        "attendance": 1,
        "client": {"id": client_id, "name": "Клиент", "phone": "+70000000000"},
        "staff": {"id": 11, "name": "Анна"},
        "services": [
            {"id": 12, "title": "Стрижка", "cost_per_unit": 1000, "cost": 2000, "amount": 2},
            {"id": 13, "title": "Укладка"},
        ],
    }


class VisitHistoryScreenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def app(self) -> AppTest:
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=60)
        return app

    def seed_all_branches(self) -> None:
        sync_all_visit_history(
            self.path,
            COMPANIES,
            START,
            END,
            lambda company_id, start, end: [visit(int(company_id) % 100000)],
        )

    def test_opening_section_does_not_fetch_and_shows_empty_state(self) -> None:
        with (
            patch("dashboard.client_visit_history_ui.STORE_PATH", str(self.path)),
            patch(
                "dashboard.client_visit_history_ui.create_visit_history_branches",
                side_effect=AssertionError("загрузка не должна запускаться"),
            ),
        ):
            app = self.app()

        self.assertEqual(list(app.exception), [])
        self.assertEqual(
            [item.label for item in app.button],
            ["Загрузить историю по всем филиалам", "Перезагрузить всё"],
        )
        self.assertIn(
            "Состоявшихся визитов",
            " ".join(item.label for item in app.metric),
        )

    def test_saved_history_survives_reopening_section(self) -> None:
        self.seed_all_branches()
        with patch("dashboard.client_visit_history_ui.STORE_PATH", str(self.path)):
            app = self.app()
            metrics = {item.label: item.value for item in app.metric}
            frames = [frame.value.to_dict("records") for frame in app.dataframe]

        self.assertEqual(metrics["Состоявшихся визитов"], "4")
        self.assertEqual(metrics["Уникальных клиентов"], "1")
        branch_rows = frames[0]
        self.assertEqual(len(branch_rows), 4)
        self.assertEqual(
            sorted(row["company_id"] for row in branch_rows),
            sorted(COMPANY_IDS),
        )
        self.assertTrue(all(row["Статус"] == "полная" for row in branch_rows))
        visit_rows = frames[1]
        self.assertEqual(len(visit_rows), 4)
        self.assertIn("Стрижка ×2", visit_rows[0]["Услуги (количество)"])

    def test_branch_filter_changes_view_but_not_loaded_rows(self) -> None:
        self.seed_all_branches()
        with patch("dashboard.client_visit_history_ui.STORE_PATH", str(self.path)):
            app = self.app()
            all_branches = {item.label: item.value for item in app.metric}
            app.selectbox(key="visit-history-branch-filter").select("99817").run(
                timeout=60
            )
            filtered = {item.label: item.value for item in app.metric}
            rows_in_db = {
                company_id: VisitHistoryStore(self.path)
                .summary(company_id, START, END)
                .visit_count
                for company_id in COMPANY_IDS
            }
            total = VisitHistoryStore(self.path).summary(
                ALL_COMPANIES, START, END
            )

        self.assertEqual(all_branches["Состоявшихся визитов"], "4")
        self.assertEqual(filtered["Состоявшихся визитов"], "1")
        self.assertEqual(rows_in_db, {company_id: 1 for company_id in COMPANY_IDS})
        self.assertEqual(total.visit_count, 4)

    def test_branch_error_is_shown_without_hiding_other_branches(self) -> None:
        class Loader:
            branches = tuple(COMPANIES)

            def iter_pages(self, company_id: str, start: date, end: date):
                if company_id == "183947":
                    raise RuntimeError("HTTP 502")
                return iter([[visit(1)]])

            def fetch_staff(self, company_id: str) -> list:
                return []

        with (
            patch("dashboard.client_visit_history_ui.STORE_PATH", str(self.path)),
            patch(
                "dashboard.client_visit_history_ui.create_visit_history_branches",
                return_value=Loader(),
            ),
        ):
            app = self.app()
            app.button[0].click().run(timeout=60)
            metrics = {item.label: item.value for item in app.metric}
            caption_text = " ".join(item.value for item in app.caption)
            error_text = " ".join(item.value for item in app.error)

        self.assertEqual(metrics["Состоявшихся визитов"], "3")
        self.assertIn("неполная", caption_text)
        self.assertIn("183947", error_text)


if __name__ == "__main__":
    unittest.main()
