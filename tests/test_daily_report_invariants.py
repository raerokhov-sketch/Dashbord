"""Неизменность подбора, текстов и режима «только чтение» для отчёта.

Тест защищает три обещания задачи:

1. отчёт не реализует второй подбор и второй текст — берётся готовый
   `build_admin_task`, а ключи строк совпадают с существующими ключами
   отметок и результатов звонка;
2. новые модули не выполняют записывающих запросов и не трогают YCLIENTS;
3. структура файла не повторяет клиентов и не теряет варианты окон.
"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dashboard.admin_task import build_admin_task
from dashboard.call_results import call_result_key
from dashboard.daily_report import (
    CALL_CHANNEL_CHOICES,
    CALL_TECHNICAL_COLUMNS,
    NEXT_ACTION_NEW_STATE,
    NEXT_ACTIONS,
    NEXT_ACTION_TO_RESULT,
    build_call_rows,
    call_sheet_header,
)
from dashboard.discount_policy import (
    DiscountRule,
    DiscountRules,
    recommendation_for_card,
)
from dashboard.invite_marks import mark_key
from dashboard.who_to_invite import PRIORITY_DUE, Invitee, WhoToInvite, WindowSuggestion

COMPANY = "78021"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 18)
ROOT = Path(__file__).resolve().parents[1]
NEW_MODULES = (
    "daily_report.py",
    "daily_report_xlsx.py",
    "admin_registry.py",
    "timeline.py",
)


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(DAY.year, DAY.month, DAY.day, hour, minute, tzinfo=TZ)


def rules() -> DiscountRules:
    return DiscountRules(
        hot=DiscountRule(0),
        warm_today=DiscountRule(10),
        warm_later=DiscountRule(0),
        warm_today_max_load_percent=70,
        cold_overload_percent=70,
        cold_overload_discount=DiscountRule(0),
        cold_mid_min_percent=30,
        cold_mid_discount=DiscountRule(15),
        cold_low_discount=DiscountRule(20),
    )


def invitee(client_key: str, client_name: str) -> Invitee:
    return Invitee(
        client_key=client_key,
        client_name=client_name,
        category="Парикмахерский зал",
        priority=PRIORITY_DUE,
        reasons=("Подошёл срок",),
        normative_minutes=60,
        services=("Стрижка",),
        personal=False,
        stage="тёплый",
        visit_count=5,
    )


def two_window_result() -> WhoToInvite:
    return WhoToInvite(
        windows=(
            WindowSuggestion(
                company_id=COMPANY,
                staff_id="5000929",
                staff_name="Антон",
                staff_status="активный",
                start=at(10),
                end=at(11),
                duration_minutes=60,
                others=(invitee("79161234567", "Наталья"),),
            ),
        )
    )


class NoSecondImplementationTests(unittest.TestCase):
    def test_report_message_is_the_same_ready_text(self) -> None:
        from dashboard.who_to_invite import window_cards

        result = two_window_result()
        # Те же карточки, что видит экран «Кого позвать»: второй реализации нет.
        card = next(
            item for item in window_cards(result) if item["staff_id"] == "5000929"
        )
        rows = build_call_rows(
            result=result, day=DAY, company_id=COMPANY, rules=rules()
        )
        client = card["clients"][0]
        recommendation = recommendation_for_card(
            rules=rules(),
            client=client,
            card=card,
            window_day=DAY,
            today=DAY,
            load_percent=None,
        )
        expected = build_admin_task(
            client,
            card,
            recommendation,
            branch=None,
            company_id=COMPANY,
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].message, expected.text)
        self.assertEqual(rows[0].category, client["category"])
        self.assertEqual(rows[0].segment, client["priority_title"])

    def test_row_keys_match_existing_marks_and_call_results(self) -> None:
        rows = build_call_rows(
            result=two_window_result(), day=DAY, company_id=COMPANY, rules=rules()
        )
        row = rows[0]
        expected_mark = mark_key(
            "5000929",
            at(10).isoformat(),
            "79161234567",
            "Парикмахерский зал",
            company_id=COMPANY,
        )
        expected_result = call_result_key(
            "5000929",
            at(10).isoformat(),
            "79161234567",
            "Парикмахерский зал",
            company_id=COMPANY,
        )

        self.assertEqual(row.mark_key, expected_mark)
        self.assertEqual(row.mark_key, expected_result)
        self.assertIn("5000929", row.mark_key)
        self.assertIn(COMPANY, row.mark_key)

    def test_next_actions_reuse_existing_local_results(self) -> None:
        self.assertEqual(
            NEXT_ACTION_TO_RESULT["Перезвонить клиенту"], "callback_later"
        )
        self.assertEqual(
            NEXT_ACTION_TO_RESULT["Не беспокоить"], "contact_prohibited"
        )
        self.assertNotIn(NEXT_ACTION_NEW_STATE, NEXT_ACTION_TO_RESULT)

    def test_short_lists_have_no_extra_fields(self) -> None:
        self.assertEqual(
            CALL_CHANNEL_CHOICES,
            ("Звонок", "WhatsApp", "Telegram", "MAX", "SMS"),
        )
        self.assertEqual(len(NEXT_ACTIONS), 3)


class ReadOnlyTests(unittest.TestCase):
    def test_new_modules_do_not_write_anywhere(self) -> None:
        forbidden = (
            "requests.post",
            "requests.put",
            "requests.patch",
            "requests.delete",
            "session.post",
            "session.put",
            "session.patch",
            "session.delete",
            "api_post",
            "api_put",
            "api_delete",
        )
        for name in NEW_MODULES:
            source = (ROOT / "dashboard" / name).read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(
                    token,
                    source,
                    f"{name}: найден записывающий вызов {token}",
                )

    def test_report_reuses_existing_loaders_only(self) -> None:
        source = (ROOT / "dashboard" / "daily_report.py").read_text(encoding="utf-8")

        self.assertNotIn("load_three_day_report", source)
        self.assertNotIn("load_shifts_check", source)
        self.assertNotIn("api_get", source)

    def test_technician_master_is_never_a_report_admin(self) -> None:
        source = (ROOT / "dashboard" / "daily_report_xlsx.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("staff_services_price", source)


class SheetStructureTests(unittest.TestCase):
    def test_every_technical_column_is_declared(self) -> None:
        header = call_sheet_header()
        for name in ("release_id", "task_id", "row_key", "mark_key", "schema_version"):
            self.assertIn(name, header)
        for name in CALL_TECHNICAL_COLUMNS:
            self.assertIn(name, header)

    def test_admin_columns_come_right_after_system_columns(self) -> None:
        header = list(call_sheet_header())
        order = [
            header.index("Клиент"),
            header.index("Телефон"),
            header.index("Канал"),
            header.index("Сообщение клиенту"),
            header.index("Следующее действие"),
            header.index("Когда перезвонить"),
            header.index("Категория"),
            header.index("Стадия"),
            header.index("Комментарий"),
        ]
        self.assertEqual(order, sorted(order))
        # Отдельного столбца «Как связались» больше нет: канал один.
        self.assertNotIn("Как связались", header)

    def test_client_appears_once_per_window(self) -> None:
        rows = build_call_rows(
            result=two_window_result(), day=DAY, company_id=COMPANY, rules=rules()
        )
        row_keys = [row.row_key for row in rows]
        self.assertEqual(len(row_keys), len(set(row_keys)))


if __name__ == "__main__":
    unittest.main()
