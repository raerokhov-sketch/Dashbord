"""Единая политика скидок: проценты, причины и клиентские тексты.

Это единственное место, где выбирается скидка. Стадия клиента — главный
фильтр; процент всегда один и точный:

* горячий клиент — 0% всегда;
* тёплый клиент — 10% только при окне ровно на сегодня и загрузке мастера
  не больше 70%; при загрузке больше 70%, неизвестной загрузке и окне завтра
  или позже — 0%;
* холодный клиент — по загрузке мастера: больше 70% — 0%, от 30% до 70%
  включительно — 15%, меньше 30% — 20%;
* окно в прошлом — скидка не рассчитывается: 0% и причина «окно уже прошло».

Диапазонов процента нет нигде: настройки с диапазоном вроде «20-25»
отвергаются при чтении (`DiscountPolicyError`), а `percent_text`,
`client_text` и `visit_sentence` отдают только точный процент или
«без скидки». `assert_no_discount_range` остаётся последней проверкой готовой
строки.

Здесь же чтение правил из настроек `config/discount_rules.json` и переменных
окружения `DISCOUNT_*` (проценты меняются без правки кода) и расчёт загрузки
мастера по готовой строке загрузки дня.

Модуль ничего не отправляет и не меняет записи YCLIENTS: он только возвращает
готовую рекомендацию — стадию, точный процент, причину и тезисы для черновика.
Генеративной модели здесь нет.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping

from dashboard.call_script import CallScript, build_call_script
from dashboard.who_to_invite import (
    STAGE_COLD,
    STAGE_HOT,
    STAGE_UNKNOWN,
    STAGE_WARM,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RULES_PATH = ROOT / "config" / "discount_rules.json"

ENV_PREFIX = "DISCOUNT_"
ENV_HOT = "DISCOUNT_HOT"
ENV_WARM_TODAY = "DISCOUNT_WARM_TODAY"
ENV_WARM_LATER = "DISCOUNT_WARM_LATER"
ENV_WARM_TODAY_MAX_LOAD = "DISCOUNT_WARM_TODAY_MAX_LOAD_PERCENT"
ENV_COLD_OVERLOAD_PERCENT = "DISCOUNT_COLD_OVERLOAD_PERCENT"
ENV_COLD_OVERLOAD_DISCOUNT = "DISCOUNT_COLD_OVERLOAD_DISCOUNT"
ENV_COLD_MID_MIN_PERCENT = "DISCOUNT_COLD_MID_MIN_PERCENT"
ENV_COLD_MID_DISCOUNT = "DISCOUNT_COLD_MID_DISCOUNT"
ENV_COLD_LOW_DISCOUNT = "DISCOUNT_COLD_LOW_DISCOUNT"

REASON_HOT = "У клиента подходит срок следующего визита: скидка не нужна."
REASON_WARM_TODAY = (
    "Клиент немного задерживается; окно сегодня, и мастер загружен не больше "
    "70%: скидка по правилу."
)
REASON_WARM_TODAY_BUSY = (
    "Клиент немного задерживается, но мастер загружен больше 70%: скидка "
    "не назначается."
)
REASON_WARM_TODAY_UNKNOWN = (
    "Клиент немного задерживается, но загрузка мастера неизвестна: скидка "
    "не назначается."
)
REASON_WARM_LATER = (
    "Клиент немного задерживается, но приглашаем не на сегодня: скидка "
    "не назначается."
)
REASON_PAST = "Окно уже прошло: приглашение не формируется, скидка не назначается."
REASON_COLD = "Давно не был; загрузка мастера {load:.0f}%: скидка по правилу."
REASON_COLD_BUSY = (
    "Давно не был; загрузка мастера {load:.0f}% — больше 70%: скидка "
    "не назначается."
)
REASON_COLD_LOW = (
    "Давно не был; загрузка мастера {load:.0f}% — меньше 30%: скидка по правилу."
)
REASON_LOAD_UNKNOWN = "Загрузка мастера неизвестна: скидка не назначается."
REASON_NO_RULES_FOR_STAGE = "Для этой стадии скидка правилами не предусмотрена."

# Единый текст отсутствия скидки: и в карточке, и в задаче администратору.
NO_DISCOUNT_TEXT = "без скидки"
DISCOUNT_PREFIX = "скидка"
VISIT_TEXT = "на визит"
VISIT_TODAY_TEXT = "на визит сегодня"
DISCOUNT_SENTENCE = "Для вас действует {text}."

# Диапазон процента запрещён и в настройках, и в готовом тексте.
_RANGE_RE = re.compile(r"\d+\s*[–\-—]\s*\d+")


class DiscountPolicyError(Exception):
    """Не удалось прочитать правила скидок или собрать текст скидки."""


@dataclass(frozen=True)
class DiscountRule:
    """Одно правило: точный процент скидки. Диапазонов не бывает."""

    value: int

    @property
    def exact_percent(self) -> int:
        return int(self.value)

    @property
    def text(self) -> str:
        return f"{int(self.value)}%"

    def as_dict(self) -> dict[str, Any]:
        return {"discount": self.value, "text": self.text}


@dataclass(frozen=True)
class DiscountRules:
    """Правила скидок из настроек: стадия и загрузка мастера."""

    hot: DiscountRule
    warm_today: DiscountRule
    warm_later: DiscountRule
    warm_today_max_load_percent: float
    cold_overload_percent: float
    cold_overload_discount: DiscountRule
    cold_mid_min_percent: float
    cold_mid_discount: DiscountRule
    cold_low_discount: DiscountRule
    source: str = ""

    def warm_today_rule(self, load_percent: float | None) -> DiscountRule:
        """Тёплый сегодня: 10% только при известной загрузке не больше 70%."""
        if load_percent is None or load_percent > self.warm_today_max_load_percent:
            return DiscountRule(0)
        return self.warm_today

    def cold_rule(self, load_percent: float | None) -> DiscountRule:
        """Холодный: больше 70% — 0, от 30% до 70% — 15, меньше 30% — 20."""
        if load_percent is None or load_percent > self.cold_overload_percent:
            return self.cold_overload_discount
        if load_percent >= self.cold_mid_min_percent:
            return self.cold_mid_discount
        return self.cold_low_discount


@dataclass(frozen=True)
class DiscountRecommendation:
    """Готовая рекомендация: модель не выбирает скидку сама."""

    stage: str
    discount: DiscountRule
    reason: str
    load_percent: float | None = None
    script: CallScript | None = None
    # Окно ровно на «сегодня»: даёт текст «скидка X% на визит сегодня».
    window_is_today: bool = False
    # Окно в прошлом: приглашение не формируется, скидка не назначается.
    window_is_past: bool = False

    @property
    def exact_percent(self) -> int:
        """Единственный точный процент; диапазона в текстах не бывает."""
        return self.discount.exact_percent

    @property
    def percent_text(self) -> str:
        """Короткая подпись для карточки администратора: «10%» / «без скидки»."""
        return percent_text(self.exact_percent)

    @property
    def client_text(self) -> str:
        """Единый клиентский текст скидки для черновика и задачи."""
        return client_visit_text(
            self.exact_percent, window_is_today=self.window_is_today
        )

    @property
    def visit_sentence(self) -> str:
        """Готовая строка сообщения; при «без скидки» строки нет."""
        return visit_sentence(self.client_text)

    @property
    def theses(self) -> tuple[str, ...]:
        return self.script.lines if self.script is not None else ()

    @property
    def direction(self) -> str:
        """Направление услуги: одно и то же для черновика и задачи."""
        return self.script.direction if self.script is not None else ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "discount": self.discount.value,
            "percent": self.exact_percent,
            "percent_text": self.percent_text,
            "client_text": self.client_text,
            "window_is_today": self.window_is_today,
            "window_is_past": self.window_is_past,
            "reason": self.reason,
            "load_percent": self.load_percent,
            "theses": list(self.theses),
        }


def contains_discount_range(text: str) -> bool:
    """Есть ли в готовом тексте диапазон вида «20–25»."""
    return bool(_RANGE_RE.search(text or ""))


def assert_no_discount_range(text: str) -> str:
    """Не пустить диапазон в клиентский текст: вернуть текст или упасть."""
    if contains_discount_range(text):
        raise DiscountPolicyError(
            f"Диапазон процента запрещён в клиентском тексте: {text!r}"
        )
    return text


def percent_text(exact_percent: int | None) -> str:
    """Подпись процента: «10%» или «без скидки»; диапазона не бывает."""
    if not exact_percent:
        return NO_DISCOUNT_TEXT
    return assert_no_discount_range(f"{int(exact_percent)}%")


def client_visit_text(
    exact_percent: int | None,
    *,
    window_is_today: bool = False,
) -> str:
    """Единый текст скидки: «скидка X% на визит сегодня» / «без скидки»."""
    if not exact_percent:
        return NO_DISCOUNT_TEXT
    tail = VISIT_TODAY_TEXT if window_is_today else VISIT_TEXT
    return assert_no_discount_range(
        f"{DISCOUNT_PREFIX} {int(exact_percent)}% {tail}"
    )


def visit_sentence(client_text: str) -> str:
    """Строка сообщения из готового текста; при «без скидки» — пустая.

    О скидке не говорится вовсе, если скидки нет: единая формулировка
    черновика и задачи администратору.
    """
    text = (client_text or "").strip()
    if not text or text == NO_DISCOUNT_TEXT:
        return ""
    return assert_no_discount_range(DISCOUNT_SENTENCE.format(text=text))


def _percent(value: Any, *, field: str) -> int:
    """Точный процент правила 0–100. Диапазон и дробь запрещены."""
    if isinstance(value, bool):
        raise DiscountPolicyError(
            f"Правило {field}: ожидается процент, получено {value!r}"
        )
    if isinstance(value, str):
        if contains_discount_range(value):
            raise DiscountPolicyError(
                f"Правило {field}: диапазон процента запрещён, нужен точный "
                f"процент (получено {value!r})"
            )
        try:
            value = int(value.strip().rstrip("%"))
        except ValueError as exc:
            raise DiscountPolicyError(
                f"Правило {field}: ожидается целое число процентов, получено "
                f"{value!r}"
            ) from exc
    if not isinstance(value, int):
        raise DiscountPolicyError(f"Правило {field}: неизвестный тип {value!r}")
    if not 0 <= value <= 100:
        raise DiscountPolicyError(f"Правило {field}: процент вне 0–100")
    return value


def _threshold(value: Any, *, field: str) -> float:
    """Порог загрузки мастера: число больше 0 и меньше 100."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DiscountPolicyError(f"Настройка {field}: ожидается число")
    number = float(value)
    if not 0 < number < 100:
        raise DiscountPolicyError(f"Настройка {field}: порог вне 0–100")
    return number


def parse_rules(state: Mapping[str, Any], *, source: str = "") -> DiscountRules:
    """Разобрать настройки правил и проверить значения."""
    if not isinstance(state, Mapping):
        raise DiscountPolicyError("Настройки скидок должны быть объектом JSON")
    cold = state.get("cold")
    if not isinstance(cold, Mapping):
        raise DiscountPolicyError("Настройки скидок: нет блока cold")
    rules = DiscountRules(
        hot=DiscountRule(_percent(state.get("hot"), field="hot")),
        warm_today=DiscountRule(
            _percent(state.get("warm_today"), field="warm_today")
        ),
        warm_later=DiscountRule(
            _percent(state.get("warm_later"), field="warm_later")
        ),
        warm_today_max_load_percent=_threshold(
            state.get("warm_today_max_load_percent"),
            field="warm_today_max_load_percent",
        ),
        cold_overload_percent=_threshold(
            cold.get("overload_percent"), field="cold.overload_percent"
        ),
        cold_overload_discount=DiscountRule(
            _percent(
                cold.get("overload_discount"), field="cold.overload_discount"
            )
        ),
        cold_mid_min_percent=_threshold(
            cold.get("mid_min_percent"), field="cold.mid_min_percent"
        ),
        cold_mid_discount=DiscountRule(
            _percent(cold.get("mid_discount"), field="cold.mid_discount")
        ),
        cold_low_discount=DiscountRule(
            _percent(cold.get("low_discount"), field="cold.low_discount")
        ),
        source=source,
    )
    if rules.cold_mid_min_percent >= rules.cold_overload_percent:
        raise DiscountPolicyError(
            "Настройки cold: порог «меньше 30%» должен быть ниже порога "
            "перегрузки мастера"
        )
    return rules


def _env_value(name: str) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _env_number(name: str) -> Any:
    raw = _env_value(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        try:
            return float(raw)
        except ValueError as exc:
            raise DiscountPolicyError(
                f"Переменная окружения {name}: ожидается число, получено {raw!r}"
            ) from exc


def apply_overrides(state: Mapping[str, Any]) -> dict[str, Any]:
    """Переопределить настройки переменными окружения `DISCOUNT_*`."""
    merged = dict(state)
    cold = dict(merged.get("cold") or {})
    for name, key in (
        (ENV_HOT, "hot"),
        (ENV_WARM_TODAY, "warm_today"),
        (ENV_WARM_LATER, "warm_later"),
        (ENV_WARM_TODAY_MAX_LOAD, "warm_today_max_load_percent"),
    ):
        value = _env_number(name)
        if value is not None:
            merged[key] = value
    for name, key in (
        (ENV_COLD_OVERLOAD_PERCENT, "overload_percent"),
        (ENV_COLD_OVERLOAD_DISCOUNT, "overload_discount"),
        (ENV_COLD_MID_MIN_PERCENT, "mid_min_percent"),
        (ENV_COLD_MID_DISCOUNT, "mid_discount"),
        (ENV_COLD_LOW_DISCOUNT, "low_discount"),
    ):
        value = _env_number(name)
        if value is not None:
            cold[key] = value
    merged["cold"] = cold
    return merged


def load_rules(path: Path | None = None) -> DiscountRules:
    """Прочитать правила из JSON-настроек и применить `DISCOUNT_*`."""
    rules_path = Path(path) if path is not None else DEFAULT_RULES_PATH
    state: Mapping[str, Any] = {}
    if rules_path.exists():
        try:
            state = json.loads(rules_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DiscountPolicyError(
                f"Не удалось прочитать настройки скидок {rules_path}: {exc}"
            ) from exc
    merged = apply_overrides(state)
    if not merged:
        raise DiscountPolicyError(
            f"Настройки скидок не найдены: {rules_path} отсутствует, "
            "переменные окружения DISCOUNT_* не заданы."
        )
    return parse_rules(merged, source=str(rules_path))


def free_time_share_percent(
    free_minutes: float | None,
    available_minutes: float | None,
) -> float | None:
    """Свободное время мастера: свободные минуты / рабочие минуты × 100."""
    if free_minutes is None or available_minutes is None:
        return None
    try:
        free = float(free_minutes)
        available = float(available_minutes)
    except (TypeError, ValueError):
        return None
    if available <= 0:
        return None
    share = free / available * 100
    return max(0.0, min(100.0, share))


def master_load_percent(
    load_percent: float | None = None,
    free_minutes: float | None = None,
    available_minutes: float | None = None,
) -> float | None:
    """Загрузка мастера: занятые минуты / рабочие минуты × 100.

    Доля свободного времени точнее округлённого процента строки загрузки,
    поэтому она приоритетнее; готовая загрузка используется, когда свободное
    время неизвестно. Неизвестна — `None`.
    """
    share = free_time_share_percent(free_minutes, available_minutes)
    if share is not None:
        return max(0.0, min(100.0, 100.0 - share))
    if load_percent is not None:
        try:
            load = float(load_percent)
        except (TypeError, ValueError):
            return None
        return max(0.0, min(100.0, load))
    return None


def day_load_percent(
    card: Mapping[str, Any],
    load_percent: float | None = None,
) -> float | None:
    """Загрузка мастера за день: явное значение или строка загрузки."""
    return master_load_percent(
        load_percent,
        card.get("free_minutes"),
        card.get("available_minutes"),
    )


def recommend_discount(
    *,
    rules: DiscountRules,
    stage: str,
    client: Mapping[str, Any],
    card: Mapping[str, Any],
    window_day: date | None = None,
    today: date | None = None,
    load_percent: float | None = None,
) -> DiscountRecommendation:
    """Готовая рекомендация скидки: стадия, точный процент, причина, тезисы.

    Стадия — главный фильтр, отдельного правила поверх неё нет: горячий
    клиент всегда без скидки, тёплый — только за окно ровно на сегодня при
    загрузке мастера не больше порога, холодный — по загрузке мастера.
    """
    script = build_call_script(client, card)
    day = window_day
    if day is None:
        start = card.get("start")
        day = start.date() if isinstance(start, datetime) else None
    current_day = today or date.today()
    load = day_load_percent(card, load_percent)

    # Окно в прошлом: скидка не рассчитывается, приглашение не формируется.
    if day is not None and day < current_day:
        return DiscountRecommendation(
            stage=stage,
            discount=DiscountRule(0),
            reason=REASON_PAST,
            load_percent=load,
            script=script,
            window_is_past=True,
        )

    if stage == STAGE_HOT:
        return DiscountRecommendation(
            stage=stage,
            discount=rules.hot,
            reason=REASON_HOT,
            load_percent=load,
            script=script,
        )

    if stage == STAGE_WARM:
        if day is not None and day == current_day:
            if load is None:
                return DiscountRecommendation(
                    stage=stage,
                    discount=DiscountRule(0),
                    reason=REASON_WARM_TODAY_UNKNOWN,
                    load_percent=load,
                    script=script,
                    window_is_today=True,
                )
            if load > rules.warm_today_max_load_percent:
                return DiscountRecommendation(
                    stage=stage,
                    discount=DiscountRule(0),
                    reason=REASON_WARM_TODAY_BUSY,
                    load_percent=load,
                    script=script,
                    window_is_today=True,
                )
            return DiscountRecommendation(
                stage=stage,
                discount=rules.warm_today_rule(load),
                reason=REASON_WARM_TODAY,
                load_percent=load,
                script=script,
                window_is_today=True,
            )
        return DiscountRecommendation(
            stage=stage,
            discount=rules.warm_later,
            reason=REASON_WARM_LATER,
            load_percent=load,
            script=script,
        )

    if stage == STAGE_COLD:
        if load is None:
            return DiscountRecommendation(
                stage=stage,
                discount=DiscountRule(0),
                reason=REASON_LOAD_UNKNOWN,
                load_percent=load,
                script=script,
            )
        if load > rules.cold_overload_percent:
            reason = REASON_COLD_BUSY.format(load=load)
        elif load < rules.cold_mid_min_percent:
            reason = REASON_COLD_LOW.format(load=load)
        else:
            reason = REASON_COLD.format(load=load)
        return DiscountRecommendation(
            stage=stage,
            discount=rules.cold_rule(load),
            reason=reason,
            load_percent=load,
            script=script,
        )

    # «Срок ещё не подошёл» и «нет данных»: скидка правилами не предусмотрена.
    return DiscountRecommendation(
        stage=stage,
        discount=DiscountRule(0),
        reason=REASON_NO_RULES_FOR_STAGE,
        load_percent=load,
        script=script,
    )


def recommendation_for_card(
    *,
    rules: DiscountRules,
    client: Mapping[str, Any],
    card: Mapping[str, Any],
    window_day: date | None = None,
    today: date | None = None,
    load_percent: float | None = None,
) -> DiscountRecommendation:
    """Рекомендация для данных карточки: стадия берётся из карточки клиента."""
    return recommend_discount(
        rules=rules,
        stage=str(client.get("stage") or STAGE_UNKNOWN),
        client=client,
        card=card,
        window_day=window_day,
        today=today,
        load_percent=load_percent,
    )
