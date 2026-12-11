"""Единый расчёт очереди: даты, пауза, строки и одинаковость экрана и файла."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dashboard.admin_task_status import (
    CONTACT_WHATSAPP,
    load_status_for_company,
)
from dashboard.contact_log import ContactLogStore
from dashboard.contact_store import Exclusions, exclusions, record_event
from dashboard.daily_invite import (
    DailyInviteConfigError,
    pause_days_from_env,
    pause_until_day,
    validate_pause_days,
)
from dashboard.invite_marks import mark_key
from dashboard.invite_queue import (
    MODE_DAY,
    MODE_WINDOW,
    InviteQueueError,
    InviteQueueRequest,
    build_invite_queue,
    contact_log_pairs,
    horizon_days,
    horizon_text,
    load_exclusions,
    queue_rows,
    workspace_now,
)
from dashboard.who_to_invite import Invitee, WhoToInvite, WindowSuggestion

from contact_store_fixture import ensure_test_path, forbid_production_store
from test_admin_task_import import write_report

TZ = timezone(timedelta(hours=3))
COMPANY = "78021"
CATEGORY = "Парикмахерский зал"
CLIENT = "79636510368"


def invitee(client: str = CLIENT) -> Invitee:
    return Invitee(
        client_key=client,
        client_name="Клиент",
        category=CATEGORY,
        priority=3,
        reasons=("подошёл срок",),
        normative_minutes=60,
        services=("Женская стрижка",),
        personal=False,
    )


def card(day: date, *, clients=(CLIENT,)) -> WindowSuggestion:
    start = datetime(day.year, day.month, day.day, tzinfo=TZ)
    return WindowSuggestion(
        company_id=COMPANY,
        staff_id="11",
        staff_name="Айя Акбарали",
        staff_status="активный",
        start=start,
        end=start + timedelta(days=1),
        duration_minutes=600,
        others=tuple(invitee(client) for client in clients),
    )


class HorizonTests(unittest.TestCase):
    def test_horizon_is_exactly_three_days(self) -> None:
        day = date(2026, 12, 4)

        self.assertEqual(
            horizon_days(day),
            (date(2026, 12, 4), date(2026, 12, 5), date(2026, 12, 6)),
        )
        self.assertEqual(horizon_text(day), "04.12–06.12")

    def test_workspace_now_is_branch_time(self) -> None:
        zone = ZoneInfo("Europe/Moscow")

        day, moment = workspace_now(None, zone)

        self.assertIsInstance(day, date)
        self.assertEqual(moment.tzinfo, zone)
        self.assertEqual(
            workspace_now(date(2026, 12, 4), zone),
            (date(2026, 12, 4), datetime(2026, 12, 4, 12, 0, tzinfo=zone)),
        )


class QueueRowsTests(unittest.TestCase):
    def test_only_horizon_days_and_one_row_per_client(self) -> None:
        days = horizon_days(date(2026, 12, 4))
        result = WhoToInvite(
            windows=(
                card(days[0], clients=("79160000001",)),
                card(days[1], clients=("79160000002",)),
                card(days[2], clients=("79160000003",)),
                # Повтор клиента и окно вне горизонта в строки не попадают.
                card(days[1], clients=("79160000001",)),
                card(date(2026, 12, 7), clients=("79160000004",)),
            )
        )

        rows = queue_rows(result, days=days)

        keys = [row[1]["client_key"] for row in rows]
        self.assertEqual(keys, ["79160000001", "79160000002", "79160000003"])
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual({row[0]["start"].date() for row in rows}, set(days))


class BuildRequestTests(unittest.TestCase):
    def request(self, **overrides):
        base = dict(
            store=object(),
            company_id=COMPANY,
            branch_tz=TZ,
            work_date=date(2026, 12, 4),
            now=datetime(2026, 12, 4, 12, 0, tzinfo=TZ),
            load_check=object(),
            conversion_percent=20,
        )
        base.update(overrides)
        return InviteQueueRequest(**base)

    def test_builder_gets_same_parameters(self):
        calls: list[dict] = []

        def builder(*args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            return WhoToInvite(windows=())

        build_invite_queue(self.request(), builder=builder, exclusions=Exclusions())
        build_invite_queue(self.request(), builder=builder, exclusions=Exclusions())

        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call["args"][1], COMPANY)
            self.assertEqual(call["kwargs"]["mode"], MODE_DAY)
            self.assertEqual(
                call["kwargs"]["now"], datetime(2026, 12, 4, 12, 0, tzinfo=TZ)
            )
            self.assertEqual(call["kwargs"]["conversion_percent"], 20)

    def test_window_mode_is_rejected(self):
        with self.assertRaises(InviteQueueError):
            build_invite_queue(
                self.request(mode=MODE_WINDOW),
                builder=lambda *a, **k: WhoToInvite(windows=()),
                exclusions=Exclusions(),
            )

    def test_dates_must_match(self):
        with self.assertRaises(InviteQueueError):
            build_invite_queue(
                self.request(now=datetime(2026, 12, 5, 12, 0, tzinfo=TZ)),
                builder=lambda *a, **k: WhoToInvite(windows=()),
                exclusions=Exclusions(),
            )


class ExclusionsTests(unittest.TestCase):
    """Правила «кого позвать» из единого хранилища `contact_events`."""

    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self._temporary_directory.name)
        self.db_path = ensure_test_path(self.directory / "contact_log.sqlite3")
        self.enterContext(forbid_production_store())

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def event(self, kind: str, day: date, **overrides):
        params = dict(
            company_id=COMPANY,
            client_key=CLIENT,
            kind=kind,
            contacted_at=day,
            path=self.db_path,
        )
        params.update(overrides)
        return record_event(**params)

    def rules(self, today: date, **overrides):
        return load_exclusions(
            COMPANY,
            datetime(today.year, today.month, today.day, 12, 0, tzinfo=TZ),
            contact_log_path=self.db_path,
            **overrides,
        )

    def test_contact_three_days_ago_excludes_client(self) -> None:
        self.event("contacted", date(2026, 12, 1), channel="whatsapp")
        rules = self.rules(date(2026, 12, 4))
        self.assertTrue(rules.excluded(CLIENT))
        self.assertIn("пауза 21 дн.", rules.reason(CLIENT))

    def test_contact_is_back_after_21_days(self) -> None:
        self.event("contacted", date(2026, 12, 1), channel="whatsapp")
        self.assertFalse(self.rules(date(2026, 12, 22)).excluded(CLIENT))

    def test_do_not_disturb_is_forever(self) -> None:
        self.event("do_not_disturb", date(2026, 12, 1))
        for today in (date(2026, 12, 4), date(2030, 1, 1)):
            self.assertTrue(self.rules(today).excluded(CLIENT), today)

    def test_due_callback_returns_client_with_mark(self) -> None:
        self.event("contacted", date(2026, 12, 1), channel="telegram")
        self.event("callback", date(2026, 12, 1), callback_date=date(2026, 12, 3))
        rules = self.rules(date(2026, 12, 3))
        self.assertFalse(rules.excluded(CLIENT))
        due = rules.callback(CLIENT)
        self.assertIsNotNone(due)
        self.assertEqual(due.title(date(2026, 12, 3)), "Перезвонить сегодня")

    def test_future_callback_keeps_client_out(self) -> None:
        self.event("callback", date(2026, 12, 1), callback_date=date(2026, 12, 5))
        self.assertTrue(self.rules(date(2026, 12, 3)).excluded(CLIENT))

    def test_other_branch_is_not_paused(self) -> None:
        self.event("contacted", date(2026, 12, 1), channel="whatsapp")
        other = exclusions("99817", date(2026, 12, 3), path=self.db_path)
        self.assertFalse(other.excluded(CLIENT))


class PauseSettingTests(unittest.TestCase):
    """WHO_TO_INVITE_PAUSE_DAYS: 1–365, по умолчанию 21 полный день."""

    def test_default_is_twenty_one(self) -> None:
        self.assertEqual(pause_days_from_env(""), 21)
        self.assertEqual(pause_days_from_env("  "), 21)
        self.assertEqual(pause_until_day(date(2026, 12, 2)), date(2026, 12, 23))

    def test_custom_value(self) -> None:
        self.assertEqual(pause_days_from_env("30"), 30)
        self.assertEqual(
            pause_until_day(date(2026, 12, 2), days=30), date(2027, 1, 1)
        )
        self.assertEqual(validate_pause_days(1), 1)
        self.assertEqual(validate_pause_days(365), 365)

    def test_invalid_values_are_rejected(self) -> None:
        for bad in ("0", "366", "-3", "двадцать", "21.5"):
            with self.subTest(value=bad), self.assertRaises(DailyInviteConfigError):
                pause_days_from_env(bad)

    def test_do_not_disturb_survives_expired_pause(self) -> None:
        """«Не беспокоить» не снимается истечением паузы 21 день."""
        with tempfile.TemporaryDirectory() as directory:
            db_path = ensure_test_path(Path(directory) / "contact_log.sqlite3")
            record_event(
                company_id=COMPANY,
                client_key=CLIENT,
                kind="do_not_disturb",
                contacted_at=date(2026, 11, 1),
                path=db_path,
            )
            rules = exclusions(COMPANY, date(2026, 12, 10), path=db_path)

        self.assertTrue(rules.excluded(CLIENT))
        self.assertIn("не беспокоить", rules.reason(CLIENT))


if __name__ == "__main__":
    unittest.main()
