"""Read-only чтение истории визитов для проверки «недавно получал услугу».

Модуль разрешён правилом 0.10: он открывает ту же локальную базу
(`dashboard/.data/service_rules.sqlite3`) и делает **только `SELECT`**
по существующей таблице `visit_history_records`.

Жёсткие ограничения:

* схема таблицы **не меняется**;
* `VisitHistoryStore` **не меняется** и не дублируется;
* в `dashboard/visit_history.py` **ничего не добавляется**;
* запись в базу невозможна: соединение открывается в режиме ``mode=ro``
  и любая попытка записи отклоняется самим SQLite.

Чтение идёт по `client_key`, направлению, дате визита и услугам. Направление
определяется существующим `service_categories.resolve_group` — второго
правила классификации не создаётся.

Для отчёта по администраторам добавлено чтение записей филиала за диапазон дат
(`records_between`): оно возвращает момент создания записи, автора записи и
суммы, которые сохраняются при загрузке истории. Эти поля только читаются:
если локальная история ещё не содержит их, функция сообщает об этом ошибкой
и ничего не меняет в базе.

Сеть не вызывается.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from dashboard.service_categories import resolve_group
from dashboard.service_timings import normalize_identifier


DEFAULT_LIMIT = 2000
MAX_LIMIT = 20000


class VisitHistoryReadError(Exception):
    """Локальная база истории недоступна или её нельзя прочитать."""


@dataclass(frozen=True)
class DirectionVisit:
    """Состоявшийся визит в конкретном направлении."""

    client_key: str
    company_id: str
    record_id: str
    visit_date: date
    staff_id: str
    staff_name: str
    service_ids: tuple[str, ...] = ()
    service_names: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str]:
        return (self.company_id, self.record_id)


def _connect_read_only(path: Path) -> sqlite3.Connection:
    """Открыть базу строго для чтения.

    ``mode=ro`` не даёт создать файл и не даёт изменить данные: попытка
    записи завершится ошибкой SQLite, а не тихой правкой.
    """
    if not path.exists():
        raise VisitHistoryReadError(
            f"База истории визитов не найдена: {path}. Загрузите историю "
            "в разделе «История клиентов»."
        )
    uri = f"file:{path.as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:  # pragma: no cover - защита от окружения
        raise VisitHistoryReadError(
            f"Не удалось открыть базу истории только для чтения: {exc}"
        ) from exc
    connection.row_factory = sqlite3.Row
    return connection


def _parse_services(payload: Any) -> tuple[tuple[str, str], ...]:
    """Услуги записи: (service_id, name). Повреждённый JSON — пустой список."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return ()
    if not isinstance(payload, list):
        return ()
    result: list[tuple[str, str]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        service_id = normalize_identifier(item.get("service_id") or item.get("id"))
        name = str(item.get("name") or item.get("title") or "").strip()
        if service_id is None and not name:
            continue
        result.append((service_id or "", name))
    return tuple(result)


def _direction_of(
    services: Iterable[tuple[str, str]],
    catalog: Mapping[str, str] | None,
) -> set[str]:
    """Направления визита по его услугам (существующая классификация)."""
    found: set[str] = set()
    for service_id, name in services:
        group = resolve_group(service_id or None, name or None, catalog)
        if group:
            found.add(group)
    return found


def _visit_in_direction(
    row: sqlite3.Row,
    services: Sequence[tuple[str, str]],
    direction: str,
    catalog: Mapping[str, str] | None,
) -> bool:
    """Входит ли визит в направление.

    Совпадение по `service_id` считается даже при пустом каталоге;
    по названию — только когда каталог не даёт ответа.
    """
    if catalog:
        for service_id, _name in services:
            mapped = catalog.get(service_id)
            if mapped and resolve_group(service_id, _name, catalog) == direction:
                return True
    return direction in _direction_of(services, catalog)


def visit_direction_history(
    path: Path | str,
    *,
    client_key: str,
    direction: str,
    since: date | None = None,
    until: date | None = None,
    catalog: Mapping[str, str] | None = None,
    company_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
    connection: sqlite3.Connection | None = None,
) -> tuple[DirectionVisit, ...]:
    """Состоявшиеся визиты клиента в направлении (только `SELECT`).

    ``since``/``until`` — границы по ``starts_date`` (включительно).
    ``company_id`` сужает чтение до одного филиала.
    Визит — только ``attendance = 1``; технический мастер исключается так
    же, как в существующей истории (``is_technical = 0``).
    """
    if direction is None or not str(direction).strip():
        raise VisitHistoryReadError("Не задано направление для чтения истории.")
    key = normalize_identifier(client_key)
    if key is None:
        return ()
    if limit <= 0:
        return ()
    limit = min(int(limit), MAX_LIMIT)

    clauses = ["client_key = ?", "attendance = 1", "is_technical = 0"]
    params: list[Any] = [key]
    if since is not None:
        clauses.append("starts_date >= ?")
        params.append(since.isoformat())
    if until is not None:
        clauses.append("starts_date <= ?")
        params.append(until.isoformat())
    if company_id is not None:
        company = normalize_identifier(company_id)
        if company is not None:
            clauses.append("company_id = ?")
            params.append(company)

    sql = (
        "SELECT company_id, record_id, client_key, staff_id, staff_name, "
        "starts_at, starts_date, services FROM visit_history_records "
        "WHERE " + " AND ".join(clauses) + " "
        "ORDER BY starts_date DESC, record_id DESC LIMIT ?"
    )
    params.append(limit)

    own_connection = connection is None
    if own_connection:
        connection = _connect_read_only(Path(path))
    assert connection is not None
    try:
        try:
            rows = connection.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise VisitHistoryReadError(
                f"Не удалось прочитать историю визитов: {exc}"
            ) from exc
        visits: list[DirectionVisit] = []
        for row in rows:
            services = _parse_services(row["services"])
            if not _visit_in_direction(row, services, str(direction), catalog):
                continue
            try:
                visit_date = date.fromisoformat(str(row["starts_date"])[:10])
            except ValueError:
                continue
            visits.append(
                DirectionVisit(
                    client_key=str(row["client_key"]),
                    company_id=str(row["company_id"]),
                    record_id=str(row["record_id"]),
                    visit_date=visit_date,
                    staff_id=normalize_identifier(row["staff_id"]) or "",
                    staff_name=str(row["staff_name"] or ""),
                    service_ids=tuple(
                        service_id
                        for service_id, _name in services
                        if service_id
                    ),
                    service_names=tuple(name for _id, name in services if name),
                )
            )
        return tuple(visits)
    finally:
        if own_connection:
            connection.close()


def count_direction_visits(
    path: Path | str,
    *,
    client_key: str,
    direction: str,
    since: date | None = None,
    catalog: Mapping[str, str] | None = None,
    company_id: str | None = None,
    connection: sqlite3.Connection | None = None,
) -> int:
    """Сколько состоявшихся визитов в направлении (только `SELECT`)."""
    return len(
        visit_direction_history(
            path,
            client_key=client_key,
            direction=direction,
            since=since,
            catalog=catalog,
            company_id=company_id,
            connection=connection,
        )
    )


def last_direction_visit_date(
    path: Path | str,
    *,
    client_key: str,
    direction: str,
    catalog: Mapping[str, str] | None = None,
    company_id: str | None = None,
    connection: sqlite3.Connection | None = None,
) -> date | None:
    """Дата последнего состоявшегося визита в направлении (только `SELECT`)."""
    visits = visit_direction_history(
        path,
        client_key=client_key,
        direction=direction,
        catalog=catalog,
        company_id=company_id,
        connection=connection,
        limit=MAX_LIMIT,
    )
    return visits[0].visit_date if visits else None


@dataclass(frozen=True)
class PeriodRecord:
    """Запись филиала за период: визит, момент создания записи и сумма."""

    company_id: str
    record_id: str
    client_key: str
    staff_id: str
    staff_name: str
    starts_at: str
    starts_date: date
    attendance: int | None
    created_at: datetime | None
    created_user_id: int | None
    cost: float | None
    cost_to_pay: float | None
    deleted: bool | None


def _created_moment(value: Any) -> datetime | None:
    """Момент создания записи из базы; нет данных — ``None``, не догадка."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_money(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def records_between(
    path: Path | str,
    *,
    company_id: str,
    created_from: date | None = None,
    created_to: date | None = None,
    starts_from: date | None = None,
    starts_to: date | None = None,
    attendance: int | None = None,
    limit: int = DEFAULT_LIMIT,
    connection: sqlite3.Connection | None = None,
) -> tuple[PeriodRecord, ...]:
    """Записи филиала за диапазон дат создания записи и/или даты визита.

    Читает только существующую таблицу `visit_history_records` (только
    ``SELECT``). ``created_from``/``created_to`` — границы по дате создания
    записи (``created_at``, включительно), ``starts_from``/``starts_to`` — по
    дате визита (``starts_date``, включительно). ``attendance`` сужает до
    одного кода посещаемости. Пустая граница — без ограничения по этой
    стороне.

    Строки без ``created_at`` в диапазон по дате создания не попадают: дата
    создания неизвестна, и приписывать её к периоду нельзя. Отсутствующая
    сумма или автор возвращаются как ``None`` («нет данных»), а не ``0``.
    """
    company = normalize_identifier(company_id)
    if company is None:
        raise VisitHistoryReadError(
            "Не задан корректный ID филиала для чтения записей."
        )
    if limit <= 0:
        return ()
    limit = min(int(limit), MAX_LIMIT)

    clauses = ["company_id = ?"]
    params: list[Any] = [company]
    if created_from is not None:
        clauses.append("substr(created_at, 1, 10) >= ?")
        params.append(created_from.isoformat())
    if created_to is not None:
        clauses.append("substr(created_at, 1, 10) <= ?")
        params.append(created_to.isoformat())
    if starts_from is not None:
        clauses.append("starts_date >= ?")
        params.append(starts_from.isoformat())
    if starts_to is not None:
        clauses.append("starts_date <= ?")
        params.append(starts_to.isoformat())
    if attendance is not None:
        clauses.append("attendance = ?")
        params.append(int(attendance))

    sql = (
        "SELECT company_id, record_id, client_key, staff_id, staff_name,"
        " starts_at, starts_date, attendance, created_at, created_user_id,"
        " cost, cost_to_pay, deleted FROM visit_history_records WHERE "
        + " AND ".join(clauses)
        + " ORDER BY starts_date, record_id LIMIT ?"
    )
    params.append(limit)

    own_connection = connection is None
    if own_connection:
        connection = _connect_read_only(Path(path))
    assert connection is not None
    try:
        try:
            rows = connection.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise VisitHistoryReadError(
                "История визитов ещё не содержит момент создания записи и "
                f"суммы ({exc}). Загрузите историю заново — новые поля "
                "заполнятся при загрузке."
            ) from exc
        except sqlite3.Error as exc:
            raise VisitHistoryReadError(
                f"Не удалось прочитать записи филиала за период: {exc}"
            ) from exc

        found: list[PeriodRecord] = []
        for row in rows:
            try:
                visit_date = date.fromisoformat(str(row["starts_date"])[:10])
            except ValueError:
                continue
            deleted = _optional_int(row["deleted"])
            found.append(
                PeriodRecord(
                    company_id=str(row["company_id"]),
                    record_id=str(row["record_id"]),
                    client_key=str(row["client_key"] or ""),
                    staff_id=normalize_identifier(row["staff_id"]) or "",
                    staff_name=str(row["staff_name"] or ""),
                    starts_at=str(row["starts_at"] or ""),
                    starts_date=visit_date,
                    attendance=_optional_int(row["attendance"]),
                    created_at=_created_moment(row["created_at"]),
                    created_user_id=_optional_int(row["created_user_id"]),
                    cost=_optional_money(row["cost"]),
                    cost_to_pay=_optional_money(row["cost_to_pay"]),
                    deleted=None if deleted is None else bool(deleted),
                )
            )
        return tuple(found)
    finally:
        if own_connection:
            connection.close()
