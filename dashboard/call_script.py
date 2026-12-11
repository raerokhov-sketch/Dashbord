"""Тезисы для контакта с клиентом в разделе «Кого позвать».

Модуль собирает не продающий текст, а короткие структурированные тезисы из
готовых данных карточки: канал контакта, стадия клиента, короткое название
услуги последнего визита, до трёх подходящих окон одного направления, строка
про смену мастера, если она нужна, и вопрос о времени. Из этих тезисов позже
можно собрать персональное предложение.

Правила детерминированные: генеративная модель не используется, сеть не
задействована, сообщения не отправляются, записи YCLIENTS не меняются.
Скидки, акции и проценты не упоминаются: только напоминание и забота.

Ограничения текста: «Контакт», тезис о клиенте со стадией, услуга с
вариантами и вопрос — четыре строки; при замене мастера добавляется пятая.
Канал (`call`, `whatsapp`, `telegram`) влияет только на первую строку, отправки
нет.
"""

from __future__ import annotations

import re
from collections.abc import Mapping as MappingABC
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from dashboard.who_to_invite import (
    STAGE_AHEAD,
    STAGE_COLD,
    STAGE_HOT,
    STAGE_UNKNOWN,
    STAGE_WARM,
    message_start_threshold,
)

CHANNEL_CALL = "call"
CHANNEL_WHATSAPP = "whatsapp"
CHANNEL_TELEGRAM = "telegram"
DEFAULT_CHANNEL = CHANNEL_CALL

# Названия каналов для тезисов: отправка не реализуется, это только подпись.
CHANNEL_TITLES = {
    CHANNEL_CALL: "звонок",
    CHANNEL_WHATSAPP: "WhatsApp",
    CHANNEL_TELEGRAM: "Telegram",
}

STAGE_OPENERS = {
    STAGE_HOT: "по вашей регулярности пора записаться",
    STAGE_WARM: "немного задерживаетесь с визитом",
    STAGE_COLD: "давно вас не видели",
    STAGE_AHEAD: "срок ещё впереди, можно выбрать время заранее",
    STAGE_UNKNOWN: "предлагаю удобное время для визита",
}

QUESTION_LINE = "Вопрос: подойдёт? Если нет — подберём другое время."
NEUTRAL_OFFER = "Предлагаем удобные варианты по этому направлению."
MORE_VARIANTS_NOTE = "и ещё есть удобные варианты"
# Мягкая выгода для черновика и задачи администратору: время свободно по
# данным карточки, поэтому обещание не выдумано и давления в нём нет.
# Варианты равнозначны; выбор детерминированный, чтобы текст не «дрожал».
AVAILABLE_TIME_LINES: tuple[str, ...] = (
    "На ближайшие дни появилось свободное время для записи.",
    "В ближайшие дни есть свободные окна для записи.",
    "На ближайшие дни есть свободное время — можно выбрать удобное.",
)
AVAILABLE_TIME_LINE = AVAILABLE_TIME_LINES[0]

# Заголовок строки с окнами: варианты равнозначны и выбираются так же.
WINDOWS_PREFIXES: tuple[str, ...] = (
    "Удобные варианты: ",
    "Удобные окошки: ",
)
WINDOWS_PREFIX = WINDOWS_PREFIXES[0]

# Фразы давления. В шаблонах их нет, а проверка ловит их появление: срочность
# допустима только тогда, когда её подтверждает правило скидки.
PRESSURE_PHRASES: tuple[str, ...] = (
    "только сегодня",
    "только сейчас",
    "успейте",
    "успей",
    "последний шанс",
    "спешите",
    "торопитесь",
)

# Сколько окон показывать в тезисах; остальные только упоминаются.
MAX_VARIANTS = 3

# Модификаторы, которые не добавляют смысла клиенту и убираются из названия.
MODIFIER_WORDS = frozenset(
    {
        "женская",
        "женский",
        "женские",
        "мужская",
        "мужской",
        "мужские",
        "детская",
        "детский",
        "детские",
    }
)
# Предлоги: всё начиная с них — уточнение прайса, клиенту не нужно.
PREPOSITION_WORDS = frozenset(
    {"с", "со", "для", "в", "во", "на", "за", "по", "из", "от", "до"}
)
# Уточнения, которые отбрасываются вместе с основным словом.
TAIL_WORDS = frozenset(
    {
        "волос",
        "волосы",
        "головы",
        "лица",
        "тела",
        "рук",
        "ног",
        "бровей",
        "ресниц",
        "глубокого",
        "бикини",
        "классический",
        "классическая",
        "классическое",
        "и",
        "или",
    }
)
# Обобщения без смысла: если осталось только это — берём категорию.
GENERIC_WORDS = frozenset(
    {"услуга", "услуги", "процедура", "комплекс", "работы", "мастер"}
)
# Разделители, после которых начинается уточнение прайса.
SEPARATORS = (" + ", "+", " / ", "/", "(", ")", ",", ";", ":")


class CallScriptError(Exception):
    """Не удалось собрать тезисы для контакта из данных карточки."""


@dataclass(frozen=True)
class CallScript:
    """Готовые тезисы: канал, стадия и строки."""

    channel: str
    stage: str
    lines: tuple[str, ...]
    direction: str = ""

    @property
    def channel_title(self) -> str:
        return CHANNEL_TITLES[self.channel]

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    @property
    def line_count(self) -> int:
        return len(self.lines)


def _meaningful(candidate: str) -> bool:
    if len(candidate) < 4:
        return False
    if not any(character.isalpha() for character in candidate):
        return False
    return candidate not in GENERIC_WORDS


def short_service_name(client: Mapping[str, Any]) -> str:
    """Короткое понятное название услуги последнего визита.

    Сокращаются только модификаторы и уточнения прайса. Если результат пуст
    или бессмыслен — возвращается название категории.
    """
    category = str(client.get("category") or "").strip()
    names = [
        str(name).strip()
        for name in (client.get("services") or ())
        if str(name).strip()
    ]
    if not names:
        return category
    raw = names[0].casefold()
    for separator in SEPARATORS:
        raw = raw.split(separator)[0]
    tokens = [token for token in re.split(r"\s+", raw.strip()) if token]
    while tokens and tokens[0] in MODIFIER_WORDS:
        tokens.pop(0)
    while tokens and tokens[-1] in MODIFIER_WORDS:
        tokens.pop()
    for index, token in enumerate(tokens):
        if token in PREPOSITION_WORDS:
            tokens = tokens[:index]
            break
    if len(tokens) > 1 and all(token in TAIL_WORDS for token in tokens[1:]):
        tokens = tokens[:1]
    if len(tokens) > 2:
        # Больше двух слов — это уже прайс; сокращать произвольно нельзя.
        return category
    candidate = " ".join(tokens).strip(" -—")
    return candidate if _meaningful(candidate) else category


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
) -> tuple[list[tuple[datetime, str, str]], bool]:
    """Окна одного направления: основное и варианты, не больше трёх.

    Направления не смешиваются: варианты другой категории не попадают в
    тезисы, даже если они подходят клиенту. Основное окно повторно не
    ищется: та же пара «время + мастер» не появляется второй раз.
    Прошедшее время и время раньше разрешённого (сегодня до 12:00, завтра и
    послезавтра до 10:00) в сообщения не попадают. Возвращаются тройки
    «начало, ID мастера, полное имя мастера»: имя мастера в текстах не
    нормализуется и не склоняется.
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
    return found[:MAX_VARIANTS], len(found) > MAX_VARIANTS


def same_staff(
    staff_id: str,
    staff_name: str,
    main_staff_id: str,
    main_staff_name: str,
) -> bool:
    """Один и тот же мастер: по ID, при его отсутствии — по полному имени."""
    if staff_id and main_staff_id:
        return staff_id == main_staff_id
    return bool(staff_name) and staff_name == main_staff_name


def _variant_text(
    variants: Sequence[tuple[datetime, str, str]],
    *,
    main_staff_id: str = "",
    main_staff_name: str = "",
) -> str:
    """Строка вариантов: «03.12 в 16:00, 03.12 в 16:45 — Айя Акбарали».

    Имя мастера берётся из данных YCLIENTS без изменений: без выделения имени,
    без отбрасывания фамилии и без падежей. Основное окно пишется без имени;
    у окна другого мастера — « — <полное имя>». Если все варианты у одного
    мастера, его полное имя пишется один раз в конце строки.
    """
    written: list[str] = []
    identities = {
        ("id", staff_id) if staff_id else ("name", staff_name)
        for _, staff_id, staff_name in variants
        if staff_id or staff_name
    }
    attribute_each = len(identities) > 1
    for start, staff_id, staff_name in variants:
        text = f"{start:%d.%m} в {start:%H:%M}"
        if (
            attribute_each
            and staff_name
            and not same_staff(
                staff_id, staff_name, main_staff_id, main_staff_name
            )
        ):
            text += f" — {staff_name}"
        written.append(text)
    if not written:
        return ""
    if len(written) == 1:
        joined = written[0]
    else:
        joined = ", ".join(written[:-1]) + " или " + written[-1]
    names = {staff_name for _, _, staff_name in variants if staff_name}
    if not attribute_each and len(names) == 1:
        joined += f" — {next(iter(names))}"
    return joined


def _offer(
    client: Mapping[str, Any],
    card: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> str:
    service = short_service_name(client)
    variants, has_more = _window_variants(client, card, now=now)
    main_staff_id = str(card.get("staff_id") or "").strip()
    main_staff_name = str(card.get("staff_name") or "").strip()
    shown = _variant_text(
        variants,
        main_staff_id=main_staff_id,
        main_staff_name=main_staff_name,
    )
    parts: list[str] = []
    if service:
        parts.append(f"Услуга: {service}.")
    if shown:
        variants_line = f"Варианты: {shown}"
        if has_more:
            variants_line += f", {MORE_VARIANTS_NOTE}"
        parts.append(variants_line + ".")
    return " ".join(parts)


def _specialization(
    replacement: Mapping[str, Any],
    card: Mapping[str, Any],
) -> str:
    """Подтверждённая специализация мастера из готовых данных карточки."""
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
    if staff_name and isinstance(mapping, MappingABC):
        value = mapping.get(staff_name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _replacement(client: Mapping[str, Any], card: Mapping[str, Any]) -> str:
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
        # Причину смены мастера не объясняем и старый ник не называем.
        return NEUTRAL_OFFER
    new_master = str(chosen.get("replacement_master") or "").strip()
    if not new_master:
        return NEUTRAL_OFFER
    # Имена мастеров — как в YCLIENTS: без падежей и без отбрасывания фамилии.
    first = f"Ранее вы посещали {former}. " if former else ""
    offer = f"Предлагаем записаться к {new_master}"
    specialization = _specialization(chosen, card)
    if specialization:
        offer += f": {specialization}"
    return f"{first}{offer}."


# Словарь частых имён: по нему отличаем имя от фамилии и от служебного слова.
# Регистр и «ё» не важны; латиница в словарь не входит намеренно.
COMMON_FIRST_NAMES: frozenset[str] = frozenset(
    """
    авдей агафон адам адриан азарий аким александр алексей альберт анатолий
    андрей антон аркадий арсений артем артемий артур афанасий богдан борис
    вадим валентин валерий василий вельямин венедикт викентий виктор виталий
    владимир владислав всеволод вячеслав габриэль геннадий георгий герман
    глеб григорий давид даниил демид денис дмитрий дорофей евгений евсей
    егор елисей емельян еремей ерофей ефим захар игнат игорь иван иларион
    илья иннокентий ипполит кирилл клим кондрат константин корней косма
    кузьма лавр лаврентий лазарь лев леонид леонтий лука максим максимилиан
    марк матвей мирон мирослав михаил мстислав назар никита никифор николай
    олег павел петр платон прохор родион роман ростислав руслан рустам савва
    савелий самсон светозар семен сергей станислав степан тарас тимофей
    тимур тихон трофим федор феликс филипп эдуард эльдар эмиль юлиан юрий
    яков ярослав
    агата аглая аза алевтина александра алина алиса алла альбина алена
    альфия альмира аделина азалия аида аиша амина анастасия
    ангелина анжела анна антонина арина беатриса богдана божена варвара
    василина вера вероника виктория виолетта владислава власта всеслава
    галина глафира дарина дарья диана дина евгения ева евангелина евдокия
    екатерина елена елизавета жанна зинаида злата зоя иванна изабелла изольда
    инга инесса ирина ия капитолина карина каролина кира клавдия клара
    кристина ксения лада лариса лидия лилия любовь людмила майя
    маргарита марианна марина мария марта милана милена мирослава надежда
    наталья нелли нина оксана олеся ольга полина прасковья рада раиса
    регина римма роза руслана сабина сара светлана серафима снежана софия
    софья станислава стелла стефания таисия тамара татьяна ульяна фаина
    эвелина элеонора элина элла эльвира эмилия юлия яна ярослава
    лиана лея неля николь оливия саида севара таира эсмира юния
    """.split()
)

# Единое обращение, когда надёжного имени нет: фамилия, два имени, логин.
CLIENT_FALLBACK_NAME = "Клиент"


def first_name(client_name: Any) -> str:
    """Надёжно выделенное имя для обращения; пустая строка — имени нет.

    Обращение строится только по имени: «Иванова Наталья» → «Наталья»,
    «НАТАЛЬЯ» → «Наталья», «Наталья Иванова» → «Наталья». Если надёжно
    выделить имя нельзя (только фамилия, два имени, логин, цифры, пусто),
    возвращается пустая строка и обращение становится нейтральным
    «Добрый день!» — по фамилии или логину не обращаемся.
    """
    name = normalize_client_name(client_name)
    return "" if name == CLIENT_FALLBACK_NAME else name


def _name_lookup(token: str) -> str:
    return token.casefold().replace("ё", "е")


def _name_word(token: str) -> bool:
    """Слово пригодно как часть имени: только буквы, без цифр и разделителей."""
    return (
        len(token) >= 2
        and token.isalpha()
        and not any(character.isascii() for character in token)
    )


def normalize_client_name(client_name: Any) -> str:
    """Имя клиента для подстановки в текст; «Клиент» — надёжного имени нет.

    Сырое значение никогда не подставляется: капс приводится к обычному
    регистру, фамилия отбрасывается, а всё похожее на логин, телефон или
    набор цифр заменяется словом «Клиент». Решение принимается только по
    словарю частых имён, поэтому два имени («Наталья Мария») и одна фамилия
    («Иванова») одинаково не годятся для обращения по имени.
    """
    raw = str(client_name or "").strip()
    if not raw or any(character.isdigit() for character in raw):
        return CLIENT_FALLBACK_NAME
    words = [
        word.strip(" .,;:!?()[]{}\"'«»")
        for word in raw.split()
    ]
    words = [word for word in words if word]
    # Больше трёх слов, латиница и дефисы — служебные значения выгрузки.
    if not words or len(words) > 3:
        return CLIENT_FALLBACK_NAME
    if any(not _name_word(word) for word in words):
        return CLIENT_FALLBACK_NAME
    for word in words:
        # Нижний регистр целиком — не имя из выгрузки, а служебное слово.
        if word[0].islower():
            return CLIENT_FALLBACK_NAME
    known = [word for word in words if _name_lookup(word) in COMMON_FIRST_NAMES]
    if len(known) != 1:
        # Ноль — только фамилия или неизвестное слово, два и больше — два имени.
        return CLIENT_FALLBACK_NAME
    chosen = known[0]
    return chosen[0].upper() + chosen[1:].lower()


# Зачины по направлению и стадии: короткие, разные, без давления.
# Направление определяется только по уже известной услуге или категории.
DIRECTION_OPENERS: dict[str, dict[str, str]] = {
    "стрижка": {
        STAGE_HOT: "Пора освежить стрижку",
        STAGE_WARM: "Пора освежить стрижку",
        STAGE_COLD: "Давно не обновляли стрижку",
        STAGE_AHEAD: "Можно заранее выбрать время на стрижку",
        STAGE_UNKNOWN: "Подберём удобное время на стрижку",
    },
    "брови": {
        STAGE_HOT: "Пора освежить брови",
        STAGE_WARM: "Пора освежить брови",
        STAGE_COLD: "Брови давно ждут коррекции",
        STAGE_AHEAD: "Можно заранее выбрать время на брови",
        STAGE_UNKNOWN: "Подберём удобное время на брови",
    },
    "ресницы": {
        STAGE_HOT: "Пора освежить ресницы",
        STAGE_WARM: "Пора освежить ресницы",
        STAGE_COLD: "Ресницы давно ждут обновления",
        STAGE_AHEAD: "Можно заранее выбрать время на ресницы",
        STAGE_UNKNOWN: "Подберём удобное время на ресницы",
    },
    "борода": {
        STAGE_HOT: "Пора привести бороду в порядок",
        STAGE_WARM: "Пора привести бороду в порядок",
        STAGE_COLD: "Борода заждалась ухода",
        STAGE_AHEAD: "Можно заранее выбрать время для бороды",
        STAGE_UNKNOWN: "Подберём удобное время для бороды",
    },
    "косметология": {
        STAGE_HOT: "Пора вернуться к уходу за кожей",
        STAGE_WARM: "Пора вернуться к уходу за кожей",
        STAGE_COLD: "Кожа давно ждёт ухода",
        STAGE_AHEAD: "Можно заранее выбрать время для ухода за кожей",
        STAGE_UNKNOWN: "Подберём удобное время для ухода за кожей",
    },
    "маникюр": {
        STAGE_HOT: "Пора обновить маникюр",
        STAGE_WARM: "Пора обновить маникюр",
        STAGE_COLD: "Маникюр давно ждёт обновления",
        STAGE_AHEAD: "Можно заранее выбрать время на маникюр",
        STAGE_UNKNOWN: "Подберём удобное время на маникюр",
    },
    "педикюр": {
        STAGE_HOT: "Пора обновить педикюр",
        STAGE_WARM: "Пора обновить педикюр",
        STAGE_COLD: "Педикюр давно ждёт обновления",
        STAGE_AHEAD: "Можно заранее выбрать время на педикюр",
        STAGE_UNKNOWN: "Подберём удобное время на педикюр",
    },
    "ногти": {
        STAGE_HOT: "Пора обновить ногти",
        STAGE_WARM: "Пора обновить ногти",
        STAGE_COLD: "Ногти давно ждут обновления",
        STAGE_AHEAD: "Можно заранее выбрать время на уход за ногтями",
        STAGE_UNKNOWN: "Подберём удобное время на уход за ногтями",
    },
    "депиляция": {
        STAGE_HOT: "Пора записаться на депиляцию",
        STAGE_WARM: "Пора записаться на депиляцию",
        STAGE_COLD: "Пора вернуться к депиляции",
        STAGE_AHEAD: "Можно заранее выбрать время на депиляцию",
        STAGE_UNKNOWN: "Подберём удобное время на депиляцию",
    },
    "волосы": {
        STAGE_HOT: "Пора позаботиться о волосах",
        STAGE_WARM: "Пора позаботиться о волосах",
        STAGE_COLD: "Волосы давно ждут ухода",
        STAGE_AHEAD: "Можно заранее выбрать время для ухода за волосами",
        STAGE_UNKNOWN: "Подберём удобное время для ухода за волосами",
    },
    "окрашивание": {
        STAGE_HOT: "Пора освежить цвет волос",
        STAGE_WARM: "Пора освежить цвет волос",
        STAGE_COLD: "Цвет волос давно ждёт обновления",
        STAGE_AHEAD: "Можно заранее выбрать время на окрашивание",
        STAGE_UNKNOWN: "Подберём удобное время на окрашивание",
    },
}

# Ключевые слова направления: только то, что уже есть в услуге или категории.
# Порядок — от специфичных к общим: «коррекция и окрашивание бровей» — это
# брови, а не окрашивание, поэтому «бров» и «ресниц» стоят раньше «окрашива».
DIRECTION_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("бров", "брови"),
    ("ресниц", "ресницы"),
    ("бород", "борода"),
    ("депиляц", "депиляция"),
    ("шугаринг", "депиляция"),
    ("бикини", "депиляция"),
    ("педикюр", "педикюр"),
    ("маникюр", "маникюр"),
    ("ногт", "маникюр"),
    ("косметолог", "косметология"),
    ("пилинг", "косметология"),
    ("чистк", "косметология"),
    ("уход за лиц", "косметология"),
    ("уход за кож", "косметология"),
    ("массаж", "косметология"),
    ("стрижк", "стрижка"),
    ("укладк", "стрижка"),
    ("барбер", "стрижка"),
    ("каре", "стрижка"),
    ("окрашива", "окрашивание"),
    ("блондир", "окрашивание"),
    ("тонир", "окрашивание"),
    ("мелир", "окрашивание"),
    ("колорир", "окрашивание"),
    ("цвет волос", "окрашивание"),
    ("уход за волос", "волосы"),
    ("кератин", "волосы"),
    ("ботекс", "волосы"),
    ("завив", "волосы"),
    ("выпрямл", "волосы"),
)

# Укрупнённые категории салона: нужны, когда услуги в карточке не распознаны, а
# категория известна. Проверяются раньше ключевых слов, потому что «Ногтевой
# сервис» не уточняет маникюр или педикюр, а «Парикмахерский зал» — это волосы.
COARSE_CATEGORY_DIRECTIONS: tuple[tuple[str, str], ...] = (
    ("ногтевой сервис", "ногти"),
    ("парикмахерский зал", "волосы"),
    ("косметология", "косметология"),
)

# Нейтральный зачин, если направление по данным не определить.
DEFAULT_OPENER = {
    STAGE_HOT: "Пора записаться на визит",
    STAGE_WARM: "Пора записаться на визит",
    STAGE_COLD: "Давно не виделись — будем рады визиту",
    STAGE_AHEAD: "Можно заранее выбрать удобное время",
    STAGE_UNKNOWN: "Подберём удобное время для визита",
}

NEUTRAL_GREETING = "Добрый день!"


def direction_of(service: Any, category: Any = "") -> str:
    """Направление по уже известной услуге или категории. Новых не выдумывает."""
    for source in (service, category):
        lowered = str(source or "").casefold()
        if not lowered.strip():
            continue
        for keyword, direction in DIRECTION_KEYWORDS:
            if keyword in lowered:
                return direction
    return ""


def direction_of_any(*sources: Any) -> str:
    """Направление по нескольким источникам: побеждает самое специфичное.

    Текст источников склеивается, а ключевые слова проверяются в порядке
    специфичности, поэтому направление не зависит от порядка услуг:
    «стрижка» + «коррекция и окрашивание бровей» дают брови, а не стрижку.
    """
    texts = []
    for source in sources:
        if isinstance(source, str):
            texts.extend(part for part in [source] if part.strip())
        elif isinstance(source, (list, tuple, set, frozenset)):
            texts.extend(str(item) for item in source if str(item).strip())
    if not texts:
        return ""
    joined = " | ".join(texts).casefold()
    for keyword, direction in DIRECTION_KEYWORDS:
        if keyword in joined:
            return direction
    return ""


def opener_for(direction: str, stage: str) -> str:
    """Короткий зачин по направлению и стадии; без направления — нейтральный."""
    variants = DIRECTION_OPENERS.get(direction)
    if not variants:
        return DEFAULT_OPENER.get(stage, DEFAULT_OPENER[STAGE_UNKNOWN])
    return variants.get(stage, variants[STAGE_UNKNOWN])


def direction_of_category(category: Any) -> str:
    """Направление по укрупнённой категории салона; пусто — не распознана."""
    lowered = str(category or "").casefold().strip()
    if not lowered:
        return ""
    for known, direction in COARSE_CATEGORY_DIRECTIONS:
        if known in lowered:
            return direction
    return direction_of(lowered)


def card_direction(
    client: Mapping[str, Any],
    card: Mapping[str, Any] | None = None,
) -> str:
    """Направление по реальной услуге визита, категории клиента и окна.

    Единственный источник направления для сценария, черновика и задачи
    администратору. Порядок источников: услуги визита (внутри — самое
    специфичное ключевое слово), категория клиента, затем категории окна.
    Если ничего не распознано, направление пустое и зачин нейтральный.
    """
    direction = direction_of_any(client.get("services"))
    if direction:
        return direction
    direction = direction_of_category(client.get("category"))
    if direction:
        return direction
    return direction_of_category((card or {}).get("categories"))


def greeting_line(client_name: Any, direction: str, stage: str) -> str:
    """Обращение: только имя; логин или пустое значение — «Добрый день!»."""
    opener = opener_for(direction, stage)
    name = first_name(client_name)
    if name:
        return f"{name}, {opener[0].lower()}{opener[1:]}."
    return f"{NEUTRAL_GREETING} {opener}."


def contains_pressure_phrases(text: str) -> tuple[str, ...]:
    """Найденные фразы давления (пусто — текст без давления).

    Общая проверка для черновика предложения и задачи администратору:
    срочность в шаблонах не появляется, пока её не подтверждает правило
    скидки, поэтому любая такая фраза — ошибка шаблона.
    """
    lowered = (text or "").casefold()
    return tuple(phrase for phrase in PRESSURE_PHRASES if phrase in lowered)


def pick_variant(options: tuple[str, ...], *, seed: Any = "") -> str:
    """Детерминированный выбор варианта формулировки для одного клиента.

    Варианты равнозначны, но текст не должен меняться от перерисовки экрана:
    выбор зависит только от `seed`, поэтому одна и та же карточка всегда даёт
    один и тот же текст.
    """
    if not options:
        return ""
    if len(options) == 1:
        return options[0]
    key = str(seed or "")
    index = sum(ord(character) for character in key) % len(options)
    return options[index]


def available_time_line(seed: Any = "") -> str:
    """Строка о свободном времени: один из готовых вариантов."""
    return pick_variant(AVAILABLE_TIME_LINES, seed=seed)


def windows_prefix(seed: Any = "") -> str:
    """Заголовок строки с окнами: «Удобные варианты: » или «Удобные окошки: »."""
    return pick_variant(WINDOWS_PREFIXES, seed=seed)


def build_call_script(
    client: Mapping[str, Any],
    card: Mapping[str, Any],
    *,
    channel: str = DEFAULT_CHANNEL,
    now: datetime | None = None,
) -> CallScript:
    """Собрать тезисы для контакта. Ничего не отправляет.

    ``now`` включает защиту от прошедшего времени: окна раньше разрешённого
    начала дня (сегодня 12:00, завтра и послезавтра 10:00) в тезисы не
    попадают.
    """
    if channel not in CHANNEL_TITLES:
        raise CallScriptError(f"Неизвестный канал связи: {channel}")
    stage = str(client.get("stage") or STAGE_UNKNOWN)
    name = first_name(client.get("client_name"))
    opener = STAGE_OPENERS.get(stage, STAGE_OPENERS[STAGE_UNKNOWN])
    client_line = f"Клиент: {name} — {opener}." if name else (
        f"Клиент: {opener}."
    )
    lines = (
        f"Контакт: {CHANNEL_TITLES[channel]}.",
        client_line,
        _offer(client, card, now=now),
        _replacement(client, card),
        QUESTION_LINE,
    )
    return CallScript(
        channel=channel,
        stage=stage,
        lines=tuple(line for line in lines if line),
        direction=card_direction(client, card),
    )
