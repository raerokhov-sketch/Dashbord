"""Модель ежедневного рабочего отчёта: сводка и «кого позвать».

Модуль собирает данные файла из УЖЕ загруженных объектов и ничего не делает по
сети: подбор клиентов, тексты сообщений, проверки записей и сценарии переносов
берутся из существующих модулей без второй реализации.

Ключевые правила источника:

* выручка — сумма услуг по актуальным записям; актуальной считается запись,
  кроме «Неявка/отмена». Сумма записей не является выручкой или прогнозом;
* загрузка мастеров считается по подтверждённым сменам; «нет данных» не
  превращается в «свободно»;
* проблемные записи — существующие проверки `dashboard/records_quality.py`,
  объяснение администратора не устраняет проблему;
* окошки и переносы — существующие `dashboard/load_check.py`,
  `dashboard/move_check.py` и `dashboard/gap_hints.py`, правила не меняются;
* «кого позвать» — существующий подбор и готовые сообщения.

Файл ничего не отправляет, не меняет записи в YCLIENTS и не переносит их.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from dashboard.admin_registry import Administrator
from dashboard.admin_task import AdminTask, build_admin_task
from dashboard.analytics import Appointment
from dashboard.contact_store import channel_link
from dashboard.daily_invite import daily_text_views
from dashboard.discount_policy import (
    DiscountRules,
    master_load_percent,
    recommendation_for_card,
)
from dashboard.gap_hints import GapHintCheck
from dashboard.invite_marks import mark_key
from dashboard.load_check import LoadCheck
from dashboard.move_check import MoveCheck
from dashboard.record_explanations import evaluate_explanation, snapshot_from_row
from dashboard.records_quality import RecordsQuality
from dashboard.timeline import (
    TimelineCell,
    format_minutes_span,
    free_intervals_by_staff,
    timeline_window_cells,
)
from dashboard.visit_history import VisitHistoryStore
from dashboard.who_to_invite import WhoToInvite, window_cards
from dashboard.window_label import message_label, window_label

SCHEMA_VERSION = 1

NO_DATA = "нет данных"
FORECAST_NOT_READY = "не готов"

DAY_LABELS = ("Сегодня", "Завтра", "Послезавтра")

# Технический мастер «Предварительная запись» исключается из отчёта теми же
# правилами, что в проверке смен и проверке загрузки.
TECHNICAL_STAFF_NAME = "предварительная запись"

# «Неявка/отмена»: подтверждённый код посещаемости. Отменённая запись в
# актуальные не входит, но в журнале остаётся.
CANCELLED_ATTENDANCE = -1
PENDING_ATTENDANCE = 0
CONFIRMED_ATTENDANCE = 2
VISITED_ATTENDANCE = 1

REVENUE_NOTE = (
    "Сумма услуг по записям — плановая оценка по данным журнала, а не "
    "фактическая выручка и не прогноз. Касса и кассовые оплаты не читаются."
)
FORECAST_NOTE = (
    "Проверенной модели прогноза выручки нет, поэтому графа «Прогноз» "
    "заполняется значением «не готов». Новая модель не строится."
)
ACTIVE_NOTE = (
    "Актуальная запись — любая запись, кроме «Неявка/отмена»: «Ожидание», "
    "«Подтверждена» и «Состоялся» входят в количество и сумму."
)
GANTT_NOTE = (
    "Загрузка — по подтверждённым сменам («График работы сотрудника») и "
    "записям YCLIENTS. «Нет данных» не означает «свободно»; отсутствие строки "
    "в ответе источника выходным не считается."
)
PROBLEM_NOTE = (
    "Проблемы ищут существующие проверки: фактическая длительность больше "
    "норматива, нет услуг, нет client_id, нет норматива, норматив требует "
    "проверки. Объяснение администратора не устраняет проблему."
)
WINDOW_NOTE = (
    "Окошки и сценарии переноса берутся из существующих разделов. Новые "
    "правила переноса не придумываются, записи не переносятся; сценарий "
    "помечен «Предварительный — ручная проверка»."
)
CALL_NOTE = (
    "Клиент, сообщение, категория и стадия заполнены системой. Категория — "
    "укрупнённое направление услуги, стадия — цикл клиента, сегмент — "
    "существующий приоритет подбора; эти поля не смешиваются."
)
CONTACT_RULES_NOTE = (
    "Пустой «Канал» означает «Не связались». WhatsApp, Telegram, MAX и SMS "
    "отмечают после отправки сообщения, «Звонок» — после состоявшегося "
    "разговора. SMS — только отметка: номер копируют вручную. Не "
    "дозвонились — поле остаётся пустым, об этом пишут в комментарии."
)
CONTACT_DATE_NOTE = (
    "Дата контакта берётся из шапки отчёта. Точное время контакта не "
    "требуется и не подменяется временем выгрузки файла."
)
RECONCILE_LIMITS_NOTE = (
    "Ограничения будущей сверки внутри одного дня: дата контакта — только из "
    "шапки; время контакта не восстанавливается; несколько окон одного клиента "
    "— разные строки, перенос отметки между ними не поддерживается; число и "
    "последовательность звонков за день не восстанавливаются; отправка не "
    "подтверждает доставку и прочтение; сверка с локальными отметками дашборда "
    "возможна на уровне «день + строка», но не по времени."
)
IMPORT_NOTE = (
    "Ответы загружаются обратно без правки файла: раздел «Кого позвать» → "
    "«Загрузить отметки из отчёта» или команда "
    "import_admin_task_report.py --file <отчёт>.xlsx. "
    "Пустая ячейка означает «не менять»: повторная загрузка не удаляет "
    "сохранённый контакт. Удаление выполняется только явным словом УДАЛИТЬ "
    "в комментарии. Файл без release_id отклоняется целиком; повторная "
    "загрузка того же выпуска не создаёт дублей. Файл отчёта только читается."
)


class DailyReportError(Exception):
    """Отчёт нельзя собрать: не хватает обязательных данных."""


# Готовые значения для выпадающих списков администратора.
NEXT_ACTIONS: tuple[str, ...] = (
    "Перезвонить клиенту",
    "Клиент перезвонит сам",
    "Не беспокоить",
)
# Существующие локальные результаты и запреты, к которым отображаются действия.
NEXT_ACTION_TO_RESULT = {
    "Перезвонить клиенту": "callback_later",
    "Не беспокоить": "contact_prohibited",
}
# «Клиент перезвонит сам» — новое состояние: аналога в локальных данных нет.
NEXT_ACTION_NEW_STATE = "Клиент перезвонит сам"


@dataclass(frozen=True)
class ReportHeader:
    """Шапка файла: указывается один раз, в строках не повторяется."""

    company_id: str
    company_title: str
    work_date: date
    administrator: Administrator
    release_id: str
    task_id: str
    generated_at: datetime
    timezone_name: str

    @property
    def admin_title(self) -> str:
        return self.administrator.title

    @property
    def work_date_text(self) -> str:
        return self.work_date.strftime("%d.%m.%Y")

    @property
    def generated_text(self) -> str:
        return self.generated_at.strftime("%d.%m.%Y %H:%M")


@dataclass(frozen=True)
class RevenueDay:
    """Выручка одного дня: записи и сумма услуг по актуальным записям."""

    day: date
    label: str
    records_total: int
    cancelled: int
    pending: int
    confirmed: int
    visited: int
    amount: float
    cancelled_amount: float
    forecast: str = FORECAST_NOT_READY

    @property
    def active(self) -> int:
        return self.records_total - self.cancelled


@dataclass(frozen=True)
class RevenueBlock:
    days: tuple[RevenueDay, ...]
    notes: tuple[str, ...] = (REVENUE_NOTE, FORECAST_NOTE, ACTIVE_NOTE)


@dataclass(frozen=True)
class GanttRow:
    """Строка диаграммы загрузки: мастер и его клетки на дату."""

    day: date
    staff_id: str
    staff_name: str
    cells: tuple[TimelineCell, ...]
    free_intervals: tuple[tuple[int, int], ...] = ()
    free_minutes: float | None = None
    available_minutes: float | None = None
    occupied_minutes: float | None = None
    load_percent: int | None = None
    reliable: bool = False
    warnings: tuple[str, ...] = ()
    shift_known: bool = False

    @property
    def free_text(self) -> str:
        if not self.free_intervals:
            return "—"
        return ", ".join(
            format_minutes_span(start, end) for start, end in self.free_intervals
        )

    @property
    def minutes_text(self) -> str:
        def show(value: float | None) -> str:
            return NO_DATA if value is None else f"{value:g}"

        return f"доступно {show(self.available_minutes)}, занято {show(self.occupied_minutes)}, свободно {show(self.free_minutes)}"

    @property
    def load_text(self) -> str:
        if self.load_percent is None:
            return NO_DATA
        return f"{self.load_percent}%"

    @property
    def warnings_text(self) -> str:
        return "; ".join(self.warnings) if self.warnings else NO_DATA


@dataclass(frozen=True)
class ProblemRow:
    """Проблемная или требующая проверки запись с имеющимся объяснением."""

    day: date
    staff_name: str
    client_name: str
    client_id: str
    services: str
    duration_minutes: float | None
    reasons: tuple[str, ...]
    status: str
    note: str
    explanation: str
    explanation_status: str

    @property
    def reasons_text(self) -> str:
        if self.reasons:
            return "; ".join(self.reasons)
        return self.note or self.status

    @property
    def is_defect(self) -> bool:
        return bool(self.reasons)


@dataclass(frozen=True)
class WindowRow:
    """Окошко или существующий сценарий переноса на дату."""

    day: date
    kind: str
    staff_name: str
    interval_text: str
    duration_text: str
    recommendation: str
    status: str


@dataclass(frozen=True)
class CallRow:
    """Строка рабочей таблицы «кого позвать»: система и поля администратора."""

    row_no: int
    client_key: str
    client_name: str
    message: str
    category: str
    stage: str
    segment: str
    staff_id: str
    staff_name: str
    window_start: datetime
    window_text: str
    row_key: str
    mark_key: str
    alternatives: tuple[str, ...] = ()
    discount: str = ""
    discount_reason: str = ""

    @property
    def phone(self) -> str:
        """Полный ключ клиента (11 цифр) — для рабочей сверки администратора."""
        return self.client_key

    @property
    def alternatives_text(self) -> str:
        return "; ".join(self.alternatives)


@dataclass(frozen=True)
class DailyReport:
    """Полный отчёт: два листа и всё нужное для их сборки."""

    header: ReportHeader
    revenue: RevenueBlock
    gantt: tuple[GanttRow, ...]
    problems: tuple[ProblemRow, ...]
    windows: tuple[WindowRow, ...]
    calls: tuple[CallRow, ...]
    gantt_notices: tuple[str, ...] = (GANTT_NOTE,)
    problem_notices: tuple[str, ...] = (PROBLEM_NOTE,)
    window_notices: tuple[str, ...] = (WINDOW_NOTE,)
    call_notices: tuple[str, ...] = (
        CALL_NOTE,
        CONTACT_RULES_NOTE,
        CONTACT_DATE_NOTE,
        RECONCILE_LIMITS_NOTE,
        IMPORT_NOTE,
    )

    @property
    def days(self) -> tuple[date, ...]:
        return tuple(day.day for day in self.revenue.days)


def build_release_id(company_id: str, work_date: date, *, sequence: int = 1) -> str:
    """Идентификатор выпуска файла: филиал, дата и номер выпуска."""
    return f"DR-{company_id}-{work_date:%Y%m%d}-{sequence:02d}"


def _day_label(day: date, work_date: date) -> str:
    offset = (day - work_date).days
    if 0 <= offset < len(DAY_LABELS):
        return DAY_LABELS[offset]
    return day.strftime("%d.%m.%Y")


def build_revenue_block(
    days: Iterable[tuple[date, Iterable[Appointment]]],
    *,
    work_date: date,
) -> RevenueBlock:
    """Известная выручка по дням: актуальные записи и сумма услуг.

    Актуальной считается запись, кроме «Неявка/отмена». Сумма — по
    `planned_revenue` записи (стоимость услуг из журнала), не касса.
    """
    rows: list[RevenueDay] = []
    for day, appointments in days:
        pending = confirmed = visited = cancelled = 0
        amount = 0.0
        cancelled_amount = 0.0
        total = 0
        for appointment in appointments:
            total += 1
            attendance = appointment.attendance
            if attendance == CANCELLED_ATTENDANCE:
                cancelled += 1
                cancelled_amount += float(appointment.planned_revenue or 0.0)
                continue
            if attendance == PENDING_ATTENDANCE:
                pending += 1
            elif attendance == CONFIRMED_ATTENDANCE:
                confirmed += 1
            elif attendance == VISITED_ATTENDANCE:
                visited += 1
            amount += float(appointment.planned_revenue or 0.0)
        rows.append(
            RevenueDay(
                day=day,
                label=_day_label(day, work_date),
                records_total=total,
                cancelled=cancelled,
                pending=pending,
                confirmed=confirmed,
                visited=visited,
                amount=amount,
                cancelled_amount=cancelled_amount,
            )
        )
    return RevenueBlock(days=tuple(rows))


def _gantt_warnings(row: Any) -> tuple[str, ...]:
    kinds = tuple(getattr(item, "kind", "") for item in getattr(row, "warnings", ()))
    return tuple(kind for kind in kinds if kind)


def build_gantt_rows(
    *,
    day: date,
    day_report: Mapping[str, Any],
    load_check: LoadCheck | None,
    window: tuple[int, int] | None,
    appointments: Sequence[Appointment],
    free_intervals: Mapping[str, list[tuple[datetime, datetime]]] | None,
    staff: Sequence[Mapping[str, Any]],
    technical_staff_ids: Iterable[str] = (),
) -> tuple[GanttRow, ...]:
    """Диаграмма загрузки на дату: строка на мастера, включая «нет данных».

    Мастер без подтверждённой смены не исчезает из отчёта: его клетки
    помечаются «нет данных», а не «свободно».
    """
    excluded = {str(item) for item in technical_staff_ids}
    rows: list[GanttRow] = []
    seen: set[str] = set()

    def cells_for(staff_id: str, display_minutes: Mapping[str, list[tuple[int, int]]]) -> tuple[TimelineCell, ...]:
        return tuple(
            timeline_window_cells(
                staff_id,
                day_report,
                list(appointments),
                free_intervals,
                [],
                None,
                display_minutes,
                window,
            )
        )

    for load_row in getattr(load_check, "rows", ()) or ():
        if load_row.day != day or load_row.staff_id in excluded:
            continue
        seen.add(str(load_row.staff_id))
        display = {
            str(load_row.staff_id): [
                (item.start_minutes, item.end_minutes)
                for item in load_row.work_intervals
            ]
        }
        cells = cells_for(str(load_row.staff_id), display)
        rows.append(
            GanttRow(
                day=day,
                staff_id=str(load_row.staff_id),
                staff_name=load_row.staff_name,
                cells=cells,
                free_intervals=tuple(free_intervals_by_staff(cells)),
                free_minutes=load_row.free_minutes,
                available_minutes=load_row.available_minutes,
                occupied_minutes=load_row.occupied_minutes,
                load_percent=load_row.load_percent,
                reliable=bool(load_row.reliable),
                warnings=_gantt_warnings(load_row),
                shift_known=bool(load_row.work_intervals),
            )
        )

    for item in staff:
        staff_id = str(item.get("staff_id") or item.get("id") or "")
        if not staff_id or staff_id in seen or staff_id in excluded:
            continue
        name = str(item.get("name") or "Мастер")
        if name.strip().casefold() == TECHNICAL_STAFF_NAME:
            continue
        rows.append(
            GanttRow(
                day=day,
                staff_id=staff_id,
                staff_name=name,
                cells=cells_for(staff_id, {}),
                free_intervals=(),
                free_minutes=None,
                available_minutes=None,
                occupied_minutes=None,
                load_percent=None,
                reliable=False,
                warnings=(),
                shift_known=False,
            )
        )

    rows.sort(key=lambda item: (item.staff_name.casefold(), item.staff_id))
    return tuple(rows)


def build_problem_rows(
    *,
    quality: RecordsQuality,
    client_names: Mapping[str, str],
    explanations: Mapping[str, Any] | None = None,
    evaluate: Any | None = None,
    snapshot: Any | None = None,
) -> tuple[ProblemRow, ...]:
    """Проблемные записи и записи, требующие проверки, с объяснением.

    Берутся существующие проверки `records_quality`; объяснение показывается,
    но не отменяет причину подсветки.
    """
    evaluate_fn = evaluate or evaluate_explanation
    snapshot_fn = snapshot or snapshot_from_row
    stored = explanations or {}
    rows: list[ProblemRow] = []
    for row in quality.rows:
        if not row.requires_attention:
            continue
        explanation_text = ""
        status_text = ""
        saved = stored.get(row.record_id)
        if saved is not None:
            state = evaluate_fn(saved, snapshot_fn(row))
            explanation_text = saved.text
            status_text = state.status
        rows.append(
            ProblemRow(
                day=row.day,
                staff_name=row.staff_name,
                client_name=client_names.get(row.record_id, "") or "не указан",
                client_id=row.client_id or "не указан",
                services=row.services,
                duration_minutes=row.actual_minutes,
                reasons=tuple(row.reasons),
                status=row.status,
                note=str(row.note or ""),
                explanation=explanation_text,
                explanation_status=status_text,
            )
        )
    rows.sort(key=lambda item: (item.day, item.staff_name.casefold()))
    return tuple(rows)


def build_window_rows(
    *,
    load_check: LoadCheck | None,
    move_checks: Sequence[MoveCheck] = (),
    days: Sequence[date] = (),
) -> tuple[WindowRow, ...]:
    """Окошки и существующие сценарии переноса по дням.

    Свободные интервалы берутся из проверки загрузки, сценарии — из
    существующего алгоритма переносов. Правила переноса не меняются.
    """
    rows: list[WindowRow] = []
    for scenario_check in move_checks:
        rows.extend(_scenario_rows(scenario_check))
        rows.extend(_gap_hint_rows(scenario_check))

    has_scenarios = {
        (row.day, row.staff_name)
        for row in rows
        if row.kind == "Рекомендация переноса"
    }
    target_days = set(days)
    for load_row in getattr(load_check, "rows", ()) or ():
        if target_days and load_row.day not in target_days:
            continue
        if not load_row.reliable or load_row.free_intervals is None:
            continue
        for interval in load_row.free_intervals:
            if interval.duration_minutes <= 0:
                continue
            rows.append(
                WindowRow(
                    day=load_row.day,
                    kind="Окно",
                    staff_name=load_row.staff_name,
                    interval_text=format_minutes_span(
                        int(interval.start_minutes), int(interval.end_minutes)
                    ),
                    duration_text=f"{interval.duration_minutes:g}",
                    recommendation=(
                        "Сценарий переноса есть ниже"
                        if (load_row.day, load_row.staff_name) in has_scenarios
                        else "Рекомендации нет"
                    ),
                    status="Свободное время по подтверждённым данным",
                )
            )
    rows.sort(key=lambda item: (item.day, item.staff_name.casefold(), item.interval_text))
    return tuple(rows)


def _scenario_rows(scenario_check: MoveCheck) -> list[WindowRow]:
    return [
        WindowRow(
            day=scenario_check.day,
            kind="Рекомендация переноса",
            staff_name=scenario.staff_name,
            interval_text=f"{scenario.old_start:%H:%M} → {scenario.new_start:%H:%M}",
            duration_text=(
                NO_DATA
                if scenario.target_normative_minutes is None
                else f"{scenario.target_normative_minutes:g}"
            ),
            recommendation=(
                f"{scenario.appointment_service} → "
                f"{scenario.target_service_name}: {scenario.reason}"
            ),
            status=scenario.status,
        )
        for scenario in scenario_check.scenarios
    ]


def _gap_hint_rows(scenario_check: MoveCheck) -> list[WindowRow]:
    gap_hints: GapHintCheck | None = getattr(scenario_check, "gap_hints", None)
    if gap_hints is None:
        return []
    return [
        WindowRow(
            day=scenario_check.day,
            kind="Разрыв до 20 минут",
            staff_name=hint.staff_name,
            interval_text=f"{hint.old_start:%H:%M} → {hint.new_start:%H:%M}",
            duration_text=f"{hint.duration_minutes:g}",
            recommendation=hint.reason,
            status=hint.status,
        )
        for hint in gap_hints.hints
    ]


def _alternative_text(value: Any) -> str:
    """Вариант окна в читаемом виде: «20.11 в 15:00 — Антон»."""
    start = value
    if isinstance(value, str):
        try:
            start = datetime.fromisoformat(value)
        except ValueError:
            return value
    if not isinstance(start, datetime):
        return str(value)
    return message_label(start)


def _alternative_lines(client: Mapping[str, Any]) -> tuple[str, ...]:
    """Подписи вариантов окна клиента с мастером, если он отличался."""
    lines: list[str] = []
    for alternative in client.get("alternatives") or ():
        start = _alternative_text(alternative.get("start"))
        staff = str(alternative.get("staff_name") or "").strip()
        lines.append(f"{start} — {staff}" if staff else start)
    return tuple(lines)


def build_call_rows(
    *,
    result: WhoToInvite,
    day: date,
    company_id: str,
    rules: DiscountRules | None,
    load_percents: Mapping[tuple[str, date], float | None] | None = None,
    branch: Any | None = None,
    days: Sequence[date] | None = None,
    now: datetime | None = None,
) -> tuple[CallRow, ...]:
    """Рабочая таблица «кого позвать» на горизонт из трёх дней.

    ``days`` — дни горизонта (сегодня, завтра, послезавтра). Строка — клиент:
    сообщение и категория берутся из существующего подбора и готового текста.
    Телефон — полный ключ клиента. Один клиент — одна строка: карточка очереди
    дня уже одна на клиента.

    Текст собирается из тех же вариантов начала, что и на экране
    (`daily_text_views`): клиенту не назначается одно время. ``now`` запрещает
    прошедшее время в сообщении, поэтому файл и браузер дают одинаковый текст.
    """
    load_map = dict(load_percents or {})
    target_days = tuple(days) if days is not None else (day,)
    allowed = set(target_days)
    first_day = target_days[0] if target_days else day
    rows: list[CallRow] = []
    row_no = 0
    for card in window_cards(result):
        window_start = card["start"]
        window_day = (
            window_start.date() if isinstance(window_start, datetime) else first_day
        )
        if window_day not in allowed:
            continue
        for client in card["clients"]:
            row_no += 1
            message = ""
            discount = ""
            discount_reason = ""
            if rules is not None:
                recommendation = recommendation_for_card(
                    rules=rules,
                    client=client,
                    card=card,
                    window_day=window_day,
                    today=first_day,
                    load_percent=load_map.get(
                        (str(card["staff_id"]), window_day)
                    ),
                )
                text_card, text_client = daily_text_views(card, client)
                task: AdminTask = build_admin_task(
                    text_client,
                    text_card,
                    recommendation,
                    branch=branch,
                    company_id=company_id,
                    now=now,
                )
                message = task.text
                discount = task.discount
                discount_reason = task.discount_reason
            alternatives = _alternative_lines(client)
            mark = mark_key(
                str(card["staff_id"]),
                window_start.isoformat(),
                str(client["client_key"]),
                str(client["category"]),
                company_id=company_id,
            )
            # Очередь дня не назначает время: в «Окне» показывается дата и
            # пометка «(на день)», ключ отметки остаётся началом дня.
            window_text = window_label(window_start)
            rows.append(
                CallRow(
                    row_no=row_no,
                    client_key=str(client["client_key"]),
                    client_name=str(client.get("client_name") or ""),
                    message=message,
                    category=str(client.get("category") or ""),
                    stage=str(client.get("stage_title") or client.get("stage") or ""),
                    segment=str(client.get("priority_title") or ""),
                    staff_id=str(card["staff_id"]),
                    staff_name=str(card["staff_name"]),
                    window_start=window_start,
                    window_text=window_text,
                    row_key="|".join(
                        (
                            company_id,
                            str(client["client_key"]),
                            str(client["category"]),
                            window_start.isoformat(),
                        )
                    ),
                    mark_key=mark,
                    alternatives=alternatives,
                    discount=discount,
                    discount_reason=discount_reason,
                )
            )
    return tuple(rows)


def build_daily_report(
    *,
    company_id: str,
    company_title: str,
    work_date: date,
    administrator: Administrator,
    report: Sequence[Mapping[str, Any]],
    shifts: Any,
    load_check: LoadCheck | None,
    quality: RecordsQuality,
    result: WhoToInvite,
    store: VisitHistoryStore | None = None,
    rules: DiscountRules | None = None,
    move_checks: Sequence[MoveCheck] = (),
    branch_settings: Any | None = None,
    branch: Any | None = None,
    explanations: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    release_sequence: int = 1,
    task_id: str = "",
    days: Sequence[date] | None = None,
) -> DailyReport:
    """Собрать отчёт из уже загруженных данных. Сетевых запросов нет."""
    if not report:
        raise DailyReportError("Нет данных отчёта: нечего формировать.")
    timezone_name = str(getattr(shifts, "timezone_name", "") or "Europe/Moscow")
    moment = now or datetime.now()
    window: tuple[int, int] | None = None
    if branch_settings is not None:
        day_start = getattr(branch_settings, "day_start_minutes", None)
        day_end = getattr(branch_settings, "day_end_minutes", None)
        if isinstance(day_start, int) and isinstance(day_end, int):
            window = (day_start, day_end)

    days_pairs = [
        (item["date"], list(item.get("appointments") or ())) for item in report
    ]
    revenue = build_revenue_block(days_pairs, work_date=work_date)

    today_report = next(
        (item for item in report if item["date"] == work_date), None
    )
    gantt: tuple[GanttRow, ...] = ()
    if today_report is not None:
        free_intervals = None
        if load_check is not None and store is not None:
            free_intervals = _free_intervals_for_day(
                load_check, work_date, timezone_name
            )
        gantt = build_gantt_rows(
            day=work_date,
            day_report=today_report,
            load_check=load_check if getattr(load_check, "rows", None) else None,
            window=window,
            appointments=list(today_report.get("appointments") or ()),
            free_intervals=free_intervals,
            staff=list(today_report.get("staff") or ()),
            technical_staff_ids=getattr(shifts, "technical_staff_ids", ()) or (),
        )

    client_names: dict[str, str] = {}
    if store is not None:
        record_ids = [row.record_id for row in quality.rows]
        try:
            client_names = store.record_client_names(company_id, record_ids)
        except Exception:  # noqa: BLE001 - без имён отчёт остаётся корректным
            client_names = {}
    problems = build_problem_rows(
        quality=quality, client_names=client_names, explanations=explanations
    )

    windows = build_window_rows(
        load_check=load_check,
        move_checks=move_checks,
        days=[item["date"] for item in report],
    )

    load_percents: dict[tuple[str, date], float | None] = {}
    for row in getattr(load_check, "rows", ()) or ():
        load_percents[(str(row.staff_id), row.day)] = master_load_percent(
            getattr(row, "load_percent", None),
            getattr(row, "free_minutes", None),
            getattr(row, "available_minutes", None),
        )
    calls = build_call_rows(
        result=result,
        day=work_date,
        company_id=company_id,
        rules=rules,
        load_percents=load_percents,
        branch=branch,
        days=days,
        now=moment,
    )

    header = ReportHeader(
        company_id=company_id,
        company_title=company_title,
        work_date=work_date,
        administrator=administrator,
        release_id=build_release_id(company_id, work_date, sequence=release_sequence),
        task_id=task_id,
        generated_at=moment,
        timezone_name=timezone_name,
    )
    return DailyReport(
        header=header,
        revenue=revenue,
        gantt=gantt,
        problems=problems,
        windows=windows,
        calls=calls,
    )


def _free_intervals_for_day(
    load_check: LoadCheck,
    day: date,
    timezone_name: str,
) -> dict[str, list[tuple[datetime, datetime]]]:
    """Свободные интервалы дня в абсолютном времени для полосы загрузки."""
    branch_tz = ZoneInfo(timezone_name)
    result: dict[str, list[tuple[datetime, datetime]]] = {}
    for row in load_check.rows:
        if row.day != day or row.free_intervals is None:
            continue
        midnight = datetime.combine(day, time(), tzinfo=branch_tz)
        result[str(row.staff_id)] = [
            (
                midnight + timedelta(minutes=interval.start_minutes),
                midnight + timedelta(minutes=interval.end_minutes),
            )
            for interval in row.free_intervals
        ]
    return result


# Заголовки столбцов: используются и в тестах, и при сборке XLSX.
SUMMARY_FIELDS = (
    "Показатель",
    "Сегодня",
    "Завтра",
    "Послезавтра",
)

# Столбцы-ссылки остаются служебными значениями: в Google Таблицах они
# скрыты, а формула «Открыть» берёт из них ссылку выбранного канала. Пометка
# Telegram — предупреждение, а не ошибка: ссылка по номеру откроется, только
# если номер привязан к Telegram и клиент разрешил поиск по номеру. Ссылки
# собирают существующие функции `contact_store`.
TELEGRAM_COLUMN = "Telegram (может не открыться)"
CALL_LINK_COLUMNS = (
    "Позвонить",
    "WhatsApp",
    "SMS",
    TELEGRAM_COLUMN,
)

# Один видимый выбор канала вместо четырёх ссылок: «Канал» — отметка
# администратора (выпадающий список, по умолчанию пусто), «Открыть» — формула
# листа (в Excel — текст-подсказка). Это единственный столбец канала касания:
# его значение уходит в `contact_marks.contact_status` и в
# `contact_events.channel` (коды call/whatsapp/telegram/whatsapp_telegram/
# max/sms), пустой «Канал» — «не связались».
CALL_CHANNEL_COLUMN = "Канал"
CALL_OPEN_COLUMN = "Открыть"
CALL_OPEN_PROMPT = "Выберите канал"
# Единый список каналов для выпадающих списков и Excel, и Google Таблиц.
CALL_CHANNEL_CHOICES = ("Звонок", "WhatsApp", "Telegram", "MAX", "SMS")
# Каналы со скрытым столбцом-ссылкой: канал → столбец. Остальные каналы
# (`CALL_PLAIN_CHANNELS` в `daily_report_sheets`) показывают номер для
# копирования: прямой ссылки для них нет.
CALL_CHANNEL_LINKS: tuple[tuple[str, str], ...] = (
    ("WhatsApp", "WhatsApp"),
    ("Telegram", TELEGRAM_COLUMN),
    ("Звонок", "Позвонить"),
    ("SMS", "SMS"),
)
CALL_CHANNEL_LINK_COLUMNS = tuple(column for _, column in CALL_CHANNEL_LINKS)

CALL_SYSTEM_COLUMNS = (
    "№",
    "Клиент",
    "Телефон",
    CALL_CHANNEL_COLUMN,
    CALL_OPEN_COLUMN,
    *CALL_LINK_COLUMNS,
    "Сообщение клиенту",
    "Категория",
    "Стадия",
    "Сегмент",
    "Мастер",
    "Окно",
)
CALL_ADMIN_COLUMNS = (
    "Следующее действие",
    "Когда перезвонить",
    "Комментарий",
)
# Администраторские столбцы, которые стоят сразу после «Сообщение клиенту».
CALL_AFTER_MESSAGE_COLUMNS = ("Следующее действие", "Когда перезвонить")
CALL_TECHNICAL_COLUMNS = (
    "release_id",
    "task_id",
    "row_no",
    "row_key",
    "mark_key",
    "company_id",
    "client_key",
    "category_code",
    "window_start",
    "staff_id",
    "discount",
    "alternatives",
    "schema_version",
)


def call_sheet_header() -> tuple[str, ...]:
    """Полная строка заголовков листа «Кого позвать».

    «Следующее действие» и «Когда перезвонить» стоят сразу после «Сообщение
    клиенту»: администратор заполняет их рядом с текстом сообщения. Остальные
    столбцы — в прежнем порядке, «Комментарий» замыкает видимые.
    """
    system = list(CALL_SYSTEM_COLUMNS)
    anchor = system.index("Сообщение клиенту") + 1
    return (
        *system[:anchor],
        *CALL_AFTER_MESSAGE_COLUMNS,
        *system[anchor:],
        "Комментарий",
        *CALL_TECHNICAL_COLUMNS,
    )


def call_row_values(report: DailyReport, row: CallRow) -> dict[str, Any]:
    """Значения строки листа «Кого позвать»: системные, пустые и технические."""
    header = report.header
    return {
        "№": row.row_no,
        "Клиент": row.client_name or "имя не указано",
        "Телефон": row.phone,
        # Ссылки собирают существующие функции `contact_store`: нормализация
        # номера одна на проект, текст сообщения кодируется внутри ссылки и
        # остаётся отдельной ячейкой для копирования долгим нажатием.
        "Позвонить": channel_link("звонок", row.phone, with_links=True),
        "WhatsApp": channel_link(
            "WhatsApp", row.phone, text=row.message, with_links=True
        ),
        "SMS": channel_link("SMS", row.phone, text=row.message, with_links=True),
        TELEGRAM_COLUMN: channel_link("Telegram", row.phone, with_links=True),
        # «Канал» заполняет администратор; «Открыть» в Google Таблицах —
        # формула по номеру строки листа, в Excel — текст-подсказка.
        CALL_CHANNEL_COLUMN: "",
        CALL_OPEN_COLUMN: CALL_OPEN_PROMPT,
        "Сообщение клиенту": row.message,
        "Категория": row.category,
        "Стадия": row.stage,
        "Сегмент": row.segment,
        "Мастер": row.staff_name,
        "Окно": row.window_text,
        # Поля администратора в выпуске пустые: заполняет администратор.
        # «Канал» — единственная отметка канала касания, пустая в выпуске.
        "Следующее действие": "",
        "Когда перезвонить": "",
        "Комментарий": "",
        "release_id": header.release_id,
        "task_id": header.task_id,
        "row_no": row.row_no,
        "row_key": row.row_key,
        "mark_key": row.mark_key,
        "company_id": header.company_id,
        "client_key": row.client_key,
        "category_code": row.category,
        "window_start": row.window_start.isoformat(),
        "staff_id": row.staff_id,
        "discount": row.discount,
        "alternatives": row.alternatives_text,
        "schema_version": SCHEMA_VERSION,
    }
