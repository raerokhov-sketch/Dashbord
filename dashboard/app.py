from __future__ import annotations

import html
import sys
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard import timeline as timeline_module  # noqa: E402

# Шаг клетки полосы дня. Часы салона задают границы, шаг — только детализацию
# отображения; шаг начала записи из настроек филиала на ленту не влияет.
# Значение живёт в `dashboard/timeline.py`: его же использует ежедневный отчёт.
TIMELINE_STEP_MINUTES = timeline_module.TIMELINE_STEP_MINUTES
timeline_cells = timeline_module.timeline_cells
timeline_hour_labels = timeline_module.timeline_hour_labels
timeline_window = timeline_module.timeline_window
timeline_window_cells = timeline_module.timeline_window_cells

from dashboard.analytics import (  # noqa: E402
    TimeInterval,
    calculate_free_intervals,
    count_non_overlapping_bookings,
    recommend_useful_moves,
    reschedule_policy_from_env,
    workload_percent,
)
from dashboard.branch_settings import (  # noqa: E402
    BranchSettings,
    BranchSettingsError,
    BranchSettingsStore,
    describe_out_of_range,
    find_out_of_range,
)
from dashboard.branch_settings_ui import render_branch_settings  # noqa: E402
from dashboard.client_history_ui import render_client_history  # noqa: E402
from dashboard.client_visit_history_ui import render_visit_history  # noqa: E402
from dashboard.invite_queue import branch_today  # noqa: E402
from dashboard.who_to_invite_ui import render_who_to_invite  # noqa: E402
from dashboard.master_hint_ui import (  # noqa: E402
    NO_LOAD_CHECK_MESSAGE as MASTER_BACKFILL_NO_DATA,
    render_master_backfill,
)
from dashboard.load_check import build_load_check  # noqa: E402
from dashboard.load_check_ui import render_load_check  # noqa: E402
from dashboard.move_check import build_move_check  # noqa: E402
from dashboard.move_check_ui import render_move_check  # noqa: E402
from dashboard.move_preferences import (  # noqa: E402
    load_move_denials,
    save_move_denials,
)
from dashboard.recommendation_services import RecommendationCatalogError  # noqa: E402
from dashboard.recommendation_settings_ui import (  # noqa: E402
    load_recommendation_rules,
    render_recommendation_settings,
)
from dashboard.records_check_ui import render_records_check  # noqa: E402
from dashboard.records_quality import build_records_quality  # noqa: E402
from dashboard.records_quality_ui import render_records_quality  # noqa: E402
from dashboard.shifts_check import (  # noqa: E402
    FeedShiftSelection,
    ShiftsCheck,
    ShiftsCheckError,
    load_shifts_check,
    select_feed_shifts,
)
from dashboard.shifts_check_ui import render_shifts_check  # noqa: E402
from dashboard.service_timings import normalize_identifier  # noqa: E402
from dashboard.services_catalog_ui import render_services_catalog  # noqa: E402
from dashboard.yclients_data import (  # noqa: E402
    configured_company_ids,
    load_three_day_report,
)


def _format_intervals(intervals: list[TimeInterval]) -> str:
    return ", ".join(
        f"{start:%H:%M}–{end:%H:%M} ({(end - start).total_seconds() / 60:g} мин.)"
        for start, end in intervals
    ) or "нет"


def _display_shift_minutes(
    shifts: ShiftsCheck | None,
    day: date,
) -> dict[str, list[tuple[int, int]]]:
    """Рабочие интервалы смены в минутах от начала суток (только отображение).

    Расчёты загрузки, свободных окон и переносов по-прежнему не используют
    смены: здесь возвращается отдельная копия интервалов для ленты.
    """
    if shifts is None:
        return {}
    result: dict[str, list[tuple[int, int]]] = {}
    for row in shifts.rows:
        if row.day != day:
            continue
        result[row.staff_id] = [
            (interval.start_minutes, interval.end_minutes)
            for interval in row.intervals
        ]
    return result


def _timeline_html(
    staff_id: str,
    day_report: dict[str, Any],
    appointments: list[Any],
    free_intervals: dict[str, list[TimeInterval]] | None,
    target_slots: list[Any],
    target_service_id: str | None,
    display_shift_minutes: dict[str, list[tuple[int, int]]] | None = None,
    window: tuple[int, int] | None = None,
) -> str:
    """Полоса дня мастера в границах часов салона.

    Статусы клеток считает общий модуль `dashboard/timeline.py`: та же
    последовательность проверок, что была здесь, поэтому лента и ежедневный
    отчёт не расходятся. ``window`` — минуты от начала суток (начало,
    окончание); границы задают только отображение.
    """
    cells = timeline_window_cells(
        staff_id,
        day_report,
        appointments,
        free_intervals,
        target_slots,
        target_service_id,
        display_shift_minutes,
        window,
    )
    rendered: list[str] = []
    for cell in cells:
        classes = f"timeline-cell {cell.status}"
        title = cell.title
        if cell.highlighted:
            classes += " target"
        rendered.append(
            f'<div class="{classes}" title="{html.escape(title, quote=True)}">'
            f"{cell.label}</div>"
        )

    cells_per_hour = 60 // TIMELINE_STEP_MINUTES
    hour_labels = "".join(
        f'<span style="grid-column:{column}'
        f'/span {cells_per_hour}">{hour:02d}:00</span>'
        for column, hour in timeline_hour_labels(window)
    )
    return (
        '<div class="timeline-scroll"><div class="timeline-axis">'
        f"{hour_labels}</div>"
        f'<div class="timeline-grid" style="grid-template-columns:'
        f'repeat({len(rendered)}, minmax(22px, 1fr))">'
        f'{"".join(rendered)}</div></div>'
    )


def _timeline_window(window: tuple[int, int] | None) -> tuple[int, int]:
    """Границы отображения ленты в минутах; ровно сутки при отсутствии настроек."""
    return timeline_window(window)


def _timeline_cells(start_minutes: int, end_minutes: int) -> int:
    return timeline_cells(start_minutes, end_minutes)


def _render_timeline_styles() -> None:
    st.markdown(
        """
        <style>
        .timeline-scroll { overflow-x: auto; width: 100%; }
        .timeline-axis, .timeline-grid {
            display: grid;
            min-width: 100%;
        }
        .timeline-axis { height: 20px; color: #667085; font-size: 10px; }
        .timeline-axis span { white-space: nowrap; }
        .timeline-cell {
            height: 24px; border-right: 1px solid white; text-align: center;
            font-size: 11px; color: #344054; background: #eaecf0;
        }
        .timeline-cell.busy { background: #fda29b; }
        .timeline-cell.free { background: #abefc6; }
        .timeline-cell.free.target { background: #84caff; outline: 2px solid #1570ef; }
        .timeline-cell.break { background: #fedf89; }
        .timeline-cell.blocked { background: #d6bbfb; }
        .timeline-cell.off { background: #d0d5dd; color: #667085; }
        .timeline-cell.unknown { background: #f2f4f7; color: #98a2b3; }
        .timeline-legend { display: flex; gap: 12px; flex-wrap: wrap; margin: 4px 0 14px; }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _staff_direction_map(
    services_by_staff: dict[str, list[dict[str, Any]]],
    rules: dict[str, dict[str, Any]],
) -> dict[str, set[str]]:
    directions: dict[str, set[str]] = {}
    for staff_id, services in services_by_staff.items():
        directions[staff_id] = {
            str(rules.get(service_id, {}).get("service_group") or "").strip()
            for service in services
            if (service_id := normalize_identifier(service.get("service_id"))) is not None
            and str(rules.get(service_id, {}).get("service_group") or "").strip()
        }
    return directions


def _render_appointment_details(
    staff_id: str,
    day_report: dict[str, Any],
    service_rules: dict[str, dict[str, Any]],
    move_denials: set[tuple[str, str]],
    move_denials_path: Path,
) -> None:
    records = [
        appointment for appointment in day_report["appointments"]
        if appointment.staff_id == staff_id
    ]
    if not records:
        st.caption("На выбранную дату записей нет.")
        return

    for appointment in records:
        title = (
            f"{appointment.starts_at:%H:%M} · запись {appointment.record_id or 'ID неизвестен'}"
        )
        with st.expander(title):
            st.write(
                f"Услуга: {', '.join(appointment.service_names) or 'не указана'} · "
                f"длительность: {appointment.duration_minutes or 'нет данных'} мин."
            )
            st.write(
                f"ID услуг: {', '.join(appointment.service_ids) or 'нет данных'} · "
                f"статус: {appointment.status or 'не указан'}"
            )
            staff_services = day_report["services_by_staff"].get(staff_id, [])
            candidates = [
                service
                for service in staff_services
                if (service_id := normalize_identifier(service.get("service_id"))) is not None
                and service_rules.get(service_id, {}).get("allow_reschedule_target") is True
            ]
            if candidates:
                st.caption(
                    "Разрешённые целевые услуги мастера: "
                    + ", ".join(
                        f"{service.get('title')} ({service.get('duration_minutes') or '?'} мин.)"
                        for service in candidates
                    )
                )
            else:
                st.caption("Нет доступных целевых услуг с разрешённым переносом.")

            if appointment.record_id:
                company_id = day_report["company_id"]
                key = (company_id, appointment.record_id)
                denied = key in move_denials
                if st.button(
                    "Разрешить рекомендации" if denied else "Запретить рекомендации",
                    key=f"move-denial-{company_id}-{appointment.record_id}",
                ):
                    updated_denials = set(move_denials)
                    if denied:
                        updated_denials.discard(key)
                    else:
                        updated_denials.add(key)
                    try:
                        save_move_denials(move_denials_path, updated_denials)
                        st.rerun()
                    except ValueError as exc:
                        st.error(str(exc))
            else:
                st.warning("Без ID записи ручной запрет сохранить нельзя.")


def _feed_staff_options(
    staff: list[dict[str, Any]],
    feed_staff_ids: Iterable[str],
    hidden_staff_ids: Iterable[str],
    direction_map: dict[str, set[str]],
    selected_direction: str,
) -> list[dict[str, Any]]:
    """Мастера для ленты и выбора: подтверждённая смена, без технического.

    Технический мастер не показывается, но его визиты остаются в исходном
    day_report и продолжают участвовать в существующих расчётах.
    """
    allowed = set(feed_staff_ids) - set(hidden_staff_ids)
    return [
        item for item in staff
        if item["staff_id"] in allowed
        and (
            selected_direction == "Все направления"
            or selected_direction in direction_map.get(item["staff_id"], set())
        )
    ]


def _render_out_of_range_notice(
    settings: BranchSettings,
    day: date,
    display_shifts: dict[str, list[tuple[int, int]]],
    appointments: list[Any],
    staff_by_id: dict[str, dict[str, Any]],
) -> None:
    """Предупредить о сменах и записях вне часов салона.

    Границы из настроек влияют только на отображение: интервалы не обрезаются
    и не изменяются, поэтому расхождение показывается явно.
    """
    shift_items = [
        (
            staff_by_id.get(staff_id, {}).get("name") or f"Мастер {staff_id}",
            start,
            end,
        )
        for staff_id, intervals in display_shifts.items()
        for start, end in intervals
    ]
    appointment_items = [
        (
            staff_by_id.get(appointment.staff_id, {}).get("name")
            or appointment.staff_name
            or f"Мастер {appointment.staff_id}",
            appointment.starts_at.hour * 60 + appointment.starts_at.minute,
            appointment.ends_at.hour * 60 + appointment.ends_at.minute,
        )
        for appointment in appointments
        if appointment.starts_at.date() == day and appointment.ends_at is not None
    ]
    findings = find_out_of_range(
        settings,
        shifts=shift_items,
        appointments=appointment_items,
    )
    message = describe_out_of_range(settings, findings)
    if message:
        st.warning(message)


def _render_feed_shifts_notice(feed_shifts: FeedShiftSelection) -> None:
    """Компактно показать состояние графика смен основной ленты.

    Неизвестные данные и ошибка загрузки показываются отдельно от «никто не
    работает»: отсутствие подтверждённой смены не называется выходным.
    """
    if not feed_shifts.shifts_known:
        st.warning(feed_shifts.message or "График смен не загружен.")
        return
    if feed_shifts.message:
        st.warning(feed_shifts.message)
    if not feed_shifts.staff_ids:
        st.info(
            "На выбранную дату нет мастеров с подтверждённой сменой. "
            "Это не означает, что никто не работает."
        )


SECTION_SCHEDULE = "Расписание"
SECTION_CATALOG = "Каталог услуг"
SECTION_CLIENT_HISTORY = "История клиентов"
SECTION_WHO_TO_INVITE = "Кого позвать"
# Пятая вкладка: существующие позиции не сдвигаются.
SECTION_MASTER_BACKFILL = "Дозагрузка мастеров"

# Состояние данных для закладки «Кого позвать»: последняя загруженная проверка
# загрузки филиала (смены и записи YCLIENTS) и часовой пояс.
WHO_TO_INVITE_STATE_KEY = "who-to-invite-source"


@st.cache_data(ttl=300, show_spinner=False)
def _load_invite_inputs(company_id: str, work_date: date) -> dict[str, Any]:
    """Смены, записи и каталог таймингов на сегодня филиала (только чтение).

    Источник тот же, что у сборки файлов: трёхдневный отчёт YCLIENTS и график
    смен от `work_date`. Закладка «Кого позвать» не зависит от даты, выбранной
    в «Расписании»: иначе горизонт экрана и файла расходился бы.
    """
    report = load_three_day_report(work_date, company_id)
    shifts = load_shifts_check(company_id, start_day=work_date)
    appointments = [
        appointment
        for item in report
        for appointment in item.get("appointments") or ()
    ]
    load_check = build_load_check(
        company_id=company_id,
        shifts=shifts,
        appointments=appointments,
    )
    today_report = next(
        (item for item in report if item["date"] == work_date),
        report[0] if report else {},
    )
    return {
        "load_check": load_check,
        "timezone_name": getattr(shifts, "timezone_name", None),
        "company_id": company_id,
        "timing_catalog": today_report.get("timing_catalog"),
        "services_by_staff": today_report.get("services_by_staff"),
    }


def _remember_who_to_invite_source(
    load_check: Any,
    timezone_name: str,
    company_id: str,
    timing_catalog: Any = None,
    services_by_staff: Any = None,
) -> None:
    """Сохранить уже загруженные смены и записи для закладки подбора.

    Каталог таймингов и услуги мастеров сохраняются вместе с ними: без них
    «Дозагрузка мастеров» не может проверить, помещается ли услуга мастера
    в свободный интервал, и сообщает «каталог таймингов недоступен».
    """
    st.session_state[WHO_TO_INVITE_STATE_KEY] = {
        "load_check": load_check,
        "timezone_name": timezone_name,
        "company_id": company_id,
        "timing_catalog": timing_catalog,
        "services_by_staff": services_by_staff,
    }


def _render_who_to_invite_section() -> None:
    """Закладка «Кого позвать» на сменах и записях сегодняшнего дня филиала.

    Если в «Расписании» загружена другая дата, закладка сама загружает смены и
    записи на сегодня филиала: горизонт экрана (сегодня, завтра, послезавтра)
    совпадает с горизонтом файла. Отдельного загрузчика по всем филиалам нет.
    """
    source = st.session_state.get(WHO_TO_INVITE_STATE_KEY)
    if not isinstance(source, dict):
        st.subheader(SECTION_WHO_TO_INVITE)
        st.caption(
            "Только подбор: сообщения не отправляются, записи в YCLIENTS не "
            "создаются и не меняются."
        )
        st.info(
            "Смены и записи филиала ещё не загружены. Откройте раздел "
            "«Расписание» и загрузите данные — закладка использует уже "
            "полученные смены и записи, отдельной загрузки окон нет."
        )
        return
    company_id = str(source.get("company_id") or "78021")
    timezone_name = source.get("timezone_name")
    work_date = branch_today(company_id, timezone_name=timezone_name)
    load_check = source.get("load_check")
    days = tuple(getattr(load_check, "days", ()) or ())
    if work_date not in days:
        try:
            with st.spinner("Загружаю расписание на сегодня филиала…"):
                source = _load_invite_inputs(company_id, work_date)
        except Exception as exc:  # noqa: BLE001 - работаем на прежней загрузке
            st.warning(
                f"Расписание на {work_date:%d.%m.%Y} не загружено: {exc}. "
                "Взяты смены последней загрузки — горизонт может отличаться."
            )
    render_who_to_invite(
        load_check=source.get("load_check"),
        timezone_name=source.get("timezone_name"),
        company_id=company_id,
        timing_catalog=source.get("timing_catalog"),
    )


def _render_master_backfill_section() -> None:
    """Вкладка «Дозагрузка мастеров» на уже загруженных сменах и записях.

    Повторной загрузки нет: данные берутся из того же состояния, что и
    «Кого позвать». Если `LoadCheck` отсутствует, показывается сообщение
    «Откройте раздел “Расписание”, чтобы загрузить данные».
    """
    source = st.session_state.get(WHO_TO_INVITE_STATE_KEY)
    if not isinstance(source, dict):
        st.subheader(SECTION_MASTER_BACKFILL)
        st.info(MASTER_BACKFILL_NO_DATA)
        return
    render_master_backfill(
        load_check=source.get("load_check"),
        timezone_name=source.get("timezone_name"),
        company_id=str(source.get("company_id") or "78021"),
        timing_catalog=source.get("timing_catalog"),
        services_by_staff=source.get("services_by_staff"),
    )


def main() -> None:
    st.set_page_config(
        page_title="YCLIENTS — расписание мастеров",
        page_icon="📊",
        layout="wide",
    )
    st.title("Расписание мастеров")

    section = st.radio(
        "Раздел",
        [
            SECTION_SCHEDULE,
            SECTION_CATALOG,
            SECTION_CLIENT_HISTORY,
            SECTION_WHO_TO_INVITE,
            SECTION_MASTER_BACKFILL,
        ],
        horizontal=True,
        label_visibility="collapsed",
        key="main-section",
    )
    if section == SECTION_CATALOG:
        render_services_catalog()
        return
    if section == SECTION_CLIENT_HISTORY:
        render_visit_history()
        return
    if section == SECTION_WHO_TO_INVITE:
        _render_who_to_invite_section()
        return
    if section == SECTION_MASTER_BACKFILL:
        _render_master_backfill_section()
        return

    try:
        company_ids = configured_company_ids()
    except ValueError as exc:
        st.error(f"Ошибка настройки филиалов: {exc}")
        return
    filter_columns = st.columns([1, 1, 1, 1, 1])
    company_id = filter_columns[0].selectbox(
        "Филиал",
        company_ids,
        format_func=lambda item: f"Филиал {item}",
    )
    selected_date = filter_columns[1].date_input("Дата", value=date.today())
    if filter_columns[2].button("Обновить", type="primary"):
        st.cache_data.clear()

    @st.cache_data(ttl=300, show_spinner=False)
    def get_report(day: date, company: str) -> list[dict[str, Any]]:
        return load_three_day_report(day, company)

    @st.cache_data(ttl=300, show_spinner=False)
    def get_shifts_check(day: date, company: str) -> ShiftsCheck:
        return load_shifts_check(company, start_day=day)

    try:
        with st.spinner("Загружаю расписание и записи…"):
            report = get_report(selected_date, company_id)
    except Exception as exc:
        st.error(f"Не удалось загрузить данные YCLIENTS: {exc}")
        return
    if not report:
        st.info("На выбранную дату данные не получены.")
        return

    day_report = report[0]
    try:
        service_rules = load_recommendation_rules()
    except RecommendationCatalogError as exc:
        st.error(f"Не удалось загрузить правила услуг: {exc}")
        service_rules = {}

    try:
        max_shift_minutes, min_notice_hours = reschedule_policy_from_env()
        policy_loaded = True
    except ValueError as exc:
        st.error(f"Некорректная настройка переносов: {exc}")
        max_shift_minutes, min_notice_hours = 30, 24
        policy_loaded = False

    move_denials_path = ROOT / "dashboard" / ".data" / "reschedule_overrides.json"
    try:
        move_denials = load_move_denials(move_denials_path)
        denials_loaded = True
    except ValueError as exc:
        st.error(str(exc))
        move_denials = set()
        denials_loaded = False

    last_loaded = day_report["loaded_at"].astimezone().strftime("%d.%m.%Y %H:%M:%S %Z")
    filter_columns[3].caption(f"Последняя загрузка: {last_loaded}")
    filter_columns[4].caption("Обновление кэша: 5 мин.")
    st.caption(
        "Часовой пояс филиала не настроен; время показано как получено от YCLIENTS."
    )

    services_by_staff = day_report["services_by_staff"]
    staff = day_report["staff"]

    # Часы салона задают только границы отображения ленты; смены не подменяют.
    try:
        branch_settings = BranchSettingsStore().load(company_id)
    except BranchSettingsError as exc:
        st.warning(f"Настройки филиала недоступны: {exc}. Показаны значения по умолчанию.")
        branch_settings = BranchSettings(company_id=company_id)
    timeline_window = (
        branch_settings.day_start_minutes,
        branch_settings.day_end_minutes,
    )

    # Смены загружаются один раз и используются и лентой, и таблицей проверки.
    shifts_check: ShiftsCheck | None = None
    shifts_error: str | None = None
    try:
        with st.spinner("Загружаю график смен…"):
            shifts_check = get_shifts_check(selected_date, company_id)
    except ShiftsCheckError as exc:
        shifts_error = str(exc)
    feed_shifts = select_feed_shifts(
        day=selected_date,
        shifts=shifts_check,
        staff=staff,
        error=shifts_error,
    )

    direction_map = _staff_direction_map(services_by_staff, service_rules)
    directions = sorted(
        {
            direction
            for staff_directions in direction_map.values()
            for direction in staff_directions
        }
    )
    direction_col, staff_col, service_col = st.columns([1, 1, 2])
    selected_direction = direction_col.selectbox(
        "Направление",
        ["Все направления", *directions],
    )
    # В ленте и в выборе мастеров участвуют только мастера с подтверждённой
    # непустой сменой на выбранную дату. Технический мастер «Предварительная
    # запись» скрыт; его визиты остаются в day_report, расчёты не меняются.
    hidden_staff_ids = set(
        shifts_check.technical_staff_ids
        if shifts_check is not None
        else feed_shifts.technical_staff_ids
    )
    feed_staff_ids = set(feed_shifts.staff_ids)
    staff_options = _feed_staff_options(
        staff,
        feed_staff_ids,
        hidden_staff_ids,
        direction_map,
        selected_direction,
    )
    all_staff_ids = [item["staff_id"] for item in staff_options]
    selected_staff_ids = staff_col.multiselect(
        "Мастера",
        all_staff_ids,
        default=all_staff_ids,
        format_func=lambda staff_id: next(
            (item["name"] for item in staff_options if item["staff_id"] == staff_id),
            staff_id,
        ),
    )
    filtered_staff_ids = set(selected_staff_ids)
    target_services: dict[str, str] = {}
    for staff_id in filtered_staff_ids:
        for service in services_by_staff.get(staff_id, []):
            service_id = normalize_identifier(service.get("service_id"))
            if (
                service_id is not None
                and service_rules.get(service_id, {}).get("allow_reschedule_target") is True
            ):
                target_services[service_id] = str(
                    service.get("title") or service.get("name") or service_id
                )
    target_options = ["Все целевые услуги", *sorted(target_services)]
    selected_target_service = service_col.selectbox(
        "Целевая услуга",
        target_options,
        format_func=lambda item: (
            item if item == "Все целевые услуги"
            else f"{target_services[item]} · ID {item}"
        ),
    )
    target_service_id = (
        None if selected_target_service == "Все целевые услуги"
        else selected_target_service
    )

    appointment_intervals: dict[str, list[TimeInterval]] = {}
    complete_appointment_times = True
    for appointment in day_report["appointments"]:
        if appointment.ends_at is None:
            complete_appointment_times = False
            continue
        appointment_intervals.setdefault(appointment.staff_id, []).append(
            (appointment.starts_at, appointment.ends_at)
        )
    free_intervals = calculate_free_intervals(
        day_report["work_intervals"],
        appointment_intervals,
        day_report["break_intervals"],
        day_report["blocked_intervals"],
        records_complete=day_report["records_complete"] and complete_appointment_times,
        breaks_complete=day_report["breaks_complete"],
        blocks_complete=day_report["blocks_complete"],
    )

    target_slots = [
        slot
        for slot in day_report["target_service_slots"]
        if slot.staff_id in filtered_staff_ids
        and (
            target_service_id is None
            or slot.service_id == target_service_id
        )
    ]
    extra_booking_counts = count_non_overlapping_bookings(
        free_intervals,
        target_slots,
        service_availability_complete=day_report["target_availability_complete"],
        buffers_complete=day_report["buffers_complete"],
        resource_constraints_complete=day_report["resource_constraints_complete"],
    )

    if selected_target_service != "Все целевые услуги":
        filtered_rules = {
            service_id: rule
            for service_id, rule in service_rules.items()
            if service_id == selected_target_service
        }
    else:
        filtered_rules = service_rules
    selected_denials = {
        record_id
        for branch, record_id in move_denials
        if branch == company_id
    }
    now = datetime.now(
        day_report["appointments"][0].starts_at.tzinfo
        if day_report["appointments"]
        else None
    )
    recommendations = recommend_useful_moves(
        company_id,
        [
            appointment for appointment in day_report["appointments"]
            if appointment.staff_id in filtered_staff_ids
        ],
        [
            slot for slot in day_report["move_start_slots"]
            if slot.staff_id in filtered_staff_ids
        ],
        target_slots,
        filtered_rules,
        work_intervals=day_report["work_intervals"],
        break_intervals=day_report["break_intervals"],
        blocked_intervals=day_report["blocked_intervals"],
        now=now,
        records_complete=day_report["records_complete"],
        shifts_complete=day_report["shifts_complete"],
        breaks_complete=day_report["breaks_complete"],
        blocks_complete=day_report["blocks_complete"],
        move_start_availability_complete=day_report[
            "move_start_availability_complete"
        ],
        target_availability_complete=day_report["target_availability_complete"],
        buffers_complete=day_report["buffers_complete"],
        resource_constraints_complete=day_report["resource_constraints_complete"],
        denied_record_ids=selected_denials,
        max_shift_minutes=max_shift_minutes,
        min_notice_hours=min_notice_hours,
        limit=3,
    ) if policy_loaded and denials_loaded else []

    tabs = st.tabs(
        ["Расписание", "Журнал и диагностика", "Настройки", "История клиентов"]
    )
    with tabs[0]:
        st.subheader("Лента дня")
        st.markdown(
            '<div class="timeline-legend">'
            '<span>🟥 Занято</span><span>🟩 Свободно</span>'
            '<span>🟨 Перерыв</span><span>⬜ Вне смены</span>'
            '<span>⬚ Нет данных</span></div>',
            unsafe_allow_html=True,
        )
        _render_timeline_styles()
        staff_by_id = {item["staff_id"]: item for item in staff}
        display_shifts = _display_shift_minutes(shifts_check, selected_date)
        _render_out_of_range_notice(
            branch_settings,
            selected_date,
            display_shifts,
            day_report["appointments"],
            staff_by_id,
        )

        visible_staff = sorted(
            filtered_staff_ids & feed_staff_ids,
            key=lambda staff_id: staff_by_id[staff_id]["name"].casefold(),
        )
        _render_feed_shifts_notice(feed_shifts)
        for staff_id in visible_staff:
            item = staff_by_id[staff_id]
            staff_name = item["name"]
            percent = workload_percent(
                staff_id,
                day_report["work_intervals"],
                appointment_intervals,
                day_report["break_intervals"],
                day_report["blocked_intervals"],
                records_complete=day_report["records_complete"]
                and complete_appointment_times,
                shifts_complete=day_report["shifts_complete"],
                breaks_complete=day_report["breaks_complete"],
                blocks_complete=day_report["blocks_complete"],
            )
            columns = st.columns([1.4, 7, 1])
            columns[0].markdown(f"**{staff_name}**")
            columns[0].caption(
                f"Загрузка: {percent}%" if percent is not None else "Загрузка: нет данных"
            )
            columns[1].markdown(
                _timeline_html(
                    staff_id,
                    day_report,
                    day_report["appointments"],
                    free_intervals,
                    target_slots,
                    target_service_id,
                    display_shift_minutes=display_shifts,
                    window=timeline_window,
                ),
                unsafe_allow_html=True,
            )
            shift_minutes = display_shifts.get(staff_id, [])
            if shift_minutes:
                shift_text = ", ".join(
                    f"{start // 60:02d}:{start % 60:02d}–"
                    f"{end // 60:02d}:{end % 60:02d} "
                    f"({end - start:g} мин.)"
                    for start, end in shift_minutes
                )
                columns[0].caption(f"Смена: {shift_text}")
            is_open = st.session_state.get("expanded_staff_id") == staff_id
            if columns[2].button(
                "Скрыть" if is_open else "Подробнее",
                key=f"staff-details-{company_id}-{selected_date}-{staff_id}",
            ):
                st.session_state["expanded_staff_id"] = None if is_open else staff_id
                st.rerun()

            intervals = (
                free_intervals.get(staff_id, [])
                if free_intervals is not None
                else []
            )
            if intervals:
                st.caption(f"{staff_name} · свободно: {_format_intervals(intervals)}")
            elif free_intervals is None:
                st.caption(f"{staff_name} · интервалы: нет данных о сменах/перерывах.")

            if is_open:
                _render_appointment_details(
                    staff_id,
                    day_report,
                    service_rules,
                    move_denials,
                    move_denials_path,
                )

        if not visible_staff and feed_staff_ids:
            st.info("Для выбранных фильтров мастеров нет.")

        st.subheader("Полезные переносы")
        if recommendations:
            for item in recommendations[:3]:
                with st.container(border=True):
                    st.markdown(
                        f"**{item['scenario_type']} · {item['staff_name']}** — "
                        f"запись `{item['record_id']}` · {item['appointment_service']}"
                    )
                    st.write(
                        f"{item['old_start']:%H:%M} → {item['new_start']:%H:%M} "
                        f"({item['shift_minutes']:+d} мин.) · "
                        f"{item['target_service_name']} · "
                        f"вместимость {item['capacity_before']} → {item['capacity_after']}"
                    )
        elif all(
            day_report[key]
            for key in (
                "records_complete",
                "shifts_complete",
                "breaks_complete",
                "blocks_complete",
                "move_start_availability_complete",
                "target_availability_complete",
                "buffers_complete",
                "resource_constraints_complete",
            )
        ):
            st.info("Полезных переносов не найдено")
        else:
            st.info(
                "Рекомендации недоступны: нет полного подтверждённого набора смен, "
                "перерывов, блокировок и доступности записей."
            )

        if target_service_id is not None:
            if extra_booking_counts is None:
                st.caption("Вместимость выбранной услуги: нет подтверждённых данных.")
            else:
                st.caption(
                    f"Непересекающихся записей для выбранной услуги: "
                    f"{sum(extra_booking_counts.values())}"
                )

        render_records_check(company_id)
        render_records_quality(
            build_records_quality(
                company_id=company_id,
                days=[
                    day_report["date"] + timedelta(days=offset)
                    for offset in range(len(report))
                ],
                appointments=[
                    appointment
                    for item in report
                    for appointment in item["appointments"]
                ],
                staff=staff,
                timing_catalog=day_report["timing_catalog"],
            )
        )
        render_shifts_check(company_id, loaded=shifts_check, error=shifts_error)
        if shifts_check is not None:
            load_check_for_invites = build_load_check(
                company_id=company_id,
                shifts=shifts_check,
                appointments=[
                    appointment
                    for item in report
                    for appointment in item["appointments"]
                ],
            )
            # Закладка «Кого позвать» и «Дозагрузка мастеров» используют эти
            # же смены, записи и каталог таймингов: отдельной загрузки окон
            # по всем филиалам нет.
            _remember_who_to_invite_source(
                load_check=load_check_for_invites,
                timezone_name=shifts_check.timezone_name,
                company_id=company_id,
                timing_catalog=day_report.get("timing_catalog"),
                services_by_staff=day_report.get("services_by_staff"),
            )
            render_load_check(load_check_for_invites)
        else:
            with st.expander("Проверка загрузки и окон", expanded=False):
                st.warning(
                    "Расчёт по полученным сменам и записям; неподтверждённые "
                    "перерывы и блокировки не учтены."
                )
                st.error(
                    "Смены не загружены: "
                    + (shifts_error or "график недоступен.")
                    + " Загрузка и свободные окна не рассчитываются."
                )
            with st.expander("Проверка переносов", expanded=False):
                st.warning(
                    "Неподтверждённые перерывы и блокировки: любой сценарий "
                    "требует ручной проверки и не передаётся в подбор клиентов."
                )
                st.error(
                    "Смены не загружены: "
                    + (shifts_error or "график недоступен.")
                    + " Переносы не рассчитываются."
                )

        if shifts_check is not None:
            render_move_check(
                build_move_check(
                    company_id=company_id,
                    day=selected_date,
                    shifts=shifts_check,
                    appointments=[
                        appointment
                        for item in report
                        for appointment in item["appointments"]
                    ],
                    service_rules=service_rules,
                    services_by_staff=services_by_staff,
                    settings=branch_settings,
                    now=datetime.now(ZoneInfo(shifts_check.timezone_name)),
                )
            )

    with tabs[1]:
        st.subheader("Журнал записей")
        if day_report["appointments"]:
            st.dataframe(
                [
                    {
                        "ID записи": appointment.record_id,
                        "Мастер": appointment.staff_name,
                        "Время": appointment.starts_at.isoformat(),
                        "Услуги": ", ".join(appointment.service_names),
                        "ID услуг": ", ".join(appointment.service_ids),
                        "Длительность, мин": appointment.duration_minutes,
                        "Статус": appointment.status,
                    }
                    for appointment in day_report["appointments"]
                ],
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("Записи не найдены.")
        with st.expander("Диагностика и источники"):
            st.write(
                {
                    "records_complete": day_report["records_complete"],
                    "shifts_complete": day_report["shifts_complete"],
                    "breaks_complete": day_report["breaks_complete"],
                    "blocks_complete": day_report["blocks_complete"],
                    "move_start_availability_complete": day_report[
                        "move_start_availability_complete"
                    ],
                    "target_availability_complete": day_report[
                        "target_availability_complete"
                    ],
                    "buffers_complete": day_report["buffers_complete"],
                    "resource_constraints_complete": day_report[
                        "resource_constraints_complete"
                    ],
                    "last_loaded": last_loaded,
                }
            )
            if day_report["records_error"]:
                st.error(day_report["records_error"])
            st.caption(
                "Формула загрузки: занятые минуты / (минуты смены − перерывы − "
                "блокировки). При отсутствии любого источника процент не рассчитывается."
            )
            if day_report["book_times_points"]:
                st.caption("Ответы /book_times — отдельные точки начала, не интервалы.")

    with tabs[2]:
        render_branch_settings(company_ids)
        st.divider()
        render_recommendation_settings()

    with tabs[3]:
        render_client_history()


if __name__ == "__main__":
    main()
