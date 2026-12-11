"""Локальная база контактов «Кого позвать»: таблица `contact_marks` (этап 1).

База лежит в `dashboard/.data/contact_log.sqlite3` и не попадает в Git:
каталог `.data/` уже исключён. Модуль хранит отметки администраторов по паре
«клиент + филиал + направление» и ничего не отправляет, не читает сеть и не
меняет записи YCLIENTS.

Правила:

* одна строка на `mark_key` (филиал + мастер + окно + клиент + направление):
  повторная загрузка того же ключа обновляет запись, а не создаёт дубль;
* `work_date` — дата отчёта из шапки «Сводка»; это основной фильтр статистики;
* `marked_at` / `updated_at` — когда администратор поставил метку (из
  `admin_task_status` JSON); `marked_at` хранит самую раннюю метку,
  `updated_at` — самую свежую;
* `window_start` — окно, на которое приглашали клиента; хранится, но датой
  статистики не является;
* защита данных: пустые `admin_name`, `comment`, `next_action`, `callback_date`
  никогда не затирают уже сохранённые непустые значения;
* `result` — заготовка будущего поля «Результат», пока пустое.

Таблиц визитов и записей YCLIENTS здесь нет: это отдельная база контактов.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterator, Mapping

from dashboard.service_timings import normalize_identifier

DEFAULT_DB_NAME = "contact_log.sqlite3"

TABLE = "contact_marks"
ADMIN_RESOLUTIONS_TABLE = "admin_resolutions"

# Колонки, любая из которых означает «администратор реально работал с
# клиентом». Строка отчёта без них — просто предложение к звонку, а не контакт,
# поэтому паузу она не закрывает.
MARK_COLUMNS: tuple[str, ...] = (
    "contact_status",
    "delivery_status",
    "comment",
    "next_action",
    "callback_date",
)

# Все текстовые колонки таблицы в порядке схемы.
TEXT_COLUMNS: tuple[str, ...] = (
    "mark_key",
    "company_id",
    "work_date",
    "release_id",
    "task_id",
    "report_file",
    "imported_at",
    "admin_id",
    "admin_name",
    "client_key",
    "client_name",
    "phone",
    "staff_id",
    "staff_name",
    "category",
    "service_name",
    "window_start",
    "window_text",
    "contact_status",
    "delivery_status",
    "comment",
    "next_action",
    "result",
    "marked_at",
    "updated_at",
)

# Поля, которые обязаны быть непустыми при первой вставке.
REQUIRED_COLUMNS: tuple[str, ...] = (
    "mark_key",
    "company_id",
    "work_date",
    "client_key",
    "imported_at",
)

# Порядок колонок вставки — как в схеме.
_COLUMN_ORDER: tuple[str, ...] = (
    "mark_key",
    "company_id",
    "work_date",
    "release_id",
    "task_id",
    "report_file",
    "imported_at",
    "admin_id",
    "admin_name",
    "client_key",
    "client_name",
    "phone",
    "staff_id",
    "staff_name",
    "category",
    "service_name",
    "window_start",
    "window_text",
    "contact_status",
    "delivery_status",
    "do_not_disturb",
    "comment",
    "next_action",
    "callback_date",
    "result",
    "marked_at",
    "updated_at",
)

# Защита данных: пустое новое значение не затирает сохранённое непустое.
PROTECTED_COLUMNS: tuple[str, ...] = (
    "admin_name",
    "comment",
    "next_action",
    "callback_date",
)

# Дата статистики не подменяется окном: `window_start` только хранится.
DATE_COLUMN = "work_date"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    mark_key TEXT PRIMARY KEY,

    -- Филиал и отчёт
    company_id TEXT NOT NULL,
    work_date TEXT NOT NULL,
    release_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    report_file TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,

    -- Администратор
    admin_id TEXT NOT NULL DEFAULT '',
    admin_name TEXT NOT NULL DEFAULT '',

    -- Клиент
    client_key TEXT NOT NULL,
    client_name TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',

    -- Кого и на что звали
    staff_id TEXT NOT NULL DEFAULT '',
    staff_name TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    service_name TEXT NOT NULL DEFAULT '',
    window_start TEXT NOT NULL DEFAULT '',
    window_text TEXT NOT NULL DEFAULT '',

    -- Контакт
    contact_status TEXT NOT NULL DEFAULT '',
    delivery_status TEXT NOT NULL DEFAULT '',
    do_not_disturb INTEGER NOT NULL DEFAULT 0,
    comment TEXT NOT NULL DEFAULT '',
    next_action TEXT NOT NULL DEFAULT '',
    callback_date TEXT,
    result TEXT NOT NULL DEFAULT '',

    -- Когда поставили метку
    marked_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_contact_marks_company_work_date
ON {TABLE} (company_id, work_date);

CREATE INDEX IF NOT EXISTS idx_contact_marks_admin_work_date
ON {TABLE} (admin_name, work_date);

CREATE INDEX IF NOT EXISTS idx_contact_marks_client
ON {TABLE} (client_key, work_date);

CREATE INDEX IF NOT EXISTS idx_contact_marks_marked_at
ON {TABLE} (marked_at);

CREATE TABLE IF NOT EXISTS admin_resolutions (
    company_id  TEXT NOT NULL,
    work_date   TEXT NOT NULL,
    release_id  TEXT NOT NULL DEFAULT '',
    task_id     TEXT NOT NULL DEFAULT '',
    admin_id    TEXT NOT NULL DEFAULT '',
    admin_name  TEXT NOT NULL DEFAULT '',
    resolved_by TEXT NOT NULL DEFAULT '',
    resolved_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (company_id, work_date, release_id, task_id)
);

CREATE INDEX IF NOT EXISTS idx_admin_resolutions_admin
ON admin_resolutions (admin_id, work_date);
"""

INDEXES: tuple[str, ...] = (
    "idx_contact_marks_company_work_date",
    "idx_contact_marks_admin_work_date",
    "idx_contact_marks_client",
    "idx_contact_marks_marked_at",
)


class ContactLogError(Exception):
    """База контактов недоступна или запись содержит некорректные данные."""


def default_contact_log_path() -> Path:
    """Путь базы по умолчанию: `dashboard/.data/contact_log.sqlite3`."""
    root = Path(__file__).resolve().parents[1]
    return root / "dashboard" / ".data" / DEFAULT_DB_NAME


def _text_value(value: Any) -> str:
    return "" if value is None else str(value).strip()


def has_mark(row: Mapping[str, Any]) -> bool:
    """Есть ли в записи метка администратора: контакт с клиентом состоялся.

    Одна функция для паузы 21 день и для выгрузки «Клиенты с меткой», чтобы
    «обработан» означал одно и то же в браузере, файле и отчёте.
    """
    if any(_text_value(row.get(name)) for name in MARK_COLUMNS):
        return True
    return bool(row.get("do_not_disturb"))


def _normalize_day(value: Any, *, field: str) -> str:
    """Дата в ISO `ГГГГ-ММ-ДД` из `date`, `datetime` или строки."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _text_value(value)
    if not text:
        raise ContactLogError(f"Не задано поле «{field}».")
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError as exc:
        raise ContactLogError(
            f"Поле «{field}» должно быть датой ГГГГ-ММ-ДД, получено «{value}»."
        ) from exc


def _normalize_company(company_id: Any) -> str:
    company = normalize_identifier(company_id)
    if company is None or not company.isdigit():
        raise ContactLogError(f"Некорректный ID филиала: «{company_id}».")
    return company


class ContactLogStore:
    """Локальная база отметок контактов (SQLite, таблица `contact_marks`)."""

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else default_contact_log_path()

    @property
    def path(self) -> Path:
        return self._path

    def initialize(self) -> None:
        """Создать каталог, таблицу и индексы; повторный вызов безопасен."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ContactLogError(
                f"Не удалось создать каталог базы контактов "
                f"{self._path.parent}: {exc}"
            ) from exc
        try:
            with self._session() as connection:
                connection.executescript(_SCHEMA)
                connection.commit()
        except sqlite3.Error as exc:
            raise ContactLogError(
                f"Не удалось создать таблицу контактов {self._path}: {exc}"
            ) from exc

    def _connect(self) -> sqlite3.Connection:
        try:
            connection = sqlite3.connect(self._path, timeout=30)
        except sqlite3.Error as exc:
            raise ContactLogError(
                f"Не удалось открыть базу контактов {self._path}: {exc}"
            ) from exc
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """Соединение, которое закрывается после операции (важно на Windows)."""
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    # --- запись ----------------------------------------------------------

    def upsert_mark(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Вставить или обновить отметку по `mark_key` (идемпотентно).

        Пустые `admin_name`, `comment`, `next_action`, `callback_date` не
        затирают сохранённые значения: повторная загрузка отчёта не теряет
        данные администратора. `marked_at` хранит самую раннюю метку,
        `updated_at` — самую свежую.
        """
        if not isinstance(record, Mapping):
            raise ContactLogError("Отметка контакта должна быть словарём.")
        values = self._prepare_record(record)
        self.initialize()
        try:
            with self._session() as connection:
                connection.execute(self._upsert_sql(), values)
                connection.commit()
        except sqlite3.Error as exc:
            raise ContactLogError(
                f"Не удалось сохранить отметку {values['mark_key']}: {exc}"
            ) from exc
        stored = self._get_by_key(values["mark_key"])
        if stored is None:  # pragma: no cover - защита от гонки записи
            raise ContactLogError(
                f"Отметка {values['mark_key']} не найдена после сохранения."
            )
        return stored

    def _prepare_record(self, record: Mapping[str, Any]) -> dict[str, Any]:
        values: dict[str, Any] = {
            column: _text_value(record.get(column)) for column in TEXT_COLUMNS
        }
        values["company_id"] = _normalize_company(record.get("company_id"))
        values["work_date"] = _normalize_day(
            record.get("work_date"), field="work_date"
        )
        imported_at = values["imported_at"] or datetime.now().isoformat(
            timespec="seconds"
        )
        values["imported_at"] = imported_at
        values["do_not_disturb"] = 1 if bool(record.get("do_not_disturb")) else 0
        values["callback_date"] = (
            _text_value(record.get("callback_date")) or None
        )
        marked_at = values["marked_at"] or values["updated_at"]
        values["marked_at"] = marked_at or imported_at
        values["updated_at"] = values["updated_at"] or values["marked_at"]
        for column in REQUIRED_COLUMNS:
            if column in ("company_id", "work_date"):
                continue
            if not values[column]:
                raise ContactLogError(f"Не задано поле «{column}».")
        return values

    @staticmethod
    def _upsert_sql() -> str:
        columns = ", ".join(_COLUMN_ORDER)
        placeholders = ", ".join(f":{column}" for column in _COLUMN_ORDER)
        protected = ", ".join(
            f"{column} = CASE WHEN excluded.{column} <> ''"
            f" THEN excluded.{column} ELSE {TABLE}.{column} END"
            for column in PROTECTED_COLUMNS
            if column != "callback_date"
        )
        return f"""
        INSERT INTO {TABLE} ({columns})
        VALUES ({placeholders})
        ON CONFLICT(mark_key) DO UPDATE SET
            company_id = excluded.company_id,
            work_date = excluded.work_date,
            release_id = excluded.release_id,
            task_id = excluded.task_id,
            report_file = excluded.report_file,
            imported_at = excluded.imported_at,
            admin_id = excluded.admin_id,
            client_key = excluded.client_key,
            client_name = excluded.client_name,
            phone = excluded.phone,
            staff_id = excluded.staff_id,
            staff_name = excluded.staff_name,
            category = excluded.category,
            service_name = excluded.service_name,
            window_start = excluded.window_start,
            window_text = excluded.window_text,
            contact_status = excluded.contact_status,
            delivery_status = excluded.delivery_status,
            do_not_disturb = excluded.do_not_disturb,
            result = excluded.result,
            {protected},
            callback_date = CASE
                WHEN excluded.callback_date IS NOT NULL
                 AND excluded.callback_date <> ''
                THEN excluded.callback_date
                ELSE {TABLE}.callback_date
            END,
            marked_at = CASE
                WHEN {TABLE}.marked_at = '' THEN excluded.marked_at
                WHEN excluded.marked_at = '' THEN {TABLE}.marked_at
                WHEN excluded.marked_at < {TABLE}.marked_at
                THEN excluded.marked_at
                ELSE {TABLE}.marked_at
            END,
            updated_at = CASE
                WHEN excluded.updated_at = '' THEN {TABLE}.updated_at
                WHEN {TABLE}.updated_at = '' THEN excluded.updated_at
                WHEN excluded.updated_at > {TABLE}.updated_at
                THEN excluded.updated_at
                ELSE {TABLE}.updated_at
            END
        """

    def upsert_marks(self, records: Iterable[Mapping[str, Any]]) -> int:
        """Пакетная запись отметок: одно соединение и одна транзакция."""
        prepared = [self._prepare_record(record) for record in records]
        if not prepared:
            return 0
        self.initialize()
        try:
            with self._session() as connection:
                connection.executemany(self._upsert_sql(), prepared)
                connection.commit()
        except sqlite3.Error as exc:
            raise ContactLogError(
                f"Не удалось сохранить отметки в {self._path}: {exc}"
            ) from exc
        return len(prepared)

    def existing_keys(
        self,
        keys: Iterable[str],
        *,
        chunk_size: int = 500,
    ) -> set[str]:
        """Какие `mark_key` уже есть в базе (для «создано/обновлено»)."""
        wanted = [str(key) for key in keys]
        if not wanted:
            return set()
        self.initialize()
        found: set[str] = set()
        with self._session() as connection:
            for start in range(0, len(wanted), chunk_size):
                chunk = wanted[start:start + chunk_size]
                placeholders = ", ".join("?" for _ in chunk)
                rows = connection.execute(
                    f"SELECT mark_key FROM {TABLE}"
                    f" WHERE mark_key IN ({placeholders})",
                    chunk,
                ).fetchall()
                found.update(str(row["mark_key"]) for row in rows)
        return found

    # --- чтение ----------------------------------------------------------

    def get_mark(self, mark_key: str) -> dict[str, Any] | None:
        """Одна отметка по ключу (для подсчёта «создано/обновлено»)."""
        self.initialize()
        return self._get_by_key(str(mark_key))

    def _get_by_key(self, mark_key: str) -> dict[str, Any] | None:
        with self._session() as connection:
            row = connection.execute(
                f"SELECT * FROM {TABLE} WHERE mark_key = ?", (str(mark_key),)
            ).fetchone()
        return dict(row) if row is not None else None

    @staticmethod
    def _range(date_from: Any, date_to: Any) -> tuple[str, str]:
        start = _normalize_day(date_from, field="date_from")
        finish = _normalize_day(date_to, field="date_to")
        if start > finish:
            raise ContactLogError(
                f"Начало периода {start} позже окончания {finish}."
            )
        return start, finish

    def get_marks(
        self,
        company_id: str | int | None = None,
        date_from: Any = None,
        date_to: Any = None,
        admin_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """Отметки по фильтрам; дата статистики — `work_date` (включительно).

        `company_id`, `date_from`, `date_to`, `admin_name` необязательны:
        пустое значение означает «без ограничения». Возвращаются словари в
        порядке «дата работы, администратор, метка, ключ».
        """
        self.initialize()
        clauses: list[str] = []
        params: list[Any] = []
        if company_id not in (None, ""):
            clauses.append("company_id = ?")
            params.append(_normalize_company(company_id))
        if date_from not in (None, ""):
            clauses.append(f"{DATE_COLUMN} >= ?")
            params.append(_normalize_day(date_from, field="date_from"))
        if date_to not in (None, ""):
            clauses.append(f"{DATE_COLUMN} <= ?")
            params.append(_normalize_day(date_to, field="date_to"))
        if date_from not in (None, "") and date_to not in (None, ""):
            if params[-2] > params[-1]:
                raise ContactLogError(
                    f"Начало периода {params[-2]} позже окончания {params[-1]}."
                )
        if admin_name not in (None, ""):
            clauses.append("admin_name = ?")
            params.append(str(admin_name).strip())
        sql = f"SELECT * FROM {TABLE}"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY work_date, admin_name, marked_at, mark_key"
        try:
            with self._session() as connection:
                rows = connection.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise ContactLogError(
                f"Не удалось прочитать отметки контактов {self._path}: {exc}"
            ) from exc
        return [dict(row) for row in rows]

    def count_by_admin(self, date_from: Any, date_to: Any) -> list[tuple[str, int]]:
        """Количество отметок по администраторам за период (по `work_date`)."""
        return self._count("admin_name", date_from, date_to)

    def count_by_contact_status(
        self, date_from: Any, date_to: Any
    ) -> list[tuple[str, int]]:
        """Количество отметок по статусу контакта за период (по `work_date`)."""
        return self._count("contact_status", date_from, date_to)

    def _count(
        self, column: str, date_from: Any, date_to: Any
    ) -> list[tuple[str, int]]:
        start, finish = self._range(date_from, date_to)
        self.initialize()
        sql = (
            f"SELECT {column} AS value, COUNT(*) AS total FROM {TABLE}"
            f" WHERE {DATE_COLUMN} BETWEEN ? AND ?"
            f" GROUP BY {column} ORDER BY total DESC, value"
        )
        try:
            with self._session() as connection:
                rows = connection.execute(sql, (start, finish)).fetchall()
        except sqlite3.Error as exc:
            raise ContactLogError(
                f"Не удалось посчитать отметки контактов {self._path}: {exc}"
            ) from exc
        return [(str(row["value"]), int(row["total"])) for row in rows]

    # --- решения по администратору ---------------------------------------

    def get_admin_resolution(
        self,
        company_id: str | int,
        work_date: Any,
        release_id: str = "",
        task_id: str = "",
    ) -> dict[str, Any] | None:
        """Сохранённое решение по администратору для отчёта филиала и даты.

        Сначала ищется точное совпадение «филиал + дата + release_id + task_id».
        Если release_id и task_id не заданы, берётся самое свежее решение за
        эту дату: файлы без шапки выпуска не должны спрашивать администратора
        повторно.
        """
        self.initialize()
        company = _normalize_company(company_id)
        day = _normalize_day(work_date, field="work_date")
        release = _text_value(release_id)
        task = _text_value(task_id)
        with self._session() as connection:
            row = connection.execute(
                "SELECT * FROM admin_resolutions WHERE company_id = ?"
                " AND work_date = ? AND release_id = ? AND task_id = ?",
                (company, day, release, task),
            ).fetchone()
            if row is None and not release and not task:
                row = connection.execute(
                    "SELECT * FROM admin_resolutions WHERE company_id = ?"
                    " AND work_date = ? ORDER BY resolved_at DESC LIMIT 1",
                    (company, day),
                ).fetchone()
        return dict(row) if row is not None else None

    def save_admin_resolution(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Сохранить решение по администратору (идемпотентно по ключу отчёта).

        Пустые `admin_id` и `admin_name` не затирают сохранённые значения, но
        другое непустое значение (новый администратор в файле) записывается.
        """
        values = {
            "company_id": _normalize_company(record.get("company_id")),
            "work_date": _normalize_day(
                record.get("work_date"), field="work_date"
            ),
            "release_id": _text_value(record.get("release_id")),
            "task_id": _text_value(record.get("task_id")),
            "admin_id": _text_value(record.get("admin_id")),
            "admin_name": _text_value(record.get("admin_name")),
            "resolved_by": _text_value(record.get("resolved_by")),
            "resolved_at": _text_value(record.get("resolved_at"))
            or datetime.now().isoformat(timespec="seconds"),
        }
        self.initialize()
        sql = """
        INSERT INTO admin_resolutions
            (company_id, work_date, release_id, task_id,
             admin_id, admin_name, resolved_by, resolved_at)
        VALUES
            (:company_id, :work_date, :release_id, :task_id,
             :admin_id, :admin_name, :resolved_by, :resolved_at)
        ON CONFLICT(company_id, work_date, release_id, task_id) DO UPDATE SET
            admin_id = CASE WHEN excluded.admin_id <> ''
                THEN excluded.admin_id ELSE admin_resolutions.admin_id END,
            admin_name = CASE WHEN excluded.admin_name <> ''
                THEN excluded.admin_name ELSE admin_resolutions.admin_name END,
            resolved_by = excluded.resolved_by,
            resolved_at = excluded.resolved_at
        """
        try:
            with self._session() as connection:
                connection.execute(sql, values)
                connection.commit()
        except sqlite3.Error as exc:
            raise ContactLogError(
                f"Не удалось сохранить решение по администратору {self._path}: "
                f"{exc}"
            ) from exc
        stored = self.get_admin_resolution(
            values["company_id"],
            values["work_date"],
            values["release_id"],
            values["task_id"],
        )
        if stored is None:  # pragma: no cover - защита от гонки записи
            raise ContactLogError(
                "Решение по администратору не найдено после сохранения."
            )
        return stored

    def list_admin_resolutions(
        self, company_id: str | int | None = None
    ) -> list[dict[str, Any]]:
        """Все сохранённые решения (или только по филиалу), по датам."""
        self.initialize()
        sql = "SELECT * FROM admin_resolutions"
        params: list[Any] = []
        if company_id not in (None, ""):
            sql += " WHERE company_id = ?"
            params.append(_normalize_company(company_id))
        sql += " ORDER BY company_id, work_date, release_id, task_id"
        with self._session() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows]


__all__ = [
    "ADMIN_RESOLUTIONS_TABLE",
    "DEFAULT_DB_NAME",
    "ContactLogError",
    "ContactLogStore",
    "PROTECTED_COLUMNS",
    "REQUIRED_COLUMNS",
    "TABLE",
    "TEXT_COLUMNS",
    "default_contact_log_path",
]
