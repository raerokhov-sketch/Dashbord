"""Проверка реальных смен мастеров на сегодня и два следующих дня.

Источник — документированный метод «График работы сотрудника»:
``GET /company/{company_id}/staff/schedule`` с ``start_date``, ``end_date`` и
``include[]=busy_intervals&include[]=off_day_type``. Ответ содержит по строке
на сотрудника и дату: ``slots`` (рабочие интервалы), ``busy_intervals``
(занятости записями/событиями) и ``off_day_type``. Полнота ответа проверяется
по ``meta.count``: пагинации у метода нет.

Смены берутся только из этого источника. Записи и точки ``/book_times``
сменами не считаются, расчёты расписания, загрузки, свободных окон и переносов
не изменяются.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import export_yclients as yclients
from dashboard.records_check import branch_days, technical_staff_ids
from dashboard.service_timings import normalize_identifier


DAYS_AHEAD = 3
NO_DATA = "нет данных"
SCHEDULE_PATH = "/company/{company_id}/staff/schedule"

STATE_SHIFT = "shift"
STATE_DAY_OFF = "no_intervals"
STATE_UNKNOWN = "unknown"

STATE_TITLES = {
    STATE_SHIFT: "Смена",
    STATE_DAY_OFF: "Выходной (подтверждён ответом)",
    STATE_UNKNOWN: NO_DATA,
}

# Строка отсутствует в ответе: описание метода не подтверждает, что это
# выходной, поэтому такое состояние остаётся неизвестным.
UNKNOWN_NOTE = (
    "Нет строки в ответе метода: отсутствие смены не подтверждено."
)
OFF_DAY_NOTE = "Ответ содержит строку без рабочих интервалов."

RECORD_ENTITY_TYPE = "record"
# Типы занятости, которые не являются записью, показываются как
# перерывы/занятости. Значения берутся из ответа, без догадок.
BUSY_ENTITY_TITLES = {
    RECORD_ENTITY_TYPE: "запись",
    "activity": "активность",
}


class ShiftsCheckError(Exception):
    """Не удалось получить смены мастеров."""


@dataclass(frozen=True)
class ShiftInterval:
    """Рабочий интервал в минутах от начала суток."""

    start_minutes: int
    end_minutes: int

    @property
    def duration_minutes(self) -> int:
        return self.end_minutes - self.start_minutes


@dataclass(frozen=True)
class BusyInterval:
    """Интервал занятости из ``busy_intervals``."""

    entity_type: str
    entity_id: str | None
    start_minutes: int
    end_minutes: int

    @property
    def is_break(self) -> bool:
        """Перерыв/активность: любая занятость, кроме записи."""
        return self.entity_type != RECORD_ENTITY_TYPE


@dataclass(frozen=True)
class StaffShiftRow:
    day: date
    staff_id: str
    staff_name: str
    state: str
    intervals: tuple[ShiftInterval, ...] = ()
    busy: tuple[BusyInterval, ...] | None = None
    off_day_type: str | None = None
    note: str | None = None

    @property
    def shift_minutes(self) -> int | None:
        if self.state != STATE_SHIFT:
            return None
        return sum(interval.duration_minutes for interval in self.intervals)

    @property
    def breaks(self) -> tuple[BusyInterval, ...] | None:
        """Перерывы/занятости; ``None`` — источник интервалы не вернул."""
        if self.busy is None:
            return None
        return tuple(interval for interval in self.busy if interval.is_break)


@dataclass(frozen=True)
class ShiftsCheck:
    company_id: str
    timezone_name: str
    days: tuple[date, ...]
    loaded_at: datetime
    rows: tuple[StaffShiftRow, ...]
    technical_staff_ids: tuple[str, ...]
    busy_included: bool
    off_day_type_included: bool

    @property
    def loaded_at_local(self) -> datetime:
        return self.loaded_at.astimezone(ZoneInfo(self.timezone_name))

    def count(self, state: str) -> int:
        return sum(1 for row in self.rows if row.state == state)


@dataclass(frozen=True)
class _ParsedDay:
    intervals: tuple[ShiftInterval, ...]
    busy: tuple[BusyInterval, ...] | None
    off_day_type: str | None


@dataclass(frozen=True)
class FeedShiftSelection:
    """Состав основной ленты по подтверждённым сменам на одну дату."""

    day: date
    staff_ids: tuple[str, ...]
    confirmed_staff_ids: tuple[str, ...]
    unknown_staff_ids: tuple[str, ...]
    day_off_staff_ids: tuple[str, ...]
    technical_staff_ids: tuple[str, ...]
    shifts_known: bool
    message: str | None


FEED_SHIFTS_MISSING = (
    "График смен не загружен: смены не подтверждены и мастера не считаются "
    "выходными. Показан прежний состав без подтверждения графика."
)


def format_clock(minutes: int) -> str:
    """Минуты от начала суток в ``ЧЧ:ММ`` (``24:00`` для конца суток)."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_clock(value: Any) -> int | None:
    """Разобрать ``ЧЧ:ММ`` или ``ЧЧ:ММ:СС`` в минуты от начала суток."""
    text = str(value).strip() if value is not None else ""
    parts = text.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2]) if len(parts) == 3 else 0
    except (TypeError, ValueError):
        return None
    if hours < 0 or hours > 24 or minutes < 0 or minutes > 59:
        return None
    if seconds < 0 or seconds > 59:
        return None
    total = hours * 60 + minutes
    if total > 24 * 60:
        return None
    return total


def fetch_staff_schedule(
    session: Any,
    company_id: str,
    start_date: date,
    end_date: date,
    *,
    include_busy: bool = True,
    include_off_day: bool = True,
) -> list[dict[str, Any]]:
    """Запросить графики сотрудников и подтвердить полноту ответа."""
    if start_date > end_date:
        raise ShiftsCheckError("Начало периода не может быть позже его окончания.")

    params: dict[str, Any] = {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }
    includes = [
        name
        for name, enabled in (
            ("busy_intervals", include_busy),
            ("off_day_type", include_off_day),
        )
        if enabled
    ]
    if includes:
        params["include[]"] = includes

    try:
        payload = yclients.api_get(
            session,
            SCHEDULE_PATH.format(company_id=company_id),
            params=params,
        )
    except yclients.YClientsError as exc:
        raise ShiftsCheckError(str(exc)) from exc

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ShiftsCheckError(
            "API вернул некорректный список графиков сотрудников."
        )
    rows = [row for row in data if isinstance(row, dict)]
    if len(rows) != len(data):
        raise ShiftsCheckError(
            "API вернул некорректную строку графика сотрудника."
        )

    meta = payload.get("meta") if isinstance(payload, dict) else None
    raw_count = meta.get("count") if isinstance(meta, dict) else None
    try:
        response_count = int(raw_count)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ShiftsCheckError(
            "API не подтвердил полноту ответа графиков: нет количества строк."
        ) from exc
    if response_count != len(rows):
        raise ShiftsCheckError(
            "Неполный ответ графиков сотрудников: "
            f"получено {len(rows)} из {response_count}."
        )
    return rows


def build_shifts_check(
    *,
    company_id: str,
    days: Iterable[date],
    staff: Iterable[dict[str, Any]],
    schedule_rows: Iterable[dict[str, Any]],
    timezone_name: str,
    busy_included: bool = True,
    off_day_type_included: bool = True,
    loaded_at: datetime | None = None,
) -> ShiftsCheck:
    """Собрать таблицу смен из ответа API. Сетевых запросов нет."""
    try:
        ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ShiftsCheckError(
            f"Неизвестный часовой пояс филиала {company_id}: {timezone_name}."
        ) from exc

    day_list = tuple(days)
    excluded = technical_staff_ids(staff)
    names = {
        staff_id: str(item.get("name") or "Мастер")
        for item in staff
        if isinstance(item, dict)
        and (staff_id := normalize_identifier(item.get("id"))) is not None
    }

    parsed: dict[tuple[str, date], _ParsedDay] = {}
    for row in schedule_rows:
        if not isinstance(row, dict):
            raise ShiftsCheckError("API вернул некорректную строку графика.")
        staff_id = normalize_identifier(row.get("staff_id"))
        if staff_id is None:
            raise ShiftsCheckError("Строка графика без staff_id.")
        day = _parse_day_value(row.get("date"))
        key = (staff_id, day)
        if key in parsed:
            raise ShiftsCheckError(
                f"Ответ содержит повторную строку графика: "
                f"staff_id {staff_id}, {day.isoformat()}."
            )
        parsed[key] = _parse_schedule_row(row, staff_id=staff_id, day=day)
        if staff_id not in names and staff_id not in excluded:
            # Смена есть в ответе, но сотрудника нет в активном списке:
            # строку не скрываем, а подписываем по staff_id.
            names[staff_id] = f"Мастер {staff_id}"

    ordered_staff = sorted(
        (
            (staff_id, name)
            for staff_id, name in names.items()
            if staff_id not in excluded
        ),
        key=lambda item: (item[1].casefold(), item[0]),
    )

    rows: list[StaffShiftRow] = []
    for day in day_list:
        for staff_id, staff_name in ordered_staff:
            parsed_day = parsed.get((staff_id, day))
            rows.append(
                _build_row(
                    day=day,
                    staff_id=staff_id,
                    staff_name=staff_name,
                    parsed_day=parsed_day,
                )
            )

    return ShiftsCheck(
        company_id=company_id,
        timezone_name=timezone_name,
        days=day_list,
        loaded_at=loaded_at or datetime.now(timezone.utc),
        rows=tuple(rows),
        technical_staff_ids=tuple(sorted(excluded)),
        busy_included=busy_included,
        off_day_type_included=off_day_type_included,
    )


def load_shifts_check(
    company_id: str | int = yclients.COMPANY_ID,
    *,
    start_day: date | None = None,
) -> ShiftsCheck:
    """Загрузить смены филиала через существующий API-клиент.

    ``start_day`` задаёт первый день трёхдневного окна (по умолчанию — сегодня
    по часовому поясу филиала). Один запрос обслуживает и таблицу «Проверка
    смен», и основную ленту: отдельного загрузчика нет.
    """
    normalized_company_id = normalize_identifier(company_id)
    if normalized_company_id is None:
        raise ShiftsCheckError("Не задан корректный ID филиала.")

    # Импорт внутри функции: не тянуть Streamlit-независимый модуль зря.
    from dashboard.yclients_data import fetch_company_timezones

    try:
        config = yclients.load_config()
        session = yclients.build_session(
            config["partner_token"], config["user_token"]
        )
        del config
        timezone_name = fetch_company_timezones([normalized_company_id])[
            normalized_company_id
        ]
        period = branch_days(start_day, timezone_name)
        staff = yclients.fetch_all_staff(session, normalized_company_id)
        schedule_rows = fetch_staff_schedule(
            session,
            normalized_company_id,
            period[0],
            period[-1],
        )
    except ShiftsCheckError:
        raise
    except yclients.YClientsError as exc:
        raise ShiftsCheckError(str(exc)) from exc

    return build_shifts_check(
        company_id=normalized_company_id,
        days=period,
        staff=staff,
        schedule_rows=schedule_rows,
        timezone_name=timezone_name,
    )


def select_feed_shifts(
    *,
    day: date,
    shifts: ShiftsCheck | None,
    staff: Iterable[dict[str, Any]],
    error: str | None = None,
) -> FeedShiftSelection:
    """Определить состав основной ленты по подтверждённым сменам на дату.

    В ленту попадают только мастера с подтверждённой непустой сменой, включая
    полностью занятых и мастеров без записей. Отсутствие строки в ответе или
    ошибка загрузки не превращаются в выходной: такие мастера в ленту не
    попадают, а результат помечается как неизвестный.
    """
    staff_items = tuple(item for item in staff if isinstance(item, dict))
    known_names = {
        staff_id: str(item.get("name") or "Мастер")
        for item in staff_items
        if (staff_id := normalize_identifier(item.get("id"))) is not None
    }
    excluded = technical_staff_ids(staff_items)
    # Без подтверждённого графика состав ленты не сужается: сохраняется прежнее
    # поведение, а неизвестность показывается предупреждением.
    fallback = tuple(
        staff_id for staff_id in known_names if staff_id not in excluded
    )

    if shifts is None:
        return FeedShiftSelection(
            day=day,
            staff_ids=fallback,
            confirmed_staff_ids=(),
            unknown_staff_ids=(),
            day_off_staff_ids=(),
            technical_staff_ids=tuple(sorted(excluded)),
            shifts_known=False,
            message=error or FEED_SHIFTS_MISSING,
        )

    day_rows = tuple(row for row in shifts.rows if row.day == day)
    if not day_rows:
        return FeedShiftSelection(
            day=day,
            staff_ids=fallback,
            confirmed_staff_ids=(),
            unknown_staff_ids=(),
            day_off_staff_ids=(),
            technical_staff_ids=shifts.technical_staff_ids,
            shifts_known=False,
            message=f"График смен на {day:%d.%m.%Y} не получен.",
        )

    confirmed = tuple(
        row.staff_id
        for row in day_rows
        if row.state == STATE_SHIFT and row.staff_id not in excluded
    )
    unknown = tuple(
        row.staff_id
        for row in day_rows
        if row.state == STATE_UNKNOWN and row.staff_id not in excluded
    )
    day_off = tuple(
        row.staff_id
        for row in day_rows
        if row.state == STATE_DAY_OFF and row.staff_id not in excluded
    )
    message = None
    if unknown:
        names = [
            _display_name(row, known_names) for row in day_rows
            if row.state == STATE_UNKNOWN
        ]
        shown = ", ".join(names[:3])
        if len(names) > 3:
            shown += f" и ещё {len(names) - 3}"
        message = (
            f"Неизвестные данные о смене: {len(unknown)} ({shown}). "
            "Это не подтверждённый выходной."
        )
    return FeedShiftSelection(
        day=day,
        staff_ids=confirmed,
        confirmed_staff_ids=confirmed,
        unknown_staff_ids=unknown,
        day_off_staff_ids=day_off,
        technical_staff_ids=shifts.technical_staff_ids,
        shifts_known=True,
        message=message,
    )


def _display_name(
    row: StaffShiftRow,
    known_names: dict[str, str],
) -> str:
    return known_names.get(row.staff_id) or row.staff_name


def _build_row(
    *,
    day: date,
    staff_id: str,
    staff_name: str,
    parsed_day: _ParsedDay | None,
) -> StaffShiftRow:
    if parsed_day is None:
        return StaffShiftRow(
            day=day,
            staff_id=staff_id,
            staff_name=staff_name,
            state=STATE_UNKNOWN,
            note=UNKNOWN_NOTE,
        )
    if not parsed_day.intervals:
        return StaffShiftRow(
            day=day,
            staff_id=staff_id,
            staff_name=staff_name,
            state=STATE_DAY_OFF,
            busy=parsed_day.busy,
            off_day_type=parsed_day.off_day_type,
            note=OFF_DAY_NOTE,
        )
    return StaffShiftRow(
        day=day,
        staff_id=staff_id,
        staff_name=staff_name,
        state=STATE_SHIFT,
        intervals=parsed_day.intervals,
        busy=parsed_day.busy,
        off_day_type=parsed_day.off_day_type,
    )


def _parse_schedule_row(
    row: dict[str, Any],
    *,
    staff_id: str,
    day: date,
) -> _ParsedDay:
    context = f"staff_id {staff_id}, {day.isoformat()}"
    slots = row.get("slots")
    if not isinstance(slots, list):
        raise ShiftsCheckError(f"Строка графика без списка интервалов: {context}.")
    intervals = tuple(
        _parse_interval(item, context=f"{context}, slots")
        for item in slots
    )
    busy: tuple[BusyInterval, ...] | None = None
    if "busy_intervals" in row:
        raw_busy = row.get("busy_intervals")
        if raw_busy is None:
            # Источник не вернул занятость: это не подтверждённое отсутствие
            # перерывов, а «нет данных».
            busy = None
        elif isinstance(raw_busy, list):
            busy = tuple(
                _parse_busy(item, context=f"{context}, busy_intervals")
                for item in raw_busy
            )
        else:
            raise ShiftsCheckError(
                f"Строка графика с некорректными интервалами занятости: {context}."
            )
    off_day_type = row.get("off_day_type")
    return _ParsedDay(
        intervals=intervals,
        busy=busy,
        off_day_type=(
            None if off_day_type is None else str(off_day_type).strip() or None
        ),
    )


def _parse_interval(item: Any, *, context: str) -> ShiftInterval:
    if not isinstance(item, dict):
        raise ShiftsCheckError(f"Некорректный рабочий интервал: {context}.")
    start = parse_clock(item.get("from"))
    end = parse_clock(item.get("to"))
    if start is None or end is None or end <= start:
        raise ShiftsCheckError(
            "Некорректные границы рабочего интервала "
            f"{item.get('from')!r}—{item.get('to')!r}: {context}."
        )
    return ShiftInterval(start_minutes=start, end_minutes=end)


def _parse_busy(item: Any, *, context: str) -> BusyInterval:
    if not isinstance(item, dict):
        raise ShiftsCheckError(f"Некорректный интервал занятости: {context}.")
    entity_type = str(item.get("entity_type") or "").strip()
    if not entity_type:
        raise ShiftsCheckError(
            f"Интервал занятости без типа сущности: {context}."
        )
    start = parse_clock(item.get("from"))
    end = parse_clock(item.get("to"))
    if start is None or end is None or end <= start:
        raise ShiftsCheckError(
            "Некорректные границы интервала занятости "
            f"{item.get('from')!r}—{item.get('to')!r}: {context}."
        )
    return BusyInterval(
        entity_type=entity_type,
        entity_id=normalize_identifier(item.get("entity_id")),
        start_minutes=start,
        end_minutes=end,
    )


def _parse_day_value(value: Any) -> date:
    text = str(value).strip()[:10] if value is not None else ""
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ShiftsCheckError(
            f"Некорректная дата в строке графика: {value!r}."
        ) from exc
