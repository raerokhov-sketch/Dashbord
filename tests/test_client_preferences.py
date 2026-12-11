from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from dashboard.client_preferences import (
    DEFAULT_RULES,
    build_master_preferences,
    load_client_preferences,
    save_preference_rules,
    update_manual_decision,
)


def _visits(
    masters: list[str],
    group: str = "Стрижки",
    *,
    start_day: int = 1,
) -> list[dict[str, object]]:
    return [
        {
            "company_id": "101",
            "record_id": str(index),
            "client_id": "500",
            "client_name": "Клиент",
            "master_id": master_id,
            "master_name": {"11": "Галина", "22": "Антон"}.get(master_id, master_id),
            "starts_at": f"2026-01-{start_day + index - 1:02d}T10:00:00",
            "attendance": 1,
            "deleted": False,
            "status": "",
            "services": [
                {"service_id": str(index), "service_group": group},
                {"service_id": f"{index}-again", "service_group": group},
            ],
        }
        for index, master_id in enumerate(masters, start=1)
    ]


def _decision(records: list[dict[str, object]], **kwargs: object) -> dict[str, object]:
    decisions = build_master_preferences(
        records,
        {"101": True},
        now=datetime(2026, 3, 1),
        **kwargs,
    )
    return decisions[0]


class ClientPreferencesTests(unittest.TestCase):
    def test_all_haircut_visits_with_galina_do_not_allow_anton(self) -> None:
        decision = _decision(_visits(["11", "11", "11"]))

        self.assertEqual(decision["status"], "bound")
        self.assertEqual(decision["candidate_master_ids"], ["11"])
        self.assertEqual(decision["affinity_master_id"], "11")
        self.assertNotIn("22", decision["candidate_master_ids"])
        self.assertEqual(decision["reason"], "последние 3 визита в группе у одного мастера")

    def test_last_three_haircut_visits_with_galina_bind_after_other_master_before(self) -> None:
        decision = _decision(_visits(["22", "11", "11", "11"]))

        self.assertEqual(decision["status"], "bound")
        self.assertEqual(decision["candidate_master_ids"], ["11"])
        self.assertEqual(decision["last_master_ids"], ["11"])

    def test_one_visit_is_unknown_not_consent_to_any_master(self) -> None:
        decision = _decision(_visits(["11"]))

        self.assertEqual(decision["status"], "unknown")
        self.assertFalse(decision["allow_any_master"])
        self.assertEqual(decision["candidate_master_ids"], [])
        self.assertEqual(decision["reason"], "недостаточно визитов для определения предпочтения")

    def test_hair_and_nail_service_preferences_are_independent(self) -> None:
        records = (
            _visits(["11", "11", "11"], "Стрижки")
            + _visits(["22", "22", "22"], "Ногтевой сервис")
        )

        decisions = build_master_preferences(
            records,
            {"101": True},
            now=datetime(2026, 3, 1),
        )
        by_group = {item["service_group"]: item for item in decisions}

        self.assertEqual(by_group["Стрижки"]["candidate_master_ids"], ["11"])
        self.assertEqual(by_group["Ногтевой сервис"]["candidate_master_ids"], ["22"])
        self.assertNotEqual(
            by_group["Стрижки"]["affinity_master_id"],
            by_group["Ногтевой сервис"]["affinity_master_id"],
        )

    def test_manual_any_master_is_explicit_and_overrides_historical_binding(self) -> None:
        decision = _decision(
            _visits(["11", "11", "11"]),
            manual_decisions=[
                {
                    "company_id": "101",
                    "client_id": "500",
                    "service_group": "Стрижки",
                    "allow_any_master": True,
                }
            ],
        )

        self.assertEqual(decision["status"], "any_master")
        self.assertTrue(decision["allow_any_master"])
        self.assertEqual(decision["candidate_master_ids"], [])
        self.assertEqual(decision["reason"], "вручную разрешён любой мастер")

    def test_five_visit_eighty_percent_rule_binds_to_dominant_master(self) -> None:
        decision = _decision(_visits(["11", "11", "11", "11", "22"]))

        self.assertEqual(decision["status"], "bound")
        self.assertEqual(decision["candidate_master_ids"], ["11"])
        self.assertEqual(decision["reason"], "4 из 5 визитов (80%) у одного мастера")
        self.assertEqual(
            decision["master_distribution"],
            [
                {"master_id": "11", "master_name": "Галина", "visit_count": 4},
                {"master_id": "22", "master_name": "Антон", "visit_count": 1},
            ],
        )

    def test_incomplete_history_is_unknown_and_records_distribution_basis(self) -> None:
        decision = build_master_preferences(
            _visits(["11", "11", "11"]),
            {"101": False},
            now=datetime(2026, 3, 1),
        )[0]

        self.assertEqual(decision["status"], "unknown")
        self.assertFalse(decision["history_complete"])
        self.assertEqual(decision["visit_count"], 3)
        self.assertEqual(decision["last_master_names"], ["Галина"])
        self.assertEqual(decision["master_distribution"][0]["visit_count"], 3)

    def test_visit_without_master_id_counts_but_cannot_create_affinity(self) -> None:
        records = _visits(["11", "11", "11", "11"])
        records[-1]["master_id"] = None
        records[-1]["master_name"] = ""

        decision = _decision(records)

        self.assertEqual(decision["visit_count"], 4)
        self.assertEqual(decision["master_distribution"][0]["visit_count"], 3)
        self.assertEqual(decision["status"], "visited_masters")
        self.assertIsNone(decision["affinity_master_id"])

    def test_manual_preference_and_deny_are_scoped_to_client_and_group(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "client_preferences.json"
            update_manual_decision(
                path,
                company_id="101",
                client_id="500",
                service_group="Стрижки",
                mode="preferred",
                master_id="22",
            )
            update_manual_decision(
                path,
                company_id="101",
                client_id="500",
                service_group="Стрижки",
                mode="deny",
                master_id="11",
            )
            state = load_client_preferences(path)

        decision = _decision(
            _visits(["11", "11", "11"]),
            manual_decisions=state["manual_decisions"],
        )
        self.assertEqual(decision["status"], "manual_preferred")
        self.assertEqual(decision["candidate_master_ids"], ["22"])
        self.assertEqual(decision["denied_master_ids"], ["11"])

    def test_manual_deny_does_not_replace_bound_master_with_another_one(self) -> None:
        decision = _decision(
            _visits(["22", "11", "11", "11"]),
            manual_decisions=[
                {
                    "company_id": "101",
                    "client_id": "500",
                    "service_group": "Стрижки",
                    "denied_master_ids": ["11"],
                }
            ],
        )

        self.assertEqual(decision["status"], "blocked")
        self.assertEqual(decision["candidate_master_ids"], [])
        self.assertEqual(decision["affinity_master_id"], "11")
        self.assertNotIn("22", decision["candidate_master_ids"])

    def test_preference_thresholds_are_persistent_and_validated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "client_preferences.json"
            state = save_preference_rules(
                path,
                recent_visit_count=4,
                minimum_visits=6,
                minimum_share=0.85,
            )
            reloaded = load_client_preferences(path)

        self.assertEqual(
            state["rules"],
            {
                "recent_visit_count": 4,
                "minimum_visits": 6,
                "minimum_share": 0.85,
            },
        )
        self.assertEqual(reloaded["rules"], state["rules"])
        self.assertEqual(DEFAULT_RULES["recent_visit_count"], 3)


if __name__ == "__main__":
    unittest.main()
