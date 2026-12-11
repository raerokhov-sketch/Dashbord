"""Загруженность мастера по дням трёхдневного горизонта.

Модуль ничего не загружает: единственный вход — уже собранный
`dashboard.load_check.LoadCheck` (смены «График работы сотрудника» плюс
записи журнала). Новых расчётов занятости здесь нет: `load_check` уже вычел
записи и подтверждённые перерывы из рабочих интервалов, склеил пересечения
и посчитал проценты.

Задача модуля — дать по строке на пару «день × мастер» с фактами: свободные
интервалы, свободные минуты, загрузка и явный признак достоверности.

Порог «есть потребность» (75%) здесь **не применяется**: это правило
Stage 2 (`dashboard/master_need.py`). Причина разделения — порог нельзя
применять к недостоверной строке: при `reliable = False` производные
значения (`occupied_minutes`, `free_minutes`, `free_intervals`,
`effective_load_percent`) остаются `None`, а не превращаются в ноль.

Горизонт — ровно три дня (`LoadCheck.days`). Сеть не вызывается, файлы
не читаются и не пишутся, исходный `LoadCheck` не изменяется.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Mapping

from dashboard.discount_policy import master_load_percent
from dashboard.load_check import (
    LoadCheck,
    LoadWarning,
    MinuteInterval,
    StaffLoadRow,
)

# Горизонт новой логики: сегодня, завтра, послезавтра.
EXPECTED_DAYS = 3


@dataclass(frozen=True)
class MasterDayLoad:
    """Факты загрузки одного мастера за один день.

    ``effective_load_percent`` считается существующей
    ``discount_policy.master_load_percent``: доля свободного времени точнее
    округлённого процента строки, поэтому она приоритетнее. Своей формулы
    здесь нет.
    """

    day: date
    staff_id: str
    staff_name: str
    reliable: bool
    available_minutes: float
    occupied_minutes: float | None
    free_minutes: float | None
    free_intervals: tuple[MinuteInterval, ...] | None
    load_percent: int | None
    effective_load_percent: float | None
    has_free_resource: bool
    fully_booked: bool
    warnings: tuple[LoadWarning, ...] = ()

    @property
    def has_warnings(self) -> bool:
        return bool(self.warnings)

    @property
    def free_intervals_count(self) -> int:
        """Сколько свободных интервалов известно; при недоверии — 0."""
        return len(self.free_intervals or ())


@dataclass(frozen=True)
class MasterLoad:
    """Загруженность всех мастеров за три дня.

    ``rows`` — по строке на пару «день × мастер» в порядке источника.
    ``by_staff`` — те же строки, сгруппированные по мастеру и упорядоченные
    календарно. Мастер без подтверждённой смены в день в `LoadCheck` не
    попадает, поэтому и строки за этот день нет: отсутствие строки означает
    «неизвестно», а не выходной.
    """

    company_id: str
    days: tuple[date, ...]
    rows: tuple[MasterDayLoad, ...]
    by_staff: Mapping[str, tuple[MasterDayLoad, ...]] = field(default_factory=dict)
    sourced_at: datetime | None = None
    notices: tuple[str, ...] = ()

    def _day_order(self, day: date) -> tuple[int, date]:
        try:
            return (self.days.index(day), day)
        except ValueError:
            return (len(self.days), day)

    def day_row(self, staff_id: str, day: date) -> MasterDayLoad | None:
        """Строка мастера за конкретный день; `None` — данных нет."""
        for item in self.by_staff.get(str(staff_id), ()):
            if item.day == day:
                return item
        return None

    def staff_days(self, staff_id: str) -> tuple[MasterDayLoad, ...]:
        """Все известные дни мастера, упорядоченные по горизонту."""
        return tuple(
            sorted(
                self.by_staff.get(str(staff_id), ()),
                key=lambda item: self._day_order(item.day),
            )
        )

    @property
    def staff_ids(self) -> tuple[str, ...]:
        return tuple(self.by_staff)


def _day_load(row: StaffLoadRow) -> MasterDayLoad:
    """Привести строку загрузки к фактам без порога потребности."""
    dependable = bool(row.reliable)
    # Недостоверная строка не даёт ни свободных минут, ни интервалов:
    # «нет данных» нельзя показывать как «свободно».
    free_intervals = row.free_intervals if dependable else None
    free_minutes = row.free_minutes if dependable else None
    occupied_minutes = row.occupied_minutes if dependable else None
    effective = master_load_percent(
        row.load_percent,
        free_minutes,
        row.available_minutes,
    )
    has_free = dependable and bool(free_intervals) and (free_minutes or 0) > 0
    fully_booked = (
        dependable
        and row.available_minutes > 0
        and (free_minutes or 0) == 0
    )
    return MasterDayLoad(
        day=row.day,
        staff_id=str(row.staff_id),
        staff_name=row.staff_name,
        reliable=dependable,
        available_minutes=row.available_minutes,
        occupied_minutes=occupied_minutes,
        free_minutes=free_minutes,
        free_intervals=free_intervals,
        load_percent=row.load_percent,
        effective_load_percent=effective,
        has_free_resource=has_free,
        fully_booked=fully_booked,
        warnings=tuple(row.warnings),
    )


def build_master_load(
    load_check: LoadCheck,
    *,
    now: datetime | None = None,
) -> MasterLoad:
    """Собрать загруженность мастеров из готового `LoadCheck`.

    ``now`` нужен только для отметки времени сборки (диагностика); на расчёт
    не влияет. Сетевых запросов нет, `load_check` не изменяется.
    """
    days = tuple(load_check.days)
    day_set = set(days)
    notices: list[str] = []
    if len(days) != EXPECTED_DAYS:
        notices.append(
            f"Горизонт содержит {len(days)} дн. вместо {EXPECTED_DAYS}: "
            "новая логика рассчитана ровно на три дня."
        )

    rows: list[MasterDayLoad] = []
    ignored = 0
    for source_row in load_check.rows:
        if source_row.day not in day_set:
            # Строка вне горизонта не участвует: подбор идёт только по трём дням.
            ignored += 1
            continue
        rows.append(_day_load(source_row))
    if ignored:
        notices.append(
            f"Проигнорировано строк вне трёхдневного горизонта: {ignored}."
        )

    grouped: dict[str, list[MasterDayLoad]] = {}
    for item in rows:
        grouped.setdefault(item.staff_id, []).append(item)
    by_staff = {
        staff_id: tuple(
            sorted(items, key=lambda entry: (days.index(entry.day), entry.day))
        )
        for staff_id, items in grouped.items()
    }

    return MasterLoad(
        company_id=str(load_check.company_id),
        days=days,
        rows=tuple(rows),
        by_staff=by_staff,
        sourced_at=now,
        notices=tuple(notices),
    )
