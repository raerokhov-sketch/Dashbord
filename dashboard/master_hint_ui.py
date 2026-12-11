"""Вкладка «Дозагрузка мастеров» — только чтение.

Вкладка **пятая**, после существующих «Расписание | Каталог услуг |
История клиентов | Кого позвать»; порядок остальных не меняется.

Данные берутся из **уже загруженного** `LoadCheck` в разделе «Расписание»:
повторной загрузки при открытии нет. Если `LoadCheck` отсутствует —
показывается сообщение «Откройте раздел “Расписание”, чтобы загрузить
данные» и вкладка завершает работу.

Вкладка ничего не отправляет, не меняет записи и **не пишет**
`invite_marks.json`/`call_results.json`: кнопок отметок и результатов звонка
здесь нет. Подсказка и черновик контактом не считаются.

Тексты — только из существующих генераторов через `dashboard/master_hint.py`.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

from dashboard.branch_config import load_branch_config
from dashboard.discount_policy import (
    DEFAULT_RULES_PATH,
    DiscountPolicyError,
    DiscountRules,
    load_rules,
)
from dashboard.final_slot import (
    REQUIRED_HORIZON_DAYS,
    match_queue_slots,
    windows_from_master_load,
)
from dashboard.master_hint import Hint, build_hint_set
from dashboard.master_load import build_master_load
from dashboard.master_need import build_master_need
from dashboard.candidate_queue import build_candidate_queue

SECTION_TITLE = "Дозагрузка мастеров"
NO_LOAD_CHECK_MESSAGE = "Откройте раздел “Расписание”, чтобы загрузить данные"
READ_ONLY_NOTICE = (
    "Только чтение: сообщения не отправляются, записи не меняются, "
    "отметки и результаты звонка не создаются."
)
SECTION_ROWS_LIMIT = 200


def _state_key(company_id: str) -> str:
    return f"master-backfill-view-{company_id}"


def render_master_backfill(
    *,
    load_check: Any | None = None,
    timezone_name: str | None = None,
    company_id: str = "78021",
    now: datetime | None = None,
    rules: DiscountRules | None = None,
    timing_catalog: Any | None = None,
    services_by_staff: Mapping[str, Any] | None = None,
    profiles: Sequence[Any] | None = None,
    statuses: Mapping[str, str] | None = None,
    client_bookings_for: Any | None = None,
) -> None:
    """Показать вкладку на уже загруженных данных.

    Параметры существуют для экранных тестов: без них вкладка не делает
    ни одного сетевого запроса и не читает файлы настроек заново.
    """
    st.subheader(SECTION_TITLE)
    st.caption(READ_ONLY_NOTICE)

    if load_check is None:
        st.info(NO_LOAD_CHECK_MESSAGE)
        return

    try:
        branch_tz = ZoneInfo(timezone_name) if timezone_name else None
    except (ValueError, ZoneInfoNotFoundError):
        st.error(f"Неизвестный часовой пояс филиала: {timezone_name}.")
        return

    moment = now or (
        datetime.now(branch_tz) if branch_tz is not None else datetime.now()
    )
    company = str(company_id or "").strip()
    if not company:
        st.error("Не указан филиал: подсказки без филиала не формируются.")
        return

    # Все расчёты — из уже загруженного LoadCheck.
    master_load = build_master_load(load_check, now=moment)
    needs = build_master_need(
        master_load,
        company_id=company,
        timing_catalog=timing_catalog,
        services_by_staff=services_by_staff,
    )
    queue = build_candidate_queue(
        needs,
        profiles or (),
        company_id=company,
    )

    if not queue.candidates:
        # Даже когда кандидатов нет, загрузка показывается по дням с причиной.
        _render_day_blocks(
            days=master_load.days,
            needs=needs,
            hints=(),
            known_staff_ids={row.staff_id for row in master_load.rows},
        )
        st.info(
            "Нет кандидатов: у мастеров нет потребности в клиентах "
            "на ближайшие три дня."
        )
        return

    windows = windows_from_master_load(master_load)
    decisions = match_queue_slots(
        queue.candidates,
        company_id=company,
        windows=windows,
        timing_catalog=timing_catalog,
        bookings_for=client_bookings_for,
        horizon_days=REQUIRED_HORIZON_DAYS,
    )

    if rules is None:
        try:
            rules = load_rules(DEFAULT_RULES_PATH)
        except DiscountPolicyError as exc:
            st.error(str(exc))
            rules = None

    load_percents: dict[tuple[str, date], float | None] = {}
    for row in master_load.rows:
        load_percents[(row.staff_id, row.day)] = row.effective_load_percent

    hints = build_hint_set(
        decisions.decisions,
        rules=rules,
        branch=load_branch_config(company),
        company_id=company,
        today=moment.date() if hasattr(moment, "date") else None,
        load_percents=load_percents,
    )

    for notice in hints.notices:
        st.caption(notice)

    _render_day_blocks(
        days=master_load.days,
        needs=needs,
        hints=hints.hints,
        known_staff_ids={row.staff_id for row in master_load.rows},
    )


_DAY_TITLES = ("Сегодня", "Завтра", "Послезавтра")


def _day_title(index: int, day: date) -> str:
    """Подпись блока: «Сегодня — 19.11.2026»."""
    label = _DAY_TITLES[index] if index < len(_DAY_TITLES) else "День"
    return f"{label} — {day:%d.%m.%Y}"


def _need_reason_for_missing_day(
    staff_id: str,
    known_staff_ids: set[str],
) -> str:
    """Почему мастера нет в этот день: нет смены, а не «выходной»."""
    if staff_id in known_staff_ids:
        return "нет данных за этот день"
    return "нет подтверждённой смены в источнике за этот день"


def _render_day_blocks(
    *,
    days: Sequence[date],
    needs: Sequence[Any],
    hints: Sequence[Hint],
    known_staff_ids: set[str],
) -> None:
    """Три отдельных блока: сегодня, завтра, послезавтра.

    Каждый день считается независимо: мастер с высокой загрузкой сегодня
    не мешает подбору на завтра. Таблица показывает причину, а не «нет».
    """
    for index, day in enumerate(days):
        st.markdown(f"### {_day_title(index, day)}")
        rows = []
        for need in needs:
            day_need = need.day_need(day) if day in need.days else None
            if day_need is None:
                rows.append(
                    {
                        "Мастер": need.staff_name or need.staff_id,
                        "Загрузка %": "—",
                        "Свободно, мин": "—",
                        "Нужны клиенты": "нет данных",
                        "Причина": _need_reason_for_missing_day(
                            need.staff_id, known_staff_ids
                        ),
                    }
                )
                continue
            load = day_need.effective_load_percent
            free = day_need.free_minutes
            rows.append(
                {
                    "Мастер": need.staff_name or need.staff_id,
                    "Загрузка %": f"{load:.0f}" if load is not None else "—",
                    "Свободно, мин": (
                        f"{free:.0f}" if free is not None else "—"
                    ),
                    "Нужны клиенты": "да" if day_need.has_need else "нет",
                    "Причина": day_need.reason or "—",
                }
            )
        if not rows:
            st.caption("Мастеров с подтверждённой сменой в этот день нет.")
        else:
            st.dataframe(rows, use_container_width=True, hide_index=True)

        day_hints = [item for item in hints if item.day == day]
        ready = [item for item in day_hints if item.ready]
        if ready:
            st.markdown(f"**Предложения на {day:%d.%m.%Y}**")
            for hint in ready[:SECTION_ROWS_LIMIT]:
                with st.container(border=True):
                    st.markdown(
                        f"**{hint.client_label}** — {hint.master}, {hint.when}"
                    )
                    st.caption(
                        f"Услуга: {hint.service}. "
                        f"Тип: {hint.offer_type_title}. "
                        f"Причина: {hint.reason}"
                    )
                    if hint.task_text:
                        st.text(hint.task_text)
                    elif hint.call_script:
                        st.info(hint.call_script)
                    if hint.draft_text:
                        with st.expander("Черновик предложения", expanded=False):
                            st.text_area(
                                "Черновик, не отправлено",
                                value=hint.draft_text,
                                height=200,
                                key=(
                                    f"master-backfill-draft-{hint.client_key}-"
                                    f"{hint.category}-{hint.when}"
                                ),
                                help=(
                                    "Текст собран существующим генератором; "
                                    "отправка не выполняется."
                                ),
                            )
            if len(ready) > SECTION_ROWS_LIMIT:
                st.caption(
                    f"Показано {SECTION_ROWS_LIMIT} из {len(ready)}: "
                    "уточните фильтры."
                )
        else:
            st.caption("Готовых предложений на этот день нет.")

        unplaced = [
            item for item in day_hints if not item.has_slot
        ]
        if unplaced:
            with st.expander(
                f"Кандидаты без окна на {day:%d.%m.%Y} ({len(unplaced)})",
                expanded=False,
            ):
                st.dataframe(
                    [
                        {
                            "Клиент": item.client_label,
                            "Мастер": item.master or "—",
                            "Услуга": item.service or "—",
                            "Тип": item.offer_type_title,
                            "Состояние": item.status,
                            "Причина": item.slot_reason or item.reason or "—",
                        }
                        for item in unplaced[:SECTION_ROWS_LIMIT]
                    ],
                    use_container_width=True,
                    hide_index=True,
                )
