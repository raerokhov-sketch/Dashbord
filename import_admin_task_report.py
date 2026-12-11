"""Загрузка отметок администратора из XLSX обратно в локальный статус.

Филиал определяется по самому файлу (company_id, release_id, task_id и шапка
«Сводки»). Жёсткого значения по умолчанию нет: файл 183947 загружается в
статус 183947, файл 78021 — в статус 78021. Статус хранится отдельно по
филиалам: `dashboard/.data/admin_task_status_<филиал>.json`.

`--company-id` необязателен и служит только проверкой: если файл относится к
другому филиалу, импорт отклоняется.

Файл отчёта только читается: сеть не используется, записи YCLIENTS не
меняются. Пустая ячейка означает «не менять»; повторная загрузка того же
выпуска не создаёт дублей.

Примеры:
    python import_admin_task_report.py --file Отчёт_183947_20261201.xlsx
    python import_admin_task_report.py --file report.xlsx --dry-run
    python import_admin_task_report.py --file report.xlsx --company-id 183947
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard.admin_task_import import (  # noqa: E402
    DEFAULT_TIMEZONE,
    AdminTaskImportError,
    import_report,
)
from dashboard.daily_report_xlsx import CALL_SHEET  # noqa: E402


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Загрузка ответов администратора из XLSX отчёта обратно в "
            "локальный статус обработки. Филиал определяется по файлу."
        )
    )
    parser.add_argument("--file", required=True, help="Путь к XLSX отчёта.")
    parser.add_argument(
        "--company-id",
        "--company",
        dest="company_id",
        default=None,
        help=(
            "Необязательная проверка: ожидаемый филиал файла. Если файл "
            "относится к другому филиалу, импорт отклоняется. По умолчанию "
            "филиал берётся из файла."
        ),
    )
    parser.add_argument(
        "--status-path",
        default=None,
        help=(
            "Явный файл статуса (для проверки или нестандартного "
            "размещения). По умолчанию — отдельный файл филиала."
        ),
    )
    parser.add_argument(
        "--status-dir",
        default=None,
        help=(
            "Каталог данных для admin_task_status_<филиал>.json. "
            "По умолчанию dashboard/.data."
        ),
    )
    parser.add_argument(
        "--timezone",
        default=None,
        help=(
            "Часовой пояс для «Когда перезвонить». По умолчанию берётся из "
            "шапки «Сводки», иначе " + DEFAULT_TIMEZONE + "."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Показать, что будет загружено, без записи файла статуса.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report_path = Path(args.file).expanduser()
    if not report_path.exists():
        print(f"Файл не найден: {report_path}", file=sys.stderr)
        return 2
    status_path = (
        Path(args.status_path).expanduser() if args.status_path else None
    )
    status_dir = Path(args.status_dir).expanduser() if args.status_dir else None
    try:
        outcome = import_report(
            report_path,
            company_id=args.company_id,
            status_path=status_path,
            status_dir=status_dir,
            now=datetime.now(),
            timezone_name=args.timezone,
            sheet_name=CALL_SHEET,
            dry_run=bool(args.dry_run),
        )
    except AdminTaskImportError as exc:
        print(f"Импорт отклонён: {exc}", file=sys.stderr)
        return 2
    print(outcome.summary_text)
    print(f"Филиал: {outcome.company_id} · файл: {outcome.source}")
    if args.dry_run:
        print("Режим проверки: файл статуса не изменялся.")
    else:
        print(f"Статус обработки: {outcome.status_path}")
    for warning in outcome.warnings[:20]:
        print(f"  ! {warning}")
    if len(outcome.warnings) > 20:
        print(f"  … ещё предупреждений: {len(outcome.warnings) - 20}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
