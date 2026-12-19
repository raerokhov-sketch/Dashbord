"""Раздел «Кого позвать»: подбор клиентов под свободные окна.

Экран только показывает результат `dashboard/who_to_invite.py` и локальные
отметки «обработано». Сообщения не отправляются, записи в YCLIENTS не
создаются и не меняются, загрузка окон по всем филиалам не выполняется:
окна берутся из уже загруженных смен и записей выбранного филиала.

Данные для экрана передаются параметрами (`load_check`, `store`, `now`,
`timezone_name`), поэтому экранные тесты не делают сетевых запросов и не
трогают настоящую базу.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import monotonic, perf_counter
from typing import Any, Callable, Iterable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import streamlit as st

from dashboard.branch_settings import default_branch_settings_path
from dashboard.branch_config import BranchConfig, load_branch_config
from dashboard.call_results import (
    RESULT_BOOKED,
    RESULT_CALLBACK_LATER,
    RESULT_REFUSED,
    RESULT_RESCHEDULED,
    RESULT_CHOICES,
    CallResult,
    CallResultsError,
    call_results_path_near,
    callback_reminders,
    clear_result,
    load_legacy_results,
    load_results,
    record_result,
    refused_keys,
    results_for_company,
)
from dashboard.admin_task import AdminTask, build_admin_task
from dashboard.admin_task_import import (
    AdminTaskImportError,
    branch_report_files,
    contacted_pairs_from_reports,
    import_report,
)
from dashboard.admin_task_report import (
    AdminTaskReportError,
    EveningReport,
    build_evening_report,
    default_admin_task_report_path,
    save_evening_report,
)
from dashboard.admin_task_status import (
    CONTACT_CHOICES,
    CONTACT_TITLES,
    DELIVERY_CHOICES,
    DELIVERY_TITLES,
    AdminTaskStatusEntry,
    AdminTaskStatusError,
    delivery_allowed,
    load_status,
    load_status_for_company,
    status_for_company,
    status_path_near,
    update_status,
)
from dashboard.call_script import build_call_script
from dashboard.client_profiles import category_catalog, staff_statuses
from dashboard.invite_marks import (
    InviteMarksError,
    default_invite_marks_path,
    load_legacy_marks,
    load_marks,
    mark_key,
    mark_processed,
    mark_text,
    marks_for_company,
    parse_key,
    unmark_processed,
)
from dashboard.discount_policy import (
    DEFAULT_RULES_PATH,
    DiscountPolicyError,
    DiscountRecommendation,
    DiscountRules,
    load_rules,
    master_load_percent,
    recommendation_for_card,
)
from dashboard.contact_log import default_contact_log_path
from dashboard.contact_store import (
    KIND_BOOKED,
    KIND_CALLBACK,
    KIND_CONTACT_ALLOWED,
    KIND_CONTACTED,
    KIND_DO_NOT_DISTURB,
    KIND_REFUSED,
    KIND_RESCHEDULED,
    SOURCE_UI,
    Exclusions,
    ContactStoreError,
    channel_link,
    clear_events,
    format_phone,
    phone_for_tel,
    record_event,
)
from dashboard.offer_draft import (
    CHANNEL_CHOICES,
    DEFAULT_CHANNEL,
    OfferDraft,
    build_offer_draft,
)
from dashboard.service_timings import ServiceCatalog, ServiceTiming
from dashboard.services_catalog import (
    ServiceCatalogSourceError,
    default_export_path,
    read_export_catalog,
)
from dashboard.visit_history import VisitHistoryError, VisitHistoryStore
from dashboard.daily_invite import (
    MODE_DAY,
    MODE_WINDOW,
    build_daily_invites,
    closed_keys,
    conversion_percent_from_env,
    daily_text_views,
    daily_unplaced_rows,
    invite_mode_from_env,
    overlay_day_entries,
    pause_days_from_env,
    same_day_keys,
)
from dashboard.invite_queue import (
    DEFAULT_CONVERSION_PERCENT,
    InviteQueueError,
    InviteQueueRequest,
    build_invite_queue,
    drop_answered_callbacks,
    horizon_text,
    load_exclusions,
)
from dashboard.who_to_invite import (
    FILTER_ALL,
    PRIORITY_TITLES,
    STEP_FOREIGN,
    STEP_HISTORY,
    STEP_MATCH,
    STEP_POOL,
    STEP_WINDOWS,
    FreeWindow,
    InviteFilters,
    WhoToInvite,
    available_filter_values,
    build_who_to_invite,
    clarification_rows,
    filter_windows,
    load_foreign_branch_profiles,
    load_pool_profiles,
    order_windows,
    other_branch_rows,
    unplaced_rows,
    window_cards,
    windows_from_load_check,
)

ROOT = Path(__file__).resolve().parents[1]
STORE_PATH = default_branch_settings_path()
MARKS_PATH = default_invite_marks_path()

SECTION_TITLE = "Кого позвать"

# Этапы подготовки очереди и файлов: одни и те же подписи в браузере и в
# build_daily_report.py. Пока этап не завершён, следующий не запускается.
STAGE_HISTORY = "Обновляю историю"
STAGE_SCHEDULE = "Загружаю расписание"
STAGE_PICK = "Подбираю клиентов"
STAGE_FILES = "Формирую файлы"
STAGE_DONE = "Готово"
PIPELINE_STAGES = (
    STAGE_HISTORY,
    STAGE_SCHEDULE,
    STAGE_PICK,
    STAGE_FILES,
    STAGE_DONE,
)

FILTER_DAY_KEY = "who-to-invite-day"
FILTER_STAFF_KEY = "who-to-invite-staff"
FILTER_CATEGORY_KEY = "who-to-invite-category"
FILTER_PRIORITY_KEY = "who-to-invite-priority"
FILTER_REPLACEMENT_KEY = "who-to-invite-replacement"
FILTER_STAGE_KEY = "who-to-invite-stage"
MARK_KEY_PREFIX = "who-to-invite-mark"
RESULT_KEY_PREFIX = "who-to-invite-result"
SCRIPT_KEY_PREFIX = "who-to-invite-script"
DISCOUNT_KEY_PREFIX = "who-to-invite-discount"
DRAFT_KEY_PREFIX = "who-to-invite-draft"
FILTER_CHANNEL_KEY = "who-to-invite-channel"
ADMIN_ACTION_KEY_PREFIX = "who-to-invite-admin-action"
VIEW_CACHE_KEY = "who-to-invite-view-cache"
REPORT_CONTACTS_KEY = "who-to-invite-report-contacts"
CONTACT_KEY_PREFIX = "who-to-invite-contact"
DELIVERY_KEY_PREFIX = "who-to-invite-delivery"
DND_KEY_PREFIX = "who-to-invite-dnd"
REMIND_PANEL_KEY_PREFIX = "who-to-invite-remind"
EVENING_REPORT_KEY = "who-to-invite-evening-report"
EVENING_REPORT_RESULT_KEY = "who-to-invite-evening-report-result"
IMPORT_UPLOAD_KEY = "who-to-invite-import-upload"
IMPORT_RESULT_KEY = "who-to-invite-import-result"

# Пул клиентов общий для всех сессий: история за 540 дней не меняется между
# нажатиями, а её чтение и сборка профилей занимают секунды.
POOL_CACHE_TTL_SECONDS = 15 * 60
POOL_CACHE_MAX_ENTRIES = 8
HISTORY_DAYS = 540
_POOL_CACHE: dict[tuple, dict[str, Any]] = {}
_POOL_CACHE_LOCK = threading.Lock()
# Нормативы и каталог таймингов из файла: по филиалу, пока каталог тот же.
_NORMATIVE_CACHE: dict[str, dict[str, Any]] = {}
_CATALOG_CACHE: dict[str, tuple[tuple | None, ServiceCatalog | None]] = {}
_CATALOG_CACHE_LOCK = threading.Lock()
# Из чего состоит ключ кэша подбора: по ним называется причина промаха.
VIEW_KEY_PARTS = (
    "филиал",
    "дата работы",
    "15-минутный интервал",
    "смены и записи",
    "история клиентов",
    "каталог таймингов",
    "категории",
    "статусы",
    "режим и конверсия",
    "пауза 21 день",
)
NOTICE_KEY = "who-to-invite-notice"
NOTICE_UNDO_KEY = "who-to-invite-notice-undo"
NOTICE_HIDE_KEY = "who-to-invite-notice-hide"
CALLBACK_PANEL_KEY_PREFIX = "who-to-invite-callback"
UNDO_KEY_PREFIX = "who-to-invite-undo"

ADMIN_ACTION_LABELS: tuple[tuple[str, str], ...] = (
    ("whatsapp", "Отправить в WhatsApp"),
    ("telegram", "Отправить в Telegram"),
    ("call", "Позвонить"),
)
ADMIN_ACTION_TITLES = dict(ADMIN_ACTION_LABELS)
ADMIN_ACTION_NOTE = (
    "Кнопки только готовят действие (канал и клиент): сообщения не "
    "отправляются, записи YCLIENTS не меняются."
)

REPLACEMENT_YES = "есть замена"
REPLACEMENT_NO = "нет замены"

READ_ONLY_NOTICE = (
    "Только подбор: сообщения не отправляются, записи в YCLIENTS не "
    "создаются и не меняются."
)

TITLE_CLARIFICATION = "Требует уточнения"
TITLE_OTHER_BRANCH = "Другой филиал"
TITLE_NO_WINDOWS = "Нет окон"
TITLE_NO_FIT = "Кандидаты без окна"
TITLE_UNPLACED = "Unplaced replacements"
TITLE_CALLBACK_REMINDERS = "Напоминания перезвонить"
TITLE_CALL_RESULTS = "Результаты звонков"
TITLE_LOCAL_MARKS = "Локальные отметки «обработано»"
TITLE_REFUSED = "Отказы по приглашениям"
TITLE_LEGACY_MARKS = "Старые отметки без филиала"

MARK_PROCESSED_TITLE = "Обработано"

FILTER_LIMIT_KEY = "who-to-invite-limit"
CLIENT_LIMIT_OPTIONS = (10, 25, 50, 100)
DEFAULT_CLIENT_LIMIT = 10

CALLBACK_PANEL_NOTE = (
    "Выберите дату и время в часовом поясе филиала. Напоминание хранится "
    "только локально: уведомления не отправляются."
)

REMIND_NOTE = (
    "«Напомнить через» — дата и время в часовом поясе филиала. "
    "Напоминание хранится только локально: уведомления не отправляются."
)
EVENING_REPORT_NOTE = (
    "Вечерний отчёт собирает только строки, изменённые за дату филиала: "
    "«Связались», статус доставки, «Не беспокоить» и «Напомнить через». "
    "Отчёт сохраняется локально в JSON-архив; отправка не выполняется."
)
IMPORT_REPORT_NOTE = (
    "Загружает ответы администратора из XLSX обратно: «Как связались», "
    "«Следующее действие» и «Когда перезвонить». Пустая ячейка не меняет "
    "сохранённое; УДАЛИТЬ в комментарии удаляет запись. Файл только читается."
)


def _code_stamp() -> str:
    """Время изменения этого файла: видно, применён ли новый код в браузере.

    Помогает отличить «кнопка не работает» от «вкладка открыта до перезапуска
    сервера»: после перезапуска Streamlit старая вкладка не переподключается,
    нажатия уходят в закрытое соединение и ничего не меняют, при этом индикатор
    выполнения не горит. Отметка времени в разделе после обновления страницы
    показывает, что загружен именно текущий код.
    """
    try:
        moment = datetime.fromtimestamp(Path(__file__).stat().st_mtime)
    except OSError:
        return ""
    return f"{moment:%d.%m.%Y %H:%M}"


def _load_export_metadata() -> tuple[dict[str, str], dict[str, str]]:
    """Категории услуг и статусы мастеров из уже сформированной выгрузки."""
    try:
        catalog = read_export_catalog(default_export_path())
    except ServiceCatalogSourceError:
        return {}, {}
    return category_catalog(catalog.rows), staff_statuses(catalog.staff)


def _timing_cache_path(company_id: str) -> Path:
    return ROOT / "dashboard" / ".cache" / f"service_timings_{company_id}.json"


def _timing_file_stamp(company_id: str) -> tuple[str, int, int] | None:
    """Путь, mtime и размер файла каталога: меняется только при реальной правке."""
    path = _timing_cache_path(company_id)
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size)


def _load_timing_catalog(company_id: str) -> ServiceCatalog | None:
    """Каталог таймингов из локального кэша; сетевых запросов нет.

    Один объект на все сессии, пока файл не изменился: ключ — филиал, путь,
    mtime и размер файла. Иначе каждый вызов строил бы новый ServiceCatalog.
    """
    stamp = _timing_file_stamp(company_id)
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(company_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        catalog = _read_timing_catalog(company_id)
        _CATALOG_CACHE[company_id] = (stamp, catalog)
        return catalog


def _catalog_fingerprint(company_id: str, timing_catalog: Any | None) -> tuple:
    """Стабильный отпечаток каталога для ключей кэша.

    Каталог из файла — по штампу файла; переданный явно — по хешу содержимого
    (длительности по связкам «филиал, мастер, услуга»), а не по id() объекта.
    """
    if timing_catalog is None:
        return ("file", str(company_id), _timing_file_stamp(str(company_id)))
    timings = getattr(timing_catalog, "timings", None) or {}
    rows = sorted(
        (key, getattr(item, "duration_minutes", None))
        for key, item in timings.items()
    )
    digest = hashlib.sha1(repr(rows).encode("utf-8")).hexdigest()
    return ("content", str(company_id), digest)


def _read_timing_catalog(company_id: str) -> ServiceCatalog | None:
    """Прочитать каталог таймингов из файла кэша (без кэширования объекта)."""
    cache_path = _timing_cache_path(company_id)
    if not cache_path.exists():
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    services_by_staff = raw.get("services_by_staff")
    if not isinstance(services_by_staff, dict):
        return None
    now = datetime.now()
    timings: dict[tuple[str, str, str], ServiceTiming] = {}
    for staff_id, services in services_by_staff.items():
        for item in services:
            service_id = str(item.get("service_id"))
            timings[(company_id, str(staff_id), service_id)] = ServiceTiming(
                company_id=company_id,
                staff_id=str(staff_id),
                service_id=service_id,
                duration_minutes=item.get("duration_minutes"),
                source="cache",
                updated_at=now,
            )
    return ServiceCatalog(
        company_id=company_id,
        services_by_staff=services_by_staff,
        timings=timings,
        updated_at=now,
        max_age_hours=24.0,
    )


def _mapping_fingerprint(values: dict[str, str] | None) -> int:
    return hash(tuple(sorted((values or {}).items())))


def _pool_cache_key(
    store: VisitHistoryStore,
    company_id: str,
    now: datetime,
    categories: dict[str, str] | None,
    statuses: dict[str, str] | None,
) -> tuple | None:
    try:
        data_version = store.data_version()
    except Exception:  # noqa: BLE001 - без версии истории кэш не используется
        return None
    return (
        str(store.path),
        str(company_id),
        data_version,
        int(now.timestamp() // POOL_CACHE_TTL_SECONDS),
        _mapping_fingerprint(categories),
        _mapping_fingerprint(statuses),
    )


def _cached_pool_profiles(
    store: VisitHistoryStore,
    company_id: str,
    now: datetime,
    categories: dict[str, str] | None,
    statuses: dict[str, str] | None,
    *,
    with_foreign: bool,
    progress: Callable[[str], None] | None = None,
) -> tuple[Sequence[Any], Sequence[Any] | None, bool, float]:
    """Профили своего филиала и клиентов других филиалов, кэш на 15 минут.

    Ключ — история (data_version), филиал, категории, статусы и
    15-минутный интервал времени. Клиенты другого филиала дозагружаются
    только когда окна есть. Возвращает `(профили, чужие, из кэша, секунды)`.
    """
    start_date = now.date() - timedelta(days=HISTORY_DAYS)
    key = _pool_cache_key(store, company_id, now, categories, statuses)
    started = perf_counter()
    with _POOL_CACHE_LOCK:
        entry = _POOL_CACHE.get(key) if key is not None else None
        if entry is not None and monotonic() - entry["loaded"] > POOL_CACHE_TTL_SECONDS:
            _POOL_CACHE.pop(key, None)
            entry = None
        from_cache = entry is not None
        if entry is None:
            if progress:
                progress(STEP_HISTORY)
            entry = {
                "loaded": monotonic(),
                "profiles": tuple(
                    load_pool_profiles(
                        store,
                        start_date,
                        now.date(),
                        now=now,
                        catalog=categories,
                        statuses=statuses,
                        branch=company_id,
                    )
                ),
                "foreign": None,
            }
        if with_foreign and entry["foreign"] is None:
            if progress and from_cache:
                progress(STEP_HISTORY)
            entry["foreign"] = tuple(
                load_foreign_branch_profiles(
                    store,
                    start_date,
                    now.date(),
                    branch=company_id,
                    now=now,
                    catalog=categories,
                    statuses=statuses,
                )
            )
            from_cache = False
        if key is not None:
            _POOL_CACHE[key] = entry
            while len(_POOL_CACHE) > POOL_CACHE_MAX_ENTRIES:
                _POOL_CACHE.pop(min(_POOL_CACHE, key=lambda k: _POOL_CACHE[k]["loaded"]))
    return entry["profiles"], entry["foreign"], from_cache, perf_counter() - started


def _normative_state(company_id: str, fingerprint: tuple) -> tuple[dict, dict]:
    """Кэш нормативов «филиал + мастер + набор услуг» для этого каталога.

    Сбрасывается только при реальном изменении каталога: другой штамп файла
    или другой хеш содержимого. Новый объект с тем же содержимым кэш не сбрасывает.
    """
    entry = _NORMATIVE_CACHE.get(company_id)
    if entry is None or entry["fingerprint"] != fingerprint:
        entry = {"fingerprint": fingerprint, "state": ({}, {})}
        _NORMATIVE_CACHE[company_id] = entry
    return entry["state"]


def build_who_to_invite_view(
    store: VisitHistoryStore,
    company_id: str,
    branch_tz: ZoneInfo,
    *,
    now: datetime,
    load_check: Any | None,
    timing_catalog: Any | None = None,
    categories: dict[str, str] | None = None,
    statuses: dict[str, str] | None = None,
    progress: Callable[[str], None] | None = None,
    mode: str = MODE_WINDOW,
    conversion_percent: int | None = None,
    excluded_clients: Iterable[str] = (),
    callback_due: Mapping[str, date] | None = None,
    stay_today: Mapping[str, str] | None = None,
) -> WhoToInvite:
    """Собрать подбор из уже загруженных данных. Сети и записи нет.

    Каталог таймингов, категории и статусы можно передать явно (нужно
    экранным тестам); иначе читаются из локального кэша и выгрузки.
    ``excluded_clients`` — клиенты, закрытые правилами контактов (пауза 21
    день, «Не беспокоить», отказ, будущий перезвон): они отбрасываются до
    формирования очереди. ``callback_due`` — кому пора перезвонить.
    """
    if categories is None or statuses is None:
        export_categories, export_statuses = _load_export_metadata()
        categories = export_categories if categories is None else categories
        statuses = export_statuses if statuses is None else statuses
    fingerprint = _catalog_fingerprint(company_id, timing_catalog)
    if timing_catalog is None:
        timing_catalog = _load_timing_catalog(company_id)
    notices: list[str] = []
    windows: list[FreeWindow] = []
    if load_check is None:
        notices.append(
            "Смены и записи филиала не загружены: откройте раздел «Расписание», "
            "чтобы окна появились."
        )
    else:
        for window in windows_from_load_check(load_check):
            start = window.start
            end = window.end
            if start.tzinfo is None:
                start = start.replace(tzinfo=branch_tz)
            if end.tzinfo is None:
                end = end.replace(tzinfo=branch_tz)
            windows.append(replace(window, start=start, end=end))
    # Клиенты других филиалов нужны только для отдельного блока «Другой
    # филиал»: грузим их облегчённо и только когда окна вообще есть.
    profiles, foreign_profiles, from_cache, history_seconds = _cached_pool_profiles(
        store,
        company_id,
        now,
        categories,
        statuses,
        with_foreign=bool(windows),
        progress=progress,
    )
    common: dict[str, Any] = {
        "now": now,
        "statuses": statuses,
        "excluded_staff_ids": getattr(load_check, "technical_staff_ids", ()),
        "notices": notices,
        "branch": company_id,
        "foreign_profiles": foreign_profiles,
        "normative_state": _normative_state(company_id, fingerprint),
        "progress": progress,
        "excluded_clients": tuple(excluded_clients),
        "callback_due": dict(callback_due or {}),
        "stay_today": dict(stay_today or {}),
    }
    # По умолчанию функции остаётся режим окон: им пользуется ежедневный отчёт.
    if mode == MODE_DAY:
        result = build_daily_invites(
            profiles,
            windows,
            timing_catalog,
            conversion_percent=conversion_percent,
            **common,
        )
    else:
        result = build_who_to_invite(profiles, windows, timing_catalog, **common)
    if result.diagnostics is None:
        return result
    return replace(
        result,
        diagnostics=replace(
            result.diagnostics,
            profiles_cached=from_cache,
            history_seconds=history_seconds,
        ),
    )


def _load_check_signature(load_check: Any | None) -> str:
    """Отпечаток загруженных смен и записей: меняется — кэш не используется."""
    if load_check is None:
        return "none"
    try:
        return repr(
            (
                getattr(load_check, "company_id", ""),
                tuple(getattr(load_check, "days", ())),
                hash(getattr(load_check, "rows", ())),
                tuple(getattr(load_check, "technical_staff_ids", ())),
                getattr(load_check, "busy_included", None),
            )
        )
    except TypeError:
        # Строки смен не хешируются — опираемся на идентичность объекта.
        return f"id:{id(load_check)}"


def _exclusions_fingerprint(rules: Exclusions | None) -> int:
    """Отпечаток правил контактов: меняется — подбор пересчитывается."""
    if rules is None:
        return 0
    return hash(
        (
            tuple(sorted(rules.excluded_keys)),
            tuple(
                sorted(
                    (key, item.callback_date)
                    for key, item in rules.callbacks_due.items()
                )
            ),
            tuple(sorted(rules.stayed)),
            rules.cooldown_days,
        )
    )


def _contact_log_signature(
    path: Path | None,
) -> tuple[tuple[int, int] | None, ...]:
    """Подпись базы контактов: основной файл и `-wal`.

    События пишутся в режиме WAL, поэтому размер основного файла меняется не
    сразу: без `-wal` экран не увидел бы свежий импорт отчёта.
    """
    target = Path(path) if path is not None else default_contact_log_path()
    signature: list[tuple[int, int] | None] = []
    for candidate in (target, target.with_name(target.name + "-wal")):
        try:
            stat = candidate.stat()
        except OSError:
            signature.append(None)
        else:
            signature.append((stat.st_mtime_ns, stat.st_size))
    return tuple(signature)


# Какой этап браузера соответствует шагу расчёта: подписи этапов одинаковы в
# экране и в файле.
STEP_TO_STAGE = {
    STEP_HISTORY: STAGE_HISTORY,
    STEP_WINDOWS: STAGE_SCHEDULE,
    STEP_POOL: STAGE_PICK,
    STEP_MATCH: STAGE_PICK,
    STEP_FOREIGN: STAGE_PICK,
}


def _cached_view(
    store: VisitHistoryStore,
    company_id: str,
    branch_tz: ZoneInfo,
    *,
    now: datetime,
    load_check: Any | None,
    timing_catalog: Any | None,
    categories: dict[str, str] | None,
    statuses: dict[str, str] | None,
    mode: str = MODE_DAY,
    conversion_percent: int | None = None,
    exclusions: Exclusions | None = None,
    marks_path: Path | None = None,
    results_path: Path | None = None,
    status_path: Path | None = None,
    report_dirs: Iterable[Path] = (),
    contact_log_path: Path | None = None,
) -> WhoToInvite:
    """Подбор из кэша, если входные данные не менялись.

    Расчёт подбора на большом филиале занимает секунды, а Streamlit
    перезапускает скрипт на каждое нажатие. Без кэша каждое нажатие ждало
    полный пересчёт, и нажатия выглядели как «ничего не происходит».
    Сами правила подбора не меняются: переиспользуется уже посчитанный
    результат, пока не изменились филиал, дата работы, смены и записи, история,
    каталог таймингов, категории, статусы, режим с конверсией, пауза 21 день и
    15-минутный интервал времени. Ключ не содержит id() объектов: он
    одинаков при каждой перерисовке.

    Режим `day` — производственный: очередь собирает единый
    `dashboard/invite_queue.build_invite_queue`, как и файл. Режим `window`
    оставлен только для диагностики экрана и файлы не использует.
    """
    rules = exclusions
    try:
        data_version = store.data_version()
    except Exception:  # noqa: BLE001 - версия нужна только как часть ключа
        data_version = None
    key = (
        str(company_id),
        now.date(),
        int(now.timestamp() // POOL_CACHE_TTL_SECONDS),
        _load_check_signature(load_check),
        data_version,
        _catalog_fingerprint(company_id, timing_catalog),
        _mapping_fingerprint(categories),
        _mapping_fingerprint(statuses),
        (mode, conversion_percent),
        _exclusions_fingerprint(rules),
        _contact_log_signature(contact_log_path),
    )
    cached = st.session_state.get(VIEW_CACHE_KEY)
    if isinstance(cached, dict) and cached.get("key") == key:
        return _with_cache_info(
            cached["result"], hit=True, reason="", computed_at=cached["computed_at"]
        )
    if not isinstance(cached, dict):
        reason = "нет прежнего расчёта в этой сессии"
    else:
        reason = ", ".join(
            name
            for name, old, new in zip(VIEW_KEY_PARTS, cached["key"], key)
            if old != new
        )
    # Этапы видны в браузере: «Обновляю историю» → «Загружаю расписание» →
    # «Подбираю клиентов» → «Формирую файлы» → «Готово». При ошибке этап
    # помечается красным с филиалом и причиной, следующий не запускается.
    with st.status(
        f"Филиал {company_id}: {STAGE_HISTORY}…", expanded=False
    ) as status:

        def show_step(text: str) -> None:
            stage = STEP_TO_STAGE.get(text, STAGE_PICK)
            status.update(label=f"Филиал {company_id}: {stage}…")
            st.write(stage)

        try:
            if mode == MODE_DAY:
                request = InviteQueueRequest(
                    store=store,
                    company_id=company_id,
                    branch_tz=branch_tz,
                    work_date=now.date(),
                    now=now,
                    load_check=load_check,
                    timing_catalog=timing_catalog,
                    categories=categories,
                    statuses=statuses,
                    marks_path=marks_path,
                    results_path=results_path,
                    status_path=status_path,
                    contact_log_path=contact_log_path,
                    report_dirs=tuple(report_dirs),
                    conversion_percent=(
                        DEFAULT_CONVERSION_PERCENT
                        if conversion_percent is None
                        else conversion_percent
                    ),
                    mode=MODE_DAY,
                    progress=show_step,
                )
                result = build_invite_queue(
                    request,
                    builder=build_who_to_invite_view,
                    exclusions=rules,
                )
            else:
                # Диагностический режим окон: файлы его не используют.
                result = build_who_to_invite_view(
                    store,
                    company_id,
                    branch_tz,
                    now=now,
                    load_check=load_check,
                    timing_catalog=timing_catalog,
                    categories=categories,
                    statuses=statuses,
                    progress=show_step,
                    mode=mode,
                    conversion_percent=conversion_percent,
                    excluded_clients=(
                        tuple(sorted(rules.excluded_keys)) if rules else ()
                    ),
                    callback_due=(
                        {
                            key: item.callback_date
                            for key, item in rules.callbacks_due.items()
                        }
                        if rules
                        else None
                    ),
                    stay_today=(
                        {key: item.label for key, item in rules.stayed.items()}
                        if rules
                        else None
                    ),
                )
        except Exception as exc:  # noqa: BLE001 - филиал и причина в браузере
            status.update(
                label=(
                    f"Филиал {company_id}: этап «{STAGE_PICK}» остановлен — "
                    f"{exc}"
                ),
                state="error",
            )
            raise
        status.update(label=f"Филиал {company_id}: {STAGE_FILES}…")
        st.write(STAGE_FILES)
        status.update(
            label=f"Филиал {company_id}: {STAGE_DONE}", state="complete"
        )
    computed_at = datetime.now(now.tzinfo)
    st.session_state[VIEW_CACHE_KEY] = {
        "key": key,
        "result": result,
        "computed_at": computed_at,
    }
    return _with_cache_info(result, hit=False, reason=reason, computed_at=computed_at)


def _with_cache_info(
    result: WhoToInvite, *, hit: bool, reason: str, computed_at: datetime
) -> WhoToInvite:
    """Признак кэша в диагностике: подбор не пересчитывается, меняется подпись."""
    if result.diagnostics is None:
        return result
    return replace(
        result,
        diagnostics=replace(
            result.diagnostics,
            cache_hit=hit,
            cache_miss_reason=reason,
            computed_at=computed_at,
        ),
    )


def _report_directories() -> tuple[Path, ...]:
    """Каталоги, где лежат прошлые отчёты филиала (корень и `reports`)."""
    return (ROOT, ROOT / "reports")


def _report_contacts(
    company_id: str,
    *,
    today: date,
    directories: Iterable[Path] | None = None,
    pause_days: int | None = None,
) -> dict[tuple[str, str], date]:
    """Ответы администратора из уже сохранённых отчётов: пауза по контактам.

    Резервный источник, когда база контактов пуста. Читаются отчёты филиала за
    окно паузы (дни паузы + сегодня). Ключ кэша — сами файлы (путь, mtime,
    размер): пока отчёты не менялись, XLSX повторно не читаются.
    """
    pause = pause_days_from_env() if pause_days is None else pause_days
    since = today - timedelta(days=pause + 1)
    files: dict[Path, None] = {}
    signature: list[tuple[str, int, int]] = []
    sources = directories if directories is not None else _report_directories()
    for directory in sources:
        for day, path in branch_report_files(directory, company_id):
            if not since <= day <= today:
                continue
            try:
                stat = Path(path).stat()
            except OSError:
                continue
            resolved = Path(path).resolve()
            files.setdefault(resolved, None)
            signature.append((str(resolved), stat.st_mtime_ns, stat.st_size))
    key = (str(company_id), today.isoformat(), tuple(sorted(signature)))
    cache = st.session_state.get(REPORT_CONTACTS_KEY)
    if isinstance(cache, dict) and cache.get("key") == key:
        return cache.get("contacts") or {}
    contacts, warnings = contacted_pairs_from_reports(
        list(files), company_id=company_id, since=since, until=today
    )
    st.session_state[REPORT_CONTACTS_KEY] = {
        "key": key,
        "contacts": contacts,
        "warnings": warnings,
    }
    return contacts


def _report_contacts_warnings() -> tuple[str, ...]:
    cache = st.session_state.get(REPORT_CONTACTS_KEY)
    if not isinstance(cache, dict):
        return ()
    return tuple(cache.get("warnings") or ())


def _select_day(days: Sequence[date]) -> date | None:
    if not days:
        st.session_state[FILTER_DAY_KEY] = FILTER_ALL
        st.selectbox("Дата", [FILTER_ALL], key=FILTER_DAY_KEY, disabled=True)
        return None
    labels = [day.strftime("%d.%m.%Y") for day in days]
    options = [FILTER_ALL, *labels]
    if st.session_state.get(FILTER_DAY_KEY) not in options:
        st.session_state[FILTER_DAY_KEY] = options[0]
    chosen = st.selectbox("Дата", options, key=FILTER_DAY_KEY)
    if chosen == FILTER_ALL:
        return None
    return days[labels.index(chosen)]


def _select_from(label: str, key: str, values: Sequence[str]) -> str:
    options = [FILTER_ALL, *values]
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0]
    return st.selectbox(label, options, key=key)


def render_filters(result: WhoToInvite, values: dict[str, Any]) -> InviteFilters:
    """Шесть фильтров: дата, мастер, категория, стадия, приоритет, замена."""
    columns = st.columns(6)
    with columns[0]:
        day = _select_day(values["days"])
    with columns[1]:
        staff_labels = [f"{staff_id} — {name}" for staff_id, name in values["staff"]]
        staff_choice = _select_from("Мастер", FILTER_STAFF_KEY, staff_labels)
        staff_id = None if staff_choice == FILTER_ALL else staff_choice.split(" — ")[0]
    with columns[2]:
        category = _select_from("Категория", FILTER_CATEGORY_KEY, values["categories"])
    with columns[3]:
        stage_choice = _select_from("Стадия", FILTER_STAGE_KEY, values["stages"])
        stage = None if stage_choice == FILTER_ALL else stage_choice
    with columns[4]:
        priority_labels = [
            f"{priority} — {PRIORITY_TITLES[priority]}"
            for priority in values["priorities"]
        ]
        priority_choice = _select_from("Приоритет", FILTER_PRIORITY_KEY, priority_labels)
        priority = (
            None
            if priority_choice == FILTER_ALL
            else int(priority_choice.split(" — ")[0])
        )
    with columns[5]:
        replacement = _select_from(
            "Статус замены",
            FILTER_REPLACEMENT_KEY,
            [REPLACEMENT_YES, REPLACEMENT_NO],
        )
    replacement_flag: str | None = None
    if replacement == REPLACEMENT_YES:
        replacement_flag = "да"
    elif replacement == REPLACEMENT_NO:
        replacement_flag = "нет"
    return InviteFilters(
        day=day,
        staff_id=staff_id,
        category=None if category == FILTER_ALL else category,
        priority=priority,
        replacement=replacement_flag,
        stage=stage,
    )


def _active_filter_parts(filters: InviteFilters) -> list[str]:
    parts: list[str] = []
    if filters.day is not None:
        parts.append(f"дата {filters.day:%d.%m.%Y}")
    if filters.staff_id:
        parts.append(f"мастер {filters.staff_id}")
    if filters.category:
        parts.append(f"категория «{filters.category}»")
    if filters.stage:
        parts.append(f"стадия «{filters.stage}»")
    if filters.priority is not None:
        parts.append(f"приоритет {filters.priority}")
    if filters.replacement == "да":
        parts.append("есть замена")
    elif filters.replacement == "нет":
        parts.append("нет замены")
    return parts


def _render_cache_badge(result: WhoToInvite) -> None:
    """Подпись: подбор взят из кэша или пересчитан, и когда был расчёт."""
    diagnostics = result.diagnostics
    if diagnostics is None or diagnostics.cache_hit is None:
        return
    when = (
        f"{diagnostics.computed_at:%d.%m.%Y %H:%M:%S}"
        if diagnostics.computed_at is not None
        else "—"
    )
    title = "Подбор из кэша" if diagnostics.cache_hit else "Подбор пересчитан"
    st.caption(f"{title}. Последний полный пересчёт: {when}.")


def render_diagnostics(result: WhoToInvite) -> None:
    """Диагностика пула: сколько клиентов филиала и откуда взялись кандидаты."""
    diagnostics = result.diagnostics
    if diagnostics is None:
        return
    with st.expander("Диагностика подбора", expanded=False):
        rows = list(diagnostics.rows)
        if result.daily is not None:
            rows += result.daily.rows
        st.dataframe(rows, use_container_width=True, hide_index=True)
        st.caption(
            "Кандидаты по причинам считаются по парам «клиент × направление» "
            "на весь горизонт окон. Повтор клиента в окнах — сколько карточек "
            "пропало после объединения по телефону."
        )


def _render_filter_result(
    result: WhoToInvite,
    filtered: Sequence[Any],
    filters: InviteFilters,
) -> None:
    """Итог фильтра крупно: сразу видно, что выбор сработал."""
    with_clients = sum(1 for item in filtered if item.has_candidates)
    clients = sum(
        len(item.personal) + len(item.others) for item in filtered
    )
    total_clients = sum(
        len(item.personal) + len(item.others) for item in result.windows
    )
    metric_columns = st.columns(4)
    daily_mode = result.daily is not None
    metric_columns[0].metric(
        "Дней мастеров по фильтру" if daily_mode else "Окон по фильтру",
        f"{len(filtered)} из {len(result.windows)}",
    )
    metric_columns[1].metric(
        "Дней с клиентами" if daily_mode else "Окон с клиентами", with_clients
    )
    metric_columns[2].metric("Клиентов в списке", f"{clients} из {total_clients}")
    metric_columns[3].metric("Пар «клиент × категория»", result.pool_size)
    parts = _active_filter_parts(filters)
    st.markdown(
        "**Фильтр:** "
        + (", ".join(parts) if parts else "не задан — показаны все окна")
    )


def _variants_caption(alternatives: Sequence[dict[str, Any]]) -> str:
    """Подпись к карточке клиента: остальные подходящие окна.

    Пустая строка, если других окон нет: вид карточки не меняется.
    """
    if not alternatives:
        return ""
    return (
        f"Ещё подходит окон: {len(alternatives)} — "
        + "; ".join(item["text"] for item in alternatives)
    )


def _phone_tail(client_key: str) -> str:
    """Последние четыре цифры телефона: администратору хватает их для сверки."""
    digits = "".join(char for char in str(client_key) if char.isdigit())
    return digits[-4:] if len(digits) >= 4 else (digits or "—")


def _client_line(client_name: str, client_key: str) -> str:
    """Подпись клиента в подтверждении: имя и последние четыре цифры."""
    name = str(client_name or "").strip()
    phone = f"телефон …{_phone_tail(client_key)}"
    return f"{name}, {phone}" if name else phone


def _branch_stamp(moment: datetime, branch_tz: ZoneInfo) -> str:
    """Дата и время филиала для подтверждения."""
    local = (
        moment.astimezone(branch_tz)
        if moment.tzinfo is not None
        else moment.replace(tzinfo=branch_tz)
    )
    return f"{local:%d.%m.%Y %H:%M} ({branch_tz.key})"


def _set_notice(
    *,
    company_id: str,
    action: str,
    text: str,
    invite_key: str = "",
    undo_kind: str = "",
    client_name: str = "",
    client_key: str = "",
    kind: str = "success",
    toast: bool = True,
) -> None:
    """Постоянное подтверждение действия: живёт до замены или закрытия.

    `toast=True` показывает заметное уведомление сразу в момент вызова — в том
    числе из колбэка кнопки, до тяжёлой перерисовки подбора.
    """
    if toast and str(text):
        st.toast(text, icon="⚠️" if kind == "error" else "✅", duration="long")
    st.session_state[NOTICE_KEY] = {
        "company_id": str(company_id),
        "action": str(action),
        "text": text,
        "invite_key": invite_key,
        "undo_kind": undo_kind,
        "client_name": client_name,
        "client_key": client_key,
        "kind": kind,
        "fresh": True,
    }


def _clear_notice() -> None:
    st.session_state.pop(NOTICE_KEY, None)


def _current_notice(company_id: str) -> dict[str, Any] | None:
    """Уведомление текущего филиала; чужой филиал не показывается."""
    notice = st.session_state.get(NOTICE_KEY)
    if not isinstance(notice, dict):
        return None
    if str(notice.get("company_id") or "") != str(company_id):
        return None
    return notice


def _undo_notice(
    notice: dict[str, Any],
    *,
    company_id: str,
    marks_path: Path,
    results_path: Path,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Отменить именно это действие существующей функцией отмены."""
    invite_key = str(notice.get("invite_key") or "")
    undo_kind = str(notice.get("undo_kind") or "")
    client_name = str(notice.get("client_name") or "")
    client_key = str(notice.get("client_key") or "")
    display = _client_line(client_name, client_key)
    stamp = _branch_stamp(now, branch_tz)
    try:
        if undo_kind == "mark":
            unmark_processed(
                marks_path, same_day_keys(load_marks(marks_path), invite_key)
            )
            done = "отметка «обработано» снята"
        else:
            clear_result(
                results_path, same_day_keys(load_results(results_path), invite_key)
            )
            done = "отметка звонка снята"
    except (InviteMarksError, CallResultsError) as exc:
        _set_notice(
            company_id=company_id,
            action="undo_error",
            text=f"Не удалось отменить действие: {exc}",
            kind="error",
        )
        return
    _forget_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=client_key or _client_key_of(invite_key),
        kinds=(
            [KIND_CONTACTED]
            if undo_kind == "mark"
            else [KIND_BOOKED, KIND_RESCHEDULED, KIND_REFUSED, KIND_CALLBACK]
        ),
        now=now,
    )
    _set_notice(
        company_id=company_id,
        action="undo",
        text=(
            f"{display} — {done}. Если окно ещё актуально и пара подходит "
            f"текущим фильтрам, приглашение вернётся в список. {stamp}"
        ),
        client_name=client_name,
        client_key=client_key,
    )


def render_notice(
    *,
    company_id: str,
    marks_path: Path,
    results_path: Path,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Постоянное подтверждение над списком приглашений, вне карточки.

    Блок не исчезает при перерисовке и смене фильтров: он заменяется следующим
    результатом или закрывается кнопкой. Дополнительно показывается заметное
    уведомление (`st.toast`), потому что постоянный блок может оказаться вне
    экрана, если нажатие было в карточке далеко внизу списка.
    """
    notice = _current_notice(company_id)
    if notice is None:
        return
    text = str(notice.get("text") or "")
    if not text:
        return
    is_error = notice.get("kind") == "error"
    with st.container(border=True):
        if is_error:
            st.error(text)
        else:
            st.success(text)
        columns = st.columns([1, 1, 3])
        undo_kind = str(notice.get("undo_kind") or "")
        if undo_kind and str(notice.get("invite_key") or ""):
            columns[0].button(
                "Отменить действие",
                key=NOTICE_UNDO_KEY,
                on_click=_cb_undo_notice,
                kwargs={
                    "company_id": company_id,
                    "marks_path": marks_path,
                    "results_path": results_path,
                    "now": now,
                    "branch_tz": branch_tz,
                },
            )
        columns[1].button(
            "Скрыть уведомление",
            key=NOTICE_HIDE_KEY,
            on_click=_cb_hide_notice,
        )


_KIND_BY_RESULT = {
    RESULT_BOOKED: KIND_BOOKED,
    RESULT_RESCHEDULED: KIND_RESCHEDULED,
    RESULT_REFUSED: KIND_REFUSED,
    RESULT_CALLBACK_LATER: KIND_CALLBACK,
}

# База контактов текущего экрана: запись и чтение правил должны идти в один файл.
_CONTACT_DB: dict[str, Path | None] = {"path": None}


def _contact_db_path() -> Path | None:
    """Путь базы контактов, который читает `load_exclusions` на этом экране."""
    return _CONTACT_DB.get("path")


def _set_contact_db_path(path: Path | str | None) -> None:
    """Запомнить базу контактов экрана (для двойной записи из обработчиков)."""
    _CONTACT_DB["path"] = Path(path) if path is not None else None


def _client_key_of(invite_key: str) -> str:
    """Клиент из ключа приглашения: нужен для событий контакта."""
    parsed = parse_key(str(invite_key))
    return "" if parsed is None else str(parsed.client_key)


def _event_day(invite_key: str, *, now: datetime) -> date:
    """Дата контакта — дата окна задачи из ключа, а не момент клика."""
    parsed = parse_key(str(invite_key))
    if parsed is not None and parsed.window_start:
        try:
            return datetime.fromisoformat(parsed.window_start).date()
        except ValueError:
            pass
    return now.date()


def _remember_contact(
    *,
    company_id: str,
    invite_key: str,
    client_key: str,
    kind: str,
    now: datetime,
    channel: str = "",
    callback_date: date | None = None,
    category: str = "",
    staff_id: str = "",
    comment: str = "",
) -> None:
    """Двойная запись: JSON-журнал и событие в `contact_store`.

    Правила «кого позвать» читают только `contact_events`, поэтому каждое
    ручное действие пишется и туда. Дата — дата окна задачи, а не момент
    клика: повторный расчёт не сдвигает паузу 21 день. Ошибка хранилища не
    отменяет JSON-запись: администратор не теряет свою отметку.
    """
    try:
        record_event(
            company_id=company_id,
            client_key=client_key,
            kind=kind,
            contacted_at=_event_day(invite_key, now=now),
            channel=channel,
            callback_date=callback_date,
            category=category,
            staff_id=staff_id,
            comment=comment,
            source=SOURCE_UI,
            path=_contact_db_path(),
        )
    except ContactStoreError:
        return


def _forget_contact(
    *,
    company_id: str,
    invite_key: str,
    client_key: str,
    kinds: Sequence[str] | None,
    now: datetime,
) -> None:
    """Отмена действия: снять события этого дня, записанные из интерфейса."""
    try:
        clear_events(
            company_id,
            client_key,
            contacted_at=_event_day(invite_key, now=now),
            kinds=kinds,
            path=_contact_db_path(),
        )
    except ContactStoreError:
        return


def _cb_mark(
    *,
    marks_path: Path,
    invite_key: str,
    client_name: str,
    client_key: str,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """«Отметить как обработано»: запись до перерисовки экрана.

    Колбэк кнопки Streamlit выполняется раньше тела скрипта, поэтому отметка
    попадает в файл сразу после нажатия, а не после расчёта подбора.
    """
    try:
        mark_processed(marks_path, [invite_key], now=now)
    except InviteMarksError as exc:
        _set_notice(
            company_id=company_id,
            action="error",
            text=f"Не удалось отметить приглашение: {exc}",
            kind="error",
        )
        return
    _remember_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=client_key,
        kind=KIND_CONTACTED,
        now=now,
    )
    _set_notice(
        company_id=company_id,
        action="mark",
        text=(
            f"{_client_line(client_name, client_key)}"
            f" — отмечено как обработанное. {_branch_stamp(now, branch_tz)}"
        ),
        invite_key=invite_key,
        undo_kind="mark",
        client_name=client_name,
        client_key=client_key,
    )


def _cb_unmark(
    *,
    marks_path: Path,
    invite_key: str,
    client_name: str,
    client_key: str,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Снять отметку «обработано» в карточке клиента."""
    try:
        # Карточка дня снимает и старую отметку по окну той же пары за день.
        unmark_processed(marks_path, same_day_keys(load_marks(marks_path), invite_key))
    except InviteMarksError as exc:
        _set_notice(
            company_id=company_id,
            action="undo_error",
            text=f"Не удалось снять отметку «обработано»: {exc}",
            kind="error",
        )
        return
    _forget_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=client_key,
        kinds=[KIND_CONTACTED],
        now=now,
    )
    _set_notice(
        company_id=company_id,
        action="undo",
        text=(
            f"{_client_line(client_name, client_key)}"
            f" — отметка «обработано» снята. {_branch_stamp(now, branch_tz)}"
        ),
        client_name=client_name,
        client_key=client_key,
    )


def _cb_record_result(
    *,
    results_path: Path,
    invite_key: str,
    code: str,
    client_name: str,
    client_key: str,
    staff_name: str,
    window_start: str,
    category: str,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """«Записал», «Перенёс», «Отказ»: локальная запись до перерисовки."""
    try:
        record_result(
            results_path,
            invite_key,
            code,
            now=now,
            client_key=client_key,
            client_name=client_name,
            staff_name=staff_name,
            window_start=window_start,
            category=category,
            company_id=company_id,
        )
    except CallResultsError as exc:
        _set_notice(
            company_id=company_id,
            action="error",
            text=f"Не удалось сохранить отметку: {exc}",
            kind="error",
        )
        return
    action_text = RESULT_NOTICE_TEXTS.get(code, "отмечено")
    contact_kind = _KIND_BY_RESULT.get(code)
    if contact_kind is not None and contact_kind != KIND_CALLBACK:
        # Перезвон пишется отдельно (`_cb_save_callback`): у него есть дата.
        _remember_contact(
            company_id=company_id,
            invite_key=invite_key,
            client_key=client_key,
            kind=contact_kind,
            now=now,
            category=category,
        )
    _set_notice(
        company_id=company_id,
        action=code,
        text=(
            f"{_client_line(client_name, client_key)}"
            f" — {action_text}. {_branch_stamp(now, branch_tz)}"
        ),
        invite_key=invite_key,
        undo_kind="result",
        client_name=client_name,
        client_key=client_key,
    )


def _cb_clear_result(
    *,
    results_path: Path,
    invite_key: str,
    client_name: str,
    client_key: str,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    done_text: str = "отметка звонка снята",
) -> None:
    """Снять отметку звонка."""
    try:
        clear_result(
            results_path, same_day_keys(load_results(results_path), invite_key)
        )
    except CallResultsError as exc:
        _set_notice(
            company_id=company_id,
            action="undo_error",
            text=f"Не удалось снять отметку: {exc}",
            kind="error",
        )
        return
    _forget_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=client_key,
        kinds=[KIND_BOOKED, KIND_RESCHEDULED, KIND_REFUSED, KIND_CALLBACK],
        now=now,
    )
    _set_notice(
        company_id=company_id,
        action="undo",
        text=(
            f"{_client_line(client_name, client_key)}"
            f" — {done_text}. {_branch_stamp(now, branch_tz)}"
        ),
        client_name=client_name,
        client_key=client_key,
    )


def _cb_save_callback(
    *,
    results_path: Path,
    invite_key: str,
    client_name: str,
    client_key: str,
    staff_name: str,
    window_start: str,
    category: str,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    date_key: str,
    time_key: str,
    panel_key: str,
) -> None:
    """Сохранить напоминание «Перезвонить позже» с выбранной датой и временем."""
    chosen_day = st.session_state.get(date_key)
    chosen_time = st.session_state.get(time_key)
    if chosen_day is None or chosen_time is None:
        _set_notice(
            company_id=company_id,
            action="error",
            text="Не выбраны дата и время напоминания.",
            kind="error",
        )
        return
    moment = datetime.combine(chosen_day, chosen_time, tzinfo=branch_tz)
    if moment <= now:
        _set_notice(
            company_id=company_id,
            action="error",
            text=(
                "Время напоминания должно быть в будущем: "
                f"сейчас {now:%d.%m.%Y %H:%M} ({branch_tz.key})."
            ),
            kind="error",
        )
        return
    try:
        record_result(
            results_path,
            invite_key,
            RESULT_CALLBACK_LATER,
            now=now,
            client_key=client_key,
            client_name=client_name,
            staff_name=staff_name,
            window_start=window_start,
            category=category,
            company_id=company_id,
            reminder_at=moment,
        )
    except CallResultsError as exc:
        _set_notice(
            company_id=company_id,
            action="error",
            text=f"Не удалось сохранить напоминание: {exc}",
            kind="error",
        )
        return
    st.session_state[panel_key] = False
    _set_notice(
        company_id=company_id,
        action="callback_later",
        text=(
            f"{_client_line(client_name, client_key)}"
            f" — сохранено напоминание перезвонить "
            f"{_branch_stamp(moment, branch_tz)}"
        ),
        invite_key=invite_key,
        undo_kind="result",
        client_name=client_name,
        client_key=client_key,
    )


def _status_card_fields(
    client: dict[str, Any], card: dict[str, Any]
) -> dict[str, str]:
    """Постоянные поля записи статуса: клиент, мастер, окно и категория."""
    return {
        "client_key": str(client["client_key"]),
        "client_name": str(client["client_name"]),
        "staff_name": str(card["staff_name"]),
        "window_start": card["start"].isoformat(),
        "category": str(client["category"]),
    }


def _status_error_notice(*, company_id: str, text: str) -> None:
    _set_notice(
        company_id=company_id,
        action="error",
        text=text,
        kind="error",
    )


def _cb_save_contact(
    *,
    status_path: Path,
    invite_key: str,
    client: dict[str, Any],
    card: dict[str, Any],
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    widget_key: str,
) -> None:
    """Сохранить канал «Связались»; доставка для нового канала сбрасывается."""
    chosen = _contact_code(st.session_state.get(widget_key))
    try:
        update_status(
            status_path,
            invite_key,
            contact_status=chosen or None,
            delivery_status=None,
            now=now,
            company_id=company_id,
            **_status_card_fields(client, card),
        )
    except (AdminTaskStatusError, ValueError) as exc:
        _status_error_notice(
            company_id=company_id,
            text=f"Не удалось сохранить «Связались»: {exc}",
        )
        return
    if chosen:
        _remember_contact(
            company_id=company_id,
            invite_key=invite_key,
            client_key=str(client["client_key"]),
            kind=KIND_CONTACTED,
            now=now,
            channel=chosen,
            category=str(card.get("category") or ""),
        )
    _set_notice(
        company_id=company_id,
        action="contact",
        text=(
            f"{_client_line(client['client_name'], client['client_key'])}"
            f" — «Связались»: {CONTACT_TITLES.get(chosen, 'не выбрано')}. "
            f"{_branch_stamp(now, branch_tz)}"
        ),
        client_name=str(client["client_name"]),
        client_key=str(client["client_key"]),
    )


def _cb_save_delivery(
    *,
    status_path: Path,
    invite_key: str,
    client: dict[str, Any],
    card: dict[str, Any],
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    widget_key: str,
) -> None:
    """Сохранить статус доставки сообщения (только для мессенджеров)."""
    chosen = _delivery_code(st.session_state.get(widget_key))
    try:
        update_status(
            status_path,
            invite_key,
            delivery_status=chosen or None,
            now=now,
            company_id=company_id,
            **_status_card_fields(client, card),
        )
    except (AdminTaskStatusError, ValueError) as exc:
        _status_error_notice(
            company_id=company_id,
            text=f"Не удалось сохранить статус доставки: {exc}",
        )
        return
    _set_notice(
        company_id=company_id,
        action="delivery",
        text=(
            f"{_client_line(client['client_name'], client['client_key'])}"
            f" — доставка: {DELIVERY_TITLES.get(chosen, 'не выбрано')}. "
            f"{_branch_stamp(now, branch_tz)}"
        ),
        client_name=str(client["client_name"]),
        client_key=str(client["client_key"]),
    )


def _cb_toggle_do_not_disturb(
    *,
    status_path: Path,
    invite_key: str,
    client: dict[str, Any],
    card: dict[str, Any],
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    widget_key: str,
) -> None:
    """Сохранить чекбокс «Не беспокоить», не затирая остальные поля."""
    value = bool(st.session_state.get(widget_key))
    try:
        update_status(
            status_path,
            invite_key,
            do_not_disturb=value,
            now=now,
            company_id=company_id,
            **_status_card_fields(client, card),
        )
    except (AdminTaskStatusError, ValueError) as exc:
        _status_error_notice(
            company_id=company_id,
            text=f"Не удалось сохранить «Не беспокоить»: {exc}",
        )
        return
    _remember_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=str(client["client_key"]),
        kind=KIND_DO_NOT_DISTURB if value else KIND_CONTACT_ALLOWED,
        now=now,
        category=str(card.get("category") or ""),
    )
    _set_notice(
        company_id=company_id,
        action="do_not_disturb",
        text=(
            f"{_client_line(client['client_name'], client['client_key'])}"
            f" — «Не беспокоить»: {'да' if value else 'нет'}. "
            f"{_branch_stamp(now, branch_tz)}"
        ),
        client_name=str(client["client_name"]),
        client_key=str(client["client_key"]),
    )


def _cb_save_remind(
    *,
    status_path: Path,
    invite_key: str,
    client: dict[str, Any],
    card: dict[str, Any],
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    date_key: str,
    time_key: str,
    panel_key: str,
) -> None:
    """Сохранить «Напомнить через» с выбранной датой и временем."""
    chosen_day = st.session_state.get(date_key)
    chosen_time = st.session_state.get(time_key)
    if chosen_day is None or chosen_time is None:
        _status_error_notice(
            company_id=company_id,
            text="Не выбраны дата и время напоминания.",
        )
        return
    moment = datetime.combine(chosen_day, chosen_time, tzinfo=branch_tz)
    if moment <= now:
        _status_error_notice(
            company_id=company_id,
            text=(
                "Время напоминания должно быть в будущем: "
                f"сейчас {now:%d.%m.%Y %H:%M} ({branch_tz.key})."
            ),
        )
        return
    try:
        update_status(
            status_path,
            invite_key,
            remind_at=moment,
            now=now,
            company_id=company_id,
            **_status_card_fields(client, card),
        )
    except (AdminTaskStatusError, ValueError) as exc:
        _status_error_notice(
            company_id=company_id,
            text=f"Не удалось сохранить напоминание: {exc}",
        )
        return
    st.session_state[panel_key] = False
    _remember_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=str(client["client_key"]),
        kind=KIND_CALLBACK,
        now=now,
        callback_date=moment.date(),
        category=str(card.get("category") or ""),
    )
    _set_notice(
        company_id=company_id,
        action="remind",
        text=(
            f"{_client_line(client['client_name'], client['client_key'])}"
            f" — сохранено «Напомнить через» "
            f"{_branch_stamp(moment, branch_tz)}"
        ),
        client_name=str(client["client_name"]),
        client_key=str(client["client_key"]),
    )


def _cb_clear_remind(
    *,
    status_path: Path,
    invite_key: str,
    client: dict[str, Any],
    card: dict[str, Any],
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Убрать «Напомнить через»: остальные поля записи сохраняются."""
    try:
        update_status(
            status_path,
            invite_key,
            remind_at=None,
            now=now,
            company_id=company_id,
            **_status_card_fields(client, card),
        )
    except (AdminTaskStatusError, ValueError) as exc:
        _status_error_notice(
            company_id=company_id,
            text=f"Не удалось убрать напоминание: {exc}",
        )
        return
    _forget_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=str(client["client_key"]),
        kinds=[KIND_CALLBACK],
        now=now,
    )
    _set_notice(
        company_id=company_id,
        action="remind_clear",
        text=(
            f"{_client_line(client['client_name'], client['client_key'])}"
            f" — «Напомнить через» снято. {_branch_stamp(now, branch_tz)}"
        ),
        client_name=str(client["client_name"]),
        client_key=str(client["client_key"]),
    )


def _cb_import_report(
    *,
    status_path: Path,
    company_id: str,
    timezone_name: str,
    now: datetime,
    upload_key: str,
) -> None:
    """Перенести ответы администратора из загруженного XLSX в статус."""
    uploaded = st.session_state.get(upload_key)
    if uploaded is None:
        _status_error_notice(
            company_id=company_id,
            text="Файл отчёта не выбран.",
        )
        return
    try:
        payload = (
            uploaded.getvalue()
            if hasattr(uploaded, "getvalue")
            else bytes(uploaded)
        )
        outcome = import_report(
            payload,
            status_path=status_path,
            now=now,
            timezone_name=timezone_name,
        )
    except AdminTaskImportError as exc:
        _status_error_notice(
            company_id=company_id,
            text=f"Импорт отклонён: {exc}",
        )
        return
    st.session_state[IMPORT_RESULT_KEY] = {
        "company_id": outcome.company_id,
        "section_company_id": company_id,
        "summary": outcome.summary_text,
        "warnings": list(outcome.warnings[:10]),
        "status_path": outcome.status_path,
    }
    note_company = outcome.company_id or company_id
    if note_company == company_id:
        text = (
            f"Отметки загружены из отчёта: изменено {outcome.applied}, "
            f"удалено {outcome.deleted}, пропущено {outcome.skipped}."
        )
    else:
        text = (
            f"Отметки загружены из отчёта филиала {note_company}: изменено "
            f"{outcome.applied}, удалено {outcome.deleted}, пропущено "
            f"{outcome.skipped}. Открыт филиал {company_id} — записи лежат "
            f"в его статусе обработки."
        )
    _set_notice(
        company_id=company_id,
        action="import_report",
        text=text,
    )


def _cb_undo_notice(
    *,
    company_id: str,
    marks_path: Path,
    results_path: Path,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """«Отменить действие» в постоянном блоке подтверждения."""
    notice = _current_notice(company_id)
    if notice is None:
        return
    _undo_notice(
        notice,
        company_id=company_id,
        marks_path=marks_path,
        results_path=results_path,
        now=now,
        branch_tz=branch_tz,
    )


def _cb_hide_notice() -> None:
    """«Скрыть уведомление»: убрать подтверждение, не трогая отметку."""
    _clear_notice()


def _cb_clear_marks(
    *,
    marks_path: Path,
    invite_key: str,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Снять отметку «обработано» из блока локальных отметок."""
    try:
        unmark_processed(marks_path, [invite_key])
    except InviteMarksError as exc:
        _set_notice(
            company_id=company_id,
            action="undo_error",
            text=f"Не удалось снять отметку «обработано»: {exc}",
            kind="error",
        )
        return
    _forget_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=_client_key_of(invite_key),
        kinds=[KIND_CONTACTED],
        now=now,
    )
    _set_notice(
        company_id=company_id,
        action="undo",
        text=(
            f"{_key_description(invite_key)} — отметка «обработано» снята. "
            f"{_branch_stamp(now, branch_tz)}"
        ),
    )


def _cb_clear_refusal(
    *,
    results_path: Path,
    invite_key: str,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Снять отказ: приглашение вернётся, если окно и фильтры позволяют."""
    try:
        clear_result(results_path, [invite_key])
    except CallResultsError as exc:
        _set_notice(
            company_id=company_id,
            action="undo_error",
            text=f"Не удалось снять отказ: {exc}",
            kind="error",
        )
        return
    _forget_contact(
        company_id=company_id,
        invite_key=invite_key,
        client_key=_client_key_of(invite_key),
        kinds=[KIND_REFUSED],
        now=now,
    )
    _set_notice(
        company_id=company_id,
        action="undo",
        text=(
            f"{_key_description(invite_key)} — отказ снят. Если окно ещё "
            f"актуально и пара подходит текущим фильтрам, приглашение вернётся "
            f"в список. {_branch_stamp(now, branch_tz)}"
        ),
    )


RESULT_NOTICE_TEXTS = {
    RESULT_BOOKED: "отмечено: «Записал» — локальная отметка администратора",
    RESULT_RESCHEDULED: "отмечено: «Перенёс» — локальная отметка администратора",
    RESULT_REFUSED: (
        "отмечено: «Отказ». Приглашение убрано из активного списка"
    ),
}



CONTACT_CODES_BY_LABEL = {label: code for code, label in CONTACT_CHOICES}
DELIVERY_CODES_BY_LABEL = {label: code for code, label in DELIVERY_CHOICES}


def _contact_code(value: str | None) -> str:
    """Код канала по значению виджета: принимает код или подпись."""
    text = str(value or "").strip()
    if text in CONTACT_TITLES:
        return text
    return CONTACT_CODES_BY_LABEL.get(text, "")


def _delivery_code(value: str | None) -> str:
    """Код доставки по значению виджета: принимает код или подпись."""
    text = str(value or "").strip()
    if text in DELIVERY_TITLES:
        return text
    return DELIVERY_CODES_BY_LABEL.get(text, "")


def _render_admin_status_block(
    key: str,
    client: dict[str, Any],
    *,
    card: dict[str, Any],
    status: dict[str, AdminTaskStatusEntry],
    status_path: Path,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Блок обработки: телефон, «Связались», доставка, «Не беспокоить».

    Только локальное сохранение через колбэки виджетов: ничего не
    отправляется и не меняет записи YCLIENTS.
    """
    entry = status.get(key)
    saved_contact = entry.contact_status if entry is not None else None
    saved_delivery = entry.delivery_status if entry is not None else None
    saved_dnd = bool(entry.do_not_disturb) if entry is not None else False
    saved_remind = entry.remind_at if entry is not None else None
    phone = "".join(
        character
        for character in str(client["client_key"])
        if character.isdigit()
    )
    with st.container(border=True):
        st.markdown("**Обработка клиента**")
        st.caption(f"Телефон: {phone or client['client_key'] or '—'}")
        contact_key = f"{CONTACT_KEY_PREFIX}-{key}"
        contact_labels = ["— не выбрано —"] + [
            label for _, label in CONTACT_CHOICES
        ]
        contact_index = 0
        if saved_contact:
            for index, (code, label) in enumerate(CONTACT_CHOICES, start=1):
                if code == saved_contact:
                    contact_index = index
                    break
        st.selectbox(
            "Связались",
            contact_labels,
            index=contact_index,
            key=contact_key,
            on_change=_cb_save_contact,
            kwargs={
                "status_path": status_path,
                "invite_key": key,
                "client": client,
                "card": card,
                "company_id": company_id,
                "now": now,
                "branch_tz": branch_tz,
                "widget_key": contact_key,
            },
        )
        current_contact = _contact_code(
            st.session_state.get(contact_key) or saved_contact
        )
        if delivery_allowed(current_contact or None):
            delivery_key = f"{DELIVERY_KEY_PREFIX}-{key}"
            delivery_labels = ["— не выбрано —"] + [
                label for _, label in DELIVERY_CHOICES
            ]
            delivery_index = 0
            if saved_delivery:
                for index, (code, label) in enumerate(
                    DELIVERY_CHOICES, start=1
                ):
                    if code == saved_delivery:
                        delivery_index = index
                        break
            st.selectbox(
                "Статус доставки",
                delivery_labels,
                index=delivery_index,
                key=delivery_key,
                on_change=_cb_save_delivery,
                kwargs={
                    "status_path": status_path,
                    "invite_key": key,
                    "client": client,
                    "card": card,
                    "company_id": company_id,
                    "now": now,
                    "branch_tz": branch_tz,
                    "widget_key": delivery_key,
                },
            )
        dnd_key = f"{DND_KEY_PREFIX}-{key}"
        st.checkbox(
            "Не беспокоить",
            value=saved_dnd,
            key=dnd_key,
            on_change=_cb_toggle_do_not_disturb,
            kwargs={
                "status_path": status_path,
                "invite_key": key,
                "client": client,
                "card": card,
                "company_id": company_id,
                "now": now,
                "branch_tz": branch_tz,
                "widget_key": dnd_key,
            },
        )
        _render_remind_panel(
            key,
            client,
            card=card,
            status_path=status_path,
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
            saved_remind=saved_remind,
        )


def _render_remind_panel(
    key: str,
    client: dict[str, Any],
    *,
    card: dict[str, Any],
    status_path: Path,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    saved_remind: datetime | None,
) -> None:
    """«Напомнить через»: выбор даты и времени в поясе филиала."""
    state_key = f"{REMIND_PANEL_KEY_PREFIX}-{key}"
    if saved_remind is not None:
        preferred = (
            saved_remind.astimezone(branch_tz)
            if saved_remind.tzinfo is not None
            else saved_remind.replace(tzinfo=branch_tz)
        )
        st.caption(f"Напомнить через: {preferred:%d.%m.%Y %H:%M}")
        st.button(
            "Убрать напоминание",
            key=f"{state_key}-clear",
            on_click=_cb_clear_remind,
            kwargs={
                "status_path": status_path,
                "invite_key": key,
                "client": client,
                "card": card,
                "company_id": company_id,
                "now": now,
                "branch_tz": branch_tz,
            },
        )
        return
    if not _toggle_panel(
        state_key,
        open_label="Напомнить через",
        close_label="Скрыть напоминание",
    ):
        return
    st.caption(REMIND_NOTE)
    default_day = (now + timedelta(days=1)).date()
    columns = st.columns(3)
    columns[0].date_input(
        "Дата «Напомнить через»",
        value=default_day,
        key=f"{state_key}-date",
    )
    columns[1].time_input(
        "Время «Напомнить через»",
        value=default_time,
        key=f"{state_key}-time",
    )
    columns[2].button(
        "Сохранить время напоминания",
        key=f"{state_key}-save",
        on_click=_cb_save_remind,
        kwargs={
            "status_path": status_path,
            "invite_key": key,
            "client": client,
            "card": card,
            "company_id": company_id,
            "now": now,
            "branch_tz": branch_tz,
            "date_key": f"{state_key}-date",
            "time_key": f"{state_key}-time",
            "panel_key": state_key,
        },
    )


def _render_call_result_buttons(
    key: str,
    client: dict[str, Any],
    *,
    card: dict[str, Any],
    results: dict[str, CallResult],
    results_path: Path,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Результат звонка: только локальная запись, статус со временем и отмена."""
    recorded = results.get(key)
    if recorded is not None:
        status = (
            f"Результат звонка: «{recorded.title}», изменено "
            f"{recorded.recorded_text}"
        )
        if recorded.is_callback:
            status += f"; напоминание {recorded.reminder_text}"
            if recorded.is_overdue(now):
                status += " — срок прошёл"
        st.caption(status)
        st.button(
            "Отменить отметку звонка",
            key=f"{UNDO_KEY_PREFIX}-result-{key}",
            on_click=_cb_clear_result,
            kwargs={
                "results_path": results_path,
                "invite_key": key,
                "client_name": client["client_name"],
                "client_key": client["client_key"],
                "company_id": company_id,
                "now": now,
                "branch_tz": branch_tz,
            },
        )
    direct = [
        item for item in RESULT_CHOICES if item[0] != RESULT_CALLBACK_LATER
    ]
    columns = st.columns(len(direct) + 1)
    for column, (code, label) in zip(columns, direct):
        column.button(
            label,
            key=f"{RESULT_KEY_PREFIX}-{code}-{key}",
            on_click=_cb_record_result,
            kwargs={
                "results_path": results_path,
                "invite_key": key,
                "code": code,
                "client_name": client["client_name"],
                "client_key": client["client_key"],
                "staff_name": card["staff_name"],
                "window_start": card["start"].isoformat(),
                "category": client["category"],
                "company_id": company_id,
                "now": now,
                "branch_tz": branch_tz,
            },
        )
    with columns[-1]:
        _render_callback_panel(
            key,
            client,
            card=card,
            results_path=results_path,
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
            recorded=recorded,
        )


def _render_callback_panel(
    key: str,
    client: dict[str, Any],
    *,
    card: dict[str, Any],
    results_path: Path,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    recorded: CallResult | None,
) -> None:
    """«Перезвонить позже»: выбор даты и времени в поясе филиала."""
    state_key = f"{CALLBACK_PANEL_KEY_PREFIX}-{key}"
    if not _toggle_panel(
        state_key,
        open_label="Перезвонить позже",
        close_label="Скрыть время напоминания",
    ):
        return
    st.caption(CALLBACK_PANEL_NOTE)
    default_day = (now + timedelta(days=1)).date()
    default_time = time(10, 0)
    if recorded is not None and recorded.reminder_at is not None:
        preferred = recorded.reminder_at.astimezone(branch_tz)
        default_day = preferred.date()
        default_time = preferred.time().replace(second=0, microsecond=0)
    columns = st.columns(3)
    chosen_day = columns[0].date_input(
        "Дата напоминания",
        value=default_day,
        key=f"{state_key}-date",
    )
    chosen_time = columns[1].time_input(
        "Время напоминания",
        value=default_time,
        key=f"{state_key}-time",
    )
    columns[2].button(
        "Сохранить напоминание",
        key=f"{state_key}-save",
        on_click=_cb_save_callback,
        kwargs={
            "results_path": results_path,
            "invite_key": key,
            "client_name": client["client_name"],
            "client_key": client["client_key"],
            "staff_name": card["staff_name"],
            "window_start": card["start"].isoformat(),
            "category": client["category"],
            "company_id": company_id,
            "now": now,
            "branch_tz": branch_tz,
            "date_key": f"{state_key}-date",
            "time_key": f"{state_key}-time",
            "panel_key": state_key,
        },
    )


def _toggle_panel(
    key: str,
    *,
    open_label: str,
    close_label: str,
) -> bool:
    """Кнопка-переключатель панели: состояние применяется в том же прогоне.

    Состояние меняет колбэк кнопки: Streamlit вызывает его до отрисовки, поэтому
    подпись кнопки и текст панели сразу считаются по новому значению
    `st.session_state`. Отдельный `st.rerun()` не нужен.
    """
    state_key = key

    def _flip() -> None:
        st.session_state[state_key] = not bool(
            st.session_state.get(state_key, False)
        )

    shown = bool(st.session_state.get(state_key, False))
    st.button(
        close_label if shown else open_label,
        key=f"{state_key}-button",
        on_click=_flip,
    )
    return bool(st.session_state.get(state_key, False))


def _render_call_script(
    key: str,
    client: dict[str, Any],
    *,
    card: dict[str, Any],
    now: datetime | None = None,
) -> None:
    """Кнопка «Сценарий звонка» раскрывает и скрывает готовые тезисы."""
    if not _toggle_panel(
        f"{SCRIPT_KEY_PREFIX}-{key}",
        open_label="Сценарий звонка",
        close_label="Скрыть сценарий звонка",
    ):
        return
    script = build_call_script(client, card, now=now)
    st.info(script.text)


def _render_discount_block(
    key: str,
    client: dict[str, Any],
    *,
    card: dict[str, Any],
    rules: DiscountRules | None,
    load_percent: float | None,
    window_day: date,
    channel: str,
    today: date,
    branch: BranchConfig,
    now: datetime | None = None,
) -> None:
    """Рекомендация скидки и черновик предложения. Только показ, без отправки."""
    if rules is None:
        return
    recommendation: DiscountRecommendation = recommendation_for_card(
        rules=rules,
        client=client,
        card=card,
        window_day=window_day,
        today=today,
        load_percent=load_percent,
    )
    st.caption(
        f"Рекомендуемая скидка (только для администратора): "
        f"{recommendation.percent_text} — {recommendation.reason}"
    )
    if not _toggle_panel(
        f"{DRAFT_KEY_PREFIX}-{key}",
        open_label="Черновик предложения",
        close_label="Скрыть черновик",
    ):
        return
    # Тезисы собираются с «сейчас»: прошедшее время в черновик не попадает.
    draft: OfferDraft = build_offer_draft(
        recommendation,
        channel=channel,
        script=build_call_script(client, card, now=now),
        branch=branch,
    )
    st.text_area(
        "Черновик, не отправлено",
        value=draft.text,
        height=220,
        key=f"{DRAFT_KEY_PREFIX}-text-{key}",
        help=(
            "Скидка взята из рекомендации: черновик её не выбирает. "
            "Ссылка на онлайн-запись и адрес — из настроек филиала."
        ),
    )
    st.caption(
        f"Канал: {draft.channel_title}. Статус: {draft.marker}."
    )


def _render_admin_task_block(
    key: str,
    client: dict[str, Any],
    *,
    card: dict[str, Any],
    rules: DiscountRules | None,
    load_percent: float | None,
    window_day: date,
    channel: str,
    today: date,
    branch: BranchConfig,
    now: datetime | None = None,
) -> None:
    """Блок «Задача администратору»: готовые факты карточки и текст сообщения.

    Ничего не отправляет и не пишет файлы: кнопки только запоминают выбранное
    действие в `st.session_state` и показывают, какое действие подготовлено.
    """
    if rules is None:
        return
    recommendation: DiscountRecommendation = recommendation_for_card(
        rules=rules,
        client=client,
        card=card,
        window_day=window_day,
        today=today,
        load_percent=load_percent,
    )
    task: AdminTask = build_admin_task(
        client,
        card,
        recommendation,
        channel=channel,
        branch=branch,
        now=now,
    )
    with st.container(border=True):
        st.markdown("**Задача администратору**")
        rows = {
            "Клиент": task.client_name or task.client_key or "имя не указано",
            "Стадия": task.stage_title or task.stage,
            "Услуга": task.service or "—",
            "Мастер": task.master or "—",
            "Варианты окон": "; ".join(task.windows) if task.windows else "—",
            "Рекомендуемая скидка": task.discount,
            "Причина предложения": task.discount_reason or "—",
        }
        for label, value in rows.items():
            st.caption(f"{label}: {value}")
        st.caption(
            "Готовый текст сообщения — собран только из готовых тезисов "
            "карточки; отправка не выполняется."
        )
        # Текст только показывается: содержимое этого блока нигде не читается,
        # копируется штатным выделением. `st.text` выводит строку буквально:
        # Markdown и HTML не разбираются, а `white-space: pre-line` сохраняет
        # переносы строк сообщения. `st.code` подключал на каждую карточку
        # Prism (1,49 МБ JS), из-за чего страница с 148 карточками не
        # дорисовывалась; `st.markdown` склеил бы семь строк в один абзац.
        st.text(task.text)
        action_key = f"{ADMIN_ACTION_KEY_PREFIX}-{key}"
        st.caption(ADMIN_ACTION_NOTE)
        columns = st.columns(len(ADMIN_ACTION_LABELS))
        for column, (code, label) in zip(columns, ADMIN_ACTION_LABELS):
            if column.button(label, key=f"{action_key}-{code}"):
                # Только готовим действие: ничего не отправляем и не пишем.
                st.session_state[action_key] = code
        prepared = st.session_state.get(action_key)
        if prepared in ADMIN_ACTION_TITLES:
            st.caption(
                f"Подготовлено действие: «{ADMIN_ACTION_TITLES[prepared]}» — "
                f"{task.client_name or task.client_key}. Отправка не выполняется."
            )


def _render_client_block(
    title: str,
    clients: Sequence[dict[str, Any]],
    *,
    card: dict[str, Any],
    marks: dict[str, str],
    marks_path: Path,
    results: dict[str, CallResult],
    results_path: Path,
    rules: DiscountRules | None,
    load_percent: float | None,
    channel: str,
    today: date,
    branch: BranchConfig,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
    status: dict[str, AdminTaskStatusEntry] | None = None,
    status_path: Path | None = None,
) -> None:
    if not clients:
        return
    st.markdown(f"*{title}*")
    # Повтор той же пары «клиент + категория» в одном окне дал бы одинаковые
    # ключи виджетов и падение отрисовки; показываем пару один раз.
    seen_clients: set[tuple[str, str]] = set()
    for client in clients:
        client_id = (str(client["client_key"]), str(client["category"]))
        if client_id in seen_clients:
            continue
        seen_clients.add(client_id)
        key = mark_key(
            card["staff_id"],
            card["start"].isoformat(),
            client["client_key"],
            client["category"],
            company_id=company_id,
        )
        marked_at = marks.get(key)
        processed = marked_at is not None
        label = (
            f"{client['client_key']} {client['client_name']} — "
            f"{client['category']}, {client['normative_minutes']:g} мин, "
            f"приоритет {client['priority']} ({client['priority_title']})"
        )
        if processed:
            label += f" ✔ {MARK_PROCESSED_TITLE.lower()}"
        st.markdown(f"- {label}")
        daily = client.get("daily")
        # Стадия — только подпись: скидку показывает блок рекомендации ниже,
        # поэтому «без скидок» здесь не утверждается.
        st.caption(f"Стадия: «{client['stage_title']}»")
        st.caption(f"Причина: {client['reason']}")
        if daily is not None:
            _render_daily_details(client, card, daily)
        alternatives = [] if daily is not None else client.get("alternatives") or []
        variants = _variants_caption(alternatives)
        if variants:
            st.caption(variants)
        if client["replacement_required"]:
            st.caption(f"Замена уволенного мастера {client['former_master']}.")
        if processed:
            st.caption(
                f"{MARK_PROCESSED_TITLE}: изменено {mark_text(marked_at)}"
            )
            st.button(
                "Отменить отметку «обработано»",
                key=f"{UNDO_KEY_PREFIX}-mark-{key}",
                on_click=_cb_unmark,
                kwargs={
                    "marks_path": marks_path,
                    "invite_key": key,
                    "client_name": client["client_name"],
                    "client_key": client["client_key"],
                    "company_id": company_id,
                    "now": now,
                    "branch_tz": branch_tz,
                },
            )
        else:
            st.button(
                "Отметить как обработано",
                key=f"{MARK_KEY_PREFIX}-{key}",
                on_click=_cb_mark,
                kwargs={
                    "marks_path": marks_path,
                    "invite_key": key,
                    "client_name": client["client_name"],
                    "client_key": client["client_key"],
                    "company_id": company_id,
                    "now": now,
                    "branch_tz": branch_tz,
                },
            )
        _render_call_result_buttons(
            key,
            client,
            card=card,
            results=results,
            results_path=results_path,
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
        )
        _render_admin_status_block(
            key,
            client,
            card=card,
            status=status or {},
            status_path=status_path or status_path_near(marks_path, company_id),
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
        )
        # Для очереди дня генераторы текста получают 2–3 варианта начала записи
        # вместо одного окна: жёсткое время клиенту не назначается.
        text_card, text_client = daily_text_views(card, client)
        _render_call_script(key, text_client, card=text_card, now=now)
        _render_discount_block(
            key,
            text_client,
            card=text_card,
            rules=rules,
            load_percent=load_percent,
            window_day=card["start"].date(),
            channel=channel,
            today=today,
            branch=branch,
            now=now,
        )
        _render_admin_task_block(
            key,
            text_client,
            card=text_card,
            rules=rules,
            load_percent=load_percent,
            window_day=card["start"].date(),
            channel=channel,
            today=today,
            branch=branch,
            now=now,
        )


def _render_daily_details(
    client: dict[str, Any],
    card: dict[str, Any],
    daily: Any,
) -> None:
    """Очередь дня: фонд, справка по конверсии и варианты начала."""
    st.caption(
        f"Мастер: {card['staff_name']}; день: {daily.day:%d.%m.%Y}; "
        f"услуги: {', '.join(client['services']) or client['category']}; "
        f"норматив: {client['normative_minutes']:g} мин."
    )
    st.caption(
        f"Свободный фонд мастера за день: {daily.fund_minutes:g} мин. "
        f"Бюджет приглашений дня: {daily.budget_minutes:g} мин "
        f"(конверсия {daily.conversion_percent}% = ×"
        f"{100 / daily.conversion_percent:g}). "
        f"Лимит на этого клиента: {daily.client_limit}. "
        f"Позиция в очереди: {daily.position}; "
        f"занято бюджета: {daily.used_minutes:g} мин."
    )
    st.caption("Есть свободное время в течение дня. Время клиенту не назначено.")
    if daily.fitting_text:
        st.caption(
            "Свободные интервалы мастера, куда помещается норматив "
            "(справка администратору): " + "; ".join(daily.fitting_text)
        )
    if daily.starts:
        st.caption(
            f"Варианты начала для сообщения: {daily.starts_text} "
            f"({daily.choice_note})."
        )
    alternatives = getattr(daily, "alternatives", ())
    if alternatives:
        st.caption(
            "Окна других мастеров того же направления: "
            + "; ".join(
                f"{moment:%H:%M} — {name}" for moment, _staff_id, name in alternatives
            )
            + "."
        )
    if daily.also:
        st.caption("Также подходит: " + "; ".join(daily.also) + ".")


def _limit_clients(
    personal: Sequence[dict[str, Any]],
    others: Sequence[dict[str, Any]],
    limit: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Ограничить число показанных клиентов окна; персональные идут первыми.

    Порядок внутри групп не меняется, обрезается только хвост «остальных».
    """
    shown_personal = list(personal[:limit])
    room = max(limit - len(shown_personal), 0)
    return shown_personal, list(others[:room])


def render_window_cards(
    windows: Sequence[dict[str, Any]],
    *,
    marks: dict[str, str],
    marks_path: Path,
    client_limit: int = DEFAULT_CLIENT_LIMIT,
    results: dict[str, CallResult] | None = None,
    results_path: Path | None = None,
    rules: DiscountRules | None = None,
    load_percents: dict[tuple[str, date], float | None] | None = None,
    channel: str = DEFAULT_CHANNEL,
    today: date | None = None,
    branch: BranchConfig | None = None,
    company_id: str = "",
    now: datetime | None = None,
    branch_tz: ZoneInfo | None = None,
    status: dict[str, AdminTaskStatusEntry] | None = None,
    status_path: Path | None = None,
    callback_due: Mapping[str, Any] | None = None,
    stayed: Mapping[str, str] | None = None,
) -> None:
    """Окна с клиентами: персональные первыми, пустые — в конце.

    Филиал обязателен: отметки и результаты звонка привязаны к филиалу, а не
    только к окну, поэтому без `company_id` они не показываются и не пишутся.
    ``callback_due`` — клиенты, которым пора перезвонить: в карточке окна они
    помечаются «Перезвонить сегодня» / «Просрочено N дн.».
    ``stayed`` — с кем связались сегодня вручную: карточка держится до конца
    дня с пометкой «Связались сегодня».
    """
    results = results or {}
    due = callback_due or {}
    stay_labels = stayed or {}
    results_path = results_path or call_results_path_near(marks_path)
    load_percents = load_percents or {}
    today = today or date.today()
    if now is None:
        now = datetime.now(branch_tz) if branch_tz is not None else datetime.now()
    # Конфигурацию филиала читаем один раз на отрисовку, а не на карточку.
    branch = branch or load_branch_config(company_id)
    # Одно и то же окно может прийти дважды, если в источнике пересекаются
    # свободные интервалы смены. Повторная отрисовка даёт одинаковые ключи
    # виджетов, и Streamlit прерывает отрисовку (StreamlitDuplicateElementKey),
    # поэтому второе такое окно пропускается: подбор от этого не меняется.
    seen_windows: set[tuple[str, str]] = set()
    for card in windows:
        window_id = (str(card["staff_id"]), card["start"].isoformat())
        if window_id in seen_windows:
            continue
        seen_windows.add(window_id)
        day_info = card.get("daily")
        if day_info is not None:
            title = (
                f"{card['staff_name']} — {card['start']:%d.%m.%Y}, "
                f"свободный фонд {round(day_info.fund_minutes)} мин, "
                f"в очереди {day_info.in_queue} клиентов"
            )
        else:
            title = (
                f"{card['staff_name']} — "
                f"{card['start']:%d.%m.%Y %H:%M}–{card['end']:%H:%M}, "
                f"{round(card['duration_minutes'])} мин"
            )
        with st.container(border=True):
            st.markdown(f"**{title}**")
            if day_info is not None:
                st.caption(
                    "Свободное время в течение дня: "
                    + "; ".join(day_info.intervals_text)
                    + f". Бюджет приглашений {day_info.budget_minutes:g} мин "
                    f"(конверсия {day_info.conversion_percent}%), "
                    f"занято {day_info.used_minutes:g} мин."
                )
            if card["categories"]:
                st.caption("Категории: " + ", ".join(card["categories"]))
            if not card["has_candidates"]:
                st.info(
                    "Нет подходящих клиентов на этот день."
                    if day_info is not None
                    else "Нет подходящих клиентов для этого окна."
                )
            for replacement in card["replacements"]:
                if replacement["needs_admin"]:
                    st.warning(replacement["note"])
                else:
                    st.success(replacement["note"])
            personal = [item for item in card["clients"] if item["personal"]]
            others = [item for item in card["clients"] if not item["personal"]]
            total = len(personal) + len(others)
            window_day = card["start"].date()
            due_here = [
                item
                for item in card["clients"]
                if str(item.get("client_key")) in due
            ]
            if due_here:
                # Метка в карточке: клиент сам просил перезвонить.
                st.caption(
                    "Перезвонить: "
                    + "; ".join(
                        f"{item.get('client_name') or 'клиент'} — "
                        f"{due[str(item.get('client_key'))].title(today)}"
                        for item in due_here
                    )
                )
            stay_here = [
                item
                for item in card["clients"]
                if str(item.get("client_key")) in stay_labels
            ]
            if stay_here:
                # Карточка держится до конца дня: администратор дополняет
                # статус доставки и «Напомнить через».
                st.caption(
                    "Связались сегодня: "
                    + "; ".join(
                        f"{item.get('client_name') or 'клиент'} — "
                        f"{stay_labels[str(item.get('client_key'))]}"
                        for item in stay_here
                    )
                )
            load_percent = load_percents.get((card["staff_id"], window_day))
            shown_personal, shown_others = _limit_clients(
                personal, others, client_limit
            )
            for block_title, block_clients in (
                ("Персональные клиенты", shown_personal),
                ("Остальные подходящие клиенты", shown_others),
            ):
                _render_client_block(
                    block_title,
                    block_clients,
                    card=card,
                    marks=marks,
                    marks_path=marks_path,
                    results=results,
                    results_path=results_path,
                    status=status or {},
                    status_path=status_path,
                    rules=rules,
                    load_percent=load_percent,
                    channel=channel,
                    today=today,
                    branch=branch,
                    company_id=company_id,
                    now=now,
                    branch_tz=branch_tz or now.tzinfo,
                )
            hidden = total - len(shown_personal) - len(shown_others)
            if hidden > 0:
                st.caption(
                    f"Показано {total - hidden} из {total} клиентов окна. "
                    "Остальные скрыты, чтобы страница не тормозила; увеличьте "
                    "«Клиентов в окне»."
                )
            clarify = card["needs_clarification"]
            if clarify:
                st.caption(
                    f"Требует уточнения: {len(clarify)} — полный список в "
                    f"блоке «{TITLE_CLARIFICATION}» ниже."
                )
            if card["other_branch_count"]:
                st.caption(
                    f"Из других филиалов (в списке окна не показаны): "
                    f"{card['other_branch_count']} — см. блок "
                    f"«{TITLE_OTHER_BRANCH}»."
                )


# Сколько строк таблицы показывать в блоках «уточнения» и «другой филиал».
# Полное число остаётся в подписи: длинная таблица тормозит каждую перерисовку.
SECTION_ROWS_LIMIT = 200


def _render_section(
    title: str,
    rows: Sequence[dict[str, Any]],
    *,
    empty_note: str,
) -> None:
    st.markdown(f"**{title}**")
    if not rows:
        st.caption(empty_note)
        return
    total = len(rows)
    shown = list(rows[:SECTION_ROWS_LIMIT])
    st.dataframe(shown, use_container_width=True, hide_index=True)
    if total > len(shown):
        st.caption(
            f"Показано {len(shown)} из {total} строк: полный список не "
            "выводится, чтобы страница не тормозила. Уточните фильтры, "
            "чтобы сузить список."
        )


def render_empty_blocks(
    result: WhoToInvite,
    filters: InviteFilters | None = None,
) -> None:
    """Отдельные блоки: уточнения, отсутствие окон и неразмещённые замены.

    У клиентов в блоках «Требует уточнения» и «Другой филиал» нет стадии,
    поэтому при выбранной стадии эти блоки не показываются вовсе: фильтр
    по стадии относится только к приглашениям.
    """
    by_stage = filters is not None and bool(filters.stage)
    if not by_stage:
        _render_section(
            TITLE_CLARIFICATION,
            clarification_rows(result),
            empty_note="Блок «Требует уточнения» пуст.",
        )
        _render_section(
            TITLE_OTHER_BRANCH,
            other_branch_rows(result),
            empty_note="Клиентов только из других филиалов нет.",
        )
    _render_section(
        TITLE_NO_WINDOWS,
        [],
        empty_note=(
            "Свободных окон, подходящих клиентам, нет."
            if not result.windows
            else "Все найденные окна показаны выше."
        ),
    )
    if result.daily is not None and not by_stage:
        _render_section(
            TITLE_NO_FIT,
            daily_unplaced_rows(result),
            empty_note="Кандидатов без окна нет.",
        )
    _render_section(
        TITLE_UNPLACED,
        unplaced_rows(result),
        empty_note="Неразмещённых замен нет.",
    )


def _drop_refused(
    windows: Sequence[Any],
    refused: set[str],
    *,
    company_id: str,
    now: datetime,
) -> list[Any]:
    """Убрать из очереди показа клиентов с отказом, не меняя окна целиком.

    Стадии, приоритеты, нормативы и порядок не пересчитываются: снимаются
    только карточки пар «окно + клиент», по которым уже зафиксирован отказ в
    этом филиале. Профиль, история и сами окна остаются как были. Прошедшее
    окно не возвращает никого: снятие отказа оживляет только актуальные
    приглашения, окно в прошлом остаётся без клиентов.
    """
    if not refused:
        return list(windows)
    kept: list[Any] = []
    for item in windows:
        past = item.end <= now

        def visible(client: Any) -> bool:
            if past:
                return False
            key = mark_key(
                item.staff_id,
                item.start.isoformat(),
                client.client_key,
                client.category,
                company_id=company_id,
            )
            return key not in refused

        personal = tuple(client for client in item.personal if visible(client))
        others = tuple(client for client in item.others if visible(client))
        if personal == item.personal and others == item.others:
            kept.append(item)
        else:
            kept.append(replace(item, personal=personal, others=others))
    return kept


def callbacks_due_rows(
    rules: Exclusions | None,
    *,
    now: datetime,
    names: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Строки блока «Перезвонить сегодня» из правил контактов.

    Просроченные идут сверху: дата перезвона уже прошла — это долг перед
    клиентом. Номер показывается полностью со ссылкой `tel:` (по нему звонят)
    и каналом, которым связались в прошлый раз.
    """
    if rules is None or not rules.callbacks_due:
        return []
    today = now.date()
    mapping = names or {}
    rows: list[dict[str, Any]] = []
    for key, item in rules.callbacks_due.items():
        overdue = item.days_overdue(today)
        tel = phone_for_tel(key)
        phone_text = format_phone(key) or key
        title = CONTACT_TITLES.get(item.channel, item.channel or "—")
        link = channel_link(item.channel, key)
        rows.append(
            {
                "Клиент": mapping.get(key, "") or "имя не указано",
                "Телефон": f"[{phone_text}](tel:{tel})" if tel else phone_text,
                "Канал": f"[{title}]({link})" if link else title,
                "Перезвонить": f"{item.callback_date:%d.%m.%Y}",
                "Состояние": (
                    "сегодня" if overdue == 0 else f"просрочено {overdue} дн."
                ),
                "Комментарий": item.comment or "—",
            }
        )
    # Сначала просроченные (по возрастанию даты), затем сегодняшние.
    rows.sort(key=lambda row: (row["Состояние"] == "сегодня", row["Перезвонить"]))
    return rows


def render_callbacks_due(rows: Sequence[dict[str, Any]]) -> None:
    """Верхний блок «Перезвонить сегодня»: кто ждёт звонка по договорённости."""
    if not rows:
        return
    _render_section("Перезвонить сегодня", rows, empty_note="Перезвонить некому.")


def _client_names(result: WhoToInvite) -> dict[str, str]:
    """Имена клиентов из готового подбора: нужны блоку перезвона."""
    names: dict[str, str] = {}
    for entry in result.pool:
        key = str(getattr(entry, "client_key", ""))
        if key:
            names.setdefault(key, str(getattr(entry, "client_name", "")))
    for window in result.windows:
        for client in window.personal + window.others:
            key = str(getattr(client, "client_key", ""))
            if key:
                names.setdefault(key, str(getattr(client, "client_name", "")))
    return names


def render_callback_reminders(
    results: dict[str, CallResult],
    *,
    now: datetime,
    results_path: Path,
    company_id: str,
    branch_tz: ZoneInfo,
) -> None:
    """Отдельный блок «Напоминания перезвонить»: только локальные отметки.

    Просроченное напоминание остаётся в списке и помечается как просроченное:
    оно не удаляется само. Снять ошибочное напоминание можно только вручную.
    """
    reminders = callback_reminders(results.values(), now=now)
    rows = [
        {
            "Клиент": item.client_name or "имя не указано",
            "Телефон (ключ)": item.client_key or "—",
            "Категория": item.category or "—",
            "Мастер": item.staff_name or "—",
            "Окно": item.window_text,
            "Напомнить": item.reminder_text,
            "Состояние": (
                "срок прошёл" if item.is_overdue(now) else "ожидает срока"
            ),
            "Отмечено": item.recorded_text,
        }
        for item in reminders
    ]
    _render_section(
        TITLE_CALLBACK_REMINDERS,
        rows,
        empty_note="Напоминаний перезвонить нет.",
    )
    for item in reminders:
        columns = st.columns([4, 1])
        columns[0].caption(
            f"{item.client_name or item.client_key} — "
            f"напомнить {item.reminder_text}"
            + (" (срок прошёл)" if item.is_overdue(now) else "")
        )
        columns[1].button(
            "Отменить",
            key=f"{UNDO_KEY_PREFIX}-callback-{item.key}",
            on_click=_cb_clear_result,
            kwargs={
                "results_path": results_path,
                "invite_key": item.key,
                "client_name": item.client_name,
                "client_key": item.client_key,
                "company_id": company_id,
                "now": now,
                "branch_tz": branch_tz,
                "done_text": "напоминание снято",
            },
        )


def _render_local_entries(
    title: str,
    entries: Sequence[tuple[str, str]],
    *,
    empty_note: str,
    callback,
    button_prefix: str,
) -> None:
    """Список локальных отметок: текст строки, время изменения и отмена."""
    st.markdown(f"**{title}**")
    if not entries:
        st.caption(empty_note)
        return
    for key, text in entries:
        columns = st.columns([5, 1])
        columns[0].caption(text)
        columns[1].button(
            "Снять",
            key=f"{UNDO_KEY_PREFIX}-{button_prefix}-{key}",
            on_click=callback,
            kwargs={"invite_key": key},
        )


def _key_description(key: str) -> str:
    """Читаемая подпись приглашения по ключу (филиал и мастер — из ключа)."""
    parsed = parse_key(key)
    if parsed is None:
        return key
    return (
        f"{parsed.client_key or 'клиент не указан'} — "
        f"{parsed.category or 'категория не указана'}, "
        f"мастер {parsed.staff_id or '—'}, окно {parsed.window_text}"
    )


def render_local_marks(
    marks: dict[str, str],
    *,
    marks_path: Path,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """«Отметить как обработано»: что отмечено, когда и отмена."""

    def clear_callback(invite_key: str) -> None:
        _cb_clear_marks(
            marks_path=marks_path,
            invite_key=invite_key,
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
        )

    entries = [
        (key, f"{_key_description(key)}, изменено {mark_text(value)}")
        for key, value in sorted(
            marks.items(), key=lambda item: item[1], reverse=True
        )
    ]
    _render_local_entries(
        TITLE_LOCAL_MARKS,
        entries,
        empty_note="Локальных отметок «обработано» по этому филиалу нет.",
        callback=clear_callback,
        button_prefix="local-marks",
    )


def render_refused_results(
    results: dict[str, CallResult],
    *,
    results_path: Path,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Отказы филиала: единственное место, где снимается ошибочный отказ."""
    refused = [item for item in results.values() if item.is_refused]

    def clear_callback(invite_key: str) -> None:
        _cb_clear_refusal(
            results_path=results_path,
            invite_key=invite_key,
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
        )

    entries = [
        (
            item.key,
            f"{_key_description(item.key)}, изменено {item.recorded_text}",
        )
        for item in sorted(
            refused, key=lambda item: item.recorded_at, reverse=True
        )
    ]
    _render_local_entries(
        TITLE_REFUSED,
        entries,
        empty_note="Отказов по этому филиалу нет.",
        callback=clear_callback,
        button_prefix="refusals",
    )


def render_call_results(
    results: dict[str, CallResult],
    *,
    results_path: Path,
    company_id: str,
    now: datetime,
    branch_tz: ZoneInfo,
) -> None:
    """Результаты звонков филиала с возможностью снять ошибочный.

    Пара «клиент + направление» после результата не попадает в очередь 21
    календарный день, поэтому карточка с кнопкой отмены может быть не видна:
    снять результат (и вернуть клиента в подбор) можно здесь.
    """
    def clear_callback(invite_key: str) -> None:
        item = results.get(invite_key)
        refused = item is not None and item.is_refused
        _cb_clear_result(
            results_path=results_path,
            invite_key=invite_key,
            client_name=(item.client_name if item is not None else ""),
            client_key=(item.client_key if item is not None else ""),
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
            done_text=(
                "отказ снят" if refused else "результат звонка снят"
            ),
        )

    entries = [
        (
            item.key,
            f"{_key_description(item.key)}, результат «{item.title}», "
            f"изменено {item.recorded_text}",
        )
        for item in sorted(
            (
                result
                for result in results.values()
                # Отказы показываются в своём блоке: там же их снимают.
                if not result.is_refused
            ),
            key=lambda item: item.recorded_at,
            reverse=True,
        )
    ]
    _render_local_entries(
        TITLE_CALL_RESULTS,
        entries,
        empty_note="Результатов звонков по этому филиалу нет.",
        callback=clear_callback,
        button_prefix="results",
    )


def render_legacy_cache(
    legacy_marks: dict[str, str],
    legacy_results: dict[str, Any],
) -> None:
    """Старые отметки без филиала: показываются отдельно и не применяются."""
    if not legacy_marks and not legacy_results:
        return
    with st.expander(TITLE_LEGACY_MARKS, expanded=False):
        st.caption(
            "В файлах найдены отметки старого формата без филиала. Они "
            "сохранены, но к очередям не применяются: филиал нельзя определить "
            "однозначно. Резервные копии файлов лежат рядом."
        )
        rows = [
            {
                "Файл": "invite_marks.json",
                "Ключ": key,
                "Изменено": mark_text(value),
            }
            for key, value in legacy_marks.items()
        ]
        rows += [
            {
                "Файл": "call_results.json",
                "Ключ": key,
                "Изменено": (
                    mark_text(str(value.get("recorded_at", "")))
                    if isinstance(value, dict)
                    else "—"
                ),
            }
            for key, value in legacy_results.items()
        ]
        st.dataframe(rows, use_container_width=True, hide_index=True)


def _local_blocks_renderer(
    *,
    marks: dict[str, str],
    marks_path: Path,
    results: dict[str, CallResult],
    results_path: Path,
    now: datetime,
    branch_tz: ZoneInfo,
    company_id: str,
    legacy_marks: dict[str, str],
    legacy_results: dict[str, Any],
):
    """Единый набор блоков локальных отметок филиала (вызывается трижды)."""

    def render() -> None:
        render_callback_reminders(
            results,
            now=now,
            results_path=results_path,
            company_id=company_id,
            branch_tz=branch_tz,
        )
        render_call_results(
            results,
            results_path=results_path,
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
        )
        render_refused_results(
            results,
            results_path=results_path,
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
        )
        render_local_marks(
            marks,
            marks_path=marks_path,
            company_id=company_id,
            now=now,
            branch_tz=branch_tz,
        )
        render_legacy_cache(legacy_marks, legacy_results)

    return render



def _day_rows_total(
    result: WhoToInvite, *, company_id: str, report_date: date
) -> int:
    """Сколько строк дня (окно + клиент) есть в текущем подборе."""
    keys = {
        mark_key(
            item.staff_id,
            item.start.isoformat(),
            client.client_key,
            client.category,
            company_id=company_id,
        )
        for item in result.windows
        if item.start.date() == report_date
        for client in item.personal + item.others
    }
    return len(keys)


def _cb_save_evening_report(
    *,
    status_path: Path,
    results_path: Path,
    report_path: Path,
    company_id: str,
    report_date: date,
    total_rows: int,
    now: datetime,
) -> None:
    """Собрать и сохранить вечерний отчёт: только локальный JSON-архив."""
    try:
        status = load_status_for_company(status_path, company_id)
    except AdminTaskStatusError as exc:
        _status_error_notice(
            company_id=company_id,
            text=f"Не удалось прочитать статус обработки: {exc}",
        )
        return
    try:
        call_results = results_for_company(
            load_results(results_path), company_id
        )
    except CallResultsError:
        call_results = {}
    try:
        report = build_evening_report(
            status,
            report_date=report_date,
            company_id=company_id,
            total_rows=total_rows,
            call_results=call_results,
            now=now,
        )
        save_evening_report(report_path, report)
    except (AdminTaskReportError, ValueError) as exc:
        _status_error_notice(
            company_id=company_id,
            text=f"Не удалось сохранить вечерний отчёт: {exc}",
        )
        return
    st.session_state[EVENING_REPORT_RESULT_KEY] = {
        "company_id": company_id,
        "report_date": report_date.isoformat(),
        "date_text": report.date_text,
        "processed": report.processed,
        "rows": list(report.summary_rows()),
    }
    _set_notice(
        company_id=company_id,
        action="evening_report",
        text=(
            f"Вечерний отчёт за {report.date_text} сохранён: "
            f"обработано {report.processed}."
        ),
    )


def _render_evening_report_block(
    *,
    result: WhoToInvite,
    company_id: str,
    report_date: date,
    status_path: Path,
    results_path: Path,
    report_path: Path,
    now: datetime,
) -> None:
    """Кнопка «Собрать вечерний отчёт» и сводка последнего собранного."""
    total_rows = _day_rows_total(
        result, company_id=company_id, report_date=report_date
    )
    with st.container(border=True):
        st.markdown("**Вечерний отчёт**")
        st.caption(EVENING_REPORT_NOTE)
        st.button(
            "Собрать вечерний отчёт",
            key=EVENING_REPORT_KEY,
            on_click=_cb_save_evening_report,
            kwargs={
                "status_path": status_path,
                "results_path": results_path,
                "report_path": report_path,
                "company_id": company_id,
                "report_date": report_date,
                "total_rows": total_rows,
                "now": now,
            },
        )
        saved = st.session_state.get(EVENING_REPORT_RESULT_KEY)
        if not isinstance(saved, dict):
            return
        if str(saved.get("company_id") or "") != str(company_id):
            return
        rows = saved.get("rows")
        if not isinstance(rows, list) or not rows:
            return
        st.success(
            f"Отчёт за {saved.get('date_text', '')} сохранён: "
            f"обработано {saved.get('processed', 0)}."
        )
        st.dataframe(rows, use_container_width=True, hide_index=True)


def _render_import_block(
    *,
    company_id: str,
    status_path: Path,
    timezone_name: str,
    now: datetime,
) -> None:
    """Загрузка ответов администратора из XLSX отчёта обратно."""
    with st.container(border=True):
        st.markdown("**Загрузить отметки из отчёта**")
        st.caption(IMPORT_REPORT_NOTE)
        st.file_uploader(
            "Отчёт администратора (XLSX)",
            type=["xlsx"],
            key=IMPORT_UPLOAD_KEY,
        )
        st.button(
            "Загрузить ответы из отчёта",
            key=f"{IMPORT_UPLOAD_KEY}-button",
            on_click=_cb_import_report,
            kwargs={
                "status_path": status_path,
                "company_id": company_id,
                "timezone_name": timezone_name,
                "now": now,
                "upload_key": IMPORT_UPLOAD_KEY,
            },
        )
        saved = st.session_state.get(IMPORT_RESULT_KEY)
        if not isinstance(saved, dict):
            return
        if str(saved.get("section_company_id") or "") != str(company_id):
            return
        st.success(str(saved.get("summary") or "Отметки загружены."))
        file_company = str(saved.get("company_id") or "")
        if file_company and file_company != str(company_id):
            st.info(
                f"Файл относится к филиалу {file_company}: отметки сохранены "
                f"в admin_task_status_{file_company}.json. Открыт филиал "
                f"{company_id} — его статус не изменялся."
            )
        elif file_company:
            st.caption(f"Файл филиала {file_company}.")
        warnings = saved.get("warnings")
        if isinstance(warnings, list):
            for warning in warnings:
                st.caption(f"! {warning}")


def render_who_to_invite(
    *,
    load_check: Any | None = None,
    now: datetime | None = None,
    store: VisitHistoryStore | None = None,
    company_id: str = "",
    timezone_name: str | None = None,
    marks_path: Path | None = None,
    timing_catalog: Any | None = None,
    categories: dict[str, str] | None = None,
    statuses: dict[str, str] | None = None,
    results_path: Path | None = None,
    status_path: Path | None = None,
    report_path: Path | None = None,
    rules_path: Path | None = None,
    rules: DiscountRules | None = None,
    mode: str | None = None,
    conversion_percent: int | None = None,
    report_dirs: Iterable[Path] | None = None,
    contact_log_path: Path | None = None,
) -> None:
    """Показать раздел «Кого позвать».

    Параметры нужны для тестов: экран не делает сетевых запросов и не меняет
    записи. По умолчанию окна берутся из уже загруженной проверки загрузки.
    Правила скидок читаются из настроек `config/discount_rules.json`.
    ``mode`` и ``conversion_percent`` по умолчанию берутся из
    `WHO_TO_INVITE_MODE` (очередь на день) и
    `WHO_TO_INVITE_CONVERSION_PERCENT` (20%). ``report_dirs`` — каталоги с
    прошлыми отчётами, ``contact_log_path`` — база контактов: она основной
    источник паузы, отчёты — резервный.
    """
    st.subheader(SECTION_TITLE)
    st.caption(READ_ONLY_NOTICE)
    stamp = _code_stamp()
    if stamp:
        st.caption(
            f"Код раздела от {stamp}. Если нажатия не меняют страницу — "
            "обновите её (F5): вкладка, открытая до перезапуска сервера, "
            "не переподключается сама."
        )
    # Источник окон проверяется первым: без загруженных смен и записей раздел
    # честно объясняет, откуда их взять, а не требует филиал.
    if timezone_name is None:
        st.info(
            "Откройте раздел «Расписание» и загрузите смены филиала — окна "
            "для подбора берутся из уже полученных смен и записей."
        )
        return
    company_id = str(company_id or "").strip()
    if not company_id:
        st.error(
            "Не указан филиал: локальные отметки без филиала не применяются."
        )
        return
    marks_path = marks_path or MARKS_PATH
    results_path = results_path or call_results_path_near(marks_path)
    status_path = status_path or status_path_near(marks_path, company_id)
    report_path = report_path or default_admin_task_report_path()
    store = store or VisitHistoryStore(STORE_PATH)
    # Запись ручных отметок и чтение правил должны идти в одну базу контактов.
    _set_contact_db_path(contact_log_path)

    try:
        branch_tz = ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        st.error(f"Неизвестный часовой пояс филиала: {timezone_name}.")
        return

    # «Сейчас» приводится к часовому поясу филиала: окна тоже в нём, поэтому
    # сравнение времени не падает на aware/naive datetime.
    if now is None:
        current = datetime.now(branch_tz)
    elif now.tzinfo is None:
        current = now.replace(tzinfo=branch_tz)
    else:
        current = now.astimezone(branch_tz)

    # Подтверждение выводится ДО расчёта подбора: расчёт занимает секунды,
    # а администратор должен увидеть результат нажатия сразу.
    render_notice(
        company_id=company_id,
        marks_path=marks_path,
        results_path=results_path,
        now=current,
        branch_tz=branch_tz,
    )
    st.caption(
        f"Филиал {company_id}, горизонт: {horizon_text(current.date())} "
        "(сегодня, завтра, послезавтра)."
    )

    try:
        if mode is None:
            mode = invite_mode_from_env()
        elif mode not in (MODE_DAY, MODE_WINDOW):
            raise ValueError(f"Неизвестный режим подбора: {mode}.")
        conversion = (
            conversion_percent_from_env()
            if conversion_percent is None
            else conversion_percent
        )
    except ValueError as exc:
        st.error(str(exc))
        return

    # Отметки и результаты читаются только по текущему филиалу: чужие
    # филиалы в очередь этого филиала не попадают. Читаются они ДО подбора:
    # пауза 21 день применяется до формирования очереди и записи в файл.
    legacy_marks: dict[str, str] = {}
    legacy_results: dict[str, Any] = {}
    try:
        all_marks = load_marks(marks_path)
        legacy_marks = load_legacy_marks(marks_path)
    except InviteMarksError as exc:
        st.error(f"Филиал {company_id}: {STAGE_HISTORY} — {exc}")
        return
    try:
        all_results = load_results(results_path)
        legacy_results = load_legacy_results(results_path)
    except CallResultsError as exc:
        st.error(f"Филиал {company_id}: {STAGE_HISTORY} — {exc}")
        return
    marks = marks_for_company(all_marks, company_id)
    results = results_for_company(all_results, company_id)
    try:
        status = load_status_for_company(status_path, company_id)
    except AdminTaskStatusError as exc:
        st.error(f"Филиал {company_id}: {STAGE_HISTORY} — {exc}")
        return
    # Правила «кого позвать» — из единого хранилища контактов
    # (`contact_events` в contact_log.sqlite3): пауза 21 день, «Не беспокоить»,
    # отказ и перезвон. JSON-журналы в правилах не участвуют.
    try:
        pause_days = pause_days_from_env()
    except ValueError as exc:
        st.error(f"Филиал {company_id}: {STAGE_PICK} — {exc}")
        return
    try:
        paused = load_exclusions(
            company_id,
            current,
            contact_log_path=contact_log_path,
            pause_days=pause_days,
        )
    except InviteQueueError as exc:
        st.error(f"Филиал {company_id}: {STAGE_PICK} — {exc}")
        return
    # Запись после даты перезвона снимает долг: фильтр только на чтении.
    history_store = store or VisitHistoryStore(STORE_PATH)
    paused = drop_answered_callbacks(
        paused,
        history_store,
        company_id=company_id,
        today=current.date(),
    )
    if paused.excluded_keys:
        st.caption(
            f"Правила контактов: {len(paused.excluded_keys)} клиентов исключены "
            f"(пауза {pause_days} дн., «Не беспокоить», отказ, будущий перезвон)."
        )
    if paused.callbacks_due:
        st.caption(
            f"Пора перезвонить: {len(paused.callbacks_due)} клиентов — "
            "блок «Перезвонить сегодня» ниже."
        )

    if paused.stayed:
        st.caption(
            f"Связались сегодня: {len(paused.stayed)} карточек держим до конца "
            "дня — можно заполнить доставку и «Напомнить через»."
        )

    try:
        result = _cached_view(
            store,
            company_id,
            branch_tz,
            now=current,
            load_check=load_check,
            timing_catalog=timing_catalog,
            categories=categories,
            statuses=statuses,
            mode=mode,
            conversion_percent=conversion,
            exclusions=paused,
            marks_path=marks_path,
            results_path=results_path,
            status_path=status_path,
            report_dirs=report_dirs or _report_directories(),
            contact_log_path=contact_log_path,
        )
    except VisitHistoryError as exc:
        st.error(f"Филиал {company_id}: {STAGE_HISTORY} — {exc}")
        return
    except ValueError as exc:
        st.error(f"Филиал {company_id}: {STAGE_PICK} — {exc}")
        return
    except Exception as exc:  # noqa: BLE001 - филиал и причина, этап не идёт дальше
        st.error(f"Филиал {company_id}: {STAGE_PICK} — {exc}")
        return

    for notice in result.notices:
        st.caption(notice)
    _render_cache_badge(result)

    # В режиме дня карточка видит и старые отметки по окну той же пары
    # «клиент + мастер + день». Файлы не меняются, блоки локальных отметок
    # ниже получают реальные записи, а не это наложение.
    marks_view, results_view = marks, results
    if result.daily is not None:
        targets = [
            (item.staff_id, item.start, client.client_key, client.category)
            for item in result.windows
            for client in item.personal + item.others
        ]
        marks_view = overlay_day_entries(marks, targets, company_id)
        results_view = overlay_day_entries(results, targets, company_id)
        closing_keys = closed_keys(results_view)
    else:
        closing_keys = refused_keys(results.values())
    render_diagnostics(result)
    render_callbacks_due(
        callbacks_due_rows(paused, now=current, names=_client_names(result))
    )

    local_blocks = _local_blocks_renderer(
        marks=marks,
        marks_path=marks_path,
        results=results,
        results_path=results_path,
        now=current,
        branch_tz=branch_tz,
        company_id=company_id,
        legacy_marks=legacy_marks,
        legacy_results=legacy_results,
    )
    if not result.windows:
        st.info("Свободных окон для подбора сейчас нет.")
        local_blocks()
        render_empty_blocks(result)
        return

    if rules is None:
        try:
            rules = load_rules(rules_path or DEFAULT_RULES_PATH)
        except DiscountPolicyError as exc:
            st.error(str(exc))
            rules = None

    filters = render_filters(result, available_filter_values(result))
    client_limit = st.selectbox(
        "Клиентов в окне",
        CLIENT_LIMIT_OPTIONS,
        index=CLIENT_LIMIT_OPTIONS.index(DEFAULT_CLIENT_LIMIT),
        key=FILTER_LIMIT_KEY,
        help="Сколько клиентов показывать в каждом окне; персональные идут первыми.",
    )
    channel_labels = [label for _, label in CHANNEL_CHOICES]
    channel_label = st.selectbox(
        "Канал связи",
        channel_labels,
        index=0,
        key=FILTER_CHANNEL_KEY,
        help="Канал только для подписи черновика: отправка не выполняется.",
    )
    channel = next(
        code for code, label in CHANNEL_CHOICES if label == channel_label
    )
    filtered = order_windows(filter_windows(result, filters))
    # Отказ снимает пару «окно + клиент» только с текущей очереди показа;
    # прошедшие окна в очередь не возвращаются даже после снятия отказа.
    # В режиме дня так же убирают «Записал» и «Перенёс»: пара закрыта.
    filtered = _drop_refused(
        filtered,
        closing_keys,
        company_id=company_id,
        now=current,
    )
    scoped = replace(result, windows=filtered)
    _render_filter_result(result, filtered, filters)
    cards = window_cards(scoped)
    if not cards:
        st.info("По выбранным фильтрам окон нет.")
        local_blocks()
        render_empty_blocks(result, filters)
        return

    load_percents: dict[tuple[str, date], float | None] = {}
    if load_check is not None:
        for row in getattr(load_check, "rows", ()):
            load_percents[(str(row.staff_id), row.day)] = master_load_percent(
                getattr(row, "load_percent", None),
                getattr(row, "free_minutes", None),
                getattr(row, "available_minutes", None),
            )
    render_window_cards(
        cards,
        marks=marks_view,
        marks_path=marks_path,
        client_limit=int(client_limit),
        results=results_view,
        results_path=results_path,
        status=status,
        status_path=status_path,
        rules=rules,
        load_percents=load_percents,
        channel=channel,
        # «Сегодня» — дата филиала, а не машинная: от неё зависит скидка
        # тёплого клиента (10% только за окно ровно на сегодня).
        today=current.date(),
        branch=load_branch_config(company_id),
        company_id=company_id,
        now=current,
        branch_tz=branch_tz,
        callback_due=paused.callbacks_due,
        stayed={key: item.label for key, item in paused.stayed.items()},
    )
    local_blocks()
    render_empty_blocks(result, filters)
    _render_evening_report_block(
        result=result,
        company_id=company_id,
        report_date=current.date(),
        status_path=status_path,
        results_path=results_path,
        report_path=report_path,
        now=current,
    )
    _render_import_block(
        company_id=company_id,
        status_path=status_path,
        timezone_name=branch_tz.key,
        now=current,
    )
