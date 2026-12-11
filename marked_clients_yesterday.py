# -*- coding: utf-8 -*-
"""Список клиентов с метками из локальной базы контактов.

Источник — только `dashboard/.data/contact_log.sqlite3` (таблица
`contact_marks`). JSON статусов и XLSX-отчёты напрямую не читаются: данные
попадают в базу через `import_contacts.py`.

Запуск:
    python marked_clients_yesterday.py --all
    python marked_clients_yesterday.py --date 2026-12-05
    python marked_clients_yesterday.py --company 78021 --date 2026-12-05

Файл результата: `Клиенты_с_меткой_<дата>_<время>.xlsx` — время в имени не даёт
открытому в Excel старому файлу блокировать запись.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openpyxl import Workbook  # noqa: E402

from dashboard.admin_task_status import (  # noqa: E402
    CONTACT_TITLES,
    DELIVERY_TITLES,
)
from dashboard.contact_log import (  # noqa: E402
    ContactLogError,
    ContactLogStore,
    has_mark,
)
from dashboard.window_label import window_label  # noqa: E402

SHEET_TITLE = "Клиенты с меткой"
COLUMNS: tuple[str, ...] = (
    "Дата работы",
    "Филиал",
    "ФИО администратора",
    "Имя клиента",
    "Телефон",
    "Метка",
    "Комментарий",
    "Мастер",
    "Категория",
    "Окно",
    "Результат",
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Список клиентов с метками из contact_log.sqlite3. "
            "По умолчанию — за вчера."
        )
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Все метки без фильтра по дате работы.",
    )
    parser.add_argument("--company", default=None, help="Только указанный филиал.")
    parser.add_argument("--date", default=None, help="Дата работы (ГГГГ-ММ-ДД).")
    parser.add_argument("--db", default=None, help="Путь к базе контактов.")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Каталог для файла результата (по умолчанию корень проекта).",
    )
    parser.add_argument(
        "--include-unmarked",
        action="store_true",
        help=(
            "Включить строки отчёта без метки (по умолчанию выгружаются только "
            "клиенты с меткой: канал, доставка, «Не беспокоить», комментарий, "
            "следующее действие или дата перезвона)."
        ),
    )
    return parser.parse_args(argv)


def _mark_text(row: dict) -> str:
    """Метка для администратора: канал, доставка и «Не беспокоить»."""
    parts: list[str] = []
    contact = str(row.get("contact_status") or "").strip()
    if contact:
        parts.append(CONTACT_TITLES.get(contact, contact))
    delivery = str(row.get("delivery_status") or "").strip()
    if delivery:
        parts.append(DELIVERY_TITLES.get(delivery, delivery))
    if row.get("do_not_disturb"):
        parts.append("Не беспокоить")
    return " · ".join(parts) or "—"


def _date_text(value: str) -> str:
    try:
        return f"{date.fromisoformat(str(value)[:10]):%d.%m.%Y}"
    except ValueError:
        return str(value or "")


def _window_text(row: dict) -> str:
    """«Окно» из базы: дата и время, а для очереди дня — «(на день)».

    Старые строки могли сохранить «00:00» в тексте: подпись собирается заново
    из `window_start`, чтобы время не приходилось переписывать в базе.
    """
    try:
        moment = datetime.fromisoformat(str(row.get("window_start") or ""))
    except ValueError:
        return str(row.get("window_text") or "")
    return window_label(moment)


def report_rows(
    store: ContactLogStore,
    *,
    company_id,
    target_date,
    include_unmarked: bool = False,
) -> list[dict]:
    date_from = target_date.isoformat() if target_date else None
    marks = store.get_marks(
        company_id=company_id,
        date_from=date_from,
        date_to=date_from,
    )
    if not include_unmarked:
        marks = [row for row in marks if has_mark(row)]
    return [
        {
            "Дата работы": _date_text(str(row.get("work_date") or "")),
            "Филиал": str(row.get("company_id") or ""),
            "ФИО администратора": str(row.get("admin_name") or ""),
            "Имя клиента": str(row.get("client_name") or ""),
            "Телефон": str(row.get("phone") or row.get("client_key") or ""),
            "Метка": _mark_text(row),
            "Комментарий": str(row.get("comment") or ""),
            "Мастер": str(row.get("staff_name") or ""),
            "Категория": str(row.get("category") or ""),
            "Окно": _window_text(row),
            "Результат": str(row.get("result") or ""),
            "_sort": (
                str(row.get("work_date") or ""),
                str(row.get("admin_name") or ""),
                str(row.get("marked_at") or ""),
                str(row.get("client_name") or ""),
            ),
        }
        for row in marks
    ]


def write_report(rows: list[dict], path: Path) -> None:
    """Записать XLSX с колонками отчёта (без служебных полей)."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = SHEET_TITLE
    sheet.append(list(COLUMNS))
    for row in rows:
        sheet.append([row.get(column, "") for column in COLUMNS])
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        target_date = (
            datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else None
        )
    except ValueError:
        print(
            f"Некорректная дата {args.date!r}: ожидается ГГГГ-ММ-ДД.",
            file=sys.stderr,
        )
        return 2
    if target_date is None and not args.all:
        target_date = date.today() - timedelta(days=1)
    company_id = str(args.company).strip() if args.company else None
    store = ContactLogStore(Path(args.db).expanduser() if args.db else None)
    try:
        rows = report_rows(
            store,
            company_id=company_id,
            target_date=target_date,
            include_unmarked=args.include_unmarked,
        )
    except (ContactLogError, ValueError) as exc:
        print(f"База контактов недоступна: {exc}", file=sys.stderr)
        return 3
    if not rows:
        if target_date is not None:
            print(f"За {target_date:%d.%m.%Y} метки не найдены.")
        else:
            print("Меток в базе пока нет.")
        return 0
    rows.sort(key=lambda item: item["_sort"])
    output_dir = Path(args.output_dir).expanduser() if args.output_dir else ROOT
    stamp = datetime.now()
    file_day = target_date or stamp.date()
    output = output_dir / (
        f"Клиенты_с_меткой_{file_day:%Y%m%d}_{stamp:%H%M%S}.xlsx"
    )
    try:
        write_report(rows, output)
    except OSError as exc:
        print(f"Не удалось сохранить файл {output}: {exc}", file=sys.stderr)
        return 3
    print(f"Найдено клиентов с меткой: {len(rows)}")
    print(f"Файл сохранён: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
