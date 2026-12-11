"""Профили клиентов по категориям услуг из готовой SQLite-истории.

Модуль только читает существующую историю визитов (`visit_history_records`)
через `VisitHistoryStore` и не выполняет сетевых запросов: данные заново не
загружаются, задачи и сообщения не создаются.

Для каждого `client_key` и каждой категории услуг считаются:

- число состоявшихся визитов;
- последний визит;
- средний и медианный интервал между визитами (дни);
- основной мастер и его доля визитов;
- статус привязанности: «персональный мастер» (≥ 70% визитов),
  «мастер не важен», «мало данных»;
- есть ли будущая запись.

Категории — укрупнённые («Ногтевой сервис», «Парикмахерский зал»,
«Косметология», «Другое»), см. `dashboard.service_categories`. Детальная
группировка прайса не меняется: она только сворачивается.

Правила:

- категории услуг не смешиваются: визит относится к категории, если в нём
  есть услуга этой категории; один визит может попасть в несколько категорий,
  но внутри категории считается один раз;
- будущие записи не считаются визитами (визит — только ``attendance = 1``);
- мастера не исключаются из истории и периодичности, даже если он уволен;
- статус мастера помечается как активный / неактивный / уволенный / неизвестный,
  а уволенный мастер не предлагается в будущих рекомендациях.

Приглашения, пересадки клиентов и сообщения здесь не реализуются.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

from dashboard.records_check import ATTENDANCE_TITLES
from dashboard import service_categories
from dashboard.visit_history import (
    ALL_COMPANIES,
    CANCELLED_ATTENDANCE,
    ClientGroup,
    ClientVisit,
    VisitHistoryStore,
    normalize_client_key,
)
from dashboard.services_catalog import StaffRecord


# Статусы привязанности клиента к мастеру внутри категории.
STATUS_PERSONAL = "персональный мастер"
STATUS_ANY_MASTER = "мастер не важен"
STATUS_LOW_DATA = "мало данных"
STATUS_NO_MASTER_DATA = "нет данных"

AFFINITY_TITLES = (
    STATUS_PERSONAL,
    STATUS_ANY_MASTER,
    STATUS_LOW_DATA,
    STATUS_NO_MASTER_DATA,
)

# Статусы после увольнения мастера внутри категории.
CHURN_STOPPED = "перестал ходить"
CHURN_SWITCHED = "перешёл к другому мастеру"
CHURN_NO_DATA = STATUS_NO_MASTER_DATA

CHURN_TITLES = (CHURN_STOPPED, CHURN_SWITCHED, CHURN_NO_DATA)

# Статусы мастера.
STAFF_ACTIVE = "активный"
STAFF_INACTIVE = "неактивный"
STAFF_DISMISSED = "уволенный"
STAFF_UNKNOWN = "неизвестный"

STAFF_STATUS_TITLES = (STAFF_ACTIVE, STAFF_INACTIVE, STAFF_DISMISSED, STAFF_UNKNOWN)

# Подсказка, когда статус мастера нельзя определить из текущих данных.
STAFF_STATUS_HINT = "нужен статус сотрудника в источнике данных"

# Порог «персонального мастера» и минимум визитов для вывода о привязанности.
PERSONAL_MASTER_SHARE = 0.7
MIN_VISITS_FOR_AFFINITY = 3

# Будущие записи. Подтверждение делается за 12 часов до визита, поэтому
# «Ожидание» (0) не считается подтверждённой записью; «Подтверждена» — код 2
# по существующим `ATTENDANCE_TITLES`.
BOOKING_CONFIRMED = "confirmed"
BOOKING_PENDING = "pending"
FUTURE_ATTENDANCE_CONFIRMED = 2
FUTURE_ATTENDANCE_PENDING = 0
# Время до визита, за которое запись считается подтверждённой.
CONFIRMATION_LEAD_HOURS = 12
# Категорию будущей записи определить не удалось.
BOOKING_NO_CATEGORY = "категория не определена"

# Окно последних визитов категории, по которому определяется актуальный
# персональный мастер: правила ниже опираются на недавние визиты, а не на всю
# историю. Берутся последние RECENT_VISITS_WINDOW визитов, но не меньше
# RECENT_VISITS_MIN: двух визитов для вывода о привязанности мало.
RECENT_VISITS_WINDOW = 5
RECENT_VISITS_MIN = 3

# Горизонт будущих записей: 30 календарных дней вперёд от текущей даты.
# Записи дальше не учитываются, прошедшие будущими не считаются.
FUTURE_BOOKING_HORIZON_DAYS = 30

# Категория по названию услуги: используется, если услуги нет в выгрузке.
# Ключи — укрупнённые категории из `dashboard.service_categories`.
CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = dict(
    service_categories.CATEGORY_KEYWORDS
)

CATEGORY_KEYS = service_categories.COARSE_GROUPS

# Категория для услуг, которые не удалось распознать.
UNCATEGORIZED = service_categories.GROUP_OTHER


@dataclass(frozen=True)
class FutureBooking:
    """Будущая запись: подтверждённая или ожидающая.

    ``attendance`` — код YCLIENTS: 2 «Подтверждена», 0 «Ожидание». Ожидание не
    считается подтверждённой записью и не является визитом, но остаётся в
    отчёте, потому что клиент уже занят в это время.
    """

    kind: str
    starts_at: datetime
    service_name: str
    category: str
    staff_name: str = ""
    record_id: str = ""
    attendance: int | None = None

    @property
    def confirmed(self) -> bool:
        return self.kind == BOOKING_CONFIRMED

    @property
    def pending(self) -> bool:
        return self.kind == BOOKING_PENDING

    @property
    def date_text(self) -> str:
        return self.starts_at.strftime("%d.%m.%Y")

    @property
    def label(self) -> str:
        """«Подтверждена» или «Ожидание»."""
        if self.confirmed:
            return ATTENDANCE_TITLES[FUTURE_ATTENDANCE_CONFIRMED]
        return ATTENDANCE_TITLES[FUTURE_ATTENDANCE_PENDING]

    @property
    def service_text(self) -> str:
        return self.service_name or BOOKING_NO_CATEGORY

    @property
    def text(self) -> str:
        """«Подтверждена: 12.11.2026, услуга»."""
        return f"{self.label}: {self.date_text}, {self.service_text}"


@dataclass(frozen=True)
class MasterShare:
    """Доля одного мастера внутри категории."""

    staff_id: str | None
    staff_name: str
    visit_count: int
    share: float
    status: str = STAFF_UNKNOWN

    @property
    def dismissed(self) -> bool:
        return self.status == STAFF_DISMISSED

    @property
    def available(self) -> bool:
        """Мастер работает сейчас: активный или с неизвестным статусом.

        Уволенный и неактивный мастер не работает. Неизвестный статус не
        делает мастера уволенным: отсутствие в выгрузке не доказывает
        увольнение, но и не подтверждает работу.
        """
        return self.status not in (STAFF_DISMISSED, STAFF_INACTIVE)

    @property
    def recommended(self) -> bool:
        """Мастера можно предлагать в будущих рекомендациях.

        Уволенный и неактивный мастер не предлагаются: он не работает.
        Неизвестный мастер не исключается — отсутствие в выгрузке не делает
        его уволенным.
        """
        return self.available

    @property
    def needs_status(self) -> bool:
        """Нужен статус сотрудника в источнике данных."""
        return self.status == STAFF_UNKNOWN


@dataclass(frozen=True)
class PlannedService:
    """Услуга последнего визита категории: что клиент, вероятно, запишет снова.

    ``amount`` — количество из журнала; ``None``, если оно недостоверно.
    ``service_id`` может отсутствовать: тогда длительность определить нельзя.
    """

    service_id: str | None
    name: str
    amount: int | None = None
    # Филиал визита: тайминги мастера заданы по филиалу, поэтому услуга
    # подбирается только под окна того же филиала.
    company_id: str = ""


@dataclass(frozen=True)
class CategoryProfile:
    """Профиль клиента по одной категории услуг."""

    category: str
    visit_count: int
    last_visit: date | None
    average_interval_days: float | None
    median_interval_days: float | None
    main_master: MasterShare | None
    masters: tuple[MasterShare, ...]
    affinity_status: str
    has_future_booking: bool
    # Мастер по всей истории: нужен, чтобы видеть прежнюю привязанность,
    # когда актуальный мастер сменился.
    history_master: MasterShare | None = None
    # Доли мастеров в окне последних визитов категории.
    recent_masters: tuple[MasterShare, ...] = ()
    recent_visit_count: int = 0
    # Что произошло после увольнения мастера в этой категории.
    churn_status: str = CHURN_NO_DATA
    # Будущие записи категории: подтверждённые и ожидающие отдельно.
    confirmed_bookings: tuple[FutureBooking, ...] = ()
    pending_bookings: tuple[FutureBooking, ...] = ()
    # Последний интервал между визитами категории (дни): нужен, чтобы заметить
    # удлинение пауз до того, как клиент пропадёт совсем.
    last_interval_days: int | None = None
    # Услуги последнего визита, относящиеся только к этой категории.
    last_services: tuple[PlannedService, ...] = ()
    # То же по филиалам: окно подбирается в одном филиале, и норматив не должен
    # смешивать услуги разных филиалов.
    last_services_by_company: tuple[tuple[str, tuple[PlannedService, ...]], ...] = ()
    # Филиалы, где клиент уже был по этой категории: по ним отличается «свой»
    # филиал от «другого» при подборе под окно.
    company_ids: tuple[str, ...] = ()

    @property
    def has_confirmed_booking(self) -> bool:
        return bool(self.confirmed_bookings)

    @property
    def has_pending_booking(self) -> bool:
        return bool(self.pending_bookings)

    @property
    def has_booking(self) -> bool:
        """Есть любая будущая запись, включая «Ожидание»."""
        return bool(self.confirmed_bookings or self.pending_bookings)

    @property
    def next_booking(self) -> FutureBooking | None:
        """Ближайшая будущая запись категории: подтверждённая или ожидание."""
        bookings = self.confirmed_bookings + self.pending_bookings
        if not bookings:
            return None
        return min(bookings, key=lambda item: (item.starts_at, item.label))

    @property
    def future_booking_text(self) -> str:
        """Текст будущих записей категории; прочерк — если записей нет.

        Подтверждённая и ожидающая записи показываются раздельно и не
        заменяют друг друга: ожидание не считается подтверждённым визитом.
        """
        parts = [item.text for item in self.confirmed_bookings]
        parts += [item.text for item in self.pending_bookings]
        return "; ".join(parts) if parts else "—"

    @property
    def share(self) -> float:
        return self.main_master.share if self.main_master is not None else 0.0

    def services_in_company(self, company_id: str) -> tuple[PlannedService, ...]:
        """Услуги последнего визита категории именно в этом филиале.

        Если услуги по филиалам ещё не посчитаны (профиль собран старым кодом),
        используется общий список `last_services`.
        """
        if not self.last_services_by_company:
            return tuple(
                item for item in self.last_services if item.company_id == company_id
            )
        for company, services in self.last_services_by_company:
            if company == company_id:
                return services
        return ()

    @property
    def history_share(self) -> float:
        if self.history_master is None:
            return 0.0
        return self.history_master.share

    @property
    def main_master_id(self) -> str | None:
        return self.main_master.staff_id if self.main_master is not None else None

    @property
    def main_master_name(self) -> str:
        return self.main_master.staff_name if self.main_master is not None else ""

    @property
    def main_master_status(self) -> str:
        return (
            self.main_master.status if self.main_master is not None else STAFF_UNKNOWN
        )

    @property
    def last_visit_master(self) -> MasterShare | None:
        """Актуальный мастер категории, иначе мастер всей истории."""
        if self.main_master is not None:
            return self.main_master
        return self.history_master

    @property
    def master_changed(self) -> bool:
        """Актуальный мастер отличается от мастера по всей истории."""
        if self.history_master is None or self.main_master is None:
            return False
        return self.history_master.staff_id != self.main_master.staff_id

    @property
    def recommended_master_id(self) -> str | None:
        """Мастер для будущих рекомендаций; уволенный не предлагается."""
        if self.main_master is None or not self.main_master.recommended:
            return None
        return self.main_master.staff_id

    @property
    def needs_win_back(self) -> bool:
        """Клиент перестал ходить после увольнения мастера.

        Флаг нужен для будущего предложения акции или вопроса о причине
        паузы; сообщения и приглашения на этом этапе не отправляются.
        """
        return self.churn_status == CHURN_STOPPED

    @property
    def needs_staff_status(self) -> bool:
        """Есть мастер, чей статус нельзя определить из текущих данных."""
        if self.main_master is not None and self.main_master.needs_status:
            return True
        return any(master.needs_status for master in self.masters)


@dataclass(frozen=True)
class ClientProfile:
    """Профиль клиента: категории не смешиваются между собой."""

    client_key: str
    client_name: str
    categories: tuple[CategoryProfile, ...] = ()
    has_future_booking: bool = False
    last_visit: date | None = None
    visit_count: int = 0

    @property
    def categories_count(self) -> int:
        return len(self.categories)

    @property
    def confirmed_bookings(self) -> tuple[FutureBooking, ...]:
        """Все подтверждённые будущие записи клиента."""
        return tuple(
            booking
            for category in self.categories
            for booking in category.confirmed_bookings
        )

    @property
    def pending_bookings(self) -> tuple[FutureBooking, ...]:
        """Все ожидающие будущие записи клиента (не подтверждённые)."""
        return tuple(
            booking
            for category in self.categories
            for booking in category.pending_bookings
        )

    @property
    def has_confirmed_booking(self) -> bool:
        return bool(self.confirmed_bookings)

    @property
    def has_pending_booking(self) -> bool:
        return bool(self.pending_bookings)

    @property
    def future_booking_text(self) -> str:
        """Будущие записи клиента; прочерк — только если записей нет вообще.

        Подтверждённые показываются первыми, ожидания — отдельными значениями:
        «Ожидание» не считается подтверждённой записью и не скрывается.
        """
        parts = [booking.text for booking in self.confirmed_bookings]
        parts += [booking.text for booking in self.pending_bookings]
        return "; ".join(parts) if parts else "—"

    def category(self, name: str) -> CategoryProfile | None:
        for item in self.categories:
            if item.category == name:
                return item
        return None

    @property
    def dismissals_present(self) -> bool:
        """В истории есть визиты к уволенным мастерам."""
        return any(
            master.dismissed
            for category in self.categories
            for master in category.masters
        )

    @property
    def needs_win_back(self) -> bool:
        """Клиент перестал ходить после увольнения мастера хотя бы в категории."""
        return any(category.needs_win_back for category in self.categories)

    @property
    def needs_staff_status(self) -> bool:
        """Статус хотя бы одного мастера нельзя определить из данных."""
        return any(category.needs_staff_status for category in self.categories)

    @property
    def staff_status_hint(self) -> str:
        """Подсказка про источник данных или пустая строка, если всё известно."""
        return STAFF_STATUS_HINT if self.needs_staff_status else ""


def staff_statuses(
    staff: Iterable[StaffRecord],
) -> dict[str, str]:
    """Карта ``staff_id`` → статус мастера.

    «Активен» в выгрузке означает активный мастер; неактивный мастер без
    признака увольнения получает «неактивный». Мастер, которого нет в
    выгрузке, остаётся «неизвестный», а не уволенным.
    """
    statuses: dict[str, str] = {}
    for record in staff:
        if record.dismissed:
            statuses[record.staff_id] = STAFF_DISMISSED
        elif record.active is True:
            statuses[record.staff_id] = STAFF_ACTIVE
        elif record.active is False:
            statuses[record.staff_id] = STAFF_INACTIVE
        else:
            statuses[record.staff_id] = STAFF_UNKNOWN
    return statuses


def dismissed_staff_ids(
    staff: Iterable[StaffRecord],
    *,
    dismissed: Iterable[str] = (),
) -> set[str]:
    """Мастера, которых нельзя предлагать в будущих рекомендациях.

    Источник — явный список уволенных (например, из ``fired`` в YCLIENTS) плюс
    записи выгрузки с явным признаком увольнения.
    """
    result = {str(value) for value in dismissed if value}
    for record in staff:
        if record.dismissed:
            result.add(record.staff_id)
    return result


def resolve_category(
    service_id: str | None,
    service_name: str | None,
    catalog: Mapping[str, str] | None = None,
) -> str:
    """Укрупнённая категория услуги: каталог, затем название, иначе «Другое»."""
    return service_categories.resolve_group(service_id, service_name, catalog)


def category_catalog(rows: Iterable[Any]) -> dict[str, str]:
    """``service_id`` → укрупнённая категория из строк каталога услуг.

    Детальная категория строки («Категория» в выгрузке) сворачивается в одну из
    трёх категорий или в «Другое»; сам прайс не меняется.
    """
    return service_categories.coarse_catalog(rows)


def _parse_starts_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _as_date(value: date | datetime | None) -> date:
    """Календарный день из ``date``/``datetime``; без значения — сегодня."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.today()


def _is_past_visit(visit: ClientVisit, reference_day: date) -> bool:
    """Визит уже состоялся: его время не позже конца ``reference_day``.

    Запись с датой в будущем визитом не считается, даже если она попала в
    список состоявшихся: правило «будущие записи не визиты» важнее источника.
    """
    started = _parse_starts_at(visit.starts_at)
    if started is None:
        return False
    return started.date() <= reference_day


def _master_share(
    visits: Sequence[ClientVisit],
    statuses: Mapping[str, str],
) -> tuple[tuple[MasterShare, ...], MasterShare | None]:
    counts: dict[str, int] = {}
    names: dict[str, str] = {}
    for visit in visits:
        staff_id = visit.staff_id or ""
        counts[staff_id] = counts.get(staff_id, 0) + 1
        names.setdefault(staff_id, visit.staff_name or "Мастер")
    total = sum(counts.values())
    if not total:
        return (), None
    shares = [
        MasterShare(
            staff_id=staff_id or None,
            staff_name=names.get(staff_id, "Мастер"),
            visit_count=count,
            share=count / total,
            status=statuses.get(staff_id, STAFF_UNKNOWN) if staff_id else STAFF_UNKNOWN,
        )
        for staff_id, count in counts.items()
    ]
    shares.sort(key=lambda item: (-item.visit_count, item.staff_id or ""))
    return tuple(shares), shares[0]


def _recent_visits(
    visits: Sequence[ClientVisit],
    statuses: Mapping[str, str],
) -> list[ClientVisit]:
    """Последние визиты категории в порядке от старых к новым.

    Мастера с известным увольнением в окно не попадают: клиент к нему больше
    не ходит и не может ходить, поэтому уволенный не участвует в определении
    актуального персонального мастера. Уволенный при этом остаётся в истории:
    окно укорачивается только для выбора актуального мастера. Остальные визиты,
    включая визиты к мастерам с неизвестным статусом, окно не теряет.

    Если кроме уволенных визитов в категории ничего нет, возвращается пустое
    окно: актуального мастера в такой категории нет.
    """
    eligible = [visit for visit in visits if not _is_dismissed(visit, statuses)]
    if not eligible:
        return []
    ordered = sorted(
        eligible,
        key=lambda item: (_parse_starts_at(item.starts_at), item.record_id),
    )
    return ordered[-max(RECENT_VISITS_WINDOW, RECENT_VISITS_MIN):]


def _is_dismissed(
    visit: ClientVisit,
    statuses: Mapping[str, str],
) -> bool:
    staff_id = visit.staff_id or ""
    return bool(staff_id) and statuses.get(staff_id) == STAFF_DISMISSED


def _recent_master(
    recent: Sequence[ClientVisit],
    statuses: Mapping[str, str],
) -> tuple[tuple[MasterShare, ...], MasterShare | None]:
    """Основной мастер окна последних визитов.

    Доля считается по всем визитам окна, поэтому знаменатель совпадает с
    ``recent_visit_count``: 70% — это доля последних визитов категории.
    Уволенных в окне уже нет (отсечены в `_recent_visits`); визиты к
    неактивному мастеру остаются, но «персональным» он не становится, так как
    для этого нужен подтверждённо работающий мастер.
    """
    return _master_share(recent, statuses)


def _is_working(
    visit: ClientVisit,
    statuses: Mapping[str, str],
) -> bool:
    staff_id = visit.staff_id or ""
    if not staff_id:
        return False
    return statuses.get(staff_id, STAFF_UNKNOWN) in (STAFF_ACTIVE, STAFF_UNKNOWN)


def _affinity_status(
    recent_visit_count: int,
    main_master: MasterShare | None,
) -> str:
    """Статус привязанности по окну последних визитов категории.

    «Персональный мастер» ставится только работающему и подтверждённому
    мастеру с долей 70%+ в окне. 100% визитов у мастера с неизвестным
    статусом не превращаются в «персонального мастера»: подтверждения, что он
    работает, нет. Уволенный и неактивный мастер актуальным персональным
    мастером быть не может — только он остаётся в истории.
    """
    if main_master is None:
        return STATUS_NO_MASTER_DATA
    if recent_visit_count < MIN_VISITS_FOR_AFFINITY:
        return STATUS_LOW_DATA
    if main_master.share < PERSONAL_MASTER_SHARE:
        return STATUS_ANY_MASTER
    if main_master.status != STAFF_ACTIVE:
        return STATUS_ANY_MASTER
    return STATUS_PERSONAL


def _churn_status(
    visits: Sequence[ClientVisit],
    statuses: Mapping[str, str],
) -> str:
    """Что произошло в категории после увольнения мастера.

    - «перестал ходить»: последний визит категории был у уволенного мастера,
      визитов к работающим мастерам после него нет;
    - «перешёл к другому мастеру»: после увольнения есть визит к работающему
      мастеру;
    - «нет данных»: уволенных визитов в категории нет.
    """
    dismissed_dates = [
        started
        for visit in visits
        if _is_dismissed(visit, statuses)
        for started in [_parse_starts_at(visit.starts_at)]
        if started is not None
    ]
    if not dismissed_dates:
        return CHURN_NO_DATA
    last_dismissed = max(dismissed_dates)
    later_working = [
        visit
        for visit in visits
        if _is_working(visit, statuses)
        for started in [_parse_starts_at(visit.starts_at)]
        if started is not None and started > last_dismissed
    ]
    if later_working:
        return CHURN_SWITCHED
    return CHURN_STOPPED


def _last_category_services(
    visits: Sequence[ClientVisit],
    category: str,
    catalog: Mapping[str, str] | None,
) -> tuple[PlannedService, ...]:
    """Услуги последнего визита категории, только этой категории.

    Услуги других категорий того же визита не берутся: категории не смешиваются.
    Повторные строки одной услуги сводятся по ``service_id`` без удвоения.
    """
    dated = [
        (started, visit)
        for visit in visits
        if (started := _parse_starts_at(visit.starts_at)) is not None
    ]
    if not dated:
        return ()
    _, last = max(dated, key=lambda item: (item[0], item[1].record_id))
    merged: dict[Any, PlannedService] = {}
    for service in last.services:
        if not isinstance(service, dict):
            continue
        name = str(service.get("name") or "").strip()
        service_id = service.get("service_id")
        service_id = str(service_id) if service_id not in (None, "") else None
        if resolve_category(service_id, name, catalog) != category:
            continue
        amount = service.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount < 1:
            amount = None
        key = service_id if service_id is not None else ("name", name)
        known = merged.get(key)
        if known is None:
            merged[key] = PlannedService(service_id, name, amount, last.company_id)
        elif amount is not None and (known.amount is None or amount > known.amount):
            merged[key] = PlannedService(
                service_id, known.name, amount, last.company_id
            )
    return tuple(merged.values())


def _category_services_by_company(
    visits: Sequence[ClientVisit],
    category: str,
    catalog: Mapping[str, str] | None,
) -> dict[str, tuple[PlannedService, ...]]:
    """Услуги последнего визита категории отдельно по каждому филиалу.

    Окно подбирается в одном филиале, поэтому норматив не должен складывать
    услуги из разных филиалов: у каждого филиала свой последний визит этой
    категории и свои услуги.
    """
    by_company: dict[str, list[ClientVisit]] = {}
    for visit in visits:
        by_company.setdefault(str(visit.company_id), []).append(visit)
    return {
        company: _last_category_services(company_visits, category, catalog)
        for company, company_visits in by_company.items()
    }


def _intervals(dates: Sequence[date]) -> list[int]:
    return [
        (next_date - prior_date).days
        for prior_date, next_date in zip(dates, dates[1:])
    ]


def _service_label(service: Mapping[str, Any], category: str) -> str:
    """Название услуги для отчёта; категория, если названия нет."""
    name = str(service.get("name") or "").strip()
    if name:
        return name
    if category and category != UNCATEGORIZED:
        return category
    return BOOKING_NO_CATEGORY


def _future_bookings(
    future_visits: Sequence[ClientVisit],
    catalog: Mapping[str, str] | None,
    *,
    reference_day: date | None = None,
    horizon_days: int = FUTURE_BOOKING_HORIZON_DAYS,
) -> dict[str, dict[str, list[FutureBooking]]]:
    """Будущие записи по категориям: подтверждённые и ожидающие отдельно.

    Категория и название берутся по услугам самой записи, поэтому запись в
    одной категории не помечает будущую запись всем категориям клиента. Если
    категорию услуги определить нельзя, запись попадает в «Другое» с текстом
    «категория не определена» и не приписывается чужой категории.

    Горизонт — ``horizon_days`` календарных дней вперёд от ``reference_day``:
    прошедшие записи и записи дальше горизонта будущими не считаются.
    Отменённая запись («Неявка/отмена») клиента не занимает и в будущие не
    попадает.
    """
    today = reference_day or date.today()
    last_day = today + timedelta(days=horizon_days)
    grouped: dict[str, dict[str, list[FutureBooking]]] = {}
    for visit in future_visits:
        started = _parse_starts_at(visit.starts_at)
        if started is None:
            continue
        visit_day = started.date()
        if visit_day < today or visit_day > last_day:
            continue
        if visit.future_attendance == CANCELLED_ATTENDANCE:
            # Отмена не занимает клиента и будущей записью не считается.
            continue
        if visit.future_attendance == FUTURE_ATTENDANCE_CONFIRMED:
            kind = BOOKING_CONFIRMED
        elif visit.future_attendance == FUTURE_ATTENDANCE_PENDING:
            kind = BOOKING_PENDING
        else:
            # Код неизвестен: запись всё равно показывается как ожидание,
            # потому что подтверждения нет.
            kind = BOOKING_PENDING
        services = [
            service for service in visit.services if isinstance(service, dict)
        ]
        if not services:
            services = [{}]
        for service in services:
            category = resolve_category(
                service.get("service_id"), service.get("name"), catalog
            )
            booking = FutureBooking(
                kind=kind,
                starts_at=started,
                service_name=_service_label(service, category),
                category=category,
                staff_name=visit.staff_name or "",
                record_id=visit.record_id,
                attendance=visit.future_attendance,
            )
            entries = grouped.setdefault(
                category, {BOOKING_CONFIRMED: [], BOOKING_PENDING: []}
            )
            entries[kind].append(booking)
    for entries in grouped.values():
        for kind in entries:
            entries[kind].sort(key=lambda item: (item.starts_at, item.label))
    return grouped


def build_client_profile(
    visits: Sequence[ClientVisit],
    client_key: str,
    *,
    client_name: str = "",
    catalog: Mapping[str, str] | None = None,
    statuses: Mapping[str, str] | None = None,
    today: date | datetime | None = None,
    has_future_booking: bool = False,
    future_visits: Sequence[ClientVisit] = (),
) -> ClientProfile:
    """Собрать профиль клиента по состоявшимся визитам.

    ``visits`` — состоявшиеся визиты (``attendance = 1``); будущие записи
    визитами не считаются и в ``visits`` попадать не должны.

    ``future_visits`` — будущие записи клиента. Категория будущей записи
    определяется по её услугам, поэтому отметка «есть будущая запись» не
    переезжает на категории, к которым запись не относится. ``has_future_booking``
    — общий флаг клиента; он ставится, если он передан или если найдена хотя бы
    одна будущая запись.
    """
    reference_day = _as_date(today)
    status_map = dict(statuses or {})
    per_category: dict[str, dict[str, Any]] = {}

    # Будущая запись визитом не является: даже если она попала в ``visits``,
    # из истории и периодичности она исключается.
    past_visits = [
        visit
        for visit in visits
        if _is_past_visit(visit, reference_day)
    ]

    for visit in past_visits:
        started = _parse_starts_at(visit.starts_at)
        if started is None:
            continue
        categories = {
            resolve_category(service.get("service_id"), service.get("name"), catalog)
            for service in visit.services
            if isinstance(service, dict)
        }
        for category in categories:
            entry = per_category.setdefault(
                category,
                {"record_ids": set(), "visits": [], "dates": []},
            )
            if visit.record_id in entry["record_ids"]:
                continue
            entry["record_ids"].add(visit.record_id)
            entry["visits"].append(visit)
            entry["dates"].append(started.date())

    bookings = _future_bookings(
        future_visits, catalog, reference_day=reference_day
    )
    future_flagged = bool(has_future_booking or bookings)

    profiles: list[CategoryProfile] = []
    visit_dates: dict[str, date] = {}
    # Категория с будущей записью, но без визитов в периоде: запись всё равно
    # должна быть видна в отчёте и не приписываться чужой категории.
    for category in bookings:
        per_category.setdefault(
            category, {"record_ids": set(), "visits": [], "dates": []}
        )
    for category, entry in per_category.items():
        dates = sorted(entry["dates"])
        if not dates and not bookings.get(category):
            continue
        for visit in entry["visits"]:
            started = _parse_starts_at(visit.starts_at)
            if started is not None:
                visit_dates[visit.record_id] = started.date()
        intervals = _intervals(dates)
        # Доли по всей истории — для контекста; актуальный мастер считается по
        # последним визитам категории.
        masters, history_master = _master_share(entry["visits"], status_map)
        recent = _recent_visits(entry["visits"], status_map)
        recent_masters, main_master = _recent_master(recent, status_map)
        visit_count = len(dates)
        profiles.append(
            CategoryProfile(
                category=category,
                visit_count=visit_count,
                last_visit=dates[-1] if dates else None,
                average_interval_days=(
                    round(sum(intervals) / len(intervals), 1) if intervals else None
                ),
                median_interval_days=(
                    round(float(statistics.median(intervals)), 1)
                    if intervals
                    else None
                ),
                main_master=main_master,
                masters=masters,
                affinity_status=_affinity_status(len(recent), main_master),
                has_future_booking=category in bookings,
                history_master=history_master,
                recent_masters=recent_masters,
                recent_visit_count=len(recent),
                churn_status=_churn_status(entry["visits"], status_map),
                confirmed_bookings=tuple(
                    bookings.get(category, {}).get(BOOKING_CONFIRMED, ())
                ),
                pending_bookings=tuple(
                    bookings.get(category, {}).get(BOOKING_PENDING, ())
                ),
                last_interval_days=intervals[-1] if intervals else None,
                last_services=_last_category_services(
                    entry["visits"], category, catalog
                ),
                last_services_by_company=tuple(
                    (company, services)
                    for company, services in sorted(
                        _category_services_by_company(
                            entry["visits"], category, catalog
                        ).items()
                    )
                    if services
                ),
                company_ids=tuple(
                    sorted({str(visit.company_id) for visit in entry["visits"]})
                ),
            )
        )

    profiles.sort(
        key=lambda item: (-item.visit_count, item.category.casefold())
    )
    last_visit = max(
        (item.last_visit for item in profiles if item.last_visit), default=None
    )
    return ClientProfile(
        client_key=client_key,
        client_name=client_name,
        categories=tuple(profiles),
        has_future_booking=future_flagged,
        last_visit=last_visit,
        visit_count=len(visit_dates),
    )


def load_client_profiles(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    *,
    branch: str | int | None = ALL_COMPANIES,
    catalog: Mapping[str, str] | None = None,
    statuses: Mapping[str, str] | None = None,
    today: date | None = None,
) -> list[ClientProfile]:
    """Профили всех клиентов по уже сохранённой истории.

    Поднимает всех клиентов в память; интерфейс использует
    `load_client_profiles_page`, который читает только одну страницу.
    """
    groups = store.client_keys(branch, start_date, end_date)
    return _profiles_for_groups(
        store,
        groups,
        start_date,
        end_date,
        catalog=catalog,
        statuses=statuses,
        today=today,
    )


def load_client_profiles_all(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    *,
    branch: str | int | None = ALL_COMPANIES,
    visits_branch: str | int | None = ALL_COMPANIES,
    catalog: Mapping[str, str] | None = None,
    statuses: Mapping[str, str] | None = None,
    today: date | None = None,
    chunk_size: int = 500,
) -> list[ClientProfile]:
    """Профили всех клиентов филиала пакетами, без потолка числа клиентов.

    Порядок клиентов задаёт SQL (`client_key`), поэтому результат не зависит
    от порядка загрузки: ни один подходящий клиент не отсекается «первыми N».
    Визиты читаются одним запросом на пакет ключей, а не на каждого клиента.

    ``branch`` ограничивает список клиентов, ``visits_branch`` — состоявшиеся
    визиты, из которых строятся направления. Если передано ``visits_branch``,
    категория клиента появляется только при визитах этого филиала.
    """
    groups = store.client_keys(branch, start_date, end_date)
    step = max(int(chunk_size), 1)
    profiles: list[ClientProfile] = []
    for index in range(0, len(groups), step):
        profiles.extend(
            _profiles_for_groups(
                store,
                groups[index : index + step],
                start_date,
                end_date,
                visits_branch=visits_branch,
                catalog=catalog,
                statuses=statuses,
                today=today,
            )
        )
    return profiles


def load_client_profiles_page(
    store: VisitHistoryStore,
    start_date: date,
    end_date: date,
    *,
    branch: str | int | None = ALL_COMPANIES,
    limit: int = 50,
    offset: int = 0,
    search: str = "",
    catalog: Mapping[str, str] | None = None,
    statuses: Mapping[str, str] | None = None,
    today: date | None = None,
) -> tuple[list[ClientProfile], Any]:
    """Профили одной страницы клиентов; страницу выбирает SQL."""
    page = store.client_list(
        branch,
        start_date,
        end_date,
        limit=limit,
        offset=offset,
        search=search,
        today=today,
    )
    profiles = _profiles_for_groups(
        store,
        list(page.clients),
        start_date,
        end_date,
        catalog=catalog,
        statuses=statuses,
        today=today,
    )
    return profiles, page


def _profiles_for_groups(
    store: VisitHistoryStore,
    groups: Sequence[ClientGroup],
    start_date: date,
    end_date: date,
    *,
    catalog: Mapping[str, str] | None,
    statuses: Mapping[str, str] | None,
    today: date | None,
    visits_branch: str | int | None = ALL_COMPANIES,
) -> list[ClientProfile]:
    if not groups:
        return []
    keys = [group.client_key for group in groups]
    grouped = store.client_key_visits_many(
        visits_branch,
        keys,
        start_date,
        end_date,
    )
    future = store.client_key_bookings_many(ALL_COMPANIES, keys, today=today)
    profiles: list[ClientProfile] = []
    for group in groups:
        profile = build_client_profile(
            grouped.get(group.client_key, []),
            group.client_key,
            client_name=group.client_name,
            catalog=catalog,
            statuses=statuses,
            today=today,
            has_future_booking=group.has_future_booking,
            future_visits=future.get(group.client_key, []),
        )
        profiles.append(
            ClientProfile(
                client_key=profile.client_key,
                client_name=profile.client_name,
                categories=profile.categories,
                has_future_booking=group.has_future_booking or profile.has_future_booking,
                last_visit=profile.last_visit
                or (
                    date.fromisoformat(group.last_visit)
                    if group.last_visit
                    else None
                ),
                visit_count=group.visit_count or profile.visit_count,
            )
        )
    return profiles


def _category_master_text(item: CategoryProfile) -> str:
    """Категория, актуальный мастер, его доля в последних визитах и статус."""
    if item.main_master is None:
        return f"{item.category}: —"
    text = (
        f"{item.category}: {item.main_master_name or '—'}"
        f" ({item.share:.0%} последних, {item.main_master_status})"
    )
    if item.master_changed and item.history_master is not None:
        text += (
            f"; ранее {item.history_master.staff_name}"
            f" ({item.history_share:.0%} истории)"
        )
    return text


def profile_summary_rows(
    profiles: Sequence[ClientProfile],
) -> list[dict[str, Any]]:
    """Строки таблицы «профили клиентов» для интерфейса.

    В строке видно: последний визит клиента, категории с основным мастером и
    его статусом, статус привязанности по категориям, число визитов, дату
    последнего визита и наличие будущей записи. Категории не смешиваются:
    у каждой свой мастер, своя доля и свой статус привязанности.
    """
    rows: list[dict[str, Any]] = []
    for profile in profiles:
        categories = "; ".join(
            _category_master_text(item) for item in profile.categories
        )
        statuses = "; ".join(
            f"{item.category}: {item.affinity_status}"
            for item in profile.categories
        )
        future_bookings = "; ".join(
            f"{item.category}: {item.future_booking_text}"
            for item in profile.categories
            if item.has_booking
        )
        dismissed = sorted(
            {
                master.staff_name
                for item in profile.categories
                for master in item.masters
                if master.dismissed
            }
        )
        churn = "; ".join(
            f"{item.category}: {item.churn_status}"
            for item in profile.categories
            if item.churn_status != CHURN_NO_DATA
        )
        unknown_status = sorted(
            {
                master.staff_name
                for item in profile.categories
                for master in item.masters
                if master.needs_status
            }
        )
        rows.append(
            {
                "Телефон (ключ)": profile.client_key,
                "Клиент": profile.client_name or "имя не указано",
                "Визитов": profile.visit_count,
                "Последний визит": (
                    profile.last_visit.strftime("%d.%m.%Y")
                    if profile.last_visit
                    else "—"
                ),
                "Категории и основной мастер": categories or "—",
                "Статус привязанности": statuses or "—",
                "После увольнения": churn or "—",
                "Вернуть клиента": "да" if profile.needs_win_back else "нет",
                "Подтверждённая запись": (
                    "да" if profile.has_confirmed_booking else "нет"
                ),
                "Ожидает подтверждения": (
                    "да" if profile.has_pending_booking else "нет"
                ),
                "Будущая запись": profile.future_booking_text,
                "Будущая запись по категориям": future_bookings or "—",                "Уволенные мастера в истории": ", ".join(dismissed),
                "Статус мастеров неизвестен": ", ".join(unknown_status),
                "Подсказка": profile.staff_status_hint or "—",
            }
        )
    return rows
