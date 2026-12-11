"""Подсказка администратору и сообщение клиенту — только из готовых данных.

Модуль ничего не придумывает: тексты собираются **существующими**
генераторами

* `admin_task.build_admin_task` — «Задача администратору» и готовый текст;
* `call_script.build_call_script` — короткие тезисы контакта;
* `offer_draft.build_offer_draft` — черновик предложения.

Своего текста сообщения клиенту здесь нет (правило 0.8).

Сообщение и подсказка создаются **только** при наличии всех пяти элементов:
клиент, услуга, мастер, дата и конкретное время. Если окно не найдено —
кандидат остаётся в очереди (`stage='без окна'`), но текст не собирается.

Тип предложения (`offer_type`) выводится из кандидата и показывается
администратору: возврат, напоминание, доп. услуга, кросс-зальное
предложение.

Сеть не вызывается, файлы не читаются и не пишутся, отметки и результаты
звонка не создаются (правило 0.13).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Mapping

from dashboard.admin_task import AdminTask, AdminTaskError, build_admin_task
from dashboard.branch_config import BranchConfig, load_branch_config
from dashboard.call_script import (
    CallScript,
    CallScriptError,
    build_call_script,
)
from dashboard.candidate_queue import (
    OFFER_CROSS_HALL,
    OFFER_EXTRA,
    OFFER_REMINDER,
    OFFER_RETURN,
    Candidate,
)
from dashboard.discount_policy import (
    DiscountPolicyError,
    DiscountRecommendation,
    DiscountRules,
    recommendation_for_card,
)
from dashboard.final_slot import FinalSlot, SlotDecision
from dashboard.offer_draft import OfferDraft, OfferDraftError, build_offer_draft

# Состояния подсказки — их видит администратор.
STATUS_READY = "готово к показу"
STATUS_NO_SLOT = "нет окна: сообщение не формируется"
STATUS_CLARIFICATION = "требует уточнения"
STATUS_UNSUPPORTED = "нет данных для текста"

MISSING_ELEMENTS_TEXT = (
    "Сообщение не формируется: нужны клиент, услуга, мастер, дата "
    "и конкретное время."
)

OFFER_TYPE_TITLES = {
    OFFER_RETURN: "возврат",
    OFFER_REMINDER: "напоминание",
    OFFER_EXTRA: "доп. услуга",
    OFFER_CROSS_HALL: "кросс-зальное предложение",
}


class HintError(Exception):
    """Подсказку собрать нельзя: нет обязательных данных."""


@dataclass(frozen=True)
class Hint:
    """Подсказка администратору по одному кандидату.

    Поля ``client_label``, ``master``, ``service``, ``when``, ``offer_type``
    и ``reason`` — то, что администратор видит строками. Тексты
    (``task_text``, ``call_script``, ``draft_text``, ``discount``) взяты
    из существующих генераторов без изменений.
    """

    client_key: str
    client_name: str
    client_label: str
    category: str
    offer_type: str
    offer_type_title: str
    reason: str
    master: str
    service: str
    day: date
    when: str
    status: str
    slot_reason: str = ""
    task: AdminTask | None = None
    script: CallScript | None = None
    draft: OfferDraft | None = None
    recommendation: DiscountRecommendation | None = None
    slot: FinalSlot | None = None
    alternatives: tuple[FinalSlot, ...] = ()

    @property
    def has_slot(self) -> bool:
        return self.slot is not None

    @property
    def ready(self) -> bool:
        return self.status == STATUS_READY

    @property
    def task_text(self) -> str:
        return self.task.text if self.task is not None else ""

    @property
    def call_script(self) -> str:
        return self.script.text if self.script is not None else ""

    @property
    def draft_text(self) -> str:
        return self.draft.text if self.draft is not None else ""

    @property
    def discount(self) -> str:
        return self.task.discount if self.task is not None else ""

    @property
    def when_text(self) -> str:
        return self.when

    def as_row(self) -> dict[str, Any]:
        """Строка для таблицы: только то, что видит администратор."""
        return {
            "Клиент": self.client_label,
            "Мастер": self.master or "—",
            "Услуга": self.service or "—",
            "Когда": self.when or "—",
            "Тип предложения": self.offer_type_title,
            "Направление": self.category,
            "Причина": self.reason or "—",
            "Скидка": self.discount or "—",
            "Состояние": self.status,
        }

@dataclass(frozen=True)
class HintSet:
    """Все подсказки и то, что не удалось показать."""

    company_id: str
    hints: tuple[Hint, ...] = ()
    skipped: tuple[dict[str, Any], ...] = ()
    notices: tuple[str, ...] = ()

    @property
    def ready_hints(self) -> tuple[Hint, ...]:
        return tuple(item for item in self.hints if item.ready)

    @property
    def without_slot(self) -> tuple[Hint, ...]:
        return tuple(item for item in self.hints if not item.has_slot)


def _client_payload(candidate: Candidate) -> dict[str, Any]:
    """Словарь клиента в формате существующих генераторов."""
    return {
        "client_key": candidate.client_key,
        "client_name": candidate.client_name,
        "category": candidate.category,
        "stage": candidate.stage,
        "stage_title": candidate.stage,
        "priority": candidate.priority,
        "priority_title": candidate.priority_title,
        "reason": candidate.reason,
        "services": list(candidate.service_names),
        "personal": candidate.personal,
        "replacement_required": candidate.replacement_required,
        "former_master": candidate.former_master,
        "alternatives": [],
    }


def _card_payload(
    candidate: Candidate,
    slot: FinalSlot,
) -> dict[str, Any]:
    """Словарь окна в формате существующих генераторов."""
    start = slot.start
    return {
        "staff_id": candidate.staff_id,
        "staff_name": candidate.staff_name or slot.staff_name,
        "start": start,
        "end": slot.end,
        "duration_minutes": slot.duration_minutes,
        "categories": [candidate.category],
        "normative_minutes": slot.normative_minutes,
        "free_minutes": slot.duration_minutes,
        "available_minutes": slot.duration_minutes,
        "replacements": [],
        "staff_specializations": {},
    }


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def build_hint(
    decision: SlotDecision,
    *,
    rules: DiscountRules | None = None,
    branch: BranchConfig | None = None,
    company_id: str = "",
    channel: str = "call",
    today: date | None = None,
    load_percent: float | None = None,
) -> Hint:
    """Собрать подсказку по решению финального шага.

    Без окна текст не создаётся: возвращается подсказка со статусом
    `STATUS_NO_SLOT`, где видны клиент, мастер, услуга и причина.
    """
    candidate = decision.candidate
    offer_title = OFFER_TYPE_TITLES.get(
        candidate.offer_type, candidate.offer_type
    )
    service = _clean(
        ", ".join(candidate.service_names) or candidate.category
    )
    master = _clean(candidate.staff_name)
    day = candidate.day

    if decision.slot is None:
        return Hint(
            client_key=candidate.client_key,
            client_name=candidate.client_name,
            client_label=_client_label(candidate),
            category=candidate.category,
            offer_type=candidate.offer_type,
            offer_type_title=offer_title,
            reason=candidate.reason,
            master=master,
            service=service,
            day=day,
            when="",
            status=(
                STATUS_CLARIFICATION
                if decision.needs_clarification
                else STATUS_NO_SLOT
            ),
            slot_reason=decision.reason,
            alternatives=decision.alternatives,
        )

    slot = decision.slot
    when = f"{slot.start:%d.%m.%Y %H:%M}–{slot.end:%H:%M}"

    # Пять обязательных элементов на месте — можно собирать тексты.
    if not (
        _clean(candidate.client_name) or candidate.client_key
    ) or not service or not master or not when:
        return Hint(
            client_key=candidate.client_key,
            client_name=candidate.client_name,
            client_label=_client_label(candidate),
            category=candidate.category,
            offer_type=candidate.offer_type,
            offer_type_title=offer_title,
            reason=candidate.reason,
            master=master,
            service=service,
            day=day,
            when=when,
            status=STATUS_UNSUPPORTED,
            slot=slot,
            alternatives=decision.alternatives,
        )

    client = _client_payload(candidate)
    card = _card_payload(candidate, slot)
    resolved_branch = branch or load_branch_config(company_id)
    moment = today or day

    task: AdminTask | None = None
    script: CallScript | None = None
    draft: OfferDraft | None = None
    recommendation: DiscountRecommendation | None = None

    try:
        if rules is not None:
            recommendation = recommendation_for_card(
                rules=rules,
                client=client,
                card=card,
                window_day=day,
                today=moment,
                load_percent=load_percent,
            )
            task = build_admin_task(
                client,
                card,
                recommendation,
                channel=channel,
                branch=resolved_branch,
                company_id=company_id or "78021",
            )
            draft = build_offer_draft(
                recommendation,
                channel=channel,
                branch=resolved_branch,
                company_id=company_id or "78021",
            )
        script = build_call_script(client, card, channel=channel)
    except (AdminTaskError, CallScriptError, OfferDraftError, DiscountPolicyError):
        # Готовые генераторы отказались — подсказка остаётся без текста,
        # но клиент, мастер, услуга и время видны.
        return Hint(
            client_key=candidate.client_key,
            client_name=candidate.client_name,
            client_label=_client_label(candidate),
            category=candidate.category,
            offer_type=candidate.offer_type,
            offer_type_title=offer_title,
            reason=candidate.reason,
            master=master,
            service=service,
            day=day,
            when=when,
            status=STATUS_UNSUPPORTED,
            script=script,
            slot=slot,
            alternatives=decision.alternatives,
        )

    return Hint(
        client_key=candidate.client_key,
        client_name=candidate.client_name,
        client_label=_client_label(candidate),
        category=candidate.category,
        offer_type=candidate.offer_type,
        offer_type_title=offer_title,
        reason=candidate.reason,
        master=master,
        service=service,
        day=day,
        when=when,
        status=STATUS_READY,
        task=task,
        script=script,
        draft=draft,
        recommendation=recommendation,
        slot=slot,
        alternatives=decision.alternatives,
    )


def _client_label(candidate: Candidate) -> str:
    """Подпись клиента: имя, иначе ключ. Без телефона и лишних данных."""
    name = _clean(candidate.client_name)
    if name:
        return name
    return f"клиент {candidate.client_key}"


def build_hint_set(
    decisions: Iterable[SlotDecision],
    *,
    rules: DiscountRules | None = None,
    branch: BranchConfig | None = None,
    company_id: str = "",
    channel: str = "call",
    today: date | None = None,
    load_percents: Mapping[tuple[str, date], float | None] | None = None,
    notices: Iterable[str] = (),
) -> HintSet:
    """Подсказки по всем решениям финального шага.

    ``load_percents`` — загрузка мастера из Stage 1 в формате
    ``(staff_id, day) → процент``; нужна только рекомендации скидки.
    """
    result: list[Hint] = []
    loads = dict(load_percents or {})
    notice_list = [*notices]
    for decision in decisions:
        candidate = decision.candidate
        result.append(
            build_hint(
                decision,
                rules=rules,
                branch=branch,
                company_id=company_id,
                channel=channel,
                today=today,
                load_percent=loads.get(
                    (str(candidate.staff_id), candidate.day)
                ),
            )
        )
    skipped = tuple(
        {
            "Клиент": item.client_label,
            "Мастер": item.master or "—",
            "Услуга": item.service or "—",
            "Тип предложения": item.offer_type_title,
            "Причина": item.reason or "—",
            "Состояние": item.status,
        }
        for item in result
        if not item.ready
    )
    if skipped:
        notice_list.append(MISSING_ELEMENTS_TEXT)
    return HintSet(
        company_id=str(company_id),
        hints=tuple(result),
        skipped=skipped,
        notices=tuple(dict.fromkeys(notice_list)),
    )


def hint_rows(hints: Iterable[Hint]) -> list[dict[str, Any]]:
    """Строки для показа: только готовые подсказки."""
    return [item.as_row() for item in hints if item.ready]
