"""Постоянные общие правила услуг каталога.

Правило задаётся один раз на `service_id` и действует во всех филиалах и у всех
мастеров. Тайминги по связке «мастер + услуга» здесь не хранятся и не
объединяются: это отдельная read-only таблица каталога.

Хранилище — локальный файл SQLite в постоянном каталоге проекта
(`dashboard/.data`). Отдельный сервер не требуется, сетевых запросов нет.
Повторное чтение выгрузки только добавляет новые услуги с запретом и статусом
«Требует проверки»; сохранённые правила не сбрасываются.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from dashboard.service_timings import normalize_identifier


REVIEWED = "Проверено"
REVIEW_REQUIRED = "Требует проверки"
REVIEW_STATUSES = (REVIEWED, REVIEW_REQUIRED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS service_rules (
    service_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    allow_reschedule_target INTEGER NOT NULL DEFAULT 0
        CHECK (allow_reschedule_target IN (0, 1)),
    allow_gap_offer INTEGER NOT NULL DEFAULT 0
        CHECK (allow_gap_offer IN (0, 1)),
    review_status TEXT NOT NULL DEFAULT 'Требует проверки'
        CHECK (review_status IN ('Проверено', 'Требует проверки')),
    updated_at TEXT NOT NULL
)
"""


class ServiceRulesError(Exception):
    """Хранилище правил услуг недоступно или содержит некорректные данные."""


@dataclass(frozen=True)
class ServiceRule:
    service_id: str
    name: str = ""
    allow_reschedule_target: bool = False
    allow_gap_offer: bool = False
    review_status: str = REVIEW_REQUIRED
    updated_at: str | None = None


def default_service_rules_path() -> Path:
    """Путь к постоянному хранилищу правил в каталоге проекта."""
    root = Path(__file__).resolve().parents[1]
    return root / "dashboard" / ".data" / "service_rules.sqlite3"


class ServiceRulesStore:
    """Хранилище правил: одна строка на `service_id`."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def initialize(self) -> None:
        with self._session():
            pass

    def load_rules(self) -> list[ServiceRule]:
        with self._session() as connection:
            rows = connection.execute(
                "SELECT service_id, name, allow_reschedule_target,"
                " allow_gap_offer, review_status, updated_at"
                " FROM service_rules"
            ).fetchall()
        rules = [_row_to_rule(row) for row in rows]
        return sorted(rules, key=lambda rule: (rule.name.casefold(), rule.service_id))

    def sync_catalog_services(
        self,
        services: Iterable[tuple[str | None, str | None]],
    ) -> int:
        """Добавить отсутствующие услуги каталога, не изменяя существующие правила.

        Возвращает количество добавленных услуг. Названия уже известных услуг
        обновляются из каталога, флаги и статус остаются прежними.
        """
        now = _now()
        added = 0
        with self._session() as connection:
            for raw_service_id, raw_name in services:
                service_id = normalize_identifier(raw_service_id)
                if service_id is None:
                    continue
                name = (raw_name or "").strip()
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO service_rules"
                    " (service_id, name, allow_reschedule_target,"
                    " allow_gap_offer, review_status, updated_at)"
                    " VALUES (?, ?, 0, 0, ?, ?)",
                    (service_id, name, REVIEW_REQUIRED, now),
                )
                added += cursor.rowcount if cursor.rowcount > 0 else 0
                if name:
                    connection.execute(
                        "UPDATE service_rules SET name = ?"
                        " WHERE service_id = ? AND name <> ?",
                        (name, service_id, name),
                    )
        return added

    def save_rules(self, rules: Iterable[ServiceRule]) -> int:
        """Сохранить флаги и статус проверки. Название берётся из каталога."""
        now = _now()
        saved = 0
        with self._session() as connection:
            for rule in rules:
                service_id = normalize_identifier(rule.service_id)
                if service_id is None:
                    raise ServiceRulesError("Правило должно содержать service_id.")
                if rule.review_status not in REVIEW_STATUSES:
                    raise ServiceRulesError(
                        f"Недопустимый статус проверки услуги {service_id}:"
                        f" {rule.review_status}."
                    )
                values = (
                    int(bool(rule.allow_reschedule_target)),
                    int(bool(rule.allow_gap_offer)),
                    rule.review_status,
                    now,
                    service_id,
                )
                cursor = connection.execute(
                    "UPDATE service_rules SET allow_reschedule_target = ?,"
                    " allow_gap_offer = ?, review_status = ?, updated_at = ?"
                    " WHERE service_id = ?",
                    values,
                )
                if cursor.rowcount == 0:
                    connection.execute(
                        "INSERT INTO service_rules (service_id, name,"
                        " allow_reschedule_target, allow_gap_offer,"
                        " review_status, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            service_id,
                            rule.name.strip(),
                            values[0],
                            values[1],
                            values[2],
                            now,
                        ),
                    )
                saved += 1
        return saved

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self._path, timeout=10)
        except (OSError, sqlite3.Error) as exc:
            raise ServiceRulesError(
                f"Не удалось открыть хранилище правил услуг {self._path}: {exc}"
            ) from exc
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(SCHEMA)
            yield connection
        except sqlite3.Error as exc:
            connection.rollback()
            raise ServiceRulesError(
                f"Ошибка хранилища правил услуг {self._path}: {exc}"
            ) from exc
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
        finally:
            connection.close()


def _row_to_rule(row: sqlite3.Row) -> ServiceRule:
    status = row["review_status"]
    return ServiceRule(
        service_id=str(row["service_id"]),
        name=str(row["name"] or ""),
        allow_reschedule_target=bool(row["allow_reschedule_target"]),
        allow_gap_offer=bool(row["allow_gap_offer"]),
        review_status=status if status in REVIEW_STATUSES else REVIEW_REQUIRED,
        updated_at=str(row["updated_at"] or "") or None,
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
