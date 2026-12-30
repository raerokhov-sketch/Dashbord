"""Локальная история визитов клиентов по всем доступным филиалам.

Источник записей — уже используемая загрузка `dashboard/yclients_data.py`
(`/records/{company_id}` со строгой пагинацией). Второго API-клиента нет.
Список филиалов приходит из `GET /companies?my=1` тем же `user_token`.

Хранятся только поля, нужные для сверки визитов: филиал (`company_id`),
`record_id`, `client_id`, мастер, дата/время, услуги с количеством и статус.
Телефоны, переписки и имена клиентов не сохраняются.

Для отчёта по администраторам рядом хранятся момент создания записи
(`created_at` из `create_date`), автор записи (`created_user_id`), сумма записи
(`cost`), сумма к оплате (`cost_to_pay`) и флаг удаления (`deleted`). Момент
создания, автор, `cost_to_pay` и флаг — сырые значения ответа API без
пересчёта; отсутствующее поле остаётся `NULL` («нет данных»), а не нулём.
`GET /records` не отдаёт денег на уровне записи (ключа `cost` в ответе нет),
деньги лежат только в `services[]`, поэтому `cost` считается тем же правилом,
что и в «Сводке» (`records_check._record_amount`): поле записи (`cost`,
`amount`, `total_cost`), иначе сумма по услугам (`cost_to_pay`, а если его нет —
`cost`). Запись без денег и без услуг с деньгами — `NULL`, не ноль.

Ключ записи — строго «`company_id` + `record_id`»: одинаковый `record_id`
в разных филиалах — разные записи. Повторная загрузка обновляет строку и
подхватывает изменение статуса, дублей не создаёт.

Визитом считается только запись с `attendance = 1` по существующему
сопоставлению `ATTENDANCE_TITLES`. Отмены и неявки остаются в локальной
таблице для отслеживания изменений статуса, но в аналитику не попадают.
Записи технического мастера «Предварительная запись» сохраняются как есть и
исключаются только из аналитической выборки.

Загрузка идёт последовательно по филиалам, и каждый филиал сохраняется
сразу после завершения своих страниц. Ошибка одного филиала не отменяет
остальные и не помечает общую загрузку полной.

Список клиентов читается страницами (`client_list`) через SQL
`LIMIT`/`OFFSET` с поиском по `client_key`: весь список клиентов в память
и в интерфейс не поднимается.

`data_version` (таблица `visit_history_state`) увеличивается только тогда,
когда история действительно записана: сохранённая страница, полная загрузка
филиала или завершение постраничной загрузки. Неудачная попытка версию не
меняет, поэтому кэш интерфейса, привязанный к версии, остаётся валидным.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from dashboard.analytics import _date_time, _service_amount, _service_rows
from dashboard.branch_settings import default_branch_settings_path
from dashboard.records_check import (
    _money,
    _record_amount,
    _record_status,
    technical_staff_ids,
)
from dashboard.service_timings import normalize_identifier


VISITED_ATTENDANCE = 1
# Активная будущая запись по существующим подписям `ATTENDANCE_TITLES`:
# 0 — «Ожидание», 2 — «Подтверждена». Визитом такие записи не считаются.
FUTURE_ATTENDANCE = (0, 2)
# «Неявка/отмена»: такая запись клиента не занимает и будущей не считается.
CANCELLED_ATTENDANCE = -1
# Горизонт будущих записей: 30 календарных дней вперёд от текущей даты.
# Записи дальше горизонта не считаются будущими.
FUTURE_BOOKING_HORIZON_DAYS = 30
STATUS_COMPLETE = "complete"
STATUS_PARTIAL = "partial"
STATUS_ERROR = "error"

# Метка «все доступные филиалы» для сводок и фильтра в интерфейсе.
ALL_COMPANIES = "*"

# Пометка объединения по телефону при разных именах клиентов.
NEEDS_REVIEW = "требует проверки"

# Часовой пояс данных YCLIENTS: используется для сравнения «сейчас» и записей.
DEFAULT_TZ = timezone(timedelta(hours=3))

# Постраничный список клиентов: размер страницы и порядок выдачи.
DEFAULT_CLIENT_PAGE_SIZE = 50
MAX_CLIENT_PAGE_SIZE = 200
ORDER_RECENCY = "recency"
ORDER_KEY = "key"
CLIENT_ORDERS = (ORDER_RECENCY, ORDER_KEY)

# Ключ строки в `visit_history_state` с версией записанной истории.
DATA_VERSION_KEY = "data_version"

# Сколько визитов делают клиента регулярным (совпадает с `ClientPeriodicity`).
REGULAR_VISITS = 3


def normalize_client_key(value: Any) -> str | None:
    """Ключ клиента для объединения визитов между филиалами — 11 цифр.

    ``+79163114859``, ``79163114859``, ``89163114859``,
    ``+7 (916) 311-48-59`` и ``8 (916) 311-48-59`` дают ``79163114859``.
    Значение без цифр считается отсутствующим телефоном: такие записи
    не объединяются.
    """
    if value is None or isinstance(value, bool):
        return None
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if not digits:
        return None
    if len(digits) == 11 and digits[0] in "78":
        return "7" + digits[1:]
    if len(digits) == 10:
        return "7" + digits
    return None

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS visit_history_records (
        company_id TEXT NOT NULL,
        record_id TEXT NOT NULL,
        company_title TEXT NOT NULL DEFAULT '',
        client_id TEXT,
        client_key TEXT,
        client_name TEXT NOT NULL DEFAULT '',
        staff_id TEXT,
        staff_name TEXT NOT NULL,
        starts_at TEXT NOT NULL,
        starts_date TEXT NOT NULL,
        attendance INTEGER,
        status TEXT NOT NULL,
        services TEXT NOT NULL,
        is_technical INTEGER NOT NULL DEFAULT 0,
        created_at TEXT,
        created_user_id INTEGER,
        cost REAL,
        cost_to_pay REAL,
        deleted INTEGER,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (company_id, record_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS visit_history_coverage (
        company_id TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        status TEXT NOT NULL,
        company_title TEXT NOT NULL DEFAULT '',
        fetched_count INTEGER NOT NULL DEFAULT 0,
        stored_count INTEGER NOT NULL DEFAULT 0,
        technical_excluded INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (company_id, start_date, end_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS visit_history_companies (
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        company_id TEXT NOT NULL,
        company_title TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (start_date, end_date, company_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS visit_history_records_period
    ON visit_history_records (company_id, starts_date)
    """,
    """
    CREATE INDEX IF NOT EXISTS visit_history_records_client
    ON visit_history_records (client_id, starts_date)
    """,
    """
    CREATE INDEX IF NOT EXISTS visit_history_records_client_key
    ON visit_history_records (client_key, starts_date)
    """,
    """
    CREATE INDEX IF NOT EXISTS visit_history_records_client_key_all
    ON visit_history_records (client_key, starts_date, company_id, record_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS visit_history_records_client_key_cover
    ON visit_history_records
       (client_key, starts_date, attendance, is_technical)
    """,
    """
    CREATE TABLE IF NOT EXISTS visit_history_state (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
)


class VisitHistoryError(Exception):
    """История визитов не загружена или локальное хранилище недоступно."""


@dataclass(frozen=True)
class VisitHistorySync:
    """Итог загрузки одного филиала за выбранный период."""

    company_id: str
    start_date: date
    end_date: date
    status: str
    fetched_count: int
    stored_count: int
    technical_excluded: int
    updated_at: str
    company_title: str = ""
    error: str | None = None

    @property
    def complete(self) -> bool:
        return self.status == STATUS_COMPLETE


@dataclass(frozen=True)
class BranchLoad:
    """Состояние загрузки одного филиала для отображения прогресса."""

    company_id: str
    company_title: str
    rows: int = 0
    status: str | None = None
    error: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True)
class AllBranchesSync:
    """Итог последовательной загрузки всех доступных филиалов."""

    start_date: date
    end_date: date
    branches: tuple[VisitHistorySync, ...] = ()
    interrupted: str | None = None
    updated_at: str = ""

    @property
    def complete(self) -> bool:
        return bool(self.branches) and all(
            branch.complete for branch in self.branches
        )

    @property
    def loaded_companies(self) -> tuple[str, ...]:
        return tuple(branch.company_id for branch in self.branches)

    @property
    def failed_companies(self) -> tuple[str, ...]:
        return tuple(
            branch.company_id for branch in self.branches if not branch.complete
        )

    @property
    def total_fetched(self) -> int:
        return sum(branch.fetched_count for branch in self.branches)

    @property
    def total_stored(self) -> int:
        return sum(branch.stored_count for branch in self.branches)


@dataclass(frozen=True)
class VisitSummary:
    """Сводка состоявшихся визитов; `company_id` = `ALL_COMPANIES` — все филиалы."""

    company_id: str
    start_date: date
    end_date: date
    visit_count: int
    client_count: int
    technical_excluded: int
    coverage_status: str | None
    updated_at: str | None
    loaded_companies: tuple[str, ...] = ()
    failed_companies: tuple[str, ...] = ()
    clients_without_phone: int = 0

    @property
    def complete(self) -> bool:
        return self.coverage_status == STATUS_COMPLETE


@dataclass(frozen=True)
class ClientGroup:
    """Клиент, объединённый по нормализованному телефону между филиалами."""

    client_key: str
    visit_count: int
    client_ids: tuple[str, ...] = ()
    company_ids: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    review_status: str = ""
    last_visit: str | None = None
    has_future_booking: bool = False

    @property
    def needs_review(self) -> bool:
        return self.review_status == NEEDS_REVIEW

    @property
    def client_id(self) -> str:
        """Первый `client_id` — только для отображения, не для объединения."""
        return self.client_ids[0] if self.client_ids else ""

    @property
    def client_name(self) -> str:
        return " / ".join(name for name in self.names if name)


@dataclass(frozen=True)
class ClientPage:
    """Одна страница списка клиентов из SQL (`LIMIT`/`OFFSET`)."""

    clients: tuple[ClientGroup, ...] = ()
    total: int = 0
    limit: int = DEFAULT_CLIENT_PAGE_SIZE
    offset: int = 0
    search: str = ""

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.clients) < self.total


def _split_values(value: Any) -> tuple[str, ...]:
    """Разобрать результат `GROUP_CONCAT` в отсортированный кортеж."""
    if value is None:
        return ()
    parts = {str(item).strip() for item in str(value).split(",")}
    parts.discard("")
    return tuple(sorted(parts))


def _review_status(
    names: tuple[str, ...],
    client_ids: tuple[str, ...],
) -> str:
    """«требует проверки» при разных именах или разных `client_id`."""
    distinct_names = {name.casefold() for name in names if name.strip()}
    if len(distinct_names) > 1:
        return NEEDS_REVIEW
    return ""


@dataclass(frozen=True)
class ClientVisit:
    company_id: str
    company_title: str
    record_id: str
    client_id: str
    client_key: str | None
    client_name: str
    staff_id: str | None
    staff_name: str
    starts_at: str
    status: str
    services: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    # Код посещаемости для будущих записей: 0 — «Ожидание», 2 — «Подтверждена».
    # ``None`` у состоявшихся визитов и там, где код не запрашивался.
    future_attendance: int | None = None


def _record_staff(record: dict[str, Any]) -> tuple[str | None, str]:
    staff = record.get("staff")
    staff = staff if isinstance(staff, dict) else {}
    raw_staff_id = record.get("staff_id")
    if raw_staff_id is None:
        raw_staff_id = staff.get("id")
    return (
        normalize_identifier(raw_staff_id),
        str(staff.get("name") or record.get("staff_name") or "Мастер"),
    )


def _service_details(record: dict[str, Any]) -> list[dict[str, Any]]:
    services: list[dict[str, Any]] = []
    for service in _service_rows(record):
        raw_service_id = service.get("id")
        if raw_service_id is None:
            raw_service_id = service.get("service_id")
        services.append(
            {
                "service_id": normalize_identifier(raw_service_id),
                "name": str(service.get("title") or service.get("name") or "Услуга"),
                "amount": _service_amount(service),
            }
        )
    return services


def _record_cost(record: dict[str, Any]) -> float | None:
    """Сумма записи для отчёта: то же правило, что и в «Сводке».

    ``GET /records`` отдаёт деньги только внутри ``services[]`` (``cost_to_pay``,
    ``cost``), поэтому сумма записи — поле записи, если API его вернул, иначе
    сумма по услугам. Запись без денег и без услуг с деньгами — ``None``
    («нет данных»), а не ноль.
    """
    return _record_amount(record, _service_rows(record))


def _created_at(record: dict[str, Any]) -> str | None:
    """Момент создания записи (`create_date`) в ISO; нет поля — ``None``.

    Значение сохраняется как пришло от API, без пересчёта: распознанная дата
    приводится к ISO (`2026-12-12T19:27:41+03:00`), нераспознанный текст
    остаётся текстом, чтобы не терять данные. Отсутствие поля — «нет данных»,
    а не выдуманное значение.
    """
    text = str(record.get("create_date") or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).isoformat()
    except ValueError:
        return text


def _integer_or_none(value: Any) -> int | None:
    """Целое из сырого поля; ``0`` — значимое значение, а не «нет данных»."""
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _deleted_flag(record: dict[str, Any]) -> int | None:
    """Флаг удаления 0/1; поля нет в ответе — «нет данных» (``None``)."""
    if "deleted" not in record and "is_deleted" not in record:
        return None
    value = record.get("deleted", record.get("is_deleted"))
    text = str(value).strip().lower()
    if value is True or text in {"1", "true", "yes"}:
        return 1
    if value is False or value is None or text in {"", "0", "false", "no"}:
        return 0
    return None


def normalize_visit_record(
    record: dict[str, Any],
    company_id: str,
    *,
    staff: Iterable[dict[str, Any]] = (),
    company_title: str = "",
) -> dict[str, Any] | None:
    """Нормализовать запись журнала. ``None`` — нет корректного ID или даты."""
    if not isinstance(record, dict):
        return None
    starts_at = _date_time(record)
    raw_record_id = record.get("id")
    if raw_record_id is None:
        raw_record_id = record.get("record_id")
    record_id = normalize_identifier(raw_record_id)
    if starts_at is None or record_id is None:
        return None

    client = record.get("client")
    client = client if isinstance(client, dict) else {}
    raw_client_id = client.get("id")
    if raw_client_id is None:
        raw_client_id = record.get("client_id")
    client_id = normalize_identifier(raw_client_id)
    # Телефон нужен только как ключ объединения; сам номер не сохраняется.
    client_key = normalize_client_key(
        client.get("phone") or record.get("client_phone") or record.get("phone")
    )
    client_name = " ".join(
        str(
            client.get("name")
            or client.get("display_name")
            or record.get("client_name")
            or ""
        ).split()
    )

    staff_id, staff_name = _record_staff(record)
    raw_attendance = record.get("attendance")
    if isinstance(raw_attendance, bool) or raw_attendance is None:
        attendance = None
    else:
        try:
            attendance = int(raw_attendance)
        except (TypeError, ValueError):
            attendance = None

    return {
        "company_id": company_id,
        "company_title": company_title,
        "record_id": record_id,
        "client_id": client_id,
                "client_key": client_key,
                "client_name": client_name,
                "staff_id": staff_id,
        "staff_name": staff_name,
        "starts_at": starts_at.isoformat(),
        "starts_date": starts_at.date().isoformat(),
        "attendance": attendance,
        "status": _record_status(record),
        "services": _service_details(record),
        "is_technical": staff_id is not None
        and staff_id in technical_staff_ids(staff),
        # Сырые значения момента создания записи, автора, `cost_to_pay` и флага:
        # без пересчёта, отсутствующее поле — NULL, а не ноль. Сумма записи
        # `cost` считается из `services[]`, если API не вернул поле записи.
        "created_at": _created_at(record),
        "created_user_id": _integer_or_none(record.get("created_user_id")),
        "cost": _record_cost(record),
        "cost_to_pay": _money(record.get("cost_to_pay")),
        "deleted": _deleted_flag(record),
    }


def _is_visit(row: sqlite3.Row | dict[str, Any]) -> bool:
    return (
        row["attendance"] == VISITED_ATTENDANCE
        and not bool(row["is_technical"])
    )


def _parse_services(payload: Any) -> tuple[dict[str, Any], ...]:
    try:
        values = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError) as exc:
        raise VisitHistoryError("Список услуг в локальной истории повреждён.") from exc
    if not isinstance(values, list):
        raise VisitHistoryError("Список услуг в локальной истории повреждён.")
    return tuple(dict(item) for item in values if isinstance(item, dict))


def _company_scope(company_id: str | int | None) -> str | None:
    """Нормализовать фильтр филиала; ``None``/``*`` — все филиалы."""
    if company_id is None:
        return None
    text = str(company_id).strip()
    if text in ("", ALL_COMPANIES):
        return None
    return normalize_identifier(text)


def _company_filter(
    company_id: str | int | None,
    *,
    alias: str = "",
) -> tuple[str, tuple[str, ...]]:
    """SQL-фрагмент фильтра по филиалу и его параметры."""
    scope = _company_scope(company_id)
    if scope is None:
        return "", ()
    prefix = f"{alias}." if alias else ""
    return f" AND {prefix}company_id = ?", (scope,)


def _normalize_search(search: str | None) -> str:
    """Оставить в поиске только цифры ключа телефона."""
    return "".join(ch for ch in str(search or "") if ch.isdigit())


def _like_pattern(search: str) -> str:
    return f"%{search}%"


def _reference_timestamp(value: date | datetime | None) -> tuple[str, str]:
    """Момент сравнения для поиска будущих записей: ``(дата, момент)``.

    ``datetime`` используется как есть, ``date`` — как начало этого дня в
    часовом поясе данных YCLIENTS; без значения берётся текущий момент.
    Первое значение — граница ``starts_date`` для индекса, второе — точный
    момент для ``datetime(starts_at)``.
    """
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime.combine(value, time.min, tzinfo=DEFAULT_TZ)
    else:
        moment = datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=DEFAULT_TZ)
    local = moment.astimezone(DEFAULT_TZ)
    return (
        local.date().isoformat(),
        moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )


def _horizon_date(
    today: date | datetime | None,
    horizon_days: int = FUTURE_BOOKING_HORIZON_DAYS,
) -> str:
    """Последний день горизонта будущих записей в часовом поясе данных."""
    reference_date, _ = _reference_timestamp(today)
    first_day = date.fromisoformat(reference_date)
    return (first_day + timedelta(days=horizon_days)).isoformat()


def _future_keys_cte() -> str:
    """CTE клиентов, у которых есть активная будущая запись.

    Будущая запись — ``attendance`` из `FUTURE_ATTENDANCE` («Ожидание»,
    «Подтверждена»), время которой ещё не наступило и которая попадает в
    горизонт `FUTURE_BOOKING_HORIZON_DAYS` дней вперёд. Состоявшийся визит
    будущей записью не считается, запись без известного времени и запись
    дальше горизонта в будущее не попадают.

    Сравнение идёт по ``datetime(starts_at)``, чтобы не зависеть от часового
    пояса в строке. Индекс по одной дате такое сравнение не использует,
    поэтому добавлены точные условия ``starts_date >= сегодня`` и
    ``starts_date <= последний день горизонта``: они сужают выборку по
    индексу и не меняют результат.
    """
    attendance = ", ".join(str(code) for code in FUTURE_ATTENDANCE)
    return (
        "WITH future AS ("
        " SELECT DISTINCT client_key FROM visit_history_records"
        " WHERE attendance IN (" + attendance + ") AND is_technical = 0"
        " AND starts_date >= ? AND starts_date <= ?"
        " AND client_key IS NOT NULL AND client_key <> ''"
        " AND datetime(starts_at) > datetime(?)"
        " AND client_key LIKE ?)"
    )


def _client_order_clause(order: str, *, alias: str = "") -> str:
    """Порядок страницы.

    ``ORDER_RECENCY`` повторяет правило `sort_by_recency`: сначала клиенты без
    будущей записи, приходившие регулярно; внутри группы — по возрастанию
    даты последнего визита (давно не приходившие первыми). ``ORDER_KEY`` —
    по ключу телефона.
    """
    prefix = f"{alias}." if alias else ""
    if order == ORDER_KEY:
        return f" ORDER BY {prefix}client_key"
    return (
        " ORDER BY"
        " CASE WHEN has_future > 0 THEN 2"
        f" WHEN visit_count >= {REGULAR_VISITS} THEN 0 ELSE 1 END,"
        " CASE WHEN has_future > 0 THEN NULL ELSE last_visit END,"
        f" {prefix}client_key"
    )


class VisitHistoryStore:
    """Хранилище визитов: одна строка на `company_id` + `record_id`."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else default_branch_settings_path()

    @property
    def path(self) -> Path:
        return self._path

    def initialize(self) -> None:
        with self._session():
            pass

    # --- версия данных ----------------------------------------------------

    def data_version(self) -> int:
        """Версия записанной истории; меняется только при успешной записи."""
        with self._session() as connection:
            return self._read_data_version(connection)

    @staticmethod
    def _read_data_version(connection: sqlite3.Connection) -> int:
        row = connection.execute(
            "SELECT value FROM visit_history_state WHERE key = ?",
            (DATA_VERSION_KEY,),
        ).fetchone()
        try:
            return int(row["value"]) if row is not None else 0
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _bump_data_version(cls, connection: sqlite3.Connection) -> int:
        """Увеличить версию; вызывается только после реальной записи строк."""
        version = cls._read_data_version(connection) + 1
        connection.execute(
            "INSERT INTO visit_history_state (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (DATA_VERSION_KEY, str(version)),
        )
        return version

    # --- запись -----------------------------------------------------------

    def apply_load(
        self,
        company_id: str,
        records: list[dict[str, Any]],
        start_date: date,
        end_date: date,
        *,
        fetched_count: int,
        technical_excluded: int,
        updated_at: str,
        company_title: str = "",
    ) -> VisitHistorySync:
        """Записать полную загрузку филиала: upsert и отметка полноты периода."""
        with self._session() as connection:
            self._upsert_records(connection, records, updated_at=updated_at)
            self._save_coverage(
                connection,
                company_id,
                start_date,
                end_date,
                status=STATUS_COMPLETE,
                company_title=company_title,
                fetched_count=fetched_count,
                stored_count=len(records),
                technical_excluded=technical_excluded,
                error=None,
                updated_at=updated_at,
            )
            self._bump_data_version(connection)
        return VisitHistorySync(
            company_id=company_id,
            company_title=company_title,
            start_date=start_date,
            end_date=end_date,
            status=STATUS_COMPLETE,
            fetched_count=fetched_count,
            stored_count=len(records),
            technical_excluded=technical_excluded,
            updated_at=updated_at,
        )

    def apply_page(
        self,
        company_id: str,
        records: list[dict[str, Any]],
        start_date: date,
        end_date: date,
        *,
        company_title: str = "",
        updated_at: str,
    ) -> int:
        """Сохранить одну страницу филиала, не помечая период полным.

        Каждая страница сохраняется отдельно, поэтому прерванная загрузка
        оставляет уже полученные записи, но период остаётся неполным.
        """
        if not records:
            return 0
        with self._session() as connection:
            self._upsert_records(connection, records, updated_at=updated_at)
            self._save_coverage(
                connection,
                company_id,
                start_date,
                end_date,
                status=STATUS_PARTIAL,
                company_title=company_title,
                fetched_count=len(records),
                stored_count=len(records),
                technical_excluded=0,
                error="Загрузка не завершена: сохранена только часть страниц.",
                updated_at=updated_at,
            )
            self._bump_data_version(connection)
        return len(records)

    def complete_load(
        self,
        company_id: str,
        start_date: date,
        end_date: date,
        *,
        fetched_count: int,
        stored_count: int,
        technical_excluded: int,
        updated_at: str,
        company_title: str = "",
    ) -> VisitHistorySync:
        """Пометить период полным после того, как сохранены все страницы.

        Версия данных увеличивается только при реально завершённой загрузке:
        пустая и неудавшаяся загрузка кэш интерфейса не сбрасывает.
        """
        with self._session() as connection:
            self._save_coverage(
                connection,
                company_id,
                start_date,
                end_date,
                status=STATUS_COMPLETE,
                company_title=company_title,
                fetched_count=fetched_count,
                stored_count=stored_count,
                technical_excluded=technical_excluded,
                error=None,
                updated_at=updated_at,
            )
            self._bump_data_version(connection)
        return VisitHistorySync(
            company_id=company_id,
            company_title=company_title,
            start_date=start_date,
            end_date=end_date,
            status=STATUS_COMPLETE,
            fetched_count=fetched_count,
            stored_count=stored_count,
            technical_excluded=technical_excluded,
            updated_at=updated_at,
        )

    def record_failure(
        self,
        company_id: str,
        start_date: date,
        end_date: date,
        *,
        status: str,
        fetched_count: int,
        error: str,
        updated_at: str,
        company_title: str = "",
        stored_count: int = 0,
    ) -> VisitHistorySync:
        """Отметить неудачную/частичную загрузку, не удаляя записи."""
        with self._session() as connection:
            self._save_coverage(
                connection,
                company_id,
                start_date,
                end_date,
                status=status,
                company_title=company_title,
                fetched_count=fetched_count,
                stored_count=stored_count,
                technical_excluded=0,
                error=error,
                updated_at=updated_at,
            )
        return VisitHistorySync(
            company_id=company_id,
            company_title=company_title,
            start_date=start_date,
            end_date=end_date,
            status=status,
            fetched_count=fetched_count,
            stored_count=stored_count,
            technical_excluded=0,
            updated_at=updated_at,
            error=error,
        )

    @staticmethod
    def _upsert_records(
        connection: sqlite3.Connection,
        records: Iterable[dict[str, Any]],
        *,
        updated_at: str,
    ) -> None:
        for record in records:
            connection.execute(
                "INSERT INTO visit_history_records (company_id, record_id,"
                                " company_title, client_id, client_key, client_name,"
                                " staff_id, staff_name, starts_at,"
                                " starts_date, attendance, status, services, is_technical,"
                                " created_at, created_user_id, cost, cost_to_pay,"
                                " deleted,"
                                " updated_at)"
                                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
                                " ?, ?, ?, ?, ?, ?)"
                                " ON CONFLICT(company_id, record_id) DO UPDATE SET"
                                " company_title = excluded.company_title,"
                                " client_id = excluded.client_id,"
                                " client_key = excluded.client_key,"
                                " client_name = excluded.client_name,"
                                " staff_id = excluded.staff_id,"
                                " staff_name = excluded.staff_name,"
                                " starts_at = excluded.starts_at,"
                                " starts_date = excluded.starts_date,"
                                " attendance = excluded.attendance,"
                                " status = excluded.status,"
                                " services = excluded.services,"
                                " is_technical = excluded.is_technical,"
                                # Новые поля не затирают уже известные значения,
                                # если API их не прислал: старая строка
                                # дозаполняется при перезагрузке истории.
                                " created_at = COALESCE(excluded.created_at,"
                                " visit_history_records.created_at),"
                                " created_user_id = COALESCE(excluded.created_user_id,"
                                " visit_history_records.created_user_id),"
                                " cost = COALESCE(excluded.cost,"
                                " visit_history_records.cost),"
                                " cost_to_pay = COALESCE(excluded.cost_to_pay,"
                                " visit_history_records.cost_to_pay),"
                                " deleted = COALESCE(excluded.deleted,"
                                " visit_history_records.deleted),"
                                " updated_at = excluded.updated_at",
                                (
                                    record["company_id"],
                                    record["record_id"],
                                    str(record.get("company_title") or ""),
                                    record["client_id"],
                                    record.get("client_key"),
                                    str(record.get("client_name") or ""),
                                    record["staff_id"],
                    record["staff_name"],
                    record["starts_at"],
                    record["starts_date"],
                    record["attendance"],
                    record["status"],
                    json.dumps(
                        record["services"],
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    int(bool(record["is_technical"])),
                    record.get("created_at"),
                    record.get("created_user_id"),
                    record.get("cost"),
                    record.get("cost_to_pay"),
                    record.get("deleted"),
                    updated_at,
                ),
            )

    # --- чтение -----------------------------------------------------------

    def coverage(
        self,
        company_id: str | int,
        start_date: date,
        end_date: date,
    ) -> sqlite3.Row | None:
        company_key = normalize_identifier(company_id)
        if company_key is None:
            raise VisitHistoryError("Не задан корректный ID филиала.")
        with self._session() as connection:
            return connection.execute(
                "SELECT company_id, company_title, start_date, end_date, status,"
                " fetched_count, stored_count, technical_excluded, error,"
                " updated_at"
                " FROM visit_history_coverage"
                " WHERE company_id = ? AND start_date = ? AND end_date = ?",
                (company_key, start_date.isoformat(), end_date.isoformat()),
            ).fetchone()

    def latest_coverage(self, company_id: str | int) -> sqlite3.Row | None:
        """Последняя запись о загрузке истории филиала.

        Период у этой записи может отличаться от периода текущего запуска,
        поэтому свежесть проверяется по самому свежему `updated_at`, а не по
        точному совпадению дат: иначе история, загруженная вчера на 18 месяцев
        вперёд, считалась бы отсутствующей уже на следующий день.
        """
        company_key = normalize_identifier(company_id)
        if company_key is None:
            raise VisitHistoryError("Не задан корректный ID филиала.")
        with self._session() as connection:
            return connection.execute(
                "SELECT company_id, company_title, start_date, end_date, status,"
                " fetched_count, stored_count, technical_excluded, error,"
                " updated_at"
                " FROM visit_history_coverage"
                " WHERE company_id = ?"
                " ORDER BY updated_at DESC LIMIT 1",
                (company_key,),
            ).fetchone()

    def completed_companies(
        self,
        start_date: date,
        end_date: date,
    ) -> list[str]:
        """Филиалы, уже полностью загруженные именно за этот период.

        Догрузка прерванной загрузки не должна начинать её заново: филиал с
        отметкой «complete» и тем же периодом повторно не запрашивается.
        Любое расхождение периода или статуса («partial», «error») означает,
        что филиал грузится снова — иначе неполные данные выглядели бы
        готовыми.
        """
        with self._session() as connection:
            rows = connection.execute(
                "SELECT company_id FROM visit_history_coverage"
                " WHERE start_date = ? AND end_date = ? AND status = ?"
                " ORDER BY CAST(company_id AS INTEGER), company_id",
                (
                    start_date.isoformat(),
                    end_date.isoformat(),
                    STATUS_COMPLETE,
                ),
            ).fetchall()
        return [str(row["company_id"]) for row in rows]

    def branches(
        self,
        start_date: date,
        end_date: date,
    ) -> list[BranchLoad]:
        """Состояние загрузки по каждому филиалу за период.

        Список филиалов берётся из последней загрузки (включая филиалы,
        по которым была ошибка), а число записей считается по сохранённым
        строкам периода.
        """
        with self._session() as connection:
            rows = connection.execute(
                "SELECT c.company_id, c.company_title, c.status, c.error,"
                " c.updated_at,"
                " (SELECT COUNT(*) FROM visit_history_records r"
                "  WHERE r.company_id = c.company_id"
                "  AND r.starts_date BETWEEN c.start_date AND c.end_date"
                " ) AS row_count"
                " FROM visit_history_coverage c"
                " WHERE c.start_date = ? AND c.end_date = ?"
                " ORDER BY CAST(c.company_id AS INTEGER), c.company_id",
                (start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
        return [
            BranchLoad(
                company_id=str(row["company_id"]),
                company_title=str(row["company_title"] or ""),
                rows=int(row["row_count"] or 0),
                status=str(row["status"]),
                error=row["error"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    def summary(
        self,
        company_id: str | int | None,
        start_date: date,
        end_date: date,
    ) -> VisitSummary:
        """Сводка визитов; ``company_id`` = ``None``/``*`` — все филиалы."""
        scope = _company_scope(company_id)
        clause, params = _company_filter(scope)
        base_params: tuple[Any, ...] = (
            start_date.isoformat(),
            end_date.isoformat(),
            VISITED_ATTENDANCE,
        )
        with self._session() as connection:
            visit_row = connection.execute(
                "SELECT COUNT(*) AS visit_count,"
                " COUNT(DISTINCT CASE WHEN client_key IS NOT NULL"
                " AND client_key <> '' THEN client_key END) AS client_count,"
                " COUNT(DISTINCT client_id) AS client_id_count"
                " FROM visit_history_records"
                " WHERE starts_date BETWEEN ? AND ?"
                " AND attendance = ? AND is_technical = 0" + clause,
                base_params + params,
            ).fetchone()
            technical_row = connection.execute(
                "SELECT COUNT(*) AS technical_excluded"
                " FROM visit_history_records"
                " WHERE starts_date BETWEEN ? AND ?"
                " AND attendance = ? AND is_technical = 1" + clause,
                base_params + params,
            ).fetchone()
            coverage_clause = "" if scope is None else " AND company_id = ?"
            coverage_rows = connection.execute(
                "SELECT company_id, status, updated_at"
                " FROM visit_history_coverage"
                " WHERE start_date = ? AND end_date = ?" + coverage_clause,
                (start_date.isoformat(), end_date.isoformat()) + params,
            ).fetchall()
            without_phone_row = connection.execute(
                "SELECT COUNT(*) AS without_phone"
                " FROM visit_history_records"
                " WHERE starts_date BETWEEN ? AND ?"
                " AND attendance = ? AND is_technical = 0"
                " AND (client_key IS NULL OR client_key = '')" + clause,
                base_params + params,
            ).fetchone()

        loaded = tuple(str(row["company_id"]) for row in coverage_rows)
        failed = tuple(
            str(row["company_id"])
            for row in coverage_rows
            if str(row["status"]) != STATUS_COMPLETE
        )
        if not coverage_rows:
            status = None
        elif failed:
            status = STATUS_PARTIAL if loaded else STATUS_ERROR
        else:
            status = STATUS_COMPLETE
        updated_at = max(
            (str(row["updated_at"]) for row in coverage_rows),
            default=None,
        )
        return VisitSummary(
            company_id=scope or ALL_COMPANIES,
            start_date=start_date,
            end_date=end_date,
            visit_count=int(visit_row["visit_count"] or 0),
            client_count=int(visit_row["client_count"] or 0),
            technical_excluded=int(technical_row["technical_excluded"] or 0),
            coverage_status=status,
            updated_at=updated_at,
            loaded_companies=loaded,
            failed_companies=failed,
            clients_without_phone=int(without_phone_row["without_phone"] or 0),
        )

    def client_ids(
        self,
        company_id: str | int | None,
        start_date: date,
        end_date: date,
    ) -> list[tuple[str, int]]:
        """`client_id` с числом состоявшихся визитов в периоде."""
        clause, params = _company_filter(_company_scope(company_id))
        with self._session() as connection:
            rows = connection.execute(
                "SELECT client_id, COUNT(*) AS visit_count"
                " FROM visit_history_records"
                " WHERE starts_date BETWEEN ? AND ?"
                " AND attendance = ? AND is_technical = 0"
                " AND client_id IS NOT NULL" + clause +
                " GROUP BY client_id"
                " ORDER BY client_id",
                (
                    start_date.isoformat(),
                    end_date.isoformat(),
                    VISITED_ATTENDANCE,
                )
                + params,
            ).fetchall()
        return [(str(row["client_id"]), int(row["visit_count"])) for row in rows]

    def client_visits(
        self,
        company_id: str | int | None,
        client_id: str,
        start_date: date,
        end_date: date,
    ) -> list[ClientVisit]:
        """Визиты клиента; по умолчанию объединяются все филиалы."""
        clause, params = _company_filter(_company_scope(company_id))
        with self._session() as connection:
            rows = connection.execute(
                "SELECT company_id, company_title, record_id, client_id,"
                " client_key, client_name,"
                " staff_id, staff_name, starts_at, status, services,"
                " attendance, is_technical"
                " FROM visit_history_records"
                " WHERE client_id = ? AND starts_date BETWEEN ? AND ?" + clause +
                " ORDER BY starts_at DESC, company_id, record_id DESC",
                (client_id, start_date.isoformat(), end_date.isoformat())
                + params,
            ).fetchall()
        return [
            ClientVisit(
                company_id=str(row["company_id"]),
                company_title=str(row["company_title"] or ""),
                record_id=str(row["record_id"]),
                client_id=str(row["client_id"]),
                client_key=row["client_key"],
                client_name=str(row["client_name"] or ""),
                staff_id=row["staff_id"],
                staff_name=str(row["staff_name"]),
                starts_at=str(row["starts_at"]),
                status=str(row["status"]),
                services=_parse_services(row["services"]),
            )
            for row in rows
            if _is_visit(row)
        ]

    def client_branches(
        self,
        client_id: str,
        start_date: date,
        end_date: date,
    ) -> list[tuple[str, str, int]]:
        """Филиалы, где у клиента были состоявшиеся визиты: id, название, число."""
        with self._session() as connection:
            rows = connection.execute(
                "SELECT company_id, MAX(company_title) AS company_title,"
                " COUNT(*) AS visit_count"
                " FROM visit_history_records"
                " WHERE client_id = ? AND starts_date BETWEEN ? AND ?"
                " AND attendance = ? AND is_technical = 0"
                " GROUP BY company_id"
                " ORDER BY company_id",
                (
                    client_id,
                    start_date.isoformat(),
                    end_date.isoformat(),
                    VISITED_ATTENDANCE,
                ),
            ).fetchall()
        return [
            (
                str(row["company_id"]),
                str(row["company_title"] or ""),
                int(row["visit_count"]),
            )
            for row in rows
        ]

    def client_keys(
        self,
        company_id: str | int | None,
        start_date: date,
        end_date: date,
    ) -> list[ClientGroup]:
        """Клиенты, объединённые по нормализованному телефону между филиалами.

        Записи без телефона не объединяются и в этот список не попадают.
        Если у одного телефона разные имена, статус — «требует проверки».

        Возвращает весь список; интерфейс использует `client_list`, чтобы
        не поднимать все группы клиентов в память.
        """
        clause, params = _company_filter(_company_scope(company_id))
        with self._session() as connection:
            rows = connection.execute(
                "SELECT client_key, COUNT(*) AS visit_count,"
                " COUNT(DISTINCT client_id) AS client_id_count,"
                " GROUP_CONCAT(DISTINCT client_id) AS client_ids,"
                " GROUP_CONCAT(DISTINCT company_id) AS company_ids,"
                " GROUP_CONCAT(DISTINCT client_name) AS client_names"
                " FROM visit_history_records"
                " WHERE starts_date BETWEEN ? AND ?"
                " AND attendance = ? AND is_technical = 0"
                " AND client_key IS NOT NULL AND client_key <> ''"
                + clause +
                " GROUP BY client_key"
                " ORDER BY client_key",
                (
                    start_date.isoformat(),
                    end_date.isoformat(),
                    VISITED_ATTENDANCE,
                )
                + params,
            ).fetchall()
        groups: list[ClientGroup] = []
        for row in rows:
            names = _split_values(row["client_names"])
            client_ids = _split_values(row["client_ids"])
            groups.append(
                ClientGroup(
                    client_key=str(row["client_key"]),
                    visit_count=int(row["visit_count"]),
                    client_ids=client_ids,
                    company_ids=_split_values(row["company_ids"]),
                    names=names,
                    review_status=_review_status(names, client_ids),
                )
            )
        return groups

    def client_list(
        self,
        company_id: str | int | None,
        start_date: date,
        end_date: date,
        *,
        limit: int = DEFAULT_CLIENT_PAGE_SIZE,
        offset: int = 0,
        search: str = "",
        order: str = ORDER_RECENCY,
        today: date | datetime | None = None,
    ) -> ClientPage:
        """Страница клиентов из SQL: `LIMIT`/`OFFSET` и поиск по `client_key`.

        Список клиентов целиком не загружается: считается только запрошенная
        страница и общее число клиентов при том же поиске. Поиск принимает
        только цифры ключа телефона и сравнивается через `LIKE`, поэтому
        неполный номер находит клиента.

        Порядок ``ORDER_RECENCY`` повторяет `sort_by_recency`: сначала клиенты
        без будущей записи, приходившие регулярно, затем остальные без будущей
        записи, затем с будущей записью; внутри группы — давно не приходившие
        раньше. Будущей считается только активная запись («Ожидание» или
        «Подтверждена») позже ``today``; состоявшийся визит будущим не считается.
        """
        if limit < 1:
            raise ValueError("Размер страницы должен быть положительным.")
        if limit > MAX_CLIENT_PAGE_SIZE:
            raise ValueError(
                f"Размер страницы не может превышать {MAX_CLIENT_PAGE_SIZE}."
            )
        if offset < 0:
            raise ValueError("Смещение страницы не может быть отрицательным.")
        if order not in CLIENT_ORDERS:
            raise ValueError(f"Неизвестный порядок списка клиентов: {order}.")
        search_key = _normalize_search(search)
        reference_date, reference_moment = _reference_timestamp(today)
        horizon_date = _horizon_date(today)
        clause, params = _company_filter(_company_scope(company_id))
        aliased_clause, aliased_params = _company_filter(
            _company_scope(company_id), alias="visited"
        )
        where = (
            " WHERE starts_date BETWEEN ? AND ?"
            " AND attendance = ? AND is_technical = 0"
            " AND client_key IS NOT NULL AND client_key <> ''"
            " AND client_key LIKE ?" + clause
        )
        where_params: tuple[Any, ...] = (
            start_date.isoformat(),
            end_date.isoformat(),
            VISITED_ATTENDANCE,
            _like_pattern(search_key),
        ) + params
        page_where = (
            " WHERE visited.starts_date BETWEEN ? AND ?"
            " AND visited.attendance = ? AND visited.is_technical = 0"
            " AND visited.client_key IS NOT NULL AND visited.client_key <> ''"
            " AND visited.client_key LIKE ?" + aliased_clause
        )
        page_params: tuple[Any, ...] = (
            start_date.isoformat(),
            end_date.isoformat(),
            VISITED_ATTENDANCE,
            _like_pattern(search_key),
        ) + aliased_params

        with self._session() as connection:
            page_rows = connection.execute(
                _future_keys_cte()
                + " SELECT visited.client_key, COUNT(*) AS visit_count,"
                " MAX(visited.starts_date) AS last_visit,"
                " MAX(CASE WHEN future.client_key IS NULL THEN 0 ELSE 1 END)"
                " AS has_future"
                " FROM visit_history_records AS visited"
                " LEFT JOIN future ON future.client_key = visited.client_key"
                + page_where +
                " GROUP BY visited.client_key" +
                _client_order_clause(order, alias="visited") +
                " LIMIT ? OFFSET ?",
                (reference_date, horizon_date, reference_moment, _like_pattern(search_key))
                + page_params
                + (limit, offset),
            ).fetchall()
            keys = [str(row["client_key"]) for row in page_rows]
            details = self._client_details(connection, where, where_params, keys)
            total = self._client_list_total(connection, where, where_params)

        clients: list[ClientGroup] = []
        for row in page_rows:
            client_key = str(row["client_key"])
            names, client_ids, company_ids = details.get(client_key, ((), (), ()))
            clients.append(
                ClientGroup(
                    client_key=client_key,
                    visit_count=int(row["visit_count"] or 0),
                    client_ids=client_ids,
                    company_ids=company_ids,
                    names=names,
                    review_status=_review_status(names, client_ids),
                    last_visit=row["last_visit"],
                    has_future_booking=bool(row["has_future"]),
                )
            )
        return ClientPage(
            clients=tuple(clients),
            total=total,
            limit=limit,
            offset=offset,
            search=search_key,
        )

    @staticmethod
    def _client_details(
        connection: sqlite3.Connection,
        where: str,
        where_params: tuple[Any, ...],
        client_keys: Sequence[str],
    ) -> dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]]:
        """Имена, `client_id` и филиалы только для клиентов текущей страницы."""
        if not client_keys:
            return {}
        placeholders = ",".join("?" * len(client_keys))
        rows = connection.execute(
            "SELECT client_key,"
            " GROUP_CONCAT(DISTINCT client_id) AS client_ids,"
            " GROUP_CONCAT(DISTINCT company_id) AS company_ids,"
            " GROUP_CONCAT(DISTINCT client_name) AS client_names"
            " FROM visit_history_records" + where +
            " AND client_key IN (" + placeholders + ")"
            " GROUP BY client_key",
            where_params + tuple(client_keys),
        ).fetchall()
        return {
            str(row["client_key"]): (
                _split_values(row["client_names"]),
                _split_values(row["client_ids"]),
                _split_values(row["company_ids"]),
            )
            for row in rows
        }

    @staticmethod
    def _client_list_total(
        connection: sqlite3.Connection,
        where: str,
        where_params: tuple[Any, ...],
    ) -> int:
        """Всего клиентов с визитами при том же фильтре и поиске."""
        row = connection.execute(
            "SELECT COUNT(*) AS total FROM ("
            " SELECT client_key FROM visit_history_records" + where +
            " GROUP BY client_key)",
            where_params,
        ).fetchone()
        return int(row["total"] or 0)

    def client_key_visits(
        self,
        company_id: str | int | None,
        client_key: str,
        start_date: date,
        end_date: date,
    ) -> list[ClientVisit]:
        """Визиты клиента по телефону; по умолчанию все филиалы."""
        clause, params = _company_filter(_company_scope(company_id))
        with self._session() as connection:
            rows = connection.execute(
                "SELECT company_id, company_title, record_id, client_id,"
                " client_key, client_name,"
                " staff_id, staff_name, starts_at, status, services,"
                " attendance, is_technical"
                " FROM visit_history_records"
                " WHERE client_key = ? AND starts_date BETWEEN ? AND ?" + clause +
                " ORDER BY starts_at DESC, company_id, record_id DESC",
                (client_key, start_date.isoformat(), end_date.isoformat())
                + params,
            ).fetchall()
        return [
            ClientVisit(
                company_id=str(row["company_id"]),
                company_title=str(row["company_title"] or ""),
                record_id=str(row["record_id"]),
                client_id=str(row["client_id"] or ""),
                client_key=row["client_key"],
                client_name=str(row["client_name"] or ""),
                staff_id=row["staff_id"],
                staff_name=str(row["staff_name"]),
                starts_at=str(row["starts_at"]),
                status=str(row["status"]),
                services=_parse_services(row["services"]),
            )
            for row in rows
            if _is_visit(row)
        ]

    def client_key_visits_many(
        self,
        company_id: str | int | None,
        client_keys: Sequence[str],
        start_date: date,
        end_date: date,
    ) -> dict[str, list[ClientVisit]]:
        """Визиты нескольких клиентов одним запросом: ключ → список визитов.

        Нужен, чтобы страница списка клиентов не делала отдельный запрос
        на каждого клиента.
        """
        keys = [str(key) for key in client_keys if key]
        if not keys:
            return {}
        clause, params = _company_filter(_company_scope(company_id))
        placeholders = ",".join("?" * len(keys))
        with self._session() as connection:
            rows = connection.execute(
                "SELECT company_id, company_title, record_id, client_id,"
                " client_key, client_name,"
                " staff_id, staff_name, starts_at, status, services,"
                " attendance, is_technical"
                " FROM visit_history_records"
                " WHERE client_key IN (" + placeholders + ")"
                " AND starts_date BETWEEN ? AND ?" + clause +
                " ORDER BY starts_at DESC, company_id, record_id DESC",
                tuple(keys)
                + (start_date.isoformat(), end_date.isoformat())
                + params,
            ).fetchall()
        grouped: dict[str, list[ClientVisit]] = {key: [] for key in keys}
        for row in rows:
            if not _is_visit(row):
                continue
            grouped[str(row["client_key"])].append(
                ClientVisit(
                    company_id=str(row["company_id"]),
                    company_title=str(row["company_title"] or ""),
                    record_id=str(row["record_id"]),
                    client_id=str(row["client_id"] or ""),
                    client_key=row["client_key"],
                    client_name=str(row["client_name"] or ""),
                    staff_id=row["staff_id"],
                    staff_name=str(row["staff_name"]),
                    starts_at=str(row["starts_at"]),
                    status=str(row["status"]),
                    services=_parse_services(row["services"]),
                )
            )
        return grouped

    def client_key_visits_outside_branch(
        self,
        company_id: str | int | None,
        start_date: date,
        end_date: date,
    ) -> dict[str, list[ClientVisit]]:
        """Визиты клиентов, у которых нет состоявшихся визитов в филиале.

        Нужен блоку «Другой филиал»: такие клиенты не могут заполнить окно
        этого филиала, поэтому их профили строятся облегчённо, без подъёма
        всех клиентов сети в память. Филиал обязателен.
        """
        scope = _company_scope(company_id)
        if scope is None:
            return {}
        with self._session() as connection:
            # Клиенты периода минус клиенты филиала считаются в SQL через
            # `EXCEPT` по индексу `client_key`: поднимать все ключи в память
            # или группировать всю базу не нужно.
            rows = connection.execute(
                "WITH outside AS ("
                " SELECT DISTINCT client_key FROM visit_history_records"
                " WHERE starts_date BETWEEN ? AND ?"
                " AND attendance = ? AND is_technical = 0"
                " AND client_key IS NOT NULL AND client_key <> ''"
                " EXCEPT"
                " SELECT DISTINCT client_key FROM visit_history_records"
                " WHERE company_id = ?"
                " AND attendance = ? AND is_technical = 0"
                " AND client_key IS NOT NULL AND client_key <> ''"
                ")"
                " SELECT record.company_id, record.company_title,"
                " record.record_id, record.client_id,"
                " record.client_key, record.client_name,"
                " record.staff_id, record.staff_name, record.starts_at,"
                " record.status, record.services,"
                " record.attendance, record.is_technical"
                " FROM visit_history_records AS record"
                " JOIN outside ON outside.client_key = record.client_key"
                " WHERE record.starts_date BETWEEN ? AND ?"
                " AND record.attendance = ? AND record.is_technical = 0"
                " ORDER BY record.client_key, record.starts_at DESC,"
                " record.company_id, record.record_id DESC",
                (
                    start_date.isoformat(),
                    end_date.isoformat(),
                    VISITED_ATTENDANCE,
                    scope,
                    VISITED_ATTENDANCE,
                    start_date.isoformat(),
                    end_date.isoformat(),
                    VISITED_ATTENDANCE,
                ),
            ).fetchall()
        grouped: dict[str, list[ClientVisit]] = {}
        for row in rows:
            if not _is_visit(row):
                continue
            grouped.setdefault(str(row["client_key"]), []).append(
                ClientVisit(
                    company_id=str(row["company_id"]),
                    company_title=str(row["company_title"] or ""),
                    record_id=str(row["record_id"]),
                    client_id=str(row["client_id"] or ""),
                    client_key=row["client_key"],
                    client_name=str(row["client_name"] or ""),
                    staff_id=row["staff_id"],
                    staff_name=str(row["staff_name"]),
                    starts_at=str(row["starts_at"]),
                    status=str(row["status"]),
                    services=_parse_services(row["services"]),
                )
            )
        return grouped

    def company_titles(self) -> dict[str, str]:
        """Названия филиалов по сохранённой истории: ``company_id`` → название.

        Название нужно ежедневному отчёту для шапки: оно берётся из уже
        загруженных строк, повторная загрузка не выполняется. Пустые названия
        не возвращаются, поэтому вызывающий код честно сообщает «филиал <id>».
        """
        with self._session() as connection:
            rows = connection.execute(
                "SELECT company_id, company_title FROM visit_history_records"
                " WHERE company_title <> ''"
                " UNION SELECT company_id, company_title"
                " FROM visit_history_coverage WHERE company_title <> ''"
            ).fetchall()
        titles: dict[str, str] = {}
        for row in rows:
            company_id = str(row["company_id"] or "")
            title = str(row["company_title"] or "").strip()
            if company_id and title and company_id not in titles:
                titles[company_id] = title
        return titles

    def record_client_names(
        self,
        company_id: str | int,
        record_ids: Sequence[str | int],
    ) -> dict[str, str]:
        """ФИО клиента по `record_id` филиала: ключ → имя записи.

        Нужен ежедневному отчёту: `Appointment` несёт только `client_id`, а в
        официальном файле клиент должен называться. Берётся сохранённое имя
        записи из локальной истории; отсутствующие `record_id` в результат не
        попадают, имя не выдумывается. Сетевых запросов нет.
        """
        keys = [str(item) for item in record_ids if str(item or "").strip()]
        if not keys:
            return {}
        clause, params = _company_filter(_company_scope(company_id))
        placeholders = ",".join("?" * len(keys))
        with self._session() as connection:
            rows = connection.execute(
                "SELECT DISTINCT record_id, client_name"
                " FROM visit_history_records"
                " WHERE record_id IN (" + placeholders + ")" + clause +
                " ORDER BY record_id",
                tuple(keys) + params,
            ).fetchall()
        names: dict[str, str] = {}
        for row in rows:
            name = str(row["client_name"] or "").strip()
            if name and str(row["record_id"]) not in names:
                names[str(row["record_id"])] = name
        return names

    def client_key_future_visits_many(
        self,
        company_id: str | int | None,
        client_keys: Sequence[str],
        *,
        today: date | datetime | None = None,
    ) -> dict[str, list[ClientVisit]]:
        """Будущие записи нескольких клиентов: ключ → список записей.

        Будущей считается активная запись (`FUTURE_ATTENDANCE`), время которой
        ещё не наступило; состоявшийся визит будущим не считается. Возвращаются
        все услуги записи, чтобы профиль отнёс её к своим категориям, а не
        помечал будущую запись всем категориям клиента.

        Граница «сейчас» берётся из ``today`` так же, как во флаге
        `VisitHistoryStore.client_list`, поэтому принадлежность записи к
        категории и общий флаг «есть будущая запись» не расходятся.
        """
        keys = [str(key) for key in client_keys if key]
        if not keys:
            return {}
        clause, params = _company_filter(_company_scope(company_id))
        placeholders = ",".join("?" * len(keys))
        reference_date, reference_moment = _reference_timestamp(today)
        horizon_date = _horizon_date(today)
        attendance = ", ".join(str(code) for code in FUTURE_ATTENDANCE)
        with self._session() as connection:
            rows = connection.execute(
                "SELECT company_id, company_title, record_id, client_id,"
                " client_key, client_name,"
                " staff_id, staff_name, starts_at, status, services,"
                " attendance, is_technical"
                " FROM visit_history_records"
                " WHERE client_key IN (" + placeholders + ")"
                " AND attendance IN (" + attendance + ") AND is_technical = 0"
                " AND starts_date >= ? AND starts_date <= ?"
                " AND datetime(starts_at) > datetime(?)" + clause +
                " ORDER BY starts_at, company_id, record_id",
                tuple(keys)
                + (reference_date, horizon_date, reference_moment)
                + params,
            ).fetchall()
        grouped: dict[str, list[ClientVisit]] = {key: [] for key in keys}
        for row in rows:
            grouped[str(row["client_key"])].append(
                ClientVisit(
                    company_id=str(row["company_id"]),
                    company_title=str(row["company_title"] or ""),
                    record_id=str(row["record_id"]),
                    client_id=str(row["client_id"] or ""),
                    client_key=row["client_key"],
                    client_name=str(row["client_name"] or ""),
                    staff_id=row["staff_id"],
                    staff_name=str(row["staff_name"]),
                    starts_at=str(row["starts_at"]),
                    status=str(row["status"]),
                    services=_parse_services(row["services"]),
                    future_attendance=row["attendance"],
                )
            )
        return grouped

    def client_key_bookings_many(
        self,
        company_id: str | int | None,
        client_keys: Sequence[str],
        *,
        today: date | datetime | None = None,
    ) -> dict[str, tuple[ClientVisit, ...]]:
        """Все активные записи страницы клиентов одним запросом.

        Возвращаются и «Подтверждена» (`FUTURE_ATTENDANCE`), и «Ожидание»:
        ожидание не подтверждает визит, но клиент занят и его нельзя терять из
        вида. Коды посещаемости остаются в ``future_attendance``, поэтому
        вызывающий код различает статусы.

        Запись занимает клиента на весь свой день: запись сегодняшнего дня,
        время начала которой уже прошло, но которая не закрыта, остаётся
        активной. Поэтому граница берётся по ``starts_date``, а не по времени
        начала. Отменённые («Неявка/отмена») и состоявшиеся записи в выборку
        не попадают: их коды не входят в `FUTURE_ATTENDANCE`.
        """
        keys = [str(key) for key in client_keys if key]
        if not keys:
            return {}
        clause, params = _company_filter(_company_scope(company_id))
        placeholders = ",".join("?" * len(keys))
        reference_date, _ = _reference_timestamp(today)
        horizon_date = _horizon_date(today)
        attendance = ", ".join(str(code) for code in FUTURE_ATTENDANCE)
        with self._session() as connection:
            rows = connection.execute(
                "SELECT DISTINCT client_key, company_id, company_title, record_id,"
                " client_id, client_name, staff_id, staff_name, starts_at, status,"
                " services, attendance"
                " FROM visit_history_records"
                " WHERE client_key IN (" + placeholders + ")"
                " AND attendance IN (" + attendance + ") AND is_technical = 0"
                " AND starts_date >= ? AND starts_date <= ?" + clause +
                " ORDER BY client_key, starts_at, company_id, record_id",
                tuple(keys)
                + (reference_date, horizon_date)
                + params,
            ).fetchall()
        grouped: dict[str, list[ClientVisit]] = {}
        for row in rows:
            grouped.setdefault(str(row["client_key"]), []).append(
                ClientVisit(
                    company_id=str(row["company_id"]),
                    company_title=str(row["company_title"] or ""),
                    record_id=str(row["record_id"]),
                    client_id=str(row["client_id"] or ""),
                    client_key=row["client_key"],
                    client_name=str(row["client_name"] or ""),
                    staff_id=row["staff_id"],
                    staff_name=str(row["staff_name"]),
                    starts_at=str(row["starts_at"]),
                    status=str(row["status"]),
                    services=_parse_services(row["services"]),
                    future_attendance=row["attendance"],
                )
            )
        return {key: tuple(value) for key, value in grouped.items()}

    def clients_without_phone_count(
        self,
        company_id: str | int | None,
        start_date: date,
        end_date: date,
    ) -> int:
        """Состоявшиеся визиты без телефона: объединять их нельзя."""
        clause, params = _company_filter(_company_scope(company_id))
        with self._session() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS without_phone"
                " FROM visit_history_records"
                " WHERE starts_date BETWEEN ? AND ?"
                " AND attendance = ? AND is_technical = 0"
                " AND (client_key IS NULL OR client_key = '')" + clause,
                (
                    start_date.isoformat(),
                    end_date.isoformat(),
                    VISITED_ATTENDANCE,
                )
                + params,
            ).fetchone()
        return int(row["without_phone"] or 0)

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self._path, timeout=10)
        except (OSError, sqlite3.Error) as exc:
            raise VisitHistoryError(
                f"Не удалось открыть хранилище истории визитов {self._path}: {exc}"
            ) from exc
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            # Миграция до индексов: индексы ссылаются на колонки,
            # которых может не быть в БД первой версии схемы.
            self._migrate(connection)
            for statement in SCHEMA_STATEMENTS:
                connection.execute(statement)
            yield connection
        except sqlite3.Error as exc:
            connection.rollback()
            raise VisitHistoryError(
                f"Ошибка хранилища истории визитов {self._path}: {exc}"
            ) from exc
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
        finally:
            connection.close()

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        """Добавить колонки, появившиеся после первой версии схемы."""
        table_names = {
            str(row["name"])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "visit_history_coverage" not in table_names:
            return
        existing = {
            str(row["name"])
            for row in connection.execute(
                "PRAGMA table_info(visit_history_coverage)"
            ).fetchall()
        }
        if "company_title" not in existing:
            connection.execute(
                "ALTER TABLE visit_history_coverage"
                " ADD COLUMN company_title TEXT NOT NULL DEFAULT ''"
            )
        record_columns = {
            str(row["name"])
            for row in connection.execute(
                "PRAGMA table_info(visit_history_records)"
            ).fetchall()
        }
        if "company_title" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records"
                " ADD COLUMN company_title TEXT NOT NULL DEFAULT ''"
            )
        if "client_id" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records ADD COLUMN client_id TEXT"
            )
        if "client_key" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records ADD COLUMN client_key TEXT"
            )
        if "client_name" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records"
                " ADD COLUMN client_name TEXT NOT NULL DEFAULT ''"
            )
        # Момент создания записи и деньги: колонки добавлены аддитивно для
        # отчёта по администраторам. У старых строк значения остаются NULL
        # («нет данных»), пока история не загружена заново.
        if "created_at" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records ADD COLUMN created_at TEXT"
            )
        if "created_user_id" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records ADD COLUMN created_user_id INTEGER"
            )
        if "cost" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records ADD COLUMN cost REAL"
            )
        if "cost_to_pay" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records ADD COLUMN cost_to_pay REAL"
            )
        if "deleted" not in record_columns:
            connection.execute(
                "ALTER TABLE visit_history_records ADD COLUMN deleted INTEGER"
            )

    @staticmethod
    def _save_coverage(
        connection: sqlite3.Connection,
        company_id: str,
        start_date: date,
        end_date: date,
        *,
        status: str,
        fetched_count: int,
        stored_count: int,
        technical_excluded: int,
        error: str | None,
        updated_at: str,
        company_title: str = "",
    ) -> None:
        connection.execute(
            "INSERT INTO visit_history_coverage (company_id, start_date,"
            " end_date, status, company_title, fetched_count, stored_count,"
            " technical_excluded, error, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(company_id, start_date, end_date) DO UPDATE SET"
            " status = excluded.status,"
            " company_title = excluded.company_title,"
            " fetched_count = excluded.fetched_count,"
            " stored_count = excluded.stored_count,"
            " technical_excluded = excluded.technical_excluded,"
            " error = excluded.error,"
            " updated_at = excluded.updated_at",
            (
                company_id,
                start_date.isoformat(),
                end_date.isoformat(),
                status,
                company_title,
                fetched_count,
                stored_count,
                technical_excluded,
                error,
                updated_at,
            ),
        )


def _timestamp(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def _normalize_branches(
    companies: Sequence[Any],
) -> list[tuple[str, str]]:
    """Привести список филиалов к парам ``(company_id, название)``."""
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in companies:
        if isinstance(item, dict):
            raw_id = item.get("company_id", item.get("id"))
            title = str(
                item.get("company_title")
                or item.get("public_title")
                or item.get("title")
                or item.get("name")
                or ""
            )
        else:
            raw_id = item
            title = ""
        company_key = normalize_identifier(raw_id)
        if company_key is None:
            raise ValueError("Не задан корректный ID филиала.")
        if company_key in seen:
            continue
        seen.add(company_key)
        result.append((company_key, title))
    if not result:
        raise ValueError("Не заданы филиалы для загрузки истории.")
    return result


def sync_visit_history(
    path: Path | str,
    company_id: str | int,
    start_date: date,
    end_date: date,
    fetch_records: Callable[[str, date, date], list[dict[str, Any]]],
    *,
    staff: Iterable[dict[str, Any]] = (),
    now: datetime | None = None,
    company_title: str = "",
) -> VisitHistorySync:
    """Загрузить все страницы записей одного филиала.

    Используется внутри мультифилиальной загрузки; для получения списка
    филиалов и общего прогресса — `sync_all_visit_history`.
    """
    if start_date > end_date:
        raise ValueError("Начало периода не может быть позже его окончания.")
    company_key = normalize_identifier(company_id)
    if company_key is None:
        raise ValueError("Не задан корректный ID филиала.")
    staff_list = [item for item in staff if isinstance(item, dict)]
    store = VisitHistoryStore(path)
    store.initialize()
    timestamp = _timestamp(now)

    try:
        source_records = fetch_records(company_key, start_date, end_date)
    except Exception as exc:
        message = f"Не удалось загрузить историю филиала {company_key}: {exc}"
        store.record_failure(
            company_key,
            start_date,
            end_date,
            status=STATUS_ERROR,
            fetched_count=0,
            error=message,
            updated_at=timestamp,
            company_title=company_title,
        )
        raise VisitHistoryError(message) from exc

    if not isinstance(source_records, list) or any(
        not isinstance(record, dict) for record in source_records
    ):
        message = (
            f"Филиал {company_key}: API вернул некорректный список записей; "
            "локальная история не изменена."
        )
        store.record_failure(
            company_key,
            start_date,
            end_date,
            status=STATUS_PARTIAL,
            fetched_count=0,
            error=message,
            updated_at=timestamp,
            company_title=company_title,
        )
        raise VisitHistoryError(message)

    normalized_records: list[dict[str, Any]] = []
    seen_record_ids: set[str] = set()
    technical_excluded = 0
    try:
        for source_record in source_records:
            normalized = normalize_visit_record(
                source_record,
                company_key,
                staff=staff_list,
                company_title=company_title,
            )
            if normalized is None:
                raise VisitHistoryError(
                    f"Филиал {company_key}: запись без корректного ID или даты; "
                    "локальная история не изменена."
                )
            if not (
                start_date.isoformat()
                <= normalized["starts_date"]
                <= end_date.isoformat()
            ):
                raise VisitHistoryError(
                    f"Филиал {company_key}: API вернул запись вне выбранного "
                    "периода; локальная история не изменена."
                )
            if normalized["record_id"] in seen_record_ids:
                raise VisitHistoryError(
                    f"Филиал {company_key}: повторный ID записи; "
                    "локальная история не изменена."
                )
            seen_record_ids.add(normalized["record_id"])
            if normalized["is_technical"]:
                technical_excluded += 1
            normalized_records.append(normalized)
    except VisitHistoryError as exc:
        store.record_failure(
            company_key,
            start_date,
            end_date,
            status=STATUS_PARTIAL,
            fetched_count=len(source_records),
            error=str(exc),
            updated_at=timestamp,
            company_title=company_title,
        )
        raise

    return store.apply_load(
        company_key,
        normalized_records,
        start_date,
        end_date,
        fetched_count=len(source_records),
        technical_excluded=technical_excluded,
        updated_at=timestamp,
        company_title=company_title,
    )


def sync_all_visit_history(
    path: Path | str,
    companies: Sequence[Any],
    start_date: date,
    end_date: date,
    fetch_records: Callable[[str, date, date], list[dict[str, Any]]],
    *,
    staff_by_company: Callable[[str], Iterable[dict[str, Any]]] | None = None,
    now: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> AllBranchesSync:
    """Загрузить записи последовательно по всем доступным филиалам.

    Ошибка или остановка на одном филиале не прерывает остальные: результат
    по неудавшемуся филиалу сохраняется со статусом «ошибка/неполная», а
    общая загрузка не считается полной.
    """
    if start_date > end_date:
        raise ValueError("Начало периода не может быть позже его окончания.")
    branches = _normalize_branches(companies)
    timestamp = _timestamp(now)
    results: list[VisitHistorySync] = []
    interrupted: str | None = None

    for company_key, company_title in branches:
        if should_stop is not None and should_stop():
            interrupted = "Загрузка остановлена пользователем."
            break
        staff = (
            list(staff_by_company(company_key))
            if staff_by_company is not None
            else []
        )
        try:
            result = sync_visit_history(
                path,
                company_key,
                start_date,
                end_date,
                fetch_records,
                staff=staff,
                now=now,
                company_title=company_title,
            )
        except VisitHistoryError as exc:
            results.append(
                VisitHistorySync(
                    company_id=company_key,
                    company_title=company_title,
                    start_date=start_date,
                    end_date=end_date,
                    status=STATUS_ERROR,
                    fetched_count=0,
                    stored_count=0,
                    technical_excluded=0,
                    updated_at=timestamp,
                    error=str(exc),
                )
            )
            continue
        results.append(result)

    return AllBranchesSync(
        start_date=start_date,
        end_date=end_date,
        branches=tuple(results),
        interrupted=interrupted,
        updated_at=timestamp,
    )


def sync_all_visit_history_paged(
    path: Path | str,
    companies: Sequence[Any],
    start_date: date,
    end_date: date,
    iter_pages: Callable[[str, date, date], Iterable[list[dict[str, Any]]]],
    *,
    staff_by_company: Callable[[str], Iterable[dict[str, Any]]] | None = None,
    now: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_branch_done: Callable[[VisitHistorySync], None] | None = None,
    on_page_done: Callable[[str, int, int], None] | None = None,
    skip_companies: Iterable[str] = (),
) -> AllBranchesSync:
    """Постраничная загрузка всех филиалов с сохранением после каждой страницы.

    Каждая страница сразу пишется в SQLite, поэтому при обрыве уже полученные
    записи остаются, а период филиала помечается неполным. Полным период
    становится только после успешного чтения всех страниц филиала.
    «Ошибка на одном филиале не мешает остальным»: цикл продолжается, а общая
    загрузка помечается неполной.

    ``skip_companies`` — филиалы, которые уже загружены за этот период и
    повторно не запрашиваются (догрузка прерванной загрузки). Пропущенный
    филиал не попадает в результат: его прежняя отметка полноты не стирается.
    Если после пропусков не осталось ни одного филиала, результат пуст и
    ``complete`` ложно — пустая загрузка не считается полной.

    ``on_page_done(company_id, pages_done, records_done)`` вызывается после
    сохранения каждой страницы: прогресс виден на длинных филиалах, а не
    только при переходе к следующему.
    """
    if start_date > end_date:
        raise ValueError("Начало периода не может быть позже его окончания.")
    branches = _normalize_branches(companies)
    skip = {
        normalize_identifier(item) for item in skip_companies if item is not None
    }
    skip.discard(None)
    timestamp = _timestamp(now)
    store = VisitHistoryStore(path)
    store.initialize()
    results: list[VisitHistorySync] = []
    interrupted: str | None = None

    for company_key, company_title in branches:
        if should_stop is not None and should_stop():
            interrupted = "Загрузка остановлена пользователем."
            break
        if company_key in skip:
            continue
        staff = (
            list(staff_by_company(company_key))
            if staff_by_company is not None
            else []
        )
        page_reporter = (
            None
            if on_page_done is None
            else (
                lambda pages, records, _company=company_key: on_page_done(
                    _company, pages, records
                )
            )
        )
        try:
            branch_result = _load_branch_pages(
                store,
                company_key,
                company_title,
                start_date,
                end_date,
                iter_pages,
                staff=staff,
                timestamp=timestamp,
                on_page_done=page_reporter,
            )
        except Exception as exc:  # защита цикла: филиал не должен ломать остальные
            branch_result = store.record_failure(
                company_key,
                start_date,
                end_date,
                status=STATUS_ERROR,
                fetched_count=0,
                error=f"Неожиданная ошибка филиала {company_key}: {exc}",
                updated_at=timestamp,
                company_title=company_title,
            )
        results.append(branch_result)
        if on_branch_done is not None:
            on_branch_done(branch_result)

    return AllBranchesSync(
        start_date=start_date,
        end_date=end_date,
        branches=tuple(results),
        interrupted=interrupted,
        updated_at=timestamp,
    )


def _load_branch_pages(
    store: VisitHistoryStore,
    company_key: str,
    company_title: str,
    start_date: date,
    end_date: date,
    iter_pages: Callable[[str, date, date], Iterable[list[dict[str, Any]]]],
    *,
    staff: Iterable[dict[str, Any]],
    timestamp: str,
    on_page_done: Callable[[int, int], None] | None = None,
) -> VisitHistorySync:
    """Загрузить и сохранить страницы одного филиала."""
    staff_list = [item for item in staff if isinstance(item, dict)]
    fetched = 0
    stored = 0
    technical_excluded = 0
    pages_done = 0
    seen_record_ids: set[str] = set()

    try:
        for page_records in iter_pages(company_key, start_date, end_date):
            if not isinstance(page_records, list):
                raise VisitHistoryError(
                    f"Филиал {company_key}: API вернул некорректную страницу."
                )
            normalized_page: list[dict[str, Any]] = []
            for source_record in page_records:
                normalized = normalize_visit_record(
                    source_record,
                    company_key,
                    staff=staff_list,
                    company_title=company_title,
                )
                if normalized is None:
                    raise VisitHistoryError(
                        f"Филиал {company_key}: запись без корректного ID или даты."
                    )
                if not (
                    start_date.isoformat()
                    <= normalized["starts_date"]
                    <= end_date.isoformat()
                ):
                    raise VisitHistoryError(
                        f"Филиал {company_key}: API вернул запись вне периода."
                    )
                if normalized["record_id"] in seen_record_ids:
                    raise VisitHistoryError(
                        f"Филиал {company_key}: повторный ID записи."
                    )
                seen_record_ids.add(normalized["record_id"])
                if normalized["is_technical"]:
                    technical_excluded += 1
                normalized_page.append(normalized)

            fetched += len(page_records)
            if normalized_page:
                stored += store.apply_page(
                    company_key,
                    normalized_page,
                    start_date,
                    end_date,
                    company_title=company_title,
                    updated_at=timestamp,
                )
            pages_done += 1
            if on_page_done is not None:
                on_page_done(pages_done, fetched)
    except Exception as exc:
        message = (
            f"Филиал {company_key}: {exc}"
            if isinstance(exc, VisitHistoryError)
            else f"Не удалось загрузить историю филиала {company_key}: {exc}"
        )
        return store.record_failure(
            company_key,
            start_date,
            end_date,
            status=STATUS_ERROR if fetched == 0 else STATUS_PARTIAL,
            fetched_count=fetched,
            stored_count=stored,
            error=message,
            updated_at=timestamp,
            company_title=company_title,
        )

    return store.complete_load(
        company_key,
        start_date,
        end_date,
        fetched_count=fetched,
        stored_count=stored,
        technical_excluded=technical_excluded,
        updated_at=timestamp,
        company_title=company_title,
    )
