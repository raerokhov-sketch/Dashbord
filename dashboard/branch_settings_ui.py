"""Раздел «Настройки»: часы салона и шаг начала записи по филиалу."""

from __future__ import annotations

import streamlit as st

from dashboard.branch_settings import (
    DEFAULT_DAY_END_MINUTES,
    DEFAULT_DAY_START_MINUTES,
    DEFAULT_SLOT_STEP_MINUTES,
    SLOT_STEP_OPTIONS,
    BranchSettings,
    BranchSettingsError,
    BranchSettingsStore,
    build_settings,
    format_time_of_day,
)


def render_branch_settings(company_ids: list[str]) -> BranchSettings | None:
    """Показать и сохранить настройки выбранного филиала.

    Возвращает сохранённые настройки филиала (``None`` при ошибке чтения).
    Значения по умолчанию показываются, пока филиал ничего не сохранял.
    """
    st.subheader("Часы салона")
    st.caption(
        "Границы отображения ленты и шаг начала записи для каждого филиала. "
        "Часы салона не подменяют смены мастеров: записи и смены за границами "
        "не изменяются, показывается предупреждение о расхождении."
    )
    if not company_ids:
        st.info("Филиалы не настроены.")
        return None

    company_id = st.selectbox(
        "Филиал",
        company_ids,
        format_func=lambda item: f"Филиал {item}",
        key="branch-settings-company",
    )
    store = BranchSettingsStore()
    try:
        current = store.load(company_id)
    except BranchSettingsError as exc:
        st.error(str(exc))
        return None

    _form(company_id, current, store)
    return current


def _form(
    company_id: str,
    current: BranchSettings,
    store: BranchSettingsStore,
) -> None:
    with st.form(key=f"branch-settings-form-{company_id}"):
        columns = st.columns(3)
        day_start = columns[0].time_input(
            "Начало рабочего дня",
            value=_to_time(current.day_start_minutes),
            step=300,
            key=f"branch-settings-start-{company_id}",
        )
        day_end = columns[1].time_input(
            "Окончание рабочего дня",
            value=_to_time(current.day_end_minutes),
            step=300,
            key=f"branch-settings-end-{company_id}",
        )
        slot_step = columns[2].selectbox(
            "Шаг начала записи, мин",
            SLOT_STEP_OPTIONS,
            index=SLOT_STEP_OPTIONS.index(current.slot_step_minutes)
            if current.slot_step_minutes in SLOT_STEP_OPTIONS
            else SLOT_STEP_OPTIONS.index(DEFAULT_SLOT_STEP_MINUTES),
            key=f"branch-settings-step-{company_id}",
        )
        submitted = st.form_submit_button("Сохранить", type="primary")

    if not submitted:
        st.caption(
            f"Сохранено для филиала {company_id}: "
            f"{current.day_start}–{current.day_end}, "
            f"шаг {current.slot_step_minutes} мин."
            + (
                f" (обновлено {current.updated_at})" if current.updated_at else ""
            )
        )
        return

    try:
        updated = build_settings(
            company_id,
            day_start=_from_time(day_start),
            day_end=_from_time(day_end),
            slot_step_minutes=slot_step,
        )
        saved = store.save(updated)
    except BranchSettingsError as exc:
        st.error(str(exc))
        return

    st.success(
        f"Сохранено: филиал {saved.company_id} — {saved.day_start}–"
        f"{saved.day_end}, шаг {saved.slot_step_minutes} мин."
    )


def _to_time(minutes: int):
    from datetime import time

    return time(hour=minutes // 60, minute=minutes % 60)


def _from_time(value) -> str:
    return format_time_of_day(value.hour * 60 + value.minute)


def default_branch_settings_values() -> tuple[str, str, int]:
    """Значения по умолчанию для документации и подсказок."""
    return (
        format_time_of_day(DEFAULT_DAY_START_MINUTES),
        format_time_of_day(DEFAULT_DAY_END_MINUTES),
        DEFAULT_SLOT_STEP_MINUTES,
    )
