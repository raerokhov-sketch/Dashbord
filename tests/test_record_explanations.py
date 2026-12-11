from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dashboard.record_explanations import (
    EXPLAINED,
    LOCAL_MODE_NOTICE,
    NEEDS_RECHECK,
    RecordExplanationError,
    RecordExplanationStore,
    RecordSnapshot,
    evaluate_explanation,
    snapshot_from_row,
)
from dashboard.records_quality import (
    NO_DATA,
    REASON_DURATION_EXCEEDS,
    STATUS_EXCEEDS,
    STATUS_OK,
    RecordQualityRow,
    ServicePosition,
)

COMPANY = "78021"
OTHER_COMPANY = "20202"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)


def snapshot(
    *,
    services: tuple[dict[str, object], ...] = (
        {"service_id": "501", "name": "Стрижка", "amount": 1},
    ),
    client_id: str | None = "4242",
    staff_id: str | None = "11",
    staff_name: str | None = "Анна",
    actual_minutes: float | None = 90,
    normative_minutes: float | None = 60,
) -> RecordSnapshot:
    return RecordSnapshot(
        services=services,
        client_id=client_id,
        staff_id=staff_id,
        staff_name=staff_name,
        actual_minutes=actual_minutes,
        normative_minutes=normative_minutes,
    )


def quality_row(**overrides) -> RecordQualityRow:
    values: dict[str, object] = {
        "day": DAY,
        "record_id": "777",
        "staff_id": "11",
        "staff_name": "Анна",
        "services": "Стрижка",
        "starts_at": datetime(2026, 11, 1, 10, 0, tzinfo=TZ),
        "actual_minutes": 90,
        "normative_minutes": 60,
        "overrun_minutes": 30,
        "status": STATUS_EXCEEDS,
        "reasons": (REASON_DURATION_EXCEEDS,),
        "note": None,
        "client_id": "4242",
        "service_positions": (
            ServicePosition(
                service_id="501", name="Стрижка", amount=1
            ),
        ),
    }
    values.update(overrides)
    return RecordQualityRow(**values)  # type: ignore[arg-type]


class RecordExplanationStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary.name) / "explanations.sqlite3"
        self.addCleanup(self._temporary.cleanup)

    def test_explanation_survives_reopening_storage(self) -> None:
        RecordExplanationStore(self.path).save(
            company_id=COMPANY,
            record_id="777",
            text="Согласованный перенос",
            snapshot=snapshot(),
        )

        reopened = RecordExplanationStore(self.path).load(COMPANY, "777")

        self.assertIsNotNone(reopened)
        assert reopened is not None
        self.assertEqual(reopened.text, "Согласованный перенос")
        self.assertEqual(reopened.status, EXPLAINED)
        self.assertTrue(reopened.is_explained)
        self.assertIsNotNone(reopened.updated_at)
        self.assertEqual(reopened.snapshot.normative_minutes, 60)

    def test_records_are_independent(self) -> None:
        store = RecordExplanationStore(self.path)
        store.save(
            company_id=COMPANY,
            record_id="777",
            text="Первое",
            snapshot=snapshot(),
        )

        self.assertIsNone(store.load(COMPANY, "888"))
        store.save(
            company_id=COMPANY,
            record_id="888",
            text="Второе",
            snapshot=snapshot(actual_minutes=120),
        )

        first = store.load(COMPANY, "777")
        second = store.load(COMPANY, "888")
        assert first is not None and second is not None
        self.assertEqual(first.text, "Первое")
        self.assertEqual(second.text, "Второе")
        self.assertEqual(first.snapshot.actual_minutes, 90)
        self.assertEqual(second.snapshot.actual_minutes, 120)

    def test_branches_are_independent(self) -> None:
        store = RecordExplanationStore(self.path)
        store.save(
            company_id=COMPANY,
            record_id="777",
            text="Филиал 78021",
            snapshot=snapshot(),
        )

        self.assertIsNone(store.load(OTHER_COMPANY, "777"))
        store.save(
            company_id=OTHER_COMPANY,
            record_id="777",
            text="Филиал 20202",
            snapshot=snapshot(actual_minutes=45),
        )

        first = store.load(COMPANY, "777")
        second = store.load(OTHER_COMPANY, "777")
        assert first is not None and second is not None
        self.assertEqual(first.text, "Филиал 78021")
        self.assertEqual(second.text, "Филиал 20202")
        self.assertEqual(len(store.load_for(COMPANY)), 1)
        self.assertEqual(len(store.load_for(OTHER_COMPANY)), 1)

    def test_empty_text_is_rejected_for_explained_status(self) -> None:
        store = RecordExplanationStore(self.path)

        for text in ("", "   ", "\n\t  "):
            with self.subTest(text=repr(text)):
                with self.assertRaisesRegex(
                    RecordExplanationError, "Пустое объяснение"
                ):
                    store.save(
                        company_id=COMPANY,
                        record_id="777",
                        text=text,
                        snapshot=snapshot(),
                    )
        self.assertIsNone(store.load(COMPANY, "777"))

    def test_missing_ids_are_rejected(self) -> None:
        store = RecordExplanationStore(self.path)

        with self.assertRaises(RecordExplanationError):
            store.save(
                company_id="",
                record_id="777",
                text="Текст",
                snapshot=snapshot(),
            )
        with self.assertRaises(RecordExplanationError):
            store.save(
                company_id=COMPANY,
                record_id="   ",
                text="Текст",
                snapshot=snapshot(),
            )

    def test_snapshot_is_stored_with_all_checked_fields(self) -> None:
        RecordExplanationStore(self.path).save(
            company_id=COMPANY,
            record_id="777",
            text="Проверено",
            snapshot=snapshot(
                services=(
                    {"service_id": "501", "name": "Стрижка", "amount": 2},
                    {"service_id": "502", "name": "Укладка", "amount": 1},
                ),
                client_id=None,
                actual_minutes=120,
                normative_minutes=90,
            ),
        )

        saved = RecordExplanationStore(self.path).load(COMPANY, "777")
        assert saved is not None
        stored = saved.snapshot
        self.assertEqual(len(stored.services), 2)
        self.assertEqual(stored.services[0]["amount"], 2)
        self.assertIsNone(stored.client_id)
        self.assertEqual(stored.staff_name, "Анна")
        self.assertEqual(stored.actual_minutes, 120)
        self.assertEqual(stored.normative_minutes, 90)

    def test_explanation_does_not_change_source_status(self) -> None:
        row = quality_row()
        store = RecordExplanationStore(self.path)
        store.save(
            company_id=COMPANY,
            record_id=row.record_id,
            text="Согласовано",
            snapshot=snapshot_from_row(row),
        )

        state = evaluate_explanation(
            store.load(COMPANY, row.record_id),
            snapshot_from_row(row),
        )

        # Исходная причина подсветки сохраняется.
        self.assertEqual(row.status, STATUS_EXCEEDS)
        self.assertTrue(row.is_problem)
        self.assertTrue(state.is_actual)

    def test_local_mode_does_not_invent_an_author(self) -> None:
        saved = RecordExplanationStore(self.path).save(
            company_id=COMPANY,
            record_id="777",
            text="Объяснение",
            snapshot=snapshot(),
        )

        self.assertIsNone(saved.author_id)
        self.assertIsNone(saved.author_name)
        self.assertFalse(saved.author_confirmed)
        self.assertIn("автор не подтверждён", LOCAL_MODE_NOTICE)

    def test_author_id_is_stored_when_provided_explicitly(self) -> None:
        saved = RecordExplanationStore(self.path).save(
            company_id=COMPANY,
            record_id="777",
            text="Объяснение",
            snapshot=snapshot(),
            author_id="42",
        )

        self.assertEqual(saved.author_id, "42")
        self.assertIsNone(saved.author_name)
        self.assertTrue(saved.author_confirmed)

    def test_repeated_save_keeps_created_at_and_updates_text(self) -> None:
        store = RecordExplanationStore(self.path)
        first = store.save(
            company_id=COMPANY,
            record_id="777",
            text="Первая версия",
            snapshot=snapshot(),
        )
        second = store.save(
            company_id=COMPANY,
            record_id="777",
            text="Вторая версия",
            snapshot=snapshot(),
        )

        self.assertEqual(first.created_at, second.created_at)
        self.assertEqual(store.load(COMPANY, "777").text, "Вторая версия")  # type: ignore[union-attr]

    def test_delete_removes_explanation(self) -> None:
        store = RecordExplanationStore(self.path)
        store.save(
            company_id=COMPANY,
            record_id="777",
            text="Текст",
            snapshot=snapshot(),
        )

        self.assertTrue(store.delete(COMPANY, "777"))
        self.assertIsNone(store.load(COMPANY, "777"))


class SnapshotRecheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary.name) / "explanations.sqlite3"
        self.addCleanup(self._temporary.cleanup)

    def store_explanation(self, row: RecordQualityRow) -> None:
        RecordExplanationStore(self.path).save(
            company_id=COMPANY,
            record_id=row.record_id,
            text="Проверено администратором",
            snapshot=snapshot_from_row(row),
        )

    def evaluate(self, row: RecordQualityRow):
        saved = RecordExplanationStore(self.path).load(COMPANY, row.record_id)
        return saved, evaluate_explanation(saved, snapshot_from_row(row))

    def test_reload_without_changes_keeps_status(self) -> None:
        row = quality_row()
        self.store_explanation(row)

        saved, state = self.evaluate(quality_row())

        self.assertIsNotNone(saved)
        self.assertTrue(state.is_actual)
        self.assertEqual(state.status, EXPLAINED)
        self.assertIsNone(state.message)

    def test_changed_normative_requires_recheck_and_keeps_text(self) -> None:
        row = quality_row()
        self.store_explanation(row)

        saved, state = self.evaluate(quality_row(normative_minutes=45))

        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertFalse(state.is_actual)
        self.assertEqual(state.status, NEEDS_RECHECK)
        self.assertEqual(saved.text, "Проверено администратором")
        self.assertIn("требуется повторная проверка", state.message or "")

    def test_changed_services_quantity_requires_recheck(self) -> None:
        row = quality_row()
        self.store_explanation(row)

        _, state = self.evaluate(
            quality_row(
                service_positions=(
                    ServicePosition(service_id="501", name="Стрижка", amount=2),
                )
            )
        )

        self.assertEqual(state.status, NEEDS_RECHECK)

    def test_changed_client_id_requires_recheck(self) -> None:
        row = quality_row()
        self.store_explanation(row)

        _, state = self.evaluate(quality_row(client_id=None))

        self.assertEqual(state.status, NEEDS_RECHECK)

    def test_changed_staff_or_actual_duration_requires_recheck(self) -> None:
        for overrides in (
            {"staff_id": "12", "staff_name": "Борис"},
            {"actual_minutes": 120, "overrun_minutes": 60},
        ):
            with self.subTest(overrides=overrides):
                row = quality_row(record_id="900")
                self.store_explanation(row)
                _, state = self.evaluate(
                    quality_row(record_id="900", **overrides)
                )
                self.assertEqual(state.status, NEEDS_RECHECK)

    def test_snapshot_from_row_captures_all_checked_fields(self) -> None:
        row = quality_row(
            services="Стрижка, Укладка",
            service_positions=(
                ServicePosition(service_id="501", name="Стрижка", amount=2),
                ServicePosition(service_id="502", name="Укладка", amount=1),
            ),
        )

        facts = snapshot_from_row(row)

        self.assertEqual(len(facts.services), 2)
        self.assertEqual(facts.services[0]["amount"], 2)
        self.assertEqual(facts.client_id, "4242")
        self.assertEqual(facts.staff_id, "11")
        self.assertEqual(facts.staff_name, "Анна")
        self.assertEqual(facts.actual_minutes, 90)
        self.assertEqual(facts.normative_minutes, 60)

    def test_row_without_explanation_is_not_actual(self) -> None:
        state = evaluate_explanation(None, snapshot_from_row(quality_row()))

        self.assertIsNone(state.explanation)
        self.assertFalse(state.is_actual)
        self.assertEqual(state.status, "")

    def test_ok_row_does_not_require_attention(self) -> None:
        row = quality_row(status=STATUS_OK, reasons=(), overrun_minutes=0)

        self.assertFalse(row.requires_attention)


if __name__ == "__main__":
    unittest.main()
