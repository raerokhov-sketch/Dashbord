"""Per-client, per-service-group master preferences."""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from dashboard.client_history import (
    VISITED_ATTENDANCE,
    _is_cancelled,
    _not_after_now,
    _record_datetime,
)
from dashboard.service_timings import normalize_identifier


SERVICE_GROUPS = (
    "Стрижки",
    "Простое окрашивание",
    "Сложное окрашивание",
    "Ногтевой сервис",
    "Косметология",
)

DEFAULT_RULES = {
    "recent_visit_count": 3,
    "minimum_visits": 5,
    "minimum_share": 0.8,
}


class ClientPreferencesError(Exception):
    """Raised when persisted master-preference settings are invalid."""


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "rules": dict(DEFAULT_RULES),
        "manual_decisions": [],
        "updated_at": None,
    }


def load_client_preferences(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _default_state()
    try:
        with path.open(encoding="utf-8") as preferences_file:
            state = json.load(preferences_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise ClientPreferencesError(f"Не удалось прочитать настройки предпочтений: {exc}") from exc
    if not isinstance(state, dict) or not isinstance(state.get("manual_decisions", []), list):
        raise ClientPreferencesError("Файл настроек предпочтений имеет неверный формат.")
    rules = state.get("rules", {})
    if not isinstance(rules, dict):
        raise ClientPreferencesError("Правила предпочтений имеют неверный формат.")
    normalized_rules = {**DEFAULT_RULES, **rules}
    try:
        normalized_rules["recent_visit_count"] = int(normalized_rules["recent_visit_count"])
        normalized_rules["minimum_visits"] = int(normalized_rules["minimum_visits"])
        normalized_rules["minimum_share"] = float(normalized_rules["minimum_share"])
    except (TypeError, ValueError) as exc:
        raise ClientPreferencesError("Правила предпочтений должны быть числовыми.") from exc
    if (
        normalized_rules["recent_visit_count"] < 1
        or normalized_rules["recent_visit_count"] > 20
        or normalized_rules["minimum_visits"] < 2
        or normalized_rules["minimum_visits"] > 100
        or not math.isfinite(normalized_rules["minimum_share"])
        or not 0.5 < normalized_rules["minimum_share"] <= 1
    ):
        raise ClientPreferencesError("Значения правил предпочтений вне допустимых границ.")
    normalized_manual: list[dict[str, Any]] = []
    for decision in state.get("manual_decisions", []):
        if not isinstance(decision, dict):
            raise ClientPreferencesError("Ручное правило предпочтений имеет неверный формат.")
        company = normalize_identifier(decision.get("company_id"))
        client = normalize_identifier(decision.get("client_id"))
        group = _normalize_group(decision.get("service_group"))
        denied = decision.get("denied_master_ids", [])
        if (
            company is None
            or client is None
            or group is None
            or not isinstance(denied, list)
        ):
            raise ClientPreferencesError("Ручное правило предпочтений имеет неверные поля.")
        preferred = normalize_identifier(decision.get("preferred_master_id"))
        denied_ids = sorted(
            {
                normalized
                for value in denied
                if (normalized := normalize_identifier(value)) is not None
            }
        )
        normalized_manual.append(
            {
                "company_id": company,
                "client_id": client,
                "service_group": group,
                "preferred_master_id": preferred,
                "denied_master_ids": denied_ids,
                "allow_any_master": decision.get("allow_any_master") is True,
            }
        )
    state["manual_decisions"] = normalized_manual
    state["rules"] = normalized_rules
    state.setdefault("schema_version", 1)
    state.setdefault("updated_at", None)
    return state


def save_client_preferences(path: Path, state: dict[str, Any]) -> None:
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
        raise ClientPreferencesError(f"Не удалось сохранить настройки предпочтений: {exc}") from exc


def save_preference_rules(
    path: Path,
    *,
    recent_visit_count: int,
    minimum_visits: int,
    minimum_share: float,
) -> dict[str, Any]:
    if (
        recent_visit_count < 1
        or recent_visit_count > 20
        or minimum_visits < 2
        or minimum_visits > 100
        or not math.isfinite(minimum_share)
        or not 0.5 < minimum_share <= 1
    ):
        raise ValueError("Недопустимые пороги определения привязанности.")
    state = load_client_preferences(path)
    state["rules"] = {
        "recent_visit_count": recent_visit_count,
        "minimum_visits": minimum_visits,
        "minimum_share": minimum_share,
    }
    state["updated_at"] = datetime.now().astimezone().isoformat()
    save_client_preferences(path, state)
    return state


def update_manual_decision(
    path: Path,
    *,
    company_id: str,
    client_id: str,
    service_group: str,
    mode: str,
    master_id: str | None = None,
) -> dict[str, Any]:
    company = normalize_identifier(company_id)
    client = normalize_identifier(client_id)
    group = _normalize_group(service_group)
    if company is None or client is None or group is None:
        raise ValueError("Для ручного правила нужны филиал, ID клиента и группа услуг.")
    if mode not in {"preferred", "deny", "any", "clear"}:
        raise ValueError("Неизвестный тип ручного правила.")
    normalized_master = normalize_identifier(master_id)
    if mode in {"preferred", "deny"} and normalized_master is None:
        raise ValueError("Для предпочтения или запрета укажите ID мастера.")

    state = load_client_preferences(path)
    rules = [
        item
        for item in state["manual_decisions"]
        if not (
            isinstance(item, dict)
            and normalize_identifier(item.get("company_id")) == company
            and normalize_identifier(item.get("client_id")) == client
            and _normalize_group(item.get("service_group")) == group
        )
    ]
    if mode != "clear":
        prior = next(
            (
                item
                for item in state["manual_decisions"]
                if isinstance(item, dict)
                and normalize_identifier(item.get("company_id")) == company
                and normalize_identifier(item.get("client_id")) == client
                and _normalize_group(item.get("service_group")) == group
            ),
            {},
        )
        decision = {
            "company_id": company,
            "client_id": client,
            "service_group": group,
            "preferred_master_id": prior.get("preferred_master_id"),
            "denied_master_ids": list(prior.get("denied_master_ids", [])),
            "allow_any_master": bool(prior.get("allow_any_master", False)),
        }
        if mode == "preferred":
            decision["preferred_master_id"] = normalized_master
            decision["allow_any_master"] = False
        elif mode == "deny":
            denied_ids = {
                normalized
                for value in decision["denied_master_ids"]
                if (normalized := normalize_identifier(value)) is not None
            }
            denied_ids.add(normalized_master)
            decision["denied_master_ids"] = sorted(denied_ids)
        elif mode == "any":
            decision["allow_any_master"] = True
            decision["preferred_master_id"] = None
        rules.append(decision)

    state["manual_decisions"] = rules
    state["updated_at"] = datetime.now().astimezone().isoformat()
    save_client_preferences(path, state)
    return state


def _normalize_group(value: Any) -> str | None:
    if value is None:
        return None
    normalized = " ".join(str(value).strip().casefold().split())
    aliases = {
        "стрижка": "Стрижки",
        "стрижки": "Стрижки",
        "простое окрашивание": "Простое окрашивание",
        "сложное окрашивание": "Сложное окрашивание",
        "ногтевой сервис": "Ногтевой сервис",
        "ногтевые услуги": "Ногтевой сервис",
        "маникюр": "Ногтевой сервис",
        "педикюр": "Ногтевой сервис",
        "косметология": "Косметология",
    }
    return aliases.get(normalized)


def _is_successful_visit(record: dict[str, Any], now: datetime) -> bool:
    visit_time = _record_datetime(record)
    if (
        visit_time is None
        or not _not_after_now(visit_time, now)
        or record.get("attendance") != VISITED_ATTENDANCE
        or record.get("deleted")
        or _is_cancelled({"status": record.get("status")})
    ):
        return False
    return True


def _manual_map(manual_decisions: list[dict[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    result = {}
    for decision in manual_decisions:
        if not isinstance(decision, dict):
            continue
        company = normalize_identifier(decision.get("company_id"))
        client = normalize_identifier(decision.get("client_id"))
        group = _normalize_group(decision.get("service_group"))
        if company is not None and client is not None and group is not None:
            result[(company, client, group)] = decision
    return result


def build_master_preferences(
    records: list[dict[str, Any]],
    history_complete_by_company: dict[str, bool],
    manual_decisions: list[dict[str, Any]] | None = None,
    rules: dict[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    reference_time = now or datetime.now().astimezone()
    active_rules = {**DEFAULT_RULES, **(rules or {})}
    recent_count = int(active_rules["recent_visit_count"])
    minimum_visits = int(active_rules["minimum_visits"])
    minimum_share = float(active_rules["minimum_share"])
    manual = _manual_map(manual_decisions or [])
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}

    for record in records:
        if not _is_successful_visit(record, reference_time):
            continue
        company = normalize_identifier(record.get("company_id"))
        client = normalize_identifier(record.get("client_id"))
        record_id = normalize_identifier(record.get("record_id"))
        raw_staff_id = record.get("master_id")
        if raw_staff_id is None:
            raw_staff_id = record.get("staff_id")
        staff_id = normalize_identifier(raw_staff_id)
        if company is None or client is None or record_id is None:
            continue
        staff_name = str(
            record.get("master_name")
            or record.get("staff_name")
            or staff_id
            or "Мастер не указан"
        )
        visit_time = _record_datetime(record)
        if visit_time is None:
            continue
        groups_in_visit = {
            normalized_group
            for service in record.get("services", [])
            if isinstance(service, dict)
            and (normalized_group := _normalize_group(service.get("service_group"))) is not None
        }
        for service_group in groups_in_visit:
            key = (company, client, service_group)
            group = groups.setdefault(
                key,
                {
                    "visits": {},
                    "client_name": str(record.get("client_name") or ""),
                },
            )
            group["visits"].setdefault(
                record_id,
                {
                    "record_id": record_id,
                    "starts_at": visit_time,
                    "master_id": staff_id,
                    "master_name": staff_name,
                },
            )

    all_keys = set(groups) | set(manual)
    results = []
    for company, client, service_group in sorted(all_keys):
        group_data = groups.get(
            (company, client, service_group),
            {"visits": {}, "client_name": ""},
        )
        visits = sorted(
            group_data["visits"].values(),
            key=lambda visit: (visit["starts_at"], visit["record_id"]),
        )
        distribution: dict[str, dict[str, Any]] = {}
        for visit in visits:
            master = distribution.setdefault(
                visit["master_id"],
                {"master_id": visit["master_id"], "master_name": visit["master_name"], "visit_count": 0},
            )
            master["visit_count"] += 1
            master["master_name"] = visit["master_name"]
        distribution_rows = sorted(
            distribution.values(),
            key=lambda item: (-item["visit_count"], item["master_id"]),
        )
        history_complete = history_complete_by_company.get(company) is True
        recent = visits[-recent_count:]
        recent_master_ids = list(
            dict.fromkeys(
                visit["master_id"]
                for visit in reversed(recent)
                if visit["master_id"] is not None
            )
        )
        recent_master_names = list(dict.fromkeys(
            visit["master_name"] for visit in reversed(recent)
        ))
        visit_count = len(visits)
        manual_rule = manual.get((company, client, service_group), {})
        preferred_master_id = normalize_identifier(manual_rule.get("preferred_master_id"))
        denied_master_ids = sorted(
            {
                normalized
                for value in manual_rule.get("denied_master_ids", [])
                if (normalized := normalize_identifier(value)) is not None
            }
        )
        allow_any_master = bool(manual_rule.get("allow_any_master", False))
        affinity_master_id: str | None = None
        affinity_reason: str | None = None
        if (
            history_complete
            and len(recent) >= recent_count
            and len({visit["master_id"] for visit in recent}) == 1
        ):
            affinity_master_id = recent[0]["master_id"]
            affinity_reason = f"последние {recent_count} визита в группе у одного мастера"
        elif history_complete and visit_count >= minimum_visits and distribution_rows:
            top = distribution_rows[0]
            if top["visit_count"] / visit_count >= minimum_share:
                affinity_master_id = top["master_id"]
                affinity_reason = (
                    f"{top['visit_count']} из {visit_count} визитов "
                    f"({top['visit_count'] / visit_count:.0%}) у одного мастера"
                )

        if preferred_master_id is not None:
            if preferred_master_id in denied_master_ids:
                status = "blocked"
                candidates: list[str] = []
                reason = "предпочитаемый мастер также указан в ручном запрете"
            else:
                status = "manual_preferred"
                candidates = [preferred_master_id]
                reason = "ручное предпочтение клиента"
        elif allow_any_master:
            status = "any_master"
            candidates = []
            reason = "вручную разрешён любой мастер"
        elif affinity_master_id is not None:
            candidates = [] if affinity_master_id in denied_master_ids else [affinity_master_id]
            status = "blocked" if not candidates else "bound"
            reason = (
                "привязанный мастер запрещён вручную"
                if not candidates
                else affinity_reason or "историческая привязанность"
            )
        elif not history_complete:
            status = "unknown"
            candidates = []
            reason = "полнота истории не подтверждена"
        elif visit_count < 2:
            status = "unknown"
            candidates = []
            reason = "недостаточно визитов для определения предпочтения"
        elif not distribution_rows:
            status = "unknown"
            candidates = []
            reason = "у визитов отсутствуют устойчивые ID мастеров"
        else:
            candidates = [
                item["master_id"]
                for item in distribution_rows
                if item["master_id"] not in denied_master_ids
            ]
            status = "visited_masters" if candidates else "blocked"
            reason = (
                "только мастера, ранее посещавшиеся в этой группе"
                if candidates
                else "все ранее посещавшиеся мастера запрещены вручную"
            )

        results.append(
            {
                "company_id": company,
                "client_id": client,
                "client_name": group_data["client_name"],
                "service_group": service_group,
                "status": status,
                "candidate_master_ids": candidates,
                "allow_any_master": status == "any_master",
                "affinity_master_id": affinity_master_id,
                "reason": reason,
                "visit_count": visit_count,
                "master_distribution": distribution_rows,
                "last_master_ids": recent_master_ids,
                "last_master_names": recent_master_names,
                "history_complete": history_complete,
                "minimum_history_sufficient": history_complete and visit_count >= 2,
                "manual_preferred_master_id": preferred_master_id,
                "denied_master_ids": denied_master_ids,
            }
        )
    return results
