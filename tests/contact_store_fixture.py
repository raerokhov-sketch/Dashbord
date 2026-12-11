"""Защита тестов: события контактов пишутся только во временную базу.

Рабочая база `dashboard/.data/contact_log.sqlite3` содержит настоящие
`contact_marks` (15 316 строк). Тест, который возьмёт путь по умолчанию,
испортит данные, поэтому:

* путь к базе в тесте обязателен (`ensure_test_path`);
* путь внутри `dashboard/.data/` считается ошибкой теста;
* любой вызов хранилища без явного пути падает (`forbid_production_store`).
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_DATA = (PROJECT_ROOT / "dashboard" / ".data").resolve()


def ensure_test_path(path: Any) -> Path:
    """Проверить, что тест дал путь к временной базе, а не к рабочей."""
    if path is None:
        raise AssertionError(
            "Тест обязан передать path к временной базе contact_events."
        )
    resolved = Path(path).resolve()
    if resolved == PRODUCTION_DATA or PRODUCTION_DATA in resolved.parents:
        raise AssertionError(f"Тест писал бы в рабочую базу: {resolved}")
    return resolved


@contextmanager
def forbid_production_store() -> Iterator[None]:
    """Хранилище без явного `path` в тесте падает, а не пишет в рабочую базу."""

    def _fail() -> Path:
        raise AssertionError(
            "Хранилище контактов вызвано без path: рабочая база защищена от тестов."
        )

    with mock.patch("dashboard.contact_store.default_store_path", _fail):
        yield
