from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dashboard.recommendation_services import (
    REVIEW_REQUIRED,
    RecommendationCatalogError,
    load_recommendation_state,
    resolve_service_conflict,
    synchronize_recommendation_services,
    update_service_rules,
)


class RecommendationServicesTests(unittest.TestCase):
    def test_rules_persist_after_reload_and_survive_catalog_sync(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "settings.json"
            synchronize_recommendation_services(
                path,
                ["101"],
                lambda company_id: [
                    {"service_id": "7", "name": "Стрижка", "category": f"Волосы {company_id}"}
                ],
            )
            update_service_rules(
                path,
                [
                    {
                        "service_id": "7",
                        "service_group": "Стрижки",
                        "allow_reschedule_target": True,
                        "allow_gap_offer": False,
                        "review_status": "Проверено",
                    }
                ],
            )
            restarted_state = load_recommendation_state(path)
            synchronized_again = synchronize_recommendation_services(
                path,
                ["101"],
                lambda company_id: [
                    {"service_id": "7", "name": "Новое название", "category": "Волосы"}
                ]
                if company_id == "101"
                else [],
            )

        service = restarted_state["services"][0]
        after_sync = synchronized_again["services"][0]
        self.assertEqual(service["service_group"], "Стрижки")
        self.assertTrue(service["allow_reschedule_target"])
        self.assertFalse(service["allow_gap_offer"])
        self.assertEqual(after_sync["name"], "Новое название")
        self.assertEqual(after_sync["service_group"], "Стрижки")
        self.assertTrue(after_sync["allow_reschedule_target"])
        self.assertFalse(after_sync["allow_gap_offer"])
        self.assertEqual(after_sync["updated_at"], service["updated_at"])

    def test_union_deduplicates_ids_and_shares_rules_across_companies(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "settings.json"
            state = synchronize_recommendation_services(
                path,
                ["101", "202"],
                lambda company_id: [
                    {
                        "service_id": 7,
                        "name": f"Услуга {company_id}",
                        "category": f"Категория {company_id}",
                    },
                    {"service_id": "8", "name": "Только в одном филиале"}
                ]
                if company_id == "101"
                else [
                    {
                        "service_id": "7",
                        "name": "Общая услуга",
                        "category": "Другая категория",
                    }
                ],
            )

        service = next(item for item in state["services"] if item["service_id"] == "7")
        self.assertEqual(sum(item["service_id"] == "7" for item in state["services"]), 1)
        self.assertEqual(service["available_company_ids"], ["101", "202"])
        self.assertEqual(set(service["categories"]), {"Категория 101", "Другая категория"})
        self.assertFalse(service["allow_reschedule_target"])
        self.assertFalse(service["allow_gap_offer"])
        self.assertEqual(service["review_status"], REVIEW_REQUIRED)

    def test_sync_error_keeps_saved_rules_and_catalog_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "settings.json"
            original = synchronize_recommendation_services(
                path,
                ["101"],
                lambda company_id: [{"service_id": "7", "name": "Услуга"}]
                if company_id == "101"
                else [],
            )
            update_service_rules(path, [{"service_id": "7", "allow_gap_offer": True}])

            def failed_fetch(company_id: str) -> list[dict[str, Any]]:
                raise RecommendationCatalogError(f"offline: {company_id}")

            with self.assertRaises(RecommendationCatalogError):
                synchronize_recommendation_services(path, ["101"], failed_fetch)
            after_failure = load_recommendation_state(path)

        self.assertEqual(after_failure["catalog_updated_at"], original["catalog_updated_at"])
        self.assertTrue(after_failure["services"][0]["allow_gap_offer"])

    def test_partial_multi_branch_sync_does_not_commit_first_branch_result(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "settings.json"
            original = synchronize_recommendation_services(
                path,
                ["101"],
                lambda company_id: [{"service_id": "7", "name": f"Услуга {company_id}"}],
            )

            def partially_failing_fetch(company_id: str) -> list[dict[str, Any]]:
                if company_id == "202":
                    raise RecommendationCatalogError("второй филиал недоступен")
                return []

            with self.assertRaises(RecommendationCatalogError):
                synchronize_recommendation_services(
                    path,
                    ["101", "202"],
                    partially_failing_fetch,
                )
            after_failure = load_recommendation_state(path)

        self.assertEqual(after_failure["catalog_updated_at"], original["catalog_updated_at"])
        self.assertEqual(after_failure["services"][0]["available_company_ids"], ["101"])

    def test_disappeared_service_stays_saved_but_is_marked_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "settings.json"
            synchronize_recommendation_services(
                path,
                ["101"],
                lambda company_id: [{"service_id": "7", "name": "Услуга"}]
                if company_id == "101"
                else [],
            )
            update_service_rules(
                path,
                [
                    {
                        "service_id": "7",
                        "allow_gap_offer": True,
                        "service_group": "Маникюр",
                    }
                ],
            )
            after_sync = synchronize_recommendation_services(
                path,
                ["101"],
                lambda company_id: [] if company_id == "101" else [],
            )

        service = after_sync["services"][0]
        self.assertEqual(service["service_id"], "7")
        self.assertEqual(service["available_company_ids"], [])
        self.assertTrue(service["allow_gap_offer"])
        self.assertEqual(service["service_group"], "Маникюр")

    def test_identical_legacy_branch_rules_can_become_one_shared_rule(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "settings.json"
            path.write_text(
                '{"services": ['
                '{"service_id":"7","company_id":"101","allow_reschedule_target":true,"allow_gap_offer":false,"service_group":"Группа","review_status":"Проверено"},'
                '{"service_id":"7","company_id":"202","allow_reschedule_target":true,"allow_gap_offer":false,"service_group":"Группа","review_status":"Проверено"}'
                '],"conflicts":[]}',
                encoding="utf-8",
            )
            state = synchronize_recommendation_services(
                path,
                ["101", "202"],
                lambda company_id: [{"service_id": "7", "name": "Услуга"}]
                if company_id == "101"
                else [],
            )

        self.assertEqual(state["conflicts"], [])
        service = state["services"][0]
        self.assertTrue(service["allow_reschedule_target"])
        self.assertEqual(service["service_group"], "Группа")

    def test_permission_flags_remain_independent_without_confirmed_schedule_data(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "settings.json"
            synchronize_recommendation_services(
                path,
                ["78021"],
                lambda _: [{"service_id": "50", "name": "Услуга"}],
            )
            state = update_service_rules(
                path,
                [
                    {
                        "service_id": "50",
                        "allow_reschedule_target": False,
                        "allow_gap_offer": True,
                    }
                ],
            )

        service = state["services"][0]
        self.assertFalse(service["allow_reschedule_target"])
        self.assertTrue(service["allow_gap_offer"])

    def test_conflicting_branch_rules_are_exposed_for_manual_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "settings.json"
            path.write_text(
                '{"services": ['
                '{"service_id":"7","company_id":"101","allow_reschedule_target":true,"allow_gap_offer":false},'
                '{"service_id":"7","company_id":"202","allow_reschedule_target":false,"allow_gap_offer":true}'
                '],"conflicts":[]}',
                encoding="utf-8",
            )
            migrated_state = load_recommendation_state(path)
            self.assertEqual(migrated_state["conflicts"][0]["status"], "pending")
            self.assertFalse(migrated_state["services"][0]["allow_reschedule_target"])
            state = synchronize_recommendation_services(
                path,
                ["101", "202"],
                lambda company_id: [{"service_id": "7", "name": "Услуга"}]
                if company_id == "101"
                else [],
                now=datetime(2026, 10, 18, tzinfo=timezone.utc),
            )
            conflict = state["conflicts"][0]
            self.assertEqual(conflict["status"], "pending")
            self.assertFalse(state["services"][0]["allow_reschedule_target"])
            self.assertFalse(state["services"][0]["allow_gap_offer"])

            with self.assertRaises(RecommendationCatalogError):
                update_service_rules(
                    path,
                    [{"service_id": "7", "allow_gap_offer": True}],
                )
            resolved = resolve_service_conflict(path, "7", "202")

        service = resolved["services"][0]
        self.assertFalse(service["allow_reschedule_target"])
        self.assertTrue(service["allow_gap_offer"])
        self.assertEqual(resolved["conflicts"][0]["status"], "resolved")


if __name__ == "__main__":
    unittest.main()
