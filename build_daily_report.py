"""Сборка ежедневных рабочих отчётов в XLSX и Google Таблицы (только чтение YCLIENTS).

Запуск из корня проекта:

    .\\.venv\\Scripts\\python.exe build_daily_report.py --company 78021
    .\\.venv\\Scripts\\python.exe build_daily_report.py --company 78021,99817,183947,578943
    .\\.venv\\Scripts\\python.exe build_daily_report.py --date 2026-11-18 --admin adm-01
    .\\.venv\\Scripts\\python.exe build_daily_report.py --company 578943 --format both

Флаг --format: xlsx (по умолчанию, поведение прежнее), sheets (только Google
Таблицы) или both (сначала XLSX, затем Google Таблицы). Ошибка Google не
отменяет созданный XLSX и не меняет коды 1/2/3; ошибка записи в Google
Таблицы даёт код 4 (и при both: файл создан, но запуск не успешен).

Один филиал — один XLSX: файлы не объединяются. По умолчанию имя
«Отчёт_<филиал>_<ГГГГММДД>.xlsx» в корне проекта; для нескольких филиалов
каталог задаётся флагом --output-dir, а --output оставлен для одного файла.

Скрипт использует существующие загрузчики дашборда: трёхдневный отчёт
(`dashboard/yclients_data.py`), график смен (`dashboard/shifts_check.py`) и
существующий подбор клиентов (`dashboard/who_to_invite_ui.py`). Второй
реализации нет. Порядок этапов: «Обновляю историю» → «Загружаю расписание» →
«Подбираю клиентов» → «Формирую файлы» → «Готово». Полная повторная загрузка
истории здесь не запускается: профили читаются из уже сохранённой локальной
базы, но файл не формируется, если история устарела (за период не загружена
полностью или обновлялась раньше даты работы) — обновите её в разделе
«История клиентов». Пауза 21 день после отметки «Обработано», результата
звонка, статуса «Кого позвать» и ответов администратора из уже сохранённых
отчётов (например, «WhatsApp» в файле за вчера) применяется до формирования
очереди, поэтому в файл такие клиенты не попадают. YCLIENTS только читается,
ничего не отправляется и не переносится.

Ошибка одного филиала не останавливает остальные: в конце печатается сводка
«какие отчёты созданы» и «по каким филиалам была ошибка».
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard.admin_registry import (  # noqa: E402
    AdminRegistry,
    AdminRegistryError,
    Administrator,
    load_admin_registry,
)
from dashboard.branch_config import load_branch_config  # noqa: E402
from dashboard.branch_settings import (  # noqa: E402
    BranchSettings,
    BranchSettingsError,
    BranchSettingsStore,
)
from dashboard.client_history import selected_period  # noqa: E402
from dashboard.contact_log import ContactLogStore  # noqa: E402
from dashboard.daily_report import (  # noqa: E402
    DailyReport,
    DailyReportError,
    build_daily_report,
)
from dashboard.daily_report_sheets import (  # noqa: E402
    CALL_SHEET,
    SUMMARY_SHEET,
    DailyReportSheetsError,
    build_sheets_client,
    import_report_from_sheets,
    load_sheet_settings,
    read_call_sheet_marks,
    rewrite_call_sheet,
    rewrite_summary_sheet,
    write_report_to_sheets,
)
from dashboard.daily_report_xlsx import write_daily_report_xlsx  # noqa: E402
from dashboard.daily_invite import (  # noqa: E402
    DailyInviteConfigError,
    pause_days_from_env,
)
from dashboard.discount_policy import load_rules  # noqa: E402
from dashboard.invite_queue import (  # noqa: E402
    DEFAULT_CONVERSION_PERCENT,
    InviteQueueError,
    InviteQueueRequest,
    branch_timezone,
    build_invite_queue,
    drop_answered_callbacks,
    horizon_days,
    horizon_text,
    load_exclusions,
    workspace_now,
)
from dashboard.invite_marks import default_invite_marks_path  # noqa: E402
from dashboard.load_check import build_load_check  # noqa: E402
from dashboard.move_check import build_move_check  # noqa: E402
from dashboard.record_explanations import (  # noqa: E402
    RecordExplanationError,
    RecordExplanationStore,
)
from dashboard.records_quality import build_records_quality  # noqa: E402
from dashboard.recommendation_settings_ui import (  # noqa: E402
    load_recommendation_rules,
)
from dashboard.service_timings import normalize_identifier  # noqa: E402
from dashboard.shifts_check import (  # noqa: E402
    ShiftsCheck,
    ShiftsCheckError,
    load_shifts_check,
)
from dashboard.visit_history import (  # noqa: E402
    STATUS_COMPLETE,
    VisitHistoryStore,
    sync_all_visit_history,
)
from dashboard.who_to_invite_ui import (  # noqa: E402
    HISTORY_DAYS,
    build_who_to_invite_view,
)
from dashboard.yclients_data import (  # noqa: E402
    configured_company_ids,
    create_history_records_fetcher,
    load_three_day_report,
)

DEFAULT_COMPANY = "78021"

# Этапы подготовки файлов. Подписи те же, что в браузере
# (`dashboard/who_to_invite_ui.py`): этапы выполняются строго по порядку, при
# ошибке печатается филиал и причина, следующий этап не запускается.
STAGE_HISTORY = "Обновляю историю"
STAGE_SCHEDULE = "Загружаю расписание"
STAGE_PICK = "Подбираю клиентов"
STAGE_FILES = "Формирую файлы"
STAGE_DONE = "Готово"

# Коды возврата: согласованы с задачей и описаны в --help.
EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_USAGE = 2
EXIT_FAILED = 3
EXIT_SHEETS = 4
REPORT_FORMATS = ("xlsx", "sheets", "both")


def _print_summary(
    daily: DailyReport,
    output: Path | None,
    *,
    sheets_written: bool = False,
    sheets_error: str | None = None,
    dry_run: bool = False,
) -> None:
    if dry_run:
        print("Файл отчёта: пробный запуск, файл не создан.")
    elif output is None:
        print("Файл отчёта: не создавался (формат sheets).")
    else:
        print(f"Файл отчёта: {output}")
    print(f"Выпуск: {daily.header.release_id} · задача {daily.header.task_id}")
    print(
        f"Администратор: {daily.header.admin_title} "
        f"(id {daily.header.administrator.id})"
    )
    for day in daily.revenue.days:
        print(
            f"  {day.label} {day.day:%d.%m.%Y}: актуальных записей {day.active}, "
            f"сумма услуг {day.amount:.0f} ₽, прогноз {day.forecast}"
        )
    print(f"Мастеров в диаграмме: {len(daily.gantt)}")
    print(f"Проблемных записей: {len(daily.problems)}")
    print(f"Окон и сценариев: {len(daily.windows)}")
    print(f"Строк «кого позвать»: {len(daily.calls)}")
    if dry_run:
        print("Google Таблицы: пробный запуск, ничего не записано.")
    elif sheets_written:
        print("Google Таблицы: листы «Сводка» и «Кого позвать» записаны.")
    if sheets_error:
        print(f"Google Таблицы: ошибка — {sheets_error}")


class BranchReportError(Exception):
    """Отчёт по одному филиалу не собран: текст готов для сводки."""


class BranchSheetsError(BranchReportError):
    """Отчёт собран, но листы Google Таблиц не записаны (формат sheets)."""


@dataclass(frozen=True)
class ReportOutputs:
    """Результат записи отчёта в выбранные форматы для одного филиала."""

    xlsx_path: Path | None = None
    sheets_written: bool = False
    sheets_error: str | None = None


@dataclass(frozen=True)
class BranchResult:
    """Успешно созданный отчёт одного филиала."""

    company_id: str
    output: Path | None
    daily: DailyReport | None
    sheets_written: bool = False
    sheets_error: str | None = None
    dry_run: bool = False
    daily_cycle: bool = False


EXAMPLES = """примеры:
  build_daily_report.py --company 78021
  build_daily_report.py --company 78021,99817,183947,578943
  build_daily_report.py --company 78021,99817 --date 2026-11-30 --output-dir reports
  build_daily_report.py --company 78021 --admin adm-01 --output report.xlsx
  build_daily_report.py --company 578943 --format both
  build_daily_report.py --company 78021 --daily-cycle --format sheets
  build_daily_report.py --company 78021 --daily-cycle --format sheets --dry-run

форматы (--format):
  xlsx   — только файл XLSX (по умолчанию);
  sheets — только Google Таблицы (листы «Сводка» и «Кого позвать»);
  both   — сначала XLSX, затем Google Таблицы; ошибка Google не отменяет файл.

суточный цикл (--daily-cycle, --format sheets или both):
  1. отметки листа «Кого позвать» читаются и пишутся в SQLite;
  2. история клиентов загружается существующим sync_all_visit_history;
  3. текущий подбор и отчёт собираются существующей моделью DailyReport;
  4. только после успеха 1–3 лист «Кого позвать» очищается с A2 (шапка
     в строке 1 цела) и заполняется новыми строками, затем лист «Сводка»
     перезаписывается целиком с A1 оперативным снимком.
  Ошибка шагов 1–3 оставляет оба листа без изменений. Ошибка записи
  «Сводки» не откатывает «Кого позвать» (код 4 и сообщение, что записано).
  --dry-run выполняет шаги 1–3 и печатает планы обоих листов, ничего не
  записывая.

перевод листа в плоский формат (--reset-sheet, только с --daily-cycle):
  build_daily_report.py --company 78021 --daily-cycle --format sheets --reset-sheet
  Лист «Кого позвать» очищается целиком (включая строку 1), шапка столбцов
  пишется в строку 1, строки — с A2. Выполняется только после сохранения
  отметок в SQLite и успешной сборки отчёта; с --dry-run лист не меняется.
  Без флага блочный лист не очищается и запуск останавливается с причиной.

коды возврата:
  0 — отчёты созданы по всем филиалам;
  1 — часть филиалов с ошибкой, остальные отчёты созданы;
  2 — ошибка аргументов (нет валидных филиалов, недопустимые флаги);
  3 — не создан ни один отчёт;
  4 — ошибка записи в Google Таблицы: формат sheets или both (при both
      XLSX создан, но запуск не успешен).
"""


def parse_company_ids(
    value: str | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Разобрать список филиалов: ID через запятую или точку с запятой.

    Возвращает (валидные ID без дублей, некорректные значения). Порядок
    сохраняется: отчёты создаются в том же порядке, что и в аргументе.
    """
    raw = str(value or "").replace(";", ",").split(",")
    ids: list[str] = []
    invalid: list[str] = []
    for item in raw:
        text = item.strip()
        if not text:
            continue
        if not (text.isascii() and text.isdigit()):
            invalid.append(text)
            continue
        if text not in ids:
            ids.append(text)
    return tuple(ids), tuple(invalid)


def resolve_company_ids(
    value: str | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Филиалы запуска: без значения — прежний филиал по умолчанию."""
    ids, invalid = parse_company_ids(value)
    if not ids and not invalid:
        return (DEFAULT_COMPANY,), ()
    return ids, invalid


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ежедневный рабочий отчёт «Точка красоты» в XLSX (только чтение).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EXAMPLES,
    )
    parser.add_argument(
        "--company",
        default=DEFAULT_COMPANY,
        help=(
            "один или несколько филиалов через запятую: "
            "78021,99817,183947, 578943 (по умолчанию 78021). "
            "На каждый филиал создаётся отдельный XLSX."
        ),
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Дата работы в формате ГГГГ-ММ-ДД (по умолчанию сегодня).",
    )
    parser.add_argument(
        "--admin",
        default=None,
        help=(
            "id администратора из реестра. При нескольких филиалах id "
            "проверяется в реестре каждого филиала. Если не указан, берётся "
            "default из config/users/<филиал>.yaml или единственный активный."
        ),
    )
    parser.add_argument(
        "--admin-registry",
        default=None,
        help=(
            "Путь к реестру администраторов. Только вместе с одним филиалом; "
            "по умолчанию config/users/<филиал>.yaml."
        ),
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Путь к XLSX для одного филиала. Для нескольких филиалов "
            "используйте --output-dir."
        ),
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help=(
            "Каталог для файлов «Отчёт_<филиал>_<ГГГГММДД>.xlsx». "
            "По умолчанию корень проекта; создаётся при отсутствии."
        ),
    )
    parser.add_argument(
        "--format",
        choices=REPORT_FORMATS,
        default="xlsx",
        help=(
            "куда записывать отчёт: xlsx — только файл (по умолчанию), "
            "sheets — только Google Таблицы, both — сначала XLSX, затем "
            "Google Таблицы. Ошибка Google не отменяет XLSX; код 4 — только "
            "если ошибка Google единственная (формат sheets)."
        ),
    )
    parser.add_argument(
        "--allow-no-shifts",
        action="store_true",
        help=(
            "Собрать файл, даже если график смен недоступен. Загрузка тогда "
            "состоит из «нет данных», а не из «свободно»."
        ),
    )
    parser.add_argument(
        "--daily-cycle",
        action="store_true",
        help=(
            "суточный цикл Google Таблицы: отметки листа «Кого позвать» → "
            "SQLite → история клиентов → отчёт → обновление шапки листа "
            "(строки 1–9) и запись клиентов с 10-й строки. Ошибка до записи "
            "листа оставляет его без изменений. "
            "Требует --format sheets или both."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "с --daily-cycle: выполнить шаги 1–4 и показать, сколько строк "
            "будет очищено и записано; в лист ничего не пишется."
        ),
    )
    parser.add_argument(
        "--reset-sheet",
        action="store_true",
        help=(
            "с --daily-cycle и --format sheets/both: одноразовый сброс формата "
            "и раскладки листа «Кого позвать», если его шапка не совпадает с "
            "текущей — очистить весь лист, записать шапку в строки 1–9 "
            "(названия столбцов в строке 9) и клиентов с 10-й строки. Только "
            "после успешного сохранения отметок в SQLite; с --dry-run лист не "
            "меняется."
        ),
    )
    return parser.parse_args(argv)


def resolve_work_date(value: str | None) -> date:
    if not value:
        return date.today()
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(
            f"Некорректная дата {value!r}: ожидается ГГГГ-ММ-ДД."
        ) from exc


def load_company_title(company_id: str | int, fallback: str = "") -> str:
    """Название салона из уже сохранённой локальной истории.

    Название берётся из `visit_history_records`/`visit_history_coverage`,
    сеть не используется. Если сохранённого названия нет, возвращается
    `fallback`: «филиал <id>» — лучше, чем пустое поле.
    """
    normalized = normalize_identifier(company_id)
    if normalized is None:
        return fallback
    store = VisitHistoryStore()
    try:
        titles = store.company_titles()
    except Exception:  # noqa: BLE001 - история может быть недоступна
        return fallback
    return titles.get(normalized) or fallback


def _resolve_company_title(company_id: str) -> str:
    """Название салона для шапки: из данных, иначе «филиал <id>»."""
    fallback = f"филиал {company_id}"
    title = load_company_title(company_id, fallback=fallback)
    return title or fallback


def _load_service_rules() -> dict:
    try:
        return load_recommendation_rules()
    except Exception:  # noqa: BLE001 - правила переносов могут быть не готовы
        return {}


def _resolve_administrator(
    registry: AdminRegistry, admin_id: str | None
) -> Administrator:
    if admin_id:
        return registry.require(admin_id)
    return registry.require_default()


def _warn(company_id: str, text: str) -> None:
    """Предупреждение филиала: префикс не даёт перепутать вывод 4 отчётов."""
    print(f"[{company_id}] {text}", file=sys.stderr)


def _load_shifts(
    company_id: str,
    work_date: date,
    *,
    allow_missing: bool,
) -> ShiftsCheck | None:
    try:
        return load_shifts_check(company_id, start_day=work_date)
    except ShiftsCheckError as exc:
        if not allow_missing:
            raise BranchReportError(
                f"график смен недоступен: {exc}. Повторите позже или добавьте "
                "--allow-no-shifts, чтобы собрать файл с «нет данных»."
            ) from exc
        _warn(company_id, f"график смен недоступен: {exc}")
        return None


def _stage(company_id: str, text: str) -> None:
    """Этап подготовки файла: филиал в каждой строке, чтобы не путать вывод."""
    print(f"[{company_id}] {text}")


def _parse_timestamp(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def history_periods(today: date) -> tuple[tuple[date, date], ...]:
    """Периоды истории, полнота которых подтверждает свежесть данных.

    Оставлено для обратной совместимости: проверка свежести идёт по последней
    записи `visit_history_coverage` филиала (`latest_coverage`), а не по
    точному совпадению периода запуска.
    """
    periods: list[tuple[date, date]] = [
        (today - timedelta(days=HISTORY_DAYS), today)
    ]
    try:
        periods.append(selected_period(today))
    except ValueError:
        pass
    return tuple(dict.fromkeys(periods))


def ensure_fresh_history(
    store: VisitHistoryStore,
    company_id: str,
    work_date: date,
) -> None:
    """Проверить, что история клиентов обновлена перед выгрузкой.

    Смотрится последняя загрузка филиала (`visit_history_coverage`): период
    может быть шире текущего запуска, но запись должна быть полной, покрывать
    окно подбора (540 дней до даты работы) и обновляться не раньше даты работы.
    Иначе филиал останавливается на этапе «Обновляю историю» с причиной.
    """
    try:
        row = store.latest_coverage(company_id)
    except Exception as exc:  # noqa: BLE001 - история может быть недоступна
        raise BranchReportError(
            f"{STAGE_HISTORY}: локальная история клиентов недоступна ({exc}). "
            "Обновите её в разделе «История клиентов» — файл не формируется."
        ) from exc
    if row is None:
        raise BranchReportError(
            f"{STAGE_HISTORY}: история клиентов ещё не загружалась. Обновите "
            "её в разделе «История клиентов» — файл не формируется."
        )
    status = str(row["status"] or "")
    if status != STATUS_COMPLETE:
        raise BranchReportError(
            f"{STAGE_HISTORY}: история клиентов не загружена полностью "
            f"(статус: {status or 'нет данных'}). Обновите её в разделе "
            "«История клиентов» — файл не формируется."
        )
    try:
        covered_from = date.fromisoformat(str(row["start_date"]))
        covered_to = date.fromisoformat(str(row["end_date"]))
    except ValueError as exc:
        raise BranchReportError(
            f"{STAGE_HISTORY}: период загруженной истории не распознан "
            f"({row['start_date']}–{row['end_date']}). Обновите историю — "
            "файл не формируется."
        ) from exc
    pool_start = work_date - timedelta(days=HISTORY_DAYS)
    if covered_from > pool_start or covered_to < work_date:
        raise BranchReportError(
            f"{STAGE_HISTORY}: загруженная история "
            f"{covered_from:%d.%m.%Y}–{covered_to:%d.%m.%Y} не покрывает окно "
            f"подбора {pool_start:%d.%m.%Y}–{work_date:%d.%m.%Y}. Обновите "
            "историю — файл не формируется."
        )
    updated = _parse_timestamp(str(row["updated_at"] or ""))
    if updated is None or updated.date() < work_date:
        when = f"{updated:%d.%m.%Y %H:%M}" if updated is not None else "неизвестно"
        raise BranchReportError(
            f"{STAGE_HISTORY}: история клиентов устарела (последнее обновление: "
            f"{when}, дата работы: {work_date:%d.%m.%Y}). Обновите историю в "
            "разделе «История клиентов» — файл не формируется."
        )


def _report_directories(output: Path) -> tuple[Path, ...]:
    """Каталоги, где могут лежать прошлые отчёты филиала.

    Отчёт пишется либо в `--output`/`--output-dir`, либо в корень проекта;
    старые прогоны могли сохранить файлы в `reports`. Одинаковые пути не
    дублируются. Те же каталоги использует экран.
    """
    found: list[Path] = [Path(output).expanduser().parent, ROOT, ROOT / "reports"]
    unique: list[Path] = []
    for directory in found:
        resolved = Path(directory).resolve()
        if resolved not in unique:
            unique.append(resolved)
    return tuple(unique)


def ensure_history_loaded(
    store: VisitHistoryStore,
    company_id: str,
    work_date: date,
    *,
    fetcher: Callable[[str, date, date], list[dict[str, Any]]] | None = None,
) -> Any:
    """Шаг 3 суточного цикла: загрузить историю визитов филиала из YCLIENTS.

    Используется существующий `sync_all_visit_history` (YCLIENTS только
    читается). Период — те же 540 дней до даты работы, которые проверяет
    `ensure_fresh_history`. Ошибка филиала возвращается как `BranchReportError`
    с причиной: после него лист не очищается.
    """
    if fetcher is None:
        try:
            fetcher = create_history_records_fetcher()
        except Exception as exc:  # noqa: BLE001 - токены и настройки YCLIENTS
            raise BranchReportError(
                f"{STAGE_HISTORY}: YCLIENTS недоступен: {exc}"
            ) from exc
    try:
        outcome = sync_all_visit_history(
            store.path,
            [{"company_id": company_id}],
            work_date - timedelta(days=HISTORY_DAYS),
            work_date,
            fetcher,
        )
    except Exception as exc:  # noqa: BLE001 - сеть и локальная база
        raise BranchReportError(
            f"{STAGE_HISTORY}: не удалось загрузить историю: {exc}"
        ) from exc
    branch = next(
        (item for item in outcome.branches if item.company_id == company_id),
        None,
    )
    if branch is None:
        raise BranchReportError(
            f"{STAGE_HISTORY}: филиал {company_id} не обработан загрузкой."
        )
    if not branch.complete:
        reason = branch.error or f"статус: {branch.status or 'нет данных'}"
        raise BranchReportError(
            f"{STAGE_HISTORY}: история клиентов не загружена ({reason}). "
            "Google Таблица не изменена."
        )
    print(
        f"[{company_id}] история клиентов: записей из YCLIENTS "
        f"{branch.fetched_count}, сохранено {branch.stored_count}."
    )
    return branch


def _paused_pairs(
    company_id: str,
    now: datetime,
    *,
    report_dirs: Iterable[Path],
    store: Any | None = None,
) -> tuple[Exclusions, int]:
    """Правила контактов из единого хранилища (`dashboard/invite_queue.py`).

    Возвращает правила и длину паузы в днях: число берётся из
    `WHO_TO_INVITE_PAUSE_DAYS`, поэтому в сводке печатается фактическое.
    `report_dirs` сохранён в сигнатуре: файл и экран считают правила одинаково.
    ``store`` — история визитов: записавшийся клиент не остаётся в перезвонах.
    """
    _ = report_dirs
    try:
        days = pause_days_from_env()
        # В файле — полная пауза 21 день: правило «карточка живёт до конца дня»
        # действует только на экране, где администратор дополняет карточку.
        rules = load_exclusions(
            company_id, now, pause_days=days, allow_today_ui=False
        )
    except (InviteQueueError, DailyInviteConfigError) as exc:
        raise BranchReportError(
            f"{STAGE_PICK}: {exc}; файл не формируется."
        ) from exc
    return (
        drop_answered_callbacks(
            rules, store, company_id=company_id, today=now.date()
        ),
        days,
    )




def write_report_outputs(
    daily: DailyReport,
    output: Path,
    *,
    report_format: str = "xlsx",
    administrators: Sequence[Any] | None = None,
    sheets_settings: Mapping[str, Any] | None = None,
    sheets_writer: Callable[[DailyReport], Any] | None = None,
    dry_run: bool = False,
) -> ReportOutputs:
    """Записать отчёт в выбранные форматы: xlsx, sheets или both.

    Порядок при both строго такой: сначала XLSX, затем Google Таблицы. Ошибка
    XLSX — это ошибка филиала (`BranchReportError`), как и раньше. Ошибка
    Google при both не отменяет файл и возвращается в `sheets_error`; при
    формате sheets она становится `BranchSheetsError` (код возврата 4).

    `dry_run` — ничего не записывать: XLSX не создаётся, `sheets_writer`
    вызывается только для плана (он сам обязан не писать при `dry_run`), а
    `sheets_written` остаётся False. Без `sheets_writer` в dry-run старый
    экспорт Google Таблиц не вызывается вовсе.
    """
    if report_format not in REPORT_FORMATS:
        raise ValueError(f"Неизвестный формат отчёта: {report_format!r}")
    xlsx_path: Path | None = None
    if report_format in ("xlsx", "both") and not dry_run:
        try:
            written = write_daily_report_xlsx(
                daily, output, administrators=administrators
            )
        except Exception as exc:  # noqa: BLE001 - ошибка записи файла
            raise BranchReportError(
                f"{STAGE_FILES}: не удалось записать файл {output}: {exc}"
            ) from exc
        xlsx_path = Path(written)

    sheets_written = False
    sheets_error: str | None = None
    if report_format in ("sheets", "both"):
        if sheets_writer is not None:
            try:
                sheets_writer(daily)
                sheets_written = not dry_run
            except Exception as exc:  # noqa: BLE001 - ошибка Google не отменяет XLSX
                sheets_error = str(exc) or type(exc).__name__
                if report_format == "sheets":
                    raise BranchSheetsError(
                        f"{STAGE_FILES}: не удалось записать Google Таблицы: "
                        f"{sheets_error}"
                    ) from exc
        elif not dry_run:
            try:
                write_report_to_sheets(daily, settings=sheets_settings)
                sheets_written = True
            except Exception as exc:  # noqa: BLE001 - ошибка Google не отменяет XLSX
                sheets_error = str(exc) or type(exc).__name__
                if report_format == "sheets":
                    raise BranchSheetsError(
                        f"{STAGE_FILES}: не удалось записать Google Таблицы: "
                        f"{sheets_error}"
                    ) from exc
    return ReportOutputs(
        xlsx_path=xlsx_path,
        sheets_written=sheets_written,
        sheets_error=sheets_error,
    )


def _output_path(
    company_id: str,
    work_date: date,
    *,
    output: str | None,
    output_dir: Path,
    single: bool,
) -> Path:
    """Путь файла: --output только для одного филиала, иначе имя в каталоге."""
    if single and output:
        return Path(output).expanduser()
    return output_dir / f"Отчёт_{company_id}_{work_date:%Y%m%d}.xlsx"


def build_report_for_company(
    company_id: str,
    work_date: date,
    *,
    now: datetime,
    admin_id: str | None,
    admin_registry_path: str | None,
    output: Path,
    allow_no_shifts: bool,
    store: VisitHistoryStore,
    rules: Any,
    service_rules: dict,
    report_format: str = "xlsx",
    sheets_settings: Mapping[str, Any] | None = None,
    sheets_writer: Callable[[DailyReport], Any] | None = None,
    daily_cycle: bool = False,
    dry_run: bool = False,
    reset_sheet: bool = False,
    marks_store: Any | None = None,
    sheets_client: Any | None = None,
    history_fetcher: Callable[[str, date, date], list[dict[str, Any]]] | None = None,
) -> BranchResult:
    """Собрать отчёт по одному филиалу и записать в выбранные форматы.

    Даты и подбор — как на экране: `work_date` и `now` приходят из часов
    филиала, очередь собирает `dashboard/invite_queue.build_invite_queue` в
    режиме дня, пауза берётся из того же источника. Порядок этапов:
    «Обновляю историю» → «Загружаю расписание» → «Подбираю клиентов» →
    «Формирую файлы» → «Готово»; при ошибке следующий этап не запускается.
    `report_format` — xlsx (по умолчанию), sheets или both. YCLIENTS только
    читается: записи не меняются, сообщения не отправляются.

    `daily_cycle` — суточный цикл: отметки листа «Кого позвать» пишутся в
    SQLite до обращения к YCLIENTS, история загружается, отчёт собирается, и
    только после этого у листа «Кого позвать» обновляется шапка (строки 1–9) и
    заполняются клиенты с 10-й строки, а лист «Сводка» перезаписывается целиком
    с A1 (снимок запуска) и получает диаграмму загрузки мастеров. Любая ошибка
    до записи оставляет оба листа без изменений. `dry_run` выполняет те же
    шаги, но листы не меняет. `reset_sheet` дополнительно сбрасывает формат и
    раскладку листа «Кого позвать», если его шапка не совпадает с текущей:
    весь лист очищается, шапка пишется в строки 1–9, клиенты — с 10-й.
    """
    try:
        registry = load_admin_registry(
            admin_registry_path, company_id=company_id
        )
    except AdminRegistryError as exc:
        raise BranchReportError(
            f"реестр администраторов недоступен: {exc}"
        ) from exc
    try:
        administrator = _resolve_administrator(registry, admin_id)
    except AdminRegistryError as exc:
        source = registry.source or f"config/users/{company_id}.yaml"
        raise BranchReportError(
            f"администратор не выбран: {exc} (реестр: {source})"
        ) from exc

    cycle_client: Any | None = None
    cycle_marks_store: Any | None = None
    cycle_sheet_calls = CALL_SHEET
    cycle_sheet_summary = SUMMARY_SHEET
    synced = None
    if daily_cycle:
        try:
            cycle_settings = (
                dict(sheets_settings)
                if sheets_settings is not None
                else load_sheet_settings(company_id=company_id)
            )
        except Exception as exc:  # noqa: BLE001 - настройки Google
            raise BranchReportError(
                f"{STAGE_FILES}: настройки Google Таблиц недоступны: {exc}"
            ) from exc
        cycle_sheet_calls = str(cycle_settings.get("sheet_calls") or CALL_SHEET)
        cycle_sheet_summary = str(
            cycle_settings.get("sheet_summary") or SUMMARY_SHEET
        )
        if cycle_sheet_calls == cycle_sheet_summary:
            raise BranchReportError(
                f"{STAGE_FILES}: листы «Сводка» и «Кого позвать» должны иметь "
                "разные названия."
            )
        try:
            cycle_client = (
                sheets_client
                if sheets_client is not None
                else build_sheets_client(cycle_settings)
            )
        except Exception as exc:  # noqa: BLE001 - конфигурация клиента
            raise BranchReportError(
                f"{STAGE_FILES}: клиент Google Таблиц не создан: {exc}"
            ) from exc
        cycle_marks_store = (
            marks_store if marks_store is not None else ContactLogStore()
        )
        try:
            synced = read_call_sheet_marks(
                cycle_client,
                sheet_calls=cycle_sheet_calls,
                company_id=company_id,
                work_date=work_date,
                contact_store=cycle_marks_store,
                log=lambda text: print(text),
            )
        except DailyReportSheetsError as exc:
            raise BranchReportError(
                f"отметки листа не сохранены: {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - Google API
            raise BranchReportError(
                f"{STAGE_FILES}: лист «Кого позвать» не прочитан: {exc}. "
                "Google Таблица не изменена."
            ) from exc
        # Отметки с администратором и датой из шапки «Сводки» — тем же
        # импортом, что XLSX. Читается ДО перезаписи листов: rewrite_call_sheet
        # и rewrite_summary_sheet идут позже, иначе шапка прошлого выпуска
        # потерялась бы вместе с датой и администратором.
        cycle_marks_path = getattr(cycle_marks_store, "path", None)
        cycle_status_path = (
            Path(cycle_marks_path).parent
            / f"admin_task_status_{company_id}.json"
            if cycle_marks_path is not None
            else None
        )
        try:
            import_report_from_sheets(
                cycle_client,
                company_id=company_id,
                sheet_summary=cycle_sheet_summary,
                sheet_calls=cycle_sheet_calls,
                status_path=cycle_status_path,
                contact_log_path=cycle_marks_path,
                now=now,
                dry_run=dry_run,
                log=lambda text: print(text),
            )
        except DailyReportSheetsError as exc:
            raise BranchReportError(
                f"отметки с администратором и датой не загружены: {exc}. "
                "Google Таблица не изменена."
            ) from exc

    _stage(company_id, STAGE_HISTORY)
    if daily_cycle:
        ensure_history_loaded(
            store, company_id, work_date, fetcher=history_fetcher
        )
    ensure_fresh_history(store, company_id, work_date)

    _stage(company_id, STAGE_SCHEDULE)
    try:
        report = load_three_day_report(work_date, company_id)
    except Exception as exc:  # noqa: BLE001 - ошибка сетевого источника
        raise BranchReportError(
            f"{STAGE_SCHEDULE}: не удалось загрузить данные YCLIENTS: {exc}"
        ) from exc
    if not report:
        raise BranchReportError(
            f"{STAGE_SCHEDULE}: YCLIENTS не вернул данных на дату."
        )

    shifts = _load_shifts(
        company_id, work_date, allow_missing=allow_no_shifts
    )
    timezone_name = getattr(shifts, "timezone_name", None) or "Europe/Moscow"
    branch_tz = ZoneInfo(timezone_name)

    appointments = [
        appointment
        for item in report
        for appointment in item.get("appointments") or ()
    ]
    today_report = next(
        (item for item in report if item["date"] == work_date), report[0]
    )
    staff = list(today_report.get("staff") or ())
    timing_catalog = today_report.get("timing_catalog")

    load_check = None
    if shifts is not None:
        load_check = build_load_check(
            company_id=company_id,
            shifts=shifts,
            appointments=appointments,
        )

    try:
        branch_settings = BranchSettingsStore().load(company_id)
    except BranchSettingsError as exc:
        _warn(
            company_id,
            f"настройки филиала: {exc} (значения по умолчанию).",
        )
        branch_settings = BranchSettings(company_id=company_id)

    quality = build_records_quality(
        company_id=company_id,
        days=[item["date"] for item in report],
        appointments=appointments,
        staff=staff,
        timing_catalog=timing_catalog,
    )

    _stage(company_id, STAGE_PICK)
    # Пауза и очередь — из единого расчёта: те же функция и параметры, что и на
    # экране. Режим — day, горизонт — сегодня, завтра, послезавтра.
    paused, pause_days = _paused_pairs(
        company_id,
        now,
        report_dirs=_report_directories(Path(output)),
        store=store,
    )
    if paused.excluded_keys:
        print(
            f"[{company_id}] правила контактов: {len(paused.excluded_keys)} "
            f"клиентов исключены (пауза {pause_days} дн., «Не беспокоить», "
            f"отказ, будущий перезвон); перезвонить сегодня — "
            f"{len(paused.callbacks_due)}."
        )
    request = InviteQueueRequest(
        store=store,
        company_id=company_id,
        branch_tz=branch_tz,
        work_date=work_date,
        now=now,
        load_check=load_check,
        timing_catalog=timing_catalog,
        conversion_percent=DEFAULT_CONVERSION_PERCENT,
    )
    try:
        result = build_invite_queue(
            request,
            builder=build_who_to_invite_view,
            exclusions=paused,
        )
    except InviteQueueError as exc:
        raise BranchReportError(
            f"{STAGE_PICK}: {exc}; файл не формируется."
        ) from exc

    move_checks = []
    if shifts is not None:
        move_checks.append(
            build_move_check(
                company_id=company_id,
                day=work_date,
                shifts=shifts,
                appointments=appointments,
                service_rules=service_rules,
                services_by_staff=today_report.get("services_by_staff") or {},
                settings=branch_settings,
                now=now,
            )
        )

    try:
        explanations = RecordExplanationStore().load_for(company_id)
    except RecordExplanationError as exc:
        _warn(company_id, f"объяснения недоступны: {exc}")
        explanations = {}

    try:
        daily = build_daily_report(
            company_id=company_id,
            company_title=_resolve_company_title(company_id),
            work_date=work_date,
            administrator=administrator,
            report=report,
            shifts=shifts,
            load_check=load_check,
            quality=quality,
            result=result,
            store=store,
            rules=rules,
            move_checks=move_checks,
            branch_settings=branch_settings,
            branch=load_branch_config(company_id),
            explanations=explanations,
            now=now,
            task_id=f"daily-report-{company_id}-{work_date:%Y%m%d}",
            days=horizon_days(work_date),
        )
    except DailyReportError as exc:
        raise BranchReportError(f"отчёт не собран: {exc}") from exc

    _stage(company_id, STAGE_FILES)
    # При суточном цикле старый write_daily_report_sheets (блоки выпуска) не
    # вызывается: «Кого позвать» пишет rewrite_call_sheet (шапка в строках
    # 1–9, клиенты с 10-й), «Сводка» — rewrite_summary_sheet с A1 (снимок на
    # момент запуска) с диаграммой загрузки мастеров.
    writer = sheets_writer
    if daily_cycle:
        def writer(daily_report: DailyReport) -> Any:
            plan_call = rewrite_call_sheet(
                daily_report,
                client=cycle_client,
                sheet_calls=cycle_sheet_calls,
                contact_store=cycle_marks_store,
                synced=synced,
                dry_run=dry_run,
                reset_sheet=reset_sheet,
                log=lambda text: print(text),
            )
            try:
                plan_summary = rewrite_summary_sheet(
                    daily_report,
                    client=cycle_client,
                    sheet_summary=cycle_sheet_summary,
                    dry_run=dry_run,
                    log=lambda text: print(text),
                )
            except Exception as exc:  # noqa: BLE001 - второй лист не откатывает первый
                raise DailyReportSheetsError(
                    f"лист «{cycle_sheet_calls}» записан, лист "
                    f"«{cycle_sheet_summary}» не записан: {exc}"
                ) from exc
            return plan_call, plan_summary
    outputs = write_report_outputs(
        daily,
        output,
        report_format=report_format,
        administrators=registry.active,
        sheets_settings=sheets_settings,
        sheets_writer=writer,
        dry_run=dry_run,
    )
    if daily_cycle and outputs.sheets_error:
        # В цикле ошибка Google — это отдельный код 4, даже при --format both:
        # XLSX (если он был) остаётся, а сообщение говорит, что записано.
        raise BranchSheetsError(
            f"{STAGE_FILES}: Google Таблицы записаны не полностью: "
            f"{outputs.sheets_error}"
        )
    if dry_run:
        print(
            f"[{company_id}] Google Таблицы: пробный запуск, ничего не "
            "записано."
        )
    elif outputs.sheets_written:
        print(
            f"[{company_id}] Google Таблицы: листы «Сводка» и «Кого позвать» "
            "записаны."
        )
    if outputs.sheets_error:
        _warn(company_id, f"Google Таблицы: {outputs.sheets_error}")
    _stage(company_id, STAGE_DONE)
    return BranchResult(
        company_id=company_id,
        output=outputs.xlsx_path,
        daily=daily,
        sheets_written=outputs.sheets_written,
        sheets_error=outputs.sheets_error,
        dry_run=dry_run,
        daily_cycle=daily_cycle,
    )


def _print_final_summary(
    company_ids: tuple[str, ...],
    created: list[BranchResult],
    errors: list[tuple[str, str]],
    sheets_errors: Sequence[tuple[str, str]] = (),
    dry_run: bool = False,
) -> None:
    """Итоговая сводка: что создано и где ошибка.

    Ошибки уже напечатаны в stderr по ходу; здесь они повторяются кратко,
    чтобы конец вывода был понятным даже при четырёх филиалах. В пробном
    запуске подчёркивается, что ничего не записано.
    """
    print()
    if dry_run:
        print(
            f"=== Итог: пробный запуск — отчётов собрано {len(created)} "
            f"из {len(company_ids)}, ничего не записано ==="
        )
    else:
        print(
            f"=== Итог: создано {len(created)} из {len(company_ids)} отчётов ==="
        )
    if created:
        print("Собраны:" if dry_run else "Созданы:")
        for result in created:
            if dry_run:
                target = "пробный запуск, ничего не записано"
            elif result.output is not None:
                target = str(result.output)
            else:
                target = "Google Таблицы"
            print(f"  {result.company_id} — {target}")
    if errors:
        print("Ошибки:")
        for company_id, reason in errors:
            print(f"  {company_id} — {reason}")
    elif not sheets_errors:
        print("Ошибок нет.")
    if sheets_errors:
        print("Ошибки Google Таблиц:")
        for company_id, reason in sheets_errors:
            print(f"  {company_id} — {reason}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    company_ids, invalid = resolve_company_ids(args.company)
    if invalid:
        print(
            "Некорректные ID филиалов: "
            + ", ".join(invalid)
            + ". Ожидаются числа через запятую, например 78021,99817.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if not company_ids:
        print("Не указан ни один филиал.", file=sys.stderr)
        return EXIT_USAGE
    multiple = len(company_ids) > 1
    if multiple and args.output:
        print(
            "--output используется только для одного филиала; для нескольких "
            "филиалов используйте --output-dir.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if multiple and args.admin_registry:
        print(
            "--admin-registry используется только для одного филиала.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.dry_run and not args.daily_cycle:
        print(
            "--dry-run используется только вместе с --daily-cycle.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.reset_sheet and not args.daily_cycle:
        print(
            "--reset-sheet используется только вместе с --daily-cycle.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    try:
        requested_date: date | None = (
            resolve_work_date(args.date) if args.date else None
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    if args.daily_cycle and args.format == "xlsx":
        print(
            "--daily-cycle пишет в Google Таблицы: укажите --format sheets "
            "или both.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.reset_sheet and args.format == "xlsx":
        print(
            "--reset-sheet требует записи в Google Таблицы: укажите "
            "--format sheets или both.",
            file=sys.stderr,
        )
        return EXIT_USAGE
    output_dir = (
        Path(args.output_dir).expanduser() if args.output_dir else ROOT
    )
    if output_dir.exists() and not output_dir.is_dir():
        print(
            f"--output-dir указывает на файл: {output_dir}", file=sys.stderr
        )
        return EXIT_USAGE
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"Не удалось создать каталог {output_dir}: {exc}",
            file=sys.stderr,
        )
        return EXIT_USAGE

    store = VisitHistoryStore()
    try:
        rules = load_rules()
    except Exception as exc:  # noqa: BLE001 - правила читаются из файла
        print(f"Правила скидок недоступны: {exc}", file=sys.stderr)
        rules = None
    service_rules = _load_service_rules()
    try:
        configured = configured_company_ids()
    except ValueError as exc:
        print(f"Внимание: {exc}", file=sys.stderr)
        configured = []

    created: list[BranchResult] = []
    errors: list[tuple[str, str]] = []
    sheets_errors: list[tuple[str, str]] = []
    for company_id in company_ids:
        if configured and company_id not in configured:
            _warn(company_id, "филиал не указан в YCLIENTS_COMPANY_IDS.")
        # Дата работы и «сейчас» — по часам филиала, а не машины: экран
        # использует те же значения, поэтому горизонт совпадает.
        try:
            zone = branch_timezone(company_id)
        except Exception as exc:  # noqa: BLE001 - изоляция филиалов
            reason = f"не удалось определить часовой пояс: {exc}"
            errors.append((company_id, reason))
            print(f"Ошибка по филиалу {company_id}: {reason}", file=sys.stderr)
            continue
        work_date, now = workspace_now(requested_date, zone)
        print(f"[{company_id}] горизонт: {horizon_text(work_date)}")
        output = _output_path(
            company_id,
            work_date,
            output=args.output,
            output_dir=output_dir,
            single=not multiple,
        )
        try:
            result = build_report_for_company(
                company_id,
                work_date,
                now=now,
                admin_id=args.admin,
                admin_registry_path=args.admin_registry,
                output=output,
                allow_no_shifts=args.allow_no_shifts,
                store=store,
                rules=rules,
                service_rules=service_rules,
                report_format=args.format,
                daily_cycle=args.daily_cycle,
                dry_run=args.dry_run,
                reset_sheet=args.reset_sheet,
            )
        except BranchSheetsError as exc:
            sheets_errors.append((company_id, str(exc)))
            print(
                f"Ошибка Google Таблиц по филиалу {company_id}: {exc}",
                file=sys.stderr,
            )
            continue
        except BranchReportError as exc:
            errors.append((company_id, str(exc)))
            print(f"Ошибка по филиалу {company_id}: {exc}", file=sys.stderr)
            continue
        except Exception as exc:  # noqa: BLE001 - изоляция филиалов
            reason = f"{type(exc).__name__}: {exc}"
            errors.append((company_id, reason))
            print(
                f"Ошибка по филиалу {company_id} "
                f"({type(exc).__name__}): {exc}",
                file=sys.stderr,
            )
            continue
        created.append(result)
        if result.sheets_error:
            # «both» с ошибкой Google: XLSX создан, но запуск не успешен —
            # ошибка попадает в сводку, а код возврата становится 4.
            sheets_errors.append((company_id, result.sheets_error))
        print(f"=== Филиал {company_id} ===")
        _print_summary(
            result.daily,
            result.output,
            sheets_written=result.sheets_written,
            sheets_error=result.sheets_error,
            dry_run=result.dry_run,
        )

    _print_final_summary(
        company_ids, created, errors, sheets_errors, dry_run=args.dry_run
    )
    if not created:
        if sheets_errors and not errors:
            return EXIT_SHEETS
        return EXIT_FAILED
    if errors:
        return EXIT_PARTIAL
    if sheets_errors:
        return EXIT_SHEETS
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
