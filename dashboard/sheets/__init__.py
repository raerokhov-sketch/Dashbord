"""Google-транспорт рабочей таблицы филиала (этап 0).

Перенесено из `AI_content` (`src/rag_assistant/sheets/`): клиент с ретраями и
маппингом ошибок, A1-хелперы схемы и ошибки Google Sheets.
"""

from .client import (
    RETRYABLE_STATUSES,
    SHEETS_SCOPE,
    GoogleSheetsClient,
    SheetsClient,
    build_layout_requests,
)
from .errors import (
    PlanDateConflict,
    PlanDateConflictError,
    PlanParseError,
    SheetHeaderError,
    SheetNotFoundError,
    SheetRowNotFoundError,
    SheetsConfigError,
    SheetsConflictError,
    SheetsError,
    SheetsNotFoundError,
    SheetsPermissionError,
    SheetsUnavailableError,
    SheetsVerificationError,
)
from .schema import a1_range, column_index, column_letter, quote_sheet_name

__all__ = [
    "GoogleSheetsClient",
    "PlanDateConflict",
    "PlanDateConflictError",
    "PlanParseError",
    "RETRYABLE_STATUSES",
    "SHEETS_SCOPE",
    "SheetHeaderError",
    "SheetNotFoundError",
    "SheetRowNotFoundError",
    "SheetsClient",
    "SheetsConfigError",
    "SheetsConflictError",
    "SheetsError",
    "SheetsNotFoundError",
    "SheetsPermissionError",
    "SheetsUnavailableError",
    "SheetsVerificationError",
    "a1_range",
    "build_layout_requests",
    "column_index",
    "column_letter",
    "quote_sheet_name",
]
