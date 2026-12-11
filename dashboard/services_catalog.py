"""Read-only каталог услуг из существующей выгрузки YCLIENTS в Excel.

Источник — файл, который формирует `export_yclients.py` (лист «Услуги и тайминг»).
Сетевых запросов модуль не выполняет. Отсутствующие в выгрузке поля остаются
`None` и отображаются как «нет данных»; значения не подставляются.
"""

from __future__ import annotations

import math
import re
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from dashboard.service_timings import normalize_identifier, seconds_to_minutes


NO_DATA = "нет данных"
SHEET_NAME = "Услуги и тайминг"
STAFF_SHEET_NAME = "Сотрудники"

SERVICE_NAME_COLUMN = "Услуга"
SERVICE_ID_COLUMN = "ID услуги"
SERVICE_CATEGORY_COLUMN = "Категория"
STAFF_NAME_COLUMN = "Сотрудник"
STAFF_ID_COLUMN = "ID сотрудника"
PRICE_MIN_COLUMN = "Цена от"
PRICE_MAX_COLUMN = "Цена до"
DURATION_MINUTES_COLUMN = "Длительность, мин"
DURATION_SECONDS_COLUMN = "Длительность, сек"

# Лист «Сотрудники»: там же, где услуги, но ФИО в отдельной колонке.
STAFF_FULL_NAME_COLUMN = "ФИО"
STAFF_ACTIVE_COLUMN = "Активен"
# Необязательная колонка с явным признаком увольнения. В текущей выгрузке
# её нет, поэтому статус берётся из неё только если колонка присутствует.
STAFF_DISMISSED_COLUMN = "Уволен"
ACTIVE_VALUES = {"да", "yes", "true", "1"}
INACTIVE_VALUES = {"нет", "no", "false", "0"}

# Обязательны только колонки, идентифицирующие услугу. Отсутствие цены,
# мастера или длительности не блокирует экран: такие поля показываются как
# «нет данных».
REQUIRED_COLUMNS = (
    SERVICE_NAME_COLUMN,
    SERVICE_ID_COLUMN,
)

# Филиал в выгрузке отдельной колонкой не хранится: он закодирован в имени
# файла (`yclients_<company_id>_staff_services_price.xlsx`).
COMPANY_ID_PATTERN = re.compile(r"yclients_(\d+)_staff_services_price", re.IGNORECASE)
NON_VALUES = {"nan", "none", "nat", "null"}


class ServiceCatalogSourceError(Exception):
    """Выгрузку невозможно прочитать как каталог услуг."""


@dataclass(frozen=True)
class ServiceCatalogRow:
    service_name: str | None
    service_id: str | None
    company_id: str | None
    staff_name: str | None
    staff_id: str | None
    price_min: float | None
    price_max: float | None
    duration_minutes: float | None
    updated_at: datetime | None
    category: str | None = None


@dataclass(frozen=True)
class StaffRecord:
    """Сотрудник из листа «Сотрудники» выгрузки.

    ``active`` — значение колонки «Активен»; ``dismissed`` — явный признак
    увольнения, если выгрузка его содержит. Они независимы: неактивный мастер
    не обязательно уволен, а уволенный может отсутствовать в выгрузке.
    """

    staff_id: str
    name: str
    position: str
    active: bool | None
    dismissed: bool = False


@dataclass(frozen=True)
class ServiceCatalog:
    source_path: Path
    sheet_name: str
    company_id: str | None
    updated_at: datetime | None
    rows: tuple[ServiceCatalogRow, ...]
    staff: tuple[StaffRecord, ...] = ()


def default_export_path() -> Path:
    """Путь к выгрузке, которую формирует `export_yclients.py`."""
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import export_yclients as yclients

    return root / yclients.OUTPUT_FILE


def read_export_catalog(path: Path | str) -> ServiceCatalog:
    resolved = Path(path)
    if not resolved.is_file():
        raise ServiceCatalogSourceError(
            "Источник каталога услуг недоступен: файл выгрузки не найден — "
            f"{resolved}. Сформируйте его командой "
            "python export_yclients.py."
        )
    try:
        updated_at = datetime.fromtimestamp(
            resolved.stat().st_mtime, tz=timezone.utc
        )
        workbook = load_workbook(resolved, data_only=True, read_only=True)
    except (OSError, ValueError, zipfile.BadZipFile, InvalidFileException) as exc:
        raise ServiceCatalogSourceError(
            f"Не удалось прочитать выгрузку {resolved.name}: {exc}"
        ) from exc

    try:
        if SHEET_NAME not in workbook.sheetnames:
            available = ", ".join(workbook.sheetnames) or "нет"
            raise ServiceCatalogSourceError(
                f"Выгрузка {resolved.name} не содержит лист «{SHEET_NAME}». "
                f"Доступные листы: {available}."
            )
        rows_iterator = workbook[SHEET_NAME].iter_rows(
            min_row=1, values_only=True
        )
        columns = _column_indexes(next(rows_iterator, None))
        missing = [name for name in REQUIRED_COLUMNS if name not in columns]
        if missing:
            raise ServiceCatalogSourceError(
                f"Выгрузка {resolved.name}, лист «{SHEET_NAME}»: нет "
                f"обязательных колонок — {', '.join(missing)}."
            )
        company_id = _company_id_from_file_name(resolved.name)
        rows = _build_rows(rows_iterator, columns, company_id, updated_at)
        staff = _read_staff_records(workbook)
    except ServiceCatalogSourceError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ServiceCatalogSourceError(
            f"Не удалось прочитать выгрузку {resolved.name}: {exc}"
        ) from exc
    finally:
        workbook.close()

    ordered = sorted(
        rows,
        key=lambda row: (
            (row.service_name or "").casefold(),
            (row.staff_name or "").casefold(),
            row.service_id or "",
        ),
    )
    return ServiceCatalog(
        source_path=resolved,
        sheet_name=SHEET_NAME,
        company_id=company_id,
        updated_at=updated_at,
        rows=tuple(ordered),
        staff=tuple(staff),
    )


def filter_catalog_rows(
    rows: Iterable[ServiceCatalogRow],
    query: str | None,
) -> list[ServiceCatalogRow]:
    needle = (query or "").strip().casefold()
    available = list(rows)
    if not needle:
        return available
    return [
        row for row in available
        if row.service_name and needle in row.service_name.casefold()
    ]


def format_text(value: Any) -> str:
    text = _text(value)
    return text if text is not None else NO_DATA


def format_price(price_min: float | None, price_max: float | None) -> str:
    if price_min is None and price_max is None:
        return NO_DATA
    if price_min is not None and price_max is not None:
        if math.isclose(price_min, price_max):
            return f"{_format_number(price_min)} ₽"
        return (
            f"от {_format_number(price_min)} "
            f"до {_format_number(price_max)} ₽"
        )
    if price_min is not None:
        return f"от {_format_number(price_min)} ₽"
    return f"до {_format_number(price_max)} ₽"


def format_duration(minutes: float | None) -> str:
    if minutes is None:
        return NO_DATA
    return f"{_format_number(minutes)} мин"


def format_updated_at(value: datetime | None) -> str:
    if value is None:
        return NO_DATA
    return value.astimezone().strftime("%d.%m.%Y %H:%M")


def _build_rows(
    rows_iterator: Iterable[Any],
    columns: dict[str, int],
    company_id: str | None,
    updated_at: datetime | None,
) -> list[ServiceCatalogRow]:
    rows: list[ServiceCatalogRow] = []
    for values in rows_iterator:
        if not _has_values(values):
            continue
        service_name = _text(_cell(values, columns, SERVICE_NAME_COLUMN))
        service_id = normalize_identifier(
            _cell(values, columns, SERVICE_ID_COLUMN)
        )
        if service_name is None and service_id is None:
            continue
        duration_minutes = _positive_number(
            _cell(values, columns, DURATION_MINUTES_COLUMN)
        )
        if duration_minutes is None:
            duration_minutes = seconds_to_minutes(
                _cell(values, columns, DURATION_SECONDS_COLUMN)
            )
        rows.append(
            ServiceCatalogRow(
                service_name=service_name,
                service_id=service_id,
                company_id=company_id,
                staff_name=_text(_cell(values, columns, STAFF_NAME_COLUMN)),
                staff_id=normalize_identifier(
                    _cell(values, columns, STAFF_ID_COLUMN)
                ),
                price_min=_number(_cell(values, columns, PRICE_MIN_COLUMN)),
                price_max=_number(_cell(values, columns, PRICE_MAX_COLUMN)),
                duration_minutes=duration_minutes,
                updated_at=updated_at,
                category=_clean_category(
                    _cell(values, columns, SERVICE_CATEGORY_COLUMN)
                ),
            )
        )
    return rows


def _read_staff_records(workbook: Any) -> list[StaffRecord]:
    """Лист «Сотрудники»: ID, ФИО и признак активности.

    Пустой или отсутствующий лист не ошибка: статус мастера тогда неизвестен,
    а не выдуман.
    """
    if STAFF_SHEET_NAME not in workbook.sheetnames:
        return []
    try:
        rows_iterator = workbook[STAFF_SHEET_NAME].iter_rows(
            min_row=1, values_only=True
        )
        columns = _column_indexes(next(rows_iterator, None))
        if STAFF_ID_COLUMN not in columns:
            return []
        records: list[StaffRecord] = []
        for values in rows_iterator:
            if not _has_values(values):
                continue
            staff_id = normalize_identifier(_cell(values, columns, STAFF_ID_COLUMN))
            if staff_id is None:
                continue
            name = (
                _text(_cell(values, columns, STAFF_FULL_NAME_COLUMN))
                or _text(_cell(values, columns, STAFF_NAME_COLUMN))
                or ""
            )
            records.append(
                StaffRecord(
                    staff_id=staff_id,
                    name=name,
                    position=_text(
                        _cell(values, columns, "Должность / специализация")
                    )
                    or "",
                    active=_active_flag(_cell(values, columns, STAFF_ACTIVE_COLUMN)),
                    dismissed=_active_flag(
                        _cell(values, columns, STAFF_DISMISSED_COLUMN)
                    )
                    is True,
                )
            )
    except (OSError, ValueError, TypeError, KeyError):
        return []
    return records


def _clean_category(value: Any) -> str | None:
    """Название категории из выгрузки без служебных кавычек.

    В исходном файле встречаются значения вида ``Стрижки и укладки'``;
    такие кавычки не часть названия.
    """
    if value is None:
        return None
    text = " ".join(str(value).split()).strip().strip("'\"«»").strip()
    return text or None


def _active_flag(value: Any) -> bool | None:
    """Признак активности из выгрузки; неизвестное значение — ``None``."""
    text = _text(value)
    if text is None:
        return None
    normalized = text.casefold()
    if normalized in ACTIVE_VALUES:
        return True
    if normalized in INACTIVE_VALUES:
        return False
    return None


def _column_indexes(header: Iterable[Any] | None) -> dict[str, int]:
    columns: dict[str, int] = {}
    for index, title in enumerate(header or ()):
        name = str(title).strip() if title is not None else ""
        if name and name not in columns:
            columns[name] = index
    return columns


def _cell(
    values: tuple[Any, ...],
    columns: dict[str, int],
    column: str,
) -> Any:
    index = columns.get(column)
    if index is None or index >= len(values):
        return None
    return values[index]


def _has_values(values: tuple[Any, ...]) -> bool:
    return any(_text(value) is not None for value in values)


def _company_id_from_file_name(file_name: str) -> str | None:
    match = COMPANY_ID_PATTERN.search(file_name)
    return match.group(1) if match else None


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value.is_integer():
            value = int(value)
    text = str(value).strip()
    if not text or text.casefold() in NON_VALUES:
        return None
    return text


def _number(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive_number(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _format_number(value: float) -> str:
    text = f"{float(value):,.2f}".rstrip("0").rstrip(".")
    return text.replace(",", " ").replace(".", ",")
