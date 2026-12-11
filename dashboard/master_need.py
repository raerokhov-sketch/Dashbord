"""Потребность мастера в клиентах — отдельно на каждый день горизонта.

Вход — `dashboard.master_load.MasterLoad` (факты по трём дням). Модуль
применяет утверждённый порог загрузки и проверяет, есть ли у мастера хоть
один свободный интервал, достаточный хотя бы для одной услуги, которую он
может выполнять.

Правило (утверждено заказчиком):

* ``has_need = True`` для дня **только** при выполнении всех условий:
  ``reliable = True`` дня; загрузка дня < порога; есть ≥ 1 свободный
  интервал; интервал вмещает хотя бы одну услугу мастера;
* загрузка **≥ порога в этот день** → ``has_need = False`` **только для
  этого дня**; остальные дни проверяются независимо;
* ``has_need_any_day`` = ``True``, если хотя бы один из трёх дней даёт
  ``has_need = True``; иначе мастер исключается из подбора целиком.

Порог не пересчитывает загрузку: берётся готовый
``MasterDayLoad.effective_load_percent`` (он же
``discount_policy.master_load_percent``).

Интервалы **не дробятся**: интервал считается подходящим, если его
длительность больше либо равна нормативу хотя бы одной услуги мастера.
Ничего не резервируется и не бронируется. Сеть не вызывается, файлы
не читаются и не пишутся.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Mapping

from dashboard.load_check import MinuteInterval
from dashboard.master_load import MasterDayLoad, MasterLoad
from dashboard.records_quality import services_normative
from dashboard.service_timings import ServiceCatalog, normalize_identifier

# Утверждённый порог «есть потребность»: загрузка ≥ 75% — мастера не трогаем.
DEFAULT_NEED_THRESHOLD_PERCENT = 75
NEED_THRESHOLD_ENV = "MASTER_NEED_LOAD_THRESHOLD_PERCENT"

MIN_THRESHOLD_PERCENT = 1
MAX_THRESHOLD_PERCENT = 100

# Причины решения — их видит администратор.
REASON_HAS_NEED = "есть свободное время и услуга, которая в него помещается"
REASON_BUSY = "загрузка мастера не ниже порога"
REASON_UNRELIABLE = "загрузка дня недостоверна"
REASON_NO_FREE = "нет свободного интервала"
REASON_NO_TIMING = "каталог таймингов недоступен"
REASON_NO_SERVICES = "мастеру не назначено ни одной услуги с известным таймингом"
REASON_TOO_SHORT = "ни одна услуга мастера не помещается в свободный интервал"
REASON_UNKNOWN_LOAD = "загрузка дня неизвестна"


class MasterNeedConfigError(Exception):
    """Порог потребности задан некорректно."""


def need_threshold_from_env(value: str | None = None) -> int:
    """Порог из `MASTER_NEED_LOAD_THRESHOLD_PERCENT` (по умолчанию 75).

    Некорректное значение отклоняется: молча подставлять «похожее» число
    нельзя, иначе поведение подбора меняется без ведома администратора.
    """
    raw = value if value is not None else os.getenv(NEED_THRESHOLD_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_NEED_THRESHOLD_PERCENT
    try:
        threshold = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise MasterNeedConfigError(
            f"{NEED_THRESHOLD_ENV} должен быть целым числом "
            f"от {MIN_THRESHOLD_PERCENT} до {MAX_THRESHOLD_PERCENT}, "
            f"получено «{raw}»."
        ) from exc
    if not MIN_THRESHOLD_PERCENT <= threshold <= MAX_THRESHOLD_PERCENT:
        raise MasterNeedConfigError(
            f"{NEED_THRESHOLD_ENV} должен быть от {MIN_THRESHOLD_PERCENT} "
            f"до {MAX_THRESHOLD_PERCENT}, получено {threshold}."
        )
    return threshold


@dataclass(frozen=True)
class MasterDayNeed:
    """Потребность одного мастера в один день."""

    day: date
    staff_id: str
    has_need: bool
    effective_load_percent: float | None
    threshold_percent: int
    free_minutes: float | None
    free_intervals: tuple[MinuteInterval, ...] | None
    fully_booked: bool
    fits_at_least_one_service: bool
    reason: str
    min_service_minutes: float | None = None
    staff_name: str = ""


@dataclass(frozen=True)
class MasterNeed:
    """Потребность мастера на горизонте и её разбивка по дням."""

    staff_id: str
    days: tuple[date, ...]
    day_needs: tuple[MasterDayNeed, ...]
    has_need_any_day: bool
    threshold_percent: int
    notices: tuple[str, ...] = ()
    catalog_available: bool = True
    staff_name: str = ""

    def day_need(self, day: date) -> MasterDayNeed | None:
        for item in self.day_needs:
            if item.day == day:
                return item
        return None

    @property
    def need_days(self) -> tuple[date, ...]:
        """Дни, в которые мастеру нужны клиенты."""
        return tuple(item.day for item in self.day_needs if item.has_need)

    @property
    def reason(self) -> str:
        """Сводная причина: почему мастера нет в подборе."""
        if self.has_need_any_day:
            return REASON_HAS_NEED
        if not self.day_needs:
            return REASON_NO_FREE
        return self.day_needs[0].reason


def _staff_service_normatives(
    company_id: str,
    staff_id: str,
    *,
    catalog: ServiceCatalog | None,
    services_by_staff: Mapping[str, Iterable[Any]] | None,
    allowed: set[str] | None = None,
) -> tuple[tuple[float, ...], bool]:
    """Нормативы услуг мастера: (минуты, каталог_доступен).

    Услугу считаем подходящей, только если у связки «мастер + услуга»
    известен тайминг; неизвестная длительность не превращается в 0.
    ``allowed`` (если передан) сужает набор до указанных ``service_id``.
    """
    if catalog is None or not services_by_staff:
        return (), False
    rows = services_by_staff.get(str(staff_id)) or ()
    minutes: list[float] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        service_id = normalize_identifier(row.get("service_id") or row.get("id"))
        if service_id is None:
            continue
        if allowed is not None and service_id not in allowed:
            continue
        if catalog.timing_for(company_id, staff_id, service_id) is None:
            continue
        normative = services_normative(
            company_id, staff_id, {service_id: 1}, catalog
        )
        if normative.minutes is None:
            continue
        if normative.minutes <= 0:
            continue
        minutes.append(float(normative.minutes))
    return tuple(minutes), True


def _day_need(
    row: MasterDayLoad,
    *,
    threshold_percent: int,
    normatives: tuple[float, ...],
    catalog_available: bool,
    catalog_present: bool,
) -> MasterDayNeed:
    load = row.effective_load_percent

    def build(has_need: bool, reason: str, fits: bool = False) -> MasterDayNeed:
        smallest = min(normatives) if normatives else None
        return MasterDayNeed(
            day=row.day,
            staff_id=row.staff_id,
            has_need=has_need,
            effective_load_percent=load,
            threshold_percent=threshold_percent,
            free_minutes=row.free_minutes,
            free_intervals=row.free_intervals,
            fully_booked=row.fully_booked,
            fits_at_least_one_service=fits,
            reason=reason,
            min_service_minutes=smallest,
            staff_name=row.staff_name,
        )

    # 1. Недостоверная строка: «нет данных» не выдаётся за «свободно».
    if not row.reliable:
        return build(False, REASON_UNRELIABLE)

    # 2. Нет каталога таймингов: нельзя доказать, что услуга помещается.
    if not catalog_present or not catalog_available:
        return build(False, REASON_NO_TIMING)

    # 3. Загрузка неизвестна: порог применить нельзя, потребность не выводим.
    if load is None:
        return build(False, REASON_UNKNOWN_LOAD)

    # 4. Порог: загрузка не ниже 75% — мастера в этот день не трогаем.
    if load >= threshold_percent:
        return build(False, REASON_BUSY)

    # 5. Нет свободных интервалов.
    if not row.has_free_resource or not row.free_intervals:
        return build(False, REASON_NO_FREE)

    # 6. У мастера нет ни одной услуги с известным таймингом.
    if not normatives:
        return build(False, REASON_NO_SERVICES)

    # 7. Интервал должен вмещать хотя бы одну услугу мастера (не дробим).
    longest = max(
        (interval.duration_minutes for interval in row.free_intervals),
        default=0.0,
    )
    smallest_service = min(normatives)
    if longest < smallest_service:
        return build(False, REASON_TOO_SHORT)
    return build(True, REASON_HAS_NEED, fits=True)


def build_master_need(
    master_load: MasterLoad,
    *,
    company_id: str | None = None,
    timing_catalog: ServiceCatalog | None = None,
    services_by_staff: Mapping[str, Iterable[Any]] | None = None,
    threshold_percent: int | None = None,
    needed_services: Iterable[str] | None = None,
) -> tuple[MasterNeed, ...]:
    """Потребность каждого мастера по трём дням.

    ``needed_services`` — необязательный фильтр услуг: если он передан,
    проверка вместимости учитывает только эти ``service_id``.
    Порог берётся из ``threshold_percent`` либо из
    `MASTER_NEED_LOAD_THRESHOLD_PERCENT` (по умолчанию 75).
    """
    threshold = (
        need_threshold_from_env()
        if threshold_percent is None
        else _validate_threshold(threshold_percent)
    )
    source_company = str(company_id or master_load.company_id)
    allowed = {
        value
        for value in (normalize_identifier(item) for item in (needed_services or ()))
        if value
    }

    results: list[MasterNeed] = []
    for staff_id, rows in master_load.by_staff.items():
        catalog_present = timing_catalog is not None
        normatives, catalog_available = _staff_service_normatives(
            source_company,
            staff_id,
            catalog=timing_catalog,
            services_by_staff=services_by_staff,
            allowed=allowed or None,
        )
        day_needs = tuple(
            _day_need(
                row,
                threshold_percent=threshold,
                normatives=normatives,
                catalog_available=catalog_available,
                catalog_present=catalog_present,
            )
            for row in rows
        )
        notices: list[str] = []
        if catalog_present and not catalog_available:
            notices.append(
                f"Мастер {staff_id}: каталог таймингов недоступен — "
                "потребность не определяется."
            )
        if catalog_present and not normatives:
            notices.append(
                f"Мастер {staff_id}: нет ни одной услуги с известным таймингом."
            )
        results.append(
            MasterNeed(
                staff_id=staff_id,
                days=master_load.days,
                day_needs=day_needs,
                has_need_any_day=any(item.has_need for item in day_needs),
                threshold_percent=threshold,
                notices=tuple(notices),
                catalog_available=catalog_available,
                staff_name=(
                    rows[0].staff_name if rows else ""
                ),
            )
        )
    return tuple(results)


def _validate_threshold(value: Any) -> int:
    try:
        threshold = int(value)
    except (TypeError, ValueError) as exc:
        raise MasterNeedConfigError(
            f"Порог должен быть целым числом от {MIN_THRESHOLD_PERCENT} "
            f"до {MAX_THRESHOLD_PERCENT}, получено «{value}»."
        ) from exc
    if not MIN_THRESHOLD_PERCENT <= threshold <= MAX_THRESHOLD_PERCENT:
        raise MasterNeedConfigError(
            f"Порог должен быть от {MIN_THRESHOLD_PERCENT} до "
            f"{MAX_THRESHOLD_PERCENT}, получено {threshold}."
        )
    return threshold
