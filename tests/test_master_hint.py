from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

from dashboard.admin_task import build_admin_task
from dashboard.branch_config import BranchConfig
from dashboard.call_script import build_call_script
from dashboard.candidate_queue import (
    OFFER_CROSS_HALL,
    OFFER_EXTRA,
    OFFER_REMINDER,
    OFFER_RETURN,
    Candidate,
)
from dashboard.discount_policy import DiscountRules, load_rules, recommendation_for_card
from dashboard.final_slot import FinalSlot, SlotDecision
from dashboard.master_hint import (
    MISSING_ELEMENTS_TEXT,
    OFFER_TYPE_TITLES,
    STATUS_CLARIFICATION,
    STATUS_NO_SLOT,
    STATUS_READY,
    Hint,
    build_hint,
    build_hint_set,
    hint_rows,
)
from dashboard.offer_draft import build_offer_draft

COMPANY = "78021"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
BRANCH = BranchConfig(
    company_id=COMPANY,
    address="Москва, Провсоюзная ул., д.118",
    online_booking_url="https://n763416.yclients.ru",
)


def rules() -> DiscountRules:
    return load_rules()


def candidate(
    *,
    client_key: str = "79160000001",
    client_name: str = "Ольга",
    category: str = "Парикмахерский зал",
    offer_type: str = OFFER_REMINDER,
    service_names: tuple[str, ...] = ("Стрижка женская",),
    staff_name: str = "Анна",
) -> Candidate:
    return Candidate(
        client_key=client_key,
        client_name=client_name,
        category=category,
        day=DAY,
        staff_id="11",
        staff_name=staff_name,
        priority=3,
        reasons=("Подошёл срок: ожидался 30.10.2026 (медиана 30 дн.)",),
        offer_type=offer_type,
        stage="тёплый",
        service_ids=("501",),
        service_names=service_names,
        service_positions=(("501", 1),),
    )


def slot(
    *,
    start_minutes: float = 840,
    end_minutes: float = 900,
    normative: float = 60,
) -> FinalSlot:
    return FinalSlot(
        company_id=COMPANY,
        staff_id="11",
        staff_name="Анна",
        day=DAY,
        start_minutes=start_minutes,
        end_minutes=end_minutes,
        normative_minutes=normative,
        service_positions=(("501", 1),),
    )


def ready(item: Candidate | None = None, **kwargs) -> Hint:
    return build_hint(
        SlotDecision(candidate=item or candidate(), slot=slot(**kwargs)),
        rules=rules(),
        branch=BRANCH,
        company_id=COMPANY,
        today=DAY,
    )


class ReadyHintTests(unittest.TestCase):
    def test_hint_is_ready_with_all_five_elements(self) -> None:
        hint = ready()

        self.assertTrue(hint.ready)
        self.assertEqual(hint.status, STATUS_READY)
        self.assertEqual(hint.master, "Анна")
        self.assertEqual(hint.service, "Стрижка женская")
        self.assertEqual(hint.when, "01.11.2026 14:00–15:00")
        self.assertEqual(hint.day, DAY)
        self.assertEqual(hint.client_label, "Ольга")

    def test_text_comes_from_existing_generators(self) -> None:
        hint = ready()
        client = {
            "client_key": "79160000001",
            "client_name": "Ольга",
            "category": "Парикмахерский зал",
            "stage": "тёплый",
            "stage_title": "тёплый",
            "priority": 3,
            "priority_title": "",
            "reason": hint.reason,
            "services": ["Стрижка женская"],
            "personal": False,
            "replacement_required": False,
            "former_master": "",
            "alternatives": [],
        }
        card = {
            "staff_id": "11",
            "staff_name": "Анна",
            "start": slot().start,
            "end": slot().end,
            "duration_minutes": 60.0,
            "categories": ["Парикмахерский зал"],
            "normative_minutes": 60,
            "free_minutes": 60.0,
            "available_minutes": 60.0,
            "replacements": [],
            "staff_specializations": {},
        }
        expected_task = build_admin_task(
            client,
            card,
            recommendation_for_card(
                rules=rules(), client=client, card=card, window_day=DAY, today=DAY
            ),
            channel="call",
            branch=BRANCH,
            company_id=COMPANY,
        )
        expected_script = build_call_script(client, card, channel="call")

        self.assertEqual(hint.task_text, expected_task.text)
        self.assertEqual(hint.call_script, expected_script.text)

    def test_draft_is_produced_by_existing_generator(self) -> None:
        hint = ready()
        self.assertIsNotNone(hint.draft)
        self.assertIn("Черновик", hint.draft.marker)

    def test_offer_type_titles_cover_all_four(self) -> None:
        for offer_type, title in OFFER_TYPE_TITLES.items():
            with self.subTest(offer_type=offer_type):
                hint = ready(candidate(offer_type=offer_type))
                self.assertEqual(hint.offer_type_title, title)

    def test_row_shows_reason_and_type(self) -> None:
        row = ready(candidate(offer_type=OFFER_CROSS_HALL)).as_row()

        self.assertEqual(row["Тип предложения"], "кросс-зальное предложение")
        self.assertEqual(row["Мастер"], "Анна")
        self.assertEqual(row["Услуга"], "Стрижка женская")
        self.assertIn("Подошёл срок", row["Причина"])
        self.assertNotEqual(row["Когда"], "—")

    def test_alternatives_are_kept(self) -> None:
        decision = SlotDecision(
            candidate=candidate(),
            slot=slot(),
            alternatives=(slot(start_minutes=1020, end_minutes=1080),),
        )
        hint = build_hint(
            decision, rules=rules(), branch=BRANCH, company_id=COMPANY, today=DAY
        )

        self.assertEqual(len(hint.alternatives), 1)


class NoSlotTests(unittest.TestCase):
    def test_no_slot_produces_no_message(self) -> None:
        hint = build_hint(
            SlotDecision(candidate=candidate(), slot=None, reason="нет свободного окна"),
            rules=rules(),
            branch=BRANCH,
            company_id=COMPANY,
            today=DAY,
        )

        self.assertFalse(hint.ready)
        self.assertEqual(hint.status, STATUS_NO_SLOT)
        self.assertEqual(hint.task_text, "")
        self.assertEqual(hint.call_script, "")
        self.assertEqual(hint.draft_text, "")
        # Клиент и причина видны, но время пустое.
        self.assertEqual(hint.when, "")
        self.assertEqual(hint.master, "Анна")
        self.assertIn("нет свободного окна", hint.slot_reason)
        self.assertIn("Подошёл срок", hint.reason)

    def test_clarification_status_without_slot(self) -> None:
        hint = build_hint(
            SlotDecision(
                candidate=candidate(),
                slot=None,
                reason="неизвестна длительность услуги: время не рассчитывается",
            ),
            rules=rules(),
            branch=BRANCH,
            company_id=COMPANY,
            today=DAY,
        )

        self.assertEqual(hint.status, STATUS_CLARIFICATION)

    def test_hint_set_separates_ready_and_skipped(self) -> None:
        result = build_hint_set(
            (
                SlotDecision(candidate=candidate(), slot=slot()),
                SlotDecision(
                    candidate=candidate(client_key="79160000002", client_name="Пётр"),
                    slot=None,
                    reason="нет свободного окна",
                ),
            ),
            rules=rules(),
            branch=BRANCH,
            company_id=COMPANY,
            today=DAY,
        )

        self.assertEqual(len(result.ready_hints), 1)
        self.assertEqual(len(result.without_slot), 1)
        self.assertEqual(len(result.skipped), 1)
        self.assertIn(MISSING_ELEMENTS_TEXT, result.notices)
        self.assertEqual(len(hint_rows(result.hints)), 1)


class ReadOnlyTests(unittest.TestCase):
    def test_hint_does_not_write_marks_or_results(self) -> None:
        from pathlib import Path

        from dashboard.invite_marks import default_invite_marks_path

        marks = default_invite_marks_path()
        before = marks.read_bytes() if marks.exists() else None

        ready()

        after = marks.read_bytes() if marks.exists() else None
        self.assertEqual(before, after)

    def test_hint_is_immutable(self) -> None:
        hint = ready()
        with self.assertRaises(Exception):
            hint.status = "изменено"  # type: ignore[misc]

    def test_no_network_or_files_needed(self) -> None:
        # Сборка идёт только из переданных объектов: сети и файлов нет.
        hint = build_hint(
            SlotDecision(candidate=candidate(), slot=slot()),
            rules=None,
            branch=BRANCH,
            company_id=COMPANY,
            today=DAY,
        )
        # Без правил скидки «Задача администратору» не собирается,
        # но тезисы контакта и время есть.
        self.assertIsNone(hint.task)
        self.assertNotEqual(hint.call_script, "")
        self.assertEqual(hint.when, "01.11.2026 14:00–15:00")


if __name__ == "__main__":
    unittest.main()
