"""Streamlit view for locally cached client visit history."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import streamlit as st
from dotenv import load_dotenv

import export_yclients as yclients
from dashboard.client_history import (
    ClientHistoryError,
    future_days_from_env,
    history_months_from_env,
    load_client_history,
    refresh_local_profiles,
    save_client_history,
    selected_period,
    service_groups_from_catalog,
    sync_client_history,
)
from dashboard.client_invites import (
    ClientInvitesError,
    build_invitation_candidates,
    load_client_invites,
    record_contact_event,
    save_invite_settings,
    save_invitation_results,
)
from dashboard.client_preferences import (
    SERVICE_GROUPS,
    ClientPreferencesError,
    build_master_preferences,
    load_client_preferences,
    save_preference_rules,
    update_manual_decision,
)
from dashboard.recommendation_services import (
    RecommendationCatalogError,
    load_recommendation_state,
)
from dashboard.yclients_data import (
    configured_company_ids,
    create_history_records_fetcher,
    fetch_company_timezones,
)


ROOT = Path(__file__).resolve().parents[1]
HISTORY_PATH = ROOT / "dashboard" / ".data" / "client_history.json"
PREFERENCES_PATH = ROOT / "dashboard" / ".data" / "client_preferences.json"
INVITES_PATH = ROOT / "dashboard" / ".data" / "client_invites.json"
RECOMMENDATION_STATE_PATH = (
    ROOT / "dashboard" / ".data" / "recommendation_services.json"
)


def _profile_rows(profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for profile in profiles:
        groups = profile.get("groups", [])
        preference_text = "; ".join(
            f"{item['service_group']} — {item['visit_count']} виз. "
            f"(интервал: {item['average_interval_days']} дн.)"
            if item.get("average_interval_days") is not None
            else f"{item['service_group']} — {item['visit_count']} виз."
            for item in groups
        )
        rows.append(
            {
                "Филиал": profile["company_id"],
                "ID клиента": profile["client_id"],
                "Клиент": profile.get("client_name") or "Имя не указано",
                "Состоявшихся визитов": profile["visit_count"],
                "Последний визит": profile.get("last_visit"),
                "Группы услуг": preference_text or "Нет классифицированных услуг",
            }
        )
    return rows


def _future_rows(bookings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "Филиал": booking["company_id"],
            "ID записи": booking["record_id"],
            "ID клиента": booking.get("client_id"),
            "Клиент": booking.get("client_name") or "Имя не указано",
            "Начало": booking["starts_at"],
            "Услуги": ", ".join(
                service["name"] for service in booking.get("services", [])
            ),
        }
        for booking in bookings
    ]


def _preference_rows(decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for decision in decisions:
        distribution = ", ".join(
            f"{master['master_name']} (ID {master['master_id']}): "
            f"{master['visit_count']}"
            for master in decision["master_distribution"]
        )
        if decision["status"] == "any_master":
            excluded = decision["denied_master_ids"]
            eligible = (
                f"Любой мастер, кроме ID {', '.join(excluded)} (ручное разрешение)"
                if excluded
                else "Любой мастер (ручное разрешение)"
            )
        elif decision["status"] == "unknown":
            eligible = "Не определено"
        elif decision["status"] == "blocked":
            eligible = "Нет разрешённых мастеров"
        else:
            eligible = ", ".join(
                f"{item['master_name']} (ID {item['master_id']})"
                for item in decision["master_distribution"]
                if item["master_id"] in decision["candidate_master_ids"]
            )
            if decision["status"] == "manual_preferred":
                eligible = f"Ручной выбор: {decision['candidate_master_ids'][0]}"
        rows.append(
            {
                "Филиал": decision["company_id"],
                "ID клиента": decision["client_id"],
                "Клиент": decision["client_name"] or "Имя не указано",
                "Группа": decision["service_group"],
                "Решение": decision["status"],
                "Можно предлагать": eligible,
                "Визитов": decision["visit_count"],
                "Распределение по мастерам": distribution or "нет данных",
                "Последние мастера": ", ".join(decision["last_master_names"]) or "нет",
                "История полная": decision["history_complete"],
                "Основание": decision["reason"],
            }
        )
    return rows


def _render_preference_settings(
    history_state: dict[str, Any],
    preference_state: dict[str, Any],
) -> None:
    with st.expander("Настройки предпочтений мастеров"):
        st.caption(
            "Правила применяются независимо для каждой группы. При привязанности "
            "к мастеру загрузка или отсутствие не разрешают замену."
        )
        rules = preference_state["rules"]
        with st.form("client_master_preference_thresholds"):
            recent_visit_count = st.number_input(
                "Последние последовательные визиты у одного мастера",
                min_value=1,
                max_value=20,
                value=rules["recent_visit_count"],
            )
            minimum_visits = st.number_input(
                "Минимум визитов для правила доли",
                min_value=2,
                max_value=100,
                value=rules["minimum_visits"],
            )
            minimum_share = st.slider(
                "Минимальная доля визитов одного мастера",
                min_value=0.51,
                max_value=1.0,
                value=rules["minimum_share"],
                step=0.01,
            )
            save_rules = st.form_submit_button("Сохранить правила")
        if save_rules:
            try:
                save_preference_rules(
                    PREFERENCES_PATH,
                    recent_visit_count=int(recent_visit_count),
                    minimum_visits=int(minimum_visits),
                    minimum_share=float(minimum_share),
                )
                st.success("Правила предпочтений сохранены.")
                st.rerun()
            except (ValueError, ClientPreferencesError) as exc:
                st.error(str(exc))

        clients = {}
        for record in history_state.get("records", []):
            company_id = str(record.get("company_id") or "")
            client_id = str(record.get("client_id") or "")
            if company_id and client_id:
                label = (
                    f"{record.get('client_name') or 'Имя не указано'} · "
                    f"ID {client_id} · филиал {company_id}"
                )
                clients[f"{company_id}|{client_id}"] = label
        if clients:
            with st.form("client_manual_master_preference"):
                selected_client = st.selectbox(
                    "Клиент",
                    sorted(clients),
                    format_func=lambda key: clients[key],
                )
                selected_group = st.selectbox("Группа услуг", SERVICE_GROUPS)
                modes = {
                    "Автоматически по истории": "clear",
                    "Предпочесть мастера": "preferred",
                    "Запретить мастера": "deny",
                    "Готов к любому мастеру": "any",
                }
                selected_mode_label = st.selectbox(
                    "Ручное правило",
                    list(modes),
                )
                selected_mode = modes[selected_mode_label]
                master_id = st.text_input(
                    "ID мастера (для предпочтения или запрета)",
                    disabled=selected_mode not in {"preferred", "deny"},
                )
                save_manual = st.form_submit_button("Сохранить ручное правило")
            if save_manual:
                company_id, client_id = selected_client.split("|", 1)
                try:
                    update_manual_decision(
                        PREFERENCES_PATH,
                        company_id=company_id,
                        client_id=client_id,
                        service_group=selected_group,
                        mode=selected_mode,
                        master_id=master_id,
                    )
                    st.success("Ручное правило сохранено.")
                    st.rerun()
                except (ValueError, ClientPreferencesError) as exc:
                    st.error(str(exc))
        manual_rules = preference_state.get("manual_decisions", [])
        if manual_rules:
            st.caption("Сохранённые ручные правила")
            st.dataframe(
                [
                    {
                        "Филиал": rule["company_id"],
                        "ID клиента": rule["client_id"],
                        "Группа": rule["service_group"],
                        "Предпочтительный мастер": rule.get("preferred_master_id") or "",
                        "Запрещённые мастера": ", ".join(rule.get("denied_master_ids", [])),
                        "Любой мастер": rule.get("allow_any_master", False),
                    }
                    for rule in manual_rules
                ],
                use_container_width=True,
                hide_index=True,
            )


def _render_invite_settings(
    history_state: dict[str, Any],
    invite_state: dict[str, Any],
) -> None:
    with st.expander("Настройки актуальности приглашений"):
        settings = invite_state["settings"]
        with st.form("client_invitation_settings"):
            lead_days = st.number_input(
                "Начинать включать за N дней до ожидаемой даты",
                min_value=0,
                max_value=365,
                value=settings["lead_days"],
            )
            exclude_booking_days = st.number_input(
                "Исключать при активной записи сегодня или в следующие N дней",
                min_value=0,
                max_value=365,
                value=settings["exclude_active_booking_days"],
            )
            repeat_contact_days = st.number_input(
                "Минимум дней до повторного приглашения",
                min_value=0,
                max_value=3650,
                value=settings["repeat_contact_days"],
            )
            save_settings = st.form_submit_button("Сохранить настройки приглашений")
        if save_settings:
            try:
                save_invite_settings(
                    INVITES_PATH,
                    lead_days=int(lead_days),
                    exclude_active_booking_days=int(exclude_booking_days),
                    repeat_contact_days=int(repeat_contact_days),
                )
                st.success("Настройки актуальности приглашений сохранены.")
                st.rerun()
            except (ValueError, ClientInvitesError) as exc:
                st.error(str(exc))

        clients = {}
        for record in history_state.get("records", []):
            company_id = str(record.get("company_id") or "")
            client_id = str(record.get("client_id") or "")
            if company_id and client_id:
                clients[f"{company_id}|{client_id}"] = (
                    f"{record.get('client_name') or 'Имя не указано'} · "
                    f"ID {client_id} · филиал {company_id}"
                )
        if clients:
            with st.form("client_contact_event"):
                selected_client = st.selectbox(
                    "Клиент для истории контактов",
                    sorted(clients),
                    format_func=lambda key: clients[key],
                )
                groups = [
                    group
                    for group in SERVICE_GROUPS
                    if any(
                        service.get("service_group") == group
                        for record in history_state.get("records", [])
                        if (
                            str(record.get("company_id")) + "|" + str(record.get("client_id"))
                            == selected_client
                        )
                        for service in record.get("services", [])
                        if isinstance(service, dict)
                    )
                ]
                event_labels = {
                    "Зафиксировать приглашение (ничего не отправляется)": "invitation",
                    "Контакт запрещён": "contact_prohibited",
                    "Клиент отказался": "refused",
                    "Контакт снова разрешён": "contact_allowed",
                    "Начать задачу контакта": "task_started",
                    "Завершить задачу контакта": "task_completed",
                    "Отменить задачу контакта": "task_cancelled",
                }
                event_label = st.selectbox("Событие", list(event_labels))
                event_type = event_labels[event_label]
                selected_group = st.selectbox(
                    "Группа услуги",
                    ["Все группы клиента", *(groups or list(SERVICE_GROUPS))],
                    disabled=event_type in {"contact_prohibited", "refused", "contact_allowed"},
                )
                outcome = st.text_input("Результат контакта (необязательно)")
                note = st.text_input("Примечание (необязательно)")
                save_event = st.form_submit_button("Сохранить событие")
            if save_event:
                company_id, client_id = selected_client.split("|", 1)
                try:
                    record_contact_event(
                        INVITES_PATH,
                        company_id=company_id,
                        client_id=client_id,
                        event_type=event_type,
                        service_group=(
                            None
                            if selected_group == "Все группы клиента"
                            else selected_group
                        ),
                        outcome=outcome,
                        note=note,
                    )
                    st.success("Событие добавлено в историю контактов.")
                    st.rerun()
                except (ValueError, ClientInvitesError) as exc:
                    st.error(str(exc))

        contact_history = invite_state.get("contact_history", [])
        if contact_history:
            st.caption("История контактов сохраняется при каждом пересчёте списка.")
            st.dataframe(
                [
                    {
                        "Дата": event.get("created_at"),
                        "Филиал": event.get("company_id"),
                        "ID клиента": event.get("client_id"),
                        "Группа": event.get("service_group") or "Все группы",
                        "Событие": event.get("event_type"),
                        "Результат": event.get("outcome"),
                        "Примечание": event.get("note"),
                    }
                    for event in reversed(contact_history[-100:])
                ],
                use_container_width=True,
                hide_index=True,
            )


def _invitation_rows(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for candidate in candidates:
        preference = candidate.get("master_preference") or {}
        master_status = preference.get("status", "unknown")
        master_ids = preference.get("candidate_master_ids", [])
        if master_status == "any_master":
            master_text = "Любой мастер — явное разрешение"
        elif master_status == "unknown":
            master_text = "Unknown — согласие на любого не установлено"
        elif master_status == "blocked":
            master_text = "Нет разрешённого мастера"
        else:
            master_text = ", ".join(master_ids) or "нет ID мастера"
        rows.append(
            {
                "Филиал": candidate["company_id"],
                "Клиент": candidate["client_name"] or "Имя не указано",
                "ID клиента": candidate["client_id"],
                "Группа": candidate["service_group"],
                "Статус": candidate["status"],
                "Срок": candidate.get("timing_status", candidate["status"]),
                "Последний визит": candidate.get("last_visit"),
                "Визитов": candidate["visit_count"],
                "Медиана интервала, дн.": candidate.get("interval_days"),
                "Ожидаемая дата": candidate.get("expected_date"),
                "Включать с": candidate.get("candidate_from"),
                "Часовой пояс": candidate.get("timezone") or "не подтверждён",
                "Предпочтение мастера": master_text,
                "Основание": candidate["reason"],
            }
        )
    return rows


def render_client_history() -> None:
    load_dotenv(ROOT / ".env")
    st.subheader("История и профили клиентов")
    st.caption(
        "Загрузка выполняется только по кнопке. Посещения определяются по "
        "подтверждённому attendance = 1; отмены, неявки и будущие записи "
        "не входят в профиль. Приглашения на этом этапе не формируются."
    )

    try:
        history_months = history_months_from_env()
        future_days = future_days_from_env()
        invite_state = load_client_invites(INVITES_PATH)
        exclusion_days = invite_state["settings"]["exclude_active_booking_days"]
        start_date, end_date = selected_period(
            history_months=history_months,
            future_days=max(future_days, exclusion_days),
        )
        company_ids = configured_company_ids()
        catalog = load_recommendation_state(RECOMMENDATION_STATE_PATH)
        has_service_catalog = bool(catalog.get("services"))
        service_groups = service_groups_from_catalog(catalog)
        state = (
            refresh_local_profiles(HISTORY_PATH, service_groups)
            if has_service_catalog
            else load_client_history(HISTORY_PATH)
        )
        preference_state = load_client_preferences(PREFERENCES_PATH)
    except ClientInvitesError as exc:
        st.error(str(exc))
        return
    except (
        ValueError,
        ClientHistoryError,
        ClientPreferencesError,
        RecommendationCatalogError,
    ) as exc:
        st.error(str(exc))
        return

    st.caption(
        f"Период: {start_date:%d.%m.%Y} — {end_date:%d.%m.%Y}. "
        f"История: {history_months} мес.; будущие записи загружаются минимум "
        f"на {max(future_days, exclusion_days)} дн. "
        f"Филиалы: {', '.join(company_ids)}."
    )
    if not has_service_catalog:
        st.warning(
            "Сначала синхронизируйте каталог услуг в Настройки → Услуги для "
            "рекомендаций. История не загружается без общего справочника этапа 3."
        )
    if has_service_catalog and not service_groups:
        st.warning(
            "В общем справочнике этапа 3 пока нет назначенных групп услуг. "
            "История сохранится, но предпочтения по группам будут неполными."
        )

    if st.button(
        "Обновить историю из YCLIENTS",
        type="primary",
        disabled=not has_service_catalog,
    ):
        try:
            with st.spinner("Загружаю все страницы записей выбранного периода…"):
                fetch_records = create_history_records_fetcher()
                timezones = fetch_company_timezones(company_ids)
                state = sync_client_history(
                    HISTORY_PATH,
                    company_ids,
                    start_date,
                    end_date,
                    fetch_records,
                    service_groups,
                    timezone_by_company=timezones,
                )
        except (
            ValueError,
            ClientHistoryError,
            ClientInvitesError,
            RecommendationCatalogError,
        ) as exc:
            st.error(f"История не обновлена; сохранённые данные не изменены: {exc}")
            return
        except yclients.YClientsError as exc:
            st.error(f"История не обновлена; сохранённые данные не изменены: {exc}")
            return
        st.success("История и профили локально обновлены.")

    if not state.get("updated_at"):
        st.info("Локальная история пока не загружена. Нажмите «Обновить историю из YCLIENTS».")
        return

    coverage_by_company = {
        company_id: (
            coverage.get("complete") is True
            and coverage.get("start_date") == start_date.isoformat()
            and coverage.get("end_date") == end_date.isoformat()
        )
        for company_id, coverage in state.get("coverage", {}).items()
        if isinstance(coverage, dict)
    }
    decisions = build_master_preferences(
        state.get("records", []),
        coverage_by_company,
        preference_state.get("manual_decisions", []),
        preference_state["rules"],
    )
    if state.get("master_preferences") != decisions:
        state["master_preferences"] = decisions
        state["master_preferences_updated_at"] = datetime.now(timezone.utc).isoformat()
        save_client_history(HISTORY_PATH, state)

    completeness = "полная" if state.get("complete") else "неполная"
    st.caption(
        f"Полнота последней загрузки: {completeness}. "
        f"Обновлено: {state['updated_at']}."
    )
    for company_id, coverage in sorted(state.get("coverage", {}).items()):
        if not isinstance(coverage, dict):
            continue
        st.caption(
            f"Филиал {company_id}: "
            f"{'полная' if coverage.get('complete') else 'неполная'} история "
            f"{coverage.get('start_date', '—')} — {coverage.get('end_date', '—')}, "
            f"записей получено/сохранено: "
            f"{coverage.get('record_count', 0)}/"
            f"{coverage.get('stored_record_count', coverage.get('record_count', 0))}, "
            f"без ID клиента: {coverage.get('records_without_client_id', 0)}, "
            f"обновлено: {coverage.get('updated_at', '—')}."
        )

    profiles = state.get("profiles", [])
    st.metric("Профилей клиентов", len(profiles))
    if profiles:
        st.dataframe(
            _profile_rows(profiles),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("Нет клиентов с состоявшимися визитами и устойчивым ID клиента.")

    future_bookings = state.get("future_bookings", [])
    with st.expander(f"Будущие активные записи ({len(future_bookings)})"):
        if future_bookings:
            st.dataframe(
                _future_rows(future_bookings),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("Будущих активных записей в локальной истории нет.")

    unclassified_visits = sum(
        1
        for record in state.get("records", [])
        if record.get("attendance") == 1
        and not any(
            service.get("service_group")
            for service in record.get("services", [])
            if isinstance(service, dict)
        )
    )
    if unclassified_visits:
        st.caption(
            f"У состоявшихся визитов без сопоставленной группы услуг: "
            f"{unclassified_visits}. Проверьте общий каталог этапа 3."
        )

    st.subheader("Предпочтения мастеров по группам")
    _render_preference_settings(state, preference_state)
    if decisions:
        st.dataframe(
            _preference_rows(decisions),
            use_container_width=True,
            hide_index=True,
        )
    unknown = [decision for decision in decisions if decision["status"] == "unknown"]
    with st.expander(f"Unknown — требуется проверка ({len(unknown)})"):
        if unknown:
            st.dataframe(
                _preference_rows(unknown),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("Неопределённых предпочтений нет.")

    st.subheader("Актуальность приглашения по группам")
    _render_invite_settings(state, invite_state)
    timezone_by_company = {
        company_id: str(coverage["timezone"])
        for company_id, coverage in state.get("coverage", {}).items()
        if isinstance(coverage, dict) and coverage.get("timezone")
    }
    invite_coverage = {}
    for company_id, coverage in state.get("coverage", {}).items():
        if not isinstance(coverage, dict):
            continue
        invite_coverage[company_id] = {
            **coverage,
            "complete": (
                coverage.get("complete") is True
                and coverage.get("start_date") == start_date.isoformat()
                and coverage.get("end_date") == end_date.isoformat()
            ),
        }
    try:
        candidates = build_invitation_candidates(
            state.get("records", []),
            invite_coverage,
            timezone_by_company,
            invite_state["settings"],
            invite_state.get("contact_history", []),
            decisions,
        )
        invite_state = save_invitation_results(INVITES_PATH, candidates)
    except ClientInvitesError as exc:
        st.error(f"Не удалось рассчитать актуальность приглашений: {exc}")
        return
    active_candidates = [
        item for item in candidates if item["status"] in {"due", "overdue"}
    ]
    overdue_candidates = [
        item for item in candidates if item.get("timing_status") == "overdue"
    ]
    unknown_candidates = [
        item
        for item in candidates
        if item["status"] in {"unknown", "unknown_timezone"}
    ]
    st.caption(
        f"Оценка сроков — предположение по нашей истории; она не означает, "
        f"что клиент не посещал другой салон. Пересчитано: {invite_state['updated_at']}."
    )
    if active_candidates:
        st.markdown("**Кандидаты к приглашению**")
        st.dataframe(
            _invitation_rows(active_candidates),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.info("Кандидатов в текущем временном окне нет.")
    if overdue_candidates:
        with st.expander(
            f"Просроченные, включая исключённые правилами ({len(overdue_candidates)})"
        ):
            st.dataframe(
                _invitation_rows(overdue_candidates),
                use_container_width=True,
                hide_index=True,
            )
    if unknown_candidates:
        with st.expander(f"Недостаточно данных / требуется проверка ({len(unknown_candidates)})"):
            st.dataframe(
                _invitation_rows(unknown_candidates),
                use_container_width=True,
                hide_index=True,
            )
    excluded = [
        item
        for item in candidates
        if item["status"].startswith("excluded_")
    ]
    if excluded:
        with st.expander(f"Исключены правилами ({len(excluded)})"):
            st.dataframe(
                _invitation_rows(excluded),
                use_container_width=True,
                hide_index=True,
            )
