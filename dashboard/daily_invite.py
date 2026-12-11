"""«Кого позвать» по дням: очередь кандидатов мастера на день без привязки к окну.

Задача — дозагрузка мастера. Клиент не привязывается к конкретному окну:
он попадает в очередь мастера на день, если норматив его услуг целиком
помещается в один свободный интервал мастера. Интервалы не дробятся и не
создаются заново: берутся готовые окна из смен и записей YCLIENTS.

Правила подбора не меняются: причины, привязка к мастеру, замена
уволенного, медианы, стадии, приоритеты, услуги последнего визита и
нормативы считает тот же код `dashboard/who_to_invite.py`. Здесь только
подставляется дневной фонд вместо длительности окна.

Лимит приглашений задаёт объём очереди. Ожидаемая конверсия (по умолчанию
20%) определяет бюджет приглашений мастера на день:
`фонд × 100 / конверсия` минут (при 20% — ×5). Клиенты идут по стадии и
приоритету, персональные клиенты мастера — первыми; клиент занимает бюджет,
только если норматив помещается в свободный интервал и в остаток бюджета.
Если бюджет мастера исчерпан, обычный клиент пробует других подходящих
мастеров и дни горизонта; оставшиеся показываются в блоке «Кандидаты без
окна» с причиной «бюджет приглашений дня исчерпан». «Сверх лимита» клиенты
не помечаются.

Время клиенту не назначается и не бронируется. Для сообщения предлагаются
варианты начала записи: основное окно мастера и до двух реальных свободных
окон других мастеров того же направления (персональному клиенту — только его
мастер). Прошедшее время и время раньше разрешённого не предлагаются: сегодня
начало не раньше 12:00 (или ближайшего будущего 15-минутного интервала),
завтра и послезавтра — не раньше 10:00. Горизонт — сегодня, завтра и
послезавтра.

Модуль ничего не отправляет, не создаёт записей и не обращается к сети.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Iterable, Mapping, Sequence

from dashboard.client_profiles import CHURN_STOPPED, ClientProfile
from dashboard.call_results import RESULT_BOOKED, RESULT_REFUSED, RESULT_RESCHEDULED
from dashboard.invite_marks import mark_key, parse_key
from dashboard.service_timings import ServiceCatalog
from dashboard.who_to_invite import (
    DEFAULT_HORIZON_DAYS,
    DUE_LEAD_DAYS,
    FreeWindow,
    Invitee,
    UnplacedClient,
    WhoToInvite,
    WindowSuggestion,
    _candidate_order,
    _check_horizon,
    _duplicate_counts,
    _former_master,
    _invitee_key,
    _prepare_windows,
    _window_order_key,
    build_who_to_invite,
    message_start_threshold,
)

CONVERSION_ENV = "WHO_TO_INVITE_CONVERSION_PERCENT"
DEFAULT_CONVERSION_PERCENT = 20
MIN_CONVERSION_PERCENT = 1
MAX_CONVERSION_PERCENT = 100

MODE_ENV = "WHO_TO_INVITE_MODE"
MODE_DAY = "day"
MODE_WINDOW = "window"
DEFAULT_MODE = MODE_DAY

MAX_START_VARIANTS = 3
# Обычному клиенту добавляются окна других мастеров того же направления.
MAX_OTHER_MASTER_VARIANTS = 2
MAX_ALSO_ITEMS = 4

# Пауза после обработки: клиент с отметкой «Обработано» или результатом звонка
# не попадает в очередь 21 полный календарный день. Обработанный 2 декабря не
# появляется до 23 декабря включительно (возвращается 24-го). Исключение —
# пара «клиент + филиал + направление». Число дней настраивается переменной
# окружения WHO_TO_INVITE_PAUSE_DAYS (1–365), по умолчанию 21.
PAUSE_DAYS_ENV = "WHO_TO_INVITE_PAUSE_DAYS"
DEFAULT_PAUSE_DAYS = 21
MIN_PAUSE_DAYS = 1
MAX_PAUSE_DAYS = 365
PAUSE_DAYS = DEFAULT_PAUSE_DAYS

# Части дня для выбора вариантов начала: утро, день, вечер.
DAY_PARTS: tuple[tuple[str, time, time], ...] = (
    ("утро", time(0, 0), time(12, 0)),
    ("день", time(12, 0), time(17, 0)),
    ("вечер", time(17, 0), time.max),
)

REASON_NO_FIT_INTERVAL = "ни один интервал не вмещает норматив целиком"
REASON_NO_BUDGET = "бюджет приглашений дня исчерпан"
REASON_NO_CATALOG = "нет каталога таймингов"
REASON_NO_FUND = "нет готовых окон"
REASON_NO_MASTER = (
    "нет мастера с подходящим дневным фондом: норматив не помещается "
    "или клиент привязан к другому мастеру"
)
DAILY_NOTICE = (
    "Очередь на день: клиент не привязан к окну, время ему не назначается — "
    "конкретное время администратор выбирает при звонке или сообщении."
)

_EPSILON = 1e-6


class DailyInviteConfigError(ValueError):
    """Настройка подбора по дням задана некорректно."""


def validate_conversion_percent(value: Any) -> int:
    text = str(value).strip().rstrip("%").strip()
    try:
        percent = int(text)
    except (TypeError, ValueError) as exc:
        raise DailyInviteConfigError(
            f"Коэффициент конверсии должен быть целым числом от "
            f"{MIN_CONVERSION_PERCENT} до {MAX_CONVERSION_PERCENT}, "
            f"получено «{value}»."
        ) from exc
    if not MIN_CONVERSION_PERCENT <= percent <= MAX_CONVERSION_PERCENT:
        raise DailyInviteConfigError(
            f"Коэффициент конверсии должен быть от {MIN_CONVERSION_PERCENT} "
            f"до {MAX_CONVERSION_PERCENT}, получено {percent}."
        )
    return percent


def conversion_percent_from_env(value: str | None = None) -> int:
    """Ожидаемая конверсия из `WHO_TO_INVITE_CONVERSION_PERCENT` (по умолчанию 20).

    Неверное значение отклоняется, а не заменяется «похожим»: иначе лимит
    приглашений менялся бы без ведома администратора.
    """
    raw = value if value is not None else os.getenv(CONVERSION_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_CONVERSION_PERCENT
    return validate_conversion_percent(raw)


def validate_pause_days(value: Any) -> int:
    """Проверить число дней паузы после обработки: целое от 1 до 365."""
    text = str(value).strip()
    try:
        days = int(text)
    except (TypeError, ValueError) as exc:
        raise DailyInviteConfigError(
            f"Пауза после обработки должна быть целым числом от "
            f"{MIN_PAUSE_DAYS} до {MAX_PAUSE_DAYS} дней, получено «{value}»."
        ) from exc
    if not MIN_PAUSE_DAYS <= days <= MAX_PAUSE_DAYS:
        raise DailyInviteConfigError(
            f"Пауза после обработки должна быть от {MIN_PAUSE_DAYS} до "
            f"{MAX_PAUSE_DAYS} дней, получено {days}."
        )
    return days


def pause_days_from_env(value: str | None = None) -> int:
    """Число дней паузы из `WHO_TO_INVITE_PAUSE_DAYS` (по умолчанию 21).

    Неверное значение отклоняется, а не заменяется «похожим»: иначе пауза
    менялась бы без ведома администратора.
    """
    raw = value if value is not None else os.getenv(PAUSE_DAYS_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_PAUSE_DAYS
    return validate_pause_days(raw)


def invite_mode_from_env(value: str | None = None) -> str:
    """Режим подбора из `WHO_TO_INVITE_MODE`: `day` (по умолчанию) или `window`."""
    raw = value if value is not None else os.getenv(MODE_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_MODE
    mode = str(raw).strip().lower()
    if mode not in (MODE_DAY, MODE_WINDOW):
        raise DailyInviteConfigError(
            f"{MODE_ENV} должен быть «{MODE_DAY}» или «{MODE_WINDOW}», "
            f"получено «{raw}»."
        )
    return mode


def _clock(moment: datetime) -> str:
    return f"{moment:%H:%M}"


def _minutes_text(value: float) -> str:
    return f"{value:g}"


def _comparable(value: datetime, like: datetime) -> datetime:
    """Привести момент к виду `like` (aware/naive), не сдвигая время."""
    if (value.tzinfo is None) == (like.tzinfo is None):
        return value
    if like.tzinfo is None:
        return value.replace(tzinfo=None)
    return value.replace(tzinfo=like.tzinfo)


def earliest_start(now: datetime, day: date | None = None) -> datetime:
    """Самое раннее начало записи для дня окна, а не только «сейчас».

    Сегодня минимальное начало — 12:00; если сейчас уже позже, берётся
    ближайший будущий 15-минутный интервал (прошедшее время запрещено).
    Завтра и послезавтра — не раньше 10:00. ``day`` по умолчанию — сегодня.
    """
    return message_start_threshold(now, day or now.date())


def pause_until_day(
    processed: date | datetime,
    *,
    days: int | None = None,
) -> date:
    """Последний день паузы: дата обработки + N полных календарных дней.

    Клиент, обработанный 2 декабря, при паузе 21 день не появляется до
    23 декабря включительно (возвращается 24-го). ``days`` по умолчанию —
    `WHO_TO_INVITE_PAUSE_DAYS` (21 день).
    """
    pause = pause_days_from_env() if days is None else validate_pause_days(days)
    day = processed.date() if isinstance(processed, datetime) else processed
    return day + timedelta(days=pause)


@dataclass(frozen=True)
class DayFund:
    """Свободное время мастера за день: интервалы и их суммарный фонд."""

    company_id: str
    staff_id: str
    staff_name: str
    day: date
    intervals: tuple[tuple[datetime, datetime], ...]

    @property
    def fund_minutes(self) -> float:
        return sum((end - start).total_seconds() / 60 for start, end in self.intervals)

    @property
    def intervals_text(self) -> tuple[str, ...]:
        return tuple(f"{_clock(start)}–{_clock(end)}" for start, end in self.intervals)

    def fitting(
        self,
        norm: float,
        earliest: datetime | None = None,
    ) -> tuple[tuple[datetime, datetime], ...]:
        """Интервалы, целиком вмещающие норматив; сегодня — не раньше `earliest`."""
        found: list[tuple[datetime, datetime]] = []
        for start, end in self.intervals:
            if earliest is not None:
                limit = _comparable(earliest, start)
                if start.date() == limit.date() and start < limit:
                    start = limit
            if (end - start).total_seconds() / 60 + _EPSILON >= norm:
                found.append((start, end))
        return tuple(found)


def build_day_funds(
    ready: Iterable[FreeWindow],
) -> dict[tuple[str, str, date], DayFund]:
    """Фонд по ключу «филиал, мастер, день» из готовых окон.

    Пересекающиеся интервалы (например, повтор одного окна) объединяются,
    чтобы не посчитать время дважды. Смежные интервалы остаются раздельными:
    новых окон не появляется.
    """
    grouped: dict[tuple[str, str, date], list[FreeWindow]] = {}
    for window in ready:
        grouped.setdefault(
            (window.company_id, window.staff_id, window.start.date()), []
        ).append(window)
    funds: dict[tuple[str, str, date], DayFund] = {}
    for key, items in grouped.items():
        items.sort(key=lambda item: (item.start, item.end))
        merged: list[tuple[datetime, datetime]] = []
        for item in items:
            if merged and item.start < merged[-1][1]:
                if item.end > merged[-1][1]:
                    merged[-1] = (merged[-1][0], item.end)
                continue
            merged.append((item.start, item.end))
        funds[key] = DayFund(
            company_id=key[0],
            staff_id=key[1],
            staff_name=items[0].staff_name,
            day=key[2],
            intervals=tuple(merged),
        )
    return funds


def _day_part(moment: datetime) -> str:
    for title, begin, finish in DAY_PARTS:
        if begin <= moment.time() < finish:
            return title
    return DAY_PARTS[-1][0]


def pick_starts(
    fitting: Sequence[tuple[datetime, datetime]],
    limit: int = MAX_START_VARIANTS,
) -> tuple[tuple[datetime, ...], str]:
    """Два-три варианта начала записи из подходящих интервалов.

    По одному самому раннему интервалу из каждой части дня (утро, день,
    вечер); если частей меньше трёх, добираются самые ранние из оставшихся.
    Возвращает времена начала и пояснение, почему выбраны именно они.
    """
    ordered = sorted(fitting, key=lambda pair: pair[0])
    chosen: list[tuple[datetime, datetime]] = []
    parts_used: list[str] = []
    for title, _begin, _finish in DAY_PARTS:
        pair = next((item for item in ordered if _day_part(item[0]) == title), None)
        if pair is not None and len(chosen) < limit:
            chosen.append(pair)
            parts_used.append(title)
    for pair in ordered:
        if len(chosen) >= limit:
            break
        if pair not in chosen:
            chosen.append(pair)
    chosen.sort(key=lambda pair: pair[0])
    total = len(ordered)
    if total <= limit:
        note = f"подходящих окон {total}, показаны все"
    else:
        note = (
            "по одному самому раннему окну из разных частей дня"
            + (f" ({', '.join(parts_used)})" if parts_used else "")
            + f"; подходящих окон всего {total}"
        )
    return tuple(pair[0] for pair in chosen), note


def _starts_text(starts: Sequence[datetime]) -> str:
    texts = [_clock(item) for item in starts]
    if len(texts) <= 1:
        return "".join(texts)
    return ", ".join(texts[:-1]) + " или " + texts[-1]


@dataclass(frozen=True)
class ClientDaily:
    """Очередь дня для одного кандидата: фонд, справка и варианты начала.

    ``starts`` — начала окон основного мастера (главное — первое).
    ``alternatives`` — окна других мастеров того же направления: тройка
    «начало, ID мастера, полное имя мастера». У персонального клиента других
    мастеров нет: в ``alternatives`` остаются только дополнительные начала
    его мастера. Конверсия задаёт бюджет приглашений дня (20% → ×5).
    """

    day: date
    staff_id: str
    staff_name: str
    fund_minutes: float
    budget_minutes: float
    conversion_percent: int
    client_limit: int
    position: int
    used_minutes: float
    starts: tuple[datetime, ...]
    fitting_text: tuple[str, ...]
    choice_note: str
    alternatives: tuple[tuple[datetime, str, str], ...] = ()
    also: tuple[str, ...] = ()

    @property
    def starts_text(self) -> str:
        return _starts_text(self.starts)

    @property
    def variants(self) -> tuple[tuple[datetime, str, str], ...]:
        """Все варианты начала: основное окно первым, не больше трёх."""
        pairs: list[tuple[datetime, str, str]] = []
        if self.starts:
            pairs.append((self.starts[0], self.staff_id, self.staff_name))
        pairs.extend(self.alternatives)
        return tuple(pairs[:MAX_START_VARIANTS])


@dataclass(frozen=True)
class DayInfo:
    """Сводка по мастеру за день: фонд, справочный бюджет и очередь."""

    day: date
    fund_minutes: float
    budget_minutes: float
    conversion_percent: int
    used_minutes: float
    in_queue: int
    intervals_text: tuple[str, ...]


@dataclass(frozen=True)
class DailySummary:
    """Итоги очереди дня для диагностики и блока «Кандидаты без окна»."""

    conversion_percent: int
    master_days: int
    fund_minutes: float
    budget_minutes: float
    in_queue: int
    unplaced: tuple[tuple[str, str, str, str], ...] = ()
    unplaced_reasons: tuple[tuple[str, int], ...] = ()

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [
            {
                "Показатель": "Режим подбора",
                "Значение": "очередь на день (без привязки к окну)",
            },
            {
                "Показатель": "Ожидаемая конверсия, % (справочно)",
                "Значение": str(self.conversion_percent),
            },
            {
                "Показатель": "Дней мастеров с фондом",
                "Значение": str(self.master_days),
            },
            {
                "Показатель": "Свободный фонд, мин / справочный бюджет, мин",
                "Значение": (
                    f"{_minutes_text(self.fund_minutes)} / "
                    f"{_minutes_text(self.budget_minutes)}"
                ),
            },
            {
                "Показатель": "Кандидатов в очереди дня",
                "Значение": str(self.in_queue),
            },
            {
                "Показатель": "Кандидатов без окна",
                "Значение": str(len(self.unplaced)),
            },
            {
                "Показатель": "Причины отсутствия окна",
                "Значение": "; ".join(
                    f"{reason}: {count}" for reason, count in self.unplaced_reasons
                )
                or "—",
            },
        ]


def daily_unplaced_rows(result: WhoToInvite) -> list[dict[str, Any]]:
    """Строки блока «Кандидаты без окна»: клиент, направление и причина."""
    summary = result.daily
    if summary is None:
        return []
    return [
        {
            "Клиент": name or "имя не указано",
            "Телефон (ключ)": client_key,
            "Категория": category,
            "Причина": reason,
        }
        for client_key, name, category, reason in summary.unplaced
    ]


def _key_day(parsed: Any) -> date | None:
    try:
        return datetime.fromisoformat(parsed.window_start).date()
    except ValueError:
        return None


def same_day_keys(keys: Iterable[str], invite_key: str) -> list[str]:
    """Все ключи той же пары «клиент + мастер + день», включая сам `invite_key`.

    Нужны карточке дня: отметка, сделанная в режиме окон, хранится с точным
    временем окна, а отмена на карточке дня должна снять и её. Направление
    не сравнивается: очередь дня считает пару «клиент + мастер + день».
    """
    parsed = parse_key(invite_key)
    if parsed is None or parsed.is_legacy:
        return [invite_key]
    day = _key_day(parsed)
    if day is None:
        return [invite_key]
    # Расширяются только ключи дня (начало суток): ключ окна остаётся точным.
    if datetime.fromisoformat(parsed.window_start).time() != time.min:
        return [invite_key]
    found = [invite_key]
    for key in keys:
        if key == invite_key:
            continue
        other = parse_key(key)
        if (
            other is None
            or other.company_id != parsed.company_id
            or other.staff_id != parsed.staff_id
            or other.client_key != parsed.client_key
        ):
            continue
        if _key_day(other) == day:
            found.append(key)
    return found


def overlay_day_entries(
    entries: Mapping[str, Any],
    targets: Iterable[tuple[str, datetime, str, str]],
    company_id: str,
) -> dict[str, Any]:
    """Отметки и результаты звонка, сделанные по окну, видны карточке дня.

    ``targets`` — карточки дня: «мастер, начало дня, клиент, направление».
    Для каждой карточки, у которой нет записи под ключом дня, берётся старая
    запись той же пары «клиент + мастер + день» и добавляется в копию под
    ключом дня. Файлы отметок не меняются, формат ключей прежний. Если за
    день есть и напоминание, и результат, приоритет у результата: он
    убирает карточку из активной очереди.
    """
    result = dict(entries)
    if not entries:
        return result
    index: dict[tuple[str, str, date], list[str]] = {}
    for key in entries:
        parsed = parse_key(key)
        if parsed is None or parsed.company_id != company_id:
            continue
        day = _key_day(parsed)
        if day is not None:
            index.setdefault((parsed.staff_id, parsed.client_key, day), []).append(key)
    if not index:
        return result
    for staff_id, start, client_key, category in targets:
        day_key = mark_key(
            staff_id, start.isoformat(), client_key, category, company_id=company_id
        )
        if day_key in result:
            continue
        found = index.get((str(staff_id), str(client_key), start.date()))
        if found:
            best = min(
                found,
                key=lambda key: (bool(getattr(entries[key], "is_callback", False)), key),
            )
            result[day_key] = entries[best]
    return result


def closed_keys(results: Mapping[str, Any]) -> set[str]:
    """Ключи пар, закрытых результатом звонка: «Записал», «Перенёс» или «Отказ».

    «Перезвонить позже» пару не закрывает: клиент остаётся в очереди, а
    напоминание показывается в своём блоке.
    """
    closing = (RESULT_BOOKED, RESULT_RESCHEDULED, RESULT_REFUSED)
    return {key for key, item in results.items() if getattr(item, "result", None) in closing}


def daily_text_views(    card: Mapping[str, Any],
    client: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Карточка и клиент для готовых генераторов текста: варианты начала.

    Генераторы (`call_script`, `admin_task`, `offer_draft`) берут время из
    `card["start"]` и `client["alternatives"]`. Здесь вместо окна им
    передаются два-три выбранных начала записи: основное окно мастера и окна
    других мастеров того же направления (у персонального клиента — только
    его мастера). Конкретное время они не придумывают и жёстко одно время не
    назначают.
    """
    daily: ClientDaily | None = client.get("daily")
    if daily is None or not daily.starts:
        return dict(card), dict(client)
    category = str(client.get("category") or "")
    staff_name = str(card.get("staff_name") or "")
    main_start = daily.starts[0]
    alternatives: list[dict[str, Any]] = [
        {
            "start": moment,
            "staff_id": str(card.get("staff_id") or ""),
            "staff_name": staff_name,
            "category": category,
        }
        for moment in daily.starts[1:]
    ]
    for moment, staff_id, name in daily.alternatives:
        if (moment, name) in {
            (item["start"], item["staff_name"]) for item in alternatives
        }:
            continue
        alternatives.append(
            {
                "start": moment,
                "staff_id": staff_id,
                "staff_name": name,
                "category": category,
            }
        )
    text_card = {**card, "start": main_start}
    alternatives.sort(key=lambda item: (item["start"], item["staff_name"]))
    text_client = {
        **client,
        "alternatives": alternatives[: MAX_START_VARIANTS - 1],
    }
    return text_card, text_client


@dataclass
class _Option:
    invitee: Invitee
    window: FreeWindow
    fund: DayFund
    fitting: tuple[tuple[datetime, datetime], ...]

    @property
    def key(self) -> tuple[str, str, date]:
        return (self.window.company_id, self.window.staff_id, self.window.start.date())


@dataclass
class _Placed:
    option: _Option
    order: int
    others: tuple[_Option, ...]


def _client_limit(fund_minutes: float, norm: float, conversion: int) -> int:
    """Лимит приглашений на клиента по бюджету дня (справка администратору)."""
    if norm <= 0:
        return 0
    return max(math.floor(fund_minutes / norm * 100 / conversion + _EPSILON), 0)


def _allocate(
    base: WhoToInvite,
    funds: Mapping[tuple[str, str, date], DayFund],
    *,
    conversion: int,
    now: datetime,
) -> tuple[
    dict[tuple[str, str, date], list[_Placed]],
    dict,
    dict[str, _Option],
    dict[str, _Option],
]:
    """Распределить клиентов по дням и мастерам в пределах бюджета дня.

    Бюджет приглашений мастера на день — `фонд × 100 / конверсия` минут
    (при 20% это ×5): столько времени клиентов можно пригласить, чтобы при
    ожидаемой конверсии получить запись. Клиенты идут по стадии и приоритету;
    персональные клиенты мастера идут первыми. Клиент занимает бюджет только
    когда его норматив помещается в свободный интервал **и** в остаток бюджета.
    Если бюджет мастера исчерпан, обычный клиент пробует других подходящих
    мастеров и дни горизонта. Оставшиеся без места попадают в «Кандидаты без
    окна» с причиной «бюджет приглашений дня исчерпан».
    """
    options: dict[str, list[_Option]] = {}
    for invitee, window in base.matches:
        fund = funds[(window.company_id, window.staff_id, window.start.date())]
        options.setdefault(invitee.client_key, []).append(
            _Option(
                invitee,
                window,
                fund,
                fund.fitting(
                    invitee.normative_minutes,
                    earliest_start(now, fund.day),
                ),
            )
        )
    ordered: list[tuple[str, list[_Option]]] = []
    for client_key, items in options.items():
        items.sort(
            key=lambda option: _candidate_order(
                option.invitee,
                option.window.start,
                option.window.staff_name,
                option.window.staff_id,
                option.window.company_id,
            )
        )
        ordered.append((client_key, items))
    ordered.sort(key=lambda row: _invitee_key(row[1][0].invitee))
    # Персональные клиенты мастера идут первыми: они не могут уйти к чужому
    # мастеру, поэтому бюджет их мастера должен достаться им.
    ordered.sort(key=lambda row: not any(item.invitee.personal for item in row[1]))

    budgets = {
        key: fund.fund_minutes * 100 / conversion for key, fund in funds.items()
    }
    used: dict[tuple[str, str, date], float] = {key: 0.0 for key in funds}
    queues: dict[tuple[str, str, date], list[_Placed]] = {key: [] for key in funds}
    no_fit: dict[str, _Option] = {}
    budget_full: dict[str, _Option] = {}
    for index, (client_key, items) in enumerate(ordered):
        chosen: _Option | None = None
        for option in items:
            if not option.fitting:
                continue
            norm = option.invitee.normative_minutes
            if used[option.key] + norm <= budgets[option.key] + _EPSILON:
                chosen = option
                break
        if chosen is None:
            if any(item.fitting for item in items):
                # Интервал есть, но бюджет дня уже израсходован.
                budget_full[client_key] = next(
                    item for item in items if item.fitting
                )
            else:
                no_fit[client_key] = items[0]
            continue
        used[chosen.key] += chosen.invitee.normative_minutes
        placed = _Placed(
            chosen,
            index,
            tuple(item for item in items if item is not chosen and item.fitting),
        )
        queues[chosen.key].append(placed)
    return queues, {"budgets": budgets, "used": used}, no_fit, budget_full


def _other_master_starts(
    placed: _Placed,
    limit: int = MAX_OTHER_MASTER_VARIANTS,
) -> tuple[tuple[datetime, str, str], ...]:
    """Реальные свободные окна других мастеров того же направления.

    Персональному клиенту чужие мастера не предлагаются. Окна не создаются и
    интервалы не дробятся: берётся начало готового интервала, куда целиком
    помещается норматив. Повтор основного окна не добавляется. Возвращаются
    тройки «начало, ID мастера, полное имя мастера».
    """
    option = placed.option
    if option.invitee.personal:
        return ()
    main = option.fitting[0][0] if option.fitting else option.window.start
    seen_staff = {option.window.staff_id}
    found: list[tuple[datetime, str, str]] = []
    for other in placed.others:
        if other.invitee.category != option.invitee.category:
            continue
        if other.window.staff_id in seen_staff:
            continue
        if not other.fitting:
            continue
        moment = other.fitting[0][0]
        if moment == main and other.window.staff_name == option.window.staff_name:
            continue
        found.append(
            (moment, other.window.staff_id, other.window.staff_name)
        )
        seen_staff.add(other.window.staff_id)
        if len(found) >= limit:
            break
    return tuple(found)


def _also_text(
    others: Sequence[_Option],
    *,
    personal: bool = False,
    staff_id: str = "",
) -> tuple[str, ...]:
    """«Также подходит»: другие дни. Персональному клиенту — только его мастер."""
    seen: list[str] = []
    for option in others:
        if personal and option.window.staff_id != staff_id:
            continue
        text = f"{option.fund.day:%d.%m} — {option.fund.staff_name}"
        if text not in seen:
            seen.append(text)
    return tuple(seen[:MAX_ALSO_ITEMS])


def _short_reason(reason: str) -> str:
    return reason.split(":")[0].split(" (")[0]


def build_daily_invites(
    profiles: Sequence[ClientProfile],
    windows: Iterable[FreeWindow],
    timing_catalog: ServiceCatalog | None,
    *,
    now: datetime,
    conversion_percent: int | None = None,
    statuses: Mapping[str, str] | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    lead_days: int = DUE_LEAD_DAYS,
    excluded_staff_ids: Iterable[str] = (),
    notices: Iterable[str] = (),
    branch: str | None = None,
    foreign_profiles: Sequence[ClientProfile] | None = None,
    normative_state: tuple[dict, dict] | None = None,
    progress: Callable[[str], None] | None = None,
    excluded_clients: Iterable[str] = (),
    callback_due: Mapping[str, date] | None = None,
    stay_today: Mapping[str, str] | None = None,
) -> WhoToInvite:
    """Очередь кандидатов на день для каждого мастера. Сетевых запросов нет."""
    conversion = (
        conversion_percent_from_env()
        if conversion_percent is None
        else validate_conversion_percent(conversion_percent)
    )
    _check_horizon(horizon_days)
    status_map = dict(statuses or {})
    excluded = {str(item) for item in excluded_staff_ids}
    windows = list(windows)
    ready, dropped = _prepare_windows(
        windows,
        now=now,
        horizon_days=horizon_days,
        statuses=status_map,
        excluded=excluded,
    )
    funds = build_day_funds(ready)
    # Один «день мастера» передаётся готовому подбору как одно окно длиной в
    # дневной фонд: правила подбора те же, меняется только предел норматива.
    # Начало окна не раньше разрешённого времени дня (сегодня 12:00 или
    # ближайшего будущего интервала, дальше 10:00): иначе окно-контейнер
    # обрезалось бы и день мастера выпадал из подбора.
    today = now.date()
    day_windows = []
    for fund in funds.values():
        first = fund.intervals[0][0]
        threshold = message_start_threshold(now, fund.day)
        begin = (
            first
            if fund.day == today
            else datetime.combine(fund.day, time.min, tzinfo=first.tzinfo)
        )
        begin = max(begin, threshold)
        day_windows.append(
            FreeWindow(
                company_id=fund.company_id,
                staff_id=fund.staff_id,
                staff_name=fund.staff_name,
                start=begin,
                end=begin + timedelta(minutes=fund.fund_minutes),
                source="дневной фонд мастера",
            )
        )
    base = build_who_to_invite(
        profiles,
        day_windows,
        timing_catalog,
        now=now,
        statuses=status_map,
        horizon_days=horizon_days,
        lead_days=lead_days,
        notices=notices,
        branch=branch,
        foreign_profiles=foreign_profiles,
        normative_state=normative_state,
        progress=progress,
        keep_internal=True,
        excluded_clients=excluded_clients,
        callback_due=callback_due,
        stay_today=stay_today,
    )
    queues, totals, no_fit, budget_full = _allocate(
        base, funds, conversion=conversion, now=now
    )

    suggestions: list[WindowSuggestion] = []
    placed_keys: set[str] = set()
    total_in = 0
    for suggestion in base.windows:
        key = (suggestion.company_id, suggestion.staff_id, suggestion.start.date())
        fund = funds[key]
        budget = totals["budgets"][key]
        queue = sorted(queues[key], key=lambda item: item.order)
        running = 0.0
        invitees: list[Invitee] = []
        for position, placed in enumerate(queue, start=1):
            option = placed.option
            norm = option.invitee.normative_minutes
            running += norm
            starts, note = pick_starts(option.fitting)
            daily = ClientDaily(
                day=fund.day,
                staff_id=fund.staff_id,
                staff_name=fund.staff_name,
                fund_minutes=fund.fund_minutes,
                budget_minutes=budget,
                conversion_percent=conversion,
                client_limit=_client_limit(fund.fund_minutes, norm, conversion),
                position=position,
                used_minutes=running,
                starts=starts,
                fitting_text=tuple(
                    f"{_clock(start)}–{_clock(end)}" for start, end in option.fitting
                ),
                choice_note=note,
                alternatives=_other_master_starts(placed),
                also=_also_text(
                    placed.others,
                    personal=option.invitee.personal,
                    staff_id=fund.staff_id,
                ),
            )
            invitees.append(replace(option.invitee, daily=daily, alternatives=()))
            placed_keys.add(option.invitee.client_key)
        day_start = datetime.combine(fund.day, time.min, tzinfo=suggestion.start.tzinfo)
        shown_keys = {item.client_key for item in invitees}
        suggestions.append(
            replace(
                suggestion,
                start=day_start,
                end=day_start + timedelta(days=1),
                duration_minutes=fund.fund_minutes,
                personal=tuple(item for item in invitees if item.personal),
                others=tuple(item for item in invitees if not item.personal),
                needs_clarification=tuple(
                    item
                    for item in suggestion.needs_clarification
                    if item.client_key not in shown_keys
                ),
                daily=DayInfo(
                    day=fund.day,
                    fund_minutes=fund.fund_minutes,
                    budget_minutes=budget,
                    conversion_percent=conversion,
                    used_minutes=totals["used"][key],
                    in_queue=len(queue),
                    intervals_text=fund.intervals_text,
                ),
            )
        )
        total_in += len(queue)
    suggestions.sort(key=_window_order_key)

    clarification_reason: dict[str, str] = {}
    for suggestion in base.windows:
        for item in suggestion.needs_clarification:
            clarification_reason.setdefault(item.client_key, item.reason)
    candidates: dict[str, Any] = {}
    for entry in sorted(base.pool, key=lambda item: (item.client_key, item.category.category)):
        candidates.setdefault(entry.client_key, entry)

    def reason_for(client_key: str) -> str:
        if client_key in budget_full:
            option = budget_full[client_key]
            return (
                f"{REASON_NO_BUDGET} "
                f"({option.fund.staff_name}, {option.fund.day:%d.%m}: "
                f"бюджет {_minutes_text(option.fund.fund_minutes * 100 / conversion)} мин)"
            )
        if client_key in no_fit:
            fund = no_fit[client_key].fund
            return f"{REASON_NO_FIT_INTERVAL} (фонд {_minutes_text(fund.fund_minutes)} мин)"
        if client_key in clarification_reason:
            return clarification_reason[client_key]
        if timing_catalog is None:
            return REASON_NO_CATALOG
        if not funds:
            return REASON_NO_FUND
        return REASON_NO_MASTER

    unplaced_rows: list[tuple[str, str, str, str]] = []
    reason_counts: dict[str, int] = {}
    for client_key, entry in candidates.items():
        if client_key in placed_keys:
            continue
        reason = reason_for(client_key)
        unplaced_rows.append(
            (client_key, entry.client_name, entry.category.category, reason)
        )
        short = _short_reason(reason)
        reason_counts[short] = reason_counts.get(short, 0) + 1

    unplaced_replacements = tuple(
        UnplacedClient(
            client_key=entry.client_key,
            client_name=entry.client_name,
            category=entry.category.category,
            former_master=_former_master(entry.category),
            reason=reason_for(entry.client_key),
        )
        for entry in base.pool
        if entry.category.churn_status == CHURN_STOPPED
        and entry.client_key not in placed_keys
    )
    summary = DailySummary(
        conversion_percent=conversion,
        master_days=len(funds),
        fund_minutes=sum(fund.fund_minutes for fund in funds.values()),
        budget_minutes=sum(totals["budgets"].values()),
        in_queue=total_in,
        unplaced=tuple(unplaced_rows),
        unplaced_reasons=tuple(
            sorted(reason_counts.items(), key=lambda item: (-item[1], item[0]))
        ),
    )
    diagnostics = base.diagnostics
    if diagnostics is not None:
        diagnostics = replace(
            diagnostics,
            clients_with_windows=len(placed_keys),
            duplicates_after=_duplicate_counts(suggestions),
            masters=len({(fund.company_id, fund.staff_id) for fund in funds.values()}),
            windows_total=len(windows),
            windows_ready=len(ready),
            candidates=len(candidates),
            candidates_with_window=len(placed_keys),
            candidates_without_window=len(unplaced_rows),
            no_window_reasons=summary.unplaced_reasons,
        )
    return replace(
        base,
        windows=tuple(suggestions),
        dropped_windows=tuple(dropped),
        unplaced_replacements=unplaced_replacements,
        notices=(*base.notices, DAILY_NOTICE),
        diagnostics=diagnostics,
        matches=(),
        pool=(),
        daily=summary,
    )
