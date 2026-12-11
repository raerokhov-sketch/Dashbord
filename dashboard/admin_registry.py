"""Реестр администраторов филиала для ежедневного рабочего отчёта.

Ответственный администратор берётся только из настроек проекта
(`config/users/<company_id>.yaml`). Справочник мастеров YCLIENTS для этого не
читается: мастер и администратор — разные роли, а подставленное чужое имя
попадает в официальный файл.

Если подходящего администратора нет, модуль не угадывает имя и не берёт
первого попавшегося: `require_administrator` поднимает `AdminRegistryError`, и
отчёт не формируется. Необязательное поле `default` в YAML задаёт
администратора по умолчанию; без него выбор возможен только при одном
активном. Модуль ничего не отправляет и не меняет записи YCLIENTS.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:  # PyYAML есть в requirements.txt; плоский YAML читается и без него.
    import yaml as _yaml
except ImportError:  # pragma: no cover - зависит от окружения
    _yaml = None

ROOT = Path(__file__).resolve().parents[1]
USERS_DIR = ROOT / "config" / "users"

DEFAULT_COMPANY_ID = "78021"


class AdminRegistryError(Exception):
    """Реестр администраторов недоступен или ответственный не выбран."""


@dataclass(frozen=True)
class Administrator:
    """Администратор филиала из реестра проекта."""

    id: str
    name: str
    active: bool = True
    notes: str = ""

    @property
    def title(self) -> str:
        """Подпись для шапки отчёта: ФИО, а при его отсутствии — id."""
        return self.name or self.id


@dataclass(frozen=True)
class AdminRegistry:
    """Список администраторов филиала и путь его источника."""

    company_id: str
    administrators: tuple[Administrator, ...] = ()
    source: Path | None = None
    # Необязательный id администратора по умолчанию: решает неоднозначность
    # при нескольких активных. Пустое значение — выбор только когда активный
    # администратор ровно один.
    default_id: str = ""

    @property
    def active(self) -> tuple[Administrator, ...]:
        return tuple(item for item in self.administrators if item.active)

    def find(self, admin_id: str) -> Administrator | None:
        wanted = str(admin_id or "").strip()
        for item in self.administrators:
            if item.id == wanted:
                return item
        return None

    def require(self, admin_id: str) -> Administrator:
        """Администратор по id с проверкой активности и наличия."""
        item = self.find(admin_id)
        if item is None:
            raise AdminRegistryError(
                f"Администратор {admin_id!r} не найден в реестре филиала "
                f"{self.company_id}."
            )
        if not item.active:
            raise AdminRegistryError(
                f"Администратор {item.title} ({item.id}) отключён в реестре."
            )
        return item

    def require_default(self) -> Administrator:
        """Администратор по умолчанию: явный default или единственный активный.

        Явный default в YAML решает неоднозначность при нескольких активных
        администраторах. Без него выбор делается только когда активный
        администратор ровно один: имя не угадывается.
        """
        if self.default_id:
            try:
                return self.require(self.default_id)
            except AdminRegistryError as exc:
                raise AdminRegistryError(
                    f"Администратор по умолчанию {self.default_id!r} "
                    f"недоступен: {exc}"
                ) from exc
        active = self.active
        if not active:
            raise AdminRegistryError(
                f"В реестре филиала {self.company_id} нет активных "
                "администраторов: отчёт не формируется, имя не угадывается."
            )
        if len(active) > 1:
            raise AdminRegistryError(
                f"В реестре филиала {self.company_id} несколько активных "
                "администраторов: укажите id явно или задайте default."
            )
        return active[0]


def default_admin_registry_path(company_id: str | int) -> Path:
    """Путь к реестру администраторов: `config/users/<company_id>.yaml`."""
    return USERS_DIR / f"{_normalize_company_id(company_id)}.yaml"


def _normalize_company_id(company_id: str | int) -> str:
    digits = "".join(
        character for character in str(company_id or "") if character.isdigit()
    )
    if not digits:
        raise AdminRegistryError("Не задан корректный ID филиала.")
    return digits


def _boolean(value: Any, *, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    if text in {"false", "0", "no", "нет", "off"}:
        return False
    if text in {"true", "1", "yes", "да", "on"}:
        return True
    return default


def _parse_registry(payload: Any, *, source: Path) -> tuple[Administrator, ...]:
    if payload is None:
        return ()
    if not isinstance(payload, dict):
        raise AdminRegistryError(
            f"Реестр администраторов {source.name} должен быть словарём."
        )
    raw_items = payload.get("administrators")
    if raw_items is None:
        return ()
    if not isinstance(raw_items, list):
        raise AdminRegistryError(
            f"Поле administrators в {source.name} должно быть списком."
        )
    items: list[Administrator] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            raise AdminRegistryError(
                f"Запись администратора №{index + 1} в {source.name} "
                "должна быть словарём."
            )
        admin_id = str(raw.get("id") or "").strip()
        if not admin_id:
            raise AdminRegistryError(
                f"Запись администратора №{index + 1} в {source.name} без id."
            )
        if admin_id in seen:
            raise AdminRegistryError(
                f"Администратор {admin_id!r} повторяется в {source.name}."
            )
        seen.add(admin_id)
        items.append(
            Administrator(
                id=admin_id,
                name=str(raw.get("name") or "").strip(),
                active=_boolean(raw.get("active"), default=True),
                notes=str(raw.get("notes") or "").strip(),
            )
        )
    return tuple(items)


def _parse_flat_fallback(text: str) -> dict[str, Any]:
    """Плоский запасной разбор: только `administrators: []` и пустой список."""
    result: dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        if key.strip() == "administrators" and value.strip() in {"[]", ""}:
            result.setdefault("administrators", [])
    return result


def load_admin_registry(path: Path | str | None = None, *, company_id: str = DEFAULT_COMPANY_ID) -> AdminRegistry:
    """Прочитать реестр администраторов филиала. Сетевых запросов нет."""
    company = _normalize_company_id(company_id)
    source = Path(path) if path is not None else default_admin_registry_path(company)
    if not source.exists():
        return AdminRegistry(company_id=company, source=source)
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise AdminRegistryError(
            f"Не удалось прочитать реестр администраторов {source}: {exc}"
        ) from exc
    if _yaml is not None:
        try:
            payload = _yaml.safe_load(text)
        except Exception as exc:  # noqa: BLE001 - ошибка разбора YAML
            raise AdminRegistryError(
                f"Реестр администраторов {source.name} не разбирается: {exc}"
            ) from exc
    else:  # pragma: no cover - без PyYAML читается только пустой список
        payload = _parse_flat_fallback(text)
    default_id = ""
    if isinstance(payload, dict):
        default_id = str(payload.get("default") or "").strip()
    return AdminRegistry(
        company_id=company,
        administrators=_parse_registry(payload, source=source),
        source=source,
        default_id=default_id,
    )
