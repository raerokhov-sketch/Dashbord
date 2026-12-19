"""Ручной дымовой тест Google-транспорта (этап 0).

Режимы:
* `--read-only` — только чтение: список листов и наличие листов из настроек;
* `--write-test` — пишет и удаляет строку `selftest` в листе журнала.

Скрипт ничего не печатает о JSON-ключе: ни путь, ни содержимое. Без флага
`--write-test` не выполняется ни одной операции записи. Запускать только на
копии таблицы: её ID задаётся через `GOOGLE_SPREADSHEET_ID` в `.env`.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

from dashboard.sheets.client import GoogleSheetsClient  # noqa: E402
from dashboard.sheets.errors import SheetsConfigError, SheetsError  # noqa: E402

SELFTEST_NOTE = "selftest"
DEFAULT_SHEET_SUMMARY = "Сводка"
DEFAULT_SHEET_CALLS = "Кого позвать"
DEFAULT_SHEET_LOG = "Журнал"
DEFAULT_TIMEOUT = 30.0
DEFAULT_RETRIES = 3


def load_settings(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Настройки Google-транспорта из окружения.

    Содержимое JSON-ключа не читается: возвращается только путь к файлу.
    """
    if env is None:
        load_dotenv(ROOT / ".env")
        source: Mapping[str, str] = os.environ
    else:
        source = env

    def _text(name: str, default: str = "") -> str:
        value = source.get(name, "")
        text = str(value).strip() if value is not None else ""
        return text or default

    try:
        timeout = float(_text("GOOGLE_SHEETS_TIMEOUT", str(DEFAULT_TIMEOUT)))
    except ValueError as exc:
        raise SheetsConfigError("GOOGLE_SHEETS_TIMEOUT должен быть числом.") from exc
    try:
        retries = int(_text("GOOGLE_SHEETS_RETRIES", str(DEFAULT_RETRIES)))
    except ValueError as exc:
        raise SheetsConfigError("GOOGLE_SHEETS_RETRIES должен быть целым числом.") from exc
    if timeout <= 0:
        raise SheetsConfigError("GOOGLE_SHEETS_TIMEOUT должен быть больше нуля.")
    if retries < 0:
        raise SheetsConfigError("GOOGLE_SHEETS_RETRIES не может быть отрицательным.")
    return {
        "service_account_json": _text("GOOGLE_SERVICE_ACCOUNT_JSON"),
        "spreadsheet_id": _text("GOOGLE_SPREADSHEET_ID"),
        "sheet_summary": _text("GOOGLE_SHEET_SUMMARY", DEFAULT_SHEET_SUMMARY),
        "sheet_calls": _text("GOOGLE_SHEET_CALLS", DEFAULT_SHEET_CALLS),
        "sheet_log": _text("GOOGLE_SHEET_LOG", DEFAULT_SHEET_LOG),
        "timeout": timeout,
        "retries": retries,
    }


def assert_write_allowed(
    *,
    write_test: bool,
    spreadsheet_id: str,
    service_account_json: str,
) -> None:
    """Запись разрешена только по явному флагу и при заданных настройках."""
    if not write_test:
        raise SheetsConfigError("Запись отключена: нужен флаг --write-test.")
    if not str(spreadsheet_id or "").strip():
        raise SheetsConfigError("GOOGLE_SPREADSHEET_ID не задан.")
    if not str(service_account_json or "").strip():
        raise SheetsConfigError("GOOGLE_SERVICE_ACCOUNT_JSON не задан.")
    if not Path(service_account_json).is_file():
        raise SheetsConfigError("Файл ключа сервисного аккаунта не найден.")


def build_client(settings: Mapping[str, Any]) -> GoogleSheetsClient:
    return GoogleSheetsClient(
        service_account_json=settings["service_account_json"],
        spreadsheet_id=settings["spreadsheet_id"],
        retries=int(settings["retries"]),
        timeout=float(settings["timeout"]),
    )


def run_read_only(client: GoogleSheetsClient, settings: Mapping[str, Any]) -> int:
    """Ничего не пишет: листы таблицы и наличие листов из настроек."""
    titles = client.list_sheets()
    print(f"Листов в таблице: {len(titles)}")
    configured = (
        settings["sheet_summary"],
        settings["sheet_calls"],
        settings["sheet_log"],
    )
    for title in configured:
        if not title:
            continue
        if title in titles:
            rows = client.read_values(title, "A1:AZ1")
            columns = len(rows[0]) if rows else 0
            print(f"Лист «{title}»: есть, столбцов в первой строке: {columns}")
        else:
            print(f"Лист «{title}»: нет")
    return 0


def run_write_test(client: GoogleSheetsClient, settings: Mapping[str, Any]) -> int:
    """Пишет строку `selftest` в лист журнала и удаляет её."""
    sheet = str(settings["sheet_log"])
    client.ensure_sheet(sheet)
    marker = f"{SELFTEST_NOTE} {datetime.now().isoformat(timespec='seconds')}"
    before = client.read_values(sheet, "A:A")
    next_row = len(before) + 1
    client.write_values(sheet, f"A{next_row}", [[marker]])
    written = client.read_values(sheet, f"A{next_row}")
    if not written or str(written[0][0]).strip() != marker:
        raise SheetsError("Контрольное чтение не подтвердило строку selftest.")
    print(f"Строка selftest записана: {next_row}")
    client.delete_rows(sheet, next_row, next_row)
    after = client.read_values(sheet, f"A{next_row}")
    if after and str(after[0][0]).strip() == marker:
        raise SheetsError("Строка selftest осталась после удаления.")
    print("Строка selftest удалена.")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Проверка Google-транспорта на копии таблицы. Ничего не печатает "
            "о JSON-ключе; запись — только с флагом --write-test."
        )
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--read-only",
        action="store_true",
        help="только чтение, запись не выполняется",
    )
    group.add_argument(
        "--write-test",
        action="store_true",
        help="записать и удалить строку selftest в листе журнала",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        if args.write_test:
            assert_write_allowed(
                write_test=True,
                spreadsheet_id=str(settings["spreadsheet_id"]),
                service_account_json=str(settings["service_account_json"]),
            )
        client = build_client(settings)
        if args.read_only:
            return run_read_only(client, settings)
        return run_write_test(client, settings)
    except SheetsError as exc:
        print(f"Ошибка Google Sheets: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

