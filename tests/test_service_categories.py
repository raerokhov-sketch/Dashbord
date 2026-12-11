from __future__ import annotations

import unittest

from dashboard.service_categories import (
    COARSE_GROUPS,
    GROUP_COSMETOLOGY,
    GROUP_HAIR,
    GROUP_NAILS,
    GROUP_OTHER,
    coarse_catalog,
    detail_to_group,
    group_by_keywords,
    group_sort_key,
    resolve_group,
)
from dashboard.services_catalog import ServiceCatalogRow


def row(service_id: str, category: str | None, name: str = "Услуга") -> ServiceCatalogRow:
    return ServiceCatalogRow(
        service_name=name,
        service_id=service_id,
        company_id="78021",
        staff_name=None,
        staff_id=None,
        price_min=None,
        price_max=None,
        duration_minutes=None,
        updated_at=None,
        category=category,
    )


class CoarseCategoriesTests(unittest.TestCase):
    def test_exactly_three_main_groups_plus_other(self) -> None:
        self.assertEqual(
            COARSE_GROUPS,
            (GROUP_NAILS, GROUP_HAIR, GROUP_COSMETOLOGY, GROUP_OTHER),
        )
        self.assertEqual(GROUP_NAILS, "Ногтевой сервис")
        self.assertEqual(GROUP_HAIR, "Парикмахерский зал")
        self.assertEqual(GROUP_COSMETOLOGY, "Косметология")
        self.assertEqual(GROUP_OTHER, "Другое")

    def test_nail_detailed_categories_collapse_to_nails(self) -> None:
        for detail in (
            "Маникюр",
            "Педикюр",
            "Покрытие и снятие",
            "Дизайн ногтей",
            "Уходы для ногтей",
            "Наращивание ногтей",
        ):
            with self.subTest(detail=detail):
                self.assertEqual(detail_to_group(detail), GROUP_NAILS)

    def test_hair_detailed_categories_collapse_to_hair(self) -> None:
        for detail in (
            "Стрижки и укладки",
            "Окрашивание MONE Professional",
            "Уходы за волосами от MONE Professional",
            "Биозавивка",
        ):
            with self.subTest(detail=detail):
                self.assertEqual(detail_to_group(detail), GROUP_HAIR)

    def test_cosmetology_detailed_categories_collapse_to_cosmetology(self) -> None:
        for detail in (
            "Косметология",
            "Уход за бровями и ресницами",
            "Депиляция (воск/шугаринг)",
        ):
            with self.subTest(detail=detail):
                self.assertEqual(detail_to_group(detail), GROUP_COSMETOLOGY)

    def test_quoted_detail_category_is_cleaned(self) -> None:
        # В прайсе встречается «Стрижки и укладки'» — кавычка не часть названия.
        self.assertEqual(detail_to_group("Стрижки и укладки'"), GROUP_HAIR)
        self.assertEqual(detail_to_group(" 'Маникюр' "), GROUP_NAILS)

    def test_promotions_are_not_a_direction(self) -> None:
        self.assertEqual(detail_to_group("Акции"), GROUP_OTHER)

    def test_unknown_detail_is_not_guessed(self) -> None:
        self.assertIsNone(detail_to_group("Спецкатегория"))
        self.assertIsNone(detail_to_group(None))

    def test_keywords_cover_service_names(self) -> None:
        cases = {
            "Маникюр классический": GROUP_NAILS,
            "Педикюр с покрытием": GROUP_NAILS,
            "Наращивание ногтей": GROUP_NAILS,
            "Женская стрижка": GROUP_HAIR,
            "Укладка на брашинг": GROUP_HAIR,
            "Окрашивание в один тон (60 гр)": GROUP_HAIR,
            "Химическая завивка": GROUP_HAIR,
            "Выпрямление волос": GROUP_HAIR,
            "Ламинирование бровей": GROUP_COSMETOLOGY,
            "Депиляция воском": GROUP_COSMETOLOGY,
            "Чистка лица": GROUP_COSMETOLOGY,
            "Пилинг лица": GROUP_COSMETOLOGY,
            "Массаж лица": GROUP_COSMETOLOGY,
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(group_by_keywords(name), expected)

    def test_cosmetology_wins_over_hair_for_brow_coloring(self) -> None:
        # «Окрашивание» есть в парикмахерском зале, но брови — косметология.
        self.assertEqual(
            group_by_keywords("Окрашивание бровей"), GROUP_COSMETOLOGY
        )

    def test_apparatus_nail_services_stay_in_nails(self) -> None:
        """Слово «аппаратный» в педикюре/маникюре не делает услугу косметологией.

        Клиент `+79770553299`: «Педикюр классический / аппаратный /
        комбинированный / европейский» ошибочно попадал в «Косметологию»
        из-за общего ключевого слова «аппарат».
        """
        for name in (
            "Педикюр классический / аппаратный / комбинированный / европейский / Мастер",
            "Педикюр аппаратный/комбинированный / Мастер",
            "Педикюр классический / аппаратный / комбинированный / европейский / Старший мастер",
            "Маникюр аппаратный/комбинированный / Мастер",
            "Маникюр  классический / аппаратный / комбинированный / европейский / Мастер",
        ):
            with self.subTest(name=name):
                self.assertEqual(group_by_keywords(name), GROUP_NAILS)

    def test_apparatus_cosmetology_is_recognised(self) -> None:
        """Аппаратные процедуры косметологии распознаются по фразе, не по слову."""
        cases = {
            "Аппаратная чистка лица": GROUP_COSMETOLOGY,
            "Аппаратная косметология": GROUP_COSMETOLOGY,
            "Аппаратный массаж спины": GROUP_COSMETOLOGY,
            "Аппаратное омоложение": GROUP_COSMETOLOGY,
            "Микронидлинг": GROUP_COSMETOLOGY,
            "Микронидлинг лица на аппарате дермапен": GROUP_COSMETOLOGY,
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(group_by_keywords(name), expected)

    def test_bare_apparatus_keyword_is_not_used(self) -> None:
        """Общего слова «аппарат» нет: иначе ногтевой сервис уезжает в косметологию."""
        from dashboard.service_categories import CATEGORY_KEYWORDS

        keywords = dict(CATEGORY_KEYWORDS)
        for group, words in keywords.items():
            for word in words:
                with self.subTest(group=group, word=word):
                    self.assertNotEqual(word.strip(), "аппарат")
                    self.assertNotEqual(word.strip(), "аппаратн")

    def test_unknown_service_name_is_other(self) -> None:
        self.assertIsNone(group_by_keywords("Неизвестная услуга"))
        self.assertIsNone(group_by_keywords(""))
        self.assertIsNone(group_by_keywords(None))

    def test_resolve_prefers_catalog_over_name(self) -> None:
        # Название говорит «стрижка», но каталог относит услугу к косметологии.
        self.assertEqual(
            resolve_group("101", "Стрижка", {"101": "Косметология"}),
            GROUP_COSMETOLOGY,
        )

    def test_resolve_accepts_already_coarse_catalog(self) -> None:
        self.assertEqual(
            resolve_group("101", "Стрижка", {"101": GROUP_NAILS}), GROUP_NAILS
        )

    def test_resolve_falls_back_to_name_then_other(self) -> None:
        # Каталог важнее названия: «Акции» — не направление услуги.
        self.assertEqual(resolve_group("101", "Стрижка", {"101": "Акции"}), GROUP_OTHER)
        # Без каталога категория берётся по названию.
        self.assertEqual(resolve_group("999", "Стрижка"), GROUP_HAIR)
        self.assertEqual(resolve_group("999", "Загадка"), GROUP_OTHER)
        self.assertEqual(resolve_group(None, None), GROUP_OTHER)

    def test_coarse_catalog_collapses_rows(self) -> None:
        catalog = coarse_catalog(
            (
                row("101", "Стрижки и укладки"),
                row("201", "Маникюр"),
                row("301", "Косметология"),
                row("401", "Акции"),
                row("501", "Спецкатегория"),
                row(None, "Маникюр"),
            )
        )

        self.assertEqual(
            catalog,
            {
                "101": GROUP_HAIR,
                "201": GROUP_NAILS,
                "301": GROUP_COSMETOLOGY,
                "401": GROUP_OTHER,
            },
        )

    def test_group_order_puts_other_last(self) -> None:
        ordered = sorted(
            [GROUP_OTHER, GROUP_COSMETOLOGY, GROUP_HAIR, GROUP_NAILS],
            key=group_sort_key,
        )
        self.assertEqual(
            ordered,
            [GROUP_NAILS, GROUP_HAIR, GROUP_COSMETOLOGY, GROUP_OTHER],
        )

    def test_service_is_never_in_two_categories(self) -> None:
        # Категории не смешиваются: у каждой распознанной услуги ровно одна
        # категория, нераспознанная уходит в «Другое» через `resolve_group`.
        for name in (
            "Маникюр",
            "Стрижка",
            "Чистка лица",
            "Загадка",
        ):
            with self.subTest(name=name):
                group = resolve_group(None, name)
                self.assertIn(group, COARSE_GROUPS)
        # «Акция дня» по названию не распознаётся и не приписывается наугад.
        self.assertIsNone(group_by_keywords("Акция дня"))


if __name__ == "__main__":
    unittest.main()
