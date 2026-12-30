"""Единое хранилище контактов клиентов: таблица `contact_events`.

База та же, что у отметок контактов (`dashboard/.data/contact_log.sqlite3`),
но таблица своя: `contact_marks` остаётся для выгрузок и не меняется. Здесь
живут события «связались / записал / перенёс / отказ / не беспокоить /
перезвонить» и все правила списка «Кого позвать»:

* 21 день паузы после контакта — чтобы не спамить клиента;
* «Не беспокоить» и отказ — бессрочно, пока нет более нового `contact_allowed`;
* перезвон: `callback_date` в будущем — ждём дату, наступила или прошла —
  клиент возвращается в список с пометкой «Перезвонить сегодня».

Дата контакта (`contacted_at`) — это дата работы из отчёта или дата окна
задачи, а не момент импорта: повторная загрузка того же выпуска не сдвигает
паузу и не создаёт дублей (`UNIQUE(company_id, client_key, contacted_at,
kind, source, release_id)`).

Правила применяются по клиенту в пределах филиала (`scope='company'`):
категория и мастер в правилах не участвуют, контакт по маникюру закрывает и
предложение по стрижке.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence
from urllib.parse import quote

from dashboard.contact_log import default_contact_log_path
from dashboard.visit_history import normalize_client_key

TABLE = "contact_events"

# Виды событий.
KIND_CONTACTED = "contacted"
KIND_BOOKED = "booked"
KIND_RESCHEDULED = "rescheduled"
KIND_REFUSED = "refused"
KIND_DO_NOT_DISTURB = "do_not_disturb"
KIND_CALLBACK = "callback"
KIND_CONTACT_ALLOWED = "contact_allowed"

KINDS: tuple[str, ...] = (
    KIND_CONTACTED,
    KIND_BOOKED,
    KIND_RESCHEDULED,
    KIND_REFUSED,
    KIND_DO_NOT_DISTURB,
    KIND_CALLBACK,
    KIND_CONTACT_ALLOWED,
)

# Контакт состоялся: эти события включают паузу 21 день.
CONTACT_KINDS: frozenset[str] = frozenset(
    {KIND_CONTACTED, KIND_BOOKED, KIND_RESCHEDULED, KIND_CALLBACK}
)
# «Не беспокоить»/отказ/разрешение: решает только самое новое событие.
BLOCKING_KINDS: frozenset[str] = frozenset(
    {KIND_DO_NOT_DISTURB, KIND_REFUSED, KIND_CONTACT_ALLOWED}
)
# Что снимает назначенный перезвон (кроме более нового callback).
CALLBACK_CLOSING_KINDS: frozenset[str] = frozenset(
    {KIND_CONTACTED, KIND_BOOKED, KIND_RESCHEDULED, KIND_REFUSED, KIND_DO_NOT_DISTURB}
)

# Виды канала касания: «звонок» и «сообщение». Коды — как в `contact_events`
# и `contact_marks.contact_status`; подписи — как в столбце «Канал».
CHANNEL_KIND_CALL = "звонок"
CHANNEL_KIND_MESSAGE = "сообщение"
_CHANNEL_CODES: dict[str, str] = {
    "звонок": "call",
    "call": "call",
    "whatsapp": "whatsapp",
    "telegram": "telegram",
    "whatsapp_telegram": "whatsapp_telegram",
    "whatsapp и telegram": "whatsapp_telegram",
    "max": "max",
    "sms": "sms",
}

# Источники события.
SOURCE_REPORT = "report_import"
SOURCE_UI = "ui"
SOURCE_MIGRATION = "migration"
SOURCES: tuple[str, ...] = (SOURCE_REPORT, SOURCE_UI, SOURCE_MIGRATION)

# Область правил: сейчас филиал, позже можно переключить на «все филиалы».
SCOPE_COMPANY = "company"
SCOPE_ALL = "all"
SCOPES: tuple[str, ...] = (SCOPE_COMPANY, SCOPE_ALL)

# Пауза между контактами: 21 день, чтобы не спамить клиента.
COOLDOWN_ENV = "CLIENT_RECONTACT_COOLDOWN_DAYS"
DEFAULT_COOLDOWN_DAYS = 21

# Действия администратора из отчёта (совпадают с `daily_report.NEXT_ACTIONS`).
ACTION_CALLBACK = "перезвонить клиенту"
ACTION_CLIENT_CALLS_BACK = "клиент перезвонит сам"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id            INTEGER PRIMARY KEY,
    company_id    TEXT NOT NULL,
    client_key    TEXT NOT NULL,
    category      TEXT NOT NULL DEFAULT '',
    staff_id      TEXT NOT NULL DEFAULT '',
    contacted_at  TEXT NOT NULL,
    channel       TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL,
    callback_date TEXT,
    comment       TEXT NOT NULL DEFAULT '',
    admin_name    TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL,
    release_id    TEXT NOT NULL DEFAULT '',
    imported_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_contact_events_client
    ON {TABLE}(company_id, client_key, contacted_at);
CREATE INDEX IF NOT EXISTS idx_contact_events_due
    ON {TABLE}(company_id, kind, callback_date);
CREATE UNIQUE INDEX IF NOT EXISTS ux_contact_events
    ON {TABLE}(company_id, client_key, contacted_at, kind, source, release_id);
"""

COLUMNS: tuple[str, ...] = (
    "company_id",
    "client_key",
    "category",
    "staff_id",
    "contacted_at",
    "channel",
    "kind",
    "callback_date",
    "comment",
    "admin_name",
    "source",
    "release_id",
    "imported_at",
)


class ContactStoreError(Exception):
    """Событие контакта записать нельзя: данные некорректны или база недоступна."""


def mask_phone(value: Any) -> str:
    """Телефон для логов и отчётов: только последние 4 цифры.

    Полный номер не должен попадать ни в предупреждения импорта, ни в консоль.
    """
    digits = phone_digits(value)
    if not digits:
        return "—"
    return "****" + digits[-4:]


def phone_digits(value: Any) -> str:
    """Только цифры номера: для `tel:` и ссылок мессенджеров."""
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _normalized_phone(value: Any) -> str:
    """11 цифр вида «7XXXXXXXXXX» или пустая строка.

    В таблице номер может быть записан без «+» и без кода страны
    (`9257951794`): десять цифр, начинающихся с «9», дополняются «7».
    Остальные номера — как есть: 11 цифр или пустая строка.
    """
    digits = phone_digits(value)
    if len(digits) == 11 and digits[0] in "78":
        return "7" + digits[1:]
    if len(digits) == 10 and digits[0] == "9":
        return "7" + digits
    return digits if len(digits) == 11 else ""


def format_phone(value: Any) -> str:
    """Номер для экрана: «+7 930 979-62-10», иначе исходный текст.

    Один формат на весь проект: блок перезвона, карточка и отчёты не
    дублируют правила. Некорректный номер возвращается как есть, чтобы не
    потерять данные.
    """
    digits = _normalized_phone(value)
    if not digits:
        return _text(value)
    return (
        f"+{digits[0]} {digits[1:4]} {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"
    )


def phone_for_tel(value: Any) -> str:
    """Номер для ссылки `tel:`: «+79309796210» или пустая строка."""
    digits = _normalized_phone(value)
    return f"+{digits}" if digits else ""


# Предел длины ссылки WhatsApp с закодированным сообщением: выше него ссылка
# строится без `text`, чтобы не упираться в лимит длины ячейки таблицы.
WHATSAPP_TEXT_LIMIT_BYTES = 1800


def whatsapp_link(value: Any, text: Any = "") -> str:
    """Ссылка WhatsApp по номеру: `https://wa.me/79309796210` (без плюса).

    Готовый текст сообщения передаётся параметром `text` и кодируется
    `urllib.parse.quote`; пустой текст оставляет ссылку без `?text=`. Если
    закодированная ссылка с текстом длиннее `WHATSAPP_TEXT_LIMIT_BYTES`,
    возвращается ссылка без `text`: сообщение остаётся в своей ячейке листа.
    """
    digits = _normalized_phone(value)
    if not digits:
        return ""
    link = f"https://wa.me/{digits}"
    body = _text(text)
    if not body:
        return link
    encoded = f"{link}?text={quote(body, safe='')}"
    if len(encoded.encode("utf-8")) > WHATSAPP_TEXT_LIMIT_BYTES:
        return link
    return encoded


def sms_link(value: Any, text: Any = "") -> str:
    """Ссылка SMS по номеру: `sms:+79309796210?&body=<текст>`.

    Нормализация номера та же, что у `whatsapp_link`: только цифры, 11 знаков,
    первая «7». Текст кодируется `urllib.parse.quote`. Пустой или некорректный
    номер — пустая строка, пустой текст — ссылка без `body`.
    """
    digits = _normalized_phone(value)
    if not digits:
        return ""
    body = _text(text)
    if not body:
        return f"sms:+{digits}"
    return f"sms:+{digits}?&body={quote(body, safe='')}"


def telegram_link(value: Any) -> str:
    """Ссылка Telegram по номеру: `https://t.me/+79309796210`.

    Откроется, только если номер привязан к Telegram и клиент разрешил поиск
    по номеру: ответ «Contact not found» — ожидаемое поведение, не ошибка.
    """
    digits = _normalized_phone(value)
    return f"https://t.me/+{digits}" if digits else ""


# Названия каналов для ссылок: те же слова, что в отчёте и интерфейсе.
CALL_CHANNEL_NAMES = frozenset({"звонок", "позвонить", "call", "tel"})
SMS_CHANNEL_NAMES = frozenset({"sms", "смс"})


def channel_link(
    channel: Any,
    phone: Any,
    *,
    telegram: str = "",
    text: Any = "",
    with_links: bool = False,
) -> str:
    """Ссылка для канала связи; пустая строка — канал без ссылки.

    По умолчанию поведение прежнее (блок «Перезвонить сегодня» и остальные
    старые вызовы): WhatsApp открывается по номеру (`wa.me`) без текста,
    Telegram — только по username, звонок и SMS остаются текстом без ссылки.
    `with_links=True` — ссылки для столбцов листа «Кого позвать»: звонок →
    `tel:+79…`, WhatsApp → `wa.me` с текстом, SMS → `sms:+79…` с текстом,
    Telegram → username или `https://t.me/+79…`. Текст сообщения (`text`)
    подставляется только вместе с `with_links`.
    """
    name = _text(channel).lower()
    if name == "whatsapp":
        return whatsapp_link(phone, text if with_links else "")
    if name == "telegram":
        username = _text(telegram).lstrip("@")
        if username:
            return f"https://t.me/{username}"
        return telegram_link(phone) if with_links else ""
    if not with_links:
        return ""
    if name in CALL_CHANNEL_NAMES:
        digits = phone_for_tel(phone)
        return f"tel:{digits}" if digits else ""
    if name in SMS_CHANNEL_NAMES:
        return sms_link(phone, text)
    return ""


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _normalize_company(company_id: Any) -> str:
    company = _text(company_id)
    if not company.isdigit():
        raise ContactStoreError(f"Некорректный филиал: «{company_id}».")
    return company


def _normalize_day(value: Any, *, field_name: str) -> str:
    """Дата события в ISO `ГГГГ-ММ-ДД` из `date`, `datetime` или строки."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _text(value)
    if not text:
        raise ContactStoreError(f"Не задано поле «{field_name}».")
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise ContactStoreError(
            f"Поле «{field_name}» должно быть датой ГГГГ-ММ-ДД, получено «{value}»."
        ) from exc


def _day(value: str) -> date:
    return date.fromisoformat(str(value)[:10])


def _cooldown_days(value: int | None = None) -> int:
    """Длина паузы: аргумент, `CLIENT_RECONTACT_COOLDOWN_DAYS` или 21 день."""
    if value is None:
        raw = _text(os.environ.get(COOLDOWN_ENV))
        value = int(raw) if raw.isdigit() else DEFAULT_COOLDOWN_DAYS
    days = int(value)
    if days < 0:
        raise ContactStoreError("Пауза между контактами не может быть отрицательной.")
    return days


def _scope(scope: str | None) -> str:
    value = _text(scope) or SCOPE_COMPANY
    if value not in SCOPES:
        raise ContactStoreError(
            f"Неизвестная область правил: «{scope}». Допустимо: {', '.join(SCOPES)}."
        )
    return value


def _connect(path: Path) -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(path, timeout=30)
    except sqlite3.Error as exc:
        raise ContactStoreError(
            f"Не удалось открыть базу контактов {path}: {exc}"
        ) from exc
    connection.row_factory = sqlite3.Row
    return connection


@contextmanager
def _session(path: Path) -> Iterator[sqlite3.Connection]:
    connection = _connect(path)
    try:
        yield connection
    finally:
        connection.close()


def default_store_path() -> Path:
    """Путь базы: та же `dashboard/.data/contact_log.sqlite3`."""
    return default_contact_log_path()


def ensure_schema(path: Path | str | None = None) -> Path:
    """Создать таблицу и индексы, включить WAL. Повторный вызов безопасен."""
    target = Path(path) if path is not None else default_store_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ContactStoreError(
            f"Не удалось создать каталог базы контактов {target.parent}: {exc}"
        ) from exc
    try:
        with _session(target) as connection:
            connection.executescript(_SCHEMA)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.commit()
    except sqlite3.Error as exc:
        raise ContactStoreError(
            f"Не удалось создать таблицу {TABLE} в {target}: {exc}"
        ) from exc
    return target


# --- чтение и запись событий ------------------------------------------------


@dataclass(frozen=True)
class _Event:
    """Строка `contact_events` в виде, удобном для правил."""

    id: int
    kind: str
    contacted_at: date
    channel: str = ""
    comment: str = ""
    callback_date: date | None = None
    source: str = ""


@dataclass(frozen=True)
class Exclusion:
    """Почему клиента нет в списке «Кого позвать»."""

    client_key: str
    code: str
    reason: str
    since: date | None = None
    detail: str = ""


@dataclass(frozen=True)
class CallbackDue:
    """Перезвон, дата которого наступила или прошла."""

    client_key: str
    callback_date: date
    comment: str = ""
    channel: str = ""

    def days_overdue(self, today: date) -> int:
        """Сколько дней прошло с даты перезвона (0 — перезвонить сегодня)."""
        return max((today - self.callback_date).days, 0)

    def title(self, today: date) -> str:
        """Пометка для карточки: «Перезвонить сегодня» или «Просрочено N дн.»."""
        overdue = self.days_overdue(today)
        if overdue <= 0:
            return "Перезвонить сегодня"
        return f"Просрочено {overdue} дн."


@dataclass(frozen=True)
class StayToday:
    """Клиент, с которым связались сегодня: карточка живёт до конца дня.

    Правило нужно администратору: после «Связались» он дополняет статус
    доставки и «Напомнить через» в той же карточке. Со следующего дня
    действует обычная пауза 21 день.
    """

    client_key: str
    channel: str = ""
    kind: str = KIND_CONTACTED

    @property
    def label(self) -> str:
        """Пометка в карточке."""
        return "Связались сегодня"


@dataclass(frozen=True)
class Exclusions:
    """Итог правил по филиалу: кого исключить и кому пора перезвонить."""

    blocked: Mapping[str, Exclusion] = field(default_factory=dict)
    callbacks_waiting: Mapping[str, Exclusion] = field(default_factory=dict)
    paused: Mapping[str, Exclusion] = field(default_factory=dict)
    callbacks_due: Mapping[str, CallbackDue] = field(default_factory=dict)
    stayed: Mapping[str, StayToday] = field(default_factory=dict)
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS

    @property
    def excluded_keys(self) -> frozenset[str]:
        """Ключи, которых не должно быть в списке."""
        return frozenset(
            set(self.blocked) | set(self.callbacks_waiting) | set(self.paused)
        )

    def excluded(self, client_key: Any) -> bool:
        key = normalize_client_key(client_key) or _text(client_key)
        return key in self.excluded_keys

    def reason(self, client_key: Any) -> str:
        """Причина исключения для экрана; пустая строка — клиент доступен."""
        key = normalize_client_key(client_key) or _text(client_key)
        for bucket in (self.blocked, self.callbacks_waiting, self.paused):
            found = bucket.get(key)
            if found is not None:
                return found.reason
        return ""

    def callback(self, client_key: Any) -> CallbackDue | None:
        """Пометка «перезвонить» для карточки клиента, если срок пришёл."""
        key = normalize_client_key(client_key) or _text(client_key)
        return self.callbacks_due.get(key)

    def stay(self, client_key: Any) -> StayToday | None:
        """Клиент остаётся в списке до конца дня: связались сегодня из UI."""
        key = normalize_client_key(client_key) or _text(client_key)
        return self.stayed.get(key)

    def as_rows(self, today: date) -> list[dict[str, Any]]:
        """Плоский список «ключ, причина» для диагностики и экрана."""
        rows: list[dict[str, Any]] = []
        for bucket in (self.blocked, self.callbacks_waiting, self.paused):
            for exclusion in bucket.values():
                rows.append(
                    {
                        "client_key": exclusion.client_key,
                        "phone": mask_phone(exclusion.client_key),
                        "code": exclusion.code,
                        "reason": exclusion.reason,
                    }
                )
        for callback in self.callbacks_due.values():
            rows.append(
                {
                    "client_key": callback.client_key,
                    "phone": mask_phone(callback.client_key),
                    "code": "callback_due",
                    "reason": callback.title(today),
                }
            )
        return rows


def _event_values(
    *,
    company_id: Any,
    client_key: Any,
    kind: Any,
    contacted_at: Any,
    channel: Any = "",
    callback_date: Any = None,
    comment: Any = "",
    admin_name: Any = "",
    category: Any = "",
    staff_id: Any = "",
    source: Any = SOURCE_UI,
    release_id: Any = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Проверить поля события и привести их к виду таблицы."""
    company = _normalize_company(company_id)
    key = normalize_client_key(client_key)
    if key is None:
        raise ContactStoreError(
            f"Клиент {mask_phone(client_key)}: телефон не приводится к 11 цифрам."
        )
    name = _text(kind)
    if name not in KINDS:
        raise ContactStoreError(
            f"Неизвестный вид события «{kind}». Допустимо: {', '.join(KINDS)}."
        )
    origin = _text(source) or SOURCE_UI
    if origin not in SOURCES:
        raise ContactStoreError(
            f"Неизвестный источник события «{source}». Допустимо: {', '.join(SOURCES)}."
        )
    day = _normalize_day(contacted_at, field_name="contacted_at")
    due: str | None = None
    if name == KIND_CALLBACK:
        if not _text(callback_date):
            raise ContactStoreError(
                "Для перезвона нужна дата: «Перезвонить клиенту» без даты не сохраняется."
            )
        due = _normalize_day(callback_date, field_name="callback_date")
    stamp = (now or datetime.now()).isoformat(timespec="seconds")
    return {
        "company_id": company,
        "client_key": key,
        "category": _text(category),
        "staff_id": _text(staff_id),
        "contacted_at": day,
        "channel": _text(channel),
        "kind": name,
        "callback_date": due,
        "comment": _text(comment),
        "admin_name": _text(admin_name),
        "source": origin,
        "release_id": _text(release_id),
        "imported_at": stamp,
    }


def _insert(connection: sqlite3.Connection, values: Mapping[str, Any]) -> bool:
    """Вставить событие; `False` — такое событие уже было (защита от дублей)."""
    placeholders = ", ".join("?" for _ in COLUMNS)
    sql = (
        f"INSERT OR IGNORE INTO {TABLE} ({', '.join(COLUMNS)}) "
        f"VALUES ({placeholders})"
    )
    cursor = connection.execute(sql, [values[name] for name in COLUMNS])
    return cursor.rowcount > 0


def record_event(
    *,
    company_id: Any,
    client_key: Any,
    kind: Any,
    contacted_at: Any,
    channel: Any = "",
    callback_date: Any = None,
    comment: Any = "",
    admin_name: Any = "",
    category: Any = "",
    staff_id: Any = "",
    source: Any = SOURCE_UI,
    release_id: Any = "",
    path: Path | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Записать одно событие контакта и вернуть сохранённую строку.

    Дата контакта берётся из отчёта/окна (`contacted_at`), а не из момента
    записи: повторная запись того же события ничего не дублирует (`inserted`
    в результате будет `False`).
    """
    values = _event_values(
        company_id=company_id,
        client_key=client_key,
        kind=kind,
        contacted_at=contacted_at,
        channel=channel,
        callback_date=callback_date,
        comment=comment,
        admin_name=admin_name,
        category=category,
        staff_id=staff_id,
        source=source,
        release_id=release_id,
        now=now,
    )
    target = ensure_schema(path)
    try:
        with _session(target) as connection:
            inserted = _insert(connection, values)
            connection.commit()
    except sqlite3.Error as exc:
        raise ContactStoreError(
            f"Не удалось записать событие клиента {mask_phone(values['client_key'])}: {exc}"
        ) from exc
    return {**values, "inserted": inserted}


def record_events(
    records: Iterable[Mapping[str, Any]],
    *,
    path: Path | str | None = None,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Записать пачку событий одной транзакцией.

    Возвращает `(записано, повторов)`: повторная загрузка того же выпуска
    отчёта ничего не дублирует.
    """
    prepared = [
        _event_values(**dict(record), now=now)
        for record in records
    ]
    target = ensure_schema(path)
    if not prepared:
        return 0, 0
    recorded = 0
    try:
        with _session(target) as connection:
            for values in prepared:
                if _insert(connection, values):
                    recorded += 1
            connection.commit()
    except sqlite3.Error as exc:
        raise ContactStoreError(f"Не удалось записать события контактов: {exc}") from exc
    return recorded, len(prepared) - recorded


def last_contact(
    company_id: Any,
    client_key: Any,
    *,
    scope: str = SCOPE_COMPANY,
    path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Последнее событие «контакт состоялся» по клиенту.

    Учитываются `contacted/booked/rescheduled/callback`: именно они задают
    дату, от которой считается пауза 21 день.
    """
    key = normalize_client_key(client_key)
    if key is None:
        return None
    events = _load_events(company_id, scope=scope, path=path).get(key, [])
    contact = [event for event in events if event.kind in CONTACT_KINDS]
    if not contact:
        return None
    latest = max(contact, key=lambda item: (item.contacted_at, item.id))
    return {
        "client_key": key,
        "kind": latest.kind,
        "contacted_at": latest.contacted_at.isoformat(),
        "channel": latest.channel,
        "comment": latest.comment,
        "callback_date": (
            latest.callback_date.isoformat() if latest.callback_date else None
        ),
    }


def _load_events(
    company_id: Any,
    *,
    scope: str | None = SCOPE_COMPANY,
    path: Path | str | None = None,
) -> dict[str, list[_Event]]:
    """События филиала, сгруппированные по нормализованному ключу клиента."""
    company = _normalize_company(company_id)
    area = _scope(scope)
    target = Path(path) if path is not None else default_store_path()
    if not target.exists():
        return {}
    sql = (
        "SELECT id, client_key, kind, contacted_at, channel, comment,"
        f" callback_date, source FROM {TABLE}"
    )
    params: list[Any] = []
    if area == SCOPE_COMPANY:
        sql += " WHERE company_id = ?"
        params.append(company)
    sql += " ORDER BY contacted_at, id"
    try:
        with _session(target) as connection:
            rows = connection.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        # Таблицы ещё нет: правил нет, очередь собирается как раньше.
        return {}
    except sqlite3.Error as exc:
        raise ContactStoreError(
            f"Не удалось прочитать события контактов {target}: {exc}"
        ) from exc
    grouped: dict[str, list[_Event]] = {}
    for row in rows:
        key = normalize_client_key(row["client_key"]) or str(row["client_key"])
        grouped.setdefault(key, []).append(
            _Event(
                id=int(row["id"]),
                kind=str(row["kind"]),
                contacted_at=_day(str(row["contacted_at"])),
                channel=str(row["channel"] or ""),
                comment=str(row["comment"] or ""),
                callback_date=(
                    _day(str(row["callback_date"]))
                    if row["callback_date"]
                    else None
                ),
                source=str(row["source"] or ""),
            )
        )
    return grouped


# --- правила списка «Кого позвать» ------------------------------------------


def _block_exclusion(key: str, events: list[_Event]) -> Exclusion | None:
    """«Не беспокоить»/отказ: исключаем бессрочно до нового разрешения.

    Спам запрещён: снимает запрет только более новое `contact_allowed`.
    """
    ordered = sorted(events, key=lambda item: (item.contacted_at, item.id))
    latest = None
    for event in ordered:
        if event.kind in BLOCKING_KINDS:
            latest = event
    if latest is None or latest.kind == KIND_CONTACT_ALLOWED:
        return None
    code = (
        KIND_DO_NOT_DISTURB
        if latest.kind == KIND_DO_NOT_DISTURB
        else KIND_REFUSED
    )
    reason = "не беспокоить" if code == KIND_DO_NOT_DISTURB else "клиент отказался"
    return Exclusion(
        client_key=key,
        code=code,
        reason=reason,
        since=latest.contacted_at,
        detail=latest.comment,
    )


def _stay_today_event(events: list[_Event], today: date) -> _Event | None:
    """Ручная отметка «связались» сегодня: карточка живёт до конца дня.

    Учитываются только события из интерфейса (`source='ui'`): импорт отчёта
    закрывает пару сразу. Дата сравнивается с датой контакта, а не с моментом
    клика, — поэтому «сегодня» считается в часовом поясе филиала.
    """
    latest = None
    for event in events:
        if (
            event.kind in CONTACT_KINDS
            and event.source == SOURCE_UI
            and event.contacted_at == today
        ):
            latest = event
    return latest


def _evaluate_client(
    key: str,
    events: list[_Event],
    *,
    today: date,
    cooldown_days: int,
    allow_today_ui: bool = True,
) -> tuple[Exclusion | None, CallbackDue | None, StayToday | None]:
    """Применить правила к одному клиенту.

    Порядок: запрет → перезвон → «связались сегодня» (только ручная отметка)
    → пауза 21 день. Вызывается один раз на клиента, поэтому категория и
    мастер на результат не влияют.
    """
    ordered = sorted(events, key=lambda item: (item.contacted_at, item.id))
    block = _block_exclusion(key, ordered)
    if block is not None:
        return block, None, None
    stay_event = _stay_today_event(ordered, today) if allow_today_ui else None
    callback_index: int | None = None
    for index, event in enumerate(ordered):
        if event.kind == KIND_CALLBACK:
            callback_index = index
    if callback_index is not None:
        callback = ordered[callback_index]
        closed = any(
            event.kind in CALLBACK_CLOSING_KINDS
            for event in ordered[callback_index + 1 :]
        )
        due_day = callback.callback_date
        if not closed and due_day is not None:
            if due_day > today:
                if stay_event is not None:
                    # Перезвон назначен сегодня: карточка живёт до конца дня.
                    return (
                        None,
                        None,
                        StayToday(key, stay_event.channel, stay_event.kind),
                    )
                return (
                    Exclusion(
                        client_key=key,
                        code="callback_waiting",
                        reason=f"ждём перезвона {due_day:%d.%m}",
                        since=due_day,
                        detail=callback.comment,
                    ),
                    None,
                    None,
                )
            # Дата перезвона наступила: клиент возвращается в список,
            # правило 21 дня к нему не применяется.
            return (
                None,
                CallbackDue(
                    client_key=key,
                    callback_date=due_day,
                    comment=callback.comment,
                    channel=callback.channel,
                ),
                None,
            )
    contact = [event for event in ordered if event.kind in CONTACT_KINDS]
    if contact:
        latest = contact[-1]
        if latest.contacted_at > today - timedelta(days=cooldown_days):
            if stay_event is not None:
                return (
                    None,
                    None,
                    StayToday(key, stay_event.channel, stay_event.kind),
                )
            return (
                Exclusion(
                    client_key=key,
                    code="cooldown",
                    reason=(
                        f"связывались {latest.contacted_at:%d.%m} "
                        f"(пауза {cooldown_days} дн.)"
                    ),
                    since=latest.contacted_at,
                    detail=latest.channel,
                ),
                None,
                None,
            )
    return None, None, None


def blocked_clients(
    company_id: Any,
    today: date | None = None,
    *,
    scope: str = SCOPE_COMPANY,
    path: Path | str | None = None,
) -> dict[str, Exclusion]:
    """Кто исключён бессрочно: «Не беспокоить» или отказ.

    Сроков у запрета нет, `today` нужен только для общей сигнатуры правил.
    Снять запрет может лишь более новое событие `contact_allowed`.
    """
    _ = today
    result: dict[str, Exclusion] = {}
    for key, events in _load_events(company_id, scope=scope, path=path).items():
        block = _block_exclusion(key, events)
        if block is not None:
            result[key] = block
    return result


def due_callbacks(
    company_id: Any,
    today: date | None = None,
    *,
    scope: str = SCOPE_COMPANY,
    path: Path | str | None = None,
    cooldown_days: int | None = None,
) -> dict[str, CallbackDue]:
    """Кому пора перезвонить: дата перезвона наступила или прошла.

    Перезвон снимается любым более новым событием клиента (контакт, запись,
    перенос, отказ, «не беспокоить»); `contact_allowed` его не снимает.
    """
    reference = today or date.today()
    days = _cooldown_days(cooldown_days)
    result: dict[str, CallbackDue] = {}
    for key, events in _load_events(company_id, scope=scope, path=path).items():
        exclusion, callback, _stay = _evaluate_client(
            key, events, today=reference, cooldown_days=days
        )
        if exclusion is None and callback is not None:
            result[key] = callback
    return result


def exclusions(
    company_id: Any,
    today: date | None = None,
    *,
    cooldown_days: int | None = None,
    scope: str = SCOPE_COMPANY,
    path: Path | str | None = None,
    allow_today_ui: bool = True,
) -> Exclusions:
    """Единое правило списка «Кого позвать» для филиала.

    По каждому клиенту (категория и мастер не учитываются):
    а) «Не беспокоить»/отказ — исключить бессрочно;
    б) перезвон: дата в будущем — исключить, дата наступила — вернуть в
       список с пометкой (пауза 21 дня не применяется);
    в) контакт менее `cooldown_days` назад — исключить.

    ``allow_today_ui`` — правило «карточка живёт до конца дня»: ручная
    отметка из интерфейса с датой контакта «сегодня» не убирает клиента из
    показа (администратор дополняет доставку и напоминание). Импорт отчёта
    и «Не беспокоить» действуют сразу. В отчёте за день правило выключено:
    файл считает полную паузу 21 день.
    """
    reference = today or date.today()
    days = _cooldown_days(cooldown_days)
    blocked: dict[str, Exclusion] = {}
    waiting: dict[str, Exclusion] = {}
    paused: dict[str, Exclusion] = {}
    due: dict[str, CallbackDue] = {}
    stayed: dict[str, StayToday] = {}
    for key, events in _load_events(company_id, scope=scope, path=path).items():
        exclusion, callback, stay = _evaluate_client(
            key,
            events,
            today=reference,
            cooldown_days=days,
            allow_today_ui=allow_today_ui,
        )
        if callback is not None:
            due[key] = callback
            continue
        if stay is not None:
            stayed[key] = stay
            continue
        if exclusion is None:
            continue
        if exclusion.code in (KIND_DO_NOT_DISTURB, KIND_REFUSED):
            blocked[key] = exclusion
        elif exclusion.code == "callback_waiting":
            waiting[key] = exclusion
        else:
            paused[key] = exclusion
    return Exclusions(
        blocked=blocked,
        callbacks_waiting=waiting,
        paused=paused,
        callbacks_due=due,
        stayed=stayed,
        cooldown_days=days,
    )


# --- импорт ответов администратора из отчёта --------------------------------


@dataclass(frozen=True)
class ImportedEvents:
    """Итог записи ответов отчёта в `contact_events`."""

    recorded: int = 0
    duplicates: int = 0
    unchanged: int = 0
    warnings: tuple[str, ...] = ()
    # Пропущено как повтор прошлого импорта с другой датой контакта и
    # дописано администраторов в такие события.
    legacy_skipped: int = 0
    admin_filled: int = 0


def _action_kind(next_action: Any, do_not_disturb: Any) -> str | None:
    """Вид события по «Следующему действию» администратора."""
    action = _text(next_action).lower()
    if action == ACTION_CALLBACK:
        return KIND_CALLBACK
    if action == "не беспокоить":
        return KIND_DO_NOT_DISTURB
    if action == ACTION_CLIENT_CALLS_BACK:
        # Клиент перезвонит сам: контакт состоялся, пауза 21 день действует.
        return KIND_CONTACTED
    if not action and do_not_disturb is True:
        return KIND_DO_NOT_DISTURB
    return None


def channel_kind(channel: Any) -> str | None:
    """Вид канала касания: «звонок», «сообщение» или ``None``.

    Принимает и код (`call`, `whatsapp`, `telegram`, `whatsapp_telegram`,
    `max`, `sms`), и значение столбца «Канал»; регистр не важен. Пустое или
    неизвестное значение — ``None`` («нет данных»), а не догадка.
    """
    code = _CHANNEL_CODES.get(_text(channel).casefold())
    if code is None:
        return None
    return CHANNEL_KIND_CALL if code == "call" else CHANNEL_KIND_MESSAGE


def _report_row_events(
    row: Mapping[str, Any],
    *,
    work_date: Any,
    release_id: str,
    admin_name: str,
    warnings: list[str],
) -> tuple[list[dict[str, Any]], str | None]:
    """События одной строки отчёта: контакт, перезвон или «не беспокоить».

    Возвращает пару «события, ключ клиента»; пустой список — строка ничего
    не меняет. Дата контакта — `work_date` отчёта (дата окна задачи), а не
    момент импорта, поэтому повторная загрузка не сдвигает паузу.

    Заполненный «Канал» — касание (`contacted`), кроме случая «Перезвонить
    клиенту»: там канал означает только попытку, пишется `callback` с датой,
    пауза 21 день не включается и клиент возвращается в дату перезвона.
    «Клиент перезвонит сам» остаётся контактом и без канала; «Не беспокоить»
    не меняется.
    """
    row_no = _text(row.get("row_no")) or "?"
    raw_key = row.get("client_key")
    key = normalize_client_key(raw_key)
    if key is None:
        warnings.append(
            f"Строка {row_no}: телефон {mask_phone(raw_key)} не распознан — "
            "событие не записано."
        )
        return [], None
    channel = _text(row.get("contact_status"))
    action = _text(row.get("next_action"))
    kind = _action_kind(action, row.get("do_not_disturb"))
    callback_day = row.get("callback_date")
    if kind == KIND_CALLBACK and not _text(callback_day):
        warnings.append(
            f"Строка {row_no}: «Перезвонить клиенту» без даты — перезвон "
            "не записан, нужна дата в «Когда перезвонить»."
        )
        kind = None
    common: dict[str, Any] = {
        "company_id": row.get("company_id"),
        "client_key": key,
        "contacted_at": work_date,
        "channel": channel,
        "comment": _text(row.get("comment")),
        "admin_name": admin_name,
        "category": _text(row.get("category")),
        "staff_id": _text(row.get("staff_id")),
        "source": SOURCE_REPORT,
        "release_id": release_id,
    }
    events: list[dict[str, Any]] = []
    if kind is None:
        if channel:
            events.append({**common, "kind": KIND_CONTACTED})
        return events, key
    if kind == KIND_CALLBACK:
        # «Перезвонить клиенту»: канал — только попытка, контактом не считается.
        events.append(
            {**common, "kind": KIND_CALLBACK, "callback_date": callback_day}
        )
    elif kind == KIND_CONTACTED:
        # «Клиент перезвонит сам»: контакт есть и без канала.
        events.append({**common, "kind": KIND_CONTACTED})
    else:
        events.append({**common, "kind": kind})
    deduped: list[dict[str, Any]] = []
    for event in events:
        if event["kind"] not in [item["kind"] for item in deduped]:
            deduped.append(event)
    return deduped, key


def _skip_legacy_dates(
    events: Sequence[Mapping[str, Any]],
    *,
    path: Path | str | None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Не дублировать события прошлого импорта с другой датой контакта.

    Событие отчёта с тем же филиалом, клиентом, видом и выпуском, но другой
    датой `contacted_at` — след прежней загрузки (тогда датой была дата окна,
    а не дата работы). Второе событие не пишется: у найденного заполняется
    `admin_name`, если он был пуст, иначе строка остаётся как есть.
    Возвращает «оставленные события, пропущено, дописано администраторов».
    """
    releases = sorted(
        {
            _text(event.get("release_id"))
            for event in events
            if _text(event.get("release_id"))
        }
    )
    prepared = [dict(event) for event in events]
    if not releases:
        return prepared, 0, 0
    target = Path(path) if path is not None else default_store_path()
    if not target.exists():
        return prepared, 0, 0
    target = ensure_schema(target)
    placeholders = ", ".join("?" for _ in releases)
    sql = (
        "SELECT id, company_id, client_key, kind, release_id, admin_name,"
        f" contacted_at FROM {TABLE} WHERE source = ?"
        f" AND release_id IN ({placeholders})"
    )
    try:
        with _session(target) as connection:
            stored = connection.execute(sql, [SOURCE_REPORT, *releases]).fetchall()
    except sqlite3.Error as exc:
        raise ContactStoreError(
            f"Не удалось проверить события прошлого импорта: {exc}"
        ) from exc
    known: dict[tuple[str, str, str, str], dict[str, dict[str, Any]]] = {}
    for row in stored:
        key = (
            str(row["company_id"]),
            str(row["client_key"]),
            str(row["kind"]),
            str(row["release_id"]),
        )
        known.setdefault(key, {})[str(row["contacted_at"])] = dict(row)
    kept: list[dict[str, Any]] = []
    filled: list[tuple[int, str]] = []
    skipped = 0
    for event in prepared:
        key = (
            _text(event.get("company_id")),
            _text(event.get("client_key")),
            _text(event.get("kind")),
            _text(event.get("release_id")),
        )
        dates = known.get(key) or {}
        if not dates or _text(event.get("contacted_at")) in dates:
            kept.append(event)
            continue
        skipped += 1
        admin = _text(event.get("admin_name"))
        if not admin:
            continue
        empty = next(
            (row for row in dates.values() if not _text(row.get("admin_name"))),
            None,
        )
        if empty is not None and int(empty["id"]) not in {
            row_id for row_id, _name in filled
        }:
            filled.append((int(empty["id"]), admin))
    if filled:
        try:
            with _session(target) as connection:
                for row_id, admin in filled:
                    connection.execute(
                        f"UPDATE {TABLE} SET admin_name = ? WHERE id = ?",
                        [admin, row_id],
                    )
                connection.commit()
        except sqlite3.Error as exc:
            raise ContactStoreError(
                "Не удалось дописать администратора в события прошлого "
                f"импорта: {exc}"
            ) from exc
    return kept, skipped, len(filled)


def import_report_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    work_date: Any,
    release_id: Any = "",
    admin_name: Any = "",
    known_client_keys: Iterable[Any] | None = None,
    path: Path | str | None = None,
    now: datetime | None = None,
) -> ImportedEvents:
    """Применить ответы администратора отчёта к `contact_events`.

    Непустой «Канал» и «Клиент перезвонит сам» — контакт (пауза 21 день);
    «Перезвонить клиенту» + дата — перезвон, даже если «Канал» заполнен: это
    попытка, а не касание (без даты строка отклоняется с предупреждением);
    «Не беспокоить» — бессрочный запрет. Пустая ячейка ничего не меняет.
    Всё пишется одной транзакцией, повторная загрузка того же `release_id`
    дублей не создаёт.
    """
    day = _normalize_day(work_date, field_name="work_date")
    release = _text(release_id)
    admin = _text(admin_name)
    known: set[str] | None = None
    if known_client_keys is not None:
        known = {
            key
            for key in (normalize_client_key(item) for item in known_client_keys)
            if key is not None
        }
    warnings: list[str] = []
    prepared: list[dict[str, Any]] = []
    unchanged = 0
    for row in rows:
        events, key = _report_row_events(
            row,
            work_date=day,
            release_id=release,
            admin_name=admin,
            warnings=warnings,
        )
        if key is None:
            continue
        if not events:
            unchanged += 1
            continue
        if known is not None and key not in known:
            warnings.append(
                f"Строка {_text(row.get('row_no')) or '?'}: клиент "
                f"{mask_phone(key)} не найден в очереди — событие записано, "
                "проверьте номер."
            )
        prepared.extend(events)
    prepared, legacy_skipped, admin_filled = _skip_legacy_dates(
        prepared, path=path
    )
    if legacy_skipped:
        warnings.append(
            "Событие прошлого импорта с другой датой контакта: пропущено "
            f"{legacy_skipped}, администратор дописан в {admin_filled}."
        )
    recorded, duplicates = record_events(prepared, path=path, now=now)
    return ImportedEvents(
        recorded=recorded,
        duplicates=duplicates,
        unchanged=unchanged,
        warnings=tuple(warnings),
        legacy_skipped=legacy_skipped,
        admin_filled=admin_filled,
    )


def clear_events(
    company_id: Any,
    client_key: Any,
    *,
    contacted_at: Any,
    kinds: Iterable[str] | None = None,
    source: str | None = SOURCE_UI,
    path: Path | str | None = None,
) -> int:
    """Снять события клиента за дату: отмена действия в интерфейсе.

    Удаляются только события указанного источника (`ui` по умолчанию), поэтому
    отмена ручной отметки не стирает импорт отчёта.
    """
    company = _normalize_company(company_id)
    key = normalize_client_key(client_key)
    if key is None:
        return 0
    day = _normalize_day(contacted_at, field_name="contacted_at")
    target = Path(path) if path is not None else default_store_path()
    if not target.exists():
        return 0
    clauses = ["company_id = ?", "client_key = ?", "contacted_at = ?"]
    params: list[Any] = [company, key, day]
    names = [str(kind) for kind in (kinds or ()) if str(kind)]
    if names:
        clauses.append(f"kind IN ({', '.join('?' for _ in names)})")
        params.extend(names)
    if _text(source):
        clauses.append("source = ?")
        params.append(_text(source))
    sql = f"DELETE FROM {TABLE} WHERE " + " AND ".join(clauses)
    try:
        with _session(target) as connection:
            cursor = connection.execute(sql, params)
            connection.commit()
    except sqlite3.Error as exc:
        raise ContactStoreError(f"Не удалось снять события контакта: {exc}") from exc
    return int(cursor.rowcount or 0)


def clear_report_events(
    company_id: Any,
    client_keys: Iterable[Any],
    *,
    work_date: Any,
    release_id: Any = "",
    path: Path | str | None = None,
) -> int:
    """Снять ответы отчёта по слову «УДАЛИТЬ» в комментарии.

    Удаляются только события этого выпуска за эту дату: ручные отметки из
    дашборда и прошлые выпуски остаются.
    """
    company = _normalize_company(company_id)
    day = _normalize_day(work_date, field_name="work_date")
    keys = [
        key
        for key in (normalize_client_key(item) for item in client_keys)
        if key is not None
    ]
    if not keys:
        return 0
    target = Path(path) if path is not None else default_store_path()
    if not target.exists():
        return 0
    placeholders = ", ".join("?" for _ in keys)
    sql = (
        f"DELETE FROM {TABLE} WHERE company_id = ? AND contacted_at = ?"
        f" AND source = ? AND release_id = ? AND client_key IN ({placeholders})"
    )
    params: list[Any] = [company, day, SOURCE_REPORT, _text(release_id), *keys]
    try:
        with _session(target) as connection:
            cursor = connection.execute(sql, params)
            connection.commit()
    except sqlite3.Error as exc:
        raise ContactStoreError(f"Не удалось снять события отчёта: {exc}") from exc
    return int(cursor.rowcount or 0)
