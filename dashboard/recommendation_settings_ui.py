"""Streamlit page for shared recommendation service rules."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import streamlit as st
from dotenv import load_dotenv

import export_yclients as yclients
from dashboard.recommendation_services import (
    PERMISSION_FIELDS,
    REVIEW_CONFLICT,
    REVIEW_REQUIRED,
    REVIEW_STATUSES,
    RecommendationCatalogError,
    connected_company_ids,
    load_recommendation_state,
    resolve_service_conflict,
    synchronize_recommendation_services,
    update_service_rules,
)
from dashboard.yclients_data import fetch_recommendation_services


ROOT = Path(__file__).resolve().parents[1]
RECOMMENDATION_STATE_PATH = ROOT / "dashboard" / ".data" / "recommendation_services.json"
EDITABLE_TO_FIELD = {
    "Группа": "service_group",
    "Цель переноса": "allow_reschedule_target",
    "Заполнение окна": "allow_gap_offer",
    "Статус": "review_status",
}


def load_recommendation_rules() -> dict[str, dict[str, Any]]:
    state = load_recommendation_state(RECOMMENDATION_STATE_PATH)
    return {
        str(service["service_id"]): service
        for service in state["services"]
        if isinstance(service, dict) and service.get("service_id") is not None
    }


def render_recommendation_settings() -> None:
    load_dotenv(ROOT / ".env")
    try:
        company_ids = connected_company_ids(
            os.getenv("YCLIENTS_COMPANY_IDS"),
            yclients.COMPANY_ID,
        )
        state = load_recommendation_state(RECOMMENDATION_STATE_PATH)
    except (ValueError, RecommendationCatalogError) as exc:
        st.error(str(exc))
        return

    st.title("Настройки")
    st.subheader("Услуги для рекомендаций")
    st.caption(
        "Правила общие для service_id во всех филиалах. Доступность, цена и тайминг "
        "проверяются отдельно по филиалу и мастеру."
    )
    st.write(f"Подключённые филиалы: {', '.join(company_ids)}")

    last_sync = state.get("catalog_updated_at")
    if last_sync:
        st.caption(f"Последняя полная синхронизация каталога: {last_sync}")
    if st.button("Обновить список услуг из YCLIENTS", type="primary"):
        try:
            with st.spinner("Загружаю каталог услуг подключённых филиалов…"):
                synchronize_recommendation_services(
                    RECOMMENDATION_STATE_PATH,
                    company_ids,
                    fetch_recommendation_services,
                )
        except RecommendationCatalogError as exc:
            st.error(f"Синхронизация не завершена. Сохранённые правила не изменены: {exc}")
        else:
            st.success("Каталог услуг обновлён; сохранённые правила сохранены.")
            st.rerun()

    state = load_recommendation_state(RECOMMENDATION_STATE_PATH)
    rules = state["services"]
    _render_conflicts(state)
    if not rules:
        st.info("Каталог услуг пока пуст. Обновите список из YCLIENTS.")
        return

    search = st.text_input("Поиск по названию или ID")
    categories = sorted(
        {
            category
            for service in rules
            for category in service.get("categories", [])
            if category
        }
    )
    groups = sorted(
        {
            str(service.get("service_group") or "").strip()
            for service in rules
            if str(service.get("service_group") or "").strip()
        }
    )
    first, second, third = st.columns(3)
    selected_categories = first.multiselect("Категория YCLIENTS", categories)
    selected_group = second.selectbox(
        "Группа услуг",
        ["Все группы", "Без группы", *groups],
    )
    only_unreviewed = third.checkbox("Только непроверенные")

    filtered = [
        service
        for service in rules
        if (
            not search
            or search.casefold() in str(service.get("name", "")).casefold()
            or search.casefold() in str(service.get("service_id", "")).casefold()
        )
        and (
            not selected_categories
            or set(service.get("categories", [])) & set(selected_categories)
        )
        and (
            selected_group == "Все группы"
            or (
                not str(service.get("service_group") or "").strip()
                if selected_group == "Без группы"
                else str(service.get("service_group") or "").strip() == selected_group
            )
        )
        and (not only_unreviewed or service.get("review_status") != "Проверено")
    ]
    if not filtered:
        st.info("Услуги по выбранным фильтрам не найдены.")
        return

    display_rows = [
        {
            "Выбрано": False,
            "ID услуги": service["service_id"],
            "Услуга": service.get("name", "Услуга"),
            "Категории": ", ".join(service.get("categories", [])),
            "Филиалы": ", ".join(service.get("available_company_ids", [])) or "Недоступна",
            "Группа": service.get("service_group", ""),
            "Цель переноса": service.get("allow_reschedule_target", False),
            "Заполнение окна": service.get("allow_gap_offer", False),
            "Статус": service.get("review_status", REVIEW_REQUIRED),
            "Обновлено": service.get("updated_at", ""),
        }
        for service in filtered
    ]
    visible_ids = "|".join(str(service["service_id"]) for service in filtered)
    editor_fingerprint = hashlib.sha256(
        f"{state.get('catalog_updated_at')}|{visible_ids}".encode("utf-8")
    ).hexdigest()[:12]
    edited_rows = st.data_editor(
        display_rows,
        key=f"recommendation_services_editor_{editor_fingerprint}",
        use_container_width=True,
        hide_index=True,
        disabled=["ID услуги", "Услуга", "Категории", "Филиалы", "Обновлено"],
        column_config={
            "Выбрано": st.column_config.CheckboxColumn("Выбрано"),
            "ID услуги": st.column_config.TextColumn("ID услуги"),
            "Услуга": st.column_config.TextColumn("Услуга"),
            "Категории": st.column_config.TextColumn("Категории"),
            "Филиалы": st.column_config.TextColumn("Филиалы"),
            "Обновлено": st.column_config.TextColumn("Обновлено"),
            "Группа": st.column_config.TextColumn("Группа"),
            "Цель переноса": st.column_config.CheckboxColumn("Цель переноса"),
            "Заполнение окна": st.column_config.CheckboxColumn("Заполнение окна"),
            "Статус": st.column_config.SelectboxColumn(
                "Статус",
                options=[*REVIEW_STATUSES, REVIEW_CONFLICT],
            ),
        },
    )
    edited_records = _records(edited_rows)
    if st.button("Сохранить изменения"):
        try:
            _save_edited_rows(edited_records)
        except RecommendationCatalogError as exc:
            st.error(str(exc))
        else:
            st.success("Изменения сохранены.")
            st.rerun()

    st.markdown("#### Массовое изменение")
    selected_ids = [
        str(row["ID услуги"])
        for row in edited_records
        if row.get("Выбрано")
    ]
    if not selected_ids:
        st.caption("Отметьте услуги флажком «Выбрано» в таблице.")
        return
    st.caption(f"Выбрано услуг: {len(selected_ids)}")
    fields = st.multiselect(
        "Какие поля применить к выбранным услугам",
        ["Группа", "Цель переноса", "Заполнение окна", "Статус"],
        key="recommendation_bulk_fields",
    )
    updates: dict[str, Any] = {}
    if "Группа" in fields:
        updates["service_group"] = st.text_input(
            "Общая группа",
            key="recommendation_bulk_group",
        )
    for label, field in (
        ("Цель переноса", "allow_reschedule_target"),
        ("Заполнение окна", "allow_gap_offer"),
    ):
        if label in fields:
            choice = st.selectbox(
                f"Массовое значение: {label}",
                ["Не менять", "Разрешить", "Запретить"],
                key=f"recommendation_bulk_{field}",
            )
            if choice != "Не менять":
                updates[field] = choice == "Разрешить"
    if "Статус" in fields:
        updates["review_status"] = st.selectbox(
            "Массовый статус",
            REVIEW_STATUSES,
            key="recommendation_bulk_review_status",
        )
    if st.button("Применить к выбранным"):
        if not fields:
            st.warning("Выберите хотя бы одно поле для изменения.")
        elif not updates:
            st.warning("Задайте новое значение хотя бы для одного выбранного поля.")
        else:
            try:
                update_service_rules(
                    RECOMMENDATION_STATE_PATH,
                    [
                        {"service_id": service_id, **updates}
                        for service_id in selected_ids
                    ],
                )
            except RecommendationCatalogError as exc:
                st.error(str(exc))
            else:
                st.success("Массовые изменения сохранены.")
                st.rerun()


def _render_conflicts(state: dict[str, Any]) -> None:
    conflicts = [
        conflict
        for conflict in state.get("conflicts", [])
        if isinstance(conflict, dict) and conflict.get("status") == "pending"
    ]
    if not conflicts:
        return
    services_by_id = {
        str(service.get("service_id")): service
        for service in state["services"]
        if isinstance(service, dict)
    }
    st.warning("Найдены конфликтующие правила филиалов. Выберите правило вручную.")
    for conflict in conflicts:
        service_id = str(conflict.get("service_id", ""))
        service = services_by_id.get(service_id, {})
        branch_rules = conflict.get("branch_rules", {})
        if not isinstance(branch_rules, dict) or not branch_rules:
            st.error(f"Конфликт услуги {service_id} не содержит вариантов правил.")
            continue
        st.markdown(f"**{service.get('name', 'Услуга')} · ID {service_id}**")
        st.dataframe(
            [
                {
                    "Филиал": company_id,
                    "Группа": policy.get("service_group", ""),
                    "Цель переноса": policy.get("allow_reschedule_target", False),
                    "Заполнение окна": policy.get("allow_gap_offer", False),
                    "Статус": policy.get("review_status", REVIEW_REQUIRED),
                }
                for company_id, policy in branch_rules.items()
            ],
            use_container_width=True,
            hide_index=True,
        )
        selected_company_id = st.selectbox(
            f"Правило для общей настройки услуги {service_id}",
            list(branch_rules),
            key=f"recommendation_conflict_company_{service_id}",
        )
        if st.button(
            "Выбрать это правило",
            key=f"recommendation_conflict_resolve_{service_id}",
        ):
            try:
                resolve_service_conflict(
                    RECOMMENDATION_STATE_PATH,
                    service_id,
                    selected_company_id,
                )
            except RecommendationCatalogError as exc:
                st.error(str(exc))
            else:
                st.success(f"Конфликт услуги {service_id} разрешён.")
                st.rerun()


def _records(value: Any) -> list[dict[str, Any]]:
    if hasattr(value, "to_dict"):
        return value.to_dict(orient="records")
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    return []


def _save_edited_rows(rows: list[dict[str, Any]]) -> None:
    state = load_recommendation_state(RECOMMENDATION_STATE_PATH)
    pending_conflicts = {
        str(conflict.get("service_id"))
        for conflict in state.get("conflicts", [])
        if isinstance(conflict, dict) and conflict.get("status") == "pending"
    }
    updates = []
    services_by_id = {
        str(service.get("service_id")): service
        for service in state["services"]
        if isinstance(service, dict)
    }
    for row in rows:
        service_id = str(row.get("ID услуги", ""))
        current = services_by_id.get(service_id)
        if current is None:
            raise RecommendationCatalogError(f"Услуга {service_id} больше не найдена.")
        changed = any(
            row.get(label) != _display_value(label, current)
            for label in EDITABLE_TO_FIELD
        )
        if not changed:
            continue
        if service_id in pending_conflicts:
            raise RecommendationCatalogError(
                f"Сначала вручную разрешите конфликт услуги {service_id}."
            )
        updates.append(
            {
                "service_id": service_id,
                "service_group": row.get("Группа", ""),
                "allow_reschedule_target": row.get("Цель переноса", False),
                "allow_gap_offer": row.get("Заполнение окна", False),
                "review_status": row.get("Статус", REVIEW_REQUIRED),
            }
        )
    update_service_rules(RECOMMENDATION_STATE_PATH, updates)


def _display_value(label: str, service: dict[str, Any]) -> Any:
    field = EDITABLE_TO_FIELD[label]
    default = REVIEW_REQUIRED if field == "review_status" else (
        False if field in PERMISSION_FIELDS else ""
    )
    return service.get(field, default)
