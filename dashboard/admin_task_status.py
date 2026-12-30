"""Локальный статус обработки строки «Кого позвать» (задача администратору).

DEPRECATED: правила «кого позвать» читают `dashboard/contact_store.py`
(`contact_events`); этот JSON остаётся отображением карточки. Удаление и
переименование — только после отдельного подтверждения.

Файл `dashboard/.data/admin_task_status.json` хранит выбор администратора по
каждой паре «окно + клиент»: канал связи («Связались»), статус доставки
сообщения (только для WhatsApp/Telegram), отметку «Не беспокоить» и время
напоминания «Напомнить через».

Ключ записи тот же, что у отметок «обработано» и результатов звонка:
«филиал + мастер + начало окна + клиент + категория»
(`dashboard/invite_marks.mark_key`). Поэтому запись переживает повторный
расчёт подбора и не переезжает в другой филиал.

Файл только локальный: ничего не отправляется, записи YCLIENTS не меняются.
Сохранение атомарное — временный файл рядом и `os.replace`, как в
`dashboard/call_results.py`.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from dashboard.invite_marks import mark_key, parse_key

SCHEMA_VERSION = 1

# «Связались»: канал связи, выбранный администратором.
CONTACT_CALL = "call"
CONTACT_WHATSAPP = "whatsapp"
CONTACT_TELEGRAM = "telegram"
CONTACT_WHATSAPP_TELEGRAM = "whatsapp_telegram"
CONTACT_MAX = "max"
CONTACT_SMS = "sms"

CONTACT_TITLES = {
    CONTACT_CALL: "Позвонил",
    CONTACT_WHATSAPP: "Отправил WhatsApp",
    CONTACT_TELEGRAM: "Отправил Telegram",
    CONTACT_WHATSAPP_TELEGRAM: "Отправил WhatsApp и Telegram",
    CONTACT_MAX: "Отправил MAX",
    CONTACT_SMS: "Отправил SMS",
}

CONTACT_CHOICES: tuple[tuple[str, str], ...] = tuple(CONTACT_TITLES.items())

# Статус доставки показывается только для WhatsApp/Telegram.
MESSENGER_CONTACTS = frozenset(
    (CONTACT_WHATSAPP, CONTACT_TELEGRAM, CONTACT_WHATSAPP_TELEGRAM)
)

DELIVERY_DELIVERED = "delivered"
DELIVERY_NOT_TELEGRAM = "not_delivered_telegram"
DELIVERY_NOT_WHATSAPP = "not_delivered_whatsapp"
DELIVERY_NOT_BOTH = "not_delivered_both"

DELIVERY_TITLES = {
    DELIVERY_DELIVERED: "Доставлено",
    DELIVERY_NOT_TELEGRAM: "Не доставлено Telegram",
    DELIVERY_NOT_WHATSAPP: "Не доставлено WhatsApp",
    DELIVERY_NOT_BOTH: "Не доставлено Telegram и WhatsApp",
}

DELIVERY_CHOICES: tuple[tuple[str, str], ...] = tuple(DELIVERY_TITLES.items())

NO_CONTACT_TITLE = "Без выбранного статуса связи"

# Значение «поле не менялось» для частичного обновления записи.
_UNSET: Any = object()


class AdminTaskStatusError(Exception):
    """Не удалось прочитать или сохранить локальный статус обработки."""


def default_admin_task_status_path(company_id: str | None = None) -> Path:
    """Путь к статусу: отдельный файл филиала или прежний общий файл."""
    root = Path(__file__).resolve().parents[1]
    data = root / "dashboard" / ".data"
    company = str(company_id or "").strip()
    if company:
        return data / f"admin_task_status_{company}.json"
    return data / "admin_task_status.json"


def status_path_near(
    marks_path: Path, company_id: str | None = None
) -> Path:
    """Статус лежит рядом с локальными отметками «обработано»."""
    base = Path(marks_path).parent
    company = str(company_id or "").strip()
    if company:
        return base / f"admin_task_status_{company}.json"
    return base / "admin_task_status.json"


def legacy_status_path_near(path: Path) -> Path:
    """Прежний общий файл статуса без разделения по филиалам."""
    return Path(path).with_name("admin_task_status.json")


def load_status_for_company(
    path: Path, company_id: str
) -> dict[str, AdminTaskStatusEntry]:
    """Статус филиала: отдельный файл, а при его отсутствии — старый общий.

    Записи филиала из общего `admin_task_status.json` один раз переносятся в
    `admin_task_status_<филиал>.json`; сам общий файл не изменяется и не
    удаляется.
    """
    company = str(company_id or "").strip()
    if not company:
        return {}
    target = Path(path)
    if target.exists():
        return load_status(target)
    legacy = legacy_status_path_near(target)
    if legacy == target or not legacy.exists():
        return {}
    entries = status_for_company(load_status(legacy), company)
    if entries:
        save_status(target, entries)
    return entries


def admin_task_status_key(
    staff_id: str,
    window_start: str,
    client_key: str,
    category: str,
    *,
    company_id: str,
) -> str:
    """Ключ статуса: тот же, что у отметок и результатов звонка."""
    return mark_key(
        staff_id, window_start, client_key, category, company_id=company_id
    )


def delivery_allowed(contact_status: str | None) -> bool:
    """Статус доставки имеет смысл только для WhatsApp/Telegram."""
    return str(contact_status or "").strip() in MESSENGER_CONTACTS


@dataclass(frozen=True)
class AdminTaskStatusEntry:
    """Сохранённая обработка пары «окно + клиент»."""

    key: str
    updated_at: datetime
    contact_status: str | None = None
    delivery_status: str | None = None
    do_not_disturb: bool = False
    remind_at: datetime | None = None
    client_key: str = ""
    client_name: str = ""
    staff_name: str = ""
    window_start: str = ""
    category: str = ""
    company_id: str = ""

    @property
    def contact_title(self) -> str:
        if not self.contact_status:
            return NO_CONTACT_TITLE
        return CONTACT_TITLES.get(self.contact_status, self.contact_status)

    @property
    def delivery_title(self) -> str:
        if not self.delivery_status:
            return "—"
        return DELIVERY_TITLES.get(self.delivery_status, self.delivery_status)

    @property
    def updated_text(self) -> str:
        return f"{self.updated_at:%d.%m.%Y %H:%M}"

    @property
    def remind_text(self) -> str:
        if self.remind_at is None:
            return "—"
        return f"{self.remind_at:%d.%m.%Y %H:%M}"

    @property
    def has_changes(self) -> bool:
        """Есть ли хоть один выбранный признак обработки."""
        return bool(
            self.contact_status
            or self.delivery_status
            or self.do_not_disturb
            or self.remind_at is not None
        )


def _to_dict(item: AdminTaskStatusEntry) -> dict[str, Any]:
    stored: dict[str, Any] = {
        "contact_status": item.contact_status or "",
        "delivery_status": item.delivery_status or "",
        "do_not_disturb": bool(item.do_not_disturb),
        "updated_at": item.updated_at.isoformat(timespec="seconds"),
        "client_key": item.client_key,
        "client_name": item.client_name,
        "staff_name": item.staff_name,
        "window_start": item.window_start,
        "category": item.category,
        "company_id": item.company_id,
    }
    if item.remind_at is not None:
        stored["remind_at"] = item.remind_at.isoformat(timespec="seconds")
    return stored


def _from_dict(key: str, raw: Any) -> AdminTaskStatusEntry | None:
    if not isinstance(raw, dict):
        return None
    try:
        updated_at = datetime.fromisoformat(str(raw.get("updated_at", "")))
    except ValueError:
        return None
    contact = str(raw.get("contact_status") or "").strip()
    if contact and contact not in CONTACT_TITLES:
        contact = ""
    delivery = str(raw.get("delivery_status") or "").strip()
    if delivery not in DELIVERY_TITLES or not delivery_allowed(contact or None):
        delivery = ""
    remind_at: datetime | None = None
    raw_remind = str(raw.get("remind_at") or "").strip()
    if raw_remind:
        try:
            remind_at = datetime.fromisoformat(raw_remind)
        except ValueError:
            remind_at = None
    parsed = parse_key(key)
    company_id = str(raw.get("company_id") or "")
    if not company_id and parsed is not None:
        company_id = parsed.company_id
    return AdminTaskStatusEntry(
        key=key,
        updated_at=updated_at,
        contact_status=contact or None,
        delivery_status=delivery or None,
        do_not_disturb=bool(raw.get("do_not_disturb")),
        remind_at=remind_at,
        client_key=str(raw.get("client_key", "")),
        client_name=str(raw.get("client_name", "")),
        staff_name=str(raw.get("staff_name", "")),
        window_start=str(raw.get("window_start", "")),
        category=str(raw.get("category", "")),
        company_id=company_id,
    )


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise AdminTaskStatusError(
            f"Не удалось прочитать локальный статус обработки {path}: {exc}"
        ) from exc
    if not isinstance(state, dict):
        raise AdminTaskStatusError(
            f"Локальный статус обработки {path} повреждён."
        )
    return state


def _split_state(
    state: dict[str, Any],
) -> tuple[dict[str, AdminTaskStatusEntry], bool]:
    """Разделить записи на актуальные; флаг — нужно ли переписать файл."""
    raw_entries = state.get("entries")
    stored = raw_entries if isinstance(raw_entries, dict) else {}
    entries: dict[str, AdminTaskStatusEntry] = {}
    changed = state.get("schema_version") != SCHEMA_VERSION
    for key, raw in stored.items():
        if not isinstance(key, str):
            changed = True
            continue
        parsed = parse_key(key)
        if parsed is None or parsed.is_legacy:
            # Новый файл не принимает ключи без филиала: они не применяются.
            changed = True
            continue
        item = _from_dict(key, raw)
        if item is None:
            changed = True
            continue
        if item.company_id != parsed.company_id:
            item = dataclass_replace(item, company_id=parsed.company_id)
            changed = True
        entries[key] = item
    return entries, changed


def _load_state(path: Path) -> dict[str, AdminTaskStatusEntry]:
    """Прочитать статус; файл со старым форматом один раз переписывается."""
    state = _read_state(path)
    entries, changed = _split_state(state)
    if changed and path.exists():
        save_status(path, entries)
    return entries


def load_status(path: Path) -> dict[str, AdminTaskStatusEntry]:
    """Прочитать статус: ключ → запись. Нет файла — пусто."""
    return _load_state(path)


def status_for_company(
    status: dict[str, AdminTaskStatusEntry], company_id: str
) -> dict[str, AdminTaskStatusEntry]:
    """Только записи указанного филиала."""
    company = str(company_id).strip()
    if not company:
        return {}
    selected: dict[str, AdminTaskStatusEntry] = {}
    for key, item in status.items():
        company_of_item = item.company_id
        if not company_of_item:
            parsed = parse_key(key)
            company_of_item = parsed.company_id if parsed is not None else ""
        if company_of_item == company:
            selected[key] = item
    return selected


def status_for(
    status: dict[str, AdminTaskStatusEntry], key: str
) -> AdminTaskStatusEntry | None:
    return status.get(str(key))


def save_status(
    path: Path, status: dict[str, AdminTaskStatusEntry]
) -> None:
    """Атомарно сохранить статус обработки."""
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
                    "entries": {
                        key: _to_dict(item) for key, item in status.items()
                    },
                },
                temporary_file,
                ensure_ascii=False,
                indent=2,
            )
            temporary_path = Path(temporary_file.name)
        os.replace(temporary_path, path)
    except OSError as exc:
        raise AdminTaskStatusError(
            f"Не удалось сохранить локальный статус обработки {path}: {exc}"
        ) from exc
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink(missing_ok=True)


def _validated_key(key: str) -> tuple[str, object]:
    """Ключ с филиалом: старый формат к очередям не применяется."""
    invite_key = str(key).strip()
    if not invite_key:
        raise ValueError("Пустой ключ статуса обработки.")
    parsed = parse_key(invite_key)
    if parsed is None or parsed.is_legacy:
        raise AdminTaskStatusError(
            "Ключ статуса должен содержать филиал: старый формат не "
            "применяется к очередям."
        )
    return invite_key, parsed


def _coerce_contact(value: Any) -> str | None:
    code = str(value or "").strip()
    if code and code not in CONTACT_TITLES:
        raise AdminTaskStatusError(f"Неизвестный статус связи: {value}")
    return code or None


def _coerce_delivery(value: Any) -> str | None:
    code = str(value or "").strip()
    if code and code not in DELIVERY_TITLES:
        raise AdminTaskStatusError(f"Неизвестный статус доставки: {value}")
    return code or None


def _merged_with_changes(
    base: AdminTaskStatusEntry,
    fields: Any,
    *,
    stamp: datetime,
) -> AdminTaskStatusEntry:
    """Слить только переданные поля, не затирая остальные."""
    changes: dict[str, Any] = {}
    if "contact_status" in fields:
        changes["contact_status"] = _coerce_contact(fields["contact_status"])
    if "delivery_status" in fields:
        changes["delivery_status"] = _coerce_delivery(fields["delivery_status"])
    if "do_not_disturb" in fields:
        changes["do_not_disturb"] = bool(fields["do_not_disturb"])
    if "remind_at" in fields:
        changes["remind_at"] = fields["remind_at"]
    for name in (
        "client_key",
        "client_name",
        "staff_name",
        "window_start",
        "category",
    ):
        if name in fields and str(fields[name]).strip():
            changes[name] = str(fields[name])
    # Смена канала связи делает прежний статус доставки неактуальным.
    if (
        "contact_status" in changes
        and "delivery_status" not in changes
        and base.contact_status != changes["contact_status"]
    ):
        changes["delivery_status"] = None
    updated = dataclass_replace(base, updated_at=stamp, **changes)
    if not delivery_allowed(updated.contact_status):
        updated = dataclass_replace(updated, delivery_status=None)
    return updated


def apply_status_changes(
    path: Path,
    changes: Any,
    *,
    deletions: Iterable[str] = (),
    now: datetime | None = None,
) -> dict[str, AdminTaskStatusEntry]:
    """Применить набор изменений одной записью файла.

    Нужно для импорта ответов администратора: сотни строк обновляются за
    одну атомарную запись, а не за сотни перезаписей JSON.
    """
    stamp = now or datetime.now()
    status = load_status(path)
    for key, fields in changes.items():
        invite_key, parsed = _validated_key(key)
        known_company = str(fields.get("company_id") or "").strip()
        if known_company and known_company != parsed.company_id:
            raise AdminTaskStatusError(
                "Филиал записи не совпадает с филиалом ключа статуса."
            )
        base = status.get(invite_key) or AdminTaskStatusEntry(
            key=invite_key,
            updated_at=stamp,
            client_key=str(fields.get("client_key") or ""),
            client_name=str(fields.get("client_name") or ""),
            staff_name=str(fields.get("staff_name") or ""),
            window_start=str(fields.get("window_start") or ""),
            category=str(fields.get("category") or ""),
            company_id=parsed.company_id,
        )
        status[invite_key] = _merged_with_changes(base, fields, stamp=stamp)
    for key in deletions:
        invite_key, _parsed = _validated_key(key)
        status.pop(invite_key, None)
    save_status(path, status)
    return status


def update_status(
    path: Path,
    key: str,
    *,
    contact_status: Any = _UNSET,
    delivery_status: Any = _UNSET,
    do_not_disturb: Any = _UNSET,
    remind_at: Any = _UNSET,
    now: datetime | None = None,
    client_key: str = "",
    client_name: str = "",
    staff_name: str = "",
    window_start: str = "",
    category: str = "",
    company_id: str = "",
) -> dict[str, AdminTaskStatusEntry]:
    """Обновить часть полей записи, не затирая остальные.

    Колбэки разных виджетов карточки сохраняют только своё поле: запись
    читается заново и сливается, поэтому «Связались» не сбрасывает
    «Не беспокоить» и наоборот. Статус доставки имеет смысл только для
    мессенджеров: для «Позвонил» он очищается.
    """
    fields: dict[str, Any] = {}
    if contact_status is not _UNSET:
        fields["contact_status"] = contact_status
    if delivery_status is not _UNSET:
        fields["delivery_status"] = delivery_status
    if do_not_disturb is not _UNSET:
        fields["do_not_disturb"] = do_not_disturb
    if remind_at is not _UNSET:
        fields["remind_at"] = remind_at
    for name, value in (
        ("client_key", client_key),
        ("client_name", client_name),
        ("staff_name", staff_name),
        ("window_start", window_start),
        ("category", category),
    ):
        if str(value).strip():
            fields[name] = str(value)
    if str(company_id).strip():
        fields["company_id"] = str(company_id)
    return apply_status_changes(path, {str(key): fields}, now=now)


def clear_status(
    path: Path, keys: Iterable[str]
) -> dict[str, AdminTaskStatusEntry]:
    """Удалить записи статуса (ошибочная отметка). Ничего не отправляет."""
    status = _load_state(path)
    for key in keys:
        status.pop(str(key), None)
    save_status(path, status)
    return status


__all__ = [
    "CONTACT_CALL",
    "CONTACT_CHOICES",
    "CONTACT_MAX",
    "CONTACT_SMS",
    "CONTACT_TELEGRAM",
    "CONTACT_TITLES",
    "CONTACT_WHATSAPP",
    "CONTACT_WHATSAPP_TELEGRAM",
    "DELIVERY_CHOICES",
    "DELIVERY_DELIVERED",
    "DELIVERY_NOT_BOTH",
    "DELIVERY_NOT_TELEGRAM",
    "DELIVERY_NOT_WHATSAPP",
    "DELIVERY_TITLES",
    "MESSENGER_CONTACTS",
    "NO_CONTACT_TITLE",
    "AdminTaskStatusEntry",
    "AdminTaskStatusError",
    "apply_status_changes",
    "admin_task_status_key",
    "clear_status",
    "default_admin_task_status_path",
    "legacy_status_path_near",
    "delivery_allowed",
    "load_status",
    "load_status_for_company",
    "save_status",
    "status_for",
    "status_for_company",
    "status_path_near",
    "update_status",
]
