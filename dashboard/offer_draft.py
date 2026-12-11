"""Черновик персонального предложения из готовой рекомендации и тезисов.

Генеративной модели на этом этапе нет: текст собирается детерминированно из
тезисов `dashboard/call_script.py` и рекомендации `dashboard/discount_policy.py`.
Скидку черновик не выбирает: процент и формулировку берёт только из
рекомендации, а при нулевой скидке про скидку не говорится вовсе. Новые окна,
мастера, причины смены мастера и медицинские советы не придумываются.

Строгий шаблон предложения: имя клиента и зачин по направлению услуги (зачин —
только один из готовых вариантов `DIRECTION_OPENERS`), окна из тезисов, мастер,
точная скидка из рекомендации, ссылка на онлайн-запись и адрес филиала. Ссылка
и адрес берутся из настроек проекта `config/branches/<company_id>.yaml`
(`dashboard/branch_config.py`): ссылка пишется обычным URL, адрес — отдельной
строкой, а при пустом адресе показывается «Адрес: уточняется».

Черновик ничего не отправляет и не меняет записи YCLIENTS: результат помечен
«Черновик, не отправлено» и живёт только на экране. Канал (`call`, `whatsapp`,
`telegram`) хранится в данных, отправка не реализована.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from dashboard.branch_config import BranchConfig, load_branch_config
from dashboard.call_script import (
    CHANNEL_CALL,
    CHANNEL_TELEGRAM,
    CHANNEL_TITLES,
    CHANNEL_WHATSAPP,
    CallScript,
    available_time_line,
    build_call_script,
    contains_pressure_phrases,
    greeting_line,
    windows_prefix,
)
from dashboard.discount_policy import (
    DiscountRecommendation,
    recommendation_for_card,
)
from dashboard.who_to_invite import (
    STAGE_AHEAD,
    STAGE_COLD,
    STAGE_HOT,
    STAGE_UNKNOWN,
    STAGE_WARM,
)

CHANNEL_CHOICES: tuple[tuple[str, str], ...] = (
    (CHANNEL_CALL, "Звонок"),
    (CHANNEL_WHATSAPP, "WhatsApp"),
    (CHANNEL_TELEGRAM, "Telegram"),
)
DEFAULT_CHANNEL = CHANNEL_CALL

DRAFT_MARKER = "Черновик, не отправлено"
DRAFT_STATUS = "draft"

# Один-два смайлика: по одному в приветствии и в вопросе, без «гирлянд».
STAGE_EMOJI = {
    STAGE_HOT: "🙂",
    STAGE_WARM: "🙂",
    STAGE_COLD: "🌷",
    STAGE_AHEAD: "🙂",
    STAGE_UNKNOWN: "🙂",
}
CLOSING_EMOJI = "😊"

CLOSING_LINE = "Подойдёт? Если нет — подберём другое время"

# Префиксы тезисов, из которых собирается тело черновика.
NAME_PREFIX = "Клиент: "
SERVICE_PREFIX = "Услуга: "
REPLACEMENT_PREFIXES = ("Ранее вы посещали", "Предлагаем удобные варианты")
VARIANTS_PREFIX = "Варианты: "


class OfferDraftError(Exception):
    """Не удалось собрать черновик предложения."""


@dataclass(frozen=True)
class OfferDraft:
    """Черновик предложения: канал, тело, скидка и её причина."""

    channel: str
    stage: str
    body: tuple[str, ...]
    discount_text: str
    discount_reason: str
    status: str = DRAFT_STATUS
    # Готовые данные филиала: ссылка на онлайн-запись и адрес.
    online_booking_url: str = ""
    address: str = ""

    @property
    def marker(self) -> str:
        return DRAFT_MARKER

    @property
    def channel_title(self) -> str:
        return CHANNEL_TITLES[self.channel]

    @property
    def text(self) -> str:
        """Помеченный текст: черновик нельзя спутать с отправленным."""
        return "\n".join((self.marker, *self.body))

    @property
    def is_sent(self) -> bool:
        return False

    @property
    def emoji_count(self) -> int:
        return sum(1 for character in "".join(self.body) if _is_emoji(character))

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "marker": self.marker,
            "channel": self.channel,
            "channel_title": self.channel_title,
            "stage": self.stage,
            "discount": self.discount_text,
            "discount_reason": self.discount_reason,
            "body": list(self.body),
            "online_booking_url": self.online_booking_url,
            "address": self.address,
            "sent": self.is_sent,
        }


def _is_emoji(character: str) -> bool:
    code = ord(character)
    return 0x1F300 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF


def _name_and_service(theses: tuple[str, ...]) -> tuple[str, str]:
    """Имя и услуга из тезисов; имени может не быть (логин или пусто)."""
    name = ""
    service = ""
    for line in theses:
        if not name and line.startswith(NAME_PREFIX):
            text = line[len(NAME_PREFIX):].split(" — ", 1)[0].strip().rstrip(".")
            name = text
        elif not service and line.startswith(SERVICE_PREFIX):
            service = line[len(SERVICE_PREFIX):].strip().rstrip(".")
    return name, service


def _greeting_line(
    theses: tuple[str, ...],
    stage: str,
    direction: str = "",
) -> str:
    emoji = STAGE_EMOJI.get(stage, STAGE_EMOJI[STAGE_UNKNOWN])
    name, _ = _name_and_service(theses)
    greeting = greeting_line(name or None, direction, stage)
    return f"{greeting} {emoji}"


def _time_line(theses: tuple[str, ...], *, prefix: str = VARIANTS_PREFIX) -> str:
    """Варианты окон из тезисов; услуга уже названа в зачине.

    При одном окне заголовок единственного числа — как в задаче администратору,
    поэтому тексты совпадают дословно. Несколько окон всегда разделены « или ».
    """
    for line in theses:
        if VARIANTS_PREFIX not in line:
            continue
        text = line.split(VARIANTS_PREFIX, 1)[1].strip().rstrip(".")
        if not text:
            return ""
        if " или " not in text:
            return f"Удобное время: {text}."
        return f"{prefix}{text}."
    return ""


def _replacement_line(theses: tuple[str, ...]) -> str:
    for line in theses:
        if any(line.startswith(prefix) for prefix in REPLACEMENT_PREFIXES):
            return line
    return ""


def _discount_line(recommendation: DiscountRecommendation) -> str:
    # Текст скидки — единый, из политики: черновик его не придумывает.
    return recommendation.visit_sentence


def build_offer_draft(
    recommendation: DiscountRecommendation,
    *,
    channel: str = DEFAULT_CHANNEL,
    script: CallScript | None = None,
    branch: BranchConfig | None = None,
    company_id: str = "78021",
) -> OfferDraft:
    """Собрать черновик из готовой рекомендации. Ничего не отправляет.

    Прошедшее время в черновик не попадает: тезисы собраны
    `build_call_script(..., now=...)` из `build_script_and_draft`, поэтому
    окна раньше разрешённого начала дня сюда не доходят.
    """
    if channel not in CHANNEL_TITLES:
        raise OfferDraftError(f"Неизвестный канал связи: {channel}")
    theses = script.lines if script is not None else recommendation.theses
    if not theses:
        raise OfferDraftError("Нет тезисов: черновик собирать не из чего.")
    branch = branch or load_branch_config(company_id)
    name, service = _name_and_service(tuple(theses))
    # Тот же seed, что и в задаче администратору: тексты совпадают дословно.
    seed = name or service or recommendation.stage
    time_line = _time_line(tuple(theses), prefix=windows_prefix(seed))
    body_parts = [
        _greeting_line(
            tuple(theses),
            recommendation.stage,
            direction=(
                getattr(script, "direction", "")
                if script is not None
                else recommendation.direction
            ),
        ),
        _replacement_line(tuple(theses)),
        # Свободное время — отдельной строкой, окна — следующей.
        available_time_line(seed) if time_line else "",
        time_line,
        _discount_line(recommendation),
        # Ссылка и адрес — готовые данные настроек, отдельными строками.
        branch.online_booking_line,
        branch.address_line,
        f"{CLOSING_LINE} {CLOSING_EMOJI}",
    ]
    body = tuple(part for part in body_parts if part)
    pressure = contains_pressure_phrases("\n".join(body))
    if pressure:  # pragma: no cover - защита от регресса формулировок
        raise OfferDraftError(
            "Черновик содержит фразы давления: " + ", ".join(pressure)
        )
    return OfferDraft(
        channel=channel,
        stage=recommendation.stage,
        body=body,
        discount_text=recommendation.client_text,
        discount_reason=recommendation.reason,
        online_booking_url=branch.url,
        address=branch.address,
    )


def build_script_and_draft(
    *,
    rules: Any,
    client: Mapping[str, Any],
    card: Mapping[str, Any],
    channel: str = DEFAULT_CHANNEL,
    window_day: Any = None,
    today: Any = None,
    load_percent: float | None = None,
    branch: BranchConfig | None = None,
    company_id: str = "78021",
    now: Any = None,
) -> tuple[DiscountRecommendation, OfferDraft]:
    """Тезисы, рекомендация и черновик за один вызов: только локально.

    ``now`` передаётся в сценарий: прошедшее время и время раньше
    разрешённого начала дня в тезисы и черновик не попадают.
    """
    script = build_call_script(client, card, now=now)
    recommendation = recommendation_for_card(
        rules=rules,
        client=client,
        card=card,
        window_day=window_day,
        today=today,
        load_percent=load_percent,
    )
    return recommendation, build_offer_draft(
        recommendation,
        channel=channel,
        script=script,
        branch=branch,
        company_id=company_id,
    )
