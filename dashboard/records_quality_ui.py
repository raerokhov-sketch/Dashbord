"""Компактная таблица «Контроль записей» в разделе «Расписание»."""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from dashboard.record_explanations import (
    LOCAL_MODE_NOTICE,
    RecordExplanation,
    RecordExplanationError,
    RecordExplanationStore,
    evaluate_explanation,
    snapshot_from_row,
)
from dashboard.records_quality import (
    NO_DATA,
    REASON_NO_CLIENT,
    REASON_NO_SERVICES,
    STATUS_EXCEEDS,
    STATUS_NO_NORMATIVE,
    RecordQualityRow,
    RecordsQuality,
)

QUALITY_TABLE_KEY = "records-quality-table"
ONLY_PROBLEMS_KEY = "records-quality-only-problems"
WITHOUT_EXPLANATION_KEY = "records-quality-without-explanation"
EXPLANATION_INPUT_KEY = "records-quality-explanation-text"
SAVED_MESSAGE_KEY = "records-quality-saving-message"
MASTER_FILTER_ALL = "Все мастера"
STATUS_FILTER_ALL = "Все статусы"
AUTHOR_NOT_CONFIRMED = "не подтверждён"


def render_records_quality(
    quality: RecordsQuality,
    store: RecordExplanationStore | None = None,
) -> None:
    """Показать контроль записей и сохраняемые объяснения администратора."""
    store = store if store is not None else RecordExplanationStore()
    with st.expander("Контроль записей", expanded=False):
        st.caption(
            "Проверка записей на сегодня и два следующих дня по уже загруженным "
            "данным: фактическая длительность против норматива мастера и услуги, "
            "наличие услуг и client_id. Норматив записи — сумма длительностей "
            "всех услуг этой записи (стрижка 60 + окрашивание 120 + уход 30 = "
            "210 мин); среднее время и время только первой услуги не "
            "используются. Новых запросов не выполняется."
        )
        st.warning(LOCAL_MODE_NOTICE)
        st.caption(
            "Объяснения хранятся только локально и не изменяют YCLIENTS. "
            "Объяснение не отменяет исходную причину подсветки."
        )
        _render_summary(quality)
        if not quality.rows:
            st.info("Записей за период нет.")
            return

        explanations = _load_explanations(store, quality.company_id)
        if explanations is None:
            return

        rows = _filter_rows(quality, explanations)
        if rows is None:
            return
        _render_table(rows, explanations, store, quality.company_id)


def _load_explanations(
    store: RecordExplanationStore,
    company_id: str,
) -> dict[str, RecordExplanation] | None:
    try:
        return store.load_for(company_id)
    except RecordExplanationError as exc:
        st.error(f"Не удалось прочитать объяснения: {exc}")
        return None


def _has_actual_explanation(
    row: RecordQualityRow,
    explanations: dict[str, RecordExplanation],
) -> bool:
    state = evaluate_explanation(
        explanations.get(row.record_id),
        snapshot_from_row(row),
    )
    return state.is_actual


def _filter_rows(
    quality: RecordsQuality,
    explanations: dict[str, RecordExplanation],
) -> list[RecordQualityRow] | None:
    left, right, third, fourth = st.columns([1, 1, 1, 1.2])
    staff_names = sorted(
        {row.staff_name for row in quality.rows}, key=str.casefold
    )
    selected_staff = left.selectbox(
        "Мастер",
        [MASTER_FILTER_ALL, *staff_names],
        key=f"{QUALITY_TABLE_KEY}-staff-{quality.company_id}",
    )
    statuses = sorted({row.status for row in quality.rows})
    selected_status = right.selectbox(
        "Статус",
        [STATUS_FILTER_ALL, *statuses],
        key=f"{QUALITY_TABLE_KEY}-status-{quality.company_id}",
    )
    only_problems = third.checkbox(
        "Только проблемные",
        key=f"{ONLY_PROBLEMS_KEY}-{quality.company_id}",
    )
    without_explanation = fourth.checkbox(
        "Без актуального объяснения",
        key=f"{WITHOUT_EXPLANATION_KEY}-{quality.company_id}",
        help=(
            "Показать записи, требующие проверки, у которых нет актуального "
            "объяснения администратора."
        ),
    )

    rows = [
        row
        for row in quality.rows
        if (selected_staff == MASTER_FILTER_ALL or row.staff_name == selected_staff)
        and (selected_status == STATUS_FILTER_ALL or row.status == selected_status)
        and (not only_problems or row.is_problem)
        and (
            not without_explanation
            or (
                row.requires_attention
                and not _has_actual_explanation(row, explanations)
            )
        )
    ]
    st.caption(f"Строк в таблице: {len(rows)} из {len(quality.rows)}.")
    if not rows:
        st.info("По выбранным условиям записей нет.")
        return None
    return rows


def _render_table(
    rows: list[RecordQualityRow],
    explanations: dict[str, RecordExplanation],
    store: RecordExplanationStore,
    company_id: str,
) -> None:
    st.dataframe(
        _styled(rows, explanations),
        width="stretch",
        hide_index=True,
        key=f"{QUALITY_TABLE_KEY}-{company_id}",
        column_config={
            "Мастер": st.column_config.TextColumn(width="medium"),
            "Услуги": st.column_config.TextColumn(width="large"),
            "Причины проверки": st.column_config.TextColumn(width="large"),
            "Статус": st.column_config.TextColumn(width="small"),
            "Факт, мин": st.column_config.TextColumn(width="small"),
            "Норматив, мин": st.column_config.TextColumn(width="small"),
            "Превышение, мин": st.column_config.TextColumn(width="small"),
            "Объяснение": st.column_config.TextColumn(width="large"),
            "Статус объяснения": st.column_config.TextColumn(width="small"),
            "Автор": st.column_config.TextColumn(width="small"),
        },
    )
    st.caption(
        "Красным — только подтверждённые дефекты: длительность больше "
        "норматива, нет услуг, нет client_id. «Нет норматива» и «Норматив "
        "требует проверки» — отсутствие подтверждённых данных, а не ошибка: "
        "если длительность хотя бы одной услуги неизвестна, время не "
        "выдумывается. Объяснение не снимает подсветку исходной причины."
    )
    _render_editor(rows, explanations, store, company_id)


def _render_editor(
    rows: list[RecordQualityRow],
    explanations: dict[str, RecordExplanation],
    store: RecordExplanationStore,
    company_id: str,
) -> None:
    candidates = [row for row in rows if row.requires_attention]
    if not candidates:
        st.caption("Записей, требующих объяснения, в таблице нет.")
        return

    labels = {_record_label(row): row for row in candidates}
    st.markdown("**Объяснение администратора**")
    selected_label = st.selectbox(
        "Запись",
        list(labels),
        key=f"{QUALITY_TABLE_KEY}-explain-record-{company_id}",
    )
    row = labels[selected_label]
    existing = explanations.get(row.record_id)
    state = evaluate_explanation(existing, snapshot_from_row(row))

    if existing is not None:
        st.caption(
            f"Сохранено: {existing.updated_at} · статус «{state.status}» · "
            f"автор: {_author_text(existing)}"
        )
        if state.message:
            st.warning(state.message)
        st.info(existing.text)

    saved_message = st.session_state.pop(SAVED_MESSAGE_KEY, None)
    if saved_message:
        st.success(saved_message)

    text = st.text_area(
        "Объяснение",
        value="",
        key=f"{EXPLANATION_INPUT_KEY}-{company_id}-{row.record_id}",
        placeholder=(
            "Опишите причину: например, согласованный перенос или "
            "особенность услуги."
        ),
    )
    if st.button(
        "Сохранить объяснение",
        key=f"{QUALITY_TABLE_KEY}-save-{company_id}-{row.record_id}",
        type="primary",
    ):
        try:
            store.save(
                company_id=company_id,
                record_id=row.record_id,
                text=text,
                snapshot=snapshot_from_row(row),
                # Локальный режим: автора не подставляем.
                author_id=None,
            )
        except RecordExplanationError as exc:
            st.error(str(exc))
        else:
            st.session_state[SAVED_MESSAGE_KEY] = (
                f"Объяснение сохранено со статусом «Объяснено». "
                f"{LOCAL_MODE_NOTICE}."
            )
            st.rerun()


def _record_label(row: RecordQualityRow) -> str:
    return f"{row.day:%d.%m.%Y} · {row.record_id} · {row.staff_name}"


def _author_text(explanation: RecordExplanation) -> str:
    if explanation.author_confirmed:
        return explanation.author_name or explanation.author_id or NO_DATA
    return AUTHOR_NOT_CONFIRMED


def _render_summary(quality: RecordsQuality) -> None:
    problems = quality.problem_rows
    exceed_count = sum(1 for row in problems if STATUS_EXCEEDS in row.status)
    no_services = sum(1 for row in problems if REASON_NO_SERVICES in row.reasons)
    no_client = sum(1 for row in problems if REASON_NO_CLIENT in row.reasons)
    no_normative = quality.count(STATUS_NO_NORMATIVE)
    caption = (
        f"Всего записей: {len(quality.rows)}. Проблемных: {len(problems)} "
        f"(превышение {exceed_count}, без услуг {no_services}, "
        f"без client_id {no_client}). Без норматива: {no_normative}."
    )
    if quality.technical_staff_ids:
        caption += (
            " Технический мастер «Предварительная запись» исключён из этой "
            f"проверки (staff_id: {', '.join(quality.technical_staff_ids)})."
        )
    st.caption(caption)


def _styled(
    rows: list[RecordQualityRow],
    explanations: dict[str, RecordExplanation],
) -> Any:
    frame = pd.DataFrame([_row_to_display(row, explanations) for row in rows])
    # Красным выделяются строки с любым подтверждённым дефектом: превышение
    # норматива, отсутствие услуг или отсутствие client_id. Актуальное
    # объяснение не снимает подсветку исходной причины.
    flagged = {index for index, row in enumerate(rows) if row.is_problem}
    styler = frame.style
    if flagged:
        styler = styler.apply(
            lambda row: [
                "background-color: #fda29b; color: #7a271a"
                if row.name in flagged
                else ""
                for _ in row
            ],
            axis=1,
        )
    return styler


def _row_to_display(
    row: RecordQualityRow,
    explanations: dict[str, RecordExplanation] | None = None,
) -> dict[str, Any]:
    explanation = None
    status_text = NO_DATA
    author_text = NO_DATA
    if explanations is not None:
        state = evaluate_explanation(
            explanations.get(row.record_id),
            snapshot_from_row(row),
        )
        explanation = state.explanation
        if explanation is not None:
            status_text = state.status
            author_text = _author_text(explanation)
    return {
        "Дата": row.day.strftime("%d.%m.%Y"),
        "record_id": row.record_id,
        "Мастер": row.staff_name,
        "Услуги": row.services,
        "Начало": f"{row.starts_at:%H:%M}",
        "Факт, мин": _format_minutes(row.actual_minutes),
        "Норматив, мин": _format_minutes(row.normative_minutes),
        "Превышение, мин": _format_overrun(row.overrun_minutes),
        "Статус": row.status,
        "Причины проверки": (
            f"🔴 {row.reasons_text}" if row.is_problem else row.reasons_text
        ),
        "Объяснение": explanation.text if explanation is not None else NO_DATA,
        "Статус объяснения": status_text,
        "Автор": author_text,
    }


def _format_minutes(value: float | None) -> str:
    if value is None:
        return NO_DATA
    return f"{value:g}"


def _format_overrun(value: float | None) -> str:
    if value is None or value <= 0:
        return "—"
    return f"+{value:g}"
