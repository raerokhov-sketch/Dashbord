"""«Кого позвать»: подбор клиентов под свободные окна мастеров.

Модуль идёт от окон: для каждого реального окна он ищет клиентов из списка
профилей (`dashboard/client_profiles.py`). Сообщения не отправляются, записи в
YCLIENTS не меняются, сетевых запросов нет.

Пул клиентов. Клиент берётся по категории, если у него нет будущей записи
(ни «Ожидание», ни «Подтверждена»), есть история визитов и выполняется одно из:
по категории подошёл срок, он перестал ходить после увольнения мастера, давно
не было визита, либо паузы между визитами удлиняются (риск снижения частоты).

Окна. Берутся только окна, пришедшие из YCLIENTS (смены и записи), только у
работающих мастеров (уволенный и неактивный отбрасываются) и только на
сегодня, завтра и послезавтра: горизонт жёстко зафиксирован тремя днями, окна
на 4–7 день не попадают ни в список, ни в сообщения. Время начала не бывает
прошедшим: сегодня — не раньше 12:00 (если сейчас позже, берётся ближайший
будущий 15-минутный интервал), завтра и послезавтра — не раньше 10:00. Окно
предлагается клиенту, только если его длительность вмещает норматив
будущей записи — сумму длительностей всех услуг записи у этого мастера. Если
длительность хотя бы одной услуги неизвестна, клиент идёт в «требует
уточнения»: время не выдумывается.

Пауза после обработки. Пара «клиент + направление» после отметки
«Обработано» или результата звонка («Записал», «Перенёс», «Отказ»,
«Перезвонить позже») не попадает в очередь 21 календарный день: клиент,
обработанный 2 декабря, не появится до 23 декабря включительно. Пауза
применяется до формирования очереди (`paused_pairs`), поэтому её нет ни в
карточках, ни в файле.

Сопоставление. Сначала персональные клиенты мастера, затем остальные подходящие
клиенты той же категории. Категории не смешиваются: услуги записи берутся из
последнего визита только этой категории. Клиент, персональный у другого
работающего мастера, чужому мастеру не предлагается. Клиент после увольнения
мастера обязательно получает замену среди активных мастеров; если подходящего
окна нет, он попадает в `unplaced_replacements`, а не теряется.

Приоритет: 1 — персональный клиент мастера, 2 — клиент после увольнения мастера,
3 — подошёл срок по категории, 4 — давно не был («потеряшки»), 5 — риск
снижения частоты.

Стадия цикла клиента считается по ожидаемой дате следующего визита (последний
визит плюс медианный интервал) и задаёт порядок показа раньше приоритета:
горячий — дата наступит в ближайшие 7 дней, но ещё не наступила; тёплый — срок
прошёл меньше 60 дней назад; холодный — 60 дней и больше. Без расчётной даты
стадия не выдумывается: «нет данных». Стадия только помечает клиента: скидки и
акции не предлагаются ни на одной стадии.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from time import perf_counter
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence

from dashboard.client_profiles import (
    CHURN_STOPPED,
    MIN_VISITS_FOR_AFFINITY,
    STAFF_ACTIVE,
    STAFF_DISMISSED,
    STAFF_INACTIVE,
    STAFF_UNKNOWN,
    STATUS_PERSONAL,
    UNCATEGORIZED,
    CategoryProfile,
    ClientProfile,
    build_client_profile,
    load_client_profiles_all,
)
from dashboard.records_quality import services_normative
from dashboard.service_timings import ServiceCatalog, normalize_identifier
from dashboard.visit_history import ALL_COMPANIES, VisitHistoryStore
from dashboard.window_label import window_label

if TYPE_CHECKING:
    from dashboard.load_check import LoadCheck


PRIORITY_PERSONAL = 1
PRIORITY_AFTER_DISMISSAL = 2
# «Подошёл срок» идёт раньше «давно не был»: сперва те, у кого подходит дата
# следующего визита, затем «потеряшки».
PRIORITY_DUE = 3
PRIORITY_LONG_ABSENT = 4
PRIORITY_RISK = 5

PRIORITY_TITLES = {
    PRIORITY_PERSONAL: "персональный клиент мастера",
    PRIORITY_AFTER_DISMISSAL: "клиент после увольнения мастера",
    PRIORITY_DUE: "подошёл срок по категории",
    PRIORITY_LONG_ABSENT: "давно не был",
    PRIORITY_RISK: "риск снижения частоты",
}

# Стадия цикла клиента по ожидаемой дате следующего визита: она задаёт порядок
# показа раньше приоритета. Скидки не предлагаются ни на одной стадии.
STAGE_HOT = "горячий"
STAGE_WARM = "тёплый"
STAGE_COLD = "холодный"
# Дата дальше горячего горизонта: срок ещё не подошёл, стадия цикла не началась.
STAGE_AHEAD = "срок ещё не подошёл"
STAGE_UNKNOWN = "нет данных"

STAGE_TITLES = {
    STAGE_HOT: "горячий",
    STAGE_WARM: "тёплый",
    STAGE_COLD: "холодный",
    STAGE_AHEAD: "срок ещё не подошёл",
    STAGE_UNKNOWN: "нет данных",
}

STAGE_ORDER = {
    STAGE_HOT: 0,
    STAGE_WARM: 1,
    STAGE_COLD: 2,
    STAGE_AHEAD: 3,
    STAGE_UNKNOWN: 4,
}

# Горячий: ожидаемая дата наступает в ближайшие 7 дней, но ещё не наступила.
HOT_STAGE_DAYS = 7
# Тёплый: срок прошёл меньше 60 дней назад; дальше — холодный.
WARM_STAGE_MAX_DAYS = 60

# Горизонт окон зафиксирован: сегодня, завтра и послезавтра. Окна на 4–7 день
# не попадают ни в список, ни в сообщения, ни в задачу администратору, ни в
# черновик предложения.
HORIZON_DAYS = 3
DEFAULT_HORIZON_DAYS = HORIZON_DAYS

# Правила времени в сообщениях. Сегодня минимальное начало — 12:00; если
# сейчас позже, берётся ближайший будущий 15-минутный интервал. Завтра и
# послезавтра минимальное начало — 10:00. Прошедшее время не предлагается.
START_GRID_MINUTES = 15
TODAY_EARLIEST_START = time(12, 0)
NEXT_DAY_EARLIEST_START = time(10, 0)

# Срок подходит за столько дней до ожидаемой даты (как в приглашениях).
DUE_LEAD_DAYS = 5
# «Давно не был»: не меньше 90 дней и не меньше двух медианных интервалов.
LONG_ABSENT_MIN_DAYS = 90
LONG_ABSENT_FACTOR = 2.0
# Риск снижения частоты: последняя пауза в 1,5 раза длиннее медианной, а с
# последнего визита уже прошло не меньше половины медианы.
RISK_INTERVAL_FACTOR = 1.5
RISK_MIN_SHARE = 0.5

DROP_TECHNICAL = "технический мастер"
DROP_DISMISSED = "мастер уволен"
DROP_INACTIVE = "мастер неактивен"
DROP_INVALID = "некорректное окно"
DROP_PAST = "окно уже прошло"
DROP_BEYOND_HORIZON = "окно за горизонтом"
DROP_EARLY = "окно раньше разрешённого времени начала"

NOTICE_READ_ONLY = "Только подбор: сообщения не отправляются, записи не меняются."
NOTICE_NO_CATALOG = (
    "Каталог таймингов недоступен: норматив времени не определяется, "
    "клиенты под окна не подбираются."
)
NO_SERVICES_IN_BRANCH = "услуги прошлых визитов в филиале окна неизвестны"
NO_ACTIVE_WINDOW = "нет подходящего окна у активного мастера категории"


@dataclass(frozen=True)
class FreeWindow:
    """Свободное окно мастера из YCLIENTS (местное время филиала)."""

    company_id: str
    staff_id: str
    staff_name: str
    start: datetime
    end: datetime
    source: str = ""

    @property
    def duration_minutes(self) -> float:
        return (self.end - self.start).total_seconds() / 60


@dataclass(frozen=True)
class DroppedWindow:
    window: FreeWindow
    reason: str


@dataclass(frozen=True)
class PoolEntry:
    """Клиент в одной категории, прошедший отбор в пул."""

    client_key: str
    client_name: str
    category: CategoryProfile


@dataclass(frozen=True)
class WindowAlternative:
    """Другое подходящее окно того же клиента.

    Вариант живёт внутри карточки клиента и не смешивается с её основным
    предложением: у варианта своё направление, свои услуги, свой мастер и
    свой приоритет.
    """

    company_id: str
    staff_id: str
    staff_name: str
    start: datetime
    end: datetime
    category: str
    priority: int
    normative_minutes: float
    services: tuple[str, ...]
    personal: bool = False
    reason: str = ""

    @property
    def priority_title(self) -> str:
        return PRIORITY_TITLES[self.priority]

    @property
    def time_text(self) -> str:
        return f"{self.start:%d.%m %H:%M}–{self.end:%H:%M}"

    @property
    def text(self) -> str:
        return (
            f"{self.staff_name} — {self.time_text}, {self.category}, "
            f"{self.normative_minutes:g} мин, приоритет {self.priority}"
        )


@dataclass(frozen=True)
class Invitee:
    client_key: str
    client_name: str
    category: str
    priority: int
    reasons: tuple[str, ...]
    normative_minutes: float
    services: tuple[str, ...]
    personal: bool
    replacement_required: bool = False
    former_master: str = ""
    last_visit: date | None = None
    # Ожидаемая дата следующего визита (по медиане) и её удалённость от дня
    # окна: внутри «подошёл срок» выше тот, чья дата ближе к окну.
    expected_date: date | None = None
    due_gap_days: int | None = None
    # Стадия цикла по ожидаемой дате следующего визита: задаёт порядок показа
    # раньше приоритета. Без расчётной даты — «нет данных».
    stage: str = STAGE_UNKNOWN
    # Скидки и акции пока не предлагаются ни одной стадии: только напоминание.
    discount_allowed: bool = False
    # Число визитов клиента в направлении: нужно правилу скидки после смены
    # мастера. В карточке не показывается.
    visit_count: int = 0
    # Остальные подходящие окна этого же клиента. Основное окно — то, в
    # карточке которого стоит приглашение; здесь только варианты.
    alternatives: tuple[WindowAlternative, ...] = ()
    # Данные очереди дня (`dashboard/daily_invite.py`); в режиме окон пусто.
    daily: Any = None

    @property
    def priority_title(self) -> str:
        return PRIORITY_TITLES[self.priority]

    @property
    def stage_title(self) -> str:
        return STAGE_TITLES[self.stage]

    @property
    def stage_order(self) -> int:
        return STAGE_ORDER[self.stage]

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)

    @property
    def windows_count(self) -> int:
        """Сколько всего окон подходит клиенту (основное плюс варианты)."""
        return 1 + len(self.alternatives)


@dataclass(frozen=True)
class Clarification:
    """Клиент, которому нельзя проверить, вмещается ли окно: нет данных."""

    client_key: str
    client_name: str
    category: str
    reason: str
    # Клиент по этой категории вообще не был в филиале окна: его услуги в
    # филиале неизвестны, поэтому он показывается отдельно как «другой
    # филиал», а не в списке окна.
    other_branch: bool = False
    company_ids: tuple[str, ...] = ()
    last_visit: date | None = None


@dataclass(frozen=True)
class UnplacedClient:
    """Клиент после увольнения мастера, которому не нашлось окна для замены."""

    client_key: str
    client_name: str
    category: str
    former_master: str
    reason: str


@dataclass(frozen=True)
class DismissedReplacement:
    """Уволенный персональный мастер и рекомендуемая замена среди активных."""

    former_staff_id: str
    former_staff_name: str
    replacement_staff_id: str | None = None
    replacement_staff_name: str = ""

    @property
    def former_master_id(self) -> str:
        """Алиас для сортировки (имя не должно путаться с реквизитами)."""
        return self.former_staff_id

    @property
    def has_replacement(self) -> bool:
        return bool(self.replacement_staff_id)

    @property
    def note(self) -> str:
        if self.has_replacement:
            return (
                f"Персональный мастер {self.former_staff_name} уволен. "
                f"Рекомендуемая замена: {self.replacement_staff_name}."
            )
        return (
            f"Персональный мастер {self.former_staff_name} уволен, "
            "замены нет — требуется решение администратора."
        )

    @property
    def needs_admin(self) -> bool:
        return not self.has_replacement


@dataclass(frozen=True)
class WindowSuggestion:
    company_id: str
    staff_id: str
    staff_name: str
    staff_status: str
    start: datetime
    end: datetime
    duration_minutes: float
    personal: tuple[Invitee, ...] = ()
    others: tuple[Invitee, ...] = ()
    needs_clarification: tuple[Clarification, ...] = ()
    # Замены уволенных персональных мастеров по категориям этого окна.
    replacements: tuple[DismissedReplacement, ...] = ()
    # Данные дня мастера: фонд, лимит, интервалы; в режиме окон пусто.
    daily: Any = None

    @property
    def best_priority(self) -> int | None:
        priorities = [item.priority for item in self.personal + self.others]
        return min(priorities) if priorities else None

    @property
    def best_stage(self) -> str | None:
        stages = [item.stage for item in self.personal + self.others]
        if not stages:
            return None
        return min(stages, key=lambda stage: STAGE_ORDER[stage])

    @property
    def has_candidates(self) -> bool:
        return bool(self.personal or self.others)

    @property
    def to_clarify(self) -> tuple[Clarification, ...]:
        """Клиенты, у которых уточняются данные (кроме «другого филиала»)."""
        return tuple(item for item in self.needs_clarification if not item.other_branch)

    @property
    def other_branch_clients(self) -> tuple[Clarification, ...]:
        """Клиенты, не бывавшие в филиале этого окна: в список окна не входят."""
        return tuple(item for item in self.needs_clarification if item.other_branch)

    @property
    def categories(self) -> tuple[str, ...]:
        seen = [
            item.category for item in self.personal + self.others
        ] + [item.category for item in self.to_clarify]
        return tuple(dict.fromkeys(seen))

    @property
    def top(self) -> Invitee | None:
        everyone = self.personal + self.others
        return everyone[0] if everyone else None


@dataclass(frozen=True)
class PoolDiagnostics:
    """Диагностика формирования пула и очереди по филиалу.

    Значения считаются по выбранному филиалу: `branch_clients` — сколько
    уникальных клиентов филиала рассмотрено, `client_category_pairs` — сколько
    пар «клиент × направление» дошло до пула, `excluded_future_booking` —
    сколько клиентов исключено из-за будущей записи «Ожидание»/«Подтверждена»
    в ближайшие 30 дней, `candidates_by_priority` — кандидаты по главной
    причине, `clients_with_windows` — сколько клиентов получили окно,
    `duplicates_before`/`duplicates_after` — повторы клиента в окнах до и
    после исправления (после — всегда 0).
    """

    branch_clients: int = 0
    clients_with_history: int = 0
    client_category_pairs: int = 0
    excluded_future_booking: int = 0
    # Пары «клиент + направление», закрытые паузой 21 день после обработки.
    excluded_pause: int = 0
    candidates_by_priority: tuple[tuple[int, int], ...] = ()
    clients_with_windows: int = 0
    window_matches: int = 0
    duplicates_before: int = 0
    duplicates_after: int = 0
    foreign_branch_clients: int = 0
    # Время расчёта подбора, секунды: показывается вместе с остальной
    # диагностикой, чтобы было видно цену полной загрузки филиала.
    elapsed_seconds: float = 0.0
    # Окна и кандидаты: `windows_skipped_short` — окна, пропущенные
    # предфильтром (короче самой короткой услуги мастера, все длительности
    # которого известны); `no_window_reasons` — почему кандидат остался без окна.
    masters: int = 0
    windows_total: int = 0
    windows_ready: int = 0
    windows_skipped_short: int = 0
    candidates: int = 0
    candidates_with_window: int = 0
    candidates_without_window: int = 0
    no_window_reasons: tuple[tuple[str, int], ...] = ()
    profiles_cached: bool = False
    history_seconds: float = 0.0
    # Кэш подбора в интерфейсе: попадание, причина промаха и время полного
    # пересчёта. `None` — подбор считался напрямую, без кэша интерфейса.
    cache_hit: bool | None = None
    cache_miss_reason: str = ""
    computed_at: datetime | None = None

    def priority_count(self, priority: int) -> int:
        for number, count in self.candidates_by_priority:
            if number == priority:
                return count
        return 0

    @property
    def priority_text(self) -> str:
        """Кандидаты по причинам в порядке приоритета."""
        return "; ".join(
            f"{number} — {PRIORITY_TITLES[number]}: {count}"
            for number, count in self.candidates_by_priority
        ) or "—"

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [
            {
                "Показатель": "Уникальных клиентов филиала",
                "Значение": str(self.branch_clients),
            },
            {
                "Показатель": "Пар «клиент × направление»",
                "Значение": str(self.client_category_pairs),
            },
            {
                "Показатель": "Исключено из-за будущей записи (30 дней)",
                "Значение": str(self.excluded_future_booking),
            },
            {
                "Показатель": "Исключено: пауза 21 день после обработки",
                "Значение": str(self.excluded_pause),
            },
            {
                "Показатель": "Кандидатов по причинам",
                "Значение": self.priority_text,
            },
            {
                "Показатель": "Клиентов с подходящими окнами",
                "Значение": str(self.clients_with_windows),
            },
            {
                "Показатель": "Повторов клиента в окнах до исправления",
                "Значение": str(self.duplicates_before),
            },
            {
                "Показатель": "Повторов клиента в окнах после исправления",
                "Значение": str(self.duplicates_after),
            },
            {
                "Показатель": "Время расчёта, с",
                "Значение": f"{self.elapsed_seconds:.1f}",
            },
            {
                "Показатель": "Мастеров с готовыми окнами",
                "Значение": str(self.masters),
            },
            {
                "Показатель": "Окон всего",
                "Значение": str(self.windows_total),
            },
            {
                "Показатель": "Окон готово к подбору",
                "Значение": str(self.windows_ready),
            },
            {
                "Показатель": "Окон отброшено предфильтром (короче услуги)",
                "Значение": str(self.windows_skipped_short),
            },
            {
                "Показатель": "Кандидатов (клиентов)",
                "Значение": str(self.candidates),
            },
            {
                "Показатель": "Кандидатов с окном",
                "Значение": str(self.candidates_with_window),
            },
            {
                "Показатель": "Кандидатов без окна",
                "Значение": str(self.candidates_without_window),
            },
            {
                "Показатель": "Причины отсутствия окна",
                "Значение": "; ".join(
                    f"{reason}: {count}" for reason, count in self.no_window_reasons
                )
                or "—",
            },
            {
                "Показатель": "Профили клиентов",
                "Значение": (
                    "из кэша" if self.profiles_cached else "загружены из истории"
                )
                + f" ({self.history_seconds:.1f} с)",
            },
            {
                "Показатель": "Подбор взят из кэша",
                "Значение": (
                    "—"
                    if self.cache_hit is None
                    else ("да" if self.cache_hit else "нет")
                ),
            },
            {
                "Показатель": "Причина промаха кэша",
                "Значение": self.cache_miss_reason or "—",
            },
            {
                "Показатель": "Последний полный пересчёт",
                "Значение": (
                    f"{self.computed_at:%d.%m.%Y %H:%M:%S}"
                    if self.computed_at is not None
                    else "—"
                ),
            },
        ]


@dataclass(frozen=True)
class WhoToInvite:
    windows: tuple[WindowSuggestion, ...]
    dropped_windows: tuple[DroppedWindow, ...] = ()
    unplaced_replacements: tuple[UnplacedClient, ...] = ()
    pool_size: int = 0
    notices: tuple[str, ...] = (NOTICE_READ_ONLY,)
    diagnostics: PoolDiagnostics | None = None
    # Только при `keep_internal=True`: пары «клиент × окно» и пул нужны очереди
    # дня, чтобы распределить клиентов по дням и мастерам.
    matches: tuple[tuple[Invitee, FreeWindow], ...] = ()
    pool: tuple[PoolEntry, ...] = ()
    # Итог очереди дня (`DailySummary`); в режиме окон пусто.
    daily: Any = None


@dataclass(frozen=True)
class _Reason:
    priority: int
    text: str


# Названия шагов расчёта для индикатора прогресса.
STEP_HISTORY = "Читаю историю клиентов"
STEP_WINDOWS = "Формирую окна"
STEP_POOL = "Собираю пул"
STEP_MATCH = "Подбираю клиентов"
STEP_FOREIGN = "Проверяю другой филиал"

# Вид кэша норматива набора услуг: филиал, мастер и номер набора услуг.
_NormativeKey = tuple[str, str, int]
# (норматив, неизвестные услуги, мастер выполняет весь набор).
_NormativeResult = tuple[float | None, tuple[str, ...], bool]
# (позиции услуг, названия, причина уточнения, номер набора услуг).
_EntryServices = tuple[dict[str, int] | None, dict[str, str] | None, str | None, int]


# Какая причина считается главной, если у клиента их несколько (меньше —
# главнее). «Давно не был» главнее «подошёл срок»: у потеряшки расчётная дата
# визита давно прошла, но срок «подошёл» у него не сейчас. Без этого «срок»
# заполнялся бы клиентами, не приходившими год. Номера приоритетов задают
# порядок внутри стадии цикла: порядок показа целиком определяют стадия
# (горячий → тёплый → холодный) и приоритет.
_REASON_PRECEDENCE = {
    PRIORITY_AFTER_DISMISSAL: 0,
    PRIORITY_LONG_ABSENT: 1,
    PRIORITY_DUE: 2,
    PRIORITY_RISK: 3,
}


def _former_master(category: CategoryProfile) -> str:
    candidates = [category.history_master, *category.masters]
    for master in candidates:
        if master is not None and master.dismissed:
            return master.staff_name
    return ""


def _reasons(category: CategoryProfile, day: date, lead_days: int) -> list[_Reason]:
    """Причины приглашения клиента в категории на указанный день."""
    reasons: list[_Reason] = []
    last = category.last_visit
    if last is None:
        return reasons
    median = category.median_interval_days
    enough = category.visit_count >= MIN_VISITS_FOR_AFFINITY and median is not None

    if category.churn_status == CHURN_STOPPED:
        former = _former_master(category)
        reasons.append(
            _Reason(
                PRIORITY_AFTER_DISMISSAL,
                "Перестал ходить после увольнения мастера"
                + (f" {former}" if former else "")
                + f": последний визит {last:%d.%m.%Y}",
            )
        )

    days_since = (day - last).days
    threshold = (
        max(LONG_ABSENT_MIN_DAYS, LONG_ABSENT_FACTOR * median)
        if median is not None
        else LONG_ABSENT_MIN_DAYS
    )
    if days_since >= threshold:
        reasons.append(
            _Reason(
                PRIORITY_LONG_ABSENT,
                f"Давно не был: {days_since} дн. с визита {last:%d.%m.%Y}",
            )
        )

    if enough:
        expected = last + timedelta(days=round(median))
        if expected <= day + timedelta(days=lead_days):
            reasons.append(
                _Reason(
                    PRIORITY_DUE,
                    f"Подошёл срок: ожидался {expected:%d.%m.%Y} "
                    f"(медиана {median:g} дн.)",
                )
            )
        elif (
            category.last_interval_days is not None
            and category.last_interval_days >= RISK_INTERVAL_FACTOR * median
            and days_since >= RISK_MIN_SHARE * median
        ):
            reasons.append(
                _Reason(
                    PRIORITY_RISK,
                    f"Риск снижения частоты: последняя пауза "
                    f"{category.last_interval_days} дн. при медиане {median:g} дн.",
                )
            )
    reasons.sort(key=lambda item: _REASON_PRECEDENCE.get(item.priority, 99))
    return reasons


def _occupied(profile: ClientProfile) -> bool:
    """Есть активная запись: клиента приглашать нельзя.

    Жёсткое исключение действует до причин, категорий и карточек и не зависит
    от приоритета, стадии и наличия окон. «Ожидание» тоже занимает клиента:
    подтверждения нет, но время уже занято. Отменённые и состоявшиеся записи в
    профиле активными не считаются, поэтому клиента не блокируют. Профиль и
    история при этом сохраняются — клиент просто не предлагается к приглашению.
    """
    return (
        profile.has_future_booking
        or profile.has_confirmed_booking
        or profile.has_pending_booking
    )


def _in_branch(category: CategoryProfile, branch: str | None) -> bool:
    """Направление подтверждено состоявшимся визитом в этом филиале."""
    if branch is None:
        return True
    return branch in category.company_ids


def build_pool(
    profiles: Iterable[ClientProfile],
    *,
    now: datetime,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    lead_days: int = DUE_LEAD_DAYS,
    branch: str | None = None,
    excluded_clients: Iterable[str] = (),
    callback_due: Mapping[str, date] | None = None,
    stay_today: Mapping[str, str] | None = None,
) -> list[PoolEntry]:
    """Пул подходящих клиентов по категориям на весь горизонт окон.

    ``branch`` ограничивает кандидатов филиалом: направление попадает в пул,
    только если по нему есть состоявшийся визит именно в этом филиале.
    ``excluded_clients`` — клиенты, закрытые правилами контактов (пауза 21
    день, «Не беспокоить», отказ, будущий перезвон): исключение действует на
    всего клиента, категория и мастер не спасают.
    ``callback_due`` — клиенты, которым пора перезвонить: они попадают в пул,
    даже если срок по медиане не подошёл, и идут первыми в карточке.
    ``stay_today`` — связались сегодня вручную: карточка живёт до конца дня и
    показывается последней с пометкой.
    """
    return _build_pool(
        profiles,
        now=now,
        horizon_days=horizon_days,
        lead_days=lead_days,
        branch=branch,
        excluded_clients=excluded_clients,
        callback_due=callback_due,
        stay_today=stay_today,
    )[0]


def _client_excluded(excluded: set[str], client_key: str) -> bool:
    """Клиент исключён правилами контактов: в очередь не попадает."""
    return bool(excluded) and str(client_key) in excluded


def _build_pool(
    profiles: Iterable[ClientProfile],
    *,
    now: datetime,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    lead_days: int = DUE_LEAD_DAYS,
    branch: str | None = None,
    excluded_clients: Iterable[str] = (),
    callback_due: Mapping[str, date] | None = None,
    stay_today: Mapping[str, str] | None = None,
) -> tuple[list[PoolEntry], "PoolDiagnostics"]:
    """Пул и его диагностика: считаются за один проход по клиентам.

    Правила контактов применяются здесь — до очереди, карточек и файла.
    """
    _check_horizon(horizon_days)
    excluded = {str(client) for client in excluded_clients}
    callbacks = {str(key): value for key, value in (callback_due or {}).items()}
    stays = {str(key): str(value) for key, value in (stay_today or {}).items()}
    last_day = now.date() + timedelta(days=horizon_days - 1)
    pool: list[PoolEntry] = []
    clients = 0
    clients_with_history = 0
    excluded_future = 0
    excluded_pause = 0
    seen_clients: set[str] = set()
    for profile in profiles:
        if branch is None or any(
            _in_branch(category, branch) for category in profile.categories
        ):
            if profile.client_key not in seen_clients:
                seen_clients.add(profile.client_key)
                clients += 1
            if _occupied(profile):
                excluded_future += 1
        if _occupied(profile) or profile.visit_count < 1:
            continue
        if branch is not None and not any(
            _in_branch(category, branch) for category in profile.categories
        ):
            continue
        clients_with_history += 1
        for category in profile.categories:
            # «Другое» — не направление: мастера под него не подобрать.
            if (
                category.category == UNCATEGORIZED
                or category.visit_count < 1
                or category.last_visit is None
                or not _in_branch(category, branch)
            ):
                continue
            reasons = _reasons(category, last_day, lead_days)
            wants_callback = profile.client_key in callbacks
            wants_stay = profile.client_key in stays
            if not reasons and not wants_callback and not wants_stay:
                continue
            if _client_excluded(excluded, profile.client_key):
                excluded_pause += 1
                continue
            pool.append(
                PoolEntry(profile.client_key, profile.client_name, category)
            )
    counters: dict[int, int] = {}
    for entry in pool:
        priority = _main_priority(entry.category, last_day, lead_days)
        counters[priority] = counters.get(priority, 0) + 1
    diagnostics = PoolDiagnostics(
        branch_clients=clients,
        clients_with_history=clients_with_history,
        client_category_pairs=len(pool),
        excluded_future_booking=excluded_future,
        candidates_by_priority=tuple(sorted(counters.items())),
        excluded_pause=excluded_pause,
    )
    return pool, diagnostics


def _main_priority(
    category: CategoryProfile,
    day: date,
    lead_days: int,
) -> int:
    """Главная причина приглашения пары «клиент × направление»."""
    reasons = _reasons(category, day, lead_days)
    return reasons[0].priority if reasons else PRIORITY_RISK


def _client_stage(expected: date | None, day: date) -> str:
    """Стадия цикла клиента по ожидаемой дате следующего визита.

    «Горячий» — дата наступит в ближайшие 7 дней, но ещё не наступила;
    «тёплый» — срок уже прошёл, но меньше 60 дней назад; «холодный» — 60 дней
    и больше. Без расчётной даты стадия не выдумывается: «нет данных».
    """
    if expected is None:
        return STAGE_UNKNOWN
    ahead = (expected - day).days
    if 0 < ahead <= HOT_STAGE_DAYS:
        return STAGE_HOT
    if ahead <= 0:
        return STAGE_WARM if -ahead < WARM_STAGE_MAX_DAYS else STAGE_COLD
    return STAGE_AHEAD


def _check_horizon(horizon_days: int) -> None:
    """Горизонт зафиксирован: сегодня, завтра и послезавтра."""
    if horizon_days != HORIZON_DAYS:
        raise ValueError(
            "Горизонт окон зафиксирован: сегодня, завтра и послезавтра "
            f"({HORIZON_DAYS} дня)."
        )


def round_up_to_start_grid(moment: datetime) -> datetime:
    """Округлить момент вверх до ближайшего 15-минутного интервала."""
    moment = moment.replace(second=0, microsecond=0)
    shift = (
        START_GRID_MINUTES - moment.minute % START_GRID_MINUTES
    ) % START_GRID_MINUTES
    return moment + timedelta(minutes=shift)


def message_start_threshold(now: datetime, day: date) -> datetime:
    """Самое раннее начало записи для дня окна.

    Сегодня — не раньше 12:00; если сейчас уже позже, — ближайший будущий
    15-минутный интервал (прошедшее время не предлагается). Завтра и
    послезавтра — не раньше 10:00. Для прошедшего дня порог — «сейчас»:
    такие окна всё равно отбрасываются как прошедшие.
    """
    today = now.date()
    if day < today:
        return round_up_to_start_grid(now)
    if day > today:
        return datetime.combine(day, NEXT_DAY_EARLIEST_START, tzinfo=now.tzinfo)
    noon = datetime.combine(day, TODAY_EARLIEST_START, tzinfo=now.tzinfo)
    return max(noon, round_up_to_start_grid(now))


def _shortest_service_minutes(
    catalog: ServiceCatalog,
) -> dict[tuple[str, str], float]:
    """Самая короткая услуга мастера по «филиал + мастер».

    Мастер попадает в результат, только если длительность известна у всех его
    услуг: иначе норматив набора может оказаться неизвестным, и клиент должен
    остаться в «требует уточнения», а не отсекаться предфильтром.
    """
    shortest: dict[tuple[str, str], float] = {}
    unknown: set[tuple[str, str]] = set()
    for (company, staff, _service), timing in catalog.timings.items():
        key = (company, staff)
        minutes = timing.duration_minutes
        if minutes is None or minutes <= 0:
            unknown.add(key)
            continue
        if key not in shortest or minutes < shortest[key]:
            shortest[key] = minutes
    return {key: value for key, value in shortest.items() if key not in unknown}


def _align(value: datetime, now: datetime) -> datetime:
    """Привести время окна к часовому поясу «сейчас».

    Окна приходят из смен и записей без пояса (местное время филиала), а
    «сейчас» может быть и без пояса, и с поясом. Совместимые значения не
    теряются: naive-значение получает пояс «сейчас», aware-значение при
    naive-«сейчас» остаётся как есть, сравниваемые моменты не подменяются.
    """
    if now.tzinfo is None:
        return value
    if value.tzinfo is None:
        return value.replace(tzinfo=now.tzinfo)
    return value


def _prepare_windows(
    windows: Iterable[FreeWindow],
    *,
    now: datetime,
    horizon_days: int,
    statuses: Mapping[str, str],
    excluded: set[str],
) -> tuple[list[FreeWindow], list[DroppedWindow]]:
    # Окна, которые уже начались, подтягиваются к «сейчас». Без округления
    # это время содержит микросекунды и меняется на каждом прогоне, поэтому
    # ключ отметки «окно + клиент» не совпадал с только что сохранённым.
    now = now.replace(second=0, microsecond=0)
    # Часовой пояс «сейчас» — общий для всех окон. Если «сейчас» без пояса, а
    # окна с поясом (или наоборот), берём пояс у первого окна: сравнение
    # должно идти между одинаковыми типами, а не падать.
    windows = list(windows)
    reference_tz = now.tzinfo or next(
        (
            window.start.tzinfo
            for window in windows
            if window.start.tzinfo is not None
        ),
        None,
    )
    reference_now = now if reference_tz is None else now.replace(tzinfo=reference_tz)
    end_day = reference_now.date() + timedelta(days=horizon_days)
    horizon_end = datetime.combine(end_day, time.min, tzinfo=reference_tz)
    ready: list[FreeWindow] = []
    dropped: list[DroppedWindow] = []
    for window in windows:
        staff_id = normalize_identifier(window.staff_id) or ""
        status = statuses.get(staff_id, STAFF_UNKNOWN)
        reason = None
        if staff_id in excluded:
            reason = DROP_TECHNICAL
        elif status == STAFF_DISMISSED:
            reason = DROP_DISMISSED
        elif status == STAFF_INACTIVE:
            reason = DROP_INACTIVE
        if reason is None:
            start = _align(window.start, reference_now)
            end = _align(window.end, reference_now)
            if end <= start:
                reason = DROP_INVALID
            elif end <= reference_now:
                reason = DROP_PAST
            else:
                # Начало не бывает прошедшим и не бывает раньше разрешённого
                # времени дня: сегодня — 12:00 (или ближайший будущий
                # 15-минутный интервал), завтра и послезавтра — 10:00.
                threshold = message_start_threshold(
                    reference_now, start.date()
                )
                start = max(start, threshold, reference_now)
                end = min(end, horizon_end)
                if end <= start:
                    if start >= horizon_end:
                        reason = DROP_BEYOND_HORIZON
                    elif end <= reference_now:
                        reason = DROP_PAST
                    else:
                        reason = DROP_EARLY
        if reason is not None:
            dropped.append(DroppedWindow(window, reason))
            continue
        ready.append(replace(window, staff_id=staff_id, start=start, end=end))
    return ready, dropped


def _entry_services(
    entry: PoolEntry,
    company_id: str,
    cache: dict[tuple[str, str, str], "_EntryServices"],
    signatures: dict[tuple[str, frozenset[tuple[str, int]]], int],
) -> "_EntryServices":
    """Услуги пары «клиент × направление» в филиале окна: один расчёт на пару.

    Дополнительно возвращается номер набора услуг: по нему норматив считается
    и кэшируется один раз на мастера, а не на каждого клиента с тем же
    набором. Хеш множества позиций здесь вычисляется один раз.
    """
    key = (entry.client_key, entry.category.category, company_id)
    cached = cache.get(key)
    if cached is not None:
        return cached
    services = entry.category.services_in_company(company_id)
    if not services:
        result: _EntryServices = (None, None, NO_SERVICES_IN_BRANCH, -1)
    else:
        positions: dict[str, int] = {}
        names: dict[str, str] = {}
        error: str | None = None
        for item in services:
            if item.service_id is None or item.amount is None:
                error = f"у услуги «{item.name}» нет ID или количества"
                break
            positions[item.service_id] = item.amount
            names[item.service_id] = item.name
        if error:
            result = (None, None, error, -1)
        else:
            signature = frozenset(positions.items())
            sig_id = signatures.get((company_id, signature))
            if sig_id is None:
                sig_id = len(signatures)
                signatures[(company_id, signature)] = sig_id
            result = (positions, names, None, sig_id)
    cache[key] = result
    return result


def _window_fit(
    window: FreeWindow,
    positions: Mapping[str, int],
    names: Mapping[str, str],
    catalog: ServiceCatalog,
    normative_cache: dict["_NormativeKey", "_NormativeResult"] | None,
    signature_id: int,
) -> "_NormativeResult":
    """Вмещается ли набор услуг в окно этого мастера.

    Результат кэшируется по «филиал + мастер + набор услуг»: у сотен клиентов
    набор одинаковый, поэтому норматив считается один раз на мастера.
    """
    signature = (window.company_id, window.staff_id, signature_id)
    cached = normative_cache.get(signature) if normative_cache is not None else None
    if cached is not None:
        return cached
    if any(
        catalog.timing_for(window.company_id, window.staff_id, service_id) is None
        for service_id in positions
    ):
        # Мастер не выполняет услугу: окно ему не подходит, это не «неизвестно».
        result: _NormativeResult = (None, (), False)
    else:
        normative = services_normative(
            window.company_id, window.staff_id, positions, catalog
        )
        result = (
            normative.minutes,
            tuple(names[item] for item in normative.missing),
            True,
        )
    if normative_cache is not None:
        normative_cache[signature] = result
    return result


def _match(
    entry: PoolEntry,
    window: FreeWindow,
    master_status: str,
    catalog: ServiceCatalog,
    lead_days: int,
    normative_cache: dict["_NormativeKey", "_NormativeResult"] | None = None,
    reasons_cache: dict[tuple[str, str, date], list["_Reason"]] | None = None,
    services_cache: dict | None = None,
    signatures: dict | None = None,
    window_day: date | None = None,
    signature_id: int | None = None,
) -> tuple[Invitee | None, Clarification | None]:
    """Подходит ли пара «клиент × направление» к окну мастера.

    ``reasons_cache`` считает причины один раз на пару «клиент, день окна»,
    ``services_cache`` — набор услуг клиента в филиале, а
    ``normative_cache`` — норматив этого набора у конкретного мастера.
    """
    category = entry.category
    day = window_day if window_day is not None else window.start.date()
    cache_key = (entry.client_key, category.category, day)
    if reasons_cache is not None and cache_key in reasons_cache:
        reasons = reasons_cache[cache_key]
    else:
        reasons = _reasons(category, day, lead_days)
        if reasons_cache is not None:
            reasons_cache[cache_key] = reasons
    if not reasons:
        return None, None

    services_cache = services_cache if services_cache is not None else {}
    signatures = signatures if signatures is not None else {}
    positions, names, services_error, resolved_id = _entry_services(
        entry, window.company_id, services_cache, signatures
    )
    if services_error is not None:
        return None, _clarify(entry, window, services_error)
    if not positions or not names:
        return None, _clarify(entry, window, NO_SERVICES_IN_BRANCH)
    fit = _window_fit(
        window,
        positions,
        names,
        catalog,
        normative_cache,
        resolved_id,
    )
    return _match_entry(
        entry,
        window,
        master_status,
        reasons,
        positions,
        names,
        fit,
    )


def _clarify(
    entry: PoolEntry,
    window: FreeWindow,
    reason: str,
) -> Clarification:
    category = entry.category
    foreign = bool(category.company_ids) and (
        window.company_id not in category.company_ids
    )
    return Clarification(
        entry.client_key,
        entry.client_name,
        category.category,
        reason,
        other_branch=foreign,
        company_ids=category.company_ids,
        last_visit=category.last_visit,
    )


def _match_entry(
    entry: PoolEntry,
    window: FreeWindow,
    master_status: str,
    reasons: Sequence["_Reason"],
    positions: Mapping[str, int],
    names: Mapping[str, str],
    fit: _NormativeResult,
) -> tuple[Invitee | None, Clarification | None]:
    """Проверка клиента при уже известном наборе услуг и нормативе."""
    category = entry.category
    bound = category.affinity_status == STATUS_PERSONAL
    personal = bound and category.main_master_id == window.staff_id
    if bound and category.main_master_id not in (None, window.staff_id):
        # Привязан к другому работающему мастеру: его не подменяем.
        return None, None
    replacement = category.churn_status == CHURN_STOPPED
    if replacement and not personal and master_status != STAFF_ACTIVE:
        # Замена уволенного — только среди активных мастеров.
        return None, None

    minutes, missing, supported = fit
    if not supported:
        return None, None
    if minutes is None:
        return None, _clarify(
            entry, window, f"неизвестна длительность услуг: {', '.join(missing)}"
        )
    if minutes > window.duration_minutes:
        return None, None

    texts = [item.text for item in reasons]
    priority = reasons[0].priority
    expected_date = (
        category.last_visit + timedelta(days=round(category.median_interval_days))
        if category.last_visit is not None
        and category.median_interval_days is not None
        else None
    )
    if personal:
        priority = PRIORITY_PERSONAL
        texts.insert(
            0,
            f"Персональный клиент мастера {window.staff_name} "
            f"({category.share:.0%} последних визитов)",
        )
    former = _former_master(category)
    return (
        Invitee(
            client_key=entry.client_key,
            client_name=entry.client_name,
            category=category.category,
            priority=priority,
            reasons=tuple(texts),
            normative_minutes=minutes,
            services=tuple(names[item] for item in positions),
            personal=personal,
            replacement_required=replacement and bool(former),
            former_master=former if replacement else "",
            last_visit=category.last_visit,
            expected_date=expected_date,
            due_gap_days=(
                abs((window.start.date() - expected_date).days)
                if expected_date is not None
                else None
            ),
            stage=_client_stage(expected_date, window.start.date()),
            visit_count=category.visit_count,
        ),
        None,
    )


def _secondary_order(item: Invitee) -> int:
    """Порядок внутри одного приоритета.

    «Подошёл срок» — по близости ожидаемой даты к окну: сперва те, у кого срок
    подходит сейчас. Остальные — по дате последнего визита, давнее выше (как
    в списке клиентов).
    """
    if item.priority == PRIORITY_DUE and item.due_gap_days is not None:
        return item.due_gap_days
    return (item.last_visit or date.min).toordinal()


def _invitee_key(item: Invitee) -> tuple[int, int, int, str, str]:
    return (
        item.stage_order,
        item.priority,
        _secondary_order(item),
        item.client_key,
        item.category,
    )


def _window_replacements(
    window: FreeWindow,
    index: Mapping[tuple[str, str], DismissedReplacement],
) -> tuple[DismissedReplacement, ...]:
    """Замены уволенных, где рекомендация — именно мастер этого окна."""
    found = [
        replacement
        for (company, _category), replacement in index.items()
        if company == window.company_id
        and replacement.replacement_staff_id == window.staff_id
    ]
    return tuple(
        sorted(
            found,
            key=lambda item: (item.former_staff_name.casefold(), item.former_master_id),
        )
    )


def _replacement_index(
    pool: Sequence[PoolEntry],
    statuses: Mapping[str, str],
) -> dict[tuple[str, str], DismissedReplacement]:
    """Уволенный персональный мастер по категории и его замена среди активных.

    Замена — самый частый активный мастер, который вёл клиента в этой
    категории и не был уволен. Если активного мастера нет, замена пустая и
    интерфейс должен показать «требуется решение администратора».
    Одинаковые наборы мастеров встречаются у сотен клиентов: результат
    считается один раз на набор, иначе пересчёт замен занимает секунды.
    """
    index: dict[tuple[str, str], DismissedReplacement] = {}
    computed: dict[tuple, DismissedReplacement] = {}
    for entry in pool:
        category = entry.category
        former = _former_master(category)
        if not former:
            continue
        company = next(
            (item.company_id for item in category.last_services), ""
        )
        masters_key = tuple(
            (master.staff_id, master.staff_name, master.visit_count, master.status)
            for master in category.masters
        )
        cache_key = (company, category.category, masters_key)
        entry_value = computed.get(cache_key)
        if entry_value is None:
            former_master = next(
                (item for item in category.masters if item.dismissed), None
            )
            active = [
                master
                for master in category.masters
                if statuses.get(master.staff_id or "", STAFF_UNKNOWN) == STAFF_ACTIVE
                and not master.dismissed
            ]
            active.sort(key=lambda item: (-item.visit_count, item.staff_id or ""))
            replacement = active[0] if active else None
            entry_value = DismissedReplacement(
                former_staff_id=former_master.staff_id if former_master else "",
                former_staff_name=former,
                replacement_staff_id=(
                    replacement.staff_id if replacement is not None else None
                ),
                replacement_staff_name=(
                    replacement.staff_name if replacement is not None else ""
                ),
            )
            computed[cache_key] = entry_value
        # Одна категория может встречаться у многих клиентов: сохраняем запись
        # один раз на «филиал + категория», но без потери замены.
        key = (company, category.category)
        known = index.get(key)
        if known is None or (
            not known.has_replacement and entry_value.has_replacement
        ):
            index[key] = entry_value
    return index


def _candidate_order(item: Invitee, start: datetime, staff_name: str,
                    staff_id: str, company_id: str) -> tuple:
    """Детерминированный порядок кандидатов: приоритет, затем ближайшее окно.

    Стадия клиента здесь не участвует: основное окно карточки выбирается по
    действующим приоритетам, стадия задаёт только порядок показа.
    """
    return (
        item.priority,
        _secondary_order(item),
        start,
        staff_name.casefold(),
        staff_id,
        company_id,
        item.category,
        item.client_key,
    )


def _alternative(item: Invitee, window: FreeWindow) -> WindowAlternative:
    return WindowAlternative(
        company_id=window.company_id,
        staff_id=window.staff_id,
        staff_name=window.staff_name,
        start=window.start,
        end=window.end,
        category=item.category,
        priority=item.priority,
        normative_minutes=item.normative_minutes,
        services=item.services,
        personal=item.personal,
        reason=item.reason,
    )


def _assign_one_card_per_client(
    matches: Sequence[tuple[Invitee, FreeWindow]],
) -> dict[str, tuple[Invitee, FreeWindow]]:
    """Один клиент — одна карточка: основное окно и все прочие как варианты.

    Основное окно выбирается детерминированно: сперва действующий приоритет,
    затем ближайшее время, затем мастер и направление. Остальные подходящие
    окна сохраняются вариантами, поэтому ни одно предложение не теряется, но
    и не повторяется отдельной карточкой. Это предложения, не бронирование:
    занятость окна вторым клиентом не проверяется.
    """
    ordered = sorted(
        matches,
        key=lambda pair: _candidate_order(
            pair[0],
            pair[1].start,
            pair[1].staff_name,
            pair[1].staff_id,
            pair[1].company_id,
        ),
    )
    cards: dict[str, tuple[Invitee, FreeWindow]] = {}
    alternatives: dict[str, list[WindowAlternative]] = {}
    for item, window in ordered:
        if item.client_key not in cards:
            cards[item.client_key] = (item, window)
            alternatives[item.client_key] = []
            continue
        alternative = _alternative(item, window)
        if alternative.start == cards[item.client_key][1].start and (
            alternative.staff_id == cards[item.client_key][1].staff_id
            and alternative.category == item.category
        ):
            continue
        alternatives[item.client_key].append(alternative)
    return {
        key: (
            replace(item, alternatives=tuple(alternatives[key])),
            window,
        )
        for key, (item, window) in cards.items()
    }


def _foreign_entries(
    profiles: Iterable[ClientProfile],
    *,
    now: datetime,
    horizon_days: int,
    lead_days: int,
    branch: str,
    excluded_clients: Iterable[str] = (),
    stay_today: Mapping[str, str] | None = None,
) -> list[PoolEntry]:
    """Кандидаты по направлениям, которых нет в выбранном филиале.

    Такие пары не могут заполнить окно этого филиала (услуги в нём
    неизвестны), но клиент не теряется: он попадает в блок «Другой филиал»
    с пометкой, филиалами клиента и датой последнего визита. Правила
    контактов действуют и здесь, по клиенту целиком.
    """
    excluded = {str(client) for client in excluded_clients}
    stays = {str(key): str(value) for key, value in (stay_today or {}).items()}
    last_day = now.date() + timedelta(days=horizon_days - 1)
    entries: list[PoolEntry] = []
    for profile in profiles:
        if _occupied(profile) or profile.visit_count < 1:
            continue
        for category in profile.categories:
            if (
                category.category == UNCATEGORIZED
                or category.visit_count < 1
                or category.last_visit is None
                or not category.company_ids
                or branch in category.company_ids
            ):
                continue
            if not _reasons(category, last_day, lead_days) and (
                profile.client_key not in stays
            ):
                continue
            if _client_excluded(excluded, profile.client_key):
                continue
            entries.append(
                PoolEntry(profile.client_key, profile.client_name, category)
            )
    return entries


def _foreign_window_clarifications(
    entries: Sequence[PoolEntry],
    ready: Sequence[FreeWindow],
    status_by_staff: Mapping[str, str],
    lead_days: int,
    reasons_cache: dict[tuple[str, str, date], list["_Reason"]],
) -> tuple[
    dict[tuple[str, str], Clarification],
    dict[tuple[str, str, datetime], tuple[Clarification, ...]],
]:
    """Клиенты другого филиала, подходящие по причинам к окнам.

    Возвращает справочник «клиент × направление» и его разбивку по окнам.
    Причины считаются один раз на пару «клиент, направление, день», а
    результат окна — один раз на «день + мастер»: у мастера в дне обычно
    несколько окон, и без этого один и тот же перебор повторялся бы для
    каждого. Персональная привязка и замена уволенного мастера проверяются
    так же, как для своих клиентов.
    """
    known: dict[tuple[str, str], Clarification] = {}
    by_window: dict[tuple[str, str, datetime], tuple[Clarification, ...]] = {}
    days: dict[date, list[PoolEntry]] = {}
    for window in ready:
        days.setdefault(window.start.date(), []).append(window)
    per_master: dict[tuple[date, str], tuple[Clarification, ...]] = {}
    for day, day_windows in days.items():
        with_reasons: list[tuple[PoolEntry, Clarification]] = []
        for entry in entries:
            category = entry.category
            cache_key = (entry.client_key, category.category, day)
            reasons = reasons_cache.get(cache_key)
            if reasons is None:
                reasons = _reasons(category, day, lead_days)
                reasons_cache[cache_key] = reasons
            if not reasons:
                continue
            item = known.get((entry.client_key, category.category))
            if item is None:
                item = Clarification(
                    entry.client_key,
                    entry.client_name,
                    category.category,
                    NO_SERVICES_IN_BRANCH,
                    other_branch=True,
                    company_ids=category.company_ids,
                    last_visit=category.last_visit,
                )
                known[(entry.client_key, category.category)] = item
            with_reasons.append((entry, item))
        for window in day_windows:
            key = (day, window.staff_id)
            if key in per_master:
                by_window[(window.staff_id, window.company_id, window.start)] = (
                    per_master[key]
                )
                continue
            master_status = status_by_staff.get(window.staff_id, STAFF_UNKNOWN)
            found = tuple(
                item
                for entry, item in with_reasons
                if _foreign_fits_master(entry.category, window.staff_id, master_status)
            )
            per_master[key] = found
            by_window[(window.staff_id, window.company_id, window.start)] = found
    return known, by_window


def _foreign_fits_master(
    category: CategoryProfile,
    staff_id: str,
    master_status: str,
) -> bool:
    """Может ли чужой клиент быть предложен этому мастеру по правилам привязки."""
    bound = category.affinity_status == STATUS_PERSONAL
    if bound:
        return category.main_master_id == staff_id
    if category.churn_status == CHURN_STOPPED:
        return master_status == STAFF_ACTIVE
    return True


def _pool_index(
    pool: Sequence[PoolEntry],
    ready: Sequence[FreeWindow],
    services_cache: dict,
    signatures: dict,
    signatures_by_id: dict[int, tuple[dict[str, int], dict[str, str]]],
) -> tuple[
    dict[tuple[str, int], list[PoolEntry]],
    list[PoolEntry],
]:
    """Индекс пула по филиалу и набору услуг: клиенты с теми же услугами рядом.

    У сотен клиентов набор услуг одинаковый, поэтому норматив и проверка
    «мастер выполняет услугу» считаются один раз на набор, а не на пару
    «клиент × окно». Пары, у которых набор услуг восстановить нельзя,
    возвращаются отдельно: для них причина уточнения зависит от клиента.
    """
    index: dict[tuple[str, int], list[PoolEntry]] = {}
    unresolved: list[PoolEntry] = []
    companies = {window.company_id for window in ready}
    for entry in pool:
        category = entry.category
        company = next(
            (item for item in category.company_ids if item in companies),
            None,
        )
        if company is None:
            unresolved.append(entry)
            continue
        positions, names, error, signature_id = _entry_services(
            entry, company, services_cache, signatures
        )
        if error is not None or signature_id < 0 or not positions or not names:
            unresolved.append(entry)
            continue
        signatures_by_id.setdefault(signature_id, (positions, names))
        index.setdefault((company, signature_id), []).append(entry)
    return index, unresolved


def _duplicate_counts(
    suggestions: Sequence[WindowSuggestion],
) -> int:
    """Сколько раз клиент повторно показан в очереди окон."""
    seen: set[str] = set()
    duplicates = 0
    for suggestion in suggestions:
        for client in suggestion.personal + suggestion.others:
            if client.client_key in seen:
                duplicates += 1
            else:
                seen.add(client.client_key)
    return duplicates


def build_who_to_invite(
    profiles: Sequence[ClientProfile],
    windows: Iterable[FreeWindow],
    timing_catalog: ServiceCatalog | None,
    *,
    now: datetime,
    statuses: Mapping[str, str] | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    lead_days: int = DUE_LEAD_DAYS,
    excluded_staff_ids: Iterable[str] = (),
    notices: Iterable[str] = (),
    branch: str | None = None,
    foreign_profiles: Sequence[ClientProfile] | None = None,
    normative_state: tuple[dict, dict] | None = None,
    progress: Callable[[str], None] | None = None,
    keep_internal: bool = False,
    excluded_clients: Iterable[str] = (),
    callback_due: Mapping[str, date] | None = None,
    stay_today: Mapping[str, str] | None = None,
) -> WhoToInvite:
    """Подобрать клиентов под реальные свободные окна. Сетевых запросов нет.

    ``branch`` ограничивает кандидатов выбранным филиалом: в подбор попадают
    только клиенты с состоявшимися визитами нужного направления в этом
    филиале. Пул строится целиком, поэтому результат не зависит от порядка
    загрузки клиентов; лимиты показа применяются позже, в интерфейсе.
    ``excluded_clients`` — клиенты, закрытые правилами контактов: пауза 21
    день после контакта, «Не беспокоить» и отказ. Правило действует на
    клиента целиком, поэтому категория и мастер не важны. ``callback_due`` —
    клиенты, которым пора перезвонить: они попадают в карточку даже без
    срока по медиане и идут первыми.

    По каждому клиенту в очереди остаётся одна карточка: основное окно по
    действующим приоритетам, остальные подходящие окна — её варианты.

    ``normative_state`` — пара ``(кэш нормативов, номера наборов услуг)``,
    общая для расчётов с одним каталогом таймингов: норматив по ключу
    «филиал + мастер + набор услуг» не пересчитывается между расчётами.
    ``progress`` получает название текущего шага.
    """
    started = perf_counter()
    _check_horizon(horizon_days)
    step = progress or (lambda _text: None)
    status_map = dict(statuses or {})
    excluded = {str(item) for item in excluded_staff_ids}
    windows = list(windows)
    step(STEP_WINDOWS)
    ready, dropped = _prepare_windows(
        windows,
        now=now,
        horizon_days=horizon_days,
        statuses=status_map,
        excluded=excluded,
    )
    step(STEP_POOL)
    pool, diagnostics = _build_pool(
        profiles,
        now=now,
        horizon_days=horizon_days,
        lead_days=lead_days,
        branch=branch,
        excluded_clients=excluded_clients,
        callback_due=callback_due,
        stay_today=stay_today,
    )
    callbacks = {str(key): value for key, value in (callback_due or {}).items()}
    stays = {str(key): str(value) for key, value in (stay_today or {}).items()}
    replacements = _replacement_index(pool, status_map)
    all_notices = [NOTICE_READ_ONLY, *notices]
    suggestions: list[WindowSuggestion] = []
    placed: set[tuple[str, str]] = set()
    unclear: dict[tuple[str, str], str] = {}
    # Варианты нужны до отрисовки окон, поэтому сопоставление идёт в два шага:
    # сначала все совпадения «клиент × окно», затем одна карточка на клиента.
    matches: list[tuple[Invitee, FreeWindow]] = []
    clarifications: dict[tuple[str, str], Clarification] = {}
    per_window_clarifications: dict[tuple[str, str, datetime], dict] = {}
    if normative_state is None:
        normative_state = ({}, {})
    normative_cache: dict[_NormativeKey, _NormativeResult] = normative_state[0]
    reasons_cache: dict[tuple[str, str, date], list[_Reason]] = {}
    services_cache: dict = {}
    signatures: dict = normative_state[1]
    reached: set[str] = set()
    skipped_short = 0

    if timing_catalog is not None:
        step(STEP_MATCH)
        shortest = _shortest_service_minutes(timing_catalog)
        signatures_by_id: dict[int, tuple[dict[str, int], dict[str, str]]] = {}
        pool_index, unresolved = _pool_index(
            pool, ready, services_cache, signatures, signatures_by_id
        )
        for window in ready:
            master_status = status_map.get(window.staff_id, STAFF_UNKNOWN)
            window_key = (window.staff_id, window.company_id, window.start)
            window_day = window.start.date()
            found: dict[tuple[str, str], Clarification] = {}
            # Окно короче самой короткой услуги мастера не вместит ни один
            # набор. Предфильтр работает, только если известны длительности
            # всех услуг мастера: иначе клиенты «требует уточнения» пропали
            # бы. Допуск 0.05 мин — из-за округления норматива до 0,1.
            shortest_minutes = shortest.get((window.company_id, window.staff_id))
            too_short = (
                shortest_minutes is not None
                and window.duration_minutes < shortest_minutes - 0.05
            )
            if too_short:
                skipped_short += 1
            # Сначала узнаём, какие наборы услуг вообще вмещаются в окно этого
            # мастера: у сотен клиентов набор одинаковый, и без этого
            # сопоставление повторяло бы один и тот же расчёт норматива.
            fits: dict[int, _NormativeResult] = {
                signature_id: _window_fit(
                    window,
                    positions,
                    names,
                    timing_catalog,
                    normative_cache,
                    signature_id,
                )
                for (company, signature_id), _entries in pool_index.items()
                if company == window.company_id and not too_short
                for positions, names in (signatures_by_id[signature_id],)
            }
            for (company, signature_id), entries in (
                () if too_short else pool_index.items()
            ):
                if company != window.company_id:
                    continue
                fit = fits[signature_id]
                if not fit[2]:
                    # Мастер не выполняет услугу: пара не подходит и не
                    # требует уточнения.
                    continue
                positions, names = signatures_by_id[signature_id]
                for entry in entries:
                    reasons = reasons_cache.get(
                        (entry.client_key, entry.category.category, window_day)
                    )
                    if reasons is None:
                        reasons = _reasons(
                            entry.category, window_day, lead_days
                        )
                        reasons_cache[
                            (entry.client_key, entry.category.category, window_day)
                        ] = reasons
                    if not reasons:
                        continue
                    invitee, unknown = _match_entry(
                        entry,
                        window,
                        master_status,
                        reasons,
                        positions,
                        names,
                        fit,
                    )
                    if invitee is not None:
                        matches.append((invitee, window))
                        reached.add(entry.client_key)
                    elif unknown is not None:
                        found[(unknown.client_key, unknown.category)] = unknown
            for entry in unresolved:
                invitee, unknown = _match(
                    entry,
                    window,
                    master_status,
                    timing_catalog,
                    lead_days,
                    normative_cache,
                    reasons_cache,
                    services_cache,
                    signatures,
                    window_day,
                )
                if invitee is not None:
                    matches.append((invitee, window))
                    reached.add(entry.client_key)
                elif unknown is not None:
                    found[(unknown.client_key, unknown.category)] = unknown
            per_window_clarifications[window_key] = found
            clarifications.update(found)

    cards = _assign_one_card_per_client(matches)
    shown_by_window: dict[tuple[str, str, datetime], set[str]] = {}
    for client_key, (invitee, card_window) in cards.items():
        placed.add((client_key, invitee.category))
        shown_by_window.setdefault(
            (card_window.staff_id, card_window.company_id, card_window.start),
            set(),
        ).add(client_key)
    unclear.update({key: item.reason for key, item in clarifications.items()})

    foreign: dict[tuple[str, str], Clarification] = {}
    foreign_by_window: dict[tuple[str, str, datetime], tuple[Clarification, ...]] = {}
    if branch is not None:
        step(STEP_FOREIGN)
        foreign_source = (
            foreign_profiles
            if foreign_profiles is not None
            else [
                profile
                for profile in profiles
                if not any(
                    branch in category.company_ids
                    for category in profile.categories
                )
            ]
        )
        foreign_entries = _foreign_entries(
            foreign_source,
            now=now,
            horizon_days=horizon_days,
            lead_days=lead_days,
            branch=branch,
            excluded_clients=excluded_clients,
            stay_today=stay_today,
        )
        foreign, foreign_by_window = _foreign_window_clarifications(
            foreign_entries,
            ready,
            status_map,
            lead_days,
            reasons_cache,
        )
        foreign = {
            key: item
            for key, item in foreign.items()
            if key not in clarifications
        }
        if foreign:
            diagnostics = replace(
                diagnostics,
                foreign_branch_clients=len({key[0] for key in foreign}),
            )

    by_window: dict[tuple[str, str, datetime], list[Invitee]] = {}
    for client_key, (invitee, card_window) in cards.items():
        by_window.setdefault(
            (card_window.staff_id, card_window.company_id, card_window.start), []
        ).append(invitee)

    for window in ready:
        master_status = status_map.get(window.staff_id, STAFF_UNKNOWN)
        window_key = (window.staff_id, window.company_id, window.start)
        chosen = sorted(
            by_window.get(window_key, []),
            # Порядок: перезвон → обычные → «связались сегодня» (внизу списка).
            key=lambda item: (
                0
                if item.client_key in callbacks
                else (2 if item.client_key in stays else 1),
                _invitee_key(item),
            ),
        )
        shown = shown_by_window.get(window_key, set())
        suggestions.append(
            WindowSuggestion(
                company_id=window.company_id,
                staff_id=window.staff_id,
                staff_name=window.staff_name,
                staff_status=master_status,
                start=window.start,
                end=window.end,
                duration_minutes=window.duration_minutes,
                personal=tuple(item for item in chosen if item.personal),
                others=tuple(item for item in chosen if not item.personal),
                needs_clarification=tuple(
                    item
                    for _key, item in sorted(
                        per_window_clarifications.get(window_key, {}).items()
                    )
                    if item.client_key not in shown
                )
                + tuple(
                    item
                    for item in foreign_by_window.get(window_key, ())
                    if item.client_key not in shown
                ),
                replacements=_window_replacements(window, replacements),
            )
        )
    if timing_catalog is None:
        all_notices.append(NOTICE_NO_CATALOG)

    suggestions.sort(key=_window_order_key)
    unplaced = [
        UnplacedClient(
            client_key=entry.client_key,
            client_name=entry.client_name,
            category=entry.category.category,
            former_master=_former_master(entry.category),
            reason=unclear.get(
                (entry.client_key, entry.category.category), NO_ACTIVE_WINDOW
            ),
        )
        for entry in pool
        if entry.category.churn_status == CHURN_STOPPED
        and (entry.client_key, entry.category.category) not in placed
    ]
    candidate_keys = {entry.client_key for entry in pool}
    no_window: dict[str, int] = {}
    reason_by_client: dict[str, str] = {}
    for (client_key, _category), text in unclear.items():
        reason_by_client.setdefault(client_key, text)
    for client_key in sorted(candidate_keys - cards.keys()):
        if timing_catalog is None:
            reason = "нет каталога таймингов"
        elif not ready:
            reason = "нет готовых окон"
        elif client_key in reason_by_client:
            reason = reason_by_client[client_key]
            if reason.startswith("у услуги"):
                reason = "у услуги нет ID или количества"
            reason = reason.split(":")[0]
        else:
            reason = NO_ACTIVE_WINDOW
        no_window[reason] = no_window.get(reason, 0) + 1
    diagnostics = replace(
        diagnostics,
        clients_with_windows=len(cards),
        window_matches=len(matches),
        duplicates_before=_duplicates_before(matches),
        duplicates_after=_duplicate_counts(suggestions),
        elapsed_seconds=perf_counter() - started,
        masters=len({(item.company_id, item.staff_id) for item in ready}),
        windows_total=len(windows),
        windows_ready=len(ready),
        windows_skipped_short=skipped_short,
        candidates=len(candidate_keys),
        candidates_with_window=len(candidate_keys & cards.keys()),
        candidates_without_window=len(candidate_keys - cards.keys()),
        no_window_reasons=tuple(
            sorted(no_window.items(), key=lambda item: (-item[1], item[0]))
        ),
    )
    return WhoToInvite(
        windows=tuple(suggestions),
        dropped_windows=tuple(dropped),
        unplaced_replacements=tuple(unplaced),
        pool_size=len(pool),
        notices=tuple(all_notices),
        diagnostics=diagnostics,
        matches=tuple(matches) if keep_internal else (),
        pool=tuple(pool) if keep_internal else (),
    )


def _duplicates_before(matches: Sequence[tuple[Invitee, FreeWindow]]) -> int:
    """Сколько карточек-дубликатов было бы без объединения по `client_key`."""
    clients = {item.client_key for item, _ in matches}
    return max(len(matches) - len(clients), 0)


def windows_from_load_check(load_check: "LoadCheck") -> list[FreeWindow]:
    """Свободные окна из проверки загрузки: смены и записи YCLIENTS.

    Берутся только достоверные строки; если занятость неизвестна, окна нет —
    они не достраиваются. Точки `/book_times` в интервалы не превращаются.
    """
    windows: list[FreeWindow] = []
    for row in load_check.rows:
        if not row.reliable or row.free_intervals is None:
            continue
        midnight = datetime.combine(row.day, time.min)
        for interval in row.free_intervals:
            if interval.duration_minutes <= 0:
                continue
            windows.append(
                FreeWindow(
                    company_id=load_check.company_id,
                    staff_id=row.staff_id,
                    staff_name=row.staff_name,
                    start=midnight + timedelta(minutes=interval.start_minutes),
                    end=midnight + timedelta(minutes=interval.end_minutes),
                    source="смены и записи YCLIENTS",
                )
            )
    return windows


def load_pool_profiles(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    *,
    now: datetime,
    catalog: Mapping[str, str] | None = None,
    statuses: Mapping[str, str] | None = None,
    branch: str | int | None = ALL_COMPANIES,
    max_clients: int | None = None,
    page_size: int = 100,
    chunk_size: int = 500,
) -> list[ClientProfile]:
    """Профили клиентов филиала пакетами из готовой SQLite-истории.

    Потолка числа клиентов по умолчанию нет: ограничение «первые N» делало
    результат зависимым от порядка загрузки, и клиент с подошедшим сроком мог
    не попасть в подбор. Порядок клиентов задаёт SQL (`client_key`), визиты
    читаются пакетами ключей, поэтому ни один подходящий клиент не теряется.
    ``max_clients`` остаётся только для явного ограничения в тестах и
    отладочных прогонах.
    """
    if max_clients is not None and max_clients <= 0:
        return []
    profiles = load_client_profiles_all(
        store,
        start_date,
        end_date,
        branch=branch,
        visits_branch=branch,
        catalog=catalog,
        statuses=statuses,
        today=now,
        chunk_size=chunk_size,
    )
    if max_clients is not None:
        return profiles[:max_clients]
    return profiles


def load_foreign_branch_profiles(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    *,
    branch: str,
    now: datetime,
    catalog: Mapping[str, str] | None = None,
    statuses: Mapping[str, str] | None = None,
) -> list[ClientProfile]:
    """Профили клиентов, у которых нет визитов в этом филиале.

    Нужны только для блока «Другой филиал»: такие клиенты не могут заполнить
    окно выбранного филиала. Профили строятся из облегчённой выборки, без
    подъёма всех клиентов сети.
    """
    grouped = store.client_key_visits_outside_branch(branch, start_date, end_date)
    profiles: list[ClientProfile] = []
    for client_key, visits in grouped.items():
        profiles.append(
            build_client_profile(
                visits,
                client_key,
                client_name=visits[0].client_name if visits else "",
                catalog=catalog,
                statuses=statuses,
                today=now,
            )
        )
    return profiles


def _priority_label(priority: int | None) -> str:
    if priority is None:
        return "—"
    return f"{priority} — {PRIORITY_TITLES[priority]}"


def _invitee_text(item: Invitee) -> str:
    name = item.client_name or "имя не указано"
    return (
        f"{item.client_key} {name} — {item.category}, "
        f"{item.normative_minutes:g} мин"
    )


def _time_text(
    start: datetime,
    end: datetime,
    *,
    daily: bool = False,
) -> str:
    if daily:
        # Очередь дня: время не назначается, показывается только дата.
        return window_label(start)
    return f"{start:%d.%m.%Y %H:%M}–{end:%H:%M}"


def suggestion_rows(result: WhoToInvite) -> list[dict[str, Any]]:
    """Строки по окнам: мастер, время, длительность, клиенты, причина, приоритет."""
    rows: list[dict[str, Any]] = []
    for item in result.windows:
        top = item.top
        rows.append(
            {
                "Мастер": item.staff_name,
                "Дата и время": _time_text(
                    item.start, item.end, daily=item.daily is not None
                ),
                "Длительность, мин": round(item.duration_minutes),
                "Персональные клиенты": "; ".join(
                    _invitee_text(client) for client in item.personal
                )
                or "—",
                "Другие подходящие клиенты": "; ".join(
                    _invitee_text(client) for client in item.others
                )
                or "—",
                "Требует уточнения": "; ".join(
                    f"{client.client_key} ({client.reason})"
                    for client in item.to_clarify
                )
                or "—",
                "Причина приглашения": top.reason if top else "—",
                "Приоритет": _priority_label(item.best_priority),
            }
        )
    return rows


def invitee_rows(result: WhoToInvite) -> list[dict[str, Any]]:
    """Плоская таблица «окно — клиент» в порядке приоритета."""
    rows: list[dict[str, Any]] = []
    for item in result.windows:
        for client in item.personal + item.others:
            rows.append(
                {
                    "Мастер": item.staff_name,
                    "Дата и время": _time_text(
                        item.start, item.end, daily=item.daily is not None
                    ),
                    "Длительность окна, мин": round(item.duration_minutes),
                    "Клиент": client.client_name or "имя не указано",
                    "Телефон (ключ)": client.client_key,
                    "Категория": client.category,
                    "Норматив, мин": client.normative_minutes,
                    "Услуги": ", ".join(client.services),
                    "Персональный": "да" if client.personal else "нет",
                    "Замена уволенного": (
                        f"да (был {client.former_master})"
                        if client.replacement_required
                        else "нет"
                    ),
                    "Причина приглашения": client.reason,
                    "Приоритет": _priority_label(client.priority),
                }
            )
    return rows


FILTER_ALL = "Все"


@dataclass(frozen=True)
class InviteFilters:
    """Фильтры экрана «Кого позвать». `None`/пустая строка — без ограничения."""

    day: date | None = None
    staff_id: str | None = None
    category: str | None = None
    priority: int | None = None
    replacement: str | None = None  # "да" / "нет" для блока замены
    stage: str | None = None  # «горячий», «тёплый», «холодный», ...


def _window_has_priority(item: WindowSuggestion, priority: int) -> bool:
    return any(
        client.priority == priority
        for client in item.personal + item.others
    )


def _window_has_replacement(item: WindowSuggestion, wanted: str) -> bool:
    if wanted == "да":
        return bool(item.replacements)
    if wanted == "нет":
        return not item.replacements
    return True


def filter_windows(
    result: WhoToInvite,
    filters: InviteFilters,
) -> tuple[WindowSuggestion, ...]:
    """Отфильтровать окна; порядок сохраняется (пустые окна — в конце).

    Скрываются только целиком неподходящие окна. Если фильтр по приоритету или
    категории снял приглашённых, но окно остаётся полезным, из окна убираются
    неподходящие клиенты, а клиенты в «требует уточнения» фильтруются по
    категории. У уточнений нет стадии, поэтому при выбранной стадии они
    скрываются, а не сравниваются с фильтром.
    """

    def prepare(item: WindowSuggestion) -> WindowSuggestion | None:
        # Окна другого дня и другого мастера скрываются: фильтр по дате и
        # мастеру выбирает сами окна.
        if filters.day is not None and item.start.date() != filters.day:
            return None
        if filters.staff_id and item.staff_id != filters.staff_id:
            return None
        personal = item.personal
        others = item.others
        unresolved = item.needs_clarification
        if filters.category:
            personal = tuple(
                client for client in personal if client.category == filters.category
            )
            others = tuple(
                client for client in others if client.category == filters.category
            )
            unresolved = tuple(
                client for client in unresolved if client.category == filters.category
            )
        if filters.priority is not None:
            personal = tuple(
                client for client in personal if client.priority == filters.priority
            )
            others = tuple(
                client for client in others if client.priority == filters.priority
            )
        if filters.stage:
            # Стадия есть только у приглашения (Invitee), у уточнения
            # (Clarification) её нет: при выбранной стадии уточнения скрываются,
            # а не сравниваются с фильтром.
            personal = tuple(
                client for client in personal if client.stage == filters.stage
            )
            others = tuple(
                client for client in others if client.stage == filters.stage
            )
            unresolved = ()
        if not _window_has_replacement(item, filters.replacement or ""):
            return None
        narrowed = (
            filters.category is not None
            or filters.priority is not None
            or filters.replacement is not None
            or bool(filters.stage)
        )
        # Уточнения не держат окно: с фильтром показываются окна, где есть
        # приглашённые клиенты по выбранным условиям. Сами уточнения остаются
        # в отдельном блоке «Требует уточнения».
        visible_rows = bool(personal or others)
        if narrowed and not visible_rows and not filters.staff_id:
            # Категория, приоритет, стадия и замена выбирают окна, где такие
            # клиенты есть. Без этих фильтров пустое окно остаётся — в конце.
            return None
        return replace(
            item,
            personal=personal,
            others=others,
            needs_clarification=unresolved,
        )

    prepared = [prepare(item) for item in result.windows]
    kept = [item for item in prepared if item is not None]
    return order_windows(kept)


def order_windows(
    windows: Iterable[WindowSuggestion],
) -> tuple[WindowSuggestion, ...]:
    """Порядок окон: стадия, приоритет и время, пустые окна — в конце."""
    return tuple(sorted(windows, key=_window_order_key))


def _window_order_key(item: WindowSuggestion) -> tuple:
    """Стадия цикла раньше приоритета: сперва горячие, затем тёплые и холодные."""
    stage = item.best_stage
    return (
        stage is None,
        STAGE_ORDER[stage] if stage is not None else 0,
        item.best_priority or 0,
        item.start,
        item.staff_name.casefold(),
    )


def available_filter_values(
    result: WhoToInvite,
) -> dict[str, Any]:
    """Значения для выпадающих списков фильтров."""
    days = sorted({item.start.date() for item in result.windows})
    staff = sorted(
        {(item.staff_id, item.staff_name) for item in result.windows},
        key=lambda pair: pair[1].casefold(),
    )
    categories = sorted(
        {
            category
            for item in result.windows
            for category in item.categories
        }
    )
    priorities = sorted(
        {
            client.priority
            for item in result.windows
            for client in item.personal + item.others
        }
    )
    stages = sorted(
        {
            client.stage
            for item in result.windows
            for client in item.personal + item.others
        },
        key=lambda stage: (STAGE_ORDER.get(stage, len(STAGE_ORDER)), stage),
    )
    return {
        "days": days,
        "staff": staff,
        "categories": categories,
        "priorities": priorities,
        "stages": stages,
    }


def window_cards(result: WhoToInvite) -> list[dict[str, Any]]:
    """Карточки окон для интерфейса: без плейсхолдеров вместо данных.

    У каждого окна — мастер, дата и время, длительность, категории, список
    клиентов (персональные первыми) с причиной и приоритетом, комментарий по
    замене уволенного мастера.
    """
    cards: list[dict[str, Any]] = []
    for item in result.windows:
        clients = [
            {
                    "client_key": client.client_key,
                    "client_name": client.client_name,
                    "category": client.category,
                    "priority": client.priority,
                    "priority_title": client.priority_title,
                    "stage": client.stage,
                    "stage_title": client.stage_title,
                    "discount_allowed": client.discount_allowed,
                    "reason": client.reason,
                    "normative_minutes": client.normative_minutes,
                    "services": client.services,
                    "personal": client.personal,
                    "replacement_required": client.replacement_required,
                    "former_master": client.former_master,
                    "visit_count": client.visit_count,
                    "daily": client.daily,
                    "alternatives": [
                        {
                            "staff_id": alternative.staff_id,
                            "staff_name": alternative.staff_name,
                            "start": alternative.start,
                            "end": alternative.end,
                            "time_text": alternative.time_text,
                            "category": alternative.category,
                            "priority": alternative.priority,
                            "priority_title": alternative.priority_title,
                            "normative_minutes": alternative.normative_minutes,
                            "services": alternative.services,
                            "personal": alternative.personal,
                            "text": alternative.text,
                        }
                        for alternative in client.alternatives
                    ],
            }
            for client in item.personal + item.others
        ]
        cards.append(
            {
                    "staff_id": item.staff_id,
                    "staff_name": item.staff_name,
                    "staff_status": item.staff_status,
                    "start": item.start,
                    "end": item.end,
                    "duration_minutes": item.duration_minutes,
                    "categories": item.categories,
                    "best_priority": item.best_priority,
                    "has_candidates": item.has_candidates,
                    "clients": clients,
                    "daily": item.daily,
                    "personal_count": len(item.personal),
                    "needs_clarification": [
                        {
                            "client_key": client.client_key,
                            "client_name": client.client_name,
                            "category": client.category,
                            "reason": client.reason,
                        }
                            for client in item.to_clarify
                    ],
                        "other_branch_count": len(item.other_branch_clients),
                    "replacements": [
                        {
                            "former_master": replacement.former_staff_name,
                            "replacement_master": replacement.replacement_staff_name,
                            "has_replacement": replacement.has_replacement,
                            "needs_admin": replacement.needs_admin,
                            "note": replacement.note,
                        }
                        for replacement in item.replacements
                    ],
            }
        )
    return cards


def clarification_rows(result: WhoToInvite) -> list[dict[str, Any]]:
    """Клиенты «требует уточнения» по окнам, без «другого филиала».

    Строка строится на пару «окно + клиент»: мастер и время окна — часть
    сведений, и одна и та же пара в разных окнах несёт разные данные.
    Объём таблицы ограничивает отображение (`_render_section`), а не эти данные.
    """
    rows: list[dict[str, Any]] = []
    for item in result.windows:
        for client in item.to_clarify:
            rows.append(
                {
                    "Мастер": item.staff_name,
                    "Дата и время": _time_text(
                        item.start, item.end, daily=item.daily is not None
                    ),
                    "Клиент": client.client_name or "имя не указано",
                    "Телефон (ключ)": client.client_key,
                    "Категория": client.category,
                    "Причина": client.reason,
                }
            )
    return rows


def other_branch_rows(result: WhoToInvite) -> list[dict[str, Any]]:
    """Клиенты, не бывавшие в филиале окна: отдельная таблица «другой филиал».

    Один клиент по категории показывается один раз, а не по числу окон: иначе
    таблица раздувается в десятки тысяч строк.
    """
    seen: dict[tuple[str, str], Clarification] = {}
    for item in result.windows:
        # Один проход по needs_clarification вместо свойства на каждое окно:
        # свойство каждый раз фильтрует весь список и удваивало работу.
        for client in item.needs_clarification:
            if not client.other_branch:
                continue
            seen.setdefault((client.client_key, client.category), client)
    return [
        {
            "Клиент": client.client_name or "имя не указано",
            "Телефон (ключ)": client.client_key,
            "Категория": client.category,
            "Филиалы клиента": ", ".join(client.company_ids) or "—",
            "Последний визит": (
                f"{client.last_visit:%d.%m.%Y}" if client.last_visit else "—"
            ),
            "Пометка": "другой филиал",
        }
        for client in sorted(
            seen.values(), key=lambda value: (value.category, value.client_key)
        )
    ]


def unplaced_rows(result: WhoToInvite) -> list[dict[str, Any]]:
    """Клиенты после увольнения мастера, которым не нашлось окна."""
    return [
        {
            "Клиент": item.client_name or "имя не указано",
            "Телефон (ключ)": item.client_key,
            "Категория": item.category,
            "Бывший мастер": item.former_master,
            "Комментарий": (
                    "Замена не найдена — требуется решение администратора. "
                    f"{item.reason}"
            ),
        }
        for item in result.unplaced_replacements
    ]
