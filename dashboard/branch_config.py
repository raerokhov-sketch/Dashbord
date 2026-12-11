"""Настройки филиала из конфигурации проекта: адрес и ссылка на онлайн-запись.

Значения живут в обычном YAML-файле `config/branches/<company_id>.yaml`, то
есть в настройках проекта, а не в дашборде. Модуль читает только эти два
значения и отдаёт готовые строки сообщения:

- «Записаться онлайн: https://n763416.yclients.ru» — ссылка обычным URL, без
  Markdown-разметки;
- «Адрес: {address}», а при пустом адресе «Адрес: уточняется».

Адрес не выдумывается: если в конфигурации его нет, показывается
«уточняется». Ссылка на онлайн-запись — константа проекта, если её нет в
конфигурации. Модуль ничего не отправляет и не меняет записи YCLIENTS.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

try:  # PyYAML есть в requirements.txt; плоский YAML читается и без него.
    import yaml as _yaml
except ImportError:  # pragma: no cover - зависит от окружения
    _yaml = None

ROOT = Path(__file__).resolve().parents[1]
BRANCHES_DIR = ROOT / "config" / "branches"

DEFAULT_COMPANY_ID = "78021"
ONLINE_BOOKING_URL = "https://n763416.yclients.ru"
ADDRESS_UNKNOWN_TEXT = "уточняется"
ONLINE_BOOKING_LABEL = "Записаться онлайн"
ADDRESS_LABEL = "Адрес"


class BranchConfigError(Exception):
    """Конфигурация филиала не читается или содержит неверные значения."""


@dataclass(frozen=True)
class BranchConfig:
    """Адрес филиала и ссылка на онлайн-запись из настроек проекта."""

    company_id: str
    address: str = ""
    online_booking_url: str = ONLINE_BOOKING_URL
    source: str = ""

    @property
    def url(self) -> str:
        return self.online_booking_url or ONLINE_BOOKING_URL

    @property
    def online_booking_line(self) -> str:
        """Ссылка отдельной строкой, обычным URL без Markdown-разметки."""
        return f"{ONLINE_BOOKING_LABEL}: {self.url}"

    @property
    def address_line(self) -> str:
        """Адрес отдельной строкой; пустой адрес не выдумывается."""
        return f"{ADDRESS_LABEL}: {self.address or ADDRESS_UNKNOWN_TEXT}"

    @property
    def contact_lines(self) -> tuple[str, ...]:
        return (self.online_booking_line, self.address_line)

    def as_dict(self) -> dict[str, Any]:
        return {
            "company_id": self.company_id,
            "address": self.address,
            "online_booking_url": self.url,
            "online_booking_line": self.online_booking_line,
            "address_line": self.address_line,
        }


def default_branch_config_path(company_id: str | int) -> Path:
    """Путь к конфигурации филиала: `config/branches/<company_id>.yaml`."""
    return BRANCHES_DIR / f"{_normalize_company_id(company_id)}.yaml"


def _normalize_company_id(company_id: str | int) -> str:
    digits = "".join(
        character for character in str(company_id or "") if character.isdigit()
    )
    if not digits:
        raise BranchConfigError("Не задан корректный ID филиала.")
    return digits


def _parse_flat_yaml(raw: str) -> dict[str, Any]:
    """Плоский YAML вида `ключ: значение` — запасной путь без PyYAML.

    Используется и тогда, когда PyYAML не смог разобрать файл (например, в
    значении остались незакрытые кавычки): берутся только нужные ключи, а
    лишние кавычки по краям значения снимаются.
    """
    parsed: dict[str, Any] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "---")):
            continue
        key, separator, value = stripped.partition(":")
        if not separator:
            continue
        key = key.strip().strip("\"'")
        if key:
            parsed[key] = value.strip().strip("\"'")
    return parsed


def _read_mapping(path: Path) -> dict[str, Any]:
    """Прочитать конфигурацию филиала.

    Ошибка разбора YAML не прерывает экран: значения читаются повторно как
    плоский `ключ: значение`, а если и это не удалось — остаётся пустая
    конфигурация, и адрес в сообщении показывается как «уточняется».
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if _yaml is not None:
        try:
            loaded = _yaml.safe_load(raw)
        except Exception:  # noqa: BLE001 - любая ошибка парсера
            return _parse_flat_yaml(raw)
        if loaded is None:
            return {}
        if not isinstance(loaded, Mapping):
            return {}
        return dict(loaded)
    return _parse_flat_yaml(raw)


# Кэш по пути и времени изменения: экран читает конфигурацию на каждую карточку.
_CACHE: dict[tuple[str, int], BranchConfig] = {}


def load_branch_config(
    company_id: str | int = DEFAULT_COMPANY_ID,
    *,
    path: Path | str | None = None,
) -> BranchConfig:
    """Прочитать конфигурацию филиала.

    Отсутствующий файл — не ошибка: остаются значения по умолчанию, поэтому
    адрес показывается как «уточняется», а ссылка на онлайн-запись — из
    константы проекта.
    """
    normalized = _normalize_company_id(company_id)
    config_path = Path(path) if path is not None else default_branch_config_path(
        normalized
    )
    try:
        mtime = config_path.stat().st_mtime_ns
    except OSError:
        # Файла нет: значения по умолчанию, адрес не выдумывается.
        return BranchConfig(company_id=normalized, source="")
    # Ключ — путь без `resolve()`: он дорогой, а экран читает конфигурацию
    # на каждую карточку.
    cache_key = (str(config_path), mtime)
    cached = _CACHE.get(cache_key)
    if cached is not None:
        return cached
    state = _read_mapping(config_path)
    config = BranchConfig(
        company_id=normalized,
        address=str(state.get("address") or "").strip(),
        online_booking_url=(
            str(state.get("online_booking_url") or "").strip()
            or ONLINE_BOOKING_URL
        ),
        source=str(config_path),
    )
    _CACHE[cache_key] = config
    return config


def clear_cache() -> None:
    """Сбросить кэш конфигурации (нужно тестам и перечитыванию файла)."""
    _CACHE.clear()
