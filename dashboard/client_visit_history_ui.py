"""Раздел «История клиентов»: сверка состоявшихся визитов по всем филиалам.

Загрузка выполняется только по кнопке и охватывает все филиалы, доступные
текущему `user_token` YCLIENTS (`GET /companies?my=1`). Выбор филиала, периода,
страницы и клиента обращается только к локальной SQLite: сетевых запросов при
обычных кликах нет.

Список клиентов не загружается целиком: он читается страницами через SQL
`LIMIT`/`OFFSET` с поиском по `client_key`. Сводка, страница клиентов и
периодичность кэшируются по `data_version`, филиалу и периоду; версия
увеличивается только после успешной записи истории, поэтому неудачная
загрузка кэш не сбрасывает.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

import streamlit as st
from dotenv import load_dotenv

import export_yclients as yclients
from dashboard.branch_settings import default_branch_settings_path
from dashboard.client_history import (
    future_days_from_env,
    history_months_from_env,
    selected_period,
)
from dashboard.client_periodicity import (
    ClientPeriodicity,
    load_client_periodicity_page,
)
from dashboard.client_profiles import (
    STAFF_INACTIVE,
    STAFF_STATUS_HINT,
    ClientProfile,
    category_catalog,
    load_client_profiles_page,
    profile_summary_rows,
    staff_statuses,
)
from dashboard.services_catalog import (
    ServiceCatalogSourceError,
    default_export_path,
    read_export_catalog,
)
from dashboard.visit_history import (
    ALL_COMPANIES,
    DEFAULT_CLIENT_PAGE_SIZE,
    NEEDS_REVIEW,
    STATUS_COMPLETE,
    ClientVisit,
    VisitHistoryError,
    VisitHistoryStore,
    sync_all_visit_history_paged,
)
from dashboard.yclients_data import create_visit_history_branches


ROOT = Path(__file__).resolve().parents[1]
STORE_PATH = default_branch_settings_path()
PROGRESS_KEY = "visit-history-progress"
FAILURE_KEY = "visit-history-error"
CLIENT_KEY = "visit-history-client"
BRANCH_FILTER_KEY = "visit-history-branch-filter"
PERIOD_KEY = "visit-history-period"
PAGE_KEY = "visit-history-page"
PAGE_SIZE_KEY = "visit-history-page-size"
PAGE_LAST_KEY = "visit-history-page-applied"
SEARCH_KEY = "visit-history-search"
SEARCH_LAST_KEY = "visit-history-search-applied"
CACHE_KEY = "visit-history-cache"
PROFILE_KEY = "visit-history-profile"

PAGE_SIZE = DEFAULT_CLIENT_PAGE_SIZE

STATUS_TITLES = {
    STATUS_COMPLETE: "полная",
    "partial": "неполная",
    "error": "ошибка",
    None: "не загружался",
}


class VisitHistoryLoadError(Exception):
    """Не удалось получить список филиалов или загрузить историю."""


def render_visit_history() -> None:
    load_dotenv(ROOT / ".env")
    st.subheader("История клиентов")
    st.caption(
        "Состоявшиеся визиты по локальной базе SQLite. Загрузка охватывает все "
        "филиалы, доступные токену YCLIENTS, и выполняется только по кнопке. "
        "Телефоны и переписки не загружаются; сообщения и задачи не создаются."
    )

    try:
        default_months = history_months_from_env()
        default_future_days = future_days_from_env()
    except ValueError as exc:
        st.error(str(exc))
        return

    try:
        default_start, default_end = selected_period(
            history_months=default_months,
            future_days=default_future_days,
        )
    except ValueError as exc:
        st.error(str(exc))
        return

    columns = st.columns([1, 1, 2])
    start_date = columns[0].date_input(
        "Начало периода",
        value=default_start,
        key="visit-history-start",
    )
    end_date = columns[1].date_input(
        "Окончание периода",
        value=default_end,
        key="visit-history-end",
    )
    columns[2].caption(
        f"Период по умолчанию — последние {default_months} мес. и будущие "
        f"записи на {default_future_days} дн.: "
        f"{default_start:%d.%m.%Y} — {default_end:%d.%m.%Y}. "
        "Загрузка — по всем доступным филиалам."
    )

    load_columns = st.columns([1, 1, 2])
    if load_columns[0].button(
        "Загрузить историю по всем филиалам", type="primary"
    ):
        _load(start_date, end_date)
    if load_columns[1].button(
        "Перезагрузить всё",
        help=(
            "Запросить заново все филиалы, включая уже загруженные за этот "
            "период. Обычная загрузка пропускает филиалы с полным периодом, "
            "поэтому прерванную загрузку можно продолжить."
        ),
    ):
        _load(start_date, end_date, skip_completed=False)
    load_columns[2].caption(
        "Обычная загрузка пропускает филиалы, уже загруженные за выбранный "
        "период: прерванную загрузку можно продолжить. «Перезагрузить всё» "
        "запрашивает все филиалы заново. Не переключайте раздел до "
        "завершения — прерывание оставит период филиала неполным."
    )

    failure = st.session_state.get(FAILURE_KEY)
    if failure:
        st.error(
            f"Загрузка не завершена и не помечена полной: {failure}. "
            "Ранее сохранённые записи не удалены."
        )

    try:
        store = VisitHistoryStore(STORE_PATH)
        branches = store.branches(start_date, end_date)
        data_version = store.data_version()
    except VisitHistoryError as exc:
        st.error(str(exc))
        return

    _render_branches(branches)
    _render_progress()

    branch_ids = [branch.company_id for branch in branches]
    filter_options = [ALL_COMPANIES, *branch_ids]
    filter_key = (
        f"{start_date.isoformat()}—{end_date.isoformat()}—{data_version}"
    )
    if st.session_state.get(PERIOD_KEY) != filter_key:
        st.session_state[PERIOD_KEY] = filter_key
        st.session_state.pop(BRANCH_FILTER_KEY, None)
        st.session_state.pop(PAGE_KEY, None)
        st.session_state.pop(CLIENT_KEY, None)

    selected_branch = st.selectbox(
        "Филиал (фильтр уже загруженных данных)",
        filter_options,
        format_func=lambda value: (
            "Все филиалы" if value == ALL_COMPANIES else _branch_label(branches, value)
        ),
        key=BRANCH_FILTER_KEY,
    )

    cache = _cache_section(data_version)
    cache_key = f"summary|{data_version}|{selected_branch}|{filter_key}"
    summary = cache.get(cache_key)
    if summary is None:
        try:
            summary = store.summary(selected_branch, start_date, end_date)
        except VisitHistoryError as exc:
            st.error(str(exc))
            return
        _cache_replace(cache, cache_key, summary, keep=16)

    _render_summary(summary)
    _render_client_section(
        store,
        start_date,
        end_date,
        selected_branch,
        data_version,
    )


def _cache_section(data_version: int) -> dict[str, Any]:
    """Кэш раздела в `session_state`, привязанный к `data_version`.

    Ключи всех записей начинаются с версии, поэтому после успешной загрузки
    старые записи не используются и удаляются.
    """
    cache = st.session_state.get(CACHE_KEY)
    if not isinstance(cache, dict):
        cache = {}
        st.session_state[CACHE_KEY] = cache
    stale = [
        key
        for key in cache
        if len(key.split("|")) < 2 or key.split("|")[1] != str(data_version)
    ]
    for key in stale:
        cache.pop(key, None)
    return cache


def _cache_replace(
    cache: dict[str, Any],
    cache_key: str,
    value: Any,
    *,
    keep: int = 8,
) -> None:
    """Положить значение в кэш, вытеснив самые старые записи."""
    cache[cache_key] = value
    while len(cache) > keep:
        cache.pop(next(iter(cache)))


def _render_client_section(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    selected_branch: str,
    data_version: int,
) -> None:
    """Постраничный список клиентов, визиты и периодичность выбранного клиента."""
    st.markdown("**Клиенты (объединение по телефону, страницами)**")
    st.caption(
        "Список читается из SQLite страницами с поиском по ключу телефона: "
        "весь список клиентов не загружается. Выбор клиента и страницы "
        "локальный, запросов к YCLIENTS нет."
    )

    controls = st.columns([2, 1, 1])
    search = controls[0].text_input(
        "Поиск по телефону (ключ)",
        key=SEARCH_KEY,
        placeholder="например, 916311",
    )
    if st.session_state.get(SEARCH_LAST_KEY) != search:
        # Новый поиск всегда начинается с первой страницы.
        st.session_state[SEARCH_LAST_KEY] = search
        st.session_state[PAGE_KEY] = 1
    page_size = controls[1].selectbox(
        "На странице",
        _page_size_options(),
        index=_page_size_options().index(PAGE_SIZE),
        key=PAGE_SIZE_KEY,
    )
    page_number = controls[2].number_input(
        "Страница",
        min_value=1,
        step=1,
        value=1,
        key=PAGE_KEY,
    )

    offset = (int(page_number) - 1) * int(page_size)
    page_signature = f"{selected_branch}|{offset}|{page_size}|{search}"
    if st.session_state.get(PAGE_LAST_KEY) != page_signature:
        # Новая страница может не содержать ранее выбранного клиента.
        st.session_state[PAGE_LAST_KEY] = page_signature
        st.session_state.pop(CLIENT_KEY, None)
    cache = _cache_section(data_version)
    cache_key = (
        f"clients|{data_version}|{selected_branch}|"
        f"{start_date.isoformat()}|{end_date.isoformat()}|"
        f"{page_size}|{offset}|{search}"
    )
    view = cache.get(cache_key)
    if view is None:
        try:
            view = _load_client_page_view(
                store, start_date, end_date, selected_branch,
                page_size, offset, search,
            )
        except (VisitHistoryError, ValueError) as exc:
            st.error(str(exc))
            return
        _cache_replace(cache, cache_key, view)
    clients, profiles, page, visits_by_key = view

    pages_total = max(1, -(-page.total // page_size))
    st.caption(
        f"Клиентов с визитами: {page.total}; показана страница "
        f"{int(page_number)} из {pages_total} (по {page_size}). "
        + (
            f"Поиск по цифрам: {page.search}."
            if page.search
            else "Поиск не задан: показаны первые клиенты по порядку."
        )
    )
    if not page.clients:
        st.info("По выбранным условиям клиентов нет.")
        return

    selected_key = st.selectbox(
        "Телефон (нормализованный ключ) — просмотр визитов",
        [group.client_key for group in page.clients],
        format_func=lambda value: _client_option_label(page.clients, value),
        key=CLIENT_KEY,
    )
    selected_group = next(
        (group for group in page.clients if group.client_key == selected_key),
        None,
    )
    _render_client_details(
        selected_key,
        selected_group,
        visits_by_key.get(selected_key, []),
    )
    st.markdown("**Профили клиентов по категориям услуг**")
    st.caption(
        "Категории укрупнены до трёх направлений: «Ногтевой сервис», "
        "«Парикмахерский зал», «Косметология»; услуги вне их — «Другое». "
        "Детальная группировка прайса не меняется, она только сворачивается. "
        "Категории не смешиваются: по каждой отдельно считаются визиты, "
        "последний визит, средний и медианный интервал, актуальный мастер и его "
        "доля в последних визитах. «Персональный мастер» — подтверждённо "
        "работающий мастер с 70%+ последних визитов категории (окно до 5 "
        "визитов), «мастер не важен» — визитов достаточно, но доля ниже или "
        "статус мастера не подтверждён, «мало данных» — меньше трёх визитов, "
        "«нет данных» — визитов к работающим мастерам нет. Мастер с "
        "неизвестным статусом не становится персональным автоматически. "
        "Будущие записи визитами не считаются. Подтверждение записи делается "
        "за 12 часов до визита, поэтому «Ожидание» не считается подтверждённой "
        "записью, но показывается отдельным значением и не скрывается: "
        "«Подтверждена: 12.11.2026, услуга» и «Ожидание: 12.11.2026, услуга». "
        "Прочерк — только если будущих записей нет вообще. Горизонт будущих "
        "записей — 30 календарных дней вперёд. Категория записи определяется "
        "по её услугам; если определить нельзя — «категория не "
        "определена». Уволенные мастера остаются в "
        "истории и периодичности, но не бывают актуальными персональными "
        "мастерами и не предлагаются в рекомендациях."
    )
    st.dataframe(
        profile_summary_rows(profiles),
        use_container_width=True,
        hide_index=True,
        column_config={
            "Категории и основной мастер": st.column_config.TextColumn(width="large"),
            "Статус привязанности": st.column_config.TextColumn(width="large"),
            "После увольнения": st.column_config.TextColumn(width="medium"),
            "Будущая запись": st.column_config.TextColumn(width="large"),
            "Будущая запись по категориям": st.column_config.TextColumn(width="large"),
        },
    )
    if any(profile.needs_win_back for profile in profiles):
        st.warning(
            "Есть клиенты, которые перестали ходить после увольнения мастера "
            "(«Вернуть клиента: да»). Сообщения и приглашения на этом этапе не "
            "отправляются."
        )
    if any(profile.needs_staff_status for profile in profiles):
        st.info(
            "У части мастеров нет статуса в источнике данных: "
            "нужен статус сотрудника в источнике данных. "
            "Такие мастера не считаются уволенными."
        )
    _render_category_details(profiles)


def _render_category_details(profiles: list[ClientProfile]) -> None:
    """Подробности по категориям выбранного клиента страницы."""
    if not profiles:
        return
    st.markdown("**Периодичность по категориям выбранного клиента**")
    labels = {
        profile.client_key: (
            f"{profile.client_key} — {profile.client_name or 'имя не указано'}"
            f", визитов {profile.visit_count}"
        )
        for profile in profiles
    }
    selected_key = st.selectbox(
        "Клиент для просмотра категорий",
        [profile.client_key for profile in profiles],
        format_func=lambda value: labels.get(value, value),
        key=PROFILE_KEY,
    )
    profile = next(
        (item for item in profiles if item.client_key == selected_key), None
    )
    if profile is None or not profile.categories:
        st.info("По этому клиенту нет распознанных категорий услуг.")
        return
    st.dataframe(
        _category_rows(profile),
        use_container_width=True,
        hide_index=True,
        column_config={
            "Категория": st.column_config.TextColumn(width="medium"),
            "Основной мастер": st.column_config.TextColumn(width="medium"),
        },
    )


def _category_rows(profile: ClientProfile) -> list[dict[str, Any]]:
    """Строки таблицы категорий одного клиента."""
    rows: list[dict[str, Any]] = []
    for item in profile.categories:
        rows.append(
            {
                "Категория": item.category,
                "Визитов": item.visit_count,
                "Последний визит": (
                    item.last_visit.strftime("%d.%m.%Y") if item.last_visit else "—"
                ),
                "Средний интервал, дн.": _interval_text(item.average_interval_days),
                "Медианный интервал, дн.": _interval_text(item.median_interval_days),
                "Актуальный мастер": item.main_master_name or "—",
                "Доля последних визитов": (
                    f"{item.share:.0%}" if item.main_master else "—"
                ),
                "Мастер по истории": (
                    f"{item.history_master.staff_name}"
                    f" ({item.history_share:.0%})"
                    if item.history_master is not None
                    else "—"
                ),
                "Статус привязанности": item.affinity_status,
                "Статус мастера": item.main_master_status,
                "После увольнения": item.churn_status,
                "Вернуть клиента": "да" if item.needs_win_back else "нет",
                "Подтверждённая запись": (
                    "да" if item.has_confirmed_booking else "нет"
                ),
                "Ожидает подтверждения": (
                    "да" if item.has_pending_booking else "нет"
                ),
                "Будущая запись": item.future_booking_text,
                "Нужен статус": (
                    STAFF_STATUS_HINT if item.needs_staff_status else "—"
                ),
                "В рекомендациях": _recommendation_text(item),
            }
        )
    return rows


def _recommendation_text(item: Any) -> str:
    """Что делать с мастером в будущих рекомендациях."""
    if item.main_master is None:
        dismissed = [
            master for master in item.masters if master.dismissed
        ]
        if dismissed:
            return "не предлагать (уволен)"
        return "—"
    if item.main_master.dismissed:
        return "не предлагать (уволен)"
    if item.main_master.status == STAFF_INACTIVE:
        return "не предлагать (неактивен)"
    return "да" if item.recommended_master_id else "—"


def _page_size_options() -> list[int]:
    """Размеры страницы; первый вариант — размер по умолчанию."""
    return sorted({PAGE_SIZE, 10, 25, 100})


def _load_client_page_view(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    branch: str,
    page_size: int,
    offset: int,
    search: str,
) -> tuple[
    list[ClientPeriodicity],
    list[ClientProfile],
    Any,
    dict[str, list[ClientVisit]],
]:
    """Прочитать одну страницу: визиты, периодичность и профили по категориям."""
    catalog, statuses = _category_and_staff_metadata()
    clients, page, _ = load_client_periodicity_page(
        store,
        start_date,
        end_date,
        branch=branch,
        limit=page_size,
        offset=offset,
        search=search,
        catalog=catalog,
    )
    profiles, _ = load_client_profiles_page(
        store,
        start_date,
        end_date,
        branch=branch,
        limit=page_size,
        offset=offset,
        search=search,
        catalog=catalog,
        statuses=statuses,
    )
    visits_by_key = store.client_key_visits_many(
        ALL_COMPANIES,
        [group.client_key for group in page.clients],
        start_date,
        end_date,
    )
    return clients, profiles, page, visits_by_key


def _category_and_staff_metadata() -> tuple[dict[str, str], dict[str, str]]:
    """Категории услуг и статусы мастеров из выгрузки YCLIENTS.

    Читается только локальный файл выгрузки; сетевых запросов нет. Если файла
    нет, категория определяется по названию услуги, а статус мастера остаётся
    «неизвестный» — значения не выдумываются.
    """
    try:
        catalog = read_export_catalog(default_export_path())
    except ServiceCatalogSourceError:
        return {}, {}
    return category_catalog(catalog.rows), staff_statuses(catalog.staff)


def _periodicity_rows(clients: list[ClientPeriodicity]) -> list[dict[str, Any]]:
    """Строки таблицы периодичности по клиентам страницы."""
    return [
        {
            "Телефон (ключ)": item.client_key,
            "Клиент": item.client_name or "имя не указано",
            "Визитов": item.visit_count,
            "Последний визит": (
                item.last_visit.strftime("%d.%m.%Y") if item.last_visit else "—"
            ),
            "Дней с последнего": item.days_since_last_visit or "—",
            "Средний интервал, дн.": _interval_text(item.average_interval_days),
            "Медианный интервал, дн.": _interval_text(item.median_interval_days),
            "Предпочитаемый мастер": item.preferred_master_name or "—",
            "Категории услуг": ", ".join(item.preferred_categories) or "—",
            "Будущая запись": "да" if item.has_future_booking else "нет",
        }
        for item in clients
    ]


def _client_option_label(groups: tuple[Any, ...], client_key: str) -> str:
    group = next((item for item in groups if item.client_key == client_key), None)
    if group is None:
        return client_key
    return (
        f"{group.client_key} — визитов {group.visit_count}, филиалов "
        f"{len(group.company_ids)}"
        + (f" · {NEEDS_REVIEW}" if group.needs_review else "")
    )


def _interval_text(value: float | None) -> str:
    return f"{value:g}" if value is not None else "—"


def _load(
    start_date: date,
    end_date: date,
    *,
    skip_completed: bool = True,
) -> None:
    """Загрузить историю. ``skip_completed=False`` — принудительно всё заново."""
    st.session_state.pop(FAILURE_KEY, None)
    try:
        loader = create_visit_history_branches()
    except (yclients.YClientsError, ValueError) as exc:
        st.session_state[FAILURE_KEY] = f"список филиалов недоступен: {exc}"
        return
    if not loader.branches:
        st.session_state[FAILURE_KEY] = "токен не дал доступа ни к одному филиалу"
        return

    skip: set[str] = set()
    if skip_completed:
        try:
            skip = set(
                VisitHistoryStore(STORE_PATH).completed_companies(
                    start_date, end_date
                )
            )
        except VisitHistoryError:
            # Отметку полноты прочитать не удалось — грузим всё, как раньше.
            skip = set()

    total = len(loader.branches)
    pending = sum(
        1
        for branch in loader.branches
        if str(branch.get("company_id") or "") not in skip
    )
    progress = st.progress(
        0.0,
        text=(
            f"Загружаю филиалов: {pending} из {total} "
            f"(пропущено уже загруженных: {len(skip)})…"
            if skip
            else f"Загружаю {total} филиалов…"
        ),
    )
    done = 0

    def report(result: Any) -> None:
        nonlocal done
        done += 1
        progress.progress(
            min(done / pending, 1.0) if pending else 1.0,
            text=(
                f"Готово филиалов: {done} из {pending} "
                f"({result.company_title or result.company_id})"
            ),
        )

    def report_page(company_id: str, pages: int, records: int) -> None:
        # Доля филиала заранее неизвестна, поэтому полоса показывает переход
        # к следующему филиалу, а страницы — только текстом.
        progress.progress(
            min(done / pending, 1.0) if pending else 0.0,
            text=(
                f"Филиал {company_id}: страниц {pages}, записей {records}. "
                f"Готово филиалов: {done} из {pending}."
            ),
        )

    try:
        result = sync_all_visit_history_paged(
            STORE_PATH,
            loader.branches,
            start_date,
            end_date,
            loader.iter_pages,
            staff_by_company=loader.fetch_staff,
            on_branch_done=report,
            on_page_done=report_page,
            skip_companies=skip,
        )
    except (VisitHistoryError, yclients.YClientsError) as exc:
        st.session_state[FAILURE_KEY] = str(exc)
        return
    progress.progress(1.0, text="Загрузка завершена")
    st.session_state[PROGRESS_KEY] = result
    if not result.complete:
        failed = ", ".join(result.failed_companies) or "нет"
        st.session_state[FAILURE_KEY] = (
            f"неполные филиалы: {failed}"
            if not result.interrupted
            else result.interrupted
        )


def _branch_label(branches: list[Any], company_id: str) -> str:
    for branch in branches:
        if branch.company_id == company_id and branch.company_title:
            return f"{branch.company_title} (ID {company_id})"
    return f"Филиал {company_id}"


def _render_branches(branches: list[Any]) -> None:
    if not branches:
        st.info(
            "История ещё не загружена. Нажмите «Загрузить историю по всем филиалам»."
        )
        return
    st.markdown("**Филиалы последней загрузки**")
    st.dataframe(
        [
            {
                "Филиал": branch.company_title or "название не получено",
                "company_id": branch.company_id,
                "Записей": branch.rows,
                "Статус": STATUS_TITLES.get(branch.status, branch.status),
                "Ошибка": branch.error or "",
            }
            for branch in branches
        ],
        use_container_width=True,
        hide_index=True,
    )


def _render_progress() -> None:
    progress = st.session_state.get(PROGRESS_KEY)
    if progress is None:
        return
    failed = len(progress.failed_companies)
    complete = len(progress.branches) - failed
    st.caption(
        f"Общий прогресс: филиалов {complete} из {len(progress.branches)}; "
        f"записей получено {progress.total_fetched}, сохранено "
        f"{progress.total_stored}. "
        f"Полнота всей загрузки: {'полная' if progress.complete else 'неполная'}"
        + (f" ({progress.interrupted})" if progress.interrupted else "")
        + "."
    )


def _render_summary(summary: Any) -> None:
    scope = (
        "все филиалы"
        if summary.company_id == ALL_COMPANIES
        else f"филиал {summary.company_id}"
    )
    completeness = STATUS_TITLES.get(
        summary.coverage_status, summary.coverage_status
    )
    st.caption(
        f"Период: {summary.start_date:%d.%m.%Y} — {summary.end_date:%d.%m.%Y}; "
        f"охват: {scope}. Полнота загрузки: {completeness}. "
        f"Время обновления: {_format_timestamp(summary.updated_at)}."
    )
    metrics = st.columns(2)
    metrics[0].metric("Состоявшихся визитов", summary.visit_count)
    metrics[1].metric("Уникальных клиентов", summary.client_count)
    if summary.technical_excluded:
        st.caption(
            "Записи технического мастера «Предварительная запись» исключены из "
            f"аналитической выборки: {summary.technical_excluded}. Исходные "
            "данные YCLIENTS не изменяются."
        )
    if summary.clients_without_phone:
        st.caption(
            "Состоявшихся визитов без телефона: "
            f"{summary.clients_without_phone}. Такие записи не объединяются "
            "между филиалами."
        )
    if summary.loaded_companies:
        st.caption(
            "Загруженные филиалы: " + ", ".join(summary.loaded_companies) + "."
        )
    if summary.failed_companies:
        st.warning(
            "Неполные/неудачные филиалы: "
            + ", ".join(summary.failed_companies)
            + ". Период не считается полным."
        )
    if summary.complete and summary.visit_count == 0:
        st.info("За период состоявшихся визитов нет.")


def _render_client_details(
    selected_key: str,
    selected_group: Any,
    visits: list[ClientVisit],
) -> None:
    """Визиты выбранного клиента; уже прочитаны из SQLite для этой страницы."""
    st.markdown("**Просмотр истории клиента (объединение по телефону)**")
    st.caption(
        f"Состоявшихся визитов у ключа {selected_key}: "
        f"{selected_group.visit_count if selected_group else 0}; филиалы: "
        f"{', '.join(selected_group.company_ids) if selected_group else 'нет'}; "
        f"client_id: "
        f"{', '.join(selected_group.client_ids) if selected_group else 'нет'}."
    )
    if selected_group is not None and selected_group.needs_review:
        st.warning(
            "Один телефон встречается с разными именами клиентов — "
            f"требует проверки: {' / '.join(selected_group.names)}."
        )
    if not visits:
        st.info("У выбранного клиента нет состоявшихся визитов за период.")
        return
    st.dataframe(
        [_visit_row(visit) for visit in visits],
        use_container_width=True,
        hide_index=True,
        column_config={
            "Услуги": st.column_config.TextColumn(width="large"),
        },
    )


def _visit_row(visit: ClientVisit) -> dict[str, Any]:
    return {
        "Филиал": visit.company_title or visit.company_id,
        "company_id": visit.company_id,
        "Дата и время": _format_timestamp(visit.starts_at, with_seconds=False),
        "record_id": visit.record_id,
        "client_id": visit.client_id,
        "Клиент": visit.client_name or "имя не указано",
        "Мастер": visit.staff_name,
        "Услуги (количество)": _services_text(visit.services) or "нет данных",
        "Статус": visit.status,
    }


def _services_text(services: tuple[dict[str, Any], ...]) -> str:
    parts = []
    for service in services:
        amount = service.get("amount")
        suffix = f" ×{amount}" if isinstance(amount, int) and amount > 1 else ""
        parts.append(f"{service.get('name') or 'Услуга'}{suffix}")
    return ", ".join(parts)


def _format_timestamp(value: Any, *, with_seconds: bool = True) -> str:
    if not value:
        return "нет данных"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    return parsed.strftime(
        "%d.%m.%Y %H:%M:%S" if with_seconds else "%d.%m.%Y %H:%M"
    )
