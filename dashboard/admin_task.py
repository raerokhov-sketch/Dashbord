"""«Задача администратору»: тезисы и безопасный fallback-текст сообщения.

Модуль решает две задачи этапа:

1. Собрать ровно восемь готовых тезисов карточки для будущей генеративной
   модели: стадия, имя, услуга, мастер, окна, скидка, замена мастера, канал.
   Модель получит только эти тезисы и не будет придумывать скидку, процент,
   новые окна, других мастеров или причины увольнения.
2. Собрать детерминированный (без модели) готовый текст сообщения — тёплый,
   персональный, продающий без давления, с понятной выгодой, 1–2 смайликами и
   вопросом «Подойдёт?». Это безопасный fallback: полноценный продающий текст
   сгенерирует ИИ на следующем отдельном этапе.

Правила жёсткие: скидка, процент, окна и мастера берутся только из готовых
данных (рекомендация `dashboard/discount_policy.py` и тезисы
`dashboard/call_script.py`); при смене мастера — строго «Ранее вы посещали
[старый]. Предлагаем записаться к [новый].», без замены — нейтральная
формулировка без сравнения мастеров. Ссылка на онлайн-запись и адрес филиала
берутся из настроек проекта `config/branches/<company_id>.yaml`
(`dashboard/branch_config.py`) и идут отдельными строками: «Записаться онлайн:
https://…» обычным URL и «Адрес: …»; при пустом адресе — «Адрес: уточняется».
Запрещённых фраз («успевайте записаться»,
«ждём вас» без контекста, «срочная запись», «последний шанс») нет.

Модуль ничего не отправляет и не меняет записи YCLIENTS: сеть, файлы и
генеративная модель не задействованы.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from dashboard.branch_config import BranchConfig, load_branch_config
from dashboard.call_script import (
    CHANNEL_CALL,
    CHANNEL_TELEGRAM,
    CHANNEL_TITLES,
    MAX_VARIANTS,
    WINDOWS_PREFIX,
    available_time_line,
    card_direction,
    contains_pressure_phrases,
    first_name,
    greeting_line,
    short_service_name,
    same_staff,
    windows_prefix,
)
from dashboard.who_to_invite import (
    STAGE_AHEAD,
    STAGE_COLD,
    STAGE_HOT,
    STAGE_UNKNOWN,
    STAGE_WARM,
    message_start_threshold,
)
from dashboard.window_label import message_label

if TYPE_CHECKING:  # pragma: no cover - только для подсказок типов
    from dashboard.discount_policy import DiscountRecommendation

DEFAULT_CHANNEL = CHANNEL_CALL

# Ровно восемь тезисов в фиксированном порядке. Модель получает только их.
THESIS_FIELDS: tuple[str, ...] = (
    "stage",
    "name",
    "service",
    "master",
    "windows",
    "discount",
    "replacement",
    "channel",
)

# Фразы, которые запрещены в готовом тексте (любое давление на клиента).
FORBIDDEN_PHRASES: tuple[str, ...] = (
    "успевайте записаться",
    "срочная запись",
    "последний шанс",
    "порадуем вашу причёску",
    "самое время вернуться к уходу",
)
# «ждём вас» запрещено без контекста: разрешаем только в связке с временем/делом
# визита, иначе это шаблонный призыв. Проверяется отдельно (смотри
# `_has_bare_waiting_phrase`).
BARE_WAITING_PHRASE = "ждём вас"
WAITING_CONTEXT_MARKERS = ("на", "подойдёт", "приходите")

STAGE_EMOJI = {
    STAGE_HOT: "🙂",
    STAGE_WARM: "🌷",
    STAGE_COLD: "🌷",
    STAGE_AHEAD: "🙂",
    STAGE_UNKNOWN: "🙂",
}
CLOSING_EMOJI = "😊"

# Зачины по направлению и стадии: короткие, разные, без давления.
CLOSING_QUESTION = "Подойдёт?"

REPLACEMENT_PREFIXES = ("Ранее вы посещали", "Предлагаем удобные варианты")
NAME_PREFIX = "Клиент: "


class AdminTaskError(Exception):
    """Не удалось собрать тезисы или готовый текст задачи."""


@dataclass(frozen=True)
class AdminTaskTheses:
    """Восемь готовых тезисов для модели; ничего не придумывается."""

    stage: str
    name: str
    service: str
    master: str
    windows: tuple[str, ...]
    discount: str
    replacement: str
    channel: str
    # Не тезис: направление для выбора зачина берётся из услуг и категории.
    direction: str = ""
    # Не тезис: подходящих мастеров несколько — «Мастер: N» не печатается,
    # чтобы строка не противоречила вариантам с другими мастерами.
    single_master: bool = True

    def as_dict(self) -> dict[str, Any]:
        """Ровно восемь тезисов и ничего сверх них."""
        return {
            "stage": self.stage,
            "name": self.name,
            "service": self.service,
            "master": self.master,
            "windows": list(self.windows),
            "discount": self.discount,
            "replacement": self.replacement,
            "channel": self.channel,
        }

    def to_prompt_lines(self) -> tuple[str, ...]:
        """Готовые тезисы для промпта модели: подписанные строки."""
        return (
            f"Стадия: {self.stage}",
            f"Имя: {self.name}",
            f"Услуга: {self.service}",
            f"Мастер: {self.master}",
            "Окна: " + ("; ".join(self.windows) if self.windows else "нет"),
            f"Скидка: {self.discount}",
            f"Замена мастера: {self.replacement or 'нет'}",
            f"Канал: {CHANNEL_TITLES[self.channel]}",
        )


@dataclass(frozen=True)
class AdminTaskMessage:
    """Готовый fallback-текст сообщения и тезисы, из которых он собран."""

    theses: AdminTaskTheses
    body: tuple[str, ...]
    status: str = "draft"
    # Готовые данные филиала: ссылка на онлайн-запись и адрес.
    online_booking_url: str = ""
    address: str = ""

    @property
    def text(self) -> str:
        return "\n".join(self.body)

    @property
    def emoji_count(self) -> int:
        return sum(1 for character in self.text if _is_emoji(character))

    @property
    def has_question(self) -> bool:
        return CLOSING_QUESTION in self.text

    @property
    def is_sent(self) -> bool:
        return False


@dataclass(frozen=True)
class AdminTask:
    """Задача администратору для карточки клиента.

    Поле `discount`, `discount_reason` и `windows` — готовые данные карточки и
    рекомендации; текст (`message`) собран только из тезисов.
    """

    client_key: str
    client_name: str
    stage: str
    stage_title: str
    service: str
    master: str
    windows: tuple[str, ...]
    discount: str
    discount_reason: str
    replacement: str
    channel: str
    message: AdminTaskMessage

    @property
    def channel_title(self) -> str:
        return CHANNEL_TITLES[self.channel]

    @property
    def text(self) -> str:
        return self.message.text

    def as_dict(self) -> dict[str, Any]:
        return {
            "client": self.client_name or self.client_key,
            "stage": self.stage_title or self.stage,
            "service": self.service,
            "master": self.master,
            "windows": list(self.windows),
            "discount": self.discount,
            "reason": self.discount_reason,
            "replacement": self.replacement,
            "channel": self.channel,
            "message": self.text,
            "online_booking_url": self.message.online_booking_url,
            "address": self.message.address,
            "sent": False,
        }


def _is_emoji(character: str) -> bool:
    code = ord(character)
    return 0x1F300 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF


def _has_bare_waiting_phrase(text: str) -> bool:
    """«ждём вас» без контекста времени/визита — запрещено."""
    lowered = text.casefold()
    start = 0
    while True:
        index = lowered.find(BARE_WAITING_PHRASE, start)
        if index < 0:
            return False
        tail = lowered[index + len(BARE_WAITING_PHRASE):index + len(BARE_WAITING_PHRASE) + 20]
        if not any(marker in tail for marker in WAITING_CONTEXT_MARKERS):
            return True
        start = index + len(BARE_WAITING_PHRASE)


def contains_forbidden_phrases(text: str) -> tuple[str, ...]:
    """Вернуть найденные запрещённые фразы (пусто — текст безопасен)."""
    lowered = text.casefold()
    found = [phrase for phrase in FORBIDDEN_PHRASES if phrase in lowered]
    if _has_bare_waiting_phrase(text):
        found.append(BARE_WAITING_PHRASE)
    return tuple(found)


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _window_variants(
    client: Mapping[str, Any],
    card: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> list[tuple[datetime, str, str]]:
    """Окна одного направления: основное и варианты, не больше трёх.

    Основное окно повторно не ищется, а прошедшее время и время раньше
    разрешённого (сегодня до 12:00, завтра и послезавтра до 10:00) в задачу
    администратору не попадают. Возвращаются тройки «начало, ID мастера,
    полное имя мастера».
    """
    category = str(client.get("category") or "").strip()
    found: list[tuple[datetime, str, str]] = []
    main_start = _as_datetime(card.get("start"))
    if main_start is not None:
        found.append(
            (
                main_start,
                str(card.get("staff_id") or "").strip(),
                str(card.get("staff_name") or "").strip(),
            )
        )
    for alternative in client.get("alternatives") or ():
        alternative_category = str(alternative.get("category") or category).strip()
        if category and alternative_category != category:
            continue
        start = _as_datetime(alternative.get("start"))
        if start is None:
            continue
        staff_id = str(alternative.get("staff_id") or "").strip()
        staff_name = str(alternative.get("staff_name") or "").strip()
        if any(
            start == item_start and staff_name == item_name
            for item_start, _item_id, item_name in found
        ):
            continue
        found.append((start, staff_id, staff_name))
    if now is not None:
        found = [
            (start, staff_id, staff_name)
            for start, staff_id, staff_name in found
            if start >= message_start_threshold(now, start.date())
        ]
    if found:
        # Основное окно остаётся первым, варианты идут по времени.
        found = [
            found[0],
            *sorted(found[1:], key=lambda item: (item[0], item[2], item[1])),
        ]
    return found[:MAX_VARIANTS]


def _format_window(
    start: datetime,
    staff_id: str,
    staff_name: str,
    *,
    main_staff_id: str = "",
    main_staff_name: str = "",
) -> str:
    """Окно варианта: «03.12 в 16:45 — Айя Акбарали».

    У окна основного мастера пишется только время; у окна другого мастера —
    « — <полное имя>». Имя мастера не нормализуется и не склоняется.
    """
    text = message_label(start)
    if staff_name and not same_staff(
        staff_id, staff_name, main_staff_id, main_staff_name
    ):
        text += f" — {staff_name}"
    return text


def _theses_from_data(
    client: Mapping[str, Any],
    card: Mapping[str, Any],
    recommendation: "DiscountRecommendation",
    *,
    channel: str,
    now: datetime | None = None,
) -> AdminTaskTheses:
    stage = str(client.get("stage") or STAGE_UNKNOWN)
    name = first_name(client.get("client_name"))
    category = str(client.get("category") or "").strip()
    service = short_service_name(client) or category
    master = str(card.get("staff_name") or "").strip()
    main_staff_id = str(card.get("staff_id") or "").strip()
    variants = _window_variants(client, card, now=now)
    # Мастеров несколько — у чужих окон пишется полное имя, а строка
    # «Мастер: N» не печатается, чтобы не противоречить вариантам.
    has_other = any(
        not same_staff(staff_id, staff_name, main_staff_id, master)
        for _start, staff_id, staff_name in variants
    )
    single_master = bool(master) and not has_other
    windows = tuple(
        _format_window(
            start,
            staff_id,
            staff_name,
            main_staff_id=main_staff_id,
            main_staff_name=master,
        )
        for start, staff_id, staff_name in variants
    )
    # Единый точный процент: «10%» или «без скидки», диапазона не бывает.
    discount = recommendation.percent_text
    replacement = _replacement_sentence(client, card)
    return AdminTaskTheses(
        stage=stage,
        name=name,
        service=service,
        master=master,
        windows=windows,
        discount=discount,
        replacement=replacement,
        channel=channel,
        direction=card_direction(client, card),
        single_master=single_master,
    )


def _specialization(
    replacement: Mapping[str, Any],
    card: Mapping[str, Any],
) -> str:
    for key in ("specialization", "specializations", "direction"):
        value = replacement.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)):
            for item in value:
                if str(item).strip():
                    return str(item).strip()
    staff_name = str(replacement.get("replacement_master") or "").strip()
    mapping = card.get("staff_specializations")
    if staff_name and isinstance(mapping, Mapping):
        value = mapping.get(staff_name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _replacement_sentence(
    client: Mapping[str, Any],
    card: Mapping[str, Any],
) -> str:
    """Строго «Ранее вы посещали [старый]. Предлагаем записаться к [новый].».

    Без подтверждённой замены — пустая строка: нейтральная формулировка
    добавляется сборщиком текста без сравнения мастеров. Имена мастеров —
    как в YCLIENTS: без падежей и без отбрасывания фамилии.
    """
    if not client.get("replacement_required"):
        return ""
    former = str(client.get("former_master") or "").strip()
    chosen: Mapping[str, Any] | None = None
    for replacement in card.get("replacements") or ():
        if str(replacement.get("former_master") or "").strip() == former:
            if replacement.get("has_replacement"):
                chosen = replacement
            break
    if chosen is None:
        return ""
    new_master = str(chosen.get("replacement_master") or "").strip()
    if not new_master:
        return ""
    first = f"Ранее вы посещали {former}. " if former else ""
    return f"{first}Предлагаем записаться к {new_master}."


def _windows_line(theses: AdminTaskTheses, *, prefix: str = WINDOWS_PREFIX) -> str:
    if not theses.windows:
        return ""
    if len(theses.windows) == 1:
        return f"Удобное время: {theses.windows[0]}."
    return (
        prefix
        + ", ".join(theses.windows[:-1])
        + " или "
        + theses.windows[-1]
        + "."
    )


def _discount_line(theses: AdminTaskTheses, discount_sentence: str) -> str:
    # Скидка только из тезисов: пустая строка — про скидку не говорим.
    if not theses.discount:
        return ""
    return discount_sentence

def _greeting(theses: AdminTaskTheses) -> str:
    emoji = STAGE_EMOJI.get(theses.stage, STAGE_EMOJI[STAGE_UNKNOWN])
    greeting = greeting_line(theses.name or None, theses.direction, theses.stage)
    return f"{greeting} {emoji}"


def build_message(
    theses: AdminTaskTheses,
    *,
    discount_sentence: str = "",
    branch: BranchConfig | None = None,
) -> AdminTaskMessage:
    """Готовый fallback-текст строго из тезисов. Ничего не придумывает.

    Ссылка на онлайн-запись и адрес филиала берутся из готовых настроек и идут
    отдельными строками: ссылка — обычным URL, адрес — «Адрес: …» или
    «Адрес: уточняется», если в конфигурации адреса нет.
    """
    parts: list[str] = [_greeting(theses)]
    if theses.replacement:
        parts.append(theses.replacement)
    # Вариант фразы и заголовок окон зависят только от клиента: текст стабилен.
    seed = theses.name or theses.service or theses.stage
    windows_line = _windows_line(theses, prefix=windows_prefix(seed))
    # «Мастер: N» только когда мастер один: иначе строка противоречит вариантам.
    master_line = (
        f"Мастер: {theses.master}."
        if windows_line and theses.master and theses.single_master
        else ""
    )
    if windows_line:
        # Свободное время — отдельной строкой, окна — следующей.
        parts.append(available_time_line(seed))
        parts.append(windows_line)
        if master_line:
            parts.append(master_line)
    discount_line = _discount_line(theses, discount_sentence)
    if discount_line:
        parts.append(discount_line)
    branch = branch or load_branch_config()
    parts.extend(branch.contact_lines)
    parts.append(f"{CLOSING_QUESTION} {CLOSING_EMOJI}")
    message = AdminTaskMessage(
        theses=theses,
        body=tuple(part for part in parts if part),
        online_booking_url=branch.url,
        address=branch.address,
    )
    forbidden = contains_forbidden_phrases(message.text)
    if forbidden:  # pragma: no cover - защита от регресса формулировок
        raise AdminTaskError(
            "Готовый текст содержит запрещённые фразы: " + ", ".join(forbidden)
        )
    pressure = contains_pressure_phrases(message.text)
    if pressure:  # pragma: no cover - защита от регресса формулировок
        raise AdminTaskError(
            "Готовый текст содержит фразы давления: " + ", ".join(pressure)
        )
    return message


def build_admin_task(
    client: Mapping[str, Any],
    card: Mapping[str, Any],
    recommendation: "DiscountRecommendation",
    *,
    channel: str = DEFAULT_CHANNEL,
    branch: BranchConfig | None = None,
    company_id: str = "78021",
    now: datetime | None = None,
) -> AdminTask:
    """Собрать задачу администратору: тезисы и готовый текст.

    Ничего не отправляет, не пишет файлы и не меняет записи YCLIENTS.
    ``now`` запрещает прошедшее время в окнах сообщения.
    """
    if channel not in CHANNEL_TITLES:
        raise AdminTaskError(f"Неизвестный канал связи: {channel}")
    theses = _theses_from_data(
        client, card, recommendation, channel=channel, now=now
    )
    branch = branch or load_branch_config(company_id)
    message = build_message(
        theses, discount_sentence=recommendation.visit_sentence, branch=branch
    )
    return AdminTask(
        client_key=str(client.get("client_key") or ""),
        client_name=str(client.get("client_name") or "").strip(),
        stage=str(client.get("stage") or STAGE_UNKNOWN),
        stage_title=str(client.get("stage_title") or client.get("stage") or "").strip(),
        service=theses.service,
        master=theses.master,
        windows=theses.windows,
        discount=recommendation.percent_text,
        discount_reason=str(recommendation.reason),
        replacement=theses.replacement,
        channel=channel,
        message=message,
    )
