"""Persistent shared rules for services used by dashboard recommendations."""

from __future__ import annotations

import json
import os
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dashboard.service_timings import normalize_identifier


REVIEW_REQUIRED = "Требует проверки"
REVIEWED = "Проверено"
REVIEW_CONFLICT = "Конфликт филиалов"
REVIEW_STATUSES = (REVIEW_REQUIRED, REVIEWED)

PERMISSION_FIELDS = ("allow_reschedule_target", "allow_gap_offer")
LEGACY_RULE_FIELDS = (*PERMISSION_FIELDS, "service_group", "review_status")


class RecommendationCatalogError(Exception):
    """Raised when a complete recommendation service catalog is unavailable."""


def connected_company_ids(raw_value: str | None, default_company_id: Any) -> list[str]:
    configured = raw_value.split(",") if raw_value and raw_value.strip() else [default_company_id]
    company_ids = sorted(
        {
            company_id
            for value in configured
            if (company_id := normalize_identifier(value)) is not None
        }
    )
    if not company_ids:
        raise ValueError("Не заданы филиалы YCLIENTS для синхронизации.")
    return company_ids


def load_recommendation_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"services": [], "conflicts": [], "catalog_updated_at": None}
    try:
        with path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise RecommendationCatalogError(
            f"Не удалось прочитать настройки услуг: {exc}"
        ) from exc
    if not isinstance(state, dict) or not isinstance(state.get("services"), list):
        raise RecommendationCatalogError("Файл настроек услуг имеет неверный формат.")
    if not isinstance(state.get("conflicts", []), list):
        raise RecommendationCatalogError("Список конфликтов правил имеет неверный формат.")
    state.setdefault("conflicts", [])
    state.setdefault("catalog_updated_at", None)
    if any(
        isinstance(service, dict)
        and (
            "company_id" in service
            or "rules_by_company" in service
            or "branch_rules" in service
        )
        for service in state["services"]
    ):
        legacy_services = state["services"]
        migrated_conflicts = _merge_conflicts(
            state["conflicts"],
            legacy_services,
            datetime.now(timezone.utc),
        )
        merged_services = _merge_rules(
            legacy_services,
            _legacy_metadata(legacy_services),
            _utc_iso(datetime.now(timezone.utc)),
        )
        pending_ids = {
            normalize_identifier(conflict.get("service_id"))
            for conflict in migrated_conflicts
            if conflict.get("status") == "pending"
        }
        for service in merged_services:
            if normalize_identifier(service.get("service_id")) in pending_ids:
                service["allow_reschedule_target"] = False
                service["allow_gap_offer"] = False
                service["review_status"] = REVIEW_CONFLICT
        state["services"] = merged_services
        state["conflicts"] = migrated_conflicts
    return state


def save_recommendation_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(state, temporary_file, ensure_ascii=False, allow_nan=False, indent=2)
            temporary_file.write("\n")
        os.replace(temporary_path, path)
    except (OSError, TypeError, ValueError) as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise RecommendationCatalogError(
            f"Не удалось сохранить настройки услуг: {exc}"
        ) from exc


def synchronize_recommendation_services(
    path: Path,
    company_ids: list[str],
    fetch_company_services: Callable[[str], list[dict[str, Any]]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Merge a complete YCLIENTS snapshot without replacing existing rules."""
    normalized_company_ids = sorted(
        {
            company_id
            for value in company_ids
            if (company_id := normalize_identifier(value)) is not None
        }
    )
    if not normalized_company_ids:
        raise ValueError("Не задан филиал для синхронизации каталога услуг.")

    discovered: dict[str, dict[str, Any]] = {}
    try:
        for company_id in normalized_company_ids:
            entries = fetch_company_services(company_id)
            if not isinstance(entries, list):
                raise RecommendationCatalogError(
                    f"Филиал {company_id}: API вернул неполный список услуг."
                )
            for entry in entries:
                if not isinstance(entry, dict):
                    raise RecommendationCatalogError(
                        f"Филиал {company_id}: обнаружена некорректная запись услуги."
                    )
                service_id = normalize_identifier(entry.get("service_id", entry.get("id")))
                if service_id is None:
                    raise RecommendationCatalogError(
                        f"Филиал {company_id}: у услуги отсутствует service_id."
                    )
                service = discovered.setdefault(
                    service_id,
                    {
                        "service_id": service_id,
                        "name": str(entry.get("name") or entry.get("title") or "Услуга"),
                        "name_variants": [],
                        "categories": [],
                        "available_company_ids": [],
                    },
                )
                name = str(entry.get("name") or entry.get("title") or "").strip()
                if name and name != service["name"] and name not in service["name_variants"]:
                    service["name_variants"].append(name)
                category = str(entry.get("category") or entry.get("category_name") or "").strip()
                if category and category not in service["categories"]:
                    service["categories"].append(category)
                if company_id not in service["available_company_ids"]:
                    service["available_company_ids"].append(company_id)
    except RecommendationCatalogError:
        raise

    state = load_recommendation_state(path)
    sync_time = now or datetime.now(timezone.utc)
    merged = _merge_rules(
        state.get("services", []),
        discovered,
        _utc_iso(sync_time),
    )
    conflicts = _merge_conflicts(
        state.get("conflicts", []),
        state.get("services", []),
        sync_time,
    )
    pending_conflict_ids = {
        normalize_identifier(conflict.get("service_id"))
        for conflict in conflicts
        if conflict.get("status") == "pending"
    }
    for service in merged:
        if normalize_identifier(service.get("service_id")) in pending_conflict_ids:
            service["allow_reschedule_target"] = False
            service["allow_gap_offer"] = False
            service["review_status"] = REVIEW_CONFLICT
    updated = {
        "schema_version": 1,
        "catalog_updated_at": _utc_iso(sync_time),
        "services": merged,
        "conflicts": conflicts,
    }
    save_recommendation_state(path, updated)
    return updated


def update_service_rules(
    path: Path,
    updates: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    state = load_recommendation_state(path)
    indexed = {
        normalize_identifier(service.get("service_id")): service
        for service in state["services"]
        if normalize_identifier(service.get("service_id")) is not None
    }
    pending_conflicts = {
        normalize_identifier(conflict.get("service_id"))
        for conflict in state.get("conflicts", [])
        if isinstance(conflict, dict) and conflict.get("status") == "pending"
    }
    timestamp = _utc_iso(now or datetime.now(timezone.utc))
    for update in updates:
        service_id = normalize_identifier(update.get("service_id"))
        if service_id is None or service_id not in indexed:
            raise RecommendationCatalogError(
                f"Услуга {service_id or '(без ID)'} отсутствует в сохранённом каталоге."
            )
        if service_id in pending_conflicts:
            raise RecommendationCatalogError(
                f"Сначала вручную разрешите конфликт услуги {service_id}."
            )
        service = indexed[service_id]
        if "service_group" in update:
            service["service_group"] = str(update["service_group"] or "").strip()
        for field in PERMISSION_FIELDS:
            if field in update:
                service[field] = bool(update[field])
        if "review_status" in update:
            status = str(update["review_status"])
            if status not in REVIEW_STATUSES:
                raise RecommendationCatalogError(f"Недопустимый статус услуги: {status}")
            service["review_status"] = status
        service["updated_at"] = timestamp

    state["services"] = list(indexed.values())
    save_recommendation_state(path, state)
    return state


def resolve_service_conflict(
    path: Path,
    service_id: Any,
    selected_company_id: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    normalized_service_id = normalize_identifier(service_id)
    normalized_company_id = normalize_identifier(selected_company_id)
    state = load_recommendation_state(path)
    conflict = next(
        (
            item
            for item in state["conflicts"]
            if normalize_identifier(item.get("service_id")) == normalized_service_id
            and item.get("status") == "pending"
        ),
        None,
    )
    if conflict is None or normalized_company_id is None:
        raise RecommendationCatalogError("Ожидающий разрешения конфликт не найден.")
    branch_rules = conflict.get("branch_rules")
    policy = branch_rules.get(normalized_company_id) if isinstance(branch_rules, dict) else None
    if not isinstance(policy, dict):
        raise RecommendationCatalogError("Для выбранного филиала нет сохранённого правила.")
    service = next(
        (
            item
            for item in state["services"]
            if normalize_identifier(item.get("service_id")) == normalized_service_id
        ),
        None,
    )
    if service is None:
        raise RecommendationCatalogError("Услуга конфликта отсутствует в общем каталоге.")
    for field in PERMISSION_FIELDS:
        service[field] = bool(policy.get(field, False))
    service["service_group"] = str(policy.get("service_group") or "")
    service["review_status"] = REVIEW_REQUIRED
    timestamp = _utc_iso(now or datetime.now(timezone.utc))
    service["updated_at"] = timestamp
    conflict["status"] = "resolved"
    conflict["resolved_company_id"] = normalized_company_id
    conflict["updated_at"] = timestamp
    save_recommendation_state(path, state)
    return state


def _merge_rules(
    old_services: list[Any],
    discovered: dict[str, dict[str, Any]],
    synced_at: str,
) -> list[dict[str, Any]]:
    old_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for old in old_services:
        if not isinstance(old, dict):
            continue
        service_id = normalize_identifier(old.get("service_id"))
        if service_id is not None:
            old_by_id[service_id].append(old)

    all_ids = sorted(set(old_by_id) | set(discovered))
    merged = []
    for service_id in all_ids:
        old_rows = old_by_id.get(service_id, [])
        fresh = discovered.get(service_id, {})
        global_rule = next(
            (row for row in old_rows if "company_id" not in row),
            {},
        )
        rule = {
            **fresh,
            "service_id": service_id,
            "service_group": str(global_rule.get("service_group") or ""),
            "allow_reschedule_target": bool(global_rule.get("allow_reschedule_target", False)),
            "allow_gap_offer": bool(global_rule.get("allow_gap_offer", False)),
            "review_status": str(global_rule.get("review_status") or REVIEW_REQUIRED),
            "updated_at": str(global_rule.get("updated_at") or synced_at),
        }
        if not global_rule:
            legacy_policies = _legacy_branch_policies(old_rows)
            unique_policies = {
                tuple(policy.get(field) for field in LEGACY_RULE_FIELDS)
                for policy in legacy_policies.values()
            }
            if len(unique_policies) == 1:
                common_policy = next(iter(legacy_policies.values()))
                for field in LEGACY_RULE_FIELDS:
                    rule[field] = common_policy.get(field, rule[field])
        if not fresh:
            previous = global_rule or (old_rows[0] if old_rows else {})
            for field in ("name", "categories"):
                if field in previous:
                    rule[field] = previous[field]
            rule["available_company_ids"] = []
        rule.setdefault("name", "Услуга")
        rule.setdefault("categories", [])
        rule.setdefault("available_company_ids", [])
        merged.append(rule)
    return merged


def _merge_conflicts(
    existing_conflicts: list[Any],
    old_services: list[Any],
    now: datetime,
) -> list[dict[str, Any]]:
    conflicts = [
        item.copy()
        for item in existing_conflicts
        if isinstance(item, dict)
    ]
    known_pending = {
        normalize_identifier(item.get("service_id"))
        for item in conflicts
        if item.get("status") == "pending"
    }
    branch_policies: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for old in old_services:
        if not isinstance(old, dict):
            continue
        service_id = normalize_identifier(old.get("service_id"))
        if service_id:
            branch_policies[service_id].update(_legacy_branch_policies([old]))

    for service_id, policies in branch_policies.items():
        if service_id in known_pending or len(policies) < 2:
            continue
        unique_policies = {
            tuple(policy.get(field, False) for field in LEGACY_RULE_FIELDS)
            for policy in policies.values()
        }
        if len(unique_policies) < 2:
            continue
        conflicts.append(
            {
                "service_id": service_id,
                "branch_rules": policies,
                "status": "pending",
                "updated_at": _utc_iso(now),
            }
        )
    return conflicts


def _policy(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "allow_reschedule_target": bool(source.get("allow_reschedule_target", False)),
        "allow_gap_offer": bool(source.get("allow_gap_offer", False)),
        "service_group": str(source.get("service_group") or ""),
        "review_status": str(source.get("review_status") or REVIEW_REQUIRED),
    }


def _legacy_branch_policies(
    rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    policies: dict[str, dict[str, Any]] = {}
    for row in rows:
        embedded = row.get("rules_by_company") or row.get("branch_rules")
        if isinstance(embedded, dict):
            for raw_company_id, policy in embedded.items():
                company_id = normalize_identifier(raw_company_id)
                if company_id and isinstance(policy, dict):
                    policies[company_id] = _policy(policy)
        company_id = normalize_identifier(row.get("company_id"))
        if company_id and any(field in row for field in LEGACY_RULE_FIELDS):
            policies[company_id] = _policy(row)
    return policies


def _legacy_metadata(rows: list[Any]) -> dict[str, dict[str, Any]]:
    metadata: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        service_id = normalize_identifier(row.get("service_id"))
        if service_id is None:
            continue
        service = metadata.setdefault(
            service_id,
            {
                "service_id": service_id,
                "name": str(row.get("name") or "Услуга"),
                "categories": [],
                "available_company_ids": [],
            },
        )
        categories = row.get("categories")
        if not isinstance(categories, list):
            categories = []
        for category in categories:
            if category and category not in service["categories"]:
                service["categories"].append(category)
        company_id = normalize_identifier(row.get("company_id"))
        if company_id and company_id not in service["available_company_ids"]:
            service["available_company_ids"].append(company_id)
        available_company_ids = row.get("available_company_ids")
        if not isinstance(available_company_ids, list):
            available_company_ids = []
        for available_company_id in available_company_ids:
            normalized_company_id = normalize_identifier(available_company_id)
            if normalized_company_id and normalized_company_id not in service["available_company_ids"]:
                service["available_company_ids"].append(normalized_company_id)
    return metadata


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()
