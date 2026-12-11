"""Раскрываемая таблица «Проверка смен» в разделе «Расписание»."""

from __future__ import annotations

from typing import Any

import streamlit as st

from dashboard.shifts_check import (
    NO_DATA,
    STATE_DAY_OFF,
    STATE_SHIFT,
    STATE_TITLES,
    STATE_UNKNOWN,
    StaffShiftRow,
    ShiftsCheck,
    ShiftsCheckError,
    format_clock,
    load_shifts_check,
)

MASTER_FILTER_ALL = "Все мастера"
STATE_FILTER_ALL = "Все состояния"
SHIFT_STATE_KEY = "shifts-check-loaded"
SHIFT_ERROR_KEY = "shifts-check-error"

STATE_FILTER_OPTIONS = [
    STATE_FILTER_ALL,
    STATE_TITLES[STATE_SHIFT],
    STATE_TITLES[STATE_DAY_OFF],
    STATE_TITLES[STATE_UNKNOWN],
]


def render_shifts_check(
    company_id: str,
    loaded: ShiftsCheck | None = None,
    error: str | None = None,
) -> None:
    """Показать реальные смены мастеров на сегодня и два следующих дня.

    Источник — метод «График работы сотрудника»
    (`/company/{company_id}/staff/schedule`). Таблица ничего не меняет в
    расчётах расписания, загрузки, свободных окон и переносов.

    Если ``loaded`` передан, повторная загрузка не выполняется: основная лента
    уже получила смены тем же запросом.
    """
    with st.expander("Проверка смен", expanded=False):
        st.caption(
            "Рабочие интервалы мастеров на сегодня и два следующих дня по "
            "часовому поясу филиала. Источник — метод YCLIENTS «График "
            "работы сотрудника» (`/company/{company_id}/staff/schedule`), "
            "не записи и не `/book_times`."
        )
        if loaded is None:
            if st.button(
                "Загрузить смены",
                key=f"shifts-check-load-{company_id}",
            ):
                try:
                    st.session_state[SHIFT_STATE_KEY] = _load(company_id)
                except ShiftsCheckError as exc:
                    # Ошибка API — не «смен нет»: показываем её отдельно и не
                    # подменяем предыдущий успешный результат пустой таблицей.
                    st.session_state[SHIFT_ERROR_KEY] = str(exc)
                else:
                    st.session_state.pop(SHIFT_ERROR_KEY, None)
                st.rerun()

            error = st.session_state.get(SHIFT_ERROR_KEY)
            check: ShiftsCheck | None = st.session_state.get(SHIFT_STATE_KEY)
        else:
            check = loaded

        if error:
            st.error(f"Не удалось загрузить смены: {error}")

        if check is None:
            st.caption("Смены ещё не загружены.")
            return
        if check.company_id != company_id:
            st.caption("Данные загружены для другого филиала. Загрузите заново.")
            return

        _render_check(check)


def _render_check(check: ShiftsCheck) -> None:
    days = ", ".join(day.strftime("%d.%m.%Y") for day in check.days)
    st.caption(
        f"Успешная загрузка: {check.loaded_at_local:%d.%m.%Y %H:%M:%S} "
        f"({check.timezone_name}). Период: {days}. Строк: {len(check.rows)} "
        f"(смена {check.count(STATE_SHIFT)}, выходной "
        f"{check.count(STATE_DAY_OFF)}, нет данных {check.count(STATE_UNKNOWN)})."
    )
    if check.technical_staff_ids:
        st.caption(
            "Технический мастер «Предварительная запись» исключён из этой "
            f"таблицы (staff_id: {', '.join(check.technical_staff_ids)})."
        )
    if not check.busy_included:
        st.caption("Ответ запрошен без занятости: перерывы — нет данных.")
    elif not check.off_day_type_included:
        st.caption("Ответ запрошен без типа нерабочего дня.")
    if not check.rows:
        st.info("API вернул графики без активных мастеров за этот период.")
        return

    staff_names = sorted(
        {row.staff_name for row in check.rows},
        key=str.casefold,
    )
    left, right = st.columns(2)
    selected_staff = left.selectbox(
        "Мастер",
        [MASTER_FILTER_ALL, *staff_names],
        key=f"shifts-check-staff-{check.company_id}",
    )
    selected_state = right.selectbox(
        "Состояние",
        STATE_FILTER_OPTIONS,
        key=f"shifts-check-state-{check.company_id}",
    )

    rows = [
        row
        for row in check.rows
        if (selected_staff == MASTER_FILTER_ALL or row.staff_name == selected_staff)
        and (
            selected_state == STATE_FILTER_ALL
            or STATE_TITLES[row.state] == selected_state
        )
    ]
    st.caption(f"Строк в таблице: {len(rows)} из {len(check.rows)}.")
    st.dataframe(
        [_row_to_display(row) for row in rows],
        width="stretch",
        hide_index=True,
        column_config={
            "Мастер": st.column_config.TextColumn(width="medium"),
            "Рабочие интервалы": st.column_config.TextColumn(width="large"),
            "Длительность смены": st.column_config.TextColumn(width="small"),
            "Перерывы": st.column_config.TextColumn(width="large"),
        },
    )
    st.caption(
        "«Выходной» — строка ответа без рабочих интервалов. «Нет данных» — "
        "строки в ответе нет либо её содержимое не подтверждено; отсутствие "
        "строки не считается выходным."
    )


def _row_to_display(row: StaffShiftRow) -> dict[str, Any]:
    return {
        "Дата": row.day.strftime("%d.%m.%Y"),
        "staff_id": row.staff_id,
        "Мастер": row.staff_name,
        "Рабочие интервалы": (
            _format_intervals(row)
            if row.state != STATE_UNKNOWN
            else NO_DATA
        ),
        "Длительность смены": _format_minutes(row.shift_minutes),
        "Перерывы": _format_breaks(row),
        "Состояние": STATE_TITLES[row.state],
        "Примечание": row.note or "",
    }


def _format_intervals(row: StaffShiftRow) -> str:
    if not row.intervals:
        return "—"
    return ", ".join(
        f"{format_clock(interval.start_minutes)}—{format_clock(interval.end_minutes)}"
        for interval in row.intervals
    )


def _format_breaks(row: StaffShiftRow) -> str:
    # Метод возвращает только интервалы занятости (записи и события) и не
    # выделяет перерывы отдельно. Поэтому незаписная занятость показывается с
    # типом сущности, а пустой набор — «нет данных», а не подтверждённое
    # отсутствие перерывов.
    breaks = row.breaks
    if not breaks:
        return NO_DATA
    return ", ".join(
        f"{format_clock(item.start_minutes)}—{format_clock(item.end_minutes)} "
        f"({item.entity_type})"
        for item in breaks
    )


def _format_minutes(value: int | None) -> str:
    if value is None:
        return NO_DATA
    return f"{value} мин"


def _load(company_id: str) -> ShiftsCheck:
    # Без кэша: кнопка «Загрузить смены» — явное обновление, время загрузки
    # должно соответствовать реальному запросу.
    return load_shifts_check(company_id)
