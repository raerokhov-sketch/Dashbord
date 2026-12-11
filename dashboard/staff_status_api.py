"""Статусы мастеров по полю `fired` — read-only, без автоматических выводов.

Источник — существующий API-клиент `export_yclients`
(`load_config`/`build_session`/`api_get`); сам `export_yclients.py`
**не меняется**. Запрос собственный: `GET /staff/{company_id}`
с полной пагинацией, потому что `fetch_all_staff` при
``ONLY_SCHEDULED_STAFF = True`` отбрасывает уволенных сотрудников.

Правила маппинга (утверждены):

* ``fired = 1`` → `STAFF_DISMISSED`;
* ``fired = 0`` → `STAFF_ACTIVE`;
* поле отсутствует/неизвестно → `STAFF_UNKNOWN`;
* сотрудника нет в ответе — **не** увольнение (нет записи, при запросе
  возвращается `STAFF_UNKNOWN`);
* ошибка API — **ни** `ACTIVE`, **ни** `DISMISSED`, а `UNKNOWN` с видимой
  ошибкой.

Дополнительное ограничение (финальное решение 1): пока сетевая проверка, что
эндпоинт действительно возвращает уволенных, не подтверждена, модуль работает
в режиме `verified=False` и **не выставляет `DISMISSED` вообще** — любой
`fired = 1` даёт `UNKNOWN`. Решение `DISMISSED` становится доступным только
после `mark_endpoint_verified()`, то есть после ручной проверки заказчиком.

Сеть вызывается только явной функцией `load_staff_statuses`; по умолчанию
никаких запросов при импорте не выполняется.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from dashboard.client_profiles import (
    STAFF_ACTIVE,
    STAFF_DISMISSED,
    STAFF_INACTIVE,
    STAFF_UNKNOWN,
)
from dashboard.service_timings import normalize_identifier

STAFF_PATH = "/staff/{company_id}"
DEFAULT_PAGE_SIZE = 100
MAX_PAGES = 200

# Пока проверка не подтверждена, `DISMISSED` не выставляется.
VERIFIED_ENV = "YCLIENTS_FIRED_ENDPOINT_VERIFIED"


class StaffStatusError(Exception):
    """Статусы мастеров получить нельзя (ошибка API или конфигурации)."""


@dataclass(frozen=True)
class StaffStatusMap:
    """Статусы мастеров и состояние источника.

    ``verified`` — подтверждена ли проверка, что эндпоинт возвращает
    уволенных. При ``False`` статус `DISMISSED` не выставляется.
    """

    company_id: str
    statuses: Mapping[str, str] = field(default_factory=dict)
    verified: bool = False
    error: str | None = None
    known_staff_ids: tuple[str, ...] = ()
    dismissed_in_response: int = 0

    def status_of(self, staff_id: Any) -> str:
        """Статус мастера; отсутствующий в ответе — `UNKNOWN`."""
        key = normalize_identifier(staff_id)
        if key is None:
            return STAFF_UNKNOWN
        return self.statuses.get(key, STAFF_UNKNOWN)

    @property
    def has_error(self) -> bool:
        return self.error is not None

    @property
    def dismissed_ids(self) -> tuple[str, ...]:
        if not self.verified:
            # Без проверки уволенных нет: это не «пусто», а «не подтверждено».
            return ()
        return tuple(
            staff_id
            for staff_id, status in self.statuses.items()
            if status == STAFF_DISMISSED
        )


def _flag(value: Any) -> int | None:
    """Числовой флаг из ответа: 0/1; иное (в т.ч. bool, текст) → None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def status_from_record(
    record: Mapping[str, Any],
    *,
    verified: bool,
) -> str:
    """Статус по полю `fired`.

    ``fired = 1`` даёт `DISMISSED` **только** при ``verified = True``:
    до подтверждённой сетевой проверки это `UNKNOWN`, а не догадка.
    """
    fired = _flag(record.get("fired"))
    if fired == 1:
        return STAFF_DISMISSED if verified else STAFF_UNKNOWN
    if fired == 0:
        status = _flag(record.get("status"))
        # Неактивный, но не уволенный мастер — отдельный статус: его нельзя
        # предлагать, однако увольнением это не является.
        if status is not None and status not in (0, 1):
            return STAFF_INACTIVE
        return STAFF_ACTIVE
    return STAFF_UNKNOWN


def build_status_map(
    records: Iterable[Mapping[str, Any]],
    *,
    company_id: str,
    verified: bool = False,
) -> StaffStatusMap:
    """Собрать карту статусов из ответа API (без сети).

    Сотрудники без корректного ID пропускаются: подставлять имя вместо ID
    нельзя.
    """
    statuses: dict[str, str] = {}
    dismissed_seen = 0
    for record in records:
        if not isinstance(record, Mapping):
            continue
        staff_id = normalize_identifier(record.get("id"))
        if staff_id is None:
            continue
        status = status_from_record(record, verified=verified)
        if _flag(record.get("fired")) == 1:
            dismissed_seen += 1
        statuses[staff_id] = status
    return StaffStatusMap(
        company_id=str(company_id),
        statuses=statuses,
        verified=verified,
        known_staff_ids=tuple(sorted(statuses)),
        dismissed_in_response=dismissed_seen,
    )


def _fetch_pages(
    api_get: Callable[..., Mapping[str, Any]],
    company_id: str,
    page_size: int,
) -> list[dict[str, Any]]:
    """Полная пагинация сотрудников: до конца или до `meta.total_count`."""
    collected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    expected_total: int | None = None
    for page in range(1, MAX_PAGES + 1):
        payload = api_get(
            f"/staff/{company_id}", params={"page": page, "count": page_size}
        )
        if not isinstance(payload, Mapping):
            raise StaffStatusError("API вернул некорректный ответ сотрудников.")
        data = payload.get("data")
        chunk: list[dict[str, Any]] = []
        if isinstance(data, list):
            chunk = [item for item in data if isinstance(item, dict)]
        elif isinstance(data, dict):
            chunk = [data]
        meta = payload.get("meta")
        if expected_total is None and isinstance(meta, Mapping):
            total = meta.get("total_count")
            try:
                expected_total = int(total) if total is not None else None
            except (TypeError, ValueError):
                expected_total = None
        if not chunk:
            break
        fresh = 0
        for item in chunk:
            staff_id = normalize_identifier(item.get("id"))
            if staff_id is None:
                continue
            if staff_id in seen_ids:
                continue
            seen_ids.add(staff_id)
            collected.append(item)
            fresh += 1
        if fresh == 0:
            # Повторная страница: дальше читать нечего, иначе зациклимся.
            break
        if expected_total is not None and len(collected) >= expected_total:
            break
        if len(chunk) < page_size:
            break
    return collected


def load_staff_statuses(
    *,
    company_id: str | int,
    api_get: Callable[..., Mapping[str, Any]] | None = None,
    session: Any | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    verified: bool | None = None,
    env: Mapping[str, str] | None = None,
) -> StaffStatusMap:
    """Загрузить статусы мастеров (единственная функция с сетью).

    ``api_get`` можно передать для тестов или переиспользовать существующий
    `export_yclients.api_get` с готовой сессией. Если не передан, сессия
    создаётся существующими `load_config`/`build_session`.
    Ошибка API не превращается в `ACTIVE`/`DISMISSED`: возвращается карта
    с `error` и статусами `UNKNOWN`.
    """
    import os

    company = normalize_identifier(company_id)
    if company is None:
        raise StaffStatusError("Не задан корректный ID филиала.")
    if verified is None:
        source = env if env is not None else os.environ
        verified = str(source.get(VERIFIED_ENV, "")).strip().lower() in {
            "1", "true", "yes", "да",
        }

    getter = api_get
    try:
        if getter is None:
            import export_yclients as yclients

            if session is None:
                config = yclients.load_config()
                session = yclients.build_session(
                    config["partner_token"], config["user_token"]
                )
            getter = lambda path, params=None: yclients.api_get(  # noqa: E731
                session, path, params=params
            )
        records = _fetch_pages(getter, company, page_size)
    except Exception as exc:  # noqa: BLE001 - ошибка не должна врать статусом
        return StaffStatusMap(
            company_id=company,
            statuses={},
            verified=bool(verified),
            error=f"Статусы мастеров недоступны: {exc}",
        )

    result = build_status_map(records, company_id=company, verified=bool(verified))
    return result
