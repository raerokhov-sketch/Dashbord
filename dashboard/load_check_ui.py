"""Раскрываемый блок «Проверка загрузки и окон» в разделе «Расписание»."""

from __future__ import annotations

from typing import Any

import streamlit as st

from dashboard.load_check import (
    NO_DATA,
    LoadCheck,
    StaffLoadRow,
    format_interval,
    format_minutes,
)

LOAD_TABLE_KEY = "load-check-table"
MASTER_FILTER_ALL = "Все мастера"
DAY_FILTER_ALL = "Все дни"

DISPLAY_COLUMNS = [
    "Дата",
    "Мастер",
    "Рабочие интервалы",
    "Доступно, мин",
    "Занято, мин",
    "Загрузка",
    "Свободные интервалы",
    "Свободно, мин",
    "Предупреждения",
]


def render_load_check(load: LoadCheck) -> None:
    """Показать проверку загрузки и свободных окон.

    Таблица ничего не меняет в основной ленте, переносах и подборе клиентов.
    """
    with st.expander("Проверка загрузки и окон", expanded=False):
        st.caption(
            "Расчёт по уже полученным сменам (метод «График работы "
            "сотрудника») и записям на три дня. Повторной загрузки нет."
        )
        for notice in load.notices:
            st.warning(notice)
        if load.technical_staff_ids:
            st.caption(
                "Технический мастер «Предварительная запись» исключён из этой "
                f"таблицы (staff_id: {', '.join(load.technical_staff_ids)})."
            )
        if not load.rows:
            st.info(
                "Нет мастеров с подтверждённой сменой за выбранный период."
            )
            return

        unreliable = load.count_unreliable()
        if unreliable:
            st.warning(
                f"Расчёт недостоверен для {unreliable} строк: неизвестна "
                "длительность записи или источник не вернул занятость."
            )

        _render_table(_filter_rows(load))


def _filter_rows(load: LoadCheck) -> list[StaffLoadRow]:
    left, right = st.columns([1, 1])
    days = sorted({row.day for row in load.rows})
    day_options = [DAY_FILTER_ALL, *[day.strftime("%d.%m.%Y") for day in days]]
    selected_day = left.selectbox(
        "Дата",
        day_options,
        key=f"{LOAD_TABLE_KEY}-day-{load.company_id}",
    )
    staff_names = sorted({row.staff_name for row in load.rows}, key=str.casefold)
    selected_staff = right.selectbox(
        "Мастер",
        [MASTER_FILTER_ALL, *staff_names],
        key=f"{LOAD_TABLE_KEY}-staff-{load.company_id}",
    )
    selected_day_value = (
        None
        if selected_day == DAY_FILTER_ALL
        else next(day for day in days if day.strftime("%d.%m.%Y") == selected_day)
    )
    rows = [
        row
        for row in load.rows
        if (selected_day_value is None or row.day == selected_day_value)
        and (selected_staff == MASTER_FILTER_ALL or row.staff_name == selected_staff)
    ]
    st.caption(f"Строк в таблице: {len(rows)} из {len(load.rows)}.")
    return rows


def _render_table(rows: list[StaffLoadRow]) -> None:
    if not rows:
        st.info("По выбранным условиям строк нет.")
        return
    st.dataframe(
        [row_to_display(row) for row in rows],
        width="stretch",
        hide_index=True,
        key=f"{LOAD_TABLE_KEY}-frame",
        column_config={
            "Мастер": st.column_config.TextColumn(width="medium"),
            "Рабочие интервалы": st.column_config.TextColumn(width="medium"),
            "Свободные интервалы": st.column_config.TextColumn(width="large"),
            "Предупреждения": st.column_config.TextColumn(width="medium"),
        },
    )
    st.caption(
        "Загрузка = занятые минуты / доступные минуты × 100%. Учитывается "
        "только занятость внутри рабочих интервалов; пересекающиеся записи "
        "считаются один раз; промежутки между рабочими интервалами свободными "
        "не считаются. Шаг начала записи в подсчёте минут не участвует."
    )


def row_to_display(row: StaffLoadRow) -> dict[str, Any]:
    return {
        "Дата": row.day.strftime("%d.%m.%Y"),
        "Мастер": row.staff_name,
        "Рабочие интервалы": _format_intervals(row.work_intervals),
        "Доступно, мин": format_minutes(row.available_minutes),
        "Занято, мин": format_minutes(row.occupied_minutes),
        "Загрузка": _format_percent(row),
        "Свободные интервалы": _format_free(row),
        "Свободно, мин": format_minutes(row.free_minutes),
        "Предупреждения": _format_warnings(row),
    }


def _format_intervals(intervals) -> str:
    if not intervals:
        return NO_DATA
    return ", ".join(format_interval(item) for item in intervals)


def _format_percent(row: StaffLoadRow) -> str:
    if row.load_percent is None:
        if not row.reliable:
            return NO_DATA
        return "не рассчитывается (0 доступных минут)"
    return f"{row.load_percent}%"


def _format_free(row: StaffLoadRow) -> str:
    if row.free_intervals is None:
        return NO_DATA
    if not row.free_intervals:
        return "—"
    return ", ".join(
        f"{format_interval(item)} ({format_minutes(item.duration_minutes)} мин)"
        for item in row.free_intervals
    )


def _format_warnings(row: StaffLoadRow) -> str:
    if not row.warnings:
        return "—"
    return " • ".join(item.kind for item in row.warnings)
