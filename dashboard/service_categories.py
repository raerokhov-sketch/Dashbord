"""Укрупнённые категории услуг: три направления салона и «Другое».

Детальная группировка («Маникюр», «Педикюр», «Стрижки и укладки», …) остаётся
в прайсе и в выгрузке YCLIENTS и не меняется. Для профилей клиентов,
периодичности и отчётов услуги сворачиваются в три рабочие категории:

- «Ногтевой сервис» — маникюр, педикюр, покрытие, дизайн, уходы, ремонт,
  наращивание;
- «Парикмахерский зал» — стрижки, укладки, окрашивания, уходы, химические
  завивки, выпрямление, тонирование;
- «Косметология» — уходы, массажи, брови, депиляция, чистки, пилинги,
  аппаратные процедуры.

Услуга, которая не попадает ни в одну категорию, получает «Другое» — она не
приписывается чужой категории. Категории между собой не смешиваются: функция
возвращает ровно одну категорию на услугу.

Сетевых запросов нет: категория берётся из уже загруженного каталога услуг, а
если услуги в нём нет — по названию.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from dashboard.service_timings import normalize_identifier


GROUP_NAILS = "Ногтевой сервис"
GROUP_HAIR = "Парикмахерский зал"
GROUP_COSMETOLOGY = "Косметология"
GROUP_OTHER = "Другое"

# Порядок фиксирован: он же порядок колонок и подписей в отчётах.
COARSE_GROUPS = (GROUP_NAILS, GROUP_HAIR, GROUP_COSMETOLOGY, GROUP_OTHER)

# Детальные категории выгрузки YCLIENTS → укрупнённая категория. Ключи без
# служебных кавычек: в прайсе встречается значение вида «Стрижки и укладки'».
DETAIL_TO_GROUP: dict[str, str] = {
    "Маникюр": GROUP_NAILS,
    "Педикюр": GROUP_NAILS,
    "Наращивание ногтей": GROUP_NAILS,
    "Покрытие и снятие": GROUP_NAILS,
    "Дизайн ногтей": GROUP_NAILS,
    "Уходы для ногтей": GROUP_NAILS,
    "Стрижки и укладки": GROUP_HAIR,
    "Окрашивание MONE Professional": GROUP_HAIR,
    "Уходы за волосами от MONE Professional": GROUP_HAIR,
    "Биозавивка": GROUP_HAIR,
    "Косметология": GROUP_COSMETOLOGY,
    "Уход за бровями и ресницами": GROUP_COSMETOLOGY,
    "Депиляция (воск/шугаринг)": GROUP_COSMETOLOGY,
    # Акции — это не направление услуги, её содержимое указано в названии.
    "Акции": GROUP_OTHER,
}

# Ключевые слова для услуг, которых нет в каталоге. Проверяются по порядку:
# специфичные для косметологии раньше общих, иначе «окрашивание бровей»
# уехало бы в парикмахерский зал, а «уход» — в первую попавшуюся категорию.
CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        GROUP_COSMETOLOGY,
        (
            "бров",
            "ресниц",
            "ламинир",
            "депиляц",
            "шугаринг",
            "бикини",
            "подмыш",
            "деликатн",
            "воск",
            "косметолог",
            "чистк",
            "пилинг",
            "дарсонвал",
            "мезотерап",
            "массаж",
            "аппаратная косметолог",
            "аппаратная чистк",
            "аппаратный массаж",
            "аппаратное омолож",
            "уход за лиц",
            "уход за кож",
            "микронидлинг"
        ),
    ),
    (
        GROUP_NAILS,
        (
            "маникюр",
            "педикюр",
            "ногт",
            "ноготь",
            "гель-лак",
            "покрыти",
            "сняти",
            "дизайн",
            "наращива",
            "ремонт",
        ),
    ),
    (
        GROUP_HAIR,
        (
            "стрижк",
            "укладк",
            "каре",
            "барбер",
            "челк",
            "окрашива",
            "блондир",
            "тонир",
            "колорир",
            "мелир",
            "порция красителя",
            "осветляющего порошка",
            "уход за волос",
            "ботекс",
            "кератин",
            "завив",
            "выпрямл",
        ),
    ),
)

GROUP_KEYS = tuple(group for group, _ in CATEGORY_KEYWORDS)


def _clean_detail(value: Any) -> str | None:
    """Название детальной категории без служебных кавычек."""
    if value is None:
        return None
    text = " ".join(str(value).split()).strip().strip("'\"«»").strip()
    return text or None


def detail_to_group(detail: str | None) -> str | None:
    """Укрупнённая категория по детальной; ``None`` — такой детальной нет."""
    cleaned = _clean_detail(detail)
    if cleaned is None:
        return None
    exact = DETAIL_TO_GROUP.get(cleaned)
    if exact is not None:
        return exact
    folded = cleaned.casefold()
    for known, group in DETAIL_TO_GROUP.items():
        if known.casefold() == folded:
            return group
    return None


def group_by_keywords(service_name: str | None) -> str | None:
    """Укрупнённая категория по названию услуги; ``None`` — не распознана."""
    text = (service_name or "").casefold()
    if not text:
        return None
    for group, keywords in CATEGORY_KEYWORDS:
        for keyword in keywords:
            if keyword in text:
                return group
    return None


def resolve_group(
    service_id: str | None,
    service_name: str | None,
    catalog: Mapping[str, str] | None = None,
) -> str:
    """Укрупнённая категория услуги: каталог, затем название, иначе «Другое».

    ``catalog`` — карта ``service_id`` → детальная категория (из выгрузки или
    из правил услуг). Значения словаря могут быть как детальными, так и уже
    укрупнёнными: обе формы принимаются, поэтому вызывающему коду не нужно
    помнить, что именно он передаёт.
    """
    if catalog and service_id is not None:
        known = catalog.get(str(service_id))
        if known:
            mapped = detail_to_group(known)
            if mapped is not None:
                return mapped
            if known in COARSE_GROUPS:
                return known
    by_name = group_by_keywords(service_name)
    return by_name or GROUP_OTHER


def coarse_catalog(rows: Iterable[Any]) -> dict[str, str]:
    """``service_id`` → укрупнённая категория из строк каталога услуг.

    Детальная категория строки («Категория» в выгрузке) сохраняется в прайсе:
    здесь она только читается и сворачивается.
    """
    catalog: dict[str, str] = {}
    for row in rows:
        service_id = getattr(row, "service_id", None)
        detail = getattr(row, "category", None)
        normalized = normalize_identifier(service_id)
        if normalized is None:
            continue
        group = detail_to_group(detail)
        if group is not None:
            catalog.setdefault(normalized, group)
    return catalog


def group_sort_key(group: str) -> tuple[int, str]:
    """Порядок категорий в отчётах: три направления, затем «Другое»."""
    try:
        return (COARSE_GROUPS.index(group), "")
    except ValueError:
        return (len(COARSE_GROUPS), group.casefold())
