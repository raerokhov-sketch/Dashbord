"""Streamlit-экран каталога услуг из существующей выгрузки YCLIENTS."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable

import streamlit as st

from dashboard.service_rules import (
    REVIEWED,
    REVIEW_REQUIRED,
    REVIEW_STATUSES,
    ServiceRule,
    ServiceRulesError,
    ServiceRulesStore,
    default_service_rules_path,
)
from dashboard.services_catalog import (
    NO_DATA,
    ServiceCatalog,
    ServiceCatalogRow,
    ServiceCatalogSourceError,
    default_export_path,
    filter_catalog_rows,
    format_duration,
    format_price,
    format_text,
    format_updated_at,
    read_export_catalog,
)

TIMINGS_TABLE_KEY = "services-catalog-timings"
RULES_TABLE_KEY = "services-catalog-rules-editor"
SAVED_MESSAGE_KEY = "services-catalog-rules-saved"


def render_services_catalog(
    source_path: Path | None = None,
    rules_path: Path | None = None,
) -> None:
    st.subheader("Каталог услуг")
    st.caption(
        "Источник — существующая выгрузка YCLIENTS "
        "(файл export_yclients.py, лист «Услуги и тайминг»). "
        "Данные только читаются: API-запросы и запись в YCLIENTS не выполняются."
    )

    path = source_path or default_export_path()
    try:
        catalog = read_export_catalog(path)
    except ServiceCatalogSourceError as exc:
        st.error(str(exc))
        return

    store = ServiceRulesStore(rules_path or default_service_rules_path())
    try:
        store.sync_catalog_services(
            (row.service_id, row.service_name) for row in catalog.rows
        )
        rules = store.load_rules()
    except ServiceRulesError as exc:
        st.error(str(exc))
        return

    timings_tab, rules_tab = st.tabs(
        ["Тайминги мастеров (только чтение)", "Правила услуг"]
    )
    with timings_tab:
        _render_timings(catalog)
    with rules_tab:
        _render_rules(store, rules)


def _render_timings(catalog: ServiceCatalog) -> None:
    if not catalog.rows:
        st.warning("В выгрузке нет строк услуг.")
        _render_source_caption(catalog)
        return

    search_column, staff_column = st.columns([2, 2])
    query = search_column.text_input(
        "Поиск по названию услуги",
        key="services-catalog-search",
        placeholder="Например, маникюр",
    )
    staff_names = sorted(
        {
            row.staff_name or NO_DATA
            for row in catalog.rows
        },
        key=str.casefold,
    )
    selected_staff = staff_column.selectbox(
        "Мастер",
        ["Все мастера", *staff_names],
        key="services-catalog-staff",
    )

    rows = filter_catalog_rows(catalog.rows, query)
    if selected_staff != "Все мастера":
        rows = [
            row for row in rows
            if (row.staff_name or NO_DATA) == selected_staff
        ]

    _render_source_caption(catalog)
    st.caption(
        f"Показано строк: {len(rows)} из {len(catalog.rows)}. "
        f"«{NO_DATA}» означает, что поле отсутствует в источнике."
    )
    if not rows:
        st.info("Поиск не дал совпадений по названию услуги.")
        return

    st.dataframe(
        [_row_to_display(row) for row in rows],
        width="stretch",
        hide_index=True,
        key=TIMINGS_TABLE_KEY,
        column_config={
            "Услуга": st.column_config.TextColumn(width="large"),
            "service_id": st.column_config.TextColumn(width="small"),
            "Цена": st.column_config.TextColumn(width="small"),
            "Длительность": st.column_config.TextColumn(width="small"),
        },
    )


def _render_rules(store: ServiceRulesStore, rules: list[ServiceRule]) -> None:
    st.caption(
        "Правило задаётся один раз на service_id и действует во всех филиалах "
        "и у всех мастеров. Тайминги мастеров хранятся отдельно и не изменяются. "
        f"Хранилище: {store.path}."
    )
    saved_count = st.session_state.pop(SAVED_MESSAGE_KEY, None)
    if saved_count is not None:
        st.success(f"Правила сохранены. Записей: {saved_count}.")

    if not rules:
        st.info("В каталоге пока нет услуг: правила появятся после чтения выгрузки.")
        return

    search_column, filter_column = st.columns([2, 1])
    query = search_column.text_input(
        "Поиск по названию или ID услуги",
        key="services-catalog-rules-search",
    )
    only_unreviewed = filter_column.checkbox(
        "Только непроверенные",
        key="services-catalog-rules-unreviewed",
    )

    visible = filter_rules(rules, query, only_unreviewed)
    st.caption(f"Показано услуг: {len(visible)} из {len(rules)}.")
    if not visible:
        st.info("По выбранным условиям правил нет.")
        return

    editor_key = _editor_key(visible)
    edited_rows = st.data_editor(
        [_rule_to_display(rule) for rule in visible],
        width="stretch",
        hide_index=True,
        key=editor_key,
        disabled=["service_id", "Услуга"],
        column_config={
            "service_id": st.column_config.TextColumn("service_id", width="small"),
            "Услуга": st.column_config.TextColumn("Услуга", width="large"),
            "Цель переноса": st.column_config.CheckboxColumn(
                "Цель переноса", help="Ради услуги допустим перенос"
            ),
            "Заполнение окна": st.column_config.CheckboxColumn(
                "Заполнение окна", help="Услугу можно предлагать в готовое окно"
            ),
            "Статус": st.column_config.SelectboxColumn(
                "Статус", options=list(REVIEW_STATUSES)
            ),
        },
    )
    if st.button("Сохранить правила", key="services-catalog-rules-save"):
        changes = collect_rule_changes(visible, _records(edited_rows))
        if not changes:
            st.info("Изменений нет.")
            return
        try:
            saved = store.save_rules(changes)
        except ServiceRulesError as exc:
            st.error(str(exc))
            return
        st.session_state[SAVED_MESSAGE_KEY] = saved
        st.rerun()


def filter_rules(
    rules: Iterable[ServiceRule],
    query: str | None,
    only_unreviewed: bool = False,
) -> list[ServiceRule]:
    needle = (query or "").strip().casefold()
    return [
        rule
        for rule in rules
        if (not only_unreviewed or rule.review_status != REVIEWED)
        and (
            not needle
            or needle in rule.service_id.casefold()
            or needle in rule.name.casefold()
        )
    ]


def collect_rule_changes(
    visible: Iterable[ServiceRule],
    edited_rows: Iterable[dict[str, Any]],
) -> list[ServiceRule]:
    """Правила из таблицы, значения которых отличаются от сохранённых."""
    current = {rule.service_id: rule for rule in visible}
    edits: dict[str, ServiceRule] = {}
    for row in edited_rows:
        service_id = str(row.get("service_id", "")).strip()
        rule = current.get(service_id)
        if rule is None:
            continue
        status = str(row.get("Статус") or REVIEW_REQUIRED)
        if status not in REVIEW_STATUSES:
            status = REVIEW_REQUIRED
        edits[service_id] = ServiceRule(
            service_id=service_id,
            name=rule.name,
            allow_reschedule_target=row.get("Цель переноса") is True,
            allow_gap_offer=row.get("Заполнение окна") is True,
            review_status=status,
        )
    return [
        updated
        for service_id, updated in edits.items()
        if updated.allow_reschedule_target
        != current[service_id].allow_reschedule_target
        or updated.allow_gap_offer != current[service_id].allow_gap_offer
        or updated.review_status != current[service_id].review_status
    ]


def _rule_to_display(rule: ServiceRule) -> dict[str, Any]:
    return {
        "service_id": rule.service_id,
        "Услуга": rule.name or NO_DATA,
        "Цель переноса": rule.allow_reschedule_target,
        "Заполнение окна": rule.allow_gap_offer,
        "Статус": rule.review_status,
    }


def _editor_key(visible: Iterable[ServiceRule]) -> str:
    fingerprint = hashlib.sha256(
        "|".join(rule.service_id for rule in visible).encode("utf-8")
    ).hexdigest()[:12]
    return f"{RULES_TABLE_KEY}-{fingerprint}"


def _records(edited_rows: Any) -> list[dict[str, Any]]:
    if hasattr(edited_rows, "to_dict"):
        return list(edited_rows.to_dict("records"))
    return list(edited_rows)


def _render_source_caption(catalog: ServiceCatalog) -> None:
    st.caption(
        f"Источник: {catalog.source_path.name} · лист «{catalog.sheet_name}» · "
        f"обновлён {format_updated_at(catalog.updated_at)}"
    )


def _row_to_display(row: ServiceCatalogRow) -> dict[str, str]:
    return {
        "Услуга": format_text(row.service_name),
        "service_id": format_text(row.service_id),
        "Филиал": (
            f"Филиал {row.company_id}"
            if row.company_id is not None
            else NO_DATA
        ),
        "Мастер": format_text(row.staff_name),
        "Цена": format_price(row.price_min, row.price_max),
        "Длительность": format_duration(row.duration_minutes),
        "Обновлено": format_updated_at(row.updated_at),
    }
