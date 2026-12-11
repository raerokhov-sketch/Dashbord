"""Сохраняемые объяснения администратора к «Контролю записей».

Хранилище — существующая локальная база SQLite в постоянном каталоге проекта
(`dashboard/.data/service_rules.sqlite3`), отдельная таблица
`record_explanations`. Ключ — филиал + `record_id`.

Объяснение не отменяет исходную причину подсветки и ничего не изменяет в
YCLIENTS: это только локальная пометка. Вместе с текстом хранится снимок
проверяемых полей; если они изменились, объяснение сохраняется, но статус
становится «Требует повторной проверки».

Локальный режим: авторизации нет, поэтому `author_id` и `author_name` остаются
пустыми. Поле `author_id` предусмотрено для будущей авторизации, где автора
должен определять сервер по учётной записи, а права — проверяться по филиалу.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from dashboard.branch_settings import default_branch_settings_path
from dashboard.service_timings import normalize_identifier


EXPLAINED = "Объяснено"
NEEDS_RECHECK = "Требует повторной проверки"

EXPLANATION_STATUSES = (EXPLAINED, NEEDS_RECHECK)

# Явная маркировка режима: без авторизации автор не подтверждён.
LOCAL_MODE_NOTICE = "Локальный режим — автор не подтверждён"

SCHEMA = """
CREATE TABLE IF NOT EXISTS record_explanations (
    company_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    author_id TEXT,
    author_name TEXT,
    snapshot TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (company_id, record_id)
)
"""


class RecordExplanationError(Exception):
    """Объяснение некорректно или хранилище недоступно."""


@dataclass(frozen=True)
class RecordSnapshot:
    """Снимок проверяемых полей записи на момент объяснения."""

    services: tuple[dict[str, Any], ...] = ()
    client_id: str | None = None
    staff_id: str | None = None
    staff_name: str | None = None
    actual_minutes: float | None = None
    normative_minutes: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "services": [dict(item) for item in self.services],
            "client_id": self.client_id,
            "staff_id": self.staff_id,
            "staff_name": self.staff_name,
            "actual_minutes": self.actual_minutes,
            "normative_minutes": self.normative_minutes,
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "RecordSnapshot":
        if not isinstance(payload, dict):
            raise RecordExplanationError("Снимок проверяемых полей повреждён.")
        raw_services = payload.get("services")
        services: list[dict[str, Any]] = []
        if isinstance(raw_services, list):
            for item in raw_services:
                if not isinstance(item, dict):
                    raise RecordExplanationError(
                        "Снимок услуг повреждён в хранилище объяснений."
                    )
                services.append(dict(item))
        return cls(
            services=tuple(services),
            client_id=_optional_text(payload.get("client_id")),
            staff_id=_optional_text(payload.get("staff_id")),
            staff_name=_optional_text(payload.get("staff_name")),
            actual_minutes=_optional_number(payload.get("actual_minutes")),
            normative_minutes=_optional_number(payload.get("normative_minutes")),
        )

    def matches(self, other: "RecordSnapshot") -> bool:
        """Совпадают ли проверяемые поля (порядок услуг не важен)."""
        return self.to_dict() == other.to_dict()


@dataclass(frozen=True)
class RecordExplanation:
    company_id: str
    record_id: str
    text: str
    status: str
    snapshot: RecordSnapshot
    created_at: str
    updated_at: str
    author_id: str | None = None
    author_name: str | None = None

    @property
    def is_explained(self) -> bool:
        return self.status == EXPLAINED

    @property
    def needs_recheck(self) -> bool:
        return self.status == NEEDS_RECHECK

    @property
    def author_confirmed(self) -> bool:
        """Автор подтверждён только если он пришёл от авторизации."""
        return bool(self.author_id)


@dataclass(frozen=True)
class ExplanationState:
    """Результат применения сохранённого объяснения к текущей проверке."""

    explanation: RecordExplanation | None = None
    status: str = ""
    message: str | None = None

    @property
    def is_actual(self) -> bool:
        """Объяснение актуально: сохранено и снимок полей не изменился."""
        return self.explanation is not None and self.status == EXPLAINED


def snapshot_from_row(row: Any) -> RecordSnapshot:
    """Снимок проверяемых полей из строки контроля записей."""
    services = tuple(
        {
            "service_id": position.service_id,
            "name": position.name,
            "amount": position.amount,
        }
        for position in getattr(row, "service_positions", ())
    )
    return RecordSnapshot(
        services=services,
        client_id=getattr(row, "client_id", None),
        staff_id=getattr(row, "staff_id", None),
        staff_name=getattr(row, "staff_name", None),
        actual_minutes=getattr(row, "actual_minutes", None),
        normative_minutes=getattr(row, "normative_minutes", None),
    )


def evaluate_explanation(
    explanation: RecordExplanation | None,
    snapshot: RecordSnapshot,
) -> ExplanationState:
    """Определить актуальность объяснения по текущему снимку.

    Изменившиеся поля не удаляют объяснение: текст сохраняется, но статус
    становится «Требует повторной проверки».
    """
    if explanation is None:
        return ExplanationState(explanation=None, status="")
    if explanation.snapshot.matches(snapshot):
        return ExplanationState(
            explanation=explanation,
            status=explanation.status,
        )
    return ExplanationState(
        explanation=explanation,
        status=NEEDS_RECHECK,
        message=(
            "Проверяемые поля записи изменились: объяснение сохранено, "
            "но требуется повторная проверка."
        ),
    )


class RecordExplanationStore:
    """Хранилище объяснений: одна строка на филиал и `record_id`."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else default_branch_settings_path()

    @property
    def path(self) -> Path:
        return self._path

    def initialize(self) -> None:
        with self._session():
            pass

    def load(self, company_id: str | int, record_id: str | int) -> RecordExplanation | None:
        key = _key(company_id, record_id)
        with self._session() as connection:
            row = connection.execute(
                "SELECT company_id, record_id, text, status, author_id,"
                " author_name, snapshot, created_at, updated_at"
                " FROM record_explanations"
                " WHERE company_id = ? AND record_id = ?",
                key,
            ).fetchone()
        return None if row is None else _row_to_explanation(row)

    def load_for(self, company_id: str | int) -> dict[str, RecordExplanation]:
        """Все объяснения филиала по `record_id`."""
        normalized_company_id = normalize_identifier(company_id)
        if normalized_company_id is None:
            raise RecordExplanationError("Не задан корректный ID филиала.")
        with self._session() as connection:
            rows = connection.execute(
                "SELECT company_id, record_id, text, status, author_id,"
                " author_name, snapshot, created_at, updated_at"
                " FROM record_explanations WHERE company_id = ?",
                (normalized_company_id,),
            ).fetchall()
        return {str(row["record_id"]): _row_to_explanation(row) for row in rows}

    def save(
        self,
        *,
        company_id: str | int,
        record_id: str | int,
        text: str,
        snapshot: RecordSnapshot,
        author_id: str | None = None,
    ) -> RecordExplanation:
        """Сохранить объяснение со статусом «Объяснено».

        Пустой текст отклоняется: «Объяснено» без объяснения недопустимо.
            Автор намеренно не подставляется: в локальном режиме `author_id`
            остаётся пустым до появления серверной авторизации.
        """
        company_key, record_key = _key(company_id, record_id)
        body = " ".join(str(text or "").split())
        if not body:
            raise RecordExplanationError(
                "Пустое объяснение нельзя сохранить как «Объяснено»."
            )
        normalized_author = normalize_identifier(author_id)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload = json.dumps(snapshot.to_dict(), ensure_ascii=False, sort_keys=True)
        with self._session() as connection:
            existing = connection.execute(
                "SELECT created_at FROM record_explanations"
                " WHERE company_id = ? AND record_id = ?",
                (company_key, record_key),
            ).fetchone()
            created_at = str(existing["created_at"]) if existing else now
            connection.execute(
                "INSERT INTO record_explanations (company_id, record_id, text,"
                " status, author_id, author_name, snapshot, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(company_id, record_id) DO UPDATE SET"
                " text = excluded.text,"
                " status = excluded.status,"
                " author_id = excluded.author_id,"
                " author_name = excluded.author_name,"
                " snapshot = excluded.snapshot,"
                " updated_at = excluded.updated_at",
                (
                    company_key,
                    record_key,
                    body,
                    EXPLAINED,
                    normalized_author,
                    None,
                    payload,
                    created_at,
                    now,
                ),
            )
        return RecordExplanation(
            company_id=company_key,
            record_id=record_key,
            text=body,
            status=EXPLAINED,
            snapshot=snapshot,
            created_at=created_at,
            updated_at=now,
            author_id=normalized_author,
            author_name=None,
        )

    def delete(self, company_id: str | int, record_id: str | int) -> bool:
        key = _key(company_id, record_id)
        with self._session() as connection:
            cursor = connection.execute(
                "DELETE FROM record_explanations"
                " WHERE company_id = ? AND record_id = ?",
                key,
            )
            return cursor.rowcount > 0

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self._path, timeout=10)
        except (OSError, sqlite3.Error) as exc:
            raise RecordExplanationError(
                f"Не удалось открыть хранилище объяснений {self._path}: {exc}"
            ) from exc
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(SCHEMA)
            yield connection
        except sqlite3.Error as exc:
            connection.rollback()
            raise RecordExplanationError(
                f"Ошибка хранилища объяснений {self._path}: {exc}"
            ) from exc
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
        finally:
            connection.close()


def _key(company_id: str | int, record_id: str | int) -> tuple[str, str]:
    company_key = normalize_identifier(company_id)
    record_key = normalize_identifier(record_id)
    if company_key is None or record_key is None:
        raise RecordExplanationError(
            "Объяснение должно содержать филиал и ID записи."
        )
    return company_key, record_key


def _row_to_explanation(row: sqlite3.Row) -> RecordExplanation:
    try:
        snapshot = RecordSnapshot.from_dict(json.loads(row["snapshot"]))
    except (ValueError, TypeError) as exc:
        raise RecordExplanationError(
            "Снимок проверяемых полей в хранилище объяснений повреждён."
        ) from exc
    status = str(row["status"] or "")
    return RecordExplanation(
        company_id=str(row["company_id"]),
        record_id=str(row["record_id"]),
        text=str(row["text"] or ""),
        status=status if status in EXPLANATION_STATUSES else NEEDS_RECHECK,
        snapshot=snapshot,
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        author_id=_optional_text(row["author_id"]),
        author_name=_optional_text(row["author_name"]),
    )


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_number(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
