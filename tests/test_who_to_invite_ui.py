from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.load_check import LoadCheck, MinuteInterval, StaffLoadRow
from dashboard.who_to_invite_ui import (
    FILTER_CATEGORY_KEY,
    FILTER_DAY_KEY,
    FILTER_PRIORITY_KEY,
    FILTER_STAGE_KEY,
    FILTER_STAFF_KEY,
)
from dashboard.visit_history import (
    VisitHistoryStore,
    sync_all_visit_history_paged,
)

TZ = timezone(timedelta(hours=3))
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=TZ)
START = date(2025, 5, 5)
END = date(2026, 11, 10)
COMPANY = "78021"
CLIENT_A = "79160000001"
CLIENT_B = "79160000002"

APP_SCRIPT = """
import sys
from dashboard.who_to_invite_ui import render_who_to_invite
for _name in ("tests.test_who_to_invite_ui", "test_who_to_invite_ui"):
    _module = sys.modules.get(_name)
    if _module is not None and hasattr(_module, "_screen_args"):
        _args = _module._screen_args()
        break
else:  # pragma: no cover - защита от неверного импорта в тесте
    raise RuntimeError("модуль теста не найден в sys.modules")
render_who_to_invite(**{"mode": "window", **_args})
"""

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)

# Параметры экрана задаёт тест через этот модульный объект: AppTest выполняет
# скрипт в том же процессе, поэтому замыкание над живыми данными работает.
_SCREEN_ARGS: dict = {}


def _screen_args() -> dict:
    return _SCREEN_ARGS


SERVICE_ID = "25207038"  # реальная услуга из кэша таймингов
SERVICE_TITLE = "Стрижка + укладка (длина до 25 см) / Мастер"
SERVICE_CATEGORY = "Парикмахерский зал"


def visit(
    record_id: str,
    day: str,
    *,
    phone: str,
    client_id: int,
    staff_id: int = 11,
    staff_name: str = "Анна",
    service_id: str = SERVICE_ID,
    service_title: str = SERVICE_TITLE,
    amount: int = 1,
) -> dict:
    return {
        "id": record_id,
        "date": day,
        "time": "10:00",
        "attendance": 1,
        "client": {"id": client_id, "name": f"Клиент {client_id}", "phone": phone},
        "staff": {"id": staff_id, "name": staff_name},
        "services": [{"id": service_id, "title": service_title, "amount": amount}],
    }


def monthly(
    client_id: int,
    phone: str,
    count: int = 4,
    start: date = date(2026, 6, 1),
    *,
    staff_id: int = 11,
    staff_name: str = "Анна",
    service_id: str = SERVICE_ID,
    service_title: str = SERVICE_TITLE,
    amount: int = 1,
) -> list[dict]:
    return [
        visit(
            f"{client_id}-{index}",
            (start + timedelta(days=30 * index)).isoformat(),
            phone=phone,
            client_id=client_id,
            staff_id=staff_id,
            staff_name=staff_name,
            service_id=service_id,
            service_title=service_title,
            amount=amount,
        )
        for index in range(count)
    ]


def test_timing_catalog() -> Any:
    """Каталог таймингов для теста: услуга есть у мастеров 11 и 22."""
    from dashboard.service_timings import ServiceCatalog, ServiceTiming

    timings = {}
    for staff_id in ("11", "22"):
        timings[(COMPANY, staff_id, SERVICE_ID)] = ServiceTiming(
            company_id=COMPANY,
            staff_id=staff_id,
            service_id=SERVICE_ID,
            duration_minutes=45.0,
            source="test",
            updated_at=NOW,
        )
    return ServiceCatalog(
        company_id=COMPANY,
        services_by_staff={},
        timings=timings,
        updated_at=NOW,
        max_age_hours=24,
    )


def test_categories() -> dict[str, str]:
    return {SERVICE_ID: SERVICE_CATEGORY}


def test_statuses() -> dict[str, str]:
    return {"11": "активный", "22": "активный", "99": "уволенный"}


def free_window(staff_id: str, name: str, day: date, hour: int, minutes: int) -> StaffLoadRow:
    """Строка загрузки дня: свободные минуты и загрузка согласованы.

    Как в `dashboard/load_check.py`: занятость — остаток рабочих минут, поэтому
    загрузка мастера равна 100% минус доля свободного времени.
    """
    available = 600.0
    free = float(minutes)
    occupied = max(available - free, 0.0)
    return StaffLoadRow(
        day=day,
        staff_id=staff_id,
        staff_name=name,
        work_intervals=(MinuteInterval(600, 1200),),
        available_minutes=available,
        occupied_minutes=occupied,
        load_percent=round(occupied / available * 100),
        free_intervals=(
            MinuteInterval(hour * 60, hour * 60 + minutes),
        ),
        free_minutes=free,
        breaks_applied=(),
        reliable=True,
    )


def load_check_with(rows: tuple[StaffLoadRow, ...]) -> LoadCheck:
    return LoadCheck(
        company_id=COMPANY,
        days=tuple(row.day for row in rows),
        rows=rows,
        technical_staff_ids=(),
        busy_included=True,
    )


class TimingCatalogCacheTests(unittest.TestCase):
    """Каталог таймингов и нормативы: стабильные ключи, без `id()` объектов."""

    def setUp(self) -> None:
        import dashboard.who_to_invite_ui as ui

        self.ui = ui
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "dashboard" / ".cache").mkdir(parents=True)
        self.path = root / "dashboard" / ".cache" / "service_timings_555.json"
        original_root = ui.ROOT
        ui.ROOT = root
        self.addCleanup(setattr, ui, "ROOT", original_root)
        ui._CATALOG_CACHE.pop("555", None)
        self.addCleanup(ui._CATALOG_CACHE.pop, "555", None)

    def write(self, minutes: float) -> None:
        import json

        payload = {
            "services_by_staff": {
                "1": [{"service_id": "9", "duration_minutes": minutes}]
            }
        }
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_file_catalog_is_one_object_until_file_changes(self) -> None:
        self.write(30)

        first = self.ui._load_timing_catalog("555")
        second = self.ui._load_timing_catalog("555")
        self.assertIsNotNone(first)
        self.assertIs(first, second)

        self.write(125.5)
        third = self.ui._load_timing_catalog("555")
        self.assertIsNot(first, third)
        self.assertEqual(third.timings[("555", "1", "9")].duration_minutes, 125.5)

    def test_missing_file_gives_none_without_error(self) -> None:
        self.assertIsNone(self.ui._load_timing_catalog("555"))

    def test_explicit_catalog_fingerprint_depends_on_content_not_identity(
        self,
    ) -> None:
        from dataclasses import replace

        first = test_timing_catalog()
        same_content = test_timing_catalog()
        self.assertIsNot(first, same_content)
        self.assertEqual(
            self.ui._catalog_fingerprint(COMPANY, first),
            self.ui._catalog_fingerprint(COMPANY, same_content),
        )

        for key, item in list(same_content.timings.items()):
            same_content.timings[key] = replace(item, duration_minutes=50.0)
        self.assertNotEqual(
            self.ui._catalog_fingerprint(COMPANY, first),
            self.ui._catalog_fingerprint(COMPANY, same_content),
        )

    def test_file_catalog_fingerprint_changes_with_file(self) -> None:
        self.write(30)
        before = self.ui._catalog_fingerprint("555", None)
        self.assertEqual(before, self.ui._catalog_fingerprint("555", None))

        self.write(125.5)
        self.assertNotEqual(before, self.ui._catalog_fingerprint("555", None))

    def test_normative_state_reset_only_when_fingerprint_changes(self) -> None:
        ui = self.ui
        ui._NORMATIVE_CACHE.pop("555", None)
        self.addCleanup(ui._NORMATIVE_CACHE.pop, "555", None)

        state = ui._normative_state("555", ("file", "555", 1))
        state[0][("555", "1", 0)] = (45.0, (), True)

        self.assertIs(state, ui._normative_state("555", ("file", "555", 1)))
        self.assertIsNot(state, ui._normative_state("555", ("file", "555", 2)))


@requires_streamlit
class WhoToInviteScreenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"
        self.marks_path = Path(self._temporary_directory.name) / "marks.json"
        self.store = self.seed()
        self.load_check = load_check_with(
            (
                free_window("11", "Анна", date(2026, 11, 11), 10, 120),
                free_window("22", "Борис", date(2026, 11, 12), 10, 120),
            )
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def seed(self) -> VisitHistoryStore:
        # Клиент A и B — «подошёл срок» по стрижкам у Анны; Борис не ведёт
        # никого, поэтому его окно пустое.
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter(
                [
                    monthly(1, CLIENT_A, staff_id=11, staff_name="Анна")
                    if company_id == COMPANY
                    else [],
                ]
            ),
        )
        return VisitHistoryStore(self.path)

    def run_app(
        self, load_check: LoadCheck | None = None, **overrides: Any
    ) -> AppTest:
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": self.load_check if load_check is None else load_check,
                "now": NOW,
                "store": self.store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                # База контактов — временная: пауза не должна зависеть от
                # рабочей базы на машине разработчика.
                "contact_log_path": Path(self._temporary_directory.name)
                / "contact_log.sqlite3",
                "timing_catalog": getattr(self, "timing_catalog", None)
                or test_timing_catalog(),
                "categories": test_categories(),
                "statuses": test_statuses(),
                **overrides,
            }
        )
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)
        return app

    def _text(self, app: AppTest) -> str:
        return " ".join(
            [item.value for item in app.markdown]
            + [item.value for item in app.caption]
            + [item.value for item in app.info]
        )

    def _count_builds(self) -> list[int]:
        import dashboard.who_to_invite_ui as ui

        calls: list[int] = []
        original = ui.build_who_to_invite_view

        def counted(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            return original(*args, **kwargs)

        ui.build_who_to_invite_view = counted
        self.addCleanup(setattr, ui, "build_who_to_invite_view", original)
        return calls

    @staticmethod
    def _captions(app: AppTest) -> str:
        return " ".join(item.value for item in app.caption)

    def test_rerun_uses_cached_view_even_with_new_catalog_object(self) -> None:
        calls = self._count_builds()

        app = self.run_app()
        self.assertEqual(list(app.exception), [])
        self.assertIn("Подбор пересчитан", self._captions(app))

        # Тот же каталог новым объектом: ключ кэша не зависит от `id()`.
        _SCREEN_ARGS["timing_catalog"] = test_timing_catalog()
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(calls), 1)
        self.assertIn("Подбор из кэша", self._captions(app))
        self.assertNotIn("Подбор пересчитан", self._captions(app))

    def test_changed_catalog_recomputes_and_reports_reason(self) -> None:
        from dataclasses import replace

        calls = self._count_builds()
        app = self.run_app()

        changed = test_timing_catalog()
        for key, item in list(changed.timings.items()):
            changed.timings[key] = replace(item, duration_minutes=50.0)
        _SCREEN_ARGS["timing_catalog"] = changed
        app.run(timeout=90)

        self.assertEqual(len(calls), 2)
        self.assertIn("Подбор пересчитан", self._captions(app))
        rows = {
            row["Показатель"]: row["Значение"]
            for row in app.dataframe[0].value.to_dict("records")
        }
        self.assertEqual(rows["Подбор взят из кэша"], "нет")
        self.assertIn("каталог таймингов", rows["Причина промаха кэша"])
        self.assertNotEqual(rows["Последний полный пересчёт"], "—")

    def test_next_minute_inside_interval_keeps_cache(self) -> None:
        calls = self._count_builds()
        app = self.run_app()

        _SCREEN_ARGS["now"] = NOW + timedelta(minutes=3)
        app.run(timeout=90)

        self.assertEqual(len(calls), 1)
        self.assertIn("Подбор из кэша", self._captions(app))

    def test_day_mode_shows_fund_limit_and_no_exact_time(self) -> None:
        app = self.run_app(mode="day", conversion_percent=20)

        self.assertEqual(list(app.exception), [])
        text = self._text(app)
        self.assertIn("свободный фонд 120 мин", text)
        self.assertIn("Свободный фонд мастера за день: 120 мин", text)
        # Норматив 45 мин: 120 / 45 * 5 = 13,3 -> 13 (округление вниз).
        # Конверсия задаёт бюджет дня: 120 × 5 = 600 мин.
        self.assertIn("Бюджет приглашений дня: 600 мин", text)
        self.assertIn("Лимит на этого клиента: 13", text)
        self.assertNotIn("сверх лимита", text)
        self.assertIn("Есть свободное время в течение дня", text)
        self.assertIn("Время клиенту не назначено", text)
        self.assertIn("Варианты начала для сообщения: 10:00", text)
        self.assertIn("Позиция в очереди", text)
        # В заголовке дня нет жёсткого окна «10:00–12:00».
        self.assertNotIn("10:00–12:00,", text.split("Свободное время в течение дня")[0])

    def test_day_mode_keeps_action_buttons(self) -> None:
        app = self.run_app(mode="day")

        labels = {item.label for item in app.button}
        for expected in (
            "Отметить как обработано",
            "Записал",
            "Перенёс",
            "Отказ",
            "Перезвонить позже",
        ):
            self.assertIn(expected, labels)

    def test_day_mode_mark_is_written_by_day_key(self) -> None:
        import json

        app = self.run_app(mode="day")
        button = next(
            item for item in app.button if item.label == "Отметить как обработано"
        )
        button.click().run(timeout=90)

        self.assertEqual(list(app.exception), [])
        marks = json.loads(self.marks_path.read_text(encoding="utf-8"))["marks"]
        self.assertEqual(len(marks), 1)
        key = next(iter(marks))
        self.assertIn("T00:00:00", key)
        self.assertNotIn("10:00", key.split("|")[2])

    def test_day_mode_draft_has_start_times_only(self) -> None:
        app = self.run_app(mode="day")
        toggle = next(
            item for item in app.button if item.label == "Черновик предложения"
        )
        toggle.click().run(timeout=90)

        drafts = [
            item.value
            for item in app.text_area
            if item.value.startswith("Черновик, не отправлено")
        ]
        self.assertTrue(drafts)
        self.assertIn("10:00", drafts[0])
        self.assertNotIn("10:00–", drafts[0])
        self.assertNotIn("12:00", drafts[0])

    def test_day_mode_diagnostics_has_queue_rows(self) -> None:
        app = self.run_app(mode="day", conversion_percent=25)

        rows = {
            row["Показатель"]: row["Значение"]
            for row in app.dataframe[0].value.to_dict("records")
        }
        self.assertEqual(rows["Ожидаемая конверсия, % (справочно)"], "25")
        self.assertIn("Кандидатов без окна", rows)
        self.assertIn("Причины отсутствия окна", rows)
        self.assertIn("Кандидатов в очереди дня", rows)
        self.assertNotIn("Кандидатов в лимите / сверх лимита", rows)

    # --- старые отметки по окну в режиме дня ---------------------------------

    OLD_WINDOW = datetime(2026, 11, 11, 10, 0, tzinfo=TZ).isoformat()

    def old_key(self) -> str:
        from dashboard.invite_marks import mark_key

        return mark_key(
            "11", self.OLD_WINDOW, CLIENT_A, SERVICE_CATEGORY, company_id=COMPANY
        )

    @property
    def results_path(self) -> Path:
        from dashboard.call_results import call_results_path_near

        return call_results_path_near(self.marks_path)

    @property
    def contact_log_path(self) -> Path:
        """Та же база контактов, что передаёт `run_app`: один файл на чтение и запись."""
        return Path(self._temporary_directory.name) / "contact_log.sqlite3"

    def seed_old_mark(self) -> None:
        from dashboard.invite_marks import mark_processed
        from dashboard.contact_store import KIND_CONTACTED, SOURCE_UI, record_event

        mark_processed(self.marks_path, [self.old_key()], now=NOW)
        # Двойная запись: правила «кого позвать» читают только contact_events.
        record_event(
            company_id=COMPANY,
            client_key=CLIENT_A,
            kind=KIND_CONTACTED,
            contacted_at=datetime.fromisoformat(self.OLD_WINDOW).date(),
            source=SOURCE_UI,
            path=self.contact_log_path,
        )

    def seed_old_result(self, code: str, reminder_at: datetime | None = None) -> None:
        from dashboard.call_results import record_result
        from dashboard.contact_store import (
            KIND_BOOKED,
            KIND_CALLBACK,
            KIND_REFUSED,
            KIND_RESCHEDULED,
            SOURCE_UI,
            record_event,
        )

        record_result(
            self.results_path,
            self.old_key(),
            code,
            now=NOW,
            client_key=CLIENT_A,
            client_name="Клиент 1",
            staff_name="Анна",
            window_start=self.OLD_WINDOW,
            category=SERVICE_CATEGORY,
            company_id=COMPANY,
            reminder_at=reminder_at,
        )
        kinds = {
            "booked": KIND_BOOKED,
            "rescheduled": KIND_RESCHEDULED,
            "refused": KIND_REFUSED,
            "callback_later": KIND_CALLBACK,
        }
        record_event(
            company_id=COMPANY,
            client_key=CLIENT_A,
            kind=kinds[code],
            contacted_at=datetime.fromisoformat(self.OLD_WINDOW).date(),
            callback_date=(
                reminder_at.date() if reminder_at is not None else None
            ),
            source=SOURCE_UI,
            path=self.contact_log_path,
        )

    @staticmethod
    def labels(app: AppTest) -> list[str]:
        return [item.label for item in app.button]

    @staticmethod
    def card_texts(app: AppTest) -> str:
        return " ".join(item.value for item in app.markdown)

    def test_day_mode_old_window_mark_pauses_client(self) -> None:
        self.seed_old_mark()

        app = self.run_app(mode="day")

        self.assertEqual(list(app.exception), [])
        # Пауза 21 день: обработанный клиент не попадает в очередь и в файл.
        self.assertNotIn("Клиент 1", self.card_texts(app))
        self.assertNotIn("Отметить как обработано", self.labels(app))
        self.assertIn("Локальные отметки «обработано»", self.card_texts(app))
        self.assertIn("Снять", self.labels(app))

    def test_day_mode_old_window_booked_result_blocks_card(self) -> None:
        from dashboard.call_results import RESULT_BOOKED

        self.seed_old_result(RESULT_BOOKED)

        app = self.run_app(mode="day")

        self.assertEqual(list(app.exception), [])
        self.assertNotIn("Отметить как обработано", self.labels(app))
        self.assertNotIn("Клиент 1", self.card_texts(app))

    def test_day_mode_old_window_refusal_blocks_card(self) -> None:
        from dashboard.call_results import RESULT_REFUSED

        self.seed_old_result(RESULT_REFUSED)

        app = self.run_app(mode="day")

        self.assertEqual(list(app.exception), [])
        self.assertNotIn("Отметить как обработано", self.labels(app))
        self.assertNotIn("Клиент 1", self.card_texts(app))
        # Отказ остаётся виден в своём блоке, где его можно снять.
        self.assertIn("Снять", self.labels(app))

    def test_day_mode_old_window_callback_is_listed_and_pauses_client(self) -> None:
        from dashboard.call_results import RESULT_CALLBACK_LATER

        self.seed_old_result(
            RESULT_CALLBACK_LATER,
            reminder_at=datetime(2026, 11, 12, 15, 0, tzinfo=TZ),
        )

        app = self.run_app(mode="day")

        self.assertEqual(list(app.exception), [])
        text = " ".join(item.value for item in app.caption)
        frames = [frame.value.to_dict("records") for frame in app.dataframe]
        rows = [row for rows in frames for row in rows]
        # Напоминание показывается в своём блоке, а пара «клиент + направление»
        # закрыта паузой 21 день: в очереди дня её нет.
        self.assertIn("напомнить 12.11.2026 15:00", text)
        self.assertTrue(
            any(row.get("Телефон (ключ)") == CLIENT_A for row in rows)
        )
        self.assertNotIn("Клиент 1", self.card_texts(app))
        self.assertNotIn("Отметить как обработано", self.labels(app))

    def test_day_mode_old_files_are_not_changed_or_rewritten(self) -> None:
        self.seed_old_mark()
        from dashboard.call_results import RESULT_BOOKED

        self.seed_old_result(RESULT_BOOKED)
        before = (
            self.marks_path.read_bytes(),
            self.results_path.read_bytes(),
        )

        self.run_app(mode="day")

        self.assertEqual(
            before, (self.marks_path.read_bytes(), self.results_path.read_bytes())
        )

    def test_day_mode_undo_of_old_mark_returns_client_to_queue(self) -> None:
        import json

        self.seed_old_mark()
        app = self.run_app(mode="day")
        # Карточки нет (пауза 21 день): отметка снимается в своём блоке.
        self.assertNotIn("Клиент 1", self.card_texts(app))
        undo = next(item for item in app.button if item.label == "Снять")

        undo.click().run(timeout=90)

        self.assertEqual(list(app.exception), [])
        marks = json.loads(self.marks_path.read_text(encoding="utf-8"))["marks"]
        self.assertEqual(marks, {})
        self.assertIn("Отметить как обработано", self.labels(app))
        self.assertIn("Клиент 1", self.card_texts(app))

    def test_day_mode_clearing_old_refusal_returns_client(self) -> None:
        from dashboard.call_results import RESULT_REFUSED

        self.seed_old_result(RESULT_REFUSED)
        app = self.run_app(mode="day")
        self.assertNotIn("Клиент 1", self.card_texts(app))
        clear = next(item for item in app.button if item.label == "Снять")

        clear.click().run(timeout=90)

        self.assertEqual(list(app.exception), [])
        self.assertIn("Клиент 1", self.card_texts(app))
        self.assertIn("Отметить как обработано", self.labels(app))

    def test_day_mode_undo_notice_after_booked_returns_client(self) -> None:
        app = self.run_app(mode="day")
        booked = next(item for item in app.button if item.label == "Записал")
        booked.click().run(timeout=90)
        self.assertNotIn("Клиент 1", self.card_texts(app))
        undo = next(
            item for item in app.button if item.label == "Отменить действие"
        )

        undo.click().run(timeout=90)

        self.assertEqual(list(app.exception), [])
        self.assertIn("Клиент 1", self.card_texts(app))

    def test_day_mode_bad_conversion_is_reported(self) -> None:
        app = self.run_app(mode="day", conversion_percent=0)

        self.assertEqual(list(app.exception), [])
        errors = " ".join(item.value for item in app.error)
        self.assertIn("конверсии", errors)

    def test_tab_opens_without_errors(self) -> None:
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        headers = " ".join(item.value for item in app.subheader)
        self.assertIn("Кого позвать", headers)

    def test_filters_are_present(self) -> None:
        app = self.run_app()

        labels = [item.label for item in app.selectbox]
        self.assertIn("Дата", labels)
        self.assertIn("Мастер", labels)
        self.assertIn("Категория", labels)
        self.assertIn("Приоритет", labels)
        self.assertIn("Статус замены", labels)

    def test_required_blocks_are_shown(self) -> None:
        app = self.run_app()
        text = " ".join(item.value for item in app.markdown)
        text += " ".join(item.value for item in app.caption)

        self.assertIn("Требует уточнения", text)
        self.assertIn("Нет окон", text)
        self.assertIn("Unplaced replacements", text)

    def test_personal_client_shown_before_others(self) -> None:
        app = self.run_app()
        markdown = [item.value for item in app.markdown]

        personal_idx = next(
            (
                index
                for index, value in enumerate(markdown)
                if "Персональные клиенты" in value
            ),
            None,
        )
        others_idx = next(
            (
                index
                for index, value in enumerate(markdown)
                if "Остальные подходящие клиенты" in value
            ),
            None,
        )
        self.assertIsNotNone(personal_idx)
        if others_idx is not None and personal_idx is not None:
            self.assertLess(personal_idx, others_idx)

    def test_replacement_of_dismissed_master_is_shown(self) -> None:
        # Клиент ходил к Полине (id 99) вместе с Анной; Полину уволили, и
        # последний визит — у неё: показывается рекомендуемая замена Анна.
        rows = []
        for index in range(6):
            rows.append(
                visit(
                    f"r{index}",
                    (date(2026, 6, 1) + timedelta(days=30 * index)).isoformat(),
                    phone=CLIENT_A,
                    client_id=1,
                    staff_id=(99 if index % 2 else 11),
                    staff_name=("Полина" if index % 2 else "Анна"),
                )
            )
        rows.append(
            visit(
                "last",
                "2026-09-20",
                phone=CLIENT_A,
                client_id=1,
                staff_id=99,
                staff_name="Полина",
            )
        )
        self._reseed([rows])
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        text = " ".join(item.value for item in app.success)
        text += " ".join(item.value for item in app.warning)
        self.assertIn("Полина уволен", text)
        self.assertIn("Рекомендуемая замена: Анна", text)

    def _reseed(self, pages: list[list[dict]]) -> None:
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter(
                pages if company_id == COMPANY else []
            ),
        )
        self.store = VisitHistoryStore(self.path)

    def test_dismissed_master_is_never_a_window_master(self) -> None:
        # Даже если источник вернул окно уволенного мастера, в подборе его нет.
        dismissed_check = load_check_with(
            (free_window("99", "Полина", date(2026, 11, 11), 10, 120),)
        )
        app = self.run_app(load_check=dismissed_check)

        self.assertEqual(list(app.exception), [])
        text = " ".join(item.value for item in app.markdown)
        self.assertNotIn("Полина —", text)
        self.assertIn("Свободных окон для подбора сейчас нет", " ".join(
            item.value for item in app.info
        ))

    def test_stage_filter_is_present_and_narrows_clients(self) -> None:
        app = self.run_app()

        labels = [item.label for item in app.selectbox]
        self.assertIn("Стадия", labels)
        # Клиент A — «тёплый» (срок прошёл 43 дня назад) при окне 11.11.
        stage_select = app.selectbox(key=FILTER_STAGE_KEY)
        self.assertIn("тёплый", stage_select.options)

        stage_select.set_value("тёплый").run(timeout=90)

        self.assertEqual(list(app.exception), [])
        self.assertEqual(self._metrics(app)["Клиентов в списке"], "1 из 1")
        self.assertIn(
            "стадия «тёплый»",
            " ".join(item.value for item in app.markdown),
        )
        self.assertIn(CLIENT_A, " ".join(item.value for item in app.markdown))

    def test_date_filter_changes_visible_result(self) -> None:
        app = self.run_app()
        day_select = app.selectbox(key=FILTER_DAY_KEY)
        # Второе окно — другой день (12.11) без клиентов.
        day_select.set_value(day_select.options[2]).run(timeout=90)

        self.assertEqual(list(app.exception), [])
        after = self._metrics(app)
        self.assertEqual(after["Окон по фильтру"], "1 из 2")
        self.assertEqual(after["Клиентов в списке"], "0 из 1")
        self.assertIn(
            "дата 12.11.2026",
            " ".join(item.value for item in app.markdown),
        )

    def test_category_filter_changes_visible_result(self) -> None:
        # Два направления: стрижки у Анны и маникюр у Бориса в одном дне.
        nail_id = "201"
        nail_title = "Маникюр классический"
        rows = monthly(1, CLIENT_A, staff_id=11, staff_name="Анна")
        rows += monthly(
            2, CLIENT_B, staff_id=22, staff_name="Борис",
            service_id=nail_id, service_title=nail_title,
        )
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([rows]),
        )
        self.store = VisitHistoryStore(self.path)
        self.load_check = load_check_with(
            (
                free_window("11", "Анна", date(2026, 11, 11), 10, 120),
                free_window("22", "Борис", date(2026, 11, 11), 14, 120),
            )
        )
        from dashboard.service_timings import ServiceCatalog, ServiceTiming

        base_catalog = test_timing_catalog()
        timings = dict(base_catalog.timings)
        for staff_id in ("11", "22"):
            timings[(COMPANY, staff_id, nail_id)] = ServiceTiming(
                company_id=COMPANY,
                staff_id=staff_id,
                service_id=nail_id,
                duration_minutes=45.0,
                source="test",
                updated_at=NOW,
            )
        catalog = ServiceCatalog(
            company_id=COMPANY,
            services_by_staff={},
            timings=timings,
            updated_at=NOW,
            max_age_hours=24,
        )

        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": self.load_check,
                "now": NOW,
                "store": self.store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                "timing_catalog": catalog,
                "categories": {
                    SERVICE_ID: SERVICE_CATEGORY,
                    nail_id: "Ногтевой сервис",
                },
                "statuses": test_statuses(),
            }
        )
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        self.assertEqual(self._metrics(app)["Клиентов в списке"], "2 из 2")

        app.selectbox(key=FILTER_CATEGORY_KEY).set_value("Ногтевой сервис").run(
            timeout=90
        )

        self.assertEqual(list(app.exception), [])
        after = self._metrics(app)
        self.assertEqual(after["Клиентов в списке"], "1 из 2")
        self.assertIn(
            "категория «Ногтевой сервис»",
            " ".join(item.value for item in app.markdown),
        )
        visible = " ".join(item.value for item in app.markdown)
        self.assertIn(CLIENT_B, visible)
        self.assertNotIn(CLIENT_A, visible)
        # Окон с клиентами после фильтра ровно столько, сколько с выбранной
        # категорией: карточек без клиентов фильтр не оставляет.
        self.assertEqual(after["Окон с клиентами"], "1")

    def test_category_filter_leaves_no_empty_cards(self) -> None:
        # Клиент A — приглашение по стрижке; у окна Бориса клиентов нет.
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        before = self._metrics(app)
        self.assertEqual(before["Окон по фильтру"], "2 из 2")
        self.assertEqual(before["Окон с клиентами"], "1")

        app.selectbox(key=FILTER_CATEGORY_KEY).set_value("Парикмахерский зал").run(
            timeout=90
        )

        self.assertEqual(list(app.exception), [])
        after = self._metrics(app)
        # Пустое окно Бориса скрыто фильтром по категории, а не показано
        # карточкой без клиентов — иначе фильтр выглядит неработающим.
        self.assertEqual(after["Окон по фильтру"], "1 из 2")
        self.assertEqual(after["Окон с клиентами"], "1")
        self.assertNotIn(
            "Нет подходящих клиентов для этого окна",
            " ".join(item.value for item in app.markdown)
            + " ".join(item.value for item in app.info),
        )

    def _reseed_with_clarification(self) -> None:
        """Клиент A — приглашение; клиент B — уточнение (нет длительности)."""
        rows = monthly(1, CLIENT_A, staff_id=11, staff_name="Анна")
        rows += monthly(
            2,
            CLIENT_B,
            staff_id=11,
            staff_name="Анна",
            service_id="25207039",
            service_title="Окрашивание в один тон",
        )
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([rows]),
        )
        self.store = VisitHistoryStore(self.path)
        # У «Окрашивания» длительность неизвестна, поэтому клиент B попадает
        # в «Требует уточнения», а не в список окна.
        from dashboard.service_timings import ServiceCatalog, ServiceTiming

        timings = dict(test_timing_catalog().timings)
        timings[(COMPANY, "11", "25207039")] = ServiceTiming(
            company_id=COMPANY,
            staff_id="11",
            service_id="25207039",
            duration_minutes=None,
            source="test",
            updated_at=NOW,
        )
        self.timing_catalog = ServiceCatalog(
            company_id=COMPANY,
            services_by_staff={},
            timings=timings,
            updated_at=NOW,
            max_age_hours=24,
        )

    def test_clarification_block_is_hidden_by_stage_filter(self) -> None:
        self._reseed_with_clarification()
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        text = " ".join(item.value for item in app.markdown)
        self.assertIn("Требует уточнения", text)

        # Стадия выбрана: у уточнений стадии нет, поэтому блок исчезает,
        # а обычные приглашения фильтруются по стадии.
        app.selectbox(key=FILTER_STAGE_KEY).set_value("тёплый").run(timeout=90)

        self.assertEqual(list(app.exception), [])
        text = " ".join(item.value for item in app.markdown)
        self.assertNotIn("Требует уточнения", text)
        self.assertEqual(self._metrics(app)["Клиентов в списке"], "1 из 1")
        visible = " ".join(item.value for item in app.markdown)
        self.assertIn(CLIENT_A, visible)
        self.assertNotIn(CLIENT_B, visible)

    def _metrics(self, app: AppTest) -> dict[str, str]:
        return {item.label: item.value for item in app.metric}

    def test_master_filter_changes_visible_result(self) -> None:
        # Регресс-тест: выбор мастера должен менять то, что видно на экране.
        app = self.run_app()
        before = self._metrics(app)
        # Оба окна показаны: пустое окно Бориса не прячется, а идёт в конце.
        self.assertEqual(before["Окон по фильтру"], "2 из 2")
        self.assertEqual(before["Окон с клиентами"], "1")

        app.selectbox(key=FILTER_STAFF_KEY).set_value("22 — Борис").run(timeout=90)

        self.assertEqual(list(app.exception), [])
        after = self._metrics(app)
        # У Бориса одно окно и ни одного клиента.
        self.assertEqual(after["Окон по фильтру"], "1 из 2")
        self.assertEqual(after["Окон с клиентами"], "0")
        self.assertEqual(after["Клиентов в списке"], "0 из 1")
        self.assertIn(
            "мастер 22",
            " ".join(item.value for item in app.markdown),
        )

    def test_priority_filter_changes_visible_result(self) -> None:
        app = self.run_app()
        priority_select = app.selectbox(key=FILTER_PRIORITY_KEY)
        # Единственный приоритет в данных — 1; фильтр по нему оставляет окно.
        priority_select.set_value(priority_select.options[1]).run(timeout=90)

        self.assertEqual(list(app.exception), [])
        self.assertIn(
            "приоритет 1",
            " ".join(item.value for item in app.markdown),
        )

    def _reseed_with_foreign_client(self) -> None:
        foreign = [
            {**row, "client": {**row["client"], "phone": "79160000077"}}
            for row in monthly(7, "79160000077")
        ]
        sync_all_visit_history_paged(
            self.path,
            [
                {"id": int(COMPANY), "public_title": "Салон"},
                {"id": 99817, "public_title": "Другой салон"},
            ],
            START,
            END,
            lambda company_id, start, end: iter(
                [monthly(1, CLIENT_A)]
                if company_id == COMPANY
                else [foreign]
                if company_id == "99817"
                else []
            ),
        )
        self.store = VisitHistoryStore(self.path)

    def test_other_branch_client_not_in_main_list_on_screen(self) -> None:
        self._reseed_with_foreign_client()
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        main_text = " ".join(item.value for item in app.markdown)
        # Клиент другого филиала не показан среди клиентов окна...
        self.assertNotIn("79160000077", main_text)
        # ...но виден в отдельном блоке с пометкой.
        blocks = " ".join(item.value for item in app.markdown)
        self.assertIn("Другой филиал", blocks)
        frames = [frame.value.to_dict("records") for frame in app.dataframe]
        foreign_rows = [
            row for rows in frames for row in rows
            if row.get("Телефон (ключ)") == "79160000077"
        ]
        self.assertEqual(len(foreign_rows), 1)
        self.assertEqual(foreign_rows[0]["Пометка"], "другой филиал")

    def test_client_limit_keeps_personal_first_and_reports_hidden(self) -> None:
        from dashboard.who_to_invite_ui import (
            DEFAULT_CLIENT_LIMIT,
            _limit_clients,
        )

        personal = [{"client_key": f"p{i}", "personal": True} for i in range(3)]
        others = [{"client_key": f"o{i}", "personal": False} for i in range(40)]

        shown_personal, shown_others = _limit_clients(personal, others, 10)

        self.assertEqual(len(shown_personal), 3)
        self.assertEqual(len(shown_others), 7)
        self.assertEqual(len(shown_personal) + len(shown_others), 10)
        self.assertEqual(DEFAULT_CLIENT_LIMIT, 10)
        # Если персональных больше лимита — показываются только они.
        many = [{"client_key": f"p{i}", "personal": True} for i in range(15)]
        only_personal, none_others = _limit_clients(many, others, 10)
        self.assertEqual((len(only_personal), len(none_others)), (10, 0))

    def test_client_limit_selector_is_present(self) -> None:
        app = self.run_app()

        labels = [item.label for item in app.selectbox]
        self.assertIn("Клиентов в окне", labels)

    def test_diagnostics_block_is_shown(self) -> None:
        from dashboard.who_to_invite import PoolDiagnostics

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        labels = [item.label for item in app.expander]
        self.assertIn("Диагностика подбора", labels)
        # В блоке видны все показатели: клиенты филиала, пары, исключения,
        # причины, клиенты с окнами и дубликаты до/после.
        rows = PoolDiagnostics().rows
        names = {row["Показатель"] for row in rows}
        for expected in (
            "Уникальных клиентов филиала",
            "Пар «клиент × направление»",
            "Исключено из-за будущей записи (30 дней)",
            "Кандидатов по причинам",
            "Клиентов с подходящими окнами",
            "Повторов клиента в окнах до исправления",
            "Повторов клиента в окнах после исправления",
            "Время расчёта, с",
        ):
            self.assertIn(expected, names)

    def test_client_card_shows_variants(self) -> None:
        # У клиента два окна у одного мастера: карточка одна, второе окно —
        # вариант внутри неё, а не отдельная строка списка.
        self.load_check = load_check_with(
            (
                free_window("11", "Анна", date(2026, 11, 11), 10, 120),
                free_window("11", "Анна", date(2026, 11, 12), 10, 120),
            )
        )

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        captions = [item.value for item in app.caption]
        variants = [text for text in captions if "Ещё подходит окон" in text]
        self.assertTrue(variants)
        self.assertIn("Ещё подходит окон: 1", variants[0])
        # Окно-вариант не дублирует клиента отдельной карточкой.
        markdown = [item.value for item in app.markdown]
        client_cards = [text for text in markdown if CLIENT_A in text]
        self.assertEqual(len(client_cards), 1)

    def test_client_card_shows_stage_without_discount_claim(self) -> None:
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        captions = [item.value for item in app.caption]
        stage_captions = [text for text in captions if text.startswith("Стадия:")]
        self.assertTrue(stage_captions)
        # Клиент A: последний визит 30.08, медиана 30 дней, окно 11.11 —
        # срок прошёл 43 дня назад, значит стадия «тёплый».
        self.assertIn("«тёплый»", stage_captions[0])
        # Подпись стадии не утверждает отсутствие скидки: процент даёт блок
        # рекомендации, и подпись не должна ему противоречить.
        self.assertNotIn("без скидок", stage_captions[0])
        self.assertNotIn("%", stage_captions[0])

    def test_empty_window_is_last_on_screen(self) -> None:
        app = self.run_app()

        titles = [
            item.value for item in app.markdown if item.value.startswith("**") and "—" in item.value
        ]
        anna = next(i for i, text in enumerate(titles) if "Анна" in text)
        boris = next(i for i, text in enumerate(titles) if "Борис" in text)
        self.assertLess(anna, boris)

    def test_screen_works_with_naive_now(self) -> None:
        # Реальный запуск: datetime.now() без часового пояса, окна — с поясом.
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": self.load_check,
                "now": datetime(2026, 11, 10, 12, 0),  # без tzinfo
                "store": self.store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                "timing_catalog": test_timing_catalog(),
                "categories": test_categories(),
                "statuses": test_statuses(),
            }
        )
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        errors = " ".join(item.value for item in app.error)
        self.assertNotIn("часовым поясом", errors)

    def test_no_source_message_without_timezone(self) -> None:
        app = AppTest.from_string(
            "from dashboard.who_to_invite_ui import render_who_to_invite\n"
            "render_who_to_invite()\n"
        )
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        text = " ".join(item.value for item in app.info)
        self.assertIn("загрузите смены филиала", text)


    def test_whatsapp_in_previous_report_pauses_client(self) -> None:
        # Отчёт за прошлый день применён импортом: «WhatsApp» попадает в
        # contact_events с датой работы отчёта, поэтому пара закрыта на 21 день.
        from dashboard.admin_task_import import import_report
        from test_admin_task_import import write_report

        reports = Path(self._temporary_directory.name) / "reports"
        reports.mkdir()
        source = write_report(
            reports / f"Отчёт_{COMPANY}_20261109.xlsx",
            [{"contact": "WhatsApp", "client": CLIENT_A}],
        )
        import_report(
            source,
            company_id=COMPANY,
            status_path=Path(self._temporary_directory.name) / "status.json",
            contact_log_path=self.contact_log_path,
        )

        app = self.run_app(report_dirs=(reports,))

        self.assertEqual(list(app.exception), [])
        self.assertNotIn(
            CLIENT_A, " ".join(item.value for item in app.markdown)
        )

    def test_whatsapp_status_in_dashboard_pauses_client(self) -> None:
        # Отметка «WhatsApp» в дашборде вчера: сегодня пару не показываем.
        from dashboard.admin_task_status import (
            CONTACT_WHATSAPP,
            status_path_near as status_file,
            update_status,
        )
        from dashboard.invite_marks import mark_key

        # Экран читает статус из переданного пути, иначе — из файла филиала
        # рядом с отметками «Обработано».
        status_path = getattr(self, "status_path", None) or status_file(
            self.marks_path, COMPANY
        )

        update_status(
            status_path,
            mark_key(
                "11",
                self.OLD_WINDOW,
                CLIENT_A,
                SERVICE_CATEGORY,
                company_id=COMPANY,
            ),
            contact_status=CONTACT_WHATSAPP,
            client_key=CLIENT_A,
            client_name="Клиент 1",
            staff_name="Анна",
            window_start=self.OLD_WINDOW,
            category=SERVICE_CATEGORY,
            company_id=COMPANY,
            now=NOW - timedelta(days=1),
        )
        # Двойная запись: правила читают contact_events, дата — окно задачи.
        from dashboard.contact_store import KIND_CONTACTED, SOURCE_UI, record_event

        record_event(
            company_id=COMPANY,
            client_key=CLIENT_A,
            kind=KIND_CONTACTED,
            contacted_at=datetime.fromisoformat(self.OLD_WINDOW).date(),
            channel="whatsapp",
            source=SOURCE_UI,
            path=self.contact_log_path,
        )

        app = self.run_app(mode="day")

        self.assertEqual(list(app.exception), [])
        self.assertNotIn(
            CLIENT_A, " ".join(item.value for item in app.markdown)
        )
        self.assertNotIn("Отметить как обработано", self.labels(app))

    def test_status_json_alone_does_not_change_queue(self) -> None:
        """JSON-журнал статуса больше не правило: паузу даёт только contact_events."""
        from dashboard.admin_task_status import (
            CONTACT_WHATSAPP,
            status_path_near as status_file,
            update_status,
        )
        from dashboard.invite_marks import mark_key

        status_path = getattr(self, "status_path", None) or status_file(
            self.marks_path, COMPANY
        )
        update_status(
            status_path,
            mark_key(
                "11",
                self.OLD_WINDOW,
                CLIENT_A,
                SERVICE_CATEGORY,
                company_id=COMPANY,
            ),
            contact_status=CONTACT_WHATSAPP,
            client_key=CLIENT_A,
            client_name="Клиент 1",
            staff_name="Анна",
            window_start=self.OLD_WINDOW,
            category=SERVICE_CATEGORY,
            company_id=COMPANY,
            now=NOW,
        )

        app = self.run_app(mode="day")

        self.assertEqual(list(app.exception), [])
        # Без события в contact_events клиент остаётся в очереди: единый
        # источник правил — база контактов, а не JSON-файл статуса.
        self.assertIn(CLIENT_A, " ".join(item.value for item in app.markdown))


class MarksButtonTests(unittest.TestCase):
    """Кнопка «Отметить как обработано» пишет только локальный файл."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"
        self.marks_path = Path(self._temporary_directory.name) / "marks.json"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_processing_button_marks_locally_only(self) -> None:
        # Кнопка на экране пишет только локальный файл и не меняет записи.
        from dashboard.visit_history import VisitHistoryStore

        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([monthly(1, CLIENT_A)]),
        )
        store = VisitHistoryStore(self.path)
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": load_check_with(
                    (free_window("11", "Анна", date(2026, 11, 11), 10, 120),)
                ),
                "now": NOW,
                "store": store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                "timing_catalog": test_timing_catalog(),
                "categories": test_categories(),
                "statuses": test_statuses(),
            }
        )
        before_version = store.data_version()
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)
        self.assertEqual(list(app.exception), [])

        buttons = [item for item in app.button if "обработано" in (item.label or "")]
        self.assertTrue(buttons, "Кнопка отметки не найдена")
        buttons[0].click()
        app.run(timeout=90)

        # Отметка записалась локально; история/записи не изменились.
        self.assertTrue(self.marks_path.exists())
        self.assertEqual(VisitHistoryStore(self.path).data_version(), before_version)

    def test_marking_writes_only_local_file(self) -> None:
        from dashboard.invite_marks import load_marks, mark_key, mark_processed

        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([monthly(1, CLIENT_A)]),
        )
        store = VisitHistoryStore(self.path)
        version_before = store.data_version()

        key = mark_key(
            "11",
            f"{NOW + timedelta(days=1)}",
            CLIENT_A,
            "Парикмахерский зал",
            company_id=COMPANY,
        )
        mark_processed(self.marks_path, [key], now=NOW)

        # Локальный файл обновился, записи и история YCLIENTS — нет.
        self.assertIn(key, load_marks(self.marks_path))
        self.assertEqual(VisitHistoryStore(self.path).data_version(), version_before)


class CallResultButtonsTests(unittest.TestCase):
    """Кнопки результата звонка: локальный JSON, очередь меняется на экране."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"
        self.marks_path = Path(self._temporary_directory.name) / "marks.json"
        self.results_path = (
            Path(self._temporary_directory.name) / "call_results.json"
        )
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([monthly(1, CLIENT_A)]),
        )
        self.store = VisitHistoryStore(self.path)
        self.load_check = load_check_with(
            (free_window("11", "Анна", date(2026, 11, 11), 10, 120),)
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def run_app(self) -> AppTest:
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": self.load_check,
                "now": NOW,
                "store": self.store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                "results_path": self.results_path,
                "timing_catalog": test_timing_catalog(),
                "categories": test_categories(),
                "statuses": test_statuses(),
            }
        )
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)
        return app

    def click(self, app: AppTest, label: str) -> AppTest:
        buttons = [item for item in app.button if (item.label or "") == label]
        self.assertTrue(buttons, f"Кнопка «{label}» не найдена")
        buttons[0].click()
        app.run(timeout=90)
        return app

    def stored(self) -> dict:
        from dashboard.call_results import load_results

        return load_results(self.results_path)

    def test_result_buttons_are_present(self) -> None:
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        labels = {item.label for item in app.button}
        for expected in ("Записал", "Перенёс", "Отказ", "Перезвонить позже"):
            self.assertIn(expected, labels)

    def test_booked_result_is_saved_locally(self) -> None:
        app = self.run_app()
        before_version = VisitHistoryStore(self.path).data_version()

        app = self.click(app, "Записал")

        self.assertEqual(list(app.exception), [])
        results = self.stored()
        self.assertEqual(len(results), 1)
        stored = list(results.values())[0]
        self.assertEqual(stored.result, "booked")
        self.assertEqual(stored.client_key, CLIENT_A)
        # Записи и история YCLIENTS не менялись: только локальный JSON.
        self.assertEqual(
            VisitHistoryStore(self.path).data_version(), before_version
        )

    def test_refusal_removes_client_from_queue(self) -> None:
        app = self.run_app()
        self.assertIn(CLIENT_A, " ".join(item.value for item in app.markdown))

        app = self.click(app, "Отказ")

        self.assertEqual(list(app.exception), [])
        markdown = " ".join(item.value for item in app.markdown)
        self.assertNotIn(CLIENT_A, markdown)
        stored = list(self.stored().values())[0]
        self.assertEqual(stored.result, "refused")
        # Клиент не удалён из истории: визиты на месте, база не менялась.
        self.assertTrue(self.store.client_visits(COMPANY, "1", START, END))

    def test_callback_later_creates_reminder_with_chosen_time(self) -> None:
        app = self.run_app()

        app = self.click(app, "Перезвонить позже")
        # Панель открывает выбор даты и времени в поясе филиала.
        self.assertEqual(
            [item.label for item in app.date_input], ["Дата напоминания"]
        )
        self.assertEqual(
            [item.label for item in app.time_input], ["Время напоминания"]
        )
        app = self.click(app, "Сохранить напоминание")

        self.assertEqual(list(app.exception), [])
        markdown = " ".join(item.value for item in app.markdown)
        self.assertIn("Напоминания перезвонить", markdown)
        frames = [frame.value.to_dict("records") for frame in app.dataframe]
        reminders = [
            row for rows in frames for row in rows
            if row.get("Телефон (ключ)") == CLIENT_A
            and row.get("Отмечено")
        ]
        self.assertEqual(len(reminders), 1)
        self.assertEqual(reminders[0]["Мастер"], "Анна")
        self.assertEqual(reminders[0]["Состояние"], "ожидает срока")
        stored = list(self.stored().values())[0]
        self.assertEqual(stored.result, "callback_later")
        self.assertIsNotNone(stored.reminder_at)
        self.assertGreater(stored.reminder_at, NOW)

    def test_callback_in_the_past_is_rejected(self) -> None:
        app = self.run_app()
        app = self.click(app, "Перезвонить позже")

        # Дата по умолчанию — завтра; ставим заведомо прошедшее время.
        app.date_input[0].set_value(date(2026, 11, 9)).run(timeout=90)
        app.time_input[0].set_value(time(9, 0)).run(timeout=90)
        app = self.click(app, "Сохранить напоминание")

        self.assertEqual(list(app.exception), [])
        errors = " ".join(item.value for item in app.error)
        self.assertIn("должно быть в будущем", errors)
        self.assertEqual(self.stored(), {})

    def test_reminders_block_is_empty_without_marks(self) -> None:
        app = self.run_app()

        text = " ".join(item.value for item in app.markdown)
        text += " ".join(item.value for item in app.caption)
        self.assertIn("Напоминания перезвонить", text)
        self.assertIn("Напоминаний перезвонить нет.", text)


@requires_streamlit
class LocalMarksScreenTests(unittest.TestCase):
    """Локальные отметки на экране: подтверждение, отмена, филиал, legacy."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        base = Path(self._temporary_directory.name)
        self.path = base / "visits.sqlite3"
        self.marks_path = base / "marks.json"
        self.results_path = base / "call_results.json"
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([monthly(1, CLIENT_A)]),
        )
        self.store = VisitHistoryStore(self.path)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def run_app(self, **overrides: Any) -> AppTest:
        args = {
            "load_check": load_check_with(
                (free_window("11", "Анна", date(2026, 11, 11), 10, 120),)
            ),
            "now": NOW,
            "store": self.store,
            "company_id": COMPANY,
            "timezone_name": "Europe/Moscow",
            "marks_path": self.marks_path,
            "results_path": self.results_path,
            "timing_catalog": test_timing_catalog(),
            "categories": test_categories(),
            "statuses": test_statuses(),
        }
        args.update(overrides)
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(args)
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)
        return app

    def click(self, app: AppTest, label: str) -> AppTest:
        buttons = [item for item in app.button if (item.label or "") == label]
        self.assertTrue(buttons, f"Кнопка «{label}» не найдена")
        buttons[0].click()
        app.run(timeout=90)
        return app

    def text(self, app: AppTest) -> str:
        parts = [item.value for item in app.markdown]
        parts += [item.value for item in app.caption]
        parts += [item.value for item in app.success]
        return " ".join(parts)

    def test_processing_mark_shows_confirmation_and_time(self) -> None:
        app = self.run_app()
        self.assertEqual(list(app.exception), [])

        app = self.click(app, "Отметить как обработано")

        self.assertEqual(list(app.exception), [])
        success = " ".join(item.value for item in app.success)
        self.assertIn("Клиент 1, телефон …0001", success)
        self.assertIn("отмечено как обработанное", success)
        self.assertIn("10.11.2026 12:00 (Europe/Moscow)", success)
        # Неверной фразы про убранное приглашение быть не должно.
        self.assertNotIn("убрано из активного списка", success)
        # Пауза 21 день: карточки в очереди нет, отметка видна в своём блоке.
        self.assertNotIn("Клиент 1", " ".join(item.value for item in app.markdown))
        self.assertIn("изменено 10.11.2026 12:00", self.text(app))
        # Постоянный блок даёт отмену и закрытие.
        self.assertIn("Отменить действие", [item.label for item in app.button])
        self.assertIn("Скрыть уведомление", [item.label for item in app.button])

    def test_processing_mark_survives_restart(self) -> None:
        self.click(self.run_app(), "Отметить как обработано")

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        # После перезапуска пара всё ещё в паузе: карточки нет, отметка есть.
        self.assertNotIn("Клиент 1", " ".join(item.value for item in app.markdown))
        self.assertIn("изменено", self.text(app))
        self.assertNotIn(
            "Отметить как обработано", [item.label for item in app.button]
        )
        self.assertIn("Снять", [item.label for item in app.button])

    def test_processing_mark_can_be_undone(self) -> None:
        app = self.click(self.run_app(), "Отметить как обработано")

        app = self.click(app, "Снять")

        self.assertEqual(list(app.exception), [])
        self.assertIn("отметка «обработано» снята", " ".join(
            item.value for item in app.success
        ))
        self.assertIn(
            "Отметить как обработано", [item.label for item in app.button]
        )
        self.assertIn("Клиент 1", " ".join(item.value for item in app.markdown))
        # Файл остался без отметок: отмена сохраняется после перезапуска.
        from dashboard.invite_marks import load_marks

        self.assertEqual(load_marks(self.marks_path), {})

    def test_repeated_result_overwrites_one_record(self) -> None:
        app = self.click(self.run_app(), "Записал")

        # Пауза 21 день убирает карточку: снимаем результат и ставим другой.
        app = self.click(app, "Снять")
        app = self.click(app, "Перенёс")

        from dashboard.call_results import load_results

        results = load_results(self.results_path)
        self.assertEqual(len(results), 1)
        self.assertEqual(list(results.values())[0].result, "rescheduled")

    def test_result_mark_shows_status_and_time_after_restart(self) -> None:
        self.click(self.run_app(), "Записал")

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        self.assertIn(
            "результат «Записал», изменено 10.11.2026 12:00",
            self.text(app),
        )
        # Результат закрывает пару на 21 день: карточки в очереди нет.
        self.assertNotIn("Клиент 1", " ".join(item.value for item in app.markdown))
        self.assertIn("Снять", [item.label for item in app.button])

    def test_refusal_can_be_undone_and_client_returns(self) -> None:
        app = self.click(self.run_app(), "Отказ")
        self.assertNotIn(CLIENT_A, " ".join(item.value for item in app.markdown))
        self.assertIn("Отказы по приглашениям", self.text(app))

        app = self.click(app, "Снять")

        self.assertEqual(list(app.exception), [])
        self.assertIn(CLIENT_A, " ".join(item.value for item in app.markdown))
        self.assertIn("отказ снят", " ".join(item.value for item in app.success))

    def test_undo_respects_current_filters(self) -> None:
        # Два окна в разные дни: после снятия отказа приглашение возвращается
        # только в окно, которое проходит текущий фильтр по дате.
        app = self.run_app(
            load_check=load_check_with(
                (
                    free_window("11", "Анна", date(2026, 11, 11), 10, 120),
                    free_window("22", "Борис", date(2026, 11, 12), 10, 120),
                )
            )
        )
        app = self.click(app, "Отказ")
        self.assertNotIn(CLIENT_A, " ".join(item.value for item in app.markdown))

        app.selectbox(key=FILTER_DAY_KEY).set_value("12.11.2026").run(timeout=90)
        app = self.click(app, "Снять")

        self.assertEqual(list(app.exception), [])
        # Отказ снят, но фильтр по дате 12.11 эту пару не показывает.
        self.assertNotIn(CLIENT_A, " ".join(item.value for item in app.markdown))
        from dashboard.call_results import load_results

        self.assertEqual(load_results(self.results_path), {})

        app.selectbox(key=FILTER_DAY_KEY).set_value("Все").run(timeout=90)
        self.assertIn(CLIENT_A, " ".join(item.value for item in app.markdown))

    def test_past_window_is_not_restored_after_undo(self) -> None:
        from dashboard.call_results import record_result

        # Окно 11.11 в прошлом относительно 15.11: отказ снимается, но
        # приглашение в прошедшее окно не возвращается.
        past_now = datetime(2026, 11, 15, 12, 0, tzinfo=TZ)
        key = (
            f"{COMPANY}|11|2026-11-11T10:00:00+03:00|{CLIENT_A}"
            "|Парикмахерский зал"
        )
        record_result(
            self.results_path,
            key,
            "refused",
            now=past_now,
            client_key=CLIENT_A,
            category="Парикмахерский зал",
        )

        app = self.run_app(now=past_now)

        self.assertEqual(list(app.exception), [])
        self.assertNotIn(CLIENT_A, " ".join(item.value for item in app.markdown))

    def test_marks_of_other_branch_are_not_applied(self) -> None:
        from dashboard.invite_marks import mark_key, mark_processed

        other = mark_key(
            "11",
            f"{NOW + timedelta(days=1)}",
            CLIENT_A,
            "Парикмахерский зал",
            company_id="99999",
        )
        mark_processed(self.marks_path, [other], now=NOW)

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        # Чужая отметка не применяется и не видна в блоке отметок филиала.
        self.assertNotIn("Обработано: изменено", self.text(app))
        self.assertIn(
            "Отметить как обработано", [item.label for item in app.button]
        )
        self.assertIn(
            "Локальных отметок «обработано» по этому филиалу нет.",
            self.text(app),
        )

    def test_refusal_of_other_branch_does_not_hide_client(self) -> None:
        from dashboard.call_results import record_result

        record_result(
            self.results_path,
            f"99999|11|{NOW + timedelta(days=1)}|{CLIENT_A}|Парикмахерский зал",
            "refused",
            now=NOW,
        )

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        self.assertIn(CLIENT_A, " ".join(item.value for item in app.markdown))
        self.assertIn("Отказов по этому филиалу нет.", self.text(app))

    def test_old_marks_are_shown_as_legacy(self) -> None:
        import json

        old_key = f"11|{NOW + timedelta(days=1)}|{CLIENT_A}|Парикмахерский зал"
        self.marks_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "marks": {old_key: NOW.isoformat(timespec="seconds")},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        text = self.text(app)
        # Старая отметка не применяется к очереди, но показана отдельно.
        self.assertNotIn("Обработано: изменено", text)
        self.assertIn(
            "Старые отметки без филиала",
            [item.label for item in app.expander],
        )
        self.assertIn(
            "филиал нельзя определить однозначно", text
        )
        backups = list(
            self.marks_path.parent.glob(
                f"{self.marks_path.stem}.backup-*{self.marks_path.suffix}"
            )
        )
        self.assertEqual(len(backups), 1)

    def test_reminder_is_shown_as_overdue_after_due(self) -> None:
        from dashboard.call_results import record_result

        key = (
            f"{COMPANY}|11|{NOW + timedelta(days=1)}|{CLIENT_A}"
            "|Парикмахерский зал"
        )
        record_result(
            self.results_path,
            key,
            "callback_later",
            now=NOW,
            client_key=CLIENT_A,
            client_name="Клиент 1",
            staff_name="Анна",
            window_start=f"{NOW + timedelta(days=1)}",
            category="Парикмахерский зал",
            reminder_at=NOW + timedelta(hours=1),
        )

        app = self.run_app(now=NOW + timedelta(days=2))

        self.assertEqual(list(app.exception), [])
        frames = [frame.value.to_dict("records") for frame in app.dataframe]
        rows = [
            row for rows in frames for row in rows
            if row.get("Телефон (ключ)") == CLIENT_A
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Состояние"], "срок прошёл")
        # Просроченное напоминание не удалено.
        from dashboard.call_results import load_results

        self.assertEqual(len(load_results(self.results_path)), 1)

    def test_notice_survives_rerun_and_filter_change(self) -> None:
        app = self.click(self.run_app(), "Отметить как обработано")
        self.assertIn(
            "отмечено как обработанное", " ".join(i.value for i in app.success)
        )

        # Перерисовка без действий.
        app.run(timeout=90)
        self.assertIn(
            "отмечено как обработанное", " ".join(i.value for i in app.success)
        )

        # Смена фильтра после снятия отметки: подтверждение остаётся на экране.
        app = self.click(app, "Снять")
        app.selectbox(key=FILTER_CATEGORY_KEY).set_value("Парикмахерский зал").run(
            timeout=90
        )
        self.assertEqual(list(app.exception), [])
        self.assertIn("Клиент 1", " ".join(item.value for item in app.markdown))

    def test_notice_can_be_hidden_by_user(self) -> None:
        app = self.click(self.run_app(), "Отметить как обработано")

        app = self.click(app, "Скрыть уведомление")

        self.assertEqual(list(app.exception), [])
        self.assertEqual([item.value for item in app.success], [])
        self.assertNotIn("Отменить действие", [item.label for item in app.button])
        # Сама отметка не снимается закрытием уведомления.
        from dashboard.invite_marks import load_marks

        self.assertEqual(len(load_marks(self.marks_path)), 1)

    def test_notice_of_other_branch_is_not_shown(self) -> None:
        from dashboard.invite_marks import mark_key, mark_processed

        other = mark_key(
            "11",
            f"{NOW + timedelta(days=1)}",
            CLIENT_A,
            "Парикмахерский зал",
            company_id="99999",
        )
        mark_processed(self.marks_path, [other], now=NOW)
        # Уведомление записано для другого филиала.
        import dashboard.who_to_invite_ui as ui

        ui._set_notice(
            company_id="99999",
            action="mark",
            text="чужой филиал: отмечено как обработанное",
            invite_key=other,
            undo_kind="mark",
        )

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        self.assertEqual([item.value for item in app.success], [])
        self.assertNotIn("чужой филиал", self.text(app))

    def test_notice_is_replaced_by_next_result(self) -> None:
        app = self.click(self.run_app(), "Отметить как обработано")
        self.assertIn(
            "отмечено как обработанное", " ".join(i.value for i in app.success)
        )

        # Пауза убрала карточку: снимаем отметку и ставим результат.
        app = self.click(app, "Снять")
        app = self.click(app, "Записал")

        self.assertEqual(list(app.exception), [])
        success = " ".join(i.value for i in app.success)
        self.assertIn("отмечено: «Записал»", success)
        self.assertNotIn("отмечено как обработанное", success)

    def test_result_notice_names_local_action_without_yclients_claim(self) -> None:
        app = self.click(self.run_app(), "Перенёс")

        success = " ".join(i.value for i in app.success)
        self.assertIn("отмечено: «Перенёс»", success)
        self.assertIn("локальная отметка администратора", success)
        # Записи YCLIENTS не создаются и не меняются.
        self.assertNotIn("создана запись", success)
        self.assertNotIn("записан в YCLIENTS", success)

    def test_notice_offers_undo_for_this_exact_mark(self) -> None:
        app = self.click(self.run_app(), "Отметить как обработано")
        from dashboard.invite_marks import load_marks

        self.assertEqual(len(load_marks(self.marks_path)), 1)

        app = self.click(app, "Отменить действие")

        self.assertEqual(list(app.exception), [])
        self.assertIn(
            "отметка «обработано» снята", " ".join(i.value for i in app.success)
        )
        self.assertEqual(load_marks(self.marks_path), {})
        # После отмены в уведомлении нет повторной отмены того же действия.
        self.assertNotIn("Отменить действие", [item.label for item in app.button])

    def test_error_on_save_keeps_card_and_shows_error(self) -> None:
        import dashboard.who_to_invite_ui as ui
        from dashboard.invite_marks import InviteMarksError

        def boom(*args: Any, **kwargs: Any) -> dict:
            raise InviteMarksError("нет доступа к файлу отметок")

        original = ui.mark_processed
        ui.mark_processed = boom
        try:
            app = self.click(self.run_app(), "Отметить как обработано")

            self.assertEqual(list(app.exception), [])
            errors = " ".join(item.value for item in app.error)
            self.assertIn("Не удалось отметить приглашение", errors)
            self.assertIn("нет доступа к файлу отметок", errors)
            # Успех не показан, карточка осталась, отметка не записалась.
            self.assertEqual([item.value for item in app.success], [])
            self.assertIn(CLIENT_A, " ".join(i.value for i in app.markdown))
            from dashboard.invite_marks import load_marks

            self.assertEqual(load_marks(self.marks_path), {})
        finally:
            ui.mark_processed = original

    def test_local_buttons_save_through_on_click(self) -> None:
        # Сохранение обязано жить в колбэке кнопки: Streamlit выполняет его
        # ДО тела скрипта, поэтому отметка не теряется, если перерисовка
        # подбора (секунды) прервалась обновлением страницы.
        import ast
        from pathlib import Path as PathType

        import dashboard.who_to_invite_ui as ui

        tree = ast.parse(PathType(ui.__file__).read_text(encoding="utf-8"))
        on_click_buttons: dict[str, str] = {}
        on_click_callbacks: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            if name != "button":
                continue
            label = ""
            for keyword in node.keywords:
                if keyword.arg == "on_click":
                    pass
            if node.args and isinstance(node.args[0], ast.Constant):
                label = str(node.args[0].value)
            callback = next(
                (k.value for k in node.keywords if k.arg == "on_click"), None
            )
            if callback is None:
                continue
            on_click_callbacks.add(getattr(callback, "id", ""))
            if label:
                on_click_buttons[label] = getattr(callback, "id", "")

        expected = {
            "Отметить как обработано": "_cb_mark",
            "Отменить отметку «обработано»": "_cb_unmark",
            "Сохранить напоминание": "_cb_save_callback",
            "Отменить действие": "_cb_undo_notice",
            "Скрыть уведомление": "_cb_hide_notice",
            "Отменить": "_cb_clear_result",
            "Отменить отметку звонка": "_cb_clear_result",
        }
        for label, callback_name in expected.items():
            self.assertIn(
                label,
                on_click_buttons,
                f"кнопка «{label}» должна сохранять через on_click",
            )
            self.assertEqual(on_click_buttons[label], callback_name)
        # Кнопки результата звонка строятся в цикле: подпись — переменная.
        self.assertIn("_cb_record_result", on_click_callbacks)

    def test_no_local_save_left_in_script_body(self) -> None:
        # В теле скрипта не должно остаться записи отметок: только колбэки.
        from pathlib import Path as PathType

        import dashboard.who_to_invite_ui as ui

        source = PathType(ui.__file__).read_text(encoding="utf-8")
        callbacks_start = source.index("def _cb_mark(")
        callbacks_end = source.index("RESULT_NOTICE_TEXTS = {")
        body = source[callbacks_end:]
        for call in ("mark_processed(", "record_result(", "unmark_processed("):
            self.assertNotIn(
                call,
                body,
                f"{call}) не должен вызываться в теле отрисовки",
            )

    def test_notice_is_rendered_before_heavy_computation(self) -> None:
        # Подтверждение выводится раньше подбора: администратор видит результат
        # нажатия, не дожидаясь расчёта на секунды.
        import dashboard.who_to_invite_ui as ui
        from pathlib import Path as PathType

        source = PathType(ui.__file__).read_text(encoding="utf-8")
        body = source[source.index("def render_who_to_invite("):]
        # Подбор идёт через кэширующий вызов, но всё равно после подтверждения.
        compute_marker = "_cached_view("
        self.assertIn(compute_marker, body)
        self.assertLess(
            body.index("render_notice("),
            body.index(compute_marker),
            "подтверждение должно выводиться до расчёта подбора",
        )

    def test_duplicate_windows_do_not_break_render(self) -> None:
        # Пересекающиеся свободные интервалы одной смены дают два одинаковых
        # окна. Раньше это давало StreamlitDuplicateElementKey и страница не
        # прогружалась; теперь повторное окно пропускается.
        import ui_dedup_fixture

        app = self.run_app(load_check=ui_dedup_fixture.load_check)

        self.assertEqual(list(app.exception), [])
        labels = [item.label for item in app.button]
        self.assertIn("Отметить как обработано", labels)
        keys = [
            item.key for item in app.button
            if (item.label or "") == "Отметить как обработано"
        ]
        self.assertEqual(len(keys), len(set(keys)))

    def test_mark_works_when_windows_duplicate(self) -> None:
        import ui_dedup_fixture

        app = self.run_app(load_check=ui_dedup_fixture.load_check)
        app = self.click(app, "Отметить как обработано")

        self.assertEqual(list(app.exception), [])
        self.assertIn(
            "отмечено как обработанное", " ".join(i.value for i in app.success)
        )
        from dashboard.invite_marks import load_marks

        self.assertEqual(len(load_marks(self.marks_path)), 1)

    def test_admin_block_has_no_duplicate_result_buttons(self) -> None:
        app = self.run_app()

        labels = [item.label for item in app.button]
        self.assertEqual(labels.count("Отказ"), 1)
        self.assertEqual(labels.count("Перезвонить позже"), 1)
        for expected in ("Отправить в WhatsApp", "Отправить в Telegram", "Позвонить"):
            self.assertIn(expected, labels)

    def test_whatsapp_button_stays_a_draft(self) -> None:
        app = self.click(self.run_app(), "Отправить в WhatsApp")

        captions = " ".join(item.value for item in app.caption)
        self.assertIn("Подготовлено действие", captions)
        self.assertIn("Отправка не выполняется", captions)
        self.assertFalse(self.results_path.exists())
        self.assertFalse(self.marks_path.exists())


class CallScriptButtonTests(unittest.TestCase):
    """Кнопка «Сценарий звонка» раскрывает текст только на экране."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"
        self.marks_path = Path(self._temporary_directory.name) / "marks.json"
        self.results_path = (
            Path(self._temporary_directory.name) / "call_results.json"
        )
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([monthly(1, CLIENT_A)]),
        )
        self.store = VisitHistoryStore(self.path)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def run_app(self) -> AppTest:
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": load_check_with(
                    (free_window("11", "Анна", date(2026, 11, 11), 10, 120),)
                ),
                "now": NOW,
                "store": self.store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                "results_path": self.results_path,
                "timing_catalog": test_timing_catalog(),
                "categories": test_categories(),
                "statuses": test_statuses(),
            }
        )
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)
        return app

    def test_script_button_shows_and_hides_text(self) -> None:
        app = self.run_app()
        before_version = VisitHistoryStore(self.path).data_version()
        self.assertEqual(list(app.exception), [])

        buttons = [
            item for item in app.button if (item.label or "") == "Сценарий звонка"
        ]
        self.assertTrue(buttons, "Кнопка «Сценарий звонка» не найдена")
        buttons[0].click()
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        info = " ".join(item.value for item in app.info)
        self.assertIn("Контакт: звонок.", info)
        self.assertIn(CLIENT_A, " ".join(item.value for item in app.markdown))
        self.assertNotIn("скидк", info.casefold())
        # Сценарий — только текст: записи и история YCLIENTS не менялись.
        self.assertEqual(
            VisitHistoryStore(self.path).data_version(), before_version
        )

        hide = [
            item
            for item in app.button
            if (item.label or "") == "Скрыть сценарий звонка"
        ]
        self.assertTrue(hide, "Кнопка скрытия сценария не найдена")
        hide[0].click()
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        info = " ".join(item.value for item in app.info)
        self.assertNotIn("Контакт: звонок.", info)


    def test_script_state_survives_rerun(self) -> None:
        app = self.run_app()

        [b for b in app.button if (b.label or "") == "Сценарий звонка"][0].click()
        app.run(timeout=90)
        # Любой посторонний rerun (фильтр, селект) не сбрасывает раскрытие.
        app.run(timeout=90)

        info = " ".join(item.value for item in app.info)
        self.assertIn("Контакт: звонок.", info)
        self.assertIn(
            "Скрыть сценарий звонка", [item.label for item in app.button]
        )

        [b for b in app.button if (b.label or "") == "Скрыть сценарий звонка"][
            0
        ].click()
        app.run(timeout=90)
        app.run(timeout=90)

        info = " ".join(item.value for item in app.info)
        self.assertNotIn("Контакт: звонок.", info)
        self.assertIn("Сценарий звонка", [item.label for item in app.button])


class PanelToggleTests(unittest.TestCase):
    """Переключатель панелей: состояние в session_state, без лишнего rerun."""

    def make_st(self, *, state: dict | None = None, click: bool = True):
        import dashboard.who_to_invite_ui as ui

        class FakeState(dict):
            pass

        class FakeStreamlit:
            def __init__(self) -> None:
                self.session_state = FakeState(state or {})
                self.labels: list[str] = []
                self.click = click

            def button(self, label: str, key: str | None = None, **kwargs):
                self.labels.append(label)
                if self.click:
                    callback = kwargs.get("on_click")
                    if callback is not None:
                        callback()
                return self.click

            def rerun(self):  # pragma: no cover - не должен вызываться
                raise AssertionError("st.rerun не должен вызываться")

        return ui, FakeStreamlit()

    def test_toggle_opens_panel_in_same_run(self) -> None:
        from unittest import mock

        ui, fake = self.make_st()

        with mock.patch.object(ui, "st", fake):
            shown = ui._toggle_panel(
                "panel",
                open_label="Открыть",
                close_label="Скрыть",
            )

        self.assertTrue(shown)
        self.assertEqual(fake.labels, ["Открыть"])
        self.assertIs(fake.session_state["panel"], True)

    def test_toggle_closes_on_second_click(self) -> None:
        from unittest import mock

        ui, fake = self.make_st(state={"panel": True})

        with mock.patch.object(ui, "st", fake):
            shown = ui._toggle_panel(
                "panel",
                open_label="Открыть",
                close_label="Скрыть",
            )

        self.assertFalse(shown)
        self.assertEqual(fake.labels, ["Скрыть"])
        self.assertIs(fake.session_state["panel"], False)

    def test_toggle_without_click_keeps_state(self) -> None:
        from unittest import mock

        ui, fake = self.make_st(state={"panel": True}, click=False)

        with mock.patch.object(ui, "st", fake):
            shown = ui._toggle_panel(
                "panel",
                open_label="Открыть",
                close_label="Скрыть",
            )

        self.assertTrue(shown)
        self.assertEqual(fake.labels, ["Скрыть"])
        self.assertIs(fake.session_state["panel"], True)


class OfferDraftScreenTests(unittest.TestCase):
    """Экран: рекомендация скидки и черновик видны, ничего не отправляется."""

    def setUp(self) -> None:
        import json

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"
        self.marks_path = Path(self._temporary_directory.name) / "marks.json"
        self.results_path = (
            Path(self._temporary_directory.name) / "call_results.json"
        )
        self.rules_path = (
            Path(self._temporary_directory.name) / "discount_rules.json"
        )
        self.rules_path.write_text(
            json.dumps(
                {
                    "hot": 0,
                    "warm_today": 10,
                    "warm_later": 0,
                    "warm_today_max_load_percent": 70,
                    "cold": {
                        "overload_percent": 70,
                        "overload_discount": 0,
                        "mid_min_percent": 30,
                        "mid_discount": 15,
                        "low_discount": 20,
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([monthly(1, CLIENT_A)]),
        )
        self.store = VisitHistoryStore(self.path)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def run_app(self) -> AppTest:
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": load_check_with(
                    (free_window("11", "Анна", date(2026, 11, 11), 10, 120),)
                ),
                "now": NOW,
                "store": self.store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                "results_path": self.results_path,
                "rules_path": self.rules_path,
                "timing_catalog": test_timing_catalog(),
                "categories": test_categories(),
                "statuses": test_statuses(),
            }
        )
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)
        return app

    def test_discount_recommendation_and_draft_are_shown(self) -> None:
        app = self.run_app()
        before_version = VisitHistoryStore(self.path).data_version()
        self.assertEqual(list(app.exception), [])

        captions = " ".join(item.value for item in app.caption)
        self.assertIn("Рекомендуемая скидка", captions)
        self.assertIn("Канал связи", [item.label for item in app.selectbox])

        buttons = [
            item
            for item in app.button
            if (item.label or "") == "Черновик предложения"
        ]
        self.assertTrue(buttons, "Кнопка черновика не найдена")
        buttons[0].click()
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        areas = [item.value for item in app.text_area]
        drafts = [text for text in areas if text.startswith("Черновик, не отправлено")]
        self.assertEqual(len(drafts), 1)
        self.assertIn("стрижк", drafts[0].casefold())
        # Ничего не отправлено и записи YCLIENTS не менялись.
        self.assertEqual(
            VisitHistoryStore(self.path).data_version(), before_version
        )
        self.assertFalse(self.results_path.exists())

    def test_draft_and_admin_message_contain_link_and_address(self) -> None:
        from dashboard.branch_config import load_branch_config

        app = self.run_app()

        [b for b in app.button if (b.label or "") == "Черновик предложения"][
            0
        ].click()
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        branch = load_branch_config(COMPANY)
        texts = [item.value for item in app.text_area]
        drafts = [t for t in texts if t.startswith("Черновик, не отправлено")]
        messages = [t for t in texts if "Подойдёт?" in t]
        self.assertEqual(len(drafts), 1)
        self.assertTrue(messages)
        for text in (drafts[0], messages[0]):
            lines = text.splitlines()
            self.assertIn(branch.online_booking_line, lines)
            self.assertIn(branch.address_line, lines)
            # Ссылка обычным URL: Markdown-разметки нет.
            self.assertNotIn("](", text)

    def test_draft_state_survives_rerun_and_hides(self) -> None:
        app = self.run_app()

        [b for b in app.button if (b.label or "") == "Черновик предложения"][
            0
        ].click()
        app.run(timeout=90)
        # Посторонний rerun не сбрасывает раскрытый черновик.
        app.run(timeout=90)

        areas = [item.value for item in app.text_area]
        drafts = [
            text for text in areas if text.startswith("Черновик, не отправлено")
        ]
        self.assertEqual(len(drafts), 1)
        self.assertIn("Скрыть черновик", [item.label for item in app.button])

        [b for b in app.button if (b.label or "") == "Скрыть черновик"][
            0
        ].click()
        app.run(timeout=90)
        app.run(timeout=90)

        self.assertEqual(
            [
                text
                for text in (item.value for item in app.text_area)
                if text.startswith("Черновик, не отправлено")
            ],
            [],
        )
        self.assertIn("Черновик предложения", [item.label for item in app.button])


class AdminTaskScreenTests(unittest.TestCase):
    """Экран: блок «Задача администратору» и кнопки-заготовки без отправки."""

    def setUp(self) -> None:
        import json

        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"
        self.marks_path = Path(self._temporary_directory.name) / "marks.json"
        self.results_path = (
            Path(self._temporary_directory.name) / "call_results.json"
        )
        self.rules_path = (
            Path(self._temporary_directory.name) / "discount_rules.json"
        )
        self.rules_path.write_text(
            json.dumps(
                {
                    "hot": 0,
                    "warm_today": 10,
                    "warm_later": 0,
                    "warm_today_max_load_percent": 70,
                    "cold": {
                        "overload_percent": 70,
                        "overload_discount": 0,
                        "mid_min_percent": 30,
                        "mid_discount": 15,
                        "low_discount": 20,
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([monthly(1, CLIENT_A)]),
        )
        self.store = VisitHistoryStore(self.path)
        self.load_check = load_check_with(
            (free_window("11", "Анна", date(2026, 11, 11), 10, 120),)
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def run_app(self) -> AppTest:
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": self.load_check,
                "now": NOW,
                "store": self.store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                "results_path": self.results_path,
                "rules_path": self.rules_path,
                "timing_catalog": test_timing_catalog(),
                "categories": test_categories(),
                "statuses": test_statuses(),
            }
        )
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)
        return app

    def test_message_has_no_forbidden_phrase(self) -> None:
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
            # Готовый текст показывается буквальным текстом, а не полем ввода.
        messages = [
            value
                for value in (item.value for item in app.text)
            if "Подойдёт?" in value
        ]
        self.assertTrue(messages)
        lowered = messages[0].casefold()
        for phrase in (
            "порадуем вашу причёску",
            "самое время вернуться к уходу",
            "успевайте записаться",
            "срочная запись",
            "последний шанс",
        ):
            self.assertNotIn(phrase, lowered)
        # Текст в блоке — короткий зачин по направлению, а не общая фраза.
        self.assertIn("стрижк", lowered)

    def test_admin_task_block_is_shown(self) -> None:
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        text = " ".join(item.value for item in app.markdown)
        self.assertIn("Задача администратору", text)
        captions = " ".join(item.value for item in app.caption)
        for label in (
            "Клиент:",
            "Стадия:",
            "Услуга:",
            "Мастер:",
            "Варианты окон:",
            "Рекомендуемая скидка:",
            "Причина предложения:",
        ):
            self.assertIn(label, captions)
        areas = [item.value for item in app.text]
        messages = [value for value in areas if "Подойдёт?" in value]
        self.assertEqual(len(messages), 1)
        self.assertIn(CLIENT_A, " ".join(item.value for item in app.markdown))

    def test_warm_client_tomorrow_window_has_no_discount(self) -> None:
        # Клиент A «тёплый», окно 11.11 при «сегодня» 10.11 — скидки нет.
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        captions = [item.value for item in app.caption]
        self.assertIn("Рекомендуемая скидка: без скидки", captions)
        messages = [
            value
                    for value in (item.value for item in app.text)
            if "Подойдёт?" in value
        ]
        self.assertTrue(messages)
        self.assertNotIn("скидк", messages[0].casefold())
        self.assertNotIn("%", messages[0])

    def test_warm_client_today_window_has_ten_percent(self) -> None:
        # Окно ровно на «сегодня» 10.11, у Анны занято 50% — скидка 10%.
        self.load_check = load_check_with(
            (free_window("11", "Анна", date(2026, 11, 10), 14, 300),)
        )

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        captions = [item.value for item in app.caption]
        self.assertIn("Рекомендуемая скидка: 10%", captions)
        messages = [
            value
                    for value in (item.value for item in app.text)
            if "Подойдёт?" in value
        ]
        self.assertTrue(messages)
        self.assertIn("Для вас действует скидка 10% на визит сегодня.", messages[0].replace("\n", ""))
        self.assertEqual(messages[0].count("%"), 1)

    def test_action_buttons_are_present(self) -> None:
        app = self.run_app()

        labels = {item.label for item in app.button}
        for expected in (
            "Отправить в WhatsApp",
            "Отправить в Telegram",
            "Позвонить",
            "Отказ",
            "Перезвонить позже",
        ):
            self.assertIn(expected, labels)

    def test_action_buttons_do_not_send(self) -> None:
        app = self.run_app()
        before_version = VisitHistoryStore(self.path).data_version()

        buttons = [
            item
            for item in app.button
            if (item.label or "") == "Отправить в WhatsApp"
        ]
        self.assertTrue(buttons, "Кнопка «Отправить в WhatsApp» не найдена")
        buttons[0].click()
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        # Действие только отмечено на экране, отправки и записей нет.
        captions = " ".join(item.value for item in app.caption)
        self.assertIn("Подготовлено действие", captions)
        self.assertIn("Отправка не выполняется", captions)
        self.assertEqual(
            VisitHistoryStore(self.path).data_version(), before_version
        )
        self.assertFalse(self.results_path.exists())

    def test_opener_follows_real_service_direction(self) -> None:
        # Клиент ходил на стрижку, но окно — по бровям: зачин про брови
        # одинаковый в сценарии, черновике и задаче администратору.
        from dashboard.service_timings import ServiceTiming

        brows_id = "25207999"
        brows_title = "Коррекция и окрашивание бровей краской"
        timing_catalog = test_timing_catalog()
        timing_catalog.timings[(COMPANY, "11", brows_id)] = ServiceTiming(
            company_id=COMPANY,
            staff_id="11",
            service_id=brows_id,
            duration_minutes=45.0,
            source="test",
            updated_at=NOW,
        )
        categories = {brows_id: "Уход за бровями и ресницами"}
        sync_all_visit_history_paged(
            self.path,
            [{"id": int(COMPANY), "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter(
                [
                    monthly(
                        1,
                        CLIENT_A,
                        service_id=brows_id,
                        service_title=brows_title,
                    )
                ]
            ),
        )
        self.store = VisitHistoryStore(self.path)
        _SCREEN_ARGS.clear()
        _SCREEN_ARGS.update(
            {
                "load_check": self.load_check,
                "now": NOW,
                "store": self.store,
                "company_id": COMPANY,
                "timezone_name": "Europe/Moscow",
                "marks_path": self.marks_path,
                "results_path": self.results_path,
                "rules_path": self.rules_path,
                "timing_catalog": timing_catalog,
                "categories": categories,
                "statuses": test_statuses(),
            }
        )
        app = AppTest.from_string(APP_SCRIPT)
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        for label in ("Сценарий звонка", "Черновик предложения"):
            [b for b in app.button if (b.label or "") == label][0].click()
            app.run(timeout=90)
        self.assertEqual(list(app.exception), [])

        texts = [item.value for item in app.info]
        texts += [item.value for item in app.text_area]
        brows = [text for text in texts if "бров" in text.casefold()]
        self.assertTrue(brows, f"Нет текста про брови: {texts}")
        for text in brows:
            self.assertNotIn("волос", text.casefold())
            self.assertNotIn("цвет волос", text.casefold())


    def test_one_exact_percent_in_card_draft_and_task(self) -> None:
        # Клиент «тёплый», окно ровно на сегодня, у Анны занято 50%.
        self.load_check = load_check_with(
            (free_window("11", "Анна", date(2026, 11, 10), 14, 300),)
        )

        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        captions = [item.value for item in app.caption]
        recommended = [
            text for text in captions if text.startswith("Рекомендуемая скидка")
        ]
        self.assertTrue(recommended, "Строка «Рекомендуемая скидка» не найдена")

        messages = [
            value
                    for value in (item.value for item in app.text)
            if "Подойдёт?" in value
        ]
        self.assertTrue(messages)

        everything = " ".join(captions) + " " + " ".join(messages)
        self.assertNotIn("20–25", everything)
        self.assertNotIn("20-25", everything)

        # Карточка окна и задача администратору дают один и тот же процент.
        self.assertTrue(
            any(
                text.startswith(
                    "Рекомендуемая скидка (только для администратора): 10%"
                )
                for text in captions
            )
        )
        self.assertIn("Рекомендуемая скидка: 10%", captions)
        self.assertIn("Для вас действует скидка 10%", messages[0])
        self.assertEqual(messages[0].count("%"), 1)

        # Черновик показывает тот же процент и одно упоминание скидки.
        [b for b in app.button if (b.label or "") == "Черновик предложения"][
            0
        ].click()
        app.run(timeout=90)
        self.assertEqual(list(app.exception), [])
        drafts = [
            value
            for value in (item.value for item in app.text_area)
            if value.startswith("Черновик, не отправлено")
        ]
        self.assertEqual(len(drafts), 1)
        self.assertIn("Для вас действует скидка 10%", drafts[0])
        self.assertEqual(drafts[0].count("%"), 1)


if __name__ == "__main__":
    unittest.main()



@requires_streamlit
class AdminStatusWidgetTests(WhoToInviteScreenTests):
    """Поля обработки карточки: «Связались», доставка, «Не беспокоить», отчёт."""

    def setUp(self) -> None:
        super().setUp()
        self.status_path = (
            Path(self._temporary_directory.name) / "admin_task_status.json"
        )
        self.report_path = (
            Path(self._temporary_directory.name) / "admin_task_reports.json"
        )

    def run_app(
        self, load_check: LoadCheck | None = None, **overrides: Any
    ) -> AppTest:
        overrides.setdefault("status_path", self.status_path)
        overrides.setdefault("report_path", self.report_path)
        return super().run_app(load_check, **overrides)

    def stored_status(self) -> dict:
        from dashboard.admin_task_status import load_status

        return load_status(self.status_path)

    @staticmethod
    def _selectbox(app: AppTest, label: str):
        items = [item for item in app.selectbox if (item.label or "") == label]
        assert items, f"Список «{label}» не найден"
        return items[0]

    @staticmethod
    def _checkbox(app: AppTest, label: str):
        items = [item for item in app.checkbox if (item.label or "") == label]
        assert items, f"Чекбокс «{label}» не найден"
        return items[0]

    def _labels(self, app: AppTest) -> list[str]:
        return [item.label or "" for item in app.selectbox]

    def test_widgets_and_phone_are_shown(self) -> None:
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        captions = " ".join(item.value for item in app.caption)
        self.assertIn("Телефон: 79160000001", captions)
        self.assertIn("Связались", self._labels(app))
        self._checkbox(app, "Не беспокоить")
        # Статус доставки без мессенджера не показывается.
        self.assertNotIn("Статус доставки", self._labels(app))

    def test_contact_is_saved_locally_and_pauses_client(self) -> None:
        """«Связались» пишется в JSON и сразу закрывает пару на 21 день."""
        from dashboard.contact_store import exclusions

        app = self.run_app()

        self._selectbox(app, "Связались").select("Отправил WhatsApp")
        app.run(timeout=90)
        self.assertEqual(list(app.exception), [])
        stored = self.stored_status()
        self.assertEqual(len(stored), 1)
        self.assertEqual(
            list(stored.values())[0].contact_status, "whatsapp"
        )

        rules = exclusions(COMPANY, NOW.date(), path=self.contact_log_path)
        self.assertTrue(rules.excluded(CLIENT_A))
        self.assertIn("пауза 21 дн.", rules.reason(CLIENT_A))

    def test_call_keeps_no_delivery(self) -> None:
        app = self.run_app()

        self._selectbox(app, "Связались").select("Позвонил")
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        self.assertNotIn("Статус доставки", self._labels(app))
        item = list(self.stored_status().values())[0]
        self.assertEqual(item.contact_status, "call")
        self.assertIsNone(item.delivery_status)

    def test_do_not_disturb_is_saved(self) -> None:
        app = self.run_app()

        self._checkbox(app, "Не беспокоить").check()
        app.run(timeout=90)

        self.assertEqual(list(app.exception), [])
        item = list(self.stored_status().values())[0]
        self.assertTrue(item.do_not_disturb)

    def _click(self, app: AppTest, label: str) -> AppTest:
        buttons = [item for item in app.button if (item.label or "") == label]
        self.assertTrue(buttons, f"Кнопка «{label}» не найдена")
        buttons[0].click()
        app.run(timeout=90)
        return app

    def test_evening_report_button_saves_archive(self) -> None:
        from dashboard.admin_task_report import load_reports

        app = self.run_app()
        app = self._click(app, "Собрать вечерний отчёт")

        self.assertEqual(list(app.exception), [])
        reports = load_reports(self.report_path)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].company_id, COMPANY)
        self.assertEqual(reports[0].report_date, NOW.date())
        self.assertEqual(reports[0].processed, 0)

    def test_evening_report_counts_changed_rows(self) -> None:
        from dashboard.admin_task_report import load_reports

        app = self.run_app()
        self._selectbox(app, "Связались").select("Позвонил")
        app.run(timeout=90)
        app = self._click(app, "Собрать вечерний отчёт")

        self.assertEqual(list(app.exception), [])
        reports = load_reports(self.report_path)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].processed, 1)
        self.assertEqual(reports[0].contact_counts["call"], 1)

    @staticmethod
    def _xlsx_bytes(rows: list[dict]) -> bytes:
        from io import BytesIO

        from openpyxl import Workbook

        from dashboard.daily_report import call_sheet_header
        from dashboard.daily_report_xlsx import CALL_SHEET

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = CALL_SHEET
        header = list(call_sheet_header())
        sheet.append(header)
        for row in rows:
            values = {
                "Клиент": "Клиент 1",
                "Телефон": CLIENT_A,
                "Мастер": "Анна",
                "Категория": "Парикмахерский зал",
                "release_id": "DR-78021-20261110-01",
                "task_id": "daily-report-78021-20261110",
                "mark_key": row["key"],
                "company_id": COMPANY,
                **row.get("admin", {}),
            }
            sheet.append([values.get(name, "") for name in header])
        buffer = BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def test_import_block_is_shown(self) -> None:
        app = self.run_app()

        self.assertEqual(list(app.exception), [])
        labels = [item.label or "" for item in app.file_uploader]
        self.assertIn("Отчёт администратора (XLSX)", labels)
        self.assertIn(
            "Загрузить ответы из отчёта",
            [item.label for item in app.button],
        )

    def test_import_uploads_marks_into_status(self) -> None:
        from dashboard.invite_marks import mark_key

        key = mark_key(
            "11",
            "2026-11-11T10:00:00+03:00",
            CLIENT_A,
            "Парикмахерский зал",
            company_id=COMPANY,
        )
        payload = self._xlsx_bytes(
            [
                {
                    "key": key,
                    "admin": {
                        "Как связались": "WhatsApp",
                        "Следующее действие": "Не беспокоить",
                    },
                }
            ]
        )
        app = self.run_app()
        app.file_uploader[0].set_value(
            (
                "report.xlsx",
                payload,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        )
        app.run(timeout=90)
        app = self._click(app, "Загрузить ответы из отчёта")

        self.assertEqual(list(app.exception), [])
        stored = self.stored_status()
        self.assertEqual(len(stored), 1)
        item = stored[key]
        self.assertEqual(item.contact_status, "whatsapp")
        self.assertTrue(item.do_not_disturb)
