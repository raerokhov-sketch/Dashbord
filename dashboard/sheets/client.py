"""Клиент Google Sheets API с ленивой авторизацией.

Перенесён из `AI_content` (`src/rag_assistant/sheets/client.py`) без правок
логики ретраев и маппинга ошибок 401/403/404. Добавлено только недостающее
для рабочей таблицы филиала: создание листа, `batchUpdate` (ширины столбцов,
перенос текста, скрытие столбцов, закрепление, защищённые диапазоны) и
запись с `valueInputOption="USER_ENTERED"`.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from .errors import (
    SheetNotFoundError,
    SheetsConfigError,
    SheetsError,
    SheetsNotFoundError,
    SheetsPermissionError,
    SheetsUnavailableError,
)
from .schema import a1_range, column_index

SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
PROTECTED_RANGE_NOTE = (
    "Системные столбцы: не изменять — данные обновляются автоматически."
)


class SheetsClient(Protocol):
    """Минимальный интерфейс чтения/записи листов."""

    def list_sheets(self) -> list[str]: ...
    def read_values(self, sheet: str, range_a1: str) -> list[list[str]]: ...
    def clear_values(self, sheet: str, range_a1: str) -> dict[str, Any]: ...
    def append_rows(self, sheet: str, rows: Sequence[Sequence[str]]) -> str: ...
    def update_values(
        self, sheet: str, range_a1: str, values: Sequence[Sequence[str]]
    ) -> None: ...
    def delete_rows(self, sheet: str, start_row: int, end_row: int) -> None: ...


def _status_code(exc: Exception) -> int | None:
    response = getattr(exc, "resp", None)
    if isinstance(response, int):
        return response
    status = getattr(response, "status", None)
    if isinstance(status, int):
        return status
    for name in ("status_code", "status", "code"):
        value = getattr(exc, name, None)
        if isinstance(value, int):
            return value
    return None


def _is_network_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    text = str(exc).lower()
    return any(
        marker in text
        for marker in ("timeout", "timed out", "connection", "temporarily unavailable")
    )


def _cell_index(text: str) -> tuple[int, int | None]:
    """Разбирает «A» или «A1» в индекс столбца (1-based) и строку (1-based)."""
    letters = ""
    digits = ""
    for char in str(text).strip().replace("$", ""):
        if char.isalpha():
            if digits:
                raise ValueError(f"Некорректная ячейка A1: {text!r}")
            letters += char
        elif char.isdigit():
            digits += char
        else:
            raise ValueError(f"Некорректная ячейка A1: {text!r}")
    if not letters:
        raise ValueError(f"Некорректная ячейка A1: {text!r}")
    column = column_index(letters)
    if not digits:
        return column, None
    row = int(digits)
    if row < 1:
        raise ValueError(f"Номер строки должен быть положительным: {text!r}")
    return column, row


def _grid_range(sheet_id: int, range_a1: str) -> dict[str, Any]:
    """GridRange для A1-диапазона: «A1», «A1:K1», «A:B», «A5:K»."""
    text = str(range_a1 or "").strip()
    if not text:
        raise ValueError("Пустой диапазон A1.")
    start_text, _, end_text = text.partition(":")
    start_column, start_row = _cell_index(start_text)
    if end_text:
        end_column, end_row = _cell_index(end_text)
    else:
        end_column, end_row = start_column, start_row
    if end_column < start_column:
        raise ValueError(f"Конец диапазона левее начала: {range_a1!r}")
    if start_row is not None and end_row is not None and end_row < start_row:
        raise ValueError(f"Конец диапазона выше начала: {range_a1!r}")
    grid: dict[str, Any] = {
        "sheetId": int(sheet_id),
        "startColumnIndex": start_column - 1,
        "endColumnIndex": end_column,
    }
    if start_row is not None:
        grid["startRowIndex"] = start_row - 1
        if end_row is not None:
            grid["endRowIndex"] = end_row
    return grid


def _dimension_request(
    sheet_id: int, column: int, name: str, value: Any
) -> dict[str, Any]:
    """Запрос на свойство одного столбца (ширина, скрытие)."""
    return {
        "updateDimensionProperties": {
            "range": {
                "sheetId": int(sheet_id),
                "dimension": "COLUMNS",
                "startIndex": int(column),
                "endIndex": int(column) + 1,
            },
            "properties": {name: value},
            "fields": name,
        }
    }


def build_repeat_cell_request(
    sheet_id: int,
    *,
    start_row: int,
    end_row: int,
    start_column: int,
    end_column: int,
    cell_format: Mapping[str, Any],
    fields: str,
) -> dict[str, Any]:
    """`repeatCell`: применить формат к прямоугольнику ячеек."""
    return {
        "repeatCell": {
            "range": {
                "sheetId": int(sheet_id),
                "startRowIndex": int(start_row),
                "endRowIndex": int(end_row),
                "startColumnIndex": int(start_column),
                "endColumnIndex": int(end_column),
            },
            "cell": {"userEnteredFormat": dict(cell_format)},
            "fields": str(fields),
        }
    }


def build_basic_filter_request(
    sheet_id: int,
    *,
    start_row: int,
    end_row: int,
    start_column: int,
    end_column: int,
) -> dict[str, Any]:
    """`setBasicFilter` на блок скрипта (заменяет прежний фильтр листа)."""
    return {
        "setBasicFilter": {
            "filter": {
                "range": {
                    "sheetId": int(sheet_id),
                    "startRowIndex": int(start_row),
                    "endRowIndex": int(end_row),
                    "startColumnIndex": int(start_column),
                    "endColumnIndex": int(end_column),
                }
            }
        }
    }


def sheet_properties(sheet: Mapping[str, Any]) -> dict[str, Any]:
    """`properties` листа из ответа `spreadsheets.get`."""
    props = sheet.get("properties") if isinstance(sheet, Mapping) else None
    return dict(props) if isinstance(props, Mapping) else {}


def legacy_layout_summary(sheets: Sequence[Mapping[str, Any]]) -> list[str]:
    """Понятный список разметки импорта XLSX на листах (для подтверждения)."""
    lines: list[str] = []
    for sheet in sheets:
        props = sheet_properties(sheet)
        title = str(props.get("title") or "")
        merges = sheet.get("merges") or []
        if merges:
            rows = sorted(
                {
                    f"{int(item.get('startRowIndex', 0)) + 1}–"
                    f"{int(item.get('endRowIndex', 0))}"
                    for item in merges
                    if isinstance(item, Mapping)
                }
            )
            lines.append(
                f"лист «{title}»: объединения ячеек — {len(merges)} шт. "
                f"(строки {', '.join(rows)})"
            )
        if sheet.get("basicFilter"):
            rng = (sheet.get("basicFilter") or {}).get("range") or {}
            lines.append(
                f"лист «{title}»: basicFilter — строки "
                f"{int(rng.get('startRowIndex', 0)) + 1}–{int(rng.get('endRowIndex', 0))}, "
                f"столбцы {int(rng.get('startColumnIndex', 0)) + 1}–"
                f"{int(rng.get('endColumnIndex', 0))}"
            )
        groups = sheet.get("rowGroups") or []
        if groups:
            lines.append(f"лист «{title}»: rowGroups — {len(groups)} шт.")
        for chart in sheet.get("charts") or []:
            spec = chart.get("spec") or {}
            lines.append(
                f"лист «{title}»: диаграмма {chart.get('chartId')} "
                f"«{spec.get('title', '')}»"
            )
    return lines


def build_legacy_cleanup_requests(
    sheets: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Запросы `batchUpdate` для снятия разметки импорта XLSX.

    Возвращает только то, что реально есть на листах: повторный вызов после
    очистки даёт пустой список (идемпотентно).
    """
    requests: list[dict[str, Any]] = []
    for sheet in sheets:
        props = sheet_properties(sheet)
        sheet_id = props.get("sheetId")
        if sheet_id is None:
            continue
        grid = props.get("gridProperties") or {}
        rows = int(grid.get("rowCount") or 0)
        columns = int(grid.get("columnCount") or 0)
        if sheet.get("merges") and rows > 0 and columns > 0:
            requests.append(
                {
                    "unmergeCells": {
                        "range": {
                            "sheetId": int(sheet_id),
                            "startRowIndex": 0,
                            "endRowIndex": rows,
                            "startColumnIndex": 0,
                            "endColumnIndex": columns,
                        }
                    }
                }
            )
        if sheet.get("basicFilter"):
            requests.append({"clearBasicFilter": {"sheetId": int(sheet_id)}})
        for group in sheet.get("rowGroups") or []:
            rng = group.get("range") or {}
            requests.append(
                {
                    "deleteDimensionGroup": {
                        "range": {
                            "sheetId": int(sheet_id),
                            "dimension": "ROWS",
                            "startIndex": int(rng.get("startIndex", 0)),
                            "endIndex": int(rng.get("endIndex", 0)),
                        }
                    }
                }
            )
        for chart in sheet.get("charts") or []:
            chart_id = chart.get("chartId")
            if chart_id is not None:
                requests.append(
                    {"deleteEmbeddedObject": {"objectId": int(chart_id)}}
                )
    return requests


def build_layout_requests(
    sheet_id: int,
    *,
    column_widths: Mapping[int, int] | None = None,
    wrap_columns: Sequence[int] = (),
    hidden_columns: Sequence[int] = (),
    frozen_rows: int = 0,
    frozen_columns: int = 0,
    protected_ranges: Sequence[str] = (),
    protect_warning_only: bool = True,
    protect_description: str = PROTECTED_RANGE_NOTE,
) -> list[dict[str, Any]]:
    """Запросы `batchUpdate` для оформления листа. Сеть не используется.

    Индексы столбцов — 0-based, как в Google Sheets API. Защита по умолчанию
    предупреждающая (`warningOnly=True`), чтобы администратор не блокировался
    полностью при правке живой таблицы.
    """
    sheet = int(sheet_id)
    if sheet < 0:
        raise ValueError("sheetId не может быть отрицательным.")
    if int(frozen_rows) < 0 or int(frozen_columns) < 0:
        raise ValueError("Закреплённые строки и столбцы не могут быть отрицательными.")
    requests: list[dict[str, Any]] = []
    if frozen_rows or frozen_columns:
        requests.append(
            {
                "updateSheetProperties": {
                    "properties": {
                        "sheetId": sheet,
                        "gridProperties": {
                            "frozenRowCount": int(frozen_rows),
                            "frozenColumnCount": int(frozen_columns),
                        },
                    },
                    "fields": (
                        "gridProperties.frozenRowCount,"
                        "gridProperties.frozenColumnCount"
                    ),
                }
            }
        )
    for column, width in sorted((column_widths or {}).items()):
        if int(column) < 0 or int(width) <= 0:
            raise ValueError("Ширина столбца должна быть положительной.")
        requests.append(_dimension_request(sheet, column, "pixelSize", int(width)))
    for column in sorted({int(item) for item in hidden_columns}):
        if column < 0:
            raise ValueError(
                "Индекс скрываемого столбца не может быть отрицательным."
            )
        requests.append(_dimension_request(sheet, column, "hiddenByUser", True))
    wrap = sorted({int(item) for item in wrap_columns})
    if wrap:
        if wrap[0] < 0:
            raise ValueError(
                "Индекс столбца с переносом не может быть отрицательным."
            )
        requests.append(
            {
                "repeatCell": {
                    "range": {
                        "sheetId": sheet,
                        "startColumnIndex": wrap[0],
                        "endColumnIndex": wrap[-1] + 1,
                    },
                    "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
                    "fields": "userEnteredFormat.wrapStrategy",
                }
            }
        )
    for range_a1 in protected_ranges:
        requests.append(
            {
                "addProtectedRange": {
                    "protectedRange": {
                        "range": _grid_range(sheet, range_a1),
                        "warningOnly": bool(protect_warning_only),
                        "description": str(protect_description),
                    }
                }
            }
        )
    return requests


class GoogleSheetsClient:
    """Обёртка над spreadsheets API (scope spreadsheets)."""

    def __init__(
        self,
        *,
        service_account_json: Path | str,
        spreadsheet_id: str,
        retries: int = 3,
        timeout: float = 30.0,
        backoff: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        service=None,
    ) -> None:
        spreadsheet_id = str(spreadsheet_id or "").strip()
        if not spreadsheet_id:
            raise SheetsConfigError(
                "GOOGLE_SPREADSHEET_ID не задан. Укажите ID таблицы в .env."
            )
        if retries < 0:
            raise ValueError("Число повторов не должно быть отрицательным.")
        self._service_account_json = Path(service_account_json)
        self._spreadsheet_id = spreadsheet_id
        self._retries = retries
        self._timeout = timeout
        self._backoff = backoff
        self._sleep = sleep
        self._service = service

    @property
    def service(self):
        if self._service is None:
            self._service = self._build_service()
        return self._service

    def _build_service(self):
        if not self._service_account_json.is_file():
            raise SheetsConfigError(
                "Файл ключа сервисного аккаунта не найден. "
                "Проверьте GOOGLE_SERVICE_ACCOUNT_JSON в .env."
            )
        try:
            from google.oauth2 import service_account
            from googleapiclient.discovery import build
        except ImportError as exc:  # библиотеки не установлены
            raise SheetsConfigError(
                "Установите google-api-python-client и google-auth "
                "(см. requirements.txt)."
            ) from exc
        credentials = service_account.Credentials.from_service_account_file(
            str(self._service_account_json),
            scopes=[SHEETS_SCOPE],
        )
        return build(
            "sheets",
            "v4",
            credentials=credentials,
            cache_discovery=False,
        )

    def list_sheets(self) -> list[str]:
        payload = self._execute(
            lambda: self.service.spreadsheets()
            .get(
                spreadsheetId=self._spreadsheet_id,
                fields="sheets.properties.title",
            )
            .execute()
        )
        return [
            str(item.get("properties", {}).get("title", ""))
            for item in payload.get("sheets", [])
            if item.get("properties", {}).get("title")
        ]

    def read_values(self, sheet: str, range_a1: str) -> list[list[str]]:
        target = a1_range(sheet, range_a1)
        payload = self._execute(
            lambda: self.service.spreadsheets()
            .values()
            .get(
                spreadsheetId=self._spreadsheet_id,
                range=target,
                valueRenderOption="FORMATTED_VALUE",
            )
            .execute()
        )
        rows = payload.get("values", [])
        return [
            ["" if value is None else str(value) for value in row]
            for row in rows
            if isinstance(row, list)
        ]

    def clear_values(self, sheet: str, range_a1: str) -> dict[str, Any]:
        """Очистить значения диапазона; оформление листа не меняется.

        Используется для идемпотентной перезаписи листа: сначала clear
        диапазона, которым владеет скрипт, затем `update` с A1. Возвращает
        ответ API (`clearedRange` и т.п.) для вывода в лог.
        """
        target = a1_range(sheet, range_a1)
        payload = self._execute(
            lambda: self.service.spreadsheets()
            .values()
            .clear(spreadsheetId=self._spreadsheet_id, range=target)
            .execute()
        )
        return payload if isinstance(payload, dict) else {}

    def append_rows(self, sheet: str, rows: Sequence[Sequence[str]]) -> str:
        target = a1_range(sheet, "A1")
        payload = self._execute(
            lambda: self.service.spreadsheets()
            .values()
            .append(
                spreadsheetId=self._spreadsheet_id,
                range=target,
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [list(row) for row in rows]},
            )
            .execute()
        )
        return str(payload.get("updates", {}).get("updatedRange", ""))

    def update_values(
        self, sheet: str, range_a1: str, values: Sequence[Sequence[str]]
    ) -> None:
        target = a1_range(sheet, range_a1)
        self._execute(
            lambda: self.service.spreadsheets()
            .values()
            .update(
                spreadsheetId=self._spreadsheet_id,
                range=target,
                valueInputOption="RAW",
                body={"values": [list(row) for row in values]},
            )
            .execute()
        )

    def delete_rows(self, sheet: str, start_row: int, end_row: int) -> None:
        if end_row < start_row:
            return
        metadata = self._execute(
            lambda: self.service.spreadsheets()
            .get(
                spreadsheetId=self._spreadsheet_id,
                fields="sheets.properties(sheetId,title)",
            )
            .execute()
        )
        entries = [
            item.get("properties", {})
            for item in metadata.get("sheets", [])
        ]
        titles = [str(item.get("title", "")) for item in entries]
        sheet_id = next(
            (
                item.get("sheetId")
                for item in entries
                if str(item.get("title", "")) == sheet
            ),
            None,
        )
        if sheet_id is None:
            raise SheetNotFoundError(sheet, titles)
        request = {
            "deleteDimension": {
                "range": {
                    "sheetId": int(sheet_id),
                    "dimension": "ROWS",
                    "startIndex": int(start_row) - 1,
                    "endIndex": int(end_row),
                }
            }
        }
        self._execute(
            lambda: self.service.spreadsheets()
            .batchUpdate(
                spreadsheetId=self._spreadsheet_id,
                body={"requests": [request]},
            )
            .execute()
        )

    def batch_update(
        self, requests: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """Выполнить пакет запросов `spreadsheets.batchUpdate`."""
        selected = [dict(item) for item in requests]
        if not selected:
            return {}
        payload = self._execute(
            lambda: self.service.spreadsheets()
            .batchUpdate(
                spreadsheetId=self._spreadsheet_id,
                body={"requests": selected},
            )
            .execute()
        )
        return payload if isinstance(payload, dict) else {}

    def spreadsheet_sheets(self) -> list[dict[str, Any]]:
        """Листы таблицы с разметкой: `properties`, `charts`, `merges`,
        `basicFilter`, `rowGroups`. Нужно для идемпотентных графиков и снятия
        разметки импорта XLSX (значения ячеек не читаются)."""
        payload = self._execute(
            lambda: self.service.spreadsheets()
            .get(spreadsheetId=self._spreadsheet_id)
            .execute()
        )
        if not isinstance(payload, dict):
            return []
        return [
            item for item in payload.get("sheets", []) if isinstance(item, dict)
        ]

    def sheet_entries(self) -> list[dict[str, Any]]:
        """Свойства листов таблицы: `sheetId` и `title`."""
        payload = self._execute(
            lambda: self.service.spreadsheets()
            .get(
                spreadsheetId=self._spreadsheet_id,
                fields="sheets.properties(sheetId,title)",
            )
            .execute()
        )
        if not isinstance(payload, dict):
            return []
        entries: list[dict[str, Any]] = []
        for item in payload.get("sheets", []):
            properties = item.get("properties", {}) if isinstance(item, dict) else {}
            if isinstance(properties, dict):
                entries.append(properties)
        return entries

    def sheet_id(self, sheet: str) -> int:
        """`sheetId` по названию; `SheetNotFoundError` с перечнем листов."""
        entries = self.sheet_entries()
        titles = [str(item.get("title", "")) for item in entries]
        for item in entries:
            if str(item.get("title", "")) == str(sheet):
                try:
                    return int(item.get("sheetId"))
                except (TypeError, ValueError) as exc:
                    raise SheetsError(f"Лист «{sheet}» без sheetId.") from exc
        raise SheetNotFoundError(str(sheet), titles)

    def create_sheet(
        self,
        sheet: str,
        *,
        index: int | None = None,
        rows: int = 1000,
        columns: int = 26,
        hidden: bool = False,
    ) -> int:
        """Создать лист и вернуть его `sheetId`."""
        title = str(sheet or "").strip()
        if not title:
            raise ValueError("Название листа не может быть пустым.")
        if int(rows) < 1 or int(columns) < 1:
            raise ValueError("Размер листа должен быть положительным.")
        properties: dict[str, Any] = {
            "title": title,
            "gridProperties": {
                "rowCount": int(rows),
                "columnCount": int(columns),
            },
        }
        if hidden:
            properties["hidden"] = True
        if index is not None:
            if int(index) < 0:
                raise ValueError("Позиция листа не может быть отрицательной.")
            properties["index"] = int(index)
        payload = self.batch_update([{"addSheet": {"properties": properties}}])
        replies = payload.get("replies", [])
        created: Any = {}
        if isinstance(replies, list) and replies and isinstance(replies[0], dict):
            added = replies[0].get("addSheet", {})
            if isinstance(added, dict):
                created = added.get("properties", {})
        sheet_id = created.get("sheetId") if isinstance(created, dict) else None
        if not isinstance(sheet_id, int):
            raise SheetsError("Google Sheets не вернул sheetId созданного листа.")
        return sheet_id

    def ensure_sheet(
        self,
        sheet: str,
        *,
        rows: int = 1000,
        columns: int = 26,
        hidden: bool = False,
    ) -> int:
        """`sheetId` существующего листа или создание нового."""
        try:
            return self.sheet_id(sheet)
        except SheetNotFoundError:
            return self.create_sheet(
                sheet, rows=rows, columns=columns, hidden=hidden
            )

    def write_values(
        self,
        sheet: str,
        range_a1: str,
        values: Sequence[Sequence[str]],
        *,
        value_input_option: str = "USER_ENTERED",
    ) -> dict[str, Any]:
        """Запись значений; по умолчанию `USER_ENTERED` (ссылки и форматы).

        Возвращает ответ API (`updatedRange`, `updatedRows` и т.п.).
        """
        target = a1_range(sheet, range_a1)
        payload = self._execute(
            lambda: self.service.spreadsheets()
            .values()
            .update(
                spreadsheetId=self._spreadsheet_id,
                range=target,
                valueInputOption=str(value_input_option),
                body={"values": [list(row) for row in values]},
            )
            .execute()
        )
        return payload if isinstance(payload, dict) else {}

    def apply_layout(
        self,
        sheet: str,
        *,
        column_widths: Mapping[int, int] | None = None,
        wrap_columns: Sequence[int] = (),
        hidden_columns: Sequence[int] = (),
        frozen_rows: int = 0,
        frozen_columns: int = 0,
        protected_ranges: Sequence[str] = (),
        protect_warning_only: bool = True,
    ) -> None:
        """Оформление листа одним `batchUpdate` (ширины, перенос, защита)."""
        requests = build_layout_requests(
            self.sheet_id(sheet),
            column_widths=column_widths,
            wrap_columns=wrap_columns,
            hidden_columns=hidden_columns,
            frozen_rows=frozen_rows,
            frozen_columns=frozen_columns,
            protected_ranges=protected_ranges,
            protect_warning_only=protect_warning_only,
        )
        self.batch_update(requests)

    def _execute(self, call: Callable[[], object]):
        last_error: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                return call()
            except Exception as exc:  # noqa: BLE001 — маппинг внешних ошибок
                if isinstance(exc, SheetsError):
                    raise
                last_error = exc
                status = _status_code(exc)
                if status in {401, 403}:
                    raise SheetsPermissionError(
                        "Нет прав на таблицу. Выдайте сервисному аккаунту "
                        "доступ «Редактор» и повторите."
                    ) from exc
                if status == 404:
                    raise SheetsNotFoundError(
                        "Таблица или лист не найдены. Проверьте "
                        "GOOGLE_SPREADSHEET_ID и названия листов."
                    ) from exc
                retryable = status in RETRYABLE_STATUSES or (
                    status is None and _is_network_error(exc)
                )
                if retryable and attempt < self._retries:
                    self._sleep(self._backoff * (2**attempt))
                    continue
                if retryable:
                    raise SheetsUnavailableError(
                        "Google Sheets недоступен. Проверьте сеть и повторите позже."
                    ) from exc
                raise SheetsError(f"Ошибка Google Sheets API: {exc}") from exc
        raise SheetsUnavailableError(
            "Google Sheets недоступен. Проверьте сеть и повторите позже."
        ) from last_error





