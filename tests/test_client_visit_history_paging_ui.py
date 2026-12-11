from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.client_history import selected_period
from dashboard.visit_history import (
    ALL_COMPANIES,
    DEFAULT_CLIENT_PAGE_SIZE,
    VisitHistoryStore,
    sync_all_visit_history,
    sync_all_visit_history_paged,
)


START, END = selected_period()
# «Сегодня» — конец периода без будущих дней: горизонт будущих записей
# отсчитывается от него, а не от конца периода загрузки.
TODAY = selected_period(future_days=0)[1]

COMPANIES = [
    {"id": 78021, "public_title": "Салон на Ленина"},
    {"id": 99817, "public_title": "Салон на Мира"},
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

NO_NETWORK = patch(
    "dashboard.client_visit_history_ui.create_visit_history_branches",
    side_effect=AssertionError("обычный клик не должен обращаться к YCLIENTS"),
)


def visit(
    record_id: int,
    *,
    client_id: int = 5,
    phone: str = "+70000000000",
    client_name: str = "Клиент",
    day: str = "",
) -> dict:
    return {
        "id": record_id,
        "date": day or START.isoformat(),
        "time": "10:00",
        "attendance": 1,
        "client": {"id": client_id, "name": client_name, "phone": phone},
        "staff": {"id": 11, "name": "Анна"},
        "services": [{"id": 12, "title": "Стрижка"}],
    }


@requires_streamlit
class PagedClientListScreenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"
        # Подмена пути действует весь тест, а не только первый запуск.
        self._store_patch = patch(
            "dashboard.client_visit_history_ui.STORE_PATH", str(self.path)
        )
        self._store_patch.start()
        self.addCleanup(self._store_patch.stop)
        self._network_patch = NO_NETWORK
        self._network_patch.start()
        self.addCleanup(self._network_patch.stop)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def seed(self, clients: int) -> None:
        sync_all_visit_history(
            self.path,
            COMPANIES,
            START,
            END,
            lambda company_id, start, end: [
                visit(
                    1 + index,
                    client_id=100 + index,
                    phone=f"+7916{index:07d}",
                    client_name=f"Клиент {index}",
                )
                for index in range(clients if company_id == "78021" else 0)
            ],
        )

    def run_app(self, patches=()) -> AppTest:
        from contextlib import ExitStack

        with ExitStack() as stack:
            for extra in patches:
                stack.enter_context(extra)
            app = AppTest.from_string(APP_SCRIPT)
            app.run(timeout=90)
        return app

    def profile_rows(self, app: AppTest) -> list[dict]:
        """Строки таблицы профилей клиентов (не путать с таблицей категорий)."""
        for frame in app.dataframe:
            records = frame.value.to_dict("records")
            if records and "Телефон (ключ)" in records[0]:
                return records
        return []

    def periodicity_rows(self, app: AppTest) -> list[dict]:
        return self.profile_rows(app)

    def test_opening_section_shows_only_one_page_of_clients(self) -> None:
        self.seed(120)
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        rows = self.periodicity_rows(app)
        self.assertEqual(len(rows), DEFAULT_CLIENT_PAGE_SIZE)
        caption = " ".join(item.value for item in app.caption)
        self.assertIn("Клиентов с визитами: 120", caption)
        self.assertIn(f"по {DEFAULT_CLIENT_PAGE_SIZE}", caption)

    def test_next_page_click_uses_sqlite_only(self) -> None:
        self.seed(120)
        app = self.run_app()
        first_keys = {row["Телефон (ключ)"] for row in self.periodicity_rows(app)}

        app.number_input(key="visit-history-page").set_value(2).run(timeout=90)

        second_keys = {row["Телефон (ключ)"] for row in self.periodicity_rows(app)}
        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(second_keys), DEFAULT_CLIENT_PAGE_SIZE)
        self.assertFalse(first_keys & second_keys)
        self.assertIn("показана страница 2", " ".join(i.value for i in app.caption))

    def test_search_by_client_key_filters_without_network(self) -> None:
        self.seed(30)
        app = self.run_app()

        app.text_input(key="visit-history-search").set_value("79160000007").run(
            timeout=90
        )

        rows = self.periodicity_rows(app)
        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Телефон (ключ)"], "79160000007")

    def test_search_returns_to_first_page(self) -> None:
        self.seed(120)
        app = self.run_app()
        app.number_input(key="visit-history-page").set_value(3).run(timeout=90)

        app.text_input(key="visit-history-search").set_value("79160000007").run(
            timeout=90
        )

        self.assertEqual(app.number_input(key="visit-history-page").value, 1)
        self.assertEqual(len(self.periodicity_rows(app)), 1)

    def test_branch_filter_changes_view_without_network(self) -> None:
        sync_all_visit_history(
            self.path,
            COMPANIES,
            START,
            END,
            lambda company_id, start, end: [
                visit(int(company_id) % 100000, client_id=100)
            ],
        )
        app = self.run_app()

        app.selectbox(key="visit-history-branch-filter").select("99817").run(
            timeout=90
        )

        rows = self.periodicity_rows(app)
        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(rows), 1)
        self.assertIn("показана страница 1", " ".join(i.value for i in app.caption))

    def test_client_selection_does_not_fetch(self) -> None:
        sync_all_visit_history(
            self.path,
            COMPANIES,
            START,
            END,
            lambda company_id, start, end: [
                visit(1, client_id=5, phone="+79163114859"),
                visit(2, client_id=7, phone="+79001112233"),
            ],
        )
        app = self.run_app()

        app.selectbox(key="visit-history-client").select("79001112233").run(
            timeout=90
        )

        self.assertEqual(list(app.exception), [])
        frames = [frame.value.to_dict("records") for frame in app.dataframe]
        visit_rows = frames[1]
        # Визиты объединяются между филиалами: та же запись есть в двух филиалах.
        self.assertEqual({row["client_id"] for row in visit_rows}, {"7"})
        self.assertEqual(
            {row["company_id"] for row in visit_rows}, set(COMPANY_IDS)
        )
        self.assertIn("79001112233", " ".join(i.value for i in app.caption))

    def test_cache_key_depends_on_data_version(self) -> None:
        self.seed(3)
        app = self.run_app()

        store = VisitHistoryStore(self.path)
        before = store.data_version()
        cache_before = dict(app.session_state["visit-history-cache"])
        self.assertTrue(
            any(key.startswith(f"clients|{before}|") for key in cache_before)
        )
        self.assertTrue(
            any(key.startswith(f"summary|{before}|") for key in cache_before)
        )

        sync_all_visit_history(
            self.path,
            [COMPANIES[1]],
            START,
            END,
            lambda company_id, start, end: [visit(900, client_id=900)],
        )
        after = VisitHistoryStore(self.path).data_version()
        self.assertGreater(after, before)

        app.run(timeout=90)
        cache_after = dict(app.session_state["visit-history-cache"])
        self.assertTrue(
            any(key.startswith(f"clients|{after}|") for key in cache_after)
        )
        noncurrent = [
            key
            for key in cache_after
            if key.startswith("clients|") and not key.startswith(f"clients|{after}|")
        ]
        self.assertEqual(noncurrent, [])

    def test_list_refreshes_after_successful_load(self) -> None:
        self.seed(2)

        class Loader:
            branches = tuple(COMPANIES)

            def iter_pages(self, company_id: str, start: date, end: date):
                return iter(
                    [
                        [
                            visit(
                                500 + index,
                                client_id=500 + index,
                                phone=f"+7917{index:07d}",
                                client_name=f"Новый {index}",
                            )
                            for index in range(3)
                        ]
                    ]
                )

            def fetch_staff(self, company_id: str) -> list:
                return []

        app = self.run_app()
        version_before = VisitHistoryStore(self.path).data_version()

        with patch(
            "dashboard.client_visit_history_ui.create_visit_history_branches",
            return_value=Loader(),
        ):
            # «Перезагрузить всё» — принудительный запрос всех филиалов:
            # обычная загрузка пропустила бы уже завершённые.
            app.button[1].click().run(timeout=90)

        self.assertEqual(list(app.exception), [])
        version = VisitHistoryStore(self.path).data_version()
        self.assertGreater(version, version_before)
        keys = set(app.session_state["visit-history-cache"])
        self.assertTrue(any(key.startswith(f"clients|{version}|") for key in keys))
        self.assertFalse(any(key.startswith(f"clients|{version_before}|") for key in keys))
        rows = self.periodicity_rows(app)
        self.assertTrue(
            any(row["Клиент"].startswith("Новый") for row in rows),
            rows,
        )

    def test_failed_load_keeps_previous_version_and_cache(self) -> None:
        self.seed(2)
        app = self.run_app()
        version = VisitHistoryStore(self.path).data_version()

        class BrokenLoader:
            branches = tuple(COMPANIES)

            def iter_pages(self, company_id: str, start: date, end: date):
                raise RuntimeError("HTTP 502")

            def fetch_staff(self, company_id: str) -> list:
                return []

        with patch(
            "dashboard.client_visit_history_ui.create_visit_history_branches",
            return_value=BrokenLoader(),
        ):
            app.button[0].click().run(timeout=90)

        self.assertEqual(VisitHistoryStore(self.path).data_version(), version)
        keys = set(app.session_state["visit-history-cache"])
        self.assertTrue(any(key.startswith(f"clients|{version}|") for key in keys))

    def test_warning_about_switching_section_is_shown(self) -> None:
        self.seed(1)
        app = self.run_app()

        text = " ".join(item.value for item in app.caption)
        self.assertIn("Не переключайте раздел до завершения", text)
        self.assertIn("пропускает филиалы, уже загруженные", text)

    def test_load_skips_branches_already_complete_for_period(self) -> None:
        # Оба филиала уже загружены: обычная загрузка не должна их запрашивать.
        self.seed(2)
        requested: list[str] = []

        class Loader:
            branches = tuple(COMPANIES)

            def iter_pages(self, company_id: str, start: date, end: date):
                requested.append(company_id)
                return iter([[visit(900, client_id=900, phone="+79160000000")]])

            def fetch_staff(self, company_id: str) -> list:
                return []

        app = self.run_app()
        version_before = VisitHistoryStore(self.path).data_version()
        with patch(
            "dashboard.client_visit_history_ui.create_visit_history_branches",
            return_value=Loader(),
        ):
            app.button[0].click().run(timeout=90)

        self.assertEqual(list(app.exception), [])
        # Ни один филиал не запрошен: оба уже загружены за этот период.
        self.assertEqual(requested, [])
        # И данные не изменились — пропуск ничего не перезаписал.
        self.assertEqual(VisitHistoryStore(self.path).data_version(), version_before)


    def test_profile_table_shows_future_booking_per_category(self) -> None:
        self.seed(1)
        app = self.run_app()

        rows = self.profile_rows(app)
        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        # Колонка показывает будущую запись по категориям, а не по клиенту целиком.
        self.assertIn("Будущая запись по категориям", row)
        # Будущих записей нет вообще — прочерк, а не «нет».
        self.assertEqual(row["Будущая запись по категориям"], "—")
        self.assertEqual(row["Будущая запись"], "—")
        self.assertEqual(row["Подтверждённая запись"], "нет")
        self.assertEqual(row["Ожидает подтверждения"], "нет")

    def test_profile_table_shows_pending_booking_separately(self) -> None:
        # Будущая запись «Ожидание» должна быть видна, но не как подтверждённая.
        wide_end = END + timedelta(days=30)
        sync_all_visit_history(
            self.path,
            COMPANIES,
            START,
            wide_end,
            lambda company_id, start, end: (
                [
                    visit(1, client_id=5, phone="+79163114859"),
                    {
                        "id": 2,
                        "date": (TODAY + timedelta(days=2)).isoformat(),
                        "time": "12:00",
                        "attendance": 0,
                        "client": {
                            "id": 5,
                            "name": "Клиент",
                            "phone": "+79163114859",
                        },
                        "staff": {"id": 11, "name": "Анна"},
                        "services": [{"id": 12, "title": "Стрижка"}],
                    },
                ]
                if company_id == "78021"
                else []
            ),
        )
        app = self.run_app()
        # Расширяем период, чтобы будущая запись попала в выборку страницы.
        app.date_input(key="visit-history-end").set_value(END + timedelta(days=30)).run(
            timeout=90
        )

        rows = self.profile_rows(app)
        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["Ожидает подтверждения"], "да")
        self.assertEqual(row["Подтверждённая запись"], "нет")
        self.assertIn("Ожидание:", row["Будущая запись"])
        self.assertNotIn("Подтверждена:", row["Будущая запись"])
        # Ожидание не стало визитом.
        self.assertEqual(row["Визитов"], 1)

    def test_profile_table_marks_dismissed_master(self) -> None:
        self.seed(1)
        app = self.run_app()

        rows = self.profile_rows(app)
        self.assertEqual(list(app.exception), [])
        # Без выгрузки статус мастера неизвестен, но он всегда виден в списке.
        self.assertIn("неизвестный", rows[0]["Категории и основной мастер"])

    def test_profile_table_has_churn_and_hint_columns(self) -> None:
        self.seed(1)
        app = self.run_app()

        rows = self.profile_rows(app)
        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        # Новые колонки статуса после увольнения и подсказки про статус.
        self.assertIn("После увольнения", row)
        self.assertIn("Вернуть клиента", row)
        self.assertIn("Статус мастеров неизвестен", row)
        self.assertIn("Подсказка", row)
        # Мастер тестовой выгрузки не подтверждён, значит есть подсказка.
        self.assertIn("нужен статус сотрудника в источнике данных", row["Подсказка"])
        self.assertEqual(row["Вернуть клиента"], "нет")


class PagingWiringTests(unittest.TestCase):
    """Проверки без Streamlit: разбор ключа кэша и поиска."""

    def test_search_keeps_only_digits(self) -> None:
        from dashboard.visit_history import _normalize_search

        self.assertEqual(_normalize_search("+7 (916) 311-48-59"), "79163114859")
        self.assertEqual(_normalize_search("abc"), "")
        self.assertEqual(_normalize_search(None), "")

    def test_page_has_more_boundary(self) -> None:
        from dashboard.visit_history import ClientGroup, ClientPage

        def group(index: int) -> ClientGroup:
            return ClientGroup(client_key=f"7916000000{index}", visit_count=1)

        full = ClientPage(clients=tuple(group(i) for i in range(5)), total=10, limit=5, offset=0)
        self.assertTrue(full.has_more)
        last = ClientPage(clients=tuple(group(i) for i in range(5)), total=10, limit=5, offset=5)
        self.assertFalse(last.has_more)
        short = ClientPage(clients=tuple(group(i) for i in range(3)), total=3, limit=5, offset=0)
        self.assertFalse(short.has_more)

    def test_all_companies_scope_is_still_wildcard(self) -> None:
        from dashboard.visit_history import _company_scope

        self.assertIsNone(_company_scope(ALL_COMPANIES))
        self.assertIsNone(_company_scope(None))
        self.assertEqual(_company_scope("99817"), "99817")


if __name__ == "__main__":
    unittest.main()
