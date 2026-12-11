"""Локальные результаты звонка для раздела «Кого позвать».

DEPRECATED: правила «кого позвать» читают `dashboard/contact_store.py`
(`contact_events`); этот JSON остаётся журналом интерфейса. Удаление и
переименование — только после отдельного подтверждения.

Результат звонка ничего не отправляет и не меняет записи YCLIENTS: это только
локальный JSON-файл (`dashboard/.data/call_results.json`). Ключ записи —
«филиал + мастер + начало окна + клиент + категория», тот же, что у отметок
«обработано», поэтому результат переживает повторный расчёт подбора и не
переезжает в другой филиал.

Формат файла — второй (`schema_version` 2). Записи старого формата (ключ без
филиала) при чтении переносятся в раздел `legacy_results`: филиал для них не
угадывается, к очередям они не применяются. Перед переносом формата рядом
создаётся резервная копия файла; повторный запуск миграции ничего не меняет.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from dashboard.invite_marks import ensure_backup, mark_key, parse_key
from dashboard.window_label import window_label

SCHEMA_VERSION = 2

RESULT_BOOKED = "booked"
RESULT_RESCHEDULED = "rescheduled"
RESULT_REFUSED = "refused"
RESULT_CALLBACK_LATER = "callback_later"

RESULT_TITLES = {
    RESULT_BOOKED: "Записал",
    RESULT_RESCHEDULED: "Перенёс",
    RESULT_REFUSED: "Отказ",
    RESULT_CALLBACK_LATER: "Перезвонить позже",
}

# Порядок кнопок результата в карточке клиента.
RESULT_CHOICES: tuple[tuple[str, str], ...] = (
    (RESULT_BOOKED, RESULT_TITLES[RESULT_BOOKED]),
    (RESULT_RESCHEDULED, RESULT_TITLES[RESULT_RESCHEDULED]),
    (RESULT_REFUSED, RESULT_TITLES[RESULT_REFUSED]),
    (RESULT_CALLBACK_LATER, RESULT_TITLES[RESULT_CALLBACK_LATER]),
)


class CallResultsError(Exception):
    """Не удалось прочитать или сохранить локальные результаты звонка."""


def default_call_results_path() -> Path:
    root = Path(__file__).resolve().parents[1]
    return root / "dashboard" / ".data" / "call_results.json"


def call_results_path_near(marks_path: Path) -> Path:
    """Результаты лежат рядом с локальными отметками «обработано»."""
    return Path(marks_path).parent / "call_results.json"


def call_result_key(
    staff_id: str,
    window_start: str,
    client_key: str,
    category: str,
    *,
    company_id: str,
) -> str:
    """Ключ результата: филиал, мастер, начало окна (ISO), клиент и категория."""
    return mark_key(
        staff_id, window_start, client_key, category, company_id=company_id
    )


@dataclass(frozen=True)
class CallResult:
    """Сохранённый результат звонка по паре «окно + клиент»."""

    key: str
    result: str
    recorded_at: datetime
    client_key: str = ""
    client_name: str = ""
    staff_name: str = ""
    window_start: str = ""
    category: str = ""
    company_id: str = ""
    # Момент, выбранный администратором для «Перезвонить позже» (с часовым
    # поясом). Пустое значение — напоминание без срока.
    reminder_at: datetime | None = None

    @property
    def title(self) -> str:
        return RESULT_TITLES.get(self.result, self.result)

    @property
    def recorded_text(self) -> str:
        return f"{self.recorded_at:%d.%m.%Y %H:%M}"

    @property
    def window_text(self) -> str:
        try:
            start = datetime.fromisoformat(self.window_start)
        except ValueError:
            return self.window_start or "—"
        return window_label(start)

    @property
    def reminder_text(self) -> str:
        if self.reminder_at is None:
            return "—"
        return f"{self.reminder_at:%d.%m.%Y %H:%M}"

    @property
    def is_refused(self) -> bool:
        return self.result == RESULT_REFUSED

    @property
    def is_callback(self) -> bool:
        return self.result == RESULT_CALLBACK_LATER

    def is_overdue(self, now: datetime) -> bool:
        """Срок напоминания прошёл. Просроченное напоминание не удаляется."""
        if self.reminder_at is None:
            return False
        return _comparable(self.reminder_at, now) < _comparable(now, now)


def _comparable(value: datetime, reference: datetime) -> datetime:
    """Привести момент к сравнимости с `reference` (aware/naive)."""
    if reference.tzinfo is None:
        return value.replace(tzinfo=None) if value.tzinfo else value
    return value if value.tzinfo else value.replace(tzinfo=reference.tzinfo)


def _to_dict(item: CallResult) -> dict[str, str]:
    stored = {
        "result": item.result,
        "recorded_at": item.recorded_at.isoformat(timespec="seconds"),
        "client_key": item.client_key,
        "client_name": item.client_name,
        "staff_name": item.staff_name,
        "window_start": item.window_start,
        "category": item.category,
        "company_id": item.company_id,
    }
    if item.reminder_at is not None:
        stored["reminder_at"] = item.reminder_at.isoformat(timespec="seconds")
    return stored


def _from_dict(key: str, raw: Any) -> CallResult | None:
    if not isinstance(raw, dict):
        return None
    result = str(raw.get("result", "")).strip()
    if result not in RESULT_TITLES:
        return None
    try:
        recorded_at = datetime.fromisoformat(str(raw.get("recorded_at", "")))
    except ValueError:
        return None
    reminder_at: datetime | None = None
    raw_reminder = str(raw.get("reminder_at") or "").strip()
    if raw_reminder:
        try:
            reminder_at = datetime.fromisoformat(raw_reminder)
        except ValueError:
            reminder_at = None
    parsed = parse_key(key)
    company_id = str(raw.get("company_id") or "")
    if not company_id and parsed is not None:
        company_id = parsed.company_id
    return CallResult(
        key=key,
        result=result,
        recorded_at=recorded_at,
        client_key=str(raw.get("client_key", "")),
        client_name=str(raw.get("client_name", "")),
        staff_name=str(raw.get("staff_name", "")),
        window_start=str(raw.get("window_start", "")),
        category=str(raw.get("category", "")),
        company_id=company_id,
        reminder_at=reminder_at,
    )


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise CallResultsError(
            f"Не удалось прочитать локальные результаты звонка {path}: {exc}"
        ) from exc
    if not isinstance(state, dict):
        raise CallResultsError(f"Локальные результаты звонка {path} повреждены.")
    return state


def _split_state(
    state: dict[str, Any],
) -> tuple[dict[str, CallResult], dict[str, Any], bool]:
    """Разделить результаты на текущие и legacy. Флаг — нужно ли менять файл."""
    stored = state.get("results")
    stored_results = stored if isinstance(stored, dict) else {}
    raw_legacy = state.get("legacy_results")
    legacy: dict[str, Any] = {
        str(key): value
        for key, value in (raw_legacy if isinstance(raw_legacy, dict) else {}).items()
        if isinstance(key, str)
    }
    results: dict[str, CallResult] = {}
    changed = state.get("schema_version") != SCHEMA_VERSION
    for key, raw in stored_results.items():
        if not isinstance(key, str):
            continue
        parsed = parse_key(key)
        if parsed is None or parsed.is_legacy:
            # Филиал старой записи не угадывается: она уходит в legacy
            # и не применяется к очередям ни одного филиала.
            legacy.setdefault(key, raw)
            changed = True
            continue
        item = _from_dict(key, raw)
        if item is not None:
            if item.company_id != parsed.company_id:
                item = dataclass_replace(item, company_id=parsed.company_id)
                changed = True
            results[key] = item
    return results, legacy, changed


def _load_state(
    path: Path,
) -> tuple[dict[str, CallResult], dict[str, Any]]:
    """Прочитать результаты; файл старого формата один раз мигрируется."""
    state = _read_state(path)
    results, legacy, changed = _split_state(state)
    if changed and path.exists():
        ensure_backup(path)
        save_results(path, results, legacy=legacy)
    return results, legacy


def load_results(path: Path) -> dict[str, CallResult]:
    """Прочитать результаты: ключ → запись. Нет файла — пусто.

    Записи старого формата (без филиала) сюда не попадают: они лежат отдельно
    в `legacy_results` и к очередям не применяются.
    """
    results, _legacy = _load_state(path)
    return results


def load_legacy_results(path: Path) -> dict[str, Any]:
    """Результаты старого формата без филиала, которые нельзя применить."""
    _results, legacy = _load_state(path)
    return legacy


def results_for_company(
    results: dict[str, CallResult],
    company_id: str,
) -> dict[str, CallResult]:
    """Только результаты указанного филиала."""
    company = str(company_id).strip()
    if not company:
        return {}
    return {
        key: item
        for key, item in results.items()
        if _company_of(item, key) == company
    }


def _company_of(item: CallResult, key: str) -> str:
    if item.company_id:
        return item.company_id
    parsed = parse_key(key)
    return parsed.company_id if parsed is not None else ""


def save_results(
    path: Path,
    results: dict[str, CallResult],
    *,
    legacy: dict[str, Any] | None = None,
) -> None:
    """Атомарно сохранить результаты. Раздел legacy сохраняется как был."""
    if legacy is None:
        _raw_results, stored_legacy, _changed = _split_state(_read_state(path))
        legacy = stored_legacy
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            delete=False,
            suffix=".tmp",
        ) as temporary_file:
            json.dump(
                {
                    "schema_version": SCHEMA_VERSION,
                    "results": {
                        key: _to_dict(item) for key, item in results.items()
                    },
                    "legacy_results": legacy,
                },
                temporary_file,
                ensure_ascii=False,
                indent=2,
            )
            temporary_path = Path(temporary_file.name)
        os.replace(temporary_path, path)
    except OSError as exc:
        raise CallResultsError(
            f"Не удалось сохранить локальные результаты звонка {path}: {exc}"
        ) from exc
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink(missing_ok=True)


def record_result(
    path: Path,
    key: str,
    result: str,
    *,
    now: datetime | None = None,
    client_key: str = "",
    client_name: str = "",
    staff_name: str = "",
    window_start: str = "",
    category: str = "",
    company_id: str = "",
    reminder_at: datetime | None = None,
) -> dict[str, CallResult]:
    """Сохранить результат звонка локально. Ничего не отправляет.

    Повторное нажатие по тому же приглашению перезаписывает одну и ту же
    запись: второго результата и дублей не появляется.
    """
    if result not in RESULT_TITLES:
        raise ValueError(f"Неизвестный результат звонка: {result}")
    if not str(key).strip():
        raise ValueError("Пустой ключ результата звонка.")
    parsed = parse_key(str(key))
    if parsed is None or parsed.is_legacy:
        raise CallResultsError(
            "Ключ результата звонка должен содержать филиал: "
            "старый формат не применяется к очередям."
        )
    if company_id and str(company_id).strip() != parsed.company_id:
        raise CallResultsError(
            "Филиал записи не совпадает с филиалом ключа результата звонка."
        )
    if result == RESULT_CALLBACK_LATER and reminder_at is None:
        raise CallResultsError(
            "Для «Перезвонить позже» нужно указать дату и время напоминания."
        )
    results, legacy = _load_state(path)
    results[str(key)] = CallResult(
        key=str(key),
        result=result,
        recorded_at=now or datetime.now(),
        client_key=str(client_key),
        client_name=str(client_name),
        staff_name=str(staff_name),
        window_start=str(window_start),
        category=str(category),
        company_id=parsed.company_id,
        reminder_at=reminder_at if result == RESULT_CALLBACK_LATER else None,
    )
    save_results(path, results, legacy=legacy)
    return results


def clear_result(path: Path, keys: Iterable[str]) -> dict[str, CallResult]:
    """Снять ошибочную отметку. Ничего не отправляет и не меняет YCLIENTS."""
    results, legacy = _load_state(path)
    for key in keys:
        results.pop(str(key), None)
        legacy.pop(str(key), None)
    save_results(path, results, legacy=legacy)
    return results


def result_for(
    results: dict[str, CallResult],
    key: str,
) -> CallResult | None:
    return results.get(key)


def refused_keys(results: Iterable[CallResult]) -> set[str]:
    """Ключи пар «окно + клиент», по которым зафиксирован отказ."""
    return {item.key for item in results if item.is_refused}


def callback_reminders(
    results: Iterable[CallResult],
    *,
    now: datetime | None = None,
) -> list[CallResult]:
    """Напоминания «перезвонить позже»: сначала ближайшие по сроку.

    Напоминание без срока и просроченное напоминание не удаляются: они просто
    идут после тех, чей срок ещё не наступил.
    """
    reminders = [item for item in results if item.is_callback]
    reference = now or datetime.now()
    moment = _comparable(reference, reference)

    def order(item: CallResult) -> tuple[int, datetime, datetime]:
        if item.reminder_at is None:
            return (2, moment, item.recorded_at)
        due = _comparable(item.reminder_at, reference)
        return (0 if due >= moment else 1, due, item.recorded_at)

    return sorted(reminders, key=order)


__all__ = [
    "RESULT_BOOKED",
    "RESULT_CALLBACK_LATER",
    "RESULT_CHOICES",
    "RESULT_REFUSED",
    "RESULT_RESCHEDULED",
    "RESULT_TITLES",
    "CallResult",
    "CallResultsError",
    "callback_reminders",
    "call_result_key",
    "call_results_path_near",
    "clear_result",
    "default_call_results_path",
    "load_legacy_results",
    "load_results",
    "record_result",
    "refused_keys",
    "result_for",
    "results_for_company",
    "save_results",
]
