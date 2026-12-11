"""Сборка XLSX ежедневного рабочего отчёта: листы «Сводка» и «Кого позвать».

Один файл — один день, один салон, один ответственный администратор. Шапка
(дата работы, салон, администратор, выпуск) указывается один раз на листе
«Сводка»; в строках эти поля не повторяются.

Что делает модуль:

* пишет уже посчитанный `dashboard/daily_report.py`, ничего не считая заново;
* диаграмма загрузки собирается как горизонтальная накопительная диаграмма
  Excel: категории — мастера, сегменты — получасовые слоты; цвет сегмента
  кодирует статус (занято, свободно, перерыв и т.д.);
* лист «Кого позвать»: строки 2–8 — свёрнутая группа пояснений (скрыта),
  шапка таблицы в строке 9, закрепление и автофильтр по ней; ширины столбцов
  фиксированы, длинные тексты переносятся;
* защита листа без пароля: править можно только «Телефон», «Сообщение
  клиенту», «Как связались», «Следующее действие», «Когда перезвонить» и
  «Комментарий»; остальные ячейки, включая служебные, заблокированы;
* на «Сводке» администратор выбирается из списка реестра филиала: ФИО видно,
  id хранится в скрытом поле и метаданных выпуска;
* технические столбцы (`release_id`, `task_id`, `row_key`, `mark_key`, …)
  присутствуют в файле, но скрыты: администратор их не заполняет.

Модуль ничего не отправляет по сети и не меняет записи YCLIENTS.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.marker import DataPoint
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.properties import Outline
from openpyxl.worksheet.worksheet import Worksheet

from dashboard.admin_registry import (
    AdminRegistryError,
    load_admin_registry,
)
from dashboard.daily_report import (
    ACTIVE_NOTE,
    CALL_ADMIN_COLUMNS,
    CALL_NOTE,
    CALL_TECHNICAL_COLUMNS,
    CONTACT_CHANNELS,
    CONTACT_DATE_NOTE,
    CONTACT_RULES_NOTE,
    DailyReport,
    FORECAST_NOTE,
    IMPORT_NOTE,
    NEXT_ACTIONS,
    NO_DATA,
    RECONCILE_LIMITS_NOTE,
    REVENUE_NOTE,
    call_sheet_header,
    call_row_values,
)
from dashboard.timeline import (
    STATUS_BREAK,
    STATUS_BLOCKED,
    STATUS_BUSY,
    STATUS_FREE,
    STATUS_OFF,
    STATUS_REPORT_TITLES,
    STATUS_UNKNOWN,
)

SUMMARY_SHEET = "Сводка"
CALL_SHEET = "Кого позвать"

# Разметка листа «Кого позвать»: строка 1 — заголовок, строки 2–8 — свёрнутая
# группа пояснений (скрыта), строка 9 — заголовки таблицы, данные с 10-й.
CALL_DETAILS_FIRST_ROW = 2
CALL_DETAILS_LAST_ROW = 8
CALL_HEADER_ROW = 9

# Скрытые служебные столбцы «Сводки»: список администраторов для выпадающего
# списка и id выбранного администратора.
SUMMARY_ADMIN_LIST_COLUMN = 27
SUMMARY_ADMIN_ID_LABEL_COLUMN = 28
SUMMARY_ADMIN_ID_VALUE_COLUMN = 29

# Цвета статусов: те же, что на ленте дашборда, чтобы картинка не расходилась.
STATUS_FILLS: dict[str, str] = {
    STATUS_BUSY: "FDA29B",
    STATUS_FREE: "ABEFC6",
    STATUS_BREAK: "FEDF89",
    STATUS_BLOCKED: "D6BBFB",
    STATUS_OFF: "D0D5DD",
    STATUS_UNKNOWN: "F2F4F7",
}
STATUS_ORDER = (
    STATUS_BUSY,
    STATUS_FREE,
    STATUS_BREAK,
    STATUS_BLOCKED,
    STATUS_OFF,
    STATUS_UNKNOWN,
)

FONT_HEADER = Font(bold=True, color="FFFFFF")
FILL_HEADER = PatternFill("solid", fgColor="344054")
FONT_TITLE = Font(bold=True, size=14)
FONT_SECTION = Font(bold=True, size=12)
FONT_SYSTEM = Font(color="475467")
FONT_HINT = Font(italic=True, color="667085", size=9)
FILL_SYSTEM_COLUMN = PatternFill("solid", fgColor="F2F4F7")
FILL_ADMIN_COLUMN = PatternFill("solid", fgColor="FFFFFF")
FILL_LABEL = PatternFill("solid", fgColor="EAECF0")
BORDER_THIN = Border(
    top=Side(style="thin", color="D0D5DD"),
    bottom=Side(style="thin", color="D0D5DD"),
    left=Side(style="thin", color="D0D5DD"),
    right=Side(style="thin", color="D0D5DD"),
)
MONEY_FORMAT = '#,##0" ₽"'
DATE_FORMAT = "DD.MM.YYYY"
WRAP_TOP = Alignment(vertical="top", wrap_text=True)

# Столбцы, которые администратор может править: контактные поля, телефон и
# готовое сообщение. Остальные, включая служебные, остаются заблокированными.
EDITABLE_CALL_COLUMNS = frozenset(
    (*CALL_ADMIN_COLUMNS, "Телефон", "Сообщение клиенту")
)
TECHNICAL_HEADERS = tuple(CALL_TECHNICAL_COLUMNS)


class DailyReportXlsxError(Exception):
    """Отчёт нельзя записать в файл."""


def _write_title(ws: Worksheet, text: str, *, row: int, column: int = 1) -> int:
    cell = ws.cell(row=row, column=column, value=text)
    cell.font = FONT_TITLE
    return row + 1


def _write_section(ws: Worksheet, text: str, *, row: int, column: int = 1) -> int:
    cell = ws.cell(row=row, column=column, value=text)
    cell.font = FONT_SECTION
    return row + 1


def _write_note(ws: Worksheet, text: str, *, row: int, column: int = 1) -> int:
    cell = ws.cell(row=row, column=column, value=text)
    cell.font = FONT_HINT
    cell.alignment = Alignment(vertical="top", wrap_text=True)
    return row + 1


def _write_table(
    ws: Worksheet,
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    row: int,
    column: int = 1,
    widths: Mapping[str, int] | None = None,
) -> int:
    """Записать таблицу и вернуть строку после неё."""
    for offset, header in enumerate(headers):
        cell = ws.cell(row=row, column=column + offset, value=header)
        cell.font = FONT_HEADER
        cell.fill = FILL_HEADER
        cell.border = BORDER_THIN
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        if widths and header in widths:
            ws.column_dimensions[get_column_letter(column + offset)].width = widths[header]
    row += 1
    for values in rows:
        for offset, value in enumerate(values):
            cell = ws.cell(row=row, column=column + offset, value=value)
            cell.border = BORDER_THIN
            cell.alignment = WRAP_TOP
        row += 1
    return row


def _administrator_names(
    report: DailyReport,
    administrators: Sequence[Any] | None,
) -> list[str]:
    """ФИО для выпадающего списка: активные из реестра плюс текущий."""
    header = report.header
    names: list[str] = []
    if administrators is None:
        try:
            registry = load_admin_registry(company_id=header.company_id)
            administrators = registry.active
        except (AdminRegistryError, OSError):
            administrators = ()
    for item in administrators or ():
        if not getattr(item, "active", True):
            continue
        title = str(getattr(item, "title", item) or "").strip()
        if title and title not in names:
            names.append(title)
    current = str(header.admin_title or "").strip()
    if current and current not in names:
        names.insert(0, current)
    return names or [current or "—"]


def _write_administrator_choice(
    ws: Worksheet,
    report: DailyReport,
    *,
    row: int,
    administrators: Sequence[Any] | None,
) -> None:
    """Видимая ячейка с ФИО и выпадающий список; id — в скрытом поле."""
    header = report.header
    names = _administrator_names(report, administrators)
    cell = ws.cell(row=row, column=2, value=header.admin_title or "—")
    cell.border = BORDER_THIN

    list_letter = get_column_letter(SUMMARY_ADMIN_LIST_COLUMN)
    for index, name in enumerate(names, start=1):
        ws.cell(row=index, column=SUMMARY_ADMIN_LIST_COLUMN, value=name)
    ws.column_dimensions[list_letter].hidden = True

    validation = DataValidation(
        type="list",
        formula1=f"${list_letter}$1:${list_letter}${len(names)}",
        allow_blank=False,
        showDropDown=False,
    )
    validation.promptTitle = "Администратор"
    validation.prompt = (
        "Выберите ответственного администратора из реестра филиала."
    )
    ws.add_data_validation(validation)
    validation.add(cell.coordinate)

    ws.cell(
        row=row,
        column=SUMMARY_ADMIN_ID_LABEL_COLUMN,
        value="administrator_id",
    )
    ws.cell(
        row=row,
        column=SUMMARY_ADMIN_ID_VALUE_COLUMN,
        value=header.administrator.id,
    )
    for column in (
        SUMMARY_ADMIN_ID_LABEL_COLUMN,
        SUMMARY_ADMIN_ID_VALUE_COLUMN,
    ):
        ws.column_dimensions[get_column_letter(column)].hidden = True


def _write_header(
    ws: Worksheet,
    report: DailyReport,
    *,
    administrators: Sequence[Any] | None = None,
) -> int:
    """Шапка файла: дата, салон, администратор и идентификаторы выпуска."""
    header = report.header
    row = _write_title(ws, "Ежедневный рабочий отчёт", row=1)
    admin_row = 0
    rows = (
        ("Дата работы", f"{header.work_date_text} ({_weekday(header.work_date)})"),
        ("Салон", _salon_text(report)),
        ("Администратор", header.admin_title or "—"),
        (
            "Выпуск",
            f"{header.release_id} · задача {header.task_id or NO_DATA} · "
            f"сформирован {header.generated_text} ({header.timezone_name})",
        ),
    )
    for label, value in rows:
        label_cell = ws.cell(row=row, column=1, value=label)
        label_cell.font = Font(bold=True)
        label_cell.fill = FILL_LABEL
        label_cell.border = BORDER_THIN
        value_cell = ws.cell(row=row, column=2, value=value)
        value_cell.border = BORDER_THIN
        if label == "Администратор":
            admin_row = row
        row += 1
    if admin_row:
        _write_administrator_choice(
            ws, report, row=admin_row, administrators=administrators
        )
    return _write_note(
        ws,
        "Дата работы, салон и администратор указываются один раз здесь. "
        "Один файл — один день, один салон, один ответственный администратор.",
        row=row,
    ) + 1


def _weekday(day: date) -> str:
    names = (
        "понедельник", "вторник", "среда", "четверг",
        "пятница", "суббота", "воскресенье",
    )
    return names[day.weekday()]


def _salon_text(report: DailyReport) -> str:
    """Салон в шапке: название и филиал, без дублирования слова «филиал»."""
    header = report.header
    title = (header.company_title or "").strip()
    branch = f"филиал {header.company_id}"
    if not title or title.casefold() == branch.casefold():
        return branch
    return f"{title} ({branch})"


def _write_revenue(ws: Worksheet, report: DailyReport, *, row: int) -> int:
    row = _write_section(ws, "1. Выручка", row=row)
    headers = (
        "День",
        "Дата",
        "Актуальных записей",
        "из них: ожидание",
        "из них: подтверждена",
        "из них: состоялся",
        "Отмен: неявка/отмена",
        "Сумма услуг по записям",
        "Сумма отменённых записей",
        "Прогноз выручки",
    )
    rows = [
        (
            day.label,
            day.day.strftime("%d.%m.%Y"),
            day.active,
            day.pending,
            day.confirmed,
            day.visited,
            day.cancelled,
            day.amount,
            day.cancelled_amount,
            day.forecast,
        )
        for day in report.revenue.days
    ]
    row = _write_table(ws, headers, rows, row=row)
    amount_column = 8
    for offset in range(len(rows)):
        ws.cell(row=row - len(rows) + offset, column=amount_column).number_format = MONEY_FORMAT
        ws.cell(
            row=row - len(rows) + offset, column=amount_column + 1
        ).number_format = MONEY_FORMAT
    for note in (REVENUE_NOTE, FORECAST_NOTE, ACTIVE_NOTE):
        row = _write_note(ws, note, row=row)
    return row + 1


def _write_problems(ws: Worksheet, report: DailyReport, *, row: int) -> int:
    row = _write_section(ws, "3. Проблемные записи (три дня)", row=row)
    if not report.problems:
        row = _write_note(ws, "Проблемных записей за три дня нет.", row=row)
    else:
        headers = (
            "Дата",
            "Мастер",
            "Клиент",
            "client_id",
            "Услуга",
            "Длительность, мин",
            "Причина проверки",
            "Объяснение",
            "Статус объяснения",
        )
        rows = [
            (
                item.day.strftime("%d.%m.%Y"),
                item.staff_name,
                item.client_name,
                item.client_id,
                item.services,
                NO_DATA if item.duration_minutes is None else item.duration_minutes,
                item.reasons_text,
                item.explanation or "нет объяснения",
                item.explanation_status or "—",
            )
            for item in report.problems
        ]
        row = _write_table(
            ws,
            headers,
            rows,
            row=row,
            widths={"Причина проверки": 38, "Услуга": 34, "Объяснение": 34},
        )
    for note in report.problem_notices:
        row = _write_note(ws, note, row=row)
    return row + 1


def _write_windows(ws: Worksheet, report: DailyReport, *, row: int) -> int:
    row = _write_section(ws, "4. Окошки и «Проверка переносов»", row=row)
    if not report.windows:
        row = _write_note(
            ws,
            "Окон и сценариев переноса по подтверждённым данным нет.",
            row=row,
        )
    else:
        headers = (
            "Дата",
            "Тип",
            "Мастер",
            "Интервал",
            "Длительность, мин",
            "Рекомендация",
            "Статус",
        )
        rows = [
            (
                item.day.strftime("%d.%m.%Y"),
                item.kind,
                item.staff_name,
                item.interval_text,
                item.duration_text,
                item.recommendation,
                item.status,
            )
            for item in report.windows
        ]
        row = _write_table(
            ws,
            headers,
            rows,
            row=row,
            widths={"Рекомендация": 60, "Тип": 22, "Статус": 34},
        )
    for note in report.window_notices:
        row = _write_note(ws, note, row=row)
    return row + 1


def _gantt_status_series(report: DailyReport) -> tuple[list[int], dict[tuple[str, int], str]]:
    """Серии диаграммы: номера получасовых слотов и статус на «мастер + слот».

    Серия — один получасовой слот (накопительная диаграмма читается как
    временная шкала), цвет сегмента задаётся статусом конкретного мастера в
    этом слоте.
    """
    slots: list[int] = []
    status_by_cell: dict[tuple[str, int], str] = {}
    for row in report.gantt:
        for index, cell in enumerate(row.cells):
            if index not in slots:
                slots.append(index)
            status_by_cell[(row.staff_id, index)] = cell.status
    slots.sort()
    return slots, status_by_cell


def _write_gantt(
    ws: Worksheet,
    report: DailyReport,
    *,
    row: int,
    helper_column: int,
) -> tuple[int, int]:
    """Диаграмма загрузки: горизонтальная накопительная по мастерам.

    Возвращает строку после блока и строку легенды.
    """
    row = _write_section(ws, "2. Загрузка мастеров на сегодня", row=row)
    for note in report.gantt_notices:
        row = _write_note(ws, note, row=row)
    if not report.gantt:
        row = _write_note(
            ws,
            "Мастеров с данными на дату нет: диаграмма не строится.",
            row=row,
        )
        return row + 1, row

    pairs, status_by_cell = _gantt_status_series(report)
    if not pairs:
        row = _write_note(ws, "Клеток загрузки нет: диаграмма не строится.", row=row)
        return row + 1, row

    # Вспомогательный блок для диаграммы: строка на мастера, столбец на слот.
    # Значение 1 — слот существует, поэтому накопительная диаграмма даёт
    # сплошную полосу дня; пустых ячеек не остаётся.
    helper_header = helper_column
    ws.cell(row=1, column=helper_header, value="Мастер").font = FONT_HINT
    for offset, slot in enumerate(pairs):
        cell = ws.cell(
            row=1, column=helper_header + 1 + offset, value=f"Слот {slot + 1}"
        )
        cell.font = FONT_HINT
    for index, gantt_row in enumerate(report.gantt):
        target_row = 2 + index
        ws.cell(row=target_row, column=helper_header, value=gantt_row.staff_name)
        for offset, slot in enumerate(pairs):
            value = 1 if slot < len(gantt_row.cells) else None
            ws.cell(row=target_row, column=helper_header + 1 + offset, value=value)

    last_helper_column = helper_header + len(pairs)
    for column in range(helper_column, last_helper_column + 1):
        ws.column_dimensions[get_column_letter(column)].hidden = True

    chart = BarChart()
    chart.type = "bar"
    chart.grouping = "stacked"
    chart.overlap = 100
    chart.gapWidth = 30
    chart.title = "Загрузка мастеров: занято / свободно / перерыв / вне смены / нет данных"
    chart.y_axis.title = "Мастер"
    chart.x_axis.title = "Получасовые слоты дня в порядке времени"
    chart.legend = None
    data = Reference(
        ws,
        min_col=helper_header + 1,
        max_col=last_helper_column,
        min_row=1,
        max_row=1 + len(report.gantt),
    )
    categories = Reference(
        ws, min_col=helper_header, min_row=2, max_row=1 + len(report.gantt)
    )
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(categories)
    chart.height = max(7.0, 1.8 + 0.8 * len(report.gantt))
    chart.width = 28
    for series_index, slot in enumerate(pairs):
        series = chart.series[series_index]
        series.graphicalProperties.line.solidFill = "FFFFFF"
        series.graphicalProperties.line.width = 4000
        series.dPt = [
            DataPoint(
                idx=row_index,
                spPr=_point_fill(
                    STATUS_FILLS[status_by_cell.get((gantt_row.staff_id, slot), STATUS_UNKNOWN)]
                ),
            )
            for row_index, gantt_row in enumerate(report.gantt)
        ]
    ws.add_chart(chart, f"A{row}")

    # Место под диаграмму на листе: высота в см переводится в строки, иначе
    # легенда и таблица загрузки окажутся под ней и будут не видны.
    row += _chart_row_reserve(chart.height)

    legend_row = row
    ws.cell(row=legend_row, column=1, value="Легенда:").font = Font(bold=True)
    for offset, status in enumerate(STATUS_ORDER):
        cell = ws.cell(
            row=legend_row,
            column=2 + offset,
            value=STATUS_REPORT_TITLES[status],
        )
        cell.fill = PatternFill("solid", fgColor=STATUS_FILLS[status])
        cell.border = BORDER_THIN
        cell.alignment = Alignment(horizontal="center", wrap_text=True)
    row += 1

    headers = (
        "Мастер",
        "Смена подтверждена",
        "Загрузка",
        "Свободные интервалы",
        "Минуты",
        "Предупреждения",
    )
    values = [
        (
            item.staff_name,
            "да" if item.shift_known else "нет",
            item.load_text,
            item.free_text,
            item.minutes_text,
            item.warnings_text,
        )
        for item in report.gantt
    ]
    row = _write_table(
        ws,
        headers,
        values,
        row=row,
        widths={"Мастер": 24, "Свободные интервалы": 40, "Минуты": 40, "Предупреждения": 40},
    )
    return row + 1, legend_row


def _chart_row_reserve(height_cm: float, *, row_cm: float = 0.53) -> int:
    """Сколько строк листа занять под диаграмму высотой `height_cm`.

    Диаграмма «висит» над ячейками и не сдвигает их, поэтому следующее за ней
    содержимое нужно опустить вручную. Одна строка таблицы ≈ 0,53 см.
    """
    return max(8, int(height_cm / row_cm) + 2)


def _point_fill(color: str) -> GraphicalProperties:
    """Сплошная заливка отдельной точки диаграммы: цвет = статус слота."""
    props = GraphicalProperties(solidFill=color)
    props.line.solidFill = "FFFFFF"
    props.line.width = 3000
    return props


def _write_call_preamble(
    ws: Worksheet,
    lines: Sequence[str],
    *,
    first_row: int,
    last_row: int,
    last_column: int,
) -> None:
    """Пояснения в строках 2–8: лишние строки склеиваются в последнюю."""
    capacity = last_row - first_row + 1
    prepared = [str(line) for line in lines if str(line).strip()]
    if len(prepared) > capacity:
        prepared = prepared[: capacity - 1] + [
            " · ".join(prepared[capacity - 1:]),
        ]
    for offset, text in enumerate(prepared):
        row = first_row + offset
        cell = ws.cell(row=row, column=1, value=text)
        cell.font = FONT_HINT
        cell.alignment = Alignment(vertical="top", wrap_text=True)
        if last_column > 1:
            ws.merge_cells(
                start_row=row,
                start_column=1,
                end_row=row,
                end_column=last_column,
            )
        text_rows = (len(text) + 249) // 250
        ws.row_dimensions[row].height = max(15, 15 * text_rows)


def _write_call_sheet(ws: Worksheet, report: DailyReport) -> None:
    header = report.header
    _write_title(ws, "Кого позвать: рабочая таблица на сегодня", row=1)
    headers = call_sheet_header()
    _write_call_preamble(
        ws,
        [
            f"Дата работы: {header.work_date_text} · Салон: "
            f"{header.company_title} (филиал {header.company_id}) · "
            f"Администратор: {header.admin_title} · "
            f"Выпуск: {header.release_id}",
            *report.call_notices,
        ],
        first_row=CALL_DETAILS_FIRST_ROW,
        last_row=CALL_DETAILS_LAST_ROW,
        last_column=len(headers),
    )
    for row in range(CALL_DETAILS_FIRST_ROW, CALL_DETAILS_LAST_ROW + 1):
        dimension = ws.row_dimensions[row]
        dimension.outlineLevel = 1
        dimension.hidden = True
    if ws.sheet_properties.outlinePr is None:
        ws.sheet_properties.outlinePr = Outline()
    ws.sheet_properties.outlinePr.summaryBelow = False

    table_header_row = CALL_HEADER_ROW
    column_of: dict[str, int] = {}
    for offset, name in enumerate(headers):
        column = 1 + offset
        column_of[name] = column
        cell = ws.cell(row=table_header_row, column=column, value=name)
        cell.font = FONT_HEADER
        cell.border = BORDER_THIN
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        if name in EDITABLE_CALL_COLUMNS:
            cell.fill = PatternFill("solid", fgColor="175CD3")
        elif name in TECHNICAL_HEADERS:
            cell.fill = PatternFill("solid", fgColor="98A2B3")
        else:
            cell.fill = FILL_HEADER
        ws.column_dimensions[get_column_letter(column)].width = _column_width(name)
        if name in TECHNICAL_HEADERS:
            ws.column_dimensions[get_column_letter(column)].hidden = True

    data_row = table_header_row + 1
    for item in report.calls:
        values = call_row_values(report, item)
        for name, column in column_of.items():
            cell = ws.cell(row=data_row, column=column, value=values.get(name))
            cell.border = BORDER_THIN
            cell.alignment = WRAP_TOP
            if name in EDITABLE_CALL_COLUMNS:
                cell.fill = FILL_ADMIN_COLUMN
                cell.protection = Protection(locked=False)
            elif name in TECHNICAL_HEADERS:
                cell.fill = FILL_SYSTEM_COLUMN
            else:
                cell.fill = FILL_SYSTEM_COLUMN
                cell.font = FONT_SYSTEM
        data_row += 1

    last_data_row = data_row - 1
    _add_admin_lists(ws, column_of, table_header_row, last_data_row)
    _add_contact_hint(ws, column_of, table_header_row)
    ws.freeze_panes = f"A{table_header_row}"
    filter_last_row = max(last_data_row, table_header_row)
    ws.auto_filter.ref = (
        f"A{table_header_row}:"
        f"{get_column_letter(len(headers))}{filter_last_row}"
    )
    _protect_sheet(ws)


def _column_width(name: str) -> int:
    widths = {
        "№": 5,
        "Клиент": 22,
        "Телефон": 16,
        "Сообщение клиенту": 55,
        "Категория": 18,
        "Стадия": 14,
        "Сегмент": 18,
        "Мастер": 22,
        "Окно": 18,
        "Как связались": 16,
        "Следующее действие": 24,
        "Когда перезвонить": 18,
        "Комментарий": 40,
    }
    return widths.get(name, 14)


def _add_admin_lists(
    ws: Worksheet,
    column_of: Mapping[str, int],
    header_row: int,
    last_row: int,
) -> None:
    """Выпадающие списки для полей администратора."""
    if last_row < header_row + 1:
        return
    channels = DataValidation(
        type="list",
        formula1='"' + ",".join(CONTACT_CHANNELS) + '"',
        allow_blank=True,
        showDropDown=False,
    )
    channels.prompt = (
        "Пустое значение означает «Не связались». WhatsApp/Telegram отмечают "
        "после отправки, «звонок» — после состоявшегося разговора."
    )
    channels.promptTitle = "Как связались"
    ws.add_data_validation(channels)
    channel_column = column_of["Как связались"]
    channels.add(
        f"{get_column_letter(channel_column)}{header_row + 1}:"
        f"{get_column_letter(channel_column)}{last_row}"
    )

    actions = DataValidation(
        type="list",
        formula1='"' + ",".join(NEXT_ACTIONS) + '"',
        allow_blank=True,
        showDropDown=False,
    )
    actions.prompt = (
        "Перезвонить клиенту, Клиент перезвонит сам или Не беспокоить."
    )
    actions.promptTitle = "Следующее действие"
    ws.add_data_validation(actions)
    action_column = column_of["Следующее действие"]
    actions.add(
        f"{get_column_letter(action_column)}{header_row + 1}:"
        f"{get_column_letter(action_column)}{last_row}"
    )

    callback = DataValidation(
        type="date",
        operator="greaterThan",
        formula1="DATE(2000,1,1)",
        allow_blank=True,
    )
    callback.prompt = (
        "Дата напоминания в формате ДД.ММ.ГГГГ. Точное время контакта не "
        "требуется: дата контакта берётся из шапки."
    )
    callback.promptTitle = "Когда перезвонить"
    ws.add_data_validation(callback)
    callback_column = column_of["Когда перезвонить"]
    callback.add(
        f"{get_column_letter(callback_column)}{header_row + 1}:"
        f"{get_column_letter(callback_column)}{last_row}"
    )
    for row in range(header_row + 1, last_row + 1):
        ws.cell(row=row, column=callback_column).number_format = DATE_FORMAT


def _add_contact_hint(
    ws: Worksheet,
    column_of: Mapping[str, int],
    header_row: int,
) -> None:
    """Подсказки-комментарии на заголовках полей администратора."""
    hints = {
        "Как связались": CONTACT_RULES_NOTE,
        "Следующее действие": "Варианты: " + "; ".join(NEXT_ACTIONS) + ".",
        "Когда перезвонить": CONTACT_DATE_NOTE + " " + RECONCILE_LIMITS_NOTE,
        "Комментарий": IMPORT_NOTE,
        "Сообщение клиенту": (
            "Готовый текст собран из существующих данных карточки. " + CALL_NOTE
        ),
    }
    for name, text in hints.items():
        column = column_of.get(name)
        if column is None:
            continue
        cell = ws.cell(row=header_row, column=column)
        cell.comment = Comment(text, "Отчёт")
        cell.comment.width = 320
        cell.comment.height = 180


def _protect_sheet(ws: Worksheet) -> None:
    """Защитить лист без пароля: открыты только редактируемые столбцы."""
    ws.protection.sheet = True
    # Пароль не задаётся: защита только от случайной правки.
    ws.protection.selectLockedCells = False
    ws.protection.selectUnlockedCells = False
    ws.protection.formatCells = True
    ws.protection.formatColumns = True
    # Фильтр и сортировка остаются доступными на защищённом листе.
    ws.protection.autoFilter = False
    ws.protection.sort = False


def _prepare_sheet(ws: Worksheet, *, tab_color: str) -> None:
    ws.sheet_properties.tabColor = tab_color
    ws.sheet_view.showGridLines = False


def write_daily_report_xlsx(
    report: DailyReport,
    path: Path | str,
    *,
    administrators: Sequence[Any] | None = None,
) -> Path:
    """Записать отчёт в один XLSX с двумя листами. Сетевых запросов нет.

    `administrators` — активные администраторы филиала для выпадающего списка
    на «Сводке»; если не переданы, реестр читается из
    `config/users/<филиал>.yaml` (только чтение).
    """
    target = Path(path)
    workbook = Workbook()
    worksheet = workbook.active
    if worksheet is None:  # pragma: no cover - новая книга всегда имеет лист
        raise DailyReportXlsxError("Новая книга не содержит листа.")
    summary: Worksheet = worksheet
    summary.title = SUMMARY_SHEET
    _prepare_sheet(summary, tab_color="1570EF")
    helper_column = _summary_helper_column(report)

    row = _write_header(
        summary, report, administrators=administrators
    )
    row = _write_revenue(summary, report, row=row)
    row, _ = _write_gantt(summary, report, row=row, helper_column=helper_column)
    row = _write_problems(summary, report, row=row)
    _write_windows(summary, report, row=row)
    summary.column_dimensions["A"].width = 22
    summary.column_dimensions["B"].width = 46
    summary.freeze_panes = "A5"

    calls = workbook.create_sheet(CALL_SHEET)
    _prepare_sheet(calls, tab_color="175CD3")
    _write_call_sheet(calls, report)

    workbook.properties.title = (
        f"Ежедневный рабочий отчёт {report.header.company_id} "
        f"{report.header.work_date_text}"
    )
    workbook.properties.creator = "Дашборд «Точка красоты»"
    workbook.properties.description = (
        "Отчёт использует существующий подбор и готовые сообщения. "
        f"Выпуск {report.header.release_id}."
    )
    workbook.properties.keywords = (
        f"administrator_id={report.header.administrator.id}"
    )
    try:
        workbook.save(target)
    except OSError as exc:
        raise DailyReportXlsxError(
            f"Не удалось записать файл отчёта {target}: {exc}"
        ) from exc
    return target


def _summary_helper_column(report: DailyReport) -> int:
    """Столбец вспомогательного блока диаграммы: далеко справа и скрыт."""
    slots, _ = _gantt_status_series(report)
    return max(30, len(slots) + 4)
