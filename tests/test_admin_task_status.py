from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dashboard.admin_task_status import (
    CONTACT_CALL,
    CONTACT_MAX,
    CONTACT_SMS,
    CONTACT_TITLES,
    CONTACT_TELEGRAM,
    CONTACT_WHATSAPP,
    DELIVERY_DELIVERED,
    DELIVERY_NOT_WHATSAPP,
    AdminTaskStatusError,
    admin_task_status_key,
    clear_status,
    default_admin_task_status_path,
    delivery_allowed,
    load_status,
    status_for_company,
    status_path_near,
    update_status,
)
from dashboard.invite_marks import mark_key

COMPANY = "78021"
OTHER = "99999"
TZ = timezone(timedelta(hours=3))
NOW = datetime(2026, 11, 21, 18, 31, tzinfo=TZ)
WINDOW = "2026-11-22T10:00:00+03:00"
CATEGORY = "Парикмахерский зал"


def status_key(*, company: str = COMPANY, client: str = "79160000001") -> str:
    return mark_key("11", WINDOW, client, CATEGORY, company_id=company)


class AdminTaskStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = (
            Path(self._temporary_directory.name) / "admin_task_status.json"
        )

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def test_missing_file_is_empty(self) -> None:
        self.assertEqual(load_status(self.path), {})

    def test_key_matches_marks_and_call_results(self) -> None:
        self.assertEqual(
            admin_task_status_key(
                "11", WINDOW, "79160000001", CATEGORY, company_id=COMPANY
            ),
            status_key(),
        )

    def test_contact_and_delivery_are_saved(self) -> None:
        update_status(
            self.path,
            status_key(),
            contact_status=CONTACT_WHATSAPP,
            delivery_status=DELIVERY_DELIVERED,
            now=NOW,
            client_name="Иван",
        )

        stored = load_status(self.path)[status_key()]
        self.assertEqual(stored.contact_status, CONTACT_WHATSAPP)
        self.assertEqual(stored.delivery_status, DELIVERY_DELIVERED)
        self.assertEqual(stored.updated_at, NOW)
        self.assertEqual(stored.client_name, "Иван")
        self.assertEqual(stored.company_id, COMPANY)

    def test_partial_update_keeps_other_fields(self) -> None:
        first = NOW
        second = NOW + timedelta(minutes=5)
        remind = NOW + timedelta(days=1)
        update_status(
            self.path,
            status_key(),
            contact_status=CONTACT_TELEGRAM,
            do_not_disturb=True,
            now=first,
        )
        update_status(self.path, status_key(), remind_at=remind, now=second)

        stored = load_status(self.path)[status_key()]
        self.assertEqual(stored.contact_status, CONTACT_TELEGRAM)
        self.assertTrue(stored.do_not_disturb)
        self.assertEqual(stored.remind_at, remind)
        self.assertEqual(stored.updated_at, second)

    def test_delivery_is_dropped_for_call(self) -> None:
        update_status(
            self.path,
            status_key(),
            contact_status=CONTACT_CALL,
            delivery_status=DELIVERY_DELIVERED,
            now=NOW,
        )

        self.assertIsNone(load_status(self.path)[status_key()].delivery_status)

    def test_delivery_is_allowed_only_for_messengers(self) -> None:
        self.assertTrue(delivery_allowed(CONTACT_WHATSAPP))
        self.assertFalse(delivery_allowed(CONTACT_CALL))
        self.assertFalse(delivery_allowed(None))
    def test_max_and_sms_are_known_contact_channels(self) -> None:
        self.assertIn(CONTACT_MAX, CONTACT_TITLES)
        self.assertIn(CONTACT_SMS, CONTACT_TITLES)
        self.assertEqual(CONTACT_MAX, "max")
        self.assertEqual(CONTACT_SMS, "sms")
        update_status(self.path, status_key(), contact_status=CONTACT_MAX, now=NOW)
        self.assertEqual(load_status(self.path)[status_key()].contact_status, "max")
        # Доставка по-прежнему только у WhatsApp/Telegram.
        self.assertFalse(delivery_allowed(CONTACT_MAX))
        self.assertFalse(delivery_allowed(CONTACT_SMS))



    def test_unknown_contact_is_rejected(self) -> None:
        with self.assertRaises(AdminTaskStatusError):
            update_status(self.path, status_key(), contact_status="unknown", now=NOW)

    def test_unknown_delivery_is_rejected(self) -> None:
        with self.assertRaises(AdminTaskStatusError):
            update_status(
                self.path,
                status_key(),
                contact_status=CONTACT_WHATSAPP,
                delivery_status="unknown",
                now=NOW,
            )

    def test_key_without_company_is_rejected(self) -> None:
        legacy = f"11|{WINDOW}|79160000001|{CATEGORY}"
        with self.assertRaises(AdminTaskStatusError):
            update_status(self.path, legacy, contact_status=CONTACT_CALL, now=NOW)

    def test_company_mismatch_is_rejected(self) -> None:
        with self.assertRaises(AdminTaskStatusError):
            update_status(
                self.path,
                status_key(),
                contact_status=CONTACT_CALL,
                company_id=OTHER,
                now=NOW,
            )

    def test_other_company_is_not_visible(self) -> None:
        update_status(
            self.path,
            status_key(company=OTHER, client="79160000002"),
            contact_status=CONTACT_CALL,
            now=NOW,
        )

        stored = load_status(self.path)
        self.assertEqual(status_for_company(stored, COMPANY), {})
        self.assertEqual(len(status_for_company(stored, OTHER)), 1)

    def test_repeated_save_does_not_duplicate(self) -> None:
        update_status(self.path, status_key(), contact_status=CONTACT_CALL, now=NOW)
        update_status(
            self.path,
            status_key(),
            contact_status=CONTACT_WHATSAPP,
            delivery_status=DELIVERY_NOT_WHATSAPP,
            now=NOW,
        )

        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["schema_version"], 1)
        self.assertEqual(len(raw["entries"]), 1)
        self.assertIn("updated_at", raw["entries"][status_key()])
        stored = load_status(self.path)[status_key()]
        self.assertEqual(stored.delivery_status, DELIVERY_NOT_WHATSAPP)

    def test_reminder_keeps_branch_timezone(self) -> None:
        remind = NOW + timedelta(days=2)
        update_status(self.path, status_key(), remind_at=remind, now=NOW)

        stored = load_status(self.path)[status_key()]
        self.assertEqual(stored.remind_at, remind)
        self.assertEqual(stored.remind_at.utcoffset(), timedelta(hours=3))

    def test_reminder_can_be_cleared(self) -> None:
        update_status(
            self.path,
            status_key(),
            remind_at=NOW + timedelta(days=1),
            now=NOW,
        )
        update_status(self.path, status_key(), remind_at=None, now=NOW)

        self.assertIsNone(load_status(self.path)[status_key()].remind_at)

    def test_clear_status_removes_entry(self) -> None:
        update_status(self.path, status_key(), contact_status=CONTACT_CALL, now=NOW)
        clear_status(self.path, [status_key()])

        self.assertEqual(load_status(self.path), {})

    def test_default_paths_point_to_data_directory(self) -> None:
        self.assertEqual(
            default_admin_task_status_path().name, "admin_task_status.json"
        )
        self.assertEqual(
            status_path_near(Path("tmp") / "invite_marks.json").name,
            "admin_task_status.json",
        )


if __name__ == "__main__":
    unittest.main()
