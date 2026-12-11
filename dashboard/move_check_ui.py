"""Раскрываемый блок «Проверка переносов» в разделе «Расписание»."""

from __future__ import annotations

from typing import Any

import streamlit as st

from dashboard.gap_hints import (
    GapHintCheck,
    gap_hint_to_display,
    gap_warning_to_display,
    gap_hint_notices,
)
from dashboard.move_check import (
    NO_DATA,
    NO_SCENARIOS_MESSAGE,
    MoveCheck,
    MoveScenario,
)

MOVE_TABLE_KEY = "move-check-table"
GAP_TABLE_KEY = "move-check-gap-table"
GAP_WARNING_TABLE_KEY = "move-check-gap-warnings"

GAP_HINTS_TITLE = "Разрывы до 20 минут"
GAP_HINTS_EMPTY = "Разрывов больше нуля и до 20 минут между записями не найдено."
GAP_HINTS_CAPTION = (
    "Подсказка только предлагает точное примыкание к соседней записи и не "
    "меняет YCLIENTS. Шаг сетки не применяется: время совпадает с концом или "
    "началом соседней записи. Целевые услуги и прирост вместимости здесь не "
    "проверяются, в приглашения клиентов подсказки не передаются."
)


def render_move_check(move_check: MoveCheck) -> None:
    """Показать проверенные сценарии переноса на выбранную дату."""
    with st.expander("Проверка переносов", expanded=False):
        st.caption(
            "Сценарии считает существующий алгоритм переносов по уже "
            "полученным сменам, записям и свободным интервалам. Повторной "
            "загрузки нет; в YCLIENTS ничего не изменяется."
        )
        for notice in move_check.notices:
            st.warning(notice)
        st.caption(f"Статус: {move_check.status}.")
        if move_check.technical_staff_ids:
            st.caption(
                "Технический мастер «Предварительная запись» исключён из "
                f"сценариев (staff_id: "
                f"{', '.join(move_check.technical_staff_ids)})."
            )
        st.caption(
            f"Записей-кандидатов: {move_check.candidates_considered}. "
            f"Сценариев: {len(move_check.scenarios)}."
        )

        if not move_check.scenarios:
            st.info(NO_SCENARIOS_MESSAGE)
            if move_check.excluded_record_ids:
                st.caption(
                    "Не рассматривались (состоялись, начались, отменены или "
                    f"без длительности): {len(move_check.excluded_record_ids)}."
                )
            render_gap_hints(move_check.gap_hints)
            return

        st.dataframe(
            [row_to_display(item) for item in move_check.scenarios],
            width="stretch",
            hide_index=True,
            key=f"{MOVE_TABLE_KEY}-{move_check.company_id}-{move_check.day}",
            column_config={
                "Мастер": st.column_config.TextColumn(width="medium"),
                "Перемещаемая услуга": st.column_config.TextColumn(width="medium"),
                "Целевая услуга": st.column_config.TextColumn(width="medium"),
                "Свободно до": st.column_config.TextColumn(width="medium"),
                "Свободно после": st.column_config.TextColumn(width="medium"),
                "Причина предложения": st.column_config.TextColumn(width="large"),
            },
        )
        st.caption(
            "Показаны только сценарии с приростом вместимости под конкретную "
            "целевую услугу относительно исходного расписания. Сравнивается "
            "только оставшаяся, не прошедшая часть дня; вместимость разных "
            "услуг не складывается. «Альтернатива» — сценарий конфликтует по "
            "времени с другим предложением."
        )

    render_gap_hints(move_check.gap_hints)


def render_gap_hints(gap_hints: GapHintCheck | None) -> None:
    """Показать подсказки по коротким разрывам между записями мастера."""
    with st.expander(GAP_HINTS_TITLE, expanded=False):
        st.caption(GAP_HINTS_CAPTION)
        if gap_hints is None:
            st.info(GAP_HINTS_EMPTY)
            return
        for notice in gap_hint_notices(known_blocks=False):
            st.warning(notice)
        st.caption(
            f"Найдено подсказок: {len(gap_hints.hints)}. "
            f"Разрывов без перемещения: {len(gap_hints.warnings)}."
        )
        if gap_hints.hints:
            st.dataframe(
                [gap_hint_to_display(item) for item in gap_hints.hints],
                width="stretch",
                hide_index=True,
                key=f"{GAP_TABLE_KEY}-{gap_hints.day}",
                column_config={
                    "Мастер": st.column_config.TextColumn(width="medium"),
                    "Перемещаемая услуга": st.column_config.TextColumn(
                        width="medium"
                    ),
                    "Направление": st.column_config.TextColumn(width="small"),
                    "Причина подсказки": st.column_config.TextColumn(width="large"),
                },
            )
        else:
            st.info(GAP_HINTS_EMPTY)
        if gap_hints.warnings:
            st.caption(
                "Цепочки не двигаются: обе стороны разрыва — группы подряд."
            )
            st.dataframe(
                [gap_warning_to_display(item) for item in gap_hints.warnings],
                width="stretch",
                hide_index=True,
                key=f"{GAP_WARNING_TABLE_KEY}-{gap_hints.day}",
                column_config={
                    "Мастер": st.column_config.TextColumn(width="medium"),
                    "Причина": st.column_config.TextColumn(width="large"),
                },
            )


def row_to_display(scenario: MoveScenario) -> dict[str, Any]:
    return {
        "Мастер": scenario.staff_name,
        "record_id": scenario.record_id,
        "Перемещаемая услуга": scenario.appointment_service,
        "Было": f"{scenario.old_start:%H:%M}",
        "Станет": f"{scenario.new_start:%H:%M}",
        "Смещение, мин": _format_shift(scenario.shift_minutes),
        "Свободно до": _format_intervals(scenario.free_before),
        "Свободно после": _format_intervals(scenario.free_after),
        "Целевая услуга": scenario.target_service_name,
        "Норматив, мин": _format_minutes(scenario.target_normative_minutes),
        "Вместимость до": scenario.capacity_before,
        "Вместимость после": scenario.capacity_after,
        "Причина предложения": scenario.reason,
        "Тип": scenario.scenario_type,
        "Статус": scenario.status,
    }


def _format_shift(minutes: int) -> str:
    if minutes == 0:
        return "0"
    return f"{minutes:+d}"


def _format_minutes(value: float | None) -> str:
    if value is None:
        return NO_DATA
    return f"{value:g}".replace(".", ",")


def _format_intervals(intervals: tuple) -> str:
    if not intervals:
        return "—"
    return ", ".join(
        f"{start:%H:%M}–{end:%H:%M}" for start, end in intervals
    )
