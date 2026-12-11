"""Импорт XLSX-отчётов «Кого позвать» в локальную базу контактов.

Запуск:
    python import_contacts.py --all
    python import_contacts.py --company 78021
    python import_contacts.py --company 183947 --date 2026-12-05
    python import_contacts.py --file "Отчёт_183947_20261205.xlsx"
    python import_contacts.py --all --dry-run

Порядок: план (что будет создано/обновлено, где не определён администратор)
→ диалог по администратору → подтверждение → запись в
`dashboard/.data/contact_log.sqlite3`. Ничего не отправляется, JSON статусов и
записи YCLIENTS не меняются.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard.contact_log import ContactLogError, ContactLogStore  # noqa: E402
from dashboard.contact_log_import import (  # noqa: E402
    ANSWER_CANCEL,
    ANSWER_MANUAL,
    ANSWER_REGISTRY,
    ANSWER_SKIP,
    AdminAnswer,
    AdminQuestion,
    ContactImportError,
    apply_import,
    plan_import,
    render_file_lines,
)

EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_USAGE = 2
EXIT_FAILED = 3

CONFIRM_YES = {"да", "д", "yes", "y", "1"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Импорт отчётов «Кого позвать» в базу контактов (XLSX — источник "
            "истины). По умолчанию после плана нужно подтверждение."
        )
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Все отчёты Отчёт_*.xlsx в корне проекта и в reports/.",
    )
    parser.add_argument("--company", default=None, help="Только указанный филиал.")
    parser.add_argument("--date", default=None, help="Только дата работы (ГГГГ-ММ-ДД).")
    parser.add_argument("--file", default=None, help="Один конкретный XLSX-отчёт.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Показать сводку и ничего не записывать.",
    )
    parser.add_argument("--db", default=None, help="Путь к базе contact_log.sqlite3.")
    parser.add_argument(
        "--reports-dir",
        action="append",
        default=None,
        help="Каталог с отчётами (можно несколько).",
    )
    parser.add_argument(
        "--status-dir",
        default=None,
        help="Каталог с JSON статусов (по умолчанию dashboard/.data).",
    )
    return parser.parse_args(argv)


def console_ask(question: AdminQuestion) -> AdminAnswer:
    """Диалог по администратору отчёта (варианты 1–4 из задания)."""
    print()
    print(question.text())
    registry = question.registry
    count = len(registry)
    while True:
        raw = input("Номер варианта: ").strip()
        try:
            choice = int(raw)
        except ValueError:
            print("Введите номер варианта.")
            continue
        if 1 <= choice <= count:
            admin_id, _name = registry[choice - 1]
            return AdminAnswer(ANSWER_REGISTRY, admin_id=admin_id)
        if choice == count + 1:
            name = input("ФИО администратора: ").strip()
            if not name:
                print("ФИО не может быть пустым.")
                continue
            return AdminAnswer(ANSWER_MANUAL, admin_name=name)
        if choice == count + 2:
            return AdminAnswer(ANSWER_SKIP)
        if choice == count + 3:
            return AdminAnswer(ANSWER_CANCEL)
        print("Нет такого варианта.")


def confirm(prompt: str = "Подтвердить импорт? [да/нет]") -> bool:
    return input(f"{prompt} ").strip().casefold() in CONFIRM_YES


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(
            f"Некорректная дата {value!r}: ожидается ГГГГ-ММ-ДД."
        ) from exc


def main(
    argv: list[str] | None = None,
    *,
    registry_loader: Callable[..., Any] | None = None,
) -> int:
    args = parse_args(argv)
    if args.file and args.all:
        print("--file и --all вместе не используются.", file=sys.stderr)
        return EXIT_USAGE
    try:
        work_date = parse_date(args.date)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    if args.file:
        files = [Path(args.file).expanduser()]
        if not files[0].exists():
            print(f"Файл не найден: {files[0]}", file=sys.stderr)
            return EXIT_USAGE
    else:
        files = None
    report_dirs = (
        [Path(item).expanduser() for item in args.reports_dir]
        if args.reports_dir
        else [ROOT, ROOT / "reports"]
    )
    store = ContactLogStore(Path(args.db).expanduser() if args.db else None)
    options: dict[str, Any] = dict(
        company_id=args.company,
        work_date=work_date,
        files=files,
        report_dirs=report_dirs,
        status_dir=Path(args.status_dir).expanduser() if args.status_dir else None,
        ask_admin=None if args.dry_run else console_ask,
    )
    if registry_loader is not None:
        options["registry_loader"] = registry_loader
    try:
        plan = plan_import(store, **options)
    except ContactImportError as exc:
        print(f"Импорт не выполнен: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except ContactLogError as exc:
        print(f"База контактов недоступна: {exc}", file=sys.stderr)
        return EXIT_FAILED

    for line in render_file_lines(plan):
        print(line)
    for item in plan.files:
        for warning in item.warnings:
            print(f"[{item.company_id or '?'}] {item.path.name}: {warning}")
    print()
    summary = plan.summary_text()
    if summary:
        print(summary)
        print()

    if plan.cancelled:
        print("Импорт отменён. База не изменена.")
        return EXIT_OK
    if args.dry_run:
        print("--dry-run: база не изменена.")
        return EXIT_OK
    if not confirm():
        print("Импорт отменён. База не изменена.")
        return EXIT_OK

    result = apply_import(plan, store)
    print(
        f"Готово: файлов {result.files}, создано {result.created}, "
        f"обновлено {result.updated}, пропущено {result.skipped}."
    )
    if result.errors:
        for text in result.errors:
            print(f"! {text}", file=sys.stderr)
        return EXIT_PARTIAL
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
