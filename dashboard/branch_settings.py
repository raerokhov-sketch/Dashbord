"""Постоянные настройки филиала: часы салона и шаг начала записи.

Хранилище — существующая локальная база SQLite в постоянном каталоге проекта
(`dashboard/.data/service_rules.sqlite3`), отдельная таблица `branch_settings`.
Отдельный сервер и новые зависимости не нужны.

Часы салона задают только границы отображения ленты. Они не подменяют смены
мастеров: записи и смены за этими границами не изменяются, а расхождение
показывается предупреждением.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

from dashboard.service_timings import normalize_identifier


DEFAULT_DAY_START_MINUTES = 10 * 60
DEFAULT_DAY_END_MINUTES = 22 * 60
DEFAULT_SLOT_STEP_MINUTES = 15
SLOT_STEP_OPTIONS = (5, 10, 15, 30)

MINUTES_PER_DAY = 24 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS branch_settings (
    company_id TEXT PRIMARY KEY,
    day_start_minutes INTEGER NOT NULL,
    day_end_minutes INTEGER NOT NULL,
    slot_step_minutes INTEGER NOT NULL,
    updated_at TEXT NOT NULL
)
"""


class BranchSettingsError(Exception):
    """Настройки филиала недоступны или содержат некорректные значения."""


@dataclass(frozen=True)
class BranchSettings:
    company_id: str
    day_start_minutes: int = DEFAULT_DAY_START_MINUTES
    day_end_minutes: int = DEFAULT_DAY_END_MINUTES
    slot_step_minutes: int = DEFAULT_SLOT_STEP_MINUTES
    updated_at: str | None = None

    @property
    def day_start(self) -> str:
        return format_time_of_day(self.day_start_minutes)

    @property
    def day_end(self) -> str:
        return format_time_of_day(self.day_end_minutes)

    @property
    def window_minutes(self) -> int:
        return self.day_end_minutes - self.day_start_minutes


@dataclass(frozen=True)
class OutOfRangeFinding:
    """Запись или смена, выходящая за часы салона."""

    kind: str
    label: str
    start_minutes: int
    end_minutes: int

    @property
    def interval(self) -> str:
        return (
            f"{format_time_of_day(self.start_minutes)}–"
            f"{format_time_of_day(self.end_minutes)}"
        )


def default_branch_settings_path() -> Path:
    """Путь к существующей постоянной базе настроек проекта."""
    root = Path(__file__).resolve().parents[1]
    return root / "dashboard" / ".data" / "service_rules.sqlite3"


def format_time_of_day(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_time_of_day(value: object) -> int | None:
    """Разобрать ``ЧЧ:ММ`` (или ``ЧЧ:ММ:СС``) в минуты от начала суток."""
    text = str(value).strip() if value is not None else ""
    parts = text.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2]) if len(parts) == 3 else 0
    except (TypeError, ValueError):
        return None
    if not 0 <= hours <= 24 or not 0 <= minutes <= 59 or not 0 <= seconds <= 59:
        return None
    total = hours * 60 + minutes
    return total if 0 <= total <= MINUTES_PER_DAY else None


def validate_settings(
    *,
    day_start_minutes: int,
    day_end_minutes: int,
    slot_step_minutes: int,
) -> None:
    """Проверить диапазон. Ночной график через полночь не поддерживается."""
    if not isinstance(day_start_minutes, int) or not isinstance(day_end_minutes, int):
        raise BranchSettingsError("Границы рабочего дня должны быть целыми минутами.")
    for value, title in (
        (day_start_minutes, "начала"),
        (day_end_minutes, "окончания"),
    ):
        if not 0 <= value <= MINUTES_PER_DAY:
            raise BranchSettingsError(
                f"Время {title} рабочего дня вне допустимого диапазона суток."
            )
    if day_start_minutes >= day_end_minutes:
        raise BranchSettingsError(
            "Начало рабочего дня должно быть раньше окончания. "
            "Ночной график через полночь в этой версии не поддерживается."
        )
    if slot_step_minutes not in SLOT_STEP_OPTIONS:
        options = ", ".join(str(option) for option in SLOT_STEP_OPTIONS)
        raise BranchSettingsError(
            f"Недопустимый шаг начала записи: {slot_step_minutes}. "
            f"Допустимые значения: {options}."
        )


def build_settings(
    company_id: str | int,
    *,
    day_start: object = None,
    day_end: object = None,
    slot_step_minutes: object = DEFAULT_SLOT_STEP_MINUTES,
) -> BranchSettings:
    """Собрать и проверить настройки из пользовательского ввода."""
    normalized_company_id = normalize_identifier(company_id)
    if normalized_company_id is None:
        raise BranchSettingsError("Не задан корректный ID филиала.")

    start_minutes = (
        DEFAULT_DAY_START_MINUTES
        if day_start is None
        else parse_time_of_day(day_start)
    )
    end_minutes = (
        DEFAULT_DAY_END_MINUTES if day_end is None else parse_time_of_day(day_end)
    )
    if start_minutes is None:
        raise BranchSettingsError(f"Некорректное время начала дня: {day_start!r}.")
    if end_minutes is None:
        raise BranchSettingsError(f"Некорректное время окончания дня: {day_end!r}.")

    try:
        step = int(slot_step_minutes)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise BranchSettingsError(
            f"Некорректный шаг начала записи: {slot_step_minutes!r}."
        ) from exc

    validate_settings(
        day_start_minutes=start_minutes,
        day_end_minutes=end_minutes,
        slot_step_minutes=step,
    )
    return BranchSettings(
        company_id=normalized_company_id,
        day_start_minutes=start_minutes,
        day_end_minutes=end_minutes,
        slot_step_minutes=step,
    )


def find_out_of_range(
    settings: BranchSettings,
    *,
    shifts: Iterable[tuple[str, int, int]] = (),
    appointments: Iterable[tuple[str, int, int]] = (),
) -> tuple[OutOfRangeFinding, ...]:
    """Найти смены и записи за пределами часов салона.

    Возвращаются только расхождения для предупреждения: сами интервалы не
    обрезаются и не изменяются.
    """
    findings: list[OutOfRangeFinding] = []
    for kind, source in (("shift", shifts), ("appointment", appointments)):
        for label, start, end in source:
            if start < settings.day_start_minutes or end > settings.day_end_minutes:
                findings.append(
                    OutOfRangeFinding(
                        kind=kind,
                        label=label,
                        start_minutes=start,
                        end_minutes=end,
                    )
                )
    findings.sort(
        key=lambda item: (item.kind, item.start_minutes, item.label.casefold())
    )
    return tuple(findings)


def describe_out_of_range(
    settings: BranchSettings,
    findings: Sequence[OutOfRangeFinding],
    *,
    limit: int = 3,
) -> str | None:
    """Короткое предупреждение о расхождении со сменным графиком."""
    if not findings:
        return None
    shift_count = sum(1 for item in findings if item.kind == "shift")
    appointment_count = sum(1 for item in findings if item.kind == "appointment")
    parts = []
    if shift_count:
        parts.append(f"смен {shift_count}")
    if appointment_count:
        parts.append(f"записей {appointment_count}")
    examples = ", ".join(
        f"{item.label} {item.interval}" for item in findings[:limit]
    )
    more = "" if len(findings) <= limit else f" и ещё {len(findings) - limit}"
    return (
        f"Вне часов салона {settings.day_start}–{settings.day_end}: "
        f"{' и '.join(parts)} ({examples}{more}). "
        "Данные не изменены, показана только граница отображения."
    )


class BranchSettingsStore:
    """Хранилище настроек: одна строка на филиал."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else default_branch_settings_path()

    @property
    def path(self) -> Path:
        return self._path

    def initialize(self) -> None:
        with self._session():
            pass

    def load(self, company_id: str | int) -> BranchSettings:
        """Настройки филиала; при отсутствии строки — значения по умолчанию."""
        normalized_company_id = normalize_identifier(company_id)
        if normalized_company_id is None:
            raise BranchSettingsError("Не задан корректный ID филиала.")
        with self._session() as connection:
            row = connection.execute(
                "SELECT company_id, day_start_minutes, day_end_minutes,"
                " slot_step_minutes, updated_at FROM branch_settings"
                " WHERE company_id = ?",
                (normalized_company_id,),
            ).fetchone()
        if row is None:
            return BranchSettings(company_id=normalized_company_id)

        settings = BranchSettings(
            company_id=str(row["company_id"]),
            day_start_minutes=int(row["day_start_minutes"]),
            day_end_minutes=int(row["day_end_minutes"]),
            slot_step_minutes=int(row["slot_step_minutes"]),
            updated_at=str(row["updated_at"] or "") or None,
        )
        try:
            validate_settings(
                day_start_minutes=settings.day_start_minutes,
                day_end_minutes=settings.day_end_minutes,
                slot_step_minutes=settings.slot_step_minutes,
            )
        except BranchSettingsError as exc:
            raise BranchSettingsError(
                f"Сохранённые настройки филиала {settings.company_id} "
                f"некорректны: {exc}"
            ) from exc
        return settings

    def save(self, settings: BranchSettings) -> BranchSettings:
        normalized_company_id = normalize_identifier(settings.company_id)
        if normalized_company_id is None:
            raise BranchSettingsError("Не задан корректный ID филиала.")
        validate_settings(
            day_start_minutes=settings.day_start_minutes,
            day_end_minutes=settings.day_end_minutes,
            slot_step_minutes=settings.slot_step_minutes,
        )
        updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._session() as connection:
            connection.execute(
                "INSERT INTO branch_settings (company_id, day_start_minutes,"
                " day_end_minutes, slot_step_minutes, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(company_id) DO UPDATE SET"
                " day_start_minutes = excluded.day_start_minutes,"
                " day_end_minutes = excluded.day_end_minutes,"
                " slot_step_minutes = excluded.slot_step_minutes,"
                " updated_at = excluded.updated_at",
                (
                    normalized_company_id,
                    settings.day_start_minutes,
                    settings.day_end_minutes,
                    settings.slot_step_minutes,
                    updated_at,
                ),
            )
        return BranchSettings(
            company_id=normalized_company_id,
            day_start_minutes=settings.day_start_minutes,
            day_end_minutes=settings.day_end_minutes,
            slot_step_minutes=settings.slot_step_minutes,
            updated_at=updated_at,
        )

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self._path, timeout=10)
        except (OSError, sqlite3.Error) as exc:
            raise BranchSettingsError(
                f"Не удалось открыть хранилище настроек {self._path}: {exc}"
            ) from exc
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(SCHEMA)
            yield connection
        except sqlite3.Error as exc:
            connection.rollback()
            raise BranchSettingsError(
                f"Ошибка хранилища настроек {self._path}: {exc}"
            ) from exc
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
        finally:
            connection.close()


def load_branch_settings(
    company_id: str | int,
    path: Path | str | None = None,
) -> BranchSettings:
    return BranchSettingsStore(path).load(company_id)


def save_branch_settings(
    settings: BranchSettings,
    path: Path | str | None = None,
) -> BranchSettings:
    return BranchSettingsStore(path).save(settings)
