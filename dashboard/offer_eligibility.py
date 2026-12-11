"""Правила уместности и защита от спама для новой логики дозагрузки.

Модуль ничего не пишет: `invite_marks.json` и `call_results.json` только
читаются (правило 0.13). Подсказка и черновик **контактом не считаются** и
21-дневный кулдаун не запускают.

Утверждённые правила:

* **«Не беспокоить»** (`contact_prohibited`) — полный запрет контакта:
  клиент исключается полностью, без основной и дополнительной услуги.
* **21 день** (`CLIENT_RECONTACT_COOLDOWN_DAYS`, по умолчанию 21): после
  контакта без ответа повторный контакт запрещён. Негатив — `refused`,
  `contact_prohibited`; позитив — `booked`, `rescheduled`; `callback_later`
  негативом не считается, но тоже ждёт 21 день.
* **«Недавно получал услугу»** проверяется **по направлению**: срок по
  индивидуальной медиане клиента плюс существующий `lead_days`. Медиана не
  пересчитывается. Нет медианы — по этому основанию не предлагаем, но клиента
  уволившегося мастера не исключаем (возврат проверяется отдельно).
* **Уволившийся мастер**: сначала возврат и выбор нового мастера,
  дополнительный зал — только после. Статус `UNKNOWN` клиента не исключает,
  но кросс-зальную услугу не предлагает.
* **Два ограничения независимы** (медиана направления и 21 день) —
  проверяются раздельно, «не беспокоить» запрещает всё.

Сеть не вызывается, файлы не изменяются.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping

from dashboard.candidate_queue import Candidate
from dashboard.client_profiles import (
    MIN_VISITS_FOR_AFFINITY,
    STAFF_ACTIVE,
    STAFF_UNKNOWN,
)
from dashboard.service_timings import normalize_identifier
from dashboard.who_to_invite import DUE_LEAD_DAYS

DEFAULT_RECONTACT_COOLDOWN_DAYS = 21
RECONTACT_COOLDOWN_ENV = "CLIENT_RECONTACT_COOLDOWN_DAYS"

MIN_COOLDOWN_DAYS = 0
MAX_COOLDOWN_DAYS = 3650

# События и результаты контакта.
CONTACT_PROHIBITED = "contact_prohibited"
REFUSED = "refused"
BOOKED = "booked"
RESCHEDULED = "rescheduled"
CALLBACK_LATER = "callback_later"

NEGATIVE_EVENTS = frozenset({REFUSED, CONTACT_PROHIBITED})
POSITIVE_EVENTS = frozenset({BOOKED, RESCHEDULED})
# Всё, что считается состоявшимся контактом (влияет на 21-дневный срок).
CONTACT_EVENTS = frozenset(
    {
        CONTACT_PROHIBITED,
        REFUSED,
        BOOKED,
        RESCHEDULED,
        CALLBACK_LATER,
        "invitation",
    }
)
# Явное снятие запрета контакта: закрывает «не беспокоить» и отказ.
CONTACT_ALLOWED = "contact_allowed"
PERMISSION_EVENTS = frozenset({CONTACT_ALLOWED})

# Причины решения — их видит администратор.
BLOCKED_DO_NOT_DISTURB = "статус «не беспокоить»: контакт запрещён"
BLOCKED_REFUSED = "клиент отказался от контакта"
BLOCKED_RECENT_CONTACT = "прошло меньше {days} дн. после контакта ({limit} дн. кулдаун)"
BLOCKED_NOT_DUE = "срок по медиане направления ещё не подошёл"
BLOCKED_NO_MEDIAN = "нет медианы по направлению: срок не выдумывается"
BLOCKED_CROSS_BEFORE_RETURN = (
    "уволившийся мастер: сначала возврат и выбор нового мастера"
)
BLOCKED_UNKNOWN_MASTER = "статус мастера неизвестен: кросс-зал не предлагаем"
BLOCKED_TARGET_BOOKING = "запись в целевом направлении на этот день"


class EligibilityConfigError(Exception):
    """Настройки правил уместности заданы некорректно."""


def recontact_cooldown_from_env(value: str | None = None) -> int:
    """Срок кулдауна из `CLIENT_RECONTACT_COOLDOWN_DAYS` (по умолчанию 21)."""
    raw = value if value is not None else os.getenv(RECONTACT_COOLDOWN_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_RECONTACT_COOLDOWN_DAYS
    try:
        days = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise EligibilityConfigError(
            f"{RECONTACT_COOLDOWN_ENV} должен быть целым числом от "
            f"{MIN_COOLDOWN_DAYS} до {MAX_COOLDOWN_DAYS}, получено «{raw}»."
        ) from exc
    if not MIN_COOLDOWN_DAYS <= days <= MAX_COOLDOWN_DAYS:
        raise EligibilityConfigError(
            f"{RECONTACT_COOLDOWN_ENV} должен быть от {MIN_COOLDOWN_DAYS} "
            f"до {MAX_COOLDOWN_DAYS}, получено {days}."
        )
    return days


@dataclass(frozen=True)
class EligibilityConfig:
    """Настройки правил: срок кулдауна и упреждающий срок по медиане."""

    recontact_cooldown_days: int = DEFAULT_RECONTACT_COOLDOWN_DAYS
    lead_days: int = DUE_LEAD_DAYS

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "EligibilityConfig":
        source = env if env is not None else os.environ
        return cls(
            recontact_cooldown_days=recontact_cooldown_from_env(
                source.get(RECONTACT_COOLDOWN_ENV)
            )
        )


@dataclass(frozen=True)
class ContactEvent:
    """Состоявшийся контакт клиента: вид и момент."""

    kind: str
    at: datetime
    category: str = ""

    @property
    def is_negative(self) -> bool:
        return self.kind in NEGATIVE_EVENTS


@dataclass(frozen=True)
class ClientContactState:
    """Сведённое состояние контактов клиента в филиале."""

    do_not_disturb: bool = False
    refused: bool = False
    last_contact_at: datetime | None = None
    last_negative_at: datetime | None = None
    events: tuple[ContactEvent, ...] = ()

    @property
    def blocked_forever(self) -> bool:
        return self.do_not_disturb or self.refused


@dataclass(frozen=True)
class EligibilityDecision:
    """Решение по кандидату и причина, которую видит администратор."""

    allowed: bool
    reason: str = ""
    kind: str = ""


def build_contact_state(
    *,
    events: Iterable[ContactEvent | Mapping[str, Any]] = (),
    call_results: Iterable[Mapping[str, Any] | Any] = (),
    client_key: str | None = None,
    company_id: str | None = None,
) -> ClientContactState:
    """Свести историю контактов клиента из двух существующих источников.

    ``events`` — события `client_invites.json` (``event_type``, ``created_at``).
    ``call_results`` — результаты звонка `call_results.json`
    (``result``, ``recorded_at``). Записи чужих филиалов и клиентов
    игнорируются, поэтому один клиент не занимает очередь другого филиала.
    """
    key = normalize_identifier(client_key)
    company = normalize_identifier(company_id)
    collected: list[ContactEvent] = []
    permissions: list[datetime] = []

    for item in events:
        if isinstance(item, ContactEvent):
            collected.append(item)
            continue
        if not isinstance(item, Mapping):
            continue
        if company is not None and normalize_identifier(item.get("company_id")) not in (
            None,
            company,
        ):
            continue
        if key is not None and normalize_identifier(item.get("client_id")) not in (
            None,
            key,
        ):
            continue
        kind = str(item.get("event_type") or "").strip()
        at = _parse_moment(item.get("created_at"))
        if kind in CONTACT_EVENTS and at is not None:
            collected.append(
                ContactEvent(kind=kind, at=at, category=str(item.get("service_group") or ""))
            )
        elif kind in PERMISSION_EVENTS and at is not None:
            # Снятие запрета не контакт, но закрывает «не беспокоить»/отказ.
            permissions.append(at)

    for item in call_results:
        if isinstance(item, Mapping):
            kind = str(item.get("result") or "").strip()
            at = _parse_moment(item.get("recorded_at"))
            category = str(item.get("category") or "")
            item_company = normalize_identifier(item.get("company_id"))
            item_client = normalize_identifier(item.get("client_key"))
        else:
            kind = str(getattr(item, "result", "") or "").strip()
            at = getattr(item, "recorded_at", None)
            category = str(getattr(item, "category", "") or "")
            item_company = normalize_identifier(getattr(item, "company_id", None))
            item_client = normalize_identifier(getattr(item, "client_key", None))
        if company is not None and item_company not in (None, company):
            continue
        if key is not None and item_client not in (None, key):
            continue
        if kind in CONTACT_EVENTS and isinstance(at, datetime):
            collected.append(ContactEvent(kind=kind, at=at, category=category))

    if not collected and not permissions:
        return ClientContactState()

    # Самое свежее событие решает по «не беспокоить»/отказу.
    ordered = sorted(collected, key=lambda item: item.at)
    latest = ordered[-1] if ordered else None
    latest_permission = max(permissions) if permissions else None
    # Явное разрешение новее запрета снимает его (существующее правило
    # `client_invites._contact_blocked` работает так же).
    overridden = (
        latest_permission is not None
        and latest is not None
        and latest_permission > latest.at
    )
    do_not_disturb = (
        latest is not None and latest.kind == CONTACT_PROHIBITED and not overridden
    )
    refused = latest is not None and latest.kind == REFUSED and not overridden
    negatives = [item for item in ordered if item.is_negative]
    return ClientContactState(
        do_not_disturb=do_not_disturb,
        refused=refused,
        last_contact_at=latest.at if latest is not None else latest_permission,
        last_negative_at=negatives[-1].at if negatives else None,
        events=tuple(ordered),
    )


def _parse_moment(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _days_between(earlier: datetime, later: datetime) -> float:
    """Разница в днях с приведением aware/naive к сравнимому виду."""
    if earlier.tzinfo is None and later.tzinfo is not None:
        earlier = earlier.replace(tzinfo=later.tzinfo)
    elif later.tzinfo is None and earlier.tzinfo is not None:
        later = later.replace(tzinfo=earlier.tzinfo)
    return (later - earlier).total_seconds() / 86400.0


def check_contact_allowed(
    state: ClientContactState,
    *,
    now: datetime,
    config: EligibilityConfig | None = None,
) -> EligibilityDecision:
    """Разрешён ли контакт: «не беспокоить» и 21-дневный кулдаун."""
    settings = config or EligibilityConfig()
    if state.do_not_disturb:
        return EligibilityDecision(False, BLOCKED_DO_NOT_DISTURB, "do_not_disturb")
    if state.refused:
        return EligibilityDecision(False, BLOCKED_REFUSED, "refused")
    if state.last_contact_at is not None:
        elapsed = _days_between(state.last_contact_at, now)
        if elapsed < settings.recontact_cooldown_days:
            left = settings.recontact_cooldown_days - elapsed
            return EligibilityDecision(
                False,
                BLOCKED_RECENT_CONTACT.format(
                    days=f"{left:.0f}" if left >= 1 else "1",
                    limit=settings.recontact_cooldown_days,
                ),
                "cooldown",
            )
    return EligibilityDecision(True, "", "")


def direction_due(
    candidate: Candidate,
    *,
    median_interval_days: float | None,
    last_visit: date | None,
    visit_count: int,
    config: EligibilityConfig | None = None,
) -> EligibilityDecision:
    """Подошёл ли срок по медиане направления (без подстановки сроков)."""
    settings = config or EligibilityConfig()
    if median_interval_days is None or last_visit is None:
        return EligibilityDecision(False, BLOCKED_NO_MEDIAN, "no_median")
    if visit_count < MIN_VISITS_FOR_AFFINITY:
        return EligibilityDecision(False, BLOCKED_NO_MEDIAN, "no_median")
    expected = last_visit + timedelta(days=round(median_interval_days))
    if expected <= candidate.day + timedelta(days=settings.lead_days):
        return EligibilityDecision(True, "", "")
    return EligibilityDecision(False, BLOCKED_NOT_DUE, "not_due")


def check_dismissed_master(
    candidate: Candidate,
    *,
    master_status: str,
    replacement_decided: bool,
) -> EligibilityDecision:
    """Уволившийся мастер: сначала возврат, потом дополнительный зал."""
    replacement_needed = (
        candidate.replacement_required
        or candidate.offer_type == "возврат"
        or bool(candidate.former_master)
    )
    if candidate.cross_hall and replacement_needed and not replacement_decided:
        return EligibilityDecision(
            False, BLOCKED_CROSS_BEFORE_RETURN, "cross_before_return"
        )
    if candidate.cross_hall and master_status == STAFF_UNKNOWN:
        return EligibilityDecision(
            False, BLOCKED_UNKNOWN_MASTER, "unknown_master"
        )
    if candidate.cross_hall and master_status not in (STAFF_ACTIVE, STAFF_UNKNOWN):
        # Уволенный/неактивный мастер кросс-зал не ведёт.
        return EligibilityDecision(False, BLOCKED_UNKNOWN_MASTER, "inactive_master")
    return EligibilityDecision(True, "", "")


@dataclass(frozen=True)
class EligibilityContext:
    """Всё, что нужно для решения по одному кандидату.

    ``recent_direction_visits`` — сколько состоявшихся визитов в целевом
    направлении (из read-only истории). Для кросс-зала требуется ≥ 3.
    """

    now: datetime
    config: EligibilityConfig = field(default_factory=EligibilityConfig)
    master_statuses: Mapping[str, str] = field(default_factory=dict)
    replacement_decided: Mapping[str, bool] = field(default_factory=dict)


def evaluate_candidate(
    candidate: Candidate,
    *,
    contacts: ClientContactState,
    context: EligibilityContext,
    median_interval_days: float | None = None,
    last_visit: date | None = None,
    visit_count: int = 0,
) -> EligibilityDecision:
    """Полная проверка уместности одного кандидата.

    Порядок: «не беспокоить» → 21 день → срок направления → правила
    уволившегося мастера. Каждое ограничение проверяется отдельно.
    """
    contact = check_contact_allowed(contacts, now=context.now, config=context.config)
    if not contact.allowed:
        return contact

    due = direction_due(
        candidate,
        median_interval_days=median_interval_days,
        last_visit=last_visit,
        visit_count=visit_count,
        config=context.config,
    )
    if not due.allowed:
        return due

    status = context.master_statuses.get(str(candidate.staff_id), STAFF_UNKNOWN)
    return check_dismissed_master(
        candidate,
        master_status=status,
        replacement_decided=bool(
            context.replacement_decided.get(str(candidate.client_key), False)
        ),
    )


def eligible_filter(
    *,
    contacts_for: Any,
    context: EligibilityContext,
    profiles: Mapping[str, Any] | None = None,
) -> Any:
    """Собрать фильтр `eligible=` для `build_candidate_queue`.

    ``contacts_for`` — функция ``client_key → ClientContactState`` (обычно
    обёртка над `build_contact_state`). ``profiles`` — карта
    ``client_key → ClientProfile`` для медианы и последнего визита.
    """
    profile_map = profiles or {}

    def _filter(candidate: Candidate) -> bool:
        profile = profile_map.get(candidate.client_key)
        category = None
        if profile is not None:
            category = next(
                (
                    item
                    for item in profile.categories
                    if item.category == candidate.category
                ),
                None,
            )
        decision = evaluate_candidate(
            candidate,
            contacts=contacts_for(candidate.client_key),
            context=context,
            median_interval_days=(
                category.median_interval_days if category is not None else None
            ),
            last_visit=category.last_visit if category is not None else None,
            visit_count=(
                category.visit_count if category is not None else 0
            ),
        )
        return decision.allowed

    return _filter
