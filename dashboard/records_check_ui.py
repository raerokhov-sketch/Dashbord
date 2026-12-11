"""Раскрываемая таблица «Проверка записей» в разделе «Расписание»."""

from __future__ import annotations

from typing import Any

import streamlit as st

from dashboard.records_check import (
    NO_DATA,
    RecordCheckRow,
    RecordsCheck,
    RecordsCheckError,
    load_records_check,
)

MASTER_FILTER_ALL = "Все мастера"
CHECK_STATE_KEY = "records-check-loaded"
CHECK_ERROR_KEY = "records-check-error"


def render_records_check(company_id: str) -> None:
    """Показать фактические записи филиала на сегодня и два следующих дня.

    Таблица строится отдельно от расчётов расписания и ничего в них не меняет.
    Загрузка выполняется только по явной кнопке.
    """
    with st.expander("Проверка записей", expanded=False):
        st.caption(
            "Фактические записи филиала на сегодня и два следующих дня по "
            "часовому поясу филиала. Длительность — фактическая, из самой "
            "записи; норматив каталога не подставляется."
        )
        if st.button(
            "Загрузить записи",
            key=f"records-check-load-{company_id}",
        ):
            try:
                st.session_state[CHECK_STATE_KEY] = _load(company_id)
            except RecordsCheckError as exc:
                # Ошибка API — не «записей нет»: показываем её отдельно и не
                # подменяем предыдущий успешный результат пустой таблицей.
                st.session_state[CHECK_ERROR_KEY] = str(exc)
            else:
                st.session_state.pop(CHECK_ERROR_KEY, None)
            st.rerun()

        error = st.session_state.get(CHECK_ERROR_KEY)
        if error:
            st.error(f"Не удалось загрузить записи: {error}")

        check: RecordsCheck | None = st.session_state.get(CHECK_STATE_KEY)
        if check is None:
            st.caption("Записи ещё не загружены.")
            return
        if check.company_id != company_id:
            st.caption("Данные загружены для другого филиала. Загрузите заново.")
            return

        _render_check(check)
        if not error and not check.rows:
            st.info("За выбранный период API вернул пустой список записей.")


def _render_check(check: RecordsCheck) -> None:
    days = ", ".join(day.strftime("%d.%m.%Y") for day in check.days)
    st.caption(
        f"Успешная загрузка: {check.loaded_at_local:%d.%m.%Y %H:%M:%S} "
        f"({check.timezone_name}). Период: {days}. Записей: {len(check.rows)}."
    )
    if check.technical_staff_ids:
        st.caption(
            "Технический мастер «Предварительная запись» исключён из этой "
            f"таблицы (staff_id: {', '.join(check.technical_staff_ids)})."
        )
    if not check.rows:
        return

    staff_names = sorted(
        {row.staff_name for row in check.rows},
        key=str.casefold,
    )
    selected_staff = st.selectbox(
        "Мастер",
        [MASTER_FILTER_ALL, *staff_names],
        key=f"records-check-staff-{check.company_id}",
    )
    rows = [
        row
        for row in check.rows
        if selected_staff == MASTER_FILTER_ALL or row.staff_name == selected_staff
    ]
    st.caption(f"Строк в таблице: {len(rows)} из {len(check.rows)}.")
    st.dataframe(
        [_row_to_display(row) for row in rows],
        width="stretch",
        hide_index=True,
        column_config={
            "Услуги": st.column_config.TextColumn(width="large"),
            "Начало": st.column_config.TextColumn(width="small"),
            "Окончание": st.column_config.TextColumn(width="small"),
            "Длительность": st.column_config.TextColumn(width="small"),
            "Сумма": st.column_config.TextColumn(width="small"),
        },
    )


def _row_to_display(row: RecordCheckRow) -> dict[str, Any]:
    return {
        "Дата": row.day.strftime("%d.%m.%Y"),
        "record_id": row.record_id,
        "Мастер": row.staff_name,
        "client_id": row.client_id or NO_DATA,
        "Услуги": row.services or NO_DATA,
        "Начало": f"{row.starts_at:%H:%M}",
        "Окончание": f"{row.ends_at:%H:%M}" if row.ends_at else NO_DATA,
        "Длительность": _format_minutes(row.duration_minutes),
        "Сумма": _format_amount(row.amount),
        "Статус": row.status,
    }


def _format_minutes(value: float | None) -> str:
    if value is None:
        return NO_DATA
    return f"{value:g} мин"


def _format_amount(value: float | None) -> str:
    if value is None:
        return NO_DATA
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return f"{text.replace(',', ' ').replace('.', ',')} ₽"


def _load(company_id: str) -> RecordsCheck:
    # Без кэша: кнопка «Загрузить записи» — явное обновление, время загрузки
    # должно соответствовать реальному запросу.
    return load_records_check(company_id)