"""Правила `contact_events`: пауза 21 день, «Не беспокоить», перезвон."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from urllib.parse import quote

from dashboard.contact_store import (
    CallbackDue,
    ContactStoreError,
    channel_kind,
    channel_link,
    exclusions,
    import_report_rows,
    last_contact,
    mask_phone,
    phone_for_tel,
    record_event,
    record_events,
    sms_link,
    telegram_link,
    whatsapp_link,
)
from contact_store_fixture import (
    PRODUCTION_DATA,
    ensure_test_path,
    forbid_production_store,
)

COMPANY = "78021"
OTHER = "99817"
HAIR = "Парикмахерский зал"
NAILS = "Ногтевой сервис"


class ContactStoreCase(unittest.TestCase):
    """Временная база на каждый тест: настоящая `contact_log.sqlite3` не трогается."""

    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        # Путь обязателен и не может быть рабочим `dashboard/.data`; вызов
        # хранилища без пути падает (см. `tests/contact_store_fixture.py`).
        self.path = ensure_test_path(Path(self._dir.name) / "contact_log.sqlite3")
        self.enterContext(forbid_production_store())

    def contact(self, client: str, day: date, **overrides):
        params = dict(
            company_id=COMPANY,
            client_key=client,
            kind="contacted",
            contacted_at=day,
            channel="whatsapp",
            path=self.path,
        )
        params.update(overrides)
        return record_event(**params)

    def excluded(self, today: date, cooldown_days: int = 21):
        return exclusions(COMPANY, today, cooldown_days=cooldown_days, path=self.path)


class CooldownTests(ContactStoreCase):
    def test_contact_three_days_ago_other_category_and_master_is_hidden(self):
        """Правило по клиенту: другая категория и мастер не спасают от паузы."""
        self.contact("79859772762", date(2026, 12, 7), category=NAILS, staff_id="11")
        result = self.excluded(date(2026, 12, 10))
        self.assertTrue(result.excluded("79859772762"))
        self.assertEqual(result.blocked, {})
        self.assertIn("пауза 21 дн.", result.reason("79859772762"))

    def test_contact_22_days_ago_is_back_in_list(self):
        self.contact("79859772762", date(2026, 11, 18), category=NAILS, staff_id="11")
        result = self.excluded(date(2026, 12, 10))
        self.assertFalse(result.excluded("79859772762"))
        self.assertEqual(result.callbacks_due, {})

    def test_the_same_client_in_other_branch_is_not_blocked(self):
        self.contact("79859772762", date(2026, 12, 9))
        other = exclusions(OTHER, date(2026, 12, 10), path=self.path)
        self.assertFalse(other.excluded("79859772762"))

    def test_last_contact_returns_newest_contact(self):
        self.contact("79859772762", date(2026, 12, 1))
        self.contact("79859772762", date(2026, 12, 5), kind="booked", channel="звонок")
        found = last_contact(COMPANY, "79859772762", path=self.path)
        self.assertIsNotNone(found)
        self.assertEqual(found["kind"], "booked")
        self.assertEqual(found["contacted_at"], "2026-12-05")


class BlockTests(ContactStoreCase):
    def test_do_not_disturb_is_forever(self):
        """«Не беспокоить» — бессрочно: через годы клиент всё ещё скрыт."""
        self.contact("79859772762", date(2026, 12, 1))
        record_event(
            company_id=COMPANY,
            client_key="79859772762",
            kind="do_not_disturb",
            contacted_at=date(2026, 12, 2),
            path=self.path,
        )
        for today in (date(2026, 12, 3), date(2028, 1, 1), date(2035, 6, 1)):
            self.assertTrue(self.excluded(today).excluded("79859772762"), today)
        self.assertEqual(
            self.excluded(date(2030, 1, 1)).reason("79859772762"), "не беспокоить"
        )

    def test_contact_allowed_cancels_block(self):
        record_event(
            company_id=COMPANY,
            client_key="79859772762",
            kind="refused",
            contacted_at=date(2026, 12, 1),
            path=self.path,
        )
        record_event(
            company_id=COMPANY,
            client_key="79859772762",
            kind="contact_allowed",
            contacted_at=date(2026, 12, 5),
            path=self.path,
        )
        self.assertFalse(self.excluded(date(2026, 12, 10)).excluded("79859772762"))

    def test_refused_is_reported_with_own_reason(self):
        record_event(
            company_id=COMPANY,
            client_key="79859772762",
            kind="refused",
            contacted_at=date(2026, 12, 1),
            path=self.path,
        )
        result = self.excluded(date(2026, 12, 10))
        self.assertEqual(result.reason("79859772762"), "клиент отказался")


class CallbackTests(ContactStoreCase):
    def callback(self, client: str, contacted: date, due: date):
        return record_event(
            company_id=COMPANY,
            client_key=client,
            kind="callback",
            contacted_at=contacted,
            callback_date=due,
            comment="просил позвонить после обеда",
            path=self.path,
        )

    def test_callback_tomorrow_waits(self):
        self.callback("79859772762", date(2026, 12, 9), date(2026, 12, 11))
        result = self.excluded(date(2026, 12, 10))
        self.assertTrue(result.excluded("79859772762"))
        self.assertIn("ждём перезвона 11.12", result.reason("79859772762"))
        self.assertEqual(result.callbacks_due, {})

    def test_callback_today_returns_client_even_after_yesterday_contact(self):
        """Перезвон сильнее паузы: контакт вчера, но дата перезвона — сегодня."""
        self.contact("79859772762", date(2026, 12, 9))
        self.callback("79859772762", date(2026, 12, 9), date(2026, 12, 10))
        result = self.excluded(date(2026, 12, 10))
        self.assertFalse(result.excluded("79859772762"))
        due = result.callback("79859772762")
        self.assertIsNotNone(due)
        self.assertEqual(due.title(date(2026, 12, 10)), "Перезвонить сегодня")

    def test_overdue_callback_shows_days(self):
        self.callback("79859772762", date(2026, 12, 1), date(2026, 12, 7))
        due = self.excluded(date(2026, 12, 10)).callback("79859772762")
        self.assertIsInstance(due, CallbackDue)
        self.assertEqual(due.days_overdue(date(2026, 12, 10)), 3)
        self.assertEqual(due.title(date(2026, 12, 10)), "Просрочено 3 дн.")

    def test_newer_contact_cancels_callback(self):
        self.callback("79859772762", date(2026, 12, 1), date(2026, 12, 5))
        self.contact("79859772762", date(2026, 12, 6))
        result = self.excluded(date(2026, 12, 10))
        self.assertEqual(result.callbacks_due, {})
        self.assertTrue(result.excluded("79859772762"))
        self.assertIn("пауза 21 дн.", result.reason("79859772762"))

    def test_contact_allowed_does_not_cancel_callback(self):
        self.callback("79859772762", date(2026, 12, 1), date(2026, 12, 20))
        record_event(
            company_id=COMPANY,
            client_key="79859772762",
            kind="contact_allowed",
            contacted_at=date(2026, 12, 5),
            path=self.path,
        )
        result = self.excluded(date(2026, 12, 10))
        self.assertTrue(result.excluded("79859772762"))
        self.assertIn("ждём перезвона 20.12", result.reason("79859772762"))

    def test_callback_without_date_is_rejected(self):
        with self.assertRaises(ContactStoreError):
            record_event(
                company_id=COMPANY,
                client_key="79859772762",
                kind="callback",
                contacted_at=date(2026, 12, 1),
                path=self.path,
            )


class ImportTests(ContactStoreCase):
    RELEASE = "DR-78021-20261210-01"

    def rows(self) -> list[dict]:
        return [
            {
                "row_no": 2,
                "company_id": COMPANY,
                "client_key": "8 (985) 977-27-62",
                "contact_status": "telegram",
                "next_action": "",
                "do_not_disturb": None,
                "callback_date": None,
                "comment": "",
                "category": HAIR,
            },
            {
                "row_no": 3,
                "company_id": COMPANY,
                "client_key": "+7 977 801-66-50",
                "contact_status": "",
                "next_action": "Перезвонить клиенту",
                "do_not_disturb": False,
                "callback_date": date(2026, 12, 12),
                "comment": "после обеда",
                "category": HAIR,
            },
        ]

    def count(self) -> int:
        import sqlite3
        from contextlib import closing

        if not self.path.exists():
            return 0
        try:
            with closing(sqlite3.connect(self.path)) as connection:
                return connection.execute(
                    "SELECT COUNT(*) FROM contact_events"
                ).fetchone()[0]
        except sqlite3.OperationalError:
            return 0

    def test_repeated_import_of_same_release_does_not_duplicate(self):
        """Повторная загрузка выпуска не меняет число строк."""
        first = import_report_rows(
            self.rows(),
            work_date=date(2026, 12, 10),
            release_id=self.RELEASE,
            path=self.path,
        )
        second = import_report_rows(
            self.rows(),
            work_date=date(2026, 12, 10),
            release_id=self.RELEASE,
            path=self.path,
        )
        self.assertEqual(first.recorded, 2)
        self.assertEqual(second.recorded, 0)
        self.assertEqual(second.duplicates, 2)
        self.assertEqual(self.count(), 2)

    def test_phone_with_eight_and_plus_seven_finds_client(self):
        """«8…», «+7…» и «7…» — один клиент."""
        import_report_rows(
            self.rows(),
            work_date=date(2026, 12, 10),
            release_id=self.RELEASE,
            path=self.path,
        )
        self.assertIsNotNone(last_contact(COMPANY, "79859772762", path=self.path))
        self.assertIsNotNone(last_contact(COMPANY, "+79778016650", path=self.path))
        result = self.excluded(date(2026, 12, 10))
        self.assertTrue(result.excluded("79859772762"))
        self.assertTrue(result.excluded("79778016650"))

    def test_callback_without_date_warns_and_is_not_stored(self):
        rows = [
            {
                "row_no": 5,
                "company_id": COMPANY,
                "client_key": "79859772762",
                "contact_status": "",
                "next_action": "Перезвонить клиенту",
                "do_not_disturb": False,
                "callback_date": None,
                "comment": "",
            }
        ]
        result = import_report_rows(
            rows,
            work_date=date(2026, 12, 10),
            release_id="DR-78021-20261210-02",
            path=self.path,
        )
        self.assertEqual(result.recorded, 0)
        self.assertTrue(any("без даты" in item for item in result.warnings))
        self.assertEqual(self.count(), 0)

    def test_empty_cells_change_nothing(self):
        rows = [
            {
                "row_no": 7,
                "company_id": COMPANY,
                "client_key": "79859772762",
                "contact_status": "",
                "next_action": "",
                "do_not_disturb": None,
                "callback_date": None,
                "comment": "",
            }
        ]
        result = import_report_rows(
            rows,
            work_date=date(2026, 12, 10),
            release_id=self.RELEASE,
            path=self.path,
        )
        self.assertEqual(result.recorded, 0)
        self.assertEqual(result.unchanged, 1)
        self.assertEqual(self.count(), 0)

    def test_unknown_client_key_is_reported_with_mask(self):
        """Ключа нет в очереди — предупреждение, а не тишина."""
        result = import_report_rows(
            self.rows(),
            work_date=date(2026, 12, 10),
            release_id=self.RELEASE,
            known_client_keys=["79859772762"],
            path=self.path,
        )
        text = " ".join(result.warnings)
        self.assertIn("не найден в очереди", text)
        self.assertIn(mask_phone("79778016650"), text)
        self.assertNotIn("79778016650", text)


class StayTodayTests(ContactStoreCase):
    """Правило «карточка живёт до конца дня» (только ручные отметки UI)."""

    TODAY = date(2026, 12, 10)
    TOMORROW = date(2026, 12, 11)
    CALLBACK = date(2026, 12, 15)
    CLIENT = "79859772762"

    def ui_event(self, kind: str, **overrides) -> None:
        params = dict(
            company_id=COMPANY,
            client_key=self.CLIENT,
            kind=kind,
            contacted_at=self.TODAY,
            source="ui",
            path=self.path,
        )
        params.update(overrides)
        record_event(**params)

    def test_ui_contact_today_keeps_card_with_mark(self):
        """1. Контакт из UI сегодня: карточка видна с пометкой."""
        self.ui_event("contacted", channel="telegram")
        rules = self.excluded(self.TODAY)
        self.assertFalse(rules.excluded(self.CLIENT))
        stay = rules.stay(self.CLIENT)
        self.assertIsNotNone(stay)
        self.assertEqual(stay.label, "Связались сегодня")

    def test_ui_contact_today_is_paused_tomorrow(self):
        """2. Тот же контакт завтра — пауза 21 день."""
        self.ui_event("contacted", channel="telegram")
        rules = self.excluded(self.TOMORROW)
        self.assertTrue(rules.excluded(self.CLIENT))
        self.assertIn("пауза 21 дн.", rules.reason(self.CLIENT))
        self.assertIsNone(rules.stay(self.CLIENT))

    def test_do_not_disturb_today_excludes_immediately(self):
        """3. «Не беспокоить» сегодня — исключение сразу."""
        self.ui_event("do_not_disturb")
        rules = self.excluded(self.TODAY)
        self.assertTrue(rules.excluded(self.CLIENT))
        self.assertEqual(rules.reason(self.CLIENT), "не беспокоить")
        self.assertIsNone(rules.stay(self.CLIENT))

    def test_report_import_today_excludes_immediately(self):
        """4. Импорт отчёта сегодня — исключение сразу (правило только для UI)."""
        import_report_rows(
            [
                {
                    "row_no": 1,
                    "company_id": COMPANY,
                    "client_key": self.CLIENT,
                    "contact_status": "telegram",
                    "next_action": "",
                    "callback_date": None,
                    "comment": "",
                }
            ],
            work_date=self.TODAY,
            release_id="DR-78021-20261210-09",
            path=self.path,
        )
        rules = self.excluded(self.TODAY)
        self.assertTrue(rules.excluded(self.CLIENT))
        self.assertIn("пауза 21 дн.", rules.reason(self.CLIENT))
        self.assertIsNone(rules.stay(self.CLIENT))

    def test_callback_today_stays_then_waits_then_returns(self):
        """5. Перезвон поставлен сегодня: сегодня виден, потом ждём даты."""
        self.ui_event("callback", callback_date=self.CALLBACK)

        today = self.excluded(self.TODAY)
        self.assertFalse(today.excluded(self.CLIENT))
        self.assertEqual(today.stay(self.CLIENT).label, "Связались сегодня")

        waiting = self.excluded(self.TOMORROW)
        self.assertTrue(waiting.excluded(self.CLIENT))
        self.assertIn("ждём перезвона 15.12", waiting.reason(self.CLIENT))

        due = self.excluded(self.CALLBACK).callback(self.CLIENT)
        self.assertIsNotNone(due)
        self.assertEqual(
            due.title(self.CALLBACK), "Перезвонить сегодня"
        )


class TaskClientsCase(ContactStoreCase):
    """Кейс задачи 09.12: три клиента и соседний номер ...218."""

    RELEASE = "DR-78021-20261210-01"

    def seed(self) -> None:
        import_report_rows(
            [
                {
                    "row_no": 1,
                    "company_id": COMPANY,
                    "client_key": "79859772762",
                    "contact_status": "telegram",
                    "next_action": "",
                    "callback_date": None,
                    "comment": "",
                },
                {
                    "row_no": 2,
                    "company_id": COMPANY,
                    "client_key": "79778016650",
                    "contact_status": "whatsapp",
                    "next_action": "",
                    "callback_date": None,
                    "comment": "",
                },
                {
                    "row_no": 3,
                    "company_id": COMPANY,
                    "client_key": "79309796210",
                    "contact_status": "",
                    "next_action": "Перезвонить клиенту",
                    "callback_date": date(2026, 12, 12),
                    "comment": "перезвонить в пятницу",
                },
                {
                    "row_no": 4,
                    "company_id": COMPANY,
                    "client_key": "79309796218",
                    "contact_status": "whatsapp",
                    "next_action": "",
                    "callback_date": None,
                    "comment": "",
                },
            ],
            work_date=date(2026, 12, 10),
            release_id=self.RELEASE,
            path=self.path,
        )

    def test_guard_rejects_production_path(self):
        """Тест обязан указать свой путь: рабочая база под запретом."""
        with self.assertRaises(AssertionError):
            ensure_test_path(PRODUCTION_DATA / "contact_log.sqlite3")

    def test_guard_rejects_missing_path(self):
        with self.assertRaises(AssertionError):
            ensure_test_path(None)

    def test_store_without_path_fails_inside_guard(self):
        """Без явного `path` хранилище падает, а не пишет в рабочую базу."""
        with forbid_production_store():
            with self.assertRaises(AssertionError):
                record_event(
                    company_id=COMPANY,
                    client_key="79859772762",
                    kind="contacted",
                    contacted_at=date(2026, 12, 10),
                )

    def test_contacted_clients_are_paused_today(self):
        self.seed()
        result = self.excluded(date(2026, 12, 10))
        for client in ("79859772762", "79778016650", "79309796218"):
            self.assertTrue(result.excluded(client), client)
            self.assertIn("связывались 10.12", result.reason(client))
        # Перезвон назначен на 12.12: до этой даты клиента в списке тоже нет.
        self.assertTrue(result.excluded("79309796210"))
        self.assertIn("ждём перезвона 12.12", result.reason("79309796210"))

    def test_contacted_clients_return_after_21_days(self):
        self.seed()
        result = self.excluded(date(2026, 12, 31))
        self.assertFalse(result.excluded("79859772762"))
        self.assertFalse(result.excluded("79778016650"))

    def test_callback_client_waits_then_returns_with_mark(self):
        self.seed()
        waiting = self.excluded(date(2026, 12, 10))
        self.assertIn("ждём перезвона 12.12", waiting.reason("79309796210"))
        due = self.excluded(date(2026, 12, 12)).callback("79309796210")
        self.assertIsNotNone(due)
        self.assertEqual(due.title(date(2026, 12, 12)), "Перезвонить сегодня")
        overdue = self.excluded(date(2026, 12, 14)).callback("79309796210")
        self.assertEqual(overdue.title(date(2026, 12, 14)), "Просрочено 2 дн.")

    def test_neighbour_number_is_another_client(self):
        """...218 не закрывает ...210 и наоборот."""
        self.seed()
        result = self.excluded(date(2026, 12, 10))
        self.assertIn("пауза 21 дн.", result.reason("79309796218"))
        self.assertIn("ждём перезвона", result.reason("79309796210"))
        self.assertEqual(result.callbacks_due, {})


class ContactLinkTests(unittest.TestCase):
    """Ссылки каналов: одна нормализация номера, текст сообщения кодируется."""

    PHONE = "79257951794"

    def test_same_number_in_different_notations_gives_one_link(self) -> None:
        for phone in (
            "79257951794",
            "89257951794",
            "9257951794",
            "+7 925 795-17-94",
            "7(925)795-17-94",
        ):
            with self.subTest(phone=phone):
                self.assertEqual(phone_for_tel(phone), "+79257951794")
                self.assertEqual(whatsapp_link(phone), "https://wa.me/79257951794")
                self.assertEqual(sms_link(phone), "sms:+79257951794")
                self.assertEqual(telegram_link(phone), "https://t.me/+79257951794")
                self.assertEqual(
                    channel_link("Telegram", phone, with_links=True),
                    "https://t.me/+79257951794",
                )

    def test_plus_is_kept_only_where_the_scheme_needs_it(self) -> None:
        self.assertEqual(
            channel_link("звонок", self.PHONE, with_links=True),
            "tel:+79257951794",
        )
        self.assertEqual(
            channel_link("SMS", self.PHONE, with_links=True),
            "sms:+79257951794",
        )
        self.assertEqual(
            channel_link("WhatsApp", self.PHONE, with_links=True),
            "https://wa.me/79257951794",
        )
        self.assertEqual(
            channel_link("Telegram", self.PHONE, with_links=True),
            "https://t.me/+79257951794",
        )

    def test_default_behaviour_keeps_callback_block_text(self) -> None:
        self.assertEqual(channel_link("звонок", self.PHONE), "")
        self.assertEqual(channel_link("SMS", self.PHONE), "")
        self.assertEqual(channel_link("Telegram", self.PHONE), "")
        self.assertEqual(
            channel_link("WhatsApp", self.PHONE, text="Привет"),
            "https://wa.me/79257951794",
        )
        self.assertEqual(
            channel_link("Telegram", self.PHONE, telegram="@client"),
            "https://t.me/client",
        )

    def test_message_is_encoded_and_the_source_text_does_not_change(self) -> None:
        message = "Здравствуйте! Есть окно 18.11 в 10:00, скидка 10% — ждём?"

        whatsapp = channel_link(
            "WhatsApp", self.PHONE, text=message, with_links=True
        )
        sms = channel_link("SMS", self.PHONE, text=message, with_links=True)

        self.assertTrue(whatsapp.startswith("https://wa.me/79257951794?text="))
        self.assertTrue(sms.startswith("sms:+79257951794?&body="))
        for link in (whatsapp, sms):
            self.assertIn("%D0%97", link)  # «З» в UTF-8
            self.assertNotIn(" ", link)
            self.assertNotIn("!", link)
        self.assertEqual(
            message, "Здравствуйте! Есть окно 18.11 в 10:00, скидка 10% — ждём?"
        )

    def test_empty_or_wrong_number_gives_empty_link(self) -> None:
        numbers = ("", None, "   ", "12345", "7925795179", "792579517940", "нет")
        for phone in numbers:
            with self.subTest(phone=phone):
                self.assertEqual(phone_for_tel(phone), "")
                self.assertEqual(whatsapp_link(phone), "")
                self.assertEqual(sms_link(phone, "текст"), "")
                self.assertEqual(telegram_link(phone), "")
                self.assertEqual(
                    channel_link(
                        "WhatsApp", phone, text="текст", with_links=True
                    ),
                    "",
                )

    def test_telegram_username_wins_over_number(self) -> None:
        self.assertEqual(
            channel_link("Telegram", self.PHONE, telegram="@client"),
            "https://t.me/client",
        )
        self.assertEqual(
            channel_link(
                "Telegram", self.PHONE, telegram="@client", with_links=True
            ),
            "https://t.me/client",
        )

    def test_unknown_channel_has_no_link(self) -> None:
        self.assertEqual(channel_link("голубь", self.PHONE), "")
        self.assertEqual(
            channel_link("голубь", self.PHONE, with_links=True), ""
        )

    def test_long_whatsapp_text_gives_link_without_text(self) -> None:
        short = whatsapp_link(self.PHONE, "Привет")
        self.assertTrue(short.startswith("https://wa.me/79257951794?text="))

        long_text = "Здравствуйте! Есть удобное время. " * 40
        link = whatsapp_link(self.PHONE, long_text)

        self.assertEqual(link, "https://wa.me/79257951794")
        encoded = f"https://wa.me/79257951794?text={quote(long_text, safe='')}"
        self.assertGreater(len(encoded.encode("utf-8")), 1800)
        # Остальные каналы не меняются: у SMS текст остаётся в body.
        self.assertIn("?&body=", sms_link(self.PHONE, long_text))


class ChannelKindTests(unittest.TestCase):
    """Вид канала касания: «звонок», «сообщение» или «нет данных»."""

    def test_call_is_a_call_and_messages_are_messages(self) -> None:
        self.assertEqual(channel_kind("call"), "звонок")
        self.assertEqual(channel_kind("звонок"), "звонок")
        self.assertEqual(channel_kind("Звонок"), "звонок")
        for value in (
            "whatsapp",
            "WhatsApp",
            "telegram",
            "whatsapp_telegram",
            "max",
            "MAX",
            "sms",
            "SMS",
        ):
            self.assertEqual(channel_kind(value), "сообщение", value)

    def test_unknown_and_empty_channels_have_no_kind(self) -> None:
        self.assertIsNone(channel_kind(""))
        self.assertIsNone(channel_kind(None))
        self.assertIsNone(channel_kind("почта"))


class ChannelWithCallbackTests(ContactStoreCase):
    """«Перезвонить клиенту» + «Канал» — попытка, а не контакт."""

    CLIENT = "79859772762"
    DAY = date(2026, 12, 10)
    CALLBACK = date(2026, 12, 15)

    def events(self) -> list[dict]:
        import sqlite3

        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT kind, channel, contacted_at, callback_date"
                " FROM contact_events ORDER BY id"
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def report_row(self, **overrides):
        row = {
            "row_no": 1,
            "company_id": COMPANY,
            "client_key": self.CLIENT,
            "contact_status": "whatsapp",
            "next_action": "Перезвонить клиенту",
            "do_not_disturb": False,
            "callback_date": self.CALLBACK,
            "comment": "",
            "category": HAIR,
        }
        row.update(overrides)
        return row

    def test_channel_with_callback_is_not_a_contact(self) -> None:
        import_report_rows(
            [self.report_row()],
            work_date=self.DAY,
            release_id="DR-78021-20261210-07",
            path=self.path,
        )

        events = self.events()
        self.assertEqual([item["kind"] for item in events], ["callback"])
        self.assertEqual(events[0]["channel"], "whatsapp")
        # Пауза 21 день не включена: клиент ждёт дату перезвона.
        waiting = self.excluded(self.DAY)
        self.assertEqual(waiting.reason(self.CLIENT), "ждём перезвона 15.12")
        self.assertNotIn(self.CLIENT, waiting.paused)
        # В дату перезвона клиент возвращается в список.
        due = exclusions(COMPANY, self.CALLBACK, path=self.path)
        self.assertIsNotNone(due.callback(self.CLIENT))

    def test_client_calls_back_is_a_contact_without_channel(self) -> None:
        import_report_rows(
            [
                self.report_row(
                    contact_status="",
                    next_action="Клиент перезвонит сам",
                    callback_date=None,
                )
            ],
            work_date=self.DAY,
            release_id="DR-78021-20261210-08",
            path=self.path,
        )

        events = self.events()
        self.assertEqual([item["kind"] for item in events], ["contacted"])
        self.assertEqual(events[0]["channel"], "")
        self.assertIn(self.CLIENT, self.excluded(self.DAY).paused)

    def test_channel_alone_is_a_contact(self) -> None:
        import_report_rows(
            [
                self.report_row(
                    contact_status="max", next_action="", callback_date=None
                )
            ],
            work_date=self.DAY,
            release_id="DR-78021-20261210-09",
            path=self.path,
        )

        events = self.events()
        self.assertEqual([item["kind"] for item in events], ["contacted"])
        self.assertEqual(events[0]["channel"], "max")
        self.assertTrue(self.excluded(self.DAY).excluded(self.CLIENT))

