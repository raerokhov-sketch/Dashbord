#!/usr/bin/env python3
"""Выгрузка сотрудников и услуг филиала YCLIENTS в Excel."""

from __future__ import annotations

import os
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import requests
from dotenv import load_dotenv

COMPANY_ID = 78021
DEFAULT_API_BASE = "https://partner-api.yclients.ru/api/v1"
# Старый адрес — только на время перехода: YCLIENTS отключает его с 25.01.2027.
# Обратная совместимость: YCLIENTS_API_BASE=https://api.yclients.com/api/v1
BASE_URL = DEFAULT_API_BASE
OUTPUT_FILE = f"yclients_{COMPANY_ID}_staff_services_price.xlsx"
REQUEST_PAUSE_SEC = 0.35
PAGE_SIZE = 100
TIMEOUT_SEC = 30
MAX_RETRIES = 3
RETRY_PAUSE_SEC = 1.5
# Сотрудники «в графике»: не уволены и schedule_till >= сегодня.
ONLY_SCHEDULED_STAFF = True


class YClientsError(Exception):
    """Ошибка при работе с YCLIENTS API."""


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise YClientsError(f"Не задана переменная окружения {name}. Проверьте файл .env")
    return value


def base_url() -> str:
    """Адрес API YCLIENTS: YCLIENTS_API_BASE или значение по умолчанию.

    Значение читается при каждом вызове, поэтому переопределение через
    окружение работает без перезагрузки модуля.
    """
    value = os.getenv("YCLIENTS_API_BASE", "").strip()
    return (value or BASE_URL).rstrip("/")


def load_config() -> dict[str, str]:
    env_path = Path(__file__).resolve().parent / ".env"
    load_dotenv(env_path)
    # PARTNER_ID читаем для проверки конфигурации; в запросы не передаём.
    partner_id = _require_env("YCLIENTS_PARTNER_ID")
    partner_token = _require_env("YCLIENTS_PARTNER_TOKEN")
    user_token = _require_env("YCLIENTS_USER_TOKEN")
    return {
        "partner_id": partner_id,
        "partner_token": partner_token,
        "user_token": user_token,
    }


def build_session(partner_token: str, user_token: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"Bearer {partner_token}, User {user_token}",
            "Accept": "application/vnd.yclients.v2+json",
            "Content-Type": "application/json",
        }
    )
    return session


def _safe_get(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if isinstance(data, dict) and key in data and data[key] is not None:
            return data[key]
    return default


def _as_list(payload: Any) -> list[Any]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        # Иногда data — один объект вместо списка.
        return [payload]
    return []


def _http_error_hint(response: requests.Response) -> str:
    """Короткий текст ошибки API без сырого тела ответа."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    meta = payload.get("meta")
    if isinstance(meta, dict):
        message = meta.get("message")
        if message:
            return str(message)
    data = payload.get("data")
    if isinstance(data, dict) and data.get("message"):
        return str(data["message"])
    return ""


def api_get(
    session: requests.Session,
    path: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = f"{base_url()}/{path.lstrip('/')}"
    last_error: Exception | None = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(url, params=params or {}, timeout=TIMEOUT_SEC)
        except requests.RequestException as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_PAUSE_SEC * attempt)
                continue
            raise YClientsError(f"Сетевая ошибка при запросе {path}: {exc}") from exc

        if response.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
            time.sleep(RETRY_PAUSE_SEC * attempt)
            continue

        if response.status_code >= 400:
            hint = _http_error_hint(response)
            suffix = f": {hint}" if hint else ""
            raise YClientsError(f"HTTP {response.status_code} при запросе {path}{suffix}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise YClientsError(f"Некорректный JSON в ответе {path}") from exc

        if isinstance(payload, dict) and payload.get("success") is False:
            hint = _http_error_hint(response)
            suffix = f": {hint}" if hint else ""
            raise YClientsError(f"API вернул success=false для {path}{suffix}")

        if not isinstance(payload, dict):
            return {"success": True, "data": payload, "meta": {}}

        return payload

    raise YClientsError(f"Сетевая ошибка при запросе {path}: {last_error}")


def _parse_iso_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    text = str(value).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def is_staff_on_schedule(item: dict[str, Any], today: date | None = None) -> bool:
    """Сотрудник стоит в графике: не уволен и есть график на сегодня или позже."""
    today = today or date.today()
    try:
        if int(item.get("fired") or 0) != 0:
            return False
    except (TypeError, ValueError):
        return False

    schedule_till = _parse_iso_date(item.get("schedule_till"))
    if schedule_till is None:
        return False
    if schedule_till <= date(1970, 1, 2):
        return False
    return schedule_till >= today


def _company_sort_key(item: dict[str, Any]) -> tuple[int, str]:
    raw = item.get("id")
    try:
        return (0, str(int(raw)).zfill(20))
    except (TypeError, ValueError):
        return (1, str(raw))


def fetch_my_companies(session: requests.Session) -> list[dict[str, Any]]:
    """Филиалы, доступные текущему `user_token` (`GET /companies?my=1`).

    Возвращаются только активные филиалы с корректным ID. Порядок — по ID,
    чтобы загрузка по филиалам была предсказуемой.
    """
    payload = api_get(session, "/companies", params={"my": 1})
    companies: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in _as_list(payload.get("data")):
        if not isinstance(item, dict):
            continue
        company_id = item.get("id")
        if company_id is None or str(company_id).strip() == "":
            raise YClientsError("API вернул филиал без ID.")
        key = str(company_id).strip()
        if key in seen_ids:
            raise YClientsError(f"API вернул повторный ID филиала {key}.")
        seen_ids.add(key)
        if item.get("active") is False:
            continue
        companies.append(item)
    companies.sort(key=_company_sort_key)
    return companies


def fetch_bookable_staff_ids(
    session: requests.Session,
    company_id: int | str = COMPANY_ID,
) -> set[Any]:
    """ID сотрудников с доступными сеансами для записи (book_staff.bookable=true)."""
    try:
        payload = api_get(session, f"/book_staff/{company_id}")
    except YClientsError:
        return set()
    result: set[Any] = set()
    for item in _as_list(payload.get("data")):
        if isinstance(item, dict) and item.get("bookable") and item.get("id") is not None:
            result.add(item["id"])
    return result


def fetch_all_staff(
    session: requests.Session,
    company_id: int | str = COMPANY_ID,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """
    Список сотрудников филиала.

    Эндпоинт /company/{id}/staff/ требует расширенных прав и часто даёт 403.
    Рабочий вариант: /staff/{company_id} (partner token).
    По умолчанию оставляем только сотрудников с актуальным графиком.
    """
    first_page_params = {"page": 1, "count": PAGE_SIZE} if strict else None
    payload = api_get(session, f"/staff/{company_id}", params=first_page_params)
    if strict and not isinstance(payload.get("data"), (list, dict)):
        raise YClientsError(
            f"API вернул некорректный список сотрудников филиала {company_id}."
        )
    staff = [item for item in _as_list(payload.get("data")) if isinstance(item, dict)]

    # Если API отдал урезанную страницу — дочитываем.
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    total = meta.get("total_count")
    total_count: int | None = None
    if total is not None:
        try:
            total_count = int(total)
        except (TypeError, ValueError):
            if strict:
                raise YClientsError(
                    f"API вернул некорректное число сотрудников филиала {company_id}."
                )

    page = 2
    while (
        (total_count is not None and len(staff) < total_count)
        or (strict and total_count is None and len(staff) >= PAGE_SIZE)
    ):
        time.sleep(REQUEST_PAUSE_SEC)
        page_payload = api_get(
            session,
            f"/staff/{company_id}",
            params={"page": page, "count": PAGE_SIZE},
        )
        if strict and not isinstance(page_payload.get("data"), (list, dict)):
            raise YClientsError(
                f"API вернул некорректную страницу сотрудников филиала {company_id}."
            )
        chunk = [
            item
            for item in _as_list(page_payload.get("data"))
            if isinstance(item, dict)
        ]
        if not chunk:
            if strict and total_count is not None and len(staff) < total_count:
                raise YClientsError(
                    f"Неполная выгрузка сотрудников филиала {company_id}: "
                    f"получено {len(staff)} из {total_count}."
                )
            break
        staff.extend(chunk)
        page += 1
        page_meta = page_payload.get("meta")
        if total_count is None and isinstance(page_meta, dict):
            page_total = page_meta.get("total_count")
            if page_total is not None:
                try:
                    total_count = int(page_total)
                except (TypeError, ValueError) as exc:
                    if strict:
                        raise YClientsError(
                            f"API вернул некорректное число сотрудников филиала {company_id}."
                        ) from exc
        if strict and total_count is None and len(chunk) < PAGE_SIZE:
            break
        if strict and total_count is not None and len(staff) > total_count:
            raise YClientsError(
                f"Несогласованная пагинация сотрудников филиала {company_id}."
            )
    if strict and total_count is not None and len(staff) < total_count:
        raise YClientsError(
            f"Неполная выгрузка сотрудников филиала {company_id}: "
            f"получено {len(staff)} из {total_count}."
        )

    if ONLY_SCHEDULED_STAFF:
        staff = [item for item in staff if is_staff_on_schedule(item)]

    bookable_ids = fetch_bookable_staff_ids(session, company_id)
    for item in staff:
        if item.get("id") in bookable_ids:
            item["bookable"] = True
        elif "bookable" not in item:
            item["bookable"] = False

    staff.sort(key=lambda item: str(item.get("name") or "").lower())
    return staff


def fetch_staff_services(
    session: requests.Session,
    staff_id: int | str,
    company_id: int | str = COMPANY_ID,
) -> dict[str, Any]:
    payload = api_get(
        session,
        f"/book_services/{company_id}/",
        params={"staff_id": staff_id},
    )
    data = payload.get("data")
    if data is None:
        return {"services": [], "categories": [], "category": []}
    if isinstance(data, list):
        return {"services": data, "categories": [], "category": []}
    if isinstance(data, dict):
        return data
    return {"services": [], "categories": [], "category": []}


def staff_position_title(item: dict[str, Any]) -> str:
    parts: list[str] = []
    position = item.get("position")
    if isinstance(position, dict) and position.get("title"):
        parts.append(str(position["title"]))
    specialization = item.get("specialization")
    if specialization:
        spec = str(specialization)
        if spec not in parts:
            parts.append(spec)
    return " / ".join(parts)


def staff_is_active(item: dict[str, Any]) -> str:
    fired = item.get("fired")
    status = item.get("status")
    try:
        if fired is not None and int(fired) != 0:
            return "Нет"
    except (TypeError, ValueError):
        pass
    try:
        if status is not None and int(status) not in (0, 1):
            # 0 — обычно активен; иные значения трактуем осторожно.
            return "Нет" if int(status) > 1 else "Да"
    except (TypeError, ValueError):
        pass
    return "Да"


def staff_online_booking(item: dict[str, Any]) -> str:
    for key in (
        "is_online",
        "online_booking",
        "bookable",
        "is_bookable",
        "for_booking",
    ):
        if key in item and item[key] is not None:
            value = item[key]
            if isinstance(value, bool):
                return "Да" if value else "Нет"
            try:
                return "Да" if int(value) == 1 else "Нет"
            except (TypeError, ValueError):
                return str(value)

    # hidden=1 обычно означает скрытие из онлайн-записи.
    if "hidden" in item and item["hidden"] is not None:
        try:
            return "Нет" if int(item["hidden"]) == 1 else "Да"
        except (TypeError, ValueError):
            pass
    return ""


def service_online_booking(service: dict[str, Any]) -> str:
    for key in (
        "is_online",
        "online_booking",
        "bookable",
        "is_bookable",
        "for_booking",
        "online",
    ):
        if key in service and service[key] is not None:
            value = service[key]
            if isinstance(value, bool):
                return "Да" if value else "Нет"
            try:
                return "Да" if int(value) == 1 else "Нет"
            except (TypeError, ValueError):
                return str(value)
    # Услуги из book_services доступны для записи; явного поля может не быть.
    return "Да"


def build_category_map(book_data: dict[str, Any]) -> dict[Any, str]:
    categories = book_data.get("categories") or book_data.get("category") or []
    mapping: dict[Any, str] = {}
    for cat in _as_list(categories):
        if not isinstance(cat, dict):
            continue
        cat_id = cat.get("id")
        title = cat.get("title") or cat.get("name") or ""
        if cat_id is not None:
            mapping[cat_id] = str(title)
    return mapping


def duration_minutes(seance_length: Any) -> float | None:
    if seance_length is None or seance_length == "":
        return None
    try:
        return round(float(seance_length) / 60.0, 1)
    except (TypeError, ValueError):
        return None


def build_rows(
    session: requests.Session,
    staff_list: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    staff_rows: list[dict[str, Any]] = []
    service_rows: list[dict[str, Any]] = []

    for index, staff in enumerate(staff_list):
        staff_id = staff.get("id")
        staff_name = str(staff.get("name") or "")

        staff_rows.append(
            {
                "ID сотрудника": staff_id,
                "ФИО": staff_name,
                "Должность / специализация": staff_position_title(staff),
                "Телефон": _safe_get(staff, "phone", "phone_number", "cellphone", default=""),
                "Email": _safe_get(staff, "email", "mail", default=""),
                "Активен": staff_is_active(staff),
                "Доступен для онлайн-записи": staff_online_booking(staff),
            }
        )

        if staff_id is None:
            continue

        try:
            book_data = fetch_staff_services(session, staff_id)
        except YClientsError as exc:
            print(f"Предупреждение: услуги сотрудника id={staff_id} не загружены ({exc})", file=sys.stderr)
            time.sleep(REQUEST_PAUSE_SEC)
            continue

        category_map = build_category_map(book_data)
        services = _as_list(book_data.get("services"))

        for service in services:
            if not isinstance(service, dict):
                continue
            category_id = service.get("category_id")
            category_title = category_map.get(category_id, "")
            if not category_title:
                category_title = str(
                    _safe_get(service, "category", "category_title", "category_name", default="") or ""
                )
                if isinstance(service.get("category"), dict):
                    category_title = str(service["category"].get("title") or "")

            seance_length = service.get("seance_length")
            try:
                seance_sec = int(seance_length) if seance_length is not None else None
            except (TypeError, ValueError):
                try:
                    seance_sec = int(float(seance_length))
                except (TypeError, ValueError):
                    seance_sec = None

            service_rows.append(
                {
                    "ID сотрудника": staff_id,
                    "Сотрудник": staff_name,
                    "Категория": category_title,
                    "ID услуги": service.get("id"),
                    "Услуга": service.get("title") or service.get("name") or "",
                    "Цена от": service.get("price_min"),
                    "Цена до": service.get("price_max"),
                    "Длительность, мин": duration_minutes(seance_length),
                    "Длительность, сек": seance_sec,
                    "Онлайн-запись": service_online_booking(service),
                }
            )

        if index < len(staff_list) - 1:
            time.sleep(REQUEST_PAUSE_SEC)

    return staff_rows, service_rows


def write_excel(
    staff_rows: list[dict[str, Any]],
    service_rows: list[dict[str, Any]],
    output_path: Path,
) -> None:
    staff_df = pd.DataFrame(
        staff_rows,
        columns=[
            "ID сотрудника",
            "ФИО",
            "Должность / специализация",
            "Телефон",
            "Email",
            "Активен",
            "Доступен для онлайн-записи",
        ],
    )
    services_df = pd.DataFrame(
        service_rows,
        columns=[
            "ID сотрудника",
            "Сотрудник",
            "Категория",
            "ID услуги",
            "Услуга",
            "Цена от",
            "Цена до",
            "Длительность, мин",
            "Длительность, сек",
            "Онлайн-запись",
        ],
    )
    price_df = services_df[
        [
            "Сотрудник",
            "Категория",
            "Услуга",
            "Цена от",
            "Цена до",
            "Длительность, мин",
        ]
    ].copy()

    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        staff_df.to_excel(writer, sheet_name="Сотрудники", index=False)
        services_df.to_excel(writer, sheet_name="Услуги и тайминг", index=False)
        price_df.to_excel(writer, sheet_name="Прайс-лист", index=False)


def verify_excel(output_path: Path) -> None:
    expected = {"Сотрудники", "Услуги и тайминг", "Прайс-лист"}
    with pd.ExcelFile(output_path, engine="openpyxl") as xl:
        actual = set(xl.sheet_names)
        if actual != expected:
            raise YClientsError(f"Неверные листы в Excel: {xl.sheet_names}")
        for name in expected:
            pd.read_excel(xl, sheet_name=name)


def main() -> int:
    try:
        config = load_config()
        session = build_session(config["partner_token"], config["user_token"])
        # Токены не должны попадать в вывод.
        del config

        print(f"Загрузка сотрудников филиала {COMPANY_ID} (только с графиком)...")
        staff_list = fetch_all_staff(session)
        print(f"Найдено сотрудников в графике: {len(staff_list)}")

        staff_rows, service_rows = build_rows(session, staff_list)

        output_path = Path(__file__).resolve().parent / OUTPUT_FILE
        write_excel(staff_rows, service_rows, output_path)
        verify_excel(output_path)

        print(f"Сотрудников выгружено: {len(staff_rows)}")
        print(f"Строк услуг выгружено: {len(service_rows)}")
        print(f"Файл: {output_path.name}")
        return 0
    except YClientsError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — финальный предохранитель без утечки секретов
        print(f"Непредвиденная ошибка: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
