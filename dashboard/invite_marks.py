"""Локальные отметки «обработано» для раздела «Кого позвать».

DEPRECATED: правила «кого позвать» (пауза 21 день, «Не беспокоить», перезвон)
читают единое хранилище `dashboard/contact_store.py` (таблица `contact_events`
в `contact_log.sqlite3`). Этот JSON остаётся журналом интерфейса; файл не
переименовывается и не удаляется до отдельного подтверждения.

Отметка ничего не отправляет и не меняет записи YCLIENTS: это только локальный
JSON-файл. Ключ отметки — «филиал + мастер + начало окна + клиент + категория»,
поэтому отметка не переезжает в другой филиал и в другую категорию, а повторный
расчёт подбора её не теряет.

Формат файла — второй (`schema_version` 2). Отметки старого формата (ключ без
филиала) при чтении переносятся в раздел `legacy_marks`: филиал для них не
угадывается, к очередям они не применяются. Перед переносом формата рядом
создаётся резервная копия файла; повторный запуск миграции ничего не меняет.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from dashboard.window_label import window_label

SEPARATOR = "|"
SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSION = 1


class InviteMarksError(Exception):
    """Не удалось прочитать или сохранить локальные отметки."""


def default_invite_marks_path() -> Path:
    root = Path(__file__).resolve().parents[1]
    return root / "dashboard" / ".data" / "invite_marks.json"


@dataclass(frozen=True)
class InviteKey:
    """Разобранный ключ приглашения; пустой `company_id` — старый формат."""

    company_id: str
    staff_id: str
    window_start: str
    client_key: str
    category: str

    @property
    def is_legacy(self) -> bool:
        return not self.company_id

    @property
    def window_text(self) -> str:
        try:
            start = datetime.fromisoformat(self.window_start)
        except ValueError:
            return self.window_start or "—"
        return window_label(start)


def parse_key(key: str) -> InviteKey | None:
    """Разобрать ключ приглашения; ключ старого формата тоже разбирается."""
    parts = str(key).split(SEPARATOR)
    if len(parts) == 5:
        company_id, staff_id, window_start, client_key, category = parts
        if not company_id.strip():
            return None
        return InviteKey(company_id, staff_id, window_start, client_key, category)
    if len(parts) == 4:
        staff_id, window_start, client_key, category = parts
        return InviteKey("", staff_id, window_start, client_key, category)
    return None


def mark_key(
    staff_id: str,
    window_start: str,
    client_key: str,
    category: str,
    *,
    company_id: str,
) -> str:
    """Ключ отметки: филиал, мастер, начало окна (ISO), клиент и категория."""
    company = str(company_id).strip()
    if not company:
        raise InviteMarksError("Не указан филиал локальной отметки.")
    return SEPARATOR.join(
        (
            company,
            str(staff_id).strip(),
            str(window_start).strip(),
            str(client_key).strip(),
            str(category).strip(),
        )
    )


def _default_state() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "marks": {}, "legacy_marks": {}}


def backup_path_for(path: Path, *, now: datetime | None = None) -> Path:
    """Путь резервной копии рядом с файлом: имя с меткой времени."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return path.with_name(f"{path.stem}.backup-{stamp}{path.suffix}")


def ensure_backup(path: Path, *, now: datetime | None = None) -> Path | None:
    """Скопировать файл перед изменением формата. Нет файла — копии нет.

    Копия создаётся один раз: если рядом уже лежит копия этого файла, новая не
    плодится, поэтому повторный запуск миграции ничего не добавляет.
    """
    if not path.exists():
        return None
    if any(path.parent.glob(f"{path.stem}.backup-*{path.suffix}")):
        return None
    target = backup_path_for(path, now=now)
    shutil.copy2(path, target)
    return target


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _default_state()
    try:
        with path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise InviteMarksError(
            f"Не удалось прочитать локальные отметки {path}: {exc}"
        ) from exc
    if not isinstance(state, dict):
        raise InviteMarksError(f"Локальные отметки {path} повреждены.")
    return state


def _split_state(
    state: dict[str, Any],
) -> tuple[dict[str, str], dict[str, str], bool]:
    """????????? ??????? ?? ??????? ? legacy. ???? ? ????? ?? ?????? ????."""
    raw_marks = state.get("marks")
    raw_legacy = state.get("legacy_marks")
    stored_marks = raw_marks if isinstance(raw_marks, dict) else {}
    legacy: dict[str, str] = {
        str(key): str(value)
        for key, value in (raw_legacy if isinstance(raw_legacy, dict) else {}).items()
        if isinstance(key, str)
    }
    marks: dict[str, str] = {}
    changed = state.get("schema_version") != SCHEMA_VERSION
    for key, value in stored_marks.items():
        if not isinstance(key, str):
            continue
        parsed = parse_key(key)
        if parsed is None or parsed.is_legacy:
            # ?????? ?????? ??????? ?? ???????????: ??? ?????? ? legacy
            # ? ?? ??????????? ? ???????? ?? ?????? ???????.
            legacy.setdefault(key, str(value))
            changed = True
            continue
        marks[key] = str(value)
    return marks, legacy, changed


def _load_state(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """????????? ???????; ???? ??????? ??????? ???? ??? ???????????."""
    marks, legacy, changed = _split_state(_read_state(path))
    if changed and path.exists():
        ensure_backup(path)
        save_marks(path, marks, legacy=legacy)
    return marks, legacy


def load_marks(path: Path) -> dict[str, str]:
    """????????? ???????: ???? ? ????? ??????? (ISO). ????? ???? ? ??????.

    ??????? ??????? ??????? (??? ???????) ???? ?? ????????: ??? ????? ????????
    ? `legacy_marks` ? ? ???????? ?? ???????????.
    """
    marks, _legacy = _load_state(path)
    return marks


def load_legacy_marks(path: Path) -> dict[str, str]:
    """??????? ??????? ??????? ??? ???????, ??????? ?????? ?????????."""
    _marks, legacy = _load_state(path)
    return legacy


def marks_for_company(marks: dict[str, str], company_id: str) -> dict[str, str]:
    """Только отметки указанного филиала: ключи других филиалов не видны."""
    company = str(company_id).strip()
    if not company:
        return {}
    selected: dict[str, str] = {}
    for key, value in marks.items():
        parsed = parse_key(key)
        if parsed is not None and parsed.company_id == company:
            selected[key] = value
    return selected


def mark_text(value: str) -> str:
    """Время отметки для экрана: «дд.мм.гггг чч:мм» или исходная строка."""
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value) or "—"
    return f"{stamp:%d.%m.%Y %H:%M}"


def save_marks(
    path: Path,
    marks: dict[str, str],
    *,
    legacy: dict[str, str] | None = None,
) -> None:
    """???????? ????????? ???????. ?????? legacy ??????????? ??? ???."""
    if legacy is None:
        _raw_marks, stored_legacy, _changed = _split_state(_read_state(path))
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
                    "marks": marks,
                    "legacy_marks": legacy,
                },
                temporary_file,
                ensure_ascii=False,
                indent=2,
            )
            temporary_path = Path(temporary_file.name)
        os.replace(temporary_path, path)
    except OSError as exc:
        raise InviteMarksError(
            f"?? ??????? ????????? ????????? ??????? {path}: {exc}"
        ) from exc
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink(missing_ok=True)


def mark_processed(
    path: Path,
    keys: Iterable[str],
    *,
    now: datetime | None = None,
) -> dict[str, str]:
    """???????? ???? ????? + ??????? ??? ????????????. ?????? ?? ??????????."""
    marks, legacy = _load_state(path)
    stamp = (now or datetime.now()).isoformat(timespec="seconds")
    for key in keys:
        if str(key).strip():
            # ????????? ??????? ????????? ?????, ? ?? ??????? ?????? ???????.
            marks[str(key)] = stamp
    save_marks(path, marks, legacy=legacy)
    return marks


def unmark_processed(path: Path, keys: Iterable[str]) -> dict[str, str]:
    """????? ??????? (????????? ???????? ??????????)."""
    marks, legacy = _load_state(path)
    for key in keys:
        marks.pop(str(key), None)
        legacy.pop(str(key), None)
    save_marks(path, marks, legacy=legacy)
    return marks
