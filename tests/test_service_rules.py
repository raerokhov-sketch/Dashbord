from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from dashboard.service_rules import (
    REVIEW_REQUIRED,
    REVIEWED,
    ServiceRule,
    ServiceRulesError,
    ServiceRulesStore,
)


def build_store(path: Path) -> ServiceRulesStore:
    store = ServiceRulesStore(path)
    store.initialize()
    return store


class ServiceRulesStoreTests(unittest.TestCase):
    def test_rule_is_shared_for_service_across_staff_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = build_store(Path(directory) / "rules.sqlite3")
            added = store.sync_catalog_services(
                [
                    ("900", "Педикюр комбинированный"),
                    ("900", "Педикюр комбинированный"),
                ]
            )
            store.save_rules(
                [
                    ServiceRule(
                        service_id="900",
                        allow_reschedule_target=True,
                        allow_gap_offer=True,
                        review_status=REVIEWED,
                    )
                ]
            )
            rules = store.load_rules()

        self.assertEqual(added, 1)
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].service_id, "900")
        self.assertTrue(rules[0].allow_reschedule_target)
        self.assertTrue(rules[0].allow_gap_offer)
        self.assertEqual(rules[0].review_status, REVIEWED)

    def test_new_service_is_disabled_and_requires_review(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = build_store(Path(directory) / "rules.sqlite3")
            store.sync_catalog_services([("501", "Стрижка женская")])
            rule = store.load_rules()[0]

        self.assertEqual(rule.name, "Стрижка женская")
        self.assertFalse(rule.allow_reschedule_target)
        self.assertFalse(rule.allow_gap_offer)
        self.assertEqual(rule.review_status, REVIEW_REQUIRED)

    def test_permissions_are_independent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = build_store(Path(directory) / "rules.sqlite3")
            store.sync_catalog_services([("501", "Стрижка"), ("502", "Укладка")])
            store.save_rules(
                [
                    ServiceRule(
                        service_id="501",
                        allow_reschedule_target=True,
                        allow_gap_offer=False,
                        review_status=REVIEWED,
                    )
                ]
            )
            rules = {rule.service_id: rule for rule in store.load_rules()}

        self.assertTrue(rules["501"].allow_reschedule_target)
        self.assertFalse(rules["501"].allow_gap_offer)
        self.assertFalse(rules["502"].allow_reschedule_target)
        self.assertFalse(rules["502"].allow_gap_offer)

    def test_rules_survive_store_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rules.sqlite3"
            store = build_store(path)
            store.sync_catalog_services([("501", "Стрижка")])
            store.save_rules(
                [
                    ServiceRule(
                        service_id="501",
                        allow_reschedule_target=False,
                        allow_gap_offer=True,
                        review_status=REVIEWED,
                    )
                ]
            )
            reopened = ServiceRulesStore(path).load_rules()[0]

        self.assertFalse(reopened.allow_reschedule_target)
        self.assertTrue(reopened.allow_gap_offer)
        self.assertEqual(reopened.review_status, REVIEWED)

    def test_catalog_refresh_keeps_saved_rules(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = build_store(Path(directory) / "rules.sqlite3")
            store.sync_catalog_services([("501", "Стрижка")])
            store.save_rules(
                [
                    ServiceRule(
                        service_id="501",
                        allow_reschedule_target=True,
                        allow_gap_offer=True,
                        review_status=REVIEWED,
                    )
                ]
            )
            added_again = store.sync_catalog_services(
                [
                    ("501", "Стрижка женская"),
                    ("777", "Новая услуга"),
                ]
            )
            rules = {rule.service_id: rule for rule in store.load_rules()}

        self.assertEqual(added_again, 1)
        self.assertTrue(rules["501"].allow_reschedule_target)
        self.assertTrue(rules["501"].allow_gap_offer)
        self.assertEqual(rules["501"].review_status, REVIEWED)
        self.assertEqual(rules["501"].name, "Стрижка женская")
        self.assertFalse(rules["777"].allow_reschedule_target)
        self.assertFalse(rules["777"].allow_gap_offer)
        self.assertEqual(rules["777"].review_status, REVIEW_REQUIRED)

    def test_invalid_review_status_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = build_store(Path(directory) / "rules.sqlite3")
            store.sync_catalog_services([("501", "Стрижка")])
            with self.assertRaises(ServiceRulesError):
                store.save_rules(
                    [
                        ServiceRule(
                            service_id="501",
                            review_status="Неизвестно",
                        )
                    ]
                )
            rules = store.load_rules()

        self.assertEqual(rules[0].review_status, REVIEW_REQUIRED)

    def test_timings_rows_are_not_stored_in_rules_table(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rules.sqlite3"
            store = build_store(path)
            store.sync_catalog_services(
                [("900", "Педикюр"), ("900", "Педикюр")]
            )
            connection = sqlite3.connect(path)
            rows = connection.execute(
                "SELECT service_id FROM service_rules"
            ).fetchall()
            connection.close()

        self.assertEqual(rows, [("900",)])


if __name__ == "__main__":
    unittest.main()
