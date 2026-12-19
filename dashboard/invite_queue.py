"""Единый расчёт очереди «Кого позвать» для экрана и файлов.

Один вход — один результат. Браузер (`dashboard/who_to_invite_ui.py`) и сборка
файлов (`build_daily_report.py`) вызывают только `build_invite_queue`, поэтому
список клиентов совпадает: одинаковые `work_date`, `now` (часовой пояс
филиала), смены и записи, каталог таймингов, категории, статусы и пауза.

Правила очереди не дублируются: подбор выполняет существующий
`build_who_to_invite_view` (режим `day`), а здесь фиксируются параметры:

* режим — только `day` (очередь на день), `WHO_TO_INVITE_MODE` на файлы не
  влияет;
* горизонт — сегодня, завтра и послезавтра (`horizon_days`);
* конверсия — 20% по умолчанию (задаёт бюджет приглашений дня);
* пауза 21 день — из локальных отметок, результатов звонка, статуса
  «Кого позвать» и ответов администратора из уже сохранённых отчётов XLSX.

`queue_rows` — единственный список строк «клиент → мастер → день»: его
используют и файл, и счётчик на экране. Модуль ничего не отправляет и не
меняет записи YCLIENTS.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from zoneinfo import ZoneInfo

from dashboard.admin_task_status import (
    AdminTaskStatusError,
    load_status_for_company,
)
from dashboard.call_results import (
    CallResultsError,
    call_results_path_near,
    load_results,
    results_for_company,
)
from dashboard.contact_log import ContactLogError, ContactLogStore, has_mark
from dashboard.contact_store import (
    ContactStoreError,
    Exclusions,
    exclusions as contact_exclusions,
)
from dashboard.daily_invite import (
    MODE_DAY,
    MODE_WINDOW,
    pause_days_from_env,
    validate_pause_days,
)
from dashboard.invite_marks import (
    InviteMarksError,
    default_invite_marks_path,
    load_marks,
    marks_for_company,
)
from dashboard.visit_history import VisitHistoryStore
from dashboard.who_to_invite import HORIZON_DAYS, WhoToInvite, window_cards

DEFAULT_CONVERSION_PERCENT = 20
DEFAULT_TIMEZONE = "Europe/Moscow"


class InviteQueueError(Exception):
    """Очередь не собрана: филиал или причина готовы для показа."""

    def __init__(self, text: str, *, stage: str = "") -> None:
        super().__init__(text)
        self.stage = stage


def horizon_days(work_date: date) -> tuple[date, ...]:
    """Горизонт очереди: сегодня, завтра и послезавтра."""
    return tuple(work_date + timedelta(days=offset) for offset in range(HORIZON_DAYS))


def horizon_text(work_date: date) -> str:
    """Подпись горизонта для шапки экрана и консоли: «04.12–06.12»."""
    days = horizon_days(work_date)
    return f"{days[0]:%d.%m}–{days[-1]:%d.%m}"


@lru_cache(maxsize=16)
def _company_timezone(company_id: str) -> str:
    try:
        from dashboard.yclients_data import fetch_company_timezones

        values = fetch_company_timezones([str(company_id)])
    except Exception:  # noqa: BLE001 - без пояса берём значение по умолчанию
        return DEFAULT_TIMEZONE
    return str(values.get(str(company_id)) or DEFAULT_TIMEZONE)


def branch_timezone(
    company_id: str, timezone_name: str | None = None
) -> ZoneInfo:
    """Часовой пояс филиала: из значения или YCLIENTS, иначе Europe/Moscow."""
    name = str(timezone_name or "").strip() or _company_timezone(company_id)
    try:
        return ZoneInfo(name)
    except (ValueError, KeyError):
        return ZoneInfo(DEFAULT_TIMEZONE)


def branch_today(
    company_id: str,
    *,
    timezone_name: str | None = None,
    now: datetime | None = None,
) -> date:
    """Сегодняшняя дата по часовому поясу филиала, а не машины."""
    zone = branch_timezone(company_id, timezone_name)
    moment = now or datetime.now(zone)
    return moment.astimezone(zone).date()


def workspace_now(work_date: date | None, branch_tz: Any) -> tuple[date, datetime]:
    """Пара «дата работы, сейчас» в поясе филиала.

    Без явной даты обе величины берутся из часов филиала, поэтому горизонт и
    окна не расходятся на границе суток. С явной датой «сейчас» фиксируется на
    полдень этой даты: прошедшее время внутри дня так не появляется.
    """
    if work_date is None:
        moment = datetime.now(branch_tz)
        return moment.date(), moment
    noon = datetime.combine(work_date, datetime.min.time(), tzinfo=branch_tz)
    return work_date, noon.replace(hour=12)


@dataclass(frozen=True)
class InviteQueueRequest:
    """Вход единого расчёта очереди: одинаковый для экрана и файла."""

    store: VisitHistoryStore
    company_id: str
    branch_tz: Any
    work_date: date
    now: datetime
    load_check: Any | None
    timing_catalog: Any | None = None
    categories: dict[str, str] | None = None
    statuses: dict[str, str] | None = None
    marks_path: Path | None = None
    results_path: Path | None = None
    status_path: Path | None = None
    contact_log_path: Path | None = None
    report_dirs: Sequence[Path] = ()
    conversion_percent: int = DEFAULT_CONVERSION_PERCENT
    pause_days: int | None = None
    mode: str = MODE_DAY
    progress: Callable[[str], None] | None = None


def report_contact_pairs(
    company_id: str,
    directories: Iterable[Path],
    *,
    today: date,
    pause_days: int | None = None,
) -> dict[tuple[str, str], date]:
    """Ответы администратора из уже сохранённых отчётов филиала.

    Резервный источник: используется, когда база контактов ещё не заполнена.
    Читаются отчёты за окно паузы (дни паузы + текущий день): «Как связались»,
    «Когда перезвонить» и «Не беспокоить». Файлы только читаются; нечитаемый
    отчёт не останавливает сборку.
    """
    from dashboard.admin_task_import import (
        branch_report_files,
        contacted_pairs_from_reports,
    )

    pause = (
        pause_days_from_env() if pause_days is None else validate_pause_days(pause_days)
    )
    since = today - timedelta(days=pause + 1)
    files: dict[Path, None] = {}
    for directory in directories:
        for day, path in branch_report_files(directory, company_id):
            if since <= day <= today:
                files.setdefault(Path(path).resolve(), None)
    if not files:
        return {}
    contacts, _warnings = contacted_pairs_from_reports(
        list(files), company_id=company_id, since=since, until=today
    )
    return contacts


def _status_path_near(marks_path: Path, company_id: str) -> Path:
    from dashboard.admin_task_status import status_path_near

    return status_path_near(marks_path, company_id)


def persist_report_answers(
    company_id: str,
    directories: Iterable[Path],
    *,
    today: date,
    status_path: Path | None,
    pause_days: int | None = None,
) -> int:
    """Перенести ответы администратора из отчётов в локальный статус.

    Резервный путь вместе с `report_contact_pairs`: нужен, когда базы контактов
    ещё нет. Дата записи — дата работы отчёта, а не момент чтения. Уже более
    свежая запись статуса не перезаписывается. Файлы отчётов только читаются.
    """
    from dashboard.admin_task_import import branch_report_files, read_report
    from dashboard.admin_task_status import load_status, update_status
    from dashboard.invite_marks import parse_key

    if status_path is None:
        return 0
    target = Path(status_path)
    pause = (
        pause_days_from_env() if pause_days is None else validate_pause_days(pause_days)
    )
    since = today - timedelta(days=pause + 1)
    written = 0
    statuses = load_status(target)
    for directory in directories:
        for day, path in branch_report_files(directory, company_id):
            if not since <= day <= today:
                continue
            try:
                imported = read_report(path, company_id=company_id)
            except Exception:  # noqa: BLE001 - нечитаемый отчёт пропускается
                continue
            stamp = datetime.combine(day, datetime.min.time()).replace(hour=12)
            for row in imported.rows:
                if row.delete or not row.has_changes or not row.status_key:
                    continue
                parsed = parse_key(row.status_key)
                if parsed is None or parsed.is_legacy:
                    continue
                if str(parsed.company_id) != str(company_id):
                    continue
                known = statuses.get(row.status_key)
                if known is not None and known.updated_at.date() >= day:
                    continue
                fields: dict[str, Any] = {}
                if row.contact_status:
                    fields["contact_status"] = row.contact_status
                if row.do_not_disturb is not None:
                    fields["do_not_disturb"] = row.do_not_disturb
                if row.remind_at is not None:
                    fields["remind_at"] = row.remind_at
                if not fields:
                    continue
                update_status(
                    target,
                    row.status_key,
                    client_key=row.client_key,
                    client_name=row.client_name,
                    staff_name=row.staff_name,
                    window_start=row.window_start,
                    category=row.category,
                    company_id=company_id,
                    now=stamp,
                    **fields,
                )
                written += 1
    return written


def contact_log_pairs(
    company_id: str,
    *,
    path: Path | str | None = None,
    pause_days: int | None = None,
    today: date | None = None,
) -> tuple[dict[tuple[str, str], date], set[tuple[str, str]]]:
    """Отметки из базы контактов: «пары с датой контакта» и «Не беспокоить».

    Основной источник паузы: одна база на экран и файл, поэтому список
    клиентов не зависит от того, какие XLSX остались на диске. Клиент считается
    обработанным, только если в строке есть метка (`has_mark`): строка отчёта
    без отметки — это лишь предложение к звонку.

    Датой контакта служит `work_date` — дата работы из шапки отчёта. Время
    попадания строки в базу (`marked_at`) для паузы не используется.

    ``do_not_disturb = 1`` закрывает пару без срока: клиент не появится, пока
    отметку не сняли. Возвращаются ``(contacts, blocked)``.
    """
    pause = (
        pause_days_from_env() if pause_days is None else validate_pause_days(pause_days)
    )
    store = ContactLogStore(path)
    contacts: dict[tuple[str, str], date] = {}
    blocked: set[tuple[str, str]] = set()
    if not store.path.exists():
        return contacts, blocked
    try:
        rows = store.get_marks(company_id=company_id)
    except ContactLogError as exc:
        raise InviteQueueError(
            f"не удалось прочитать базу контактов ({exc}) — пауза "
            f"{pause} дн. не применена",
            stage="pick",
        ) from exc
    since = None if today is None else today - timedelta(days=pause + 1)
    for row in rows:
        client = str(row.get("client_key") or "").strip()
        category = str(row.get("category") or "").strip()
        if not client or not category:
            continue
        pair = (client, category)
        if bool(row.get("do_not_disturb")):
            blocked.add(pair)
        if not has_mark(row):
            continue
        try:
            day = date.fromisoformat(str(row.get("work_date") or "")[:10])
        except ValueError:
            continue
        if since is not None and day < since:
            continue
        known = contacts.get(pair)
        if known is None or day > known:
            contacts[pair] = day
    return contacts, blocked


def load_exclusions(
    company_id: str,
    now: datetime,
    *,
    contact_log_path: Path | str | None = None,
    pause_days: int | None = None,
    allow_today_ui: bool = True,
) -> Exclusions:
    """Правила списка «Кого позвать» из единого хранилища контактов.

    Один источник для экрана и файла: таблица `contact_events` в той же
    `contact_log.sqlite3`. JSON-журналы (`invite_marks`, `call_results`,
    `admin_task_status`) в правилах больше не участвуют: они остались
    отображением карточки.

    Правила по клиенту в пределах филиала: «Не беспокоить»/отказ — бессрочно,
    контакт моложе `pause_days` (21 день) — пауза, перезвон с наступившей
    датой — вернуть в список. Дата контакта — дата работы отчёта, а не
    момент импорта.
    """
    pause = (
        pause_days_from_env() if pause_days is None else validate_pause_days(pause_days)
    )
    try:
        return contact_exclusions(
            company_id,
            now.date(),
            cooldown_days=pause,
            path=contact_log_path,
            allow_today_ui=allow_today_ui,
        )
    except ContactStoreError as exc:
        raise InviteQueueError(
            f"не удалось прочитать события контактов ({exc}) — правила "
            "«кого позвать» не применены",
            stage="pick",
        ) from exc


def _visit_day(value: Any) -> date | None:
    """Дата начала записи из ISO-строки `starts_at`."""
    text = str(value or "")[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def drop_answered_callbacks(
    exclusions: Exclusions,
    store: VisitHistoryStore | None,
    *,
    company_id: str,
    today: date,
) -> Exclusions:
    """Снять перезвон, если клиент уже записан после даты перезвона.

    Фильтр только на чтении: `contact_store` не знает про YCLIENTS. Долг
    закрывает:

    * любая будущая запись клиента в этом филиале (любой мастер и
      направление, дата `>= today`, не отменённая) — звонить не нужно;
    * состоявшийся визит позже `callback_date`.

    Отменённая запись и неявка в выборку не попадают, поэтому перезвон
    возвращается сам. Записей нет — клиент остаётся в блоке.
    """
    if store is None or not exclusions.callbacks_due:
        return exclusions
    keys = list(exclusions.callbacks_due)
    answered: set[str] = set()

    try:
        # Будущие записи: дата начала уже не раньше сегодняшнего дня.
        for key, visits in dict(
            store.client_key_bookings_many(company_id, keys, today=today) or {}
        ).items():
            for visit in visits or ():
                visit_day = _visit_day(getattr(visit, "starts_at", ""))
                if visit_day is not None and visit_day >= today:
                    answered.add(str(key))
                    break
    except Exception:  # noqa: BLE001 - история не должна ломать экран
        pass
    remaining = [key for key in keys if key not in answered]
    if remaining:
        earliest = min(
            exclusions.callbacks_due[key].callback_date for key in remaining
        ) + timedelta(days=1)
        if earliest <= today:
            try:
                for key, visits in dict(
                    store.client_key_visits_many(
                        company_id, remaining, earliest, today
                    )
                    or {}
                ).items():
                    for visit in visits or ():
                        visit_day = _visit_day(getattr(visit, "starts_at", ""))
                        if visit_day is not None and visit_day > (
                            exclusions.callbacks_due[str(key)].callback_date
                        ):
                            answered.add(str(key))
                            break
            except Exception:  # noqa: BLE001 - история не должна ломать экран
                pass
    if not answered:
        return exclusions
    return replace(
        exclusions,
        callbacks_due={
            key: item
            for key, item in exclusions.callbacks_due.items()
            if key not in answered
        },
    )


def build_invite_queue(
    request: InviteQueueRequest,
    *,
    builder: Callable[..., WhoToInvite],
    exclusions: Exclusions | None = None,
) -> WhoToInvite:
    """Собрать очередь. Режим `day`, горизонт — дата работы и два следующих дня."""
    if request.mode != MODE_DAY:
        raise InviteQueueError(
            "очередь «Кого позвать» считается только в режиме дня "
            f"(получено «{request.mode}»)",
            stage="pick",
        )
    if request.now.date() != request.work_date:
        raise InviteQueueError(
            "дата работы и «сейчас» расходятся: "
            f"{request.work_date:%d.%m.%Y} и {request.now:%d.%m.%Y}",
            stage="pick",
        )
    if exclusions is None:
        exclusions = load_exclusions(
            request.company_id,
            request.now,
            contact_log_path=request.contact_log_path,
            pause_days=request.pause_days,
        )
    # Запись после даты перезвона снимает долг: фильтр только на чтении.
    exclusions = drop_answered_callbacks(
        exclusions,
        request.store,
        company_id=request.company_id,
        today=request.now.date(),
    )
    return builder(
        request.store,
        request.company_id,
        request.branch_tz,
        now=request.now,
        load_check=request.load_check,
        timing_catalog=request.timing_catalog,
        categories=request.categories,
        statuses=request.statuses,
        progress=request.progress,
        mode=MODE_DAY,
        conversion_percent=request.conversion_percent,
        excluded_clients=tuple(sorted(exclusions.excluded_keys)),
        callback_due={
            key: item.callback_date
            for key, item in exclusions.callbacks_due.items()
        },
        stay_today={
            key: item.label for key, item in exclusions.stayed.items()
        },
    )


def queue_rows(
    result: WhoToInvite,
    *,
    days: Sequence[date],
) -> tuple[tuple[dict[str, Any], dict[str, Any]], ...]:
    """Строки очереди «карточка, клиент» только за дни горизонта.

    Один клиент — одна строка: карточка в очереди дня уже одна на клиента.
    Порядок тот же, что в файле: по окнам и клиентам внутри окна.
    """
    allowed = {day for day in days}
    rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for card in window_cards(result):
        start = card.get("start")
        day = start.date() if isinstance(start, datetime) else None
        if day not in allowed:
            continue
        for client in card["clients"]:
            key = (str(client.get("client_key")), str(client.get("category")))
            if key in seen:
                continue
            seen.add(key)
            rows.append((card, client))
    return tuple(rows)


__all__ = [
    "DEFAULT_CONVERSION_PERCENT",
    "InviteQueueError",
    "InviteQueueRequest",
    "MODE_DAY",
    "MODE_WINDOW",
    "branch_timezone",
    "branch_today",
    "build_invite_queue",
    "contact_log_pairs",
    "horizon_days",
    "horizon_text",
    "load_exclusions",
    "persist_report_answers",
    "queue_rows",
    "report_contact_pairs",
    "workspace_now",
]
