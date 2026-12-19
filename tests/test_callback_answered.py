"""Перезвон снимается записью клиента после даты перезвона.

Фильтр работает на чтении: правила в `contact_store` о YCLIENTS не знают.
Проверяются три состояния: запись есть → не в блоке, записи нет → в блоке,
запись отменена → перезвон возвращается.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from dashboard.contact_store import (
    CallbackDue,
    Exclusions,
    exclusions,
    record_event,
)
from dashboard.invite_queue import drop_answered_callbacks
from dashboard.visit_history import VisitHistoryStore
from dashboard.who_to_invite_ui import callbacks_due_rows

from contact_store_fixture import ensure_test_path

COMPANY = "78021"
CLIENT = "79859772762"
TODAY = date(2026, 12, 11)
CALLBACK = TODAY - timedelta(days=1)
CONTACTED = CALLBACK - timedelta(days=2)


class AnsweredCallbackTests(unittest.TestCase):
    """Временные базы: рабочая `contact_log.sqlite3` не трогается."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        root = Path(self._dir.name)
        self.db_path = ensure_test_path(root / "contact_log.sqlite3")
        self.history_path = root / "visit_history.sqlite3"
        self.history = VisitHistoryStore(self.history_path)
        self.history.initialize()
        record_event(
            company_id=COMPANY,
            client_key=CLIENT,
            kind="contacted",
            contacted_at=CONTACTED,
            channel="telegram",
            path=self.db_path,
        )
        record_event(
            company_id=COMPANY,
            client_key=CLIENT,
            kind="callback",
            contacted_at=CONTACTED,
            callback_date=CALLBACK,
            path=self.db_path,
        )

    def add_record(
        self,
        day: date,
        *,
        attendance: int = 2,
        record_id: str = "r1",
        client: str = CLIENT,
    ) -> None:
        """Запись в YCLIENTS: 2 — подтверждена, 1 — состоялась, -1 — отменена."""
        connection = sqlite3.connect(self.history_path)
        try:
            connection.execute(
                "INSERT INTO visit_history_records (company_id, record_id,"
                " client_key, staff_id, staff_name, starts_at, starts_date,"
                " attendance, status, services, is_technical, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    COMPANY,
                    record_id,
                    client,
                    "11",
                    "Анна",
                    f"{day.isoformat()}T10:00:00+03:00",
                    day.isoformat(),
                    attendance,
                    "Состоялся" if attendance == 1 else "Подтверждена",
                    "[]",
                    0,
                    "2026-12-01T00:00:00+00:00",
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def rules(self, *, today: date = TODAY):
        return exclusions(COMPANY, today, allow_today_ui=False, path=self.db_path)

    def filtered(self, rules=None, *, today: date = TODAY):
        return drop_answered_callbacks(
            rules if rules is not None else self.rules(today=today),
            self.history,
            company_id=COMPANY,
            today=today,
        )

    @staticmethod
    def synthetic(callback_date: date) -> Exclusions:
        """Правила «клиенту пора перезвонить» без записи в базу контактов."""
        return Exclusions(
            callbacks_due={
                CLIENT: CallbackDue(
                    client_key=CLIENT,
                    callback_date=callback_date,
                    channel="telegram",
                )
            }
        )

    def test_without_record_callback_stays_in_block(self) -> None:
        self.assertIn(CLIENT, self.rules().callbacks_due)
        self.assertIn(CLIENT, self.filtered().callbacks_due)

    def test_future_record_removes_callback_from_block(self) -> None:
        self.add_record(TODAY + timedelta(days=2))
        self.assertIn(CLIENT, self.rules().callbacks_due)
        self.assertNotIn(CLIENT, self.filtered().callbacks_due)

    def test_completed_visit_after_callback_removes_callback(self) -> None:
        self.add_record(TODAY, attendance=1)
        self.assertNotIn(CLIENT, self.filtered().callbacks_due)

    def test_cancelled_record_returns_callback(self) -> None:
        self.add_record(TODAY + timedelta(days=2), attendance=-1)
        self.assertIn(CLIENT, self.filtered().callbacks_due)

    def test_future_record_before_callback_date_also_closes_debt(self) -> None:
        """Запись 14.12 при перезвоне 15.12: звонить не нужно, клиента нет.

        Проверяется на 13.12: раньше запись закрывала долг только когда была
        позже `callback_date`, теперь — любая будущая запись.
        """
        today = date(2026, 12, 13)
        self.add_record(date(2026, 12, 14), record_id="r2")
        rules = self.synthetic(date(2026, 12, 15))
        self.assertIn(CLIENT, rules.callbacks_due)
        self.assertNotIn(CLIENT, self.filtered(rules, today=today).callbacks_due)

    def test_record_before_callback_and_in_past_does_not_close(self) -> None:
        # Визит 05.12 при перезвоне 10.12 и «сегодня» 11.12: он не будущий и
        # не позже даты перезвона — долг остаётся.
        self.add_record(CALLBACK - timedelta(days=5), attendance=1, record_id="r3")
        self.assertIn(CLIENT, self.filtered().callbacks_due)

    def test_original_rules_are_not_mutated(self) -> None:
        self.add_record(TODAY + timedelta(days=2))
        rules = self.rules()
        drop_answered_callbacks(
            rules, self.history, company_id=COMPANY, today=TODAY
        )
        self.assertIn(CLIENT, rules.callbacks_due)


class CallbackBlockRowsTests(unittest.TestCase):
    """Блок «Перезвонить сегодня»: формат телефона и ссылки каналов."""

    CLIENT = "79309796210"
    NOW = datetime(2026, 12, 11, 12, 0)

    def rules(self, channel: str = "telegram") -> Exclusions:
        return Exclusions(
            callbacks_due={
                self.CLIENT: CallbackDue(
                    client_key=self.CLIENT,
                    callback_date=date(2026, 12, 10),
                    channel=channel,
                )
            }
        )

    def test_phone_is_formatted_and_has_tel_link(self) -> None:
        rows = callbacks_due_rows(
            self.rules(), now=self.NOW, names={self.CLIENT: "Егор"}
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Клиент"], "Егор")
        self.assertEqual(
            rows[0]["Телефон"], "[+7 930 979-62-10](tel:+79309796210)"
        )
        # Маска в блок не возвращается.
        self.assertNotIn("****", rows[0]["Телефон"])

    def test_whatsapp_channel_is_clickable_link(self) -> None:
        rows = callbacks_due_rows(self.rules("whatsapp"), now=self.NOW, names={})
        self.assertEqual(
            rows[0]["Канал"], "[Отправил WhatsApp](https://wa.me/79309796210)"
        )

    def test_telegram_without_username_stays_text(self) -> None:
        rows = callbacks_due_rows(self.rules("telegram"), now=self.NOW, names={})
        self.assertEqual(rows[0]["Канал"], "Отправил Telegram")

    def test_call_channel_stays_text(self) -> None:
        rows = callbacks_due_rows(self.rules("call"), now=self.NOW, names={})
        self.assertEqual(rows[0]["Канал"], "Позвонил")

    def test_client_without_profile_is_not_lost(self) -> None:
        rows = callbacks_due_rows(self.rules(), now=self.NOW, names={})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Клиент"], "имя не указано")
        self.assertTrue(rows[0]["Телефон"].startswith("[+7 "))
