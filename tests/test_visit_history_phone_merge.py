from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from dashboard.visit_history import (
    ALL_COMPANIES,
    NEEDS_REVIEW,
    ClientGroup,
    VisitHistoryStore,
    normalize_client_key,
    sync_all_visit_history_paged,
)


START = date(2025, 5, 1)
END = date(2026, 11, 1)

COMPANIES = [
    {"id": 78021, "public_title": "Салон на Ленина"},
    {"id": 99817, "public_title": "Салон на Мира"},
]

PFONE = {
    "+79163114859": "79163114859",
    "79163114859": "79163114859",
    "89163114859": "79163114859",
    "+7 (916) 311-48-59": "79163114859",
    "8 (916) 311-48-59": "79163114859",
}


def record(
    record_id: int,
    *,
    phone: str | None = "79163114859",
    client_id: int = 5,
    client_name: str = "Иван",
    staff_id: int = 11,
    company_day: str = "2026-05-01",
    attendance: int = 1,
) -> dict:
    client: dict = {"id": client_id, "name": client_name}
    if phone is not None:
        client["phone"] = phone
    return {
        "id": record_id,
        "date": company_day,
        "time": "10:00",
        "attendance": attendance,
        "staff": {"id": staff_id, "name": "Анна"},
        "services": [{"id": 12, "title": "Услуга"}],
        "client": client,
    }


class ClientKeyNormalizationTests(unittest.TestCase):
    def test_all_phone_formats_normalize_to_eleven_digits(self) -> None:
        for raw, expected in PFONE.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_client_key(raw), expected)

    def test_phone_without_digits_is_not_a_key(self) -> None:
        for raw in (None, "", "   ", "нет", "+"):
            with self.subTest(raw=raw):
                self.assertIsNone(normalize_client_key(raw))

    def test_other_lengths_are_not_joined(self) -> None:
        self.assertIsNone(normalize_client_key("12345"))
        self.assertIsNone(normalize_client_key("99163114859"))


class PhoneMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def load(self, pages_by_company) -> None:
        def iter_pages(company_id: str, start: date, end: date):
            return iter(pages_by_company.get(company_id, []))

        from dashboard.visit_history import sync_all_visit_history_paged

        sync_all_visit_history_paged(
            self.path,
            COMPANIES,
            START,
            END,
            iter_pages,
        )

    def test_same_phone_in_different_formats_merges_visits(self) -> None:
        self.load(
            {
                "78021": [[record(1, phone="+7 (916) 311-48-59", client_id=5)]],
                "99817": [[record(2, phone="89163114859", client_id=9)]],
            }
        )
        store = VisitHistoryStore(self.path)
        groups = store.client_keys(ALL_COMPANIES, START, END)
        visits = store.client_key_visits(
            ALL_COMPANIES, "79163114859", START, END
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].visit_count, 2)
        self.assertEqual(groups[0].company_ids, ("78021", "99817"))
        self.assertEqual(len(visits), 2)
        # client_id не объединяется — сохранены как есть.
        self.assertEqual(
            sorted(visit.client_id for visit in visits), ["5", "9"]
        )

    def test_visits_in_two_branches_are_joined_by_phone(self) -> None:
        self.load(
            {
                "78021": [[record(1, client_id=5, phone="79163114859")]],
                "99817": [[record(2, client_id=5, phone="+79163114859")]],
            }
        )
        store = VisitHistoryStore(self.path)
        groups = store.client_keys(ALL_COMPANIES, START, END)
        summary = store.summary(ALL_COMPANIES, START, END)

        self.assertEqual(summary.visit_count, 2)
        self.assertEqual(groups[0].visit_count, 2)
        self.assertEqual(len(groups[0].company_ids), 2)

    def test_same_phone_different_names_needs_review(self) -> None:
        self.load(
            {
                "78021": [[record(1, client_name="Иван", client_id=5)]],
                "99817": [[record(2, client_name="Пётр", client_id=7)]],
            }
        )
        store = VisitHistoryStore(self.path)
        groups = store.client_keys(ALL_COMPANIES, START, END)

        self.assertEqual(len(groups), 1)
        self.assertTrue(groups[0].needs_review)
        self.assertEqual(groups[0].review_status, NEEDS_REVIEW)
        self.assertEqual(set(groups[0].names), {"Иван", "Пётр"})

    def test_same_name_is_not_flagged(self) -> None:
        self.load(
            {
                "78021": [[record(1, client_name="Иван", client_id=5)]],
                "99817": [[record(2, client_name="Иван", client_id=5)]],
            }
        )
        groups = VisitHistoryStore(self.path).client_keys(
            ALL_COMPANIES, START, END
        )

        self.assertFalse(groups[0].needs_review)

    def test_visits_without_phone_are_not_merged(self) -> None:
        self.load(
            {
                "78021": [[record(1, phone=None, client_id=5)]],
                "99817": [[record(2, phone=None, client_id=5)]],
            }
        )
        store = VisitHistoryStore(self.path)
        groups = store.client_keys(ALL_COMPANIES, START, END)
        summary = store.summary(ALL_COMPANIES, START, END)

        self.assertEqual(groups, [])
        self.assertEqual(summary.visit_count, 2)
        self.assertEqual(summary.clients_without_phone, 2)
        self.assertEqual(summary.client_count, 0)

    def test_different_phones_are_not_merged(self) -> None:
        self.load(
            {
                "78021": [[record(1, phone="79163114859", client_id=5)]],
                "99817": [[record(2, phone="79160000000", client_id=5)]],
            }
        )
        groups = VisitHistoryStore(self.path).client_keys(
            ALL_COMPANIES, START, END
        )

        self.assertEqual(
            sorted(group.client_key for group in groups),
            ["79160000000", "79163114859"],
        )

    def test_cancelled_visit_does_not_create_a_group(self) -> None:
        self.load(
            {"78021": [[record(1, attendance=-1, phone="79163114859")]]}
        )
        store = VisitHistoryStore(self.path)

        self.assertEqual(store.client_keys(ALL_COMPANIES, START, END), [])
        self.assertEqual(
            store.client_key_visits(
                ALL_COMPANIES, "79163114859", START, END
            ),
            [],
        )

    def test_company_filter_does_not_change_stored_keys(self) -> None:
        self.load(
            {
                "78021": [[record(1, client_id=5)]],
                "99817": [[record(2, client_id=5)]],
            }
        )
        store = VisitHistoryStore(self.path)

        self.assertEqual(
            len(store.client_keys("78021", START, END)), 1
        )
        self.assertEqual(
            store.client_keys("78021", START, END)[0].visit_count, 1
        )
        self.assertEqual(
            store.client_keys(ALL_COMPANIES, START, END)[0].visit_count, 2
        )

    def test_client_group_needs_review_property(self) -> None:
        self.assertTrue(
            ClientGroup(
                client_key="79163114859",
                visit_count=1,
                names=("Иван", "Пётр"),
                review_status=NEEDS_REVIEW,
            ).needs_review
        )
        self.assertFalse(
            ClientGroup(client_key="79163114859", visit_count=1).needs_review
        )


if __name__ == "__main__":
    unittest.main()
