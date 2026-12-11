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

Сеть не вызывается.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date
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
