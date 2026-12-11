"""Защита рабочей базы: тесты пишут события контактов только во временную БД.

`dashboard/contact_store.py` по умолчанию берёт `dashboard/.data/contact_log.sqlite3`
с настоящими `contact_marks` (15 316 строк). Автофикстура подменяет путь по
умолчанию на временный файл теста, поэтому ни один тест (в том числе экранный,
который применяет отчёт через интерфейс) не может испортить рабочие данные.
"""

from __future__ import annotations

import pytest

from dashboard import contact_store


@pytest.fixture(autouse=True)
def isolated_contact_store(tmp_path, monkeypatch):
    """Путь хранилища контактов на время теста — временный файл."""
    target = tmp_path / "contact_events.sqlite3"
    monkeypatch.setattr(contact_store, "default_store_path", lambda: target)
    return target
