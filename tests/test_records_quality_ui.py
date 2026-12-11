from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.record_explanations import RecordExplanationStore, snapshot_from_row
from dashboard.records_quality import (
    REASON_DURATION_EXCEEDS,
    REASON_NO_CLIENT,
    REASON_NO_SERVICES,
    STATUS_EXCEEDS,
    STATUS_NEEDS_REVIEW,
    STATUS_NO_NORMATIVE,
    STATUS_OK,
    RecordQualityRow,
    RecordsQuality,
    ServicePosition,
)
from dashboard.records_quality_ui import QUALITY_TABLE_KEY

APP_SCRIPT = """
from dashboard.records_quality_ui import render_records_quality
render_records_quality(
    __import__("streamlit").session_state["quality"],
    store=__import__("streamlit").session_state["store"],
)
"""

DISPLAY_COLUMNS = [
    "Дата",
    "record_id",
    "Мастер",
    "Услуги",
    "Начало",
    "Факт, мин",
    "Норматив, мин",
    "Превышение, мин",
    "Статус",
    "Причины проверки",
    "Объяснение",
    "Статус объяснения",
    "Автор",
]

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)


def row(
    record_id: str = "1",
    staff: str = "Анна",
    status: str = STATUS_OK,
    reasons: tuple[str, ...] = (),
    actual: float | None = 60,
    normative: float | None = 60,
    overrun: float | None = 0,
    note: str | None = None,
    client_id: str | None = "4242",
) -> RecordQualityRow:
    return RecordQualityRow(
        day=date(2026, 10, 31),
        record_id=record_id,
        staff_id="11",
        staff_name=staff,
        services="Стрижка",
        starts_at=datetime(2026, 10, 31, 10, 0, tzinfo=timezone(timedelta(hours=3))),
        actual_minutes=actual,
        normative_minutes=normative,
        overrun_minutes=overrun,
        status=status,
        reasons=reasons,
        note=note,
        client_id=client_id,
        service_positions=(
            ServicePosition(service_id="501", name="Стрижка", amount=1),
        ),
    )


def quality_with(rows: list[RecordQualityRow]) -> RecordsQuality:
    return RecordsQuality(
        company_id="78021",
        days=(date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)),
        rows=tuple(rows),
        technical_staff_ids=("1652036",),
    )


def run_screen(
    quality: RecordsQuality,
    store: RecordExplanationStore | None = None,
) -> AppTest:
    app = AppTest.from_string(APP_SCRIPT)
    app.session_state["quality"] = quality
    app.session_state["store"] = store
    app.run(timeout=60)
    return app


class RecordsQualityScreenTests(unittest.TestCase):
    @requires_streamlit
    def test_required_columns_are_shown(self) -> None:
        app = run_screen(quality_with([row()]))

        self.assertEqual(list(app.exception), [])
        frame = app.dataframe[0].value
        self.assertEqual(list(frame.columns), DISPLAY_COLUMNS)
        record = frame.to_dict("records")[0]
        self.assertEqual(record["record_id"], "1")
        self.assertEqual(record["Начало"], "10:00")
        self.assertEqual(record["Факт, мин"], "60")
        self.assertEqual(record["Норматив, мин"], "60")

    @requires_streamlit
    def test_overrun_row_shows_positive_delta_and_reason(self) -> None:
        app = run_screen(
            quality_with(
                [
                    row(
                        status=STATUS_EXCEEDS,
                        reasons=(REASON_DURATION_EXCEEDS,),
                        actual=90,
                        normative=60,
                        overrun=30,
                    )
                ]
            )
        )
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Превышение, мин"], "+30")
        self.assertIn("больше норматива", record["Причины проверки"])

    @requires_streamlit
    def test_no_normative_is_not_an_overrun(self) -> None:
        app = run_screen(
            quality_with(
                [
                    row(
                        status=STATUS_NO_NORMATIVE,
                        reasons=(),
                        actual=120,
                        normative=None,
                        overrun=None,
                        note="Тайминг отсутствует.",
                    )
                ]
            )
        )
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Статус"], "Нет норматива")
        self.assertEqual(record["Норматив, мин"], "нет данных")
        self.assertEqual(record["Превышение, мин"], "—")
        self.assertEqual(record["Причины проверки"], "нет данных")

    @requires_streamlit
    def test_complex_record_shows_review_status(self) -> None:
        app = run_screen(
            quality_with(
                [
                    row(
                        status=STATUS_NEEDS_REVIEW,
                        normative=None,
                        overrun=None,
                    )
                ]
            )
        )
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Статус"], "Норматив требует проверки")
        self.assertEqual(record["Превышение, мин"], "—")

    @requires_streamlit
    def test_multiple_reasons_are_listed_together(self) -> None:
        app = run_screen(
            quality_with(
                [
                    row(
                        record_id="7",
                        status=STATUS_EXCEEDS,
                        reasons=(REASON_NO_CLIENT, REASON_DURATION_EXCEEDS),
                        actual=90,
                        normative=60,
                        overrun=30,
                    )
                ]
            )
        )
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertIn("Нет client_id", record["Причины проверки"])
        self.assertIn("больше норматива", record["Причины проверки"])

    @requires_streamlit
    def test_only_problems_filter_keeps_problem_rows(self) -> None:
        app = run_screen(
            quality_with(
                [
                    row("1", "Анна"),
                    row(
                        "2",
                        "Борис",
                        status=STATUS_EXCEEDS,
                        reasons=(REASON_DURATION_EXCEEDS,),
                        actual=90,
                        normative=60,
                        overrun=30,
                    ),
                ]
            )
        )
        self.assertEqual(len(app.dataframe[0].value), 2)

        app.checkbox(key=f"records-quality-only-problems-78021").set_value(
            True
        ).run(timeout=60)

        records = app.dataframe[0].value.to_dict("records")
        self.assertEqual([item["record_id"] for item in records], ["2"])

    @requires_streamlit
    def test_summary_and_technical_staff_note(self) -> None:
        app = run_screen(
            quality_with(
                [
                    row("1"),
                    row(
                        "2",
                        status=STATUS_EXCEEDS,
                        reasons=(REASON_NO_SERVICES,),
                        normative=None,
                        overrun=None,
                    ),
                ]
            )
        )
        caption = " ".join(item.value for item in app.caption)

        self.assertIn("Всего записей: 2", caption)
        self.assertIn("Проблемных: 1", caption)
        self.assertIn("Предварительная запись", caption)
        self.assertIn("1652036", caption)

    @requires_streamlit
    def test_empty_period_is_info_not_error(self) -> None:
        app = run_screen(quality_with([]))

        self.assertEqual(list(app.exception), [])
        self.assertEqual(len(app.dataframe), 0)
        self.assertIn("Записей за период нет", " ".join(
            item.value for item in app.info
        ))


class ExplanationScreenTests(unittest.TestCase):
    """Сохранение и повторное отображение объяснения на экране."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary.name) / "explanations.sqlite3"
        self.addCleanup(self._temporary.cleanup)

    def store(self) -> RecordExplanationStore:
        return RecordExplanationStore(self.path)

    def problem_quality(self) -> RecordsQuality:
        return quality_with(
            [
                row(
                    "777",
                    "Анна",
                    status=STATUS_EXCEEDS,
                    reasons=(REASON_DURATION_EXCEEDS,),
                    actual=90,
                    normative=60,
                    overrun=30,
                )
            ]
        )

    @requires_streamlit
    def test_local_mode_notice_is_shown(self) -> None:
        app = run_screen(self.problem_quality(), store=self.store())

        warnings = " ".join(item.value for item in app.warning)
        self.assertIn("Локальный режим", warnings)
        self.assertIn("автор не подтверждён", warnings)

    @requires_streamlit
    def test_explanation_can_be_saved_and_seen_again(self) -> None:
        app = run_screen(self.problem_quality(), store=self.store())

        app.text_area(key="records-quality-explanation-text-78021-777").set_value(
            "Согласованный перенос"
        )
        app.button(key="records-quality-table-save-78021-777").click()
        app.run(timeout=60)

        success = " ".join(item.value for item in app.success)
        self.assertIn("Объяснено", success)
        stored = self.store().load("78021", "777")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored.text, "Согласованный перенос")
        self.assertIsNone(stored.author_id)

        # Повторное открытие экрана с тем же хранилищем.
        reopened = run_screen(self.problem_quality(), store=self.store())
        records = reopened.dataframe[0].value.to_dict("records")
        self.assertEqual(records[0]["Объяснение"], "Согласованный перенос")
        self.assertEqual(records[0]["Статус объяснения"], "Объяснено")
        self.assertEqual(records[0]["Автор"], "не подтверждён")

    @requires_streamlit
    def test_empty_explanation_is_rejected_on_screen(self) -> None:
        app = run_screen(self.problem_quality(), store=self.store())

        app.text_area(key="records-quality-explanation-text-78021-777").set_value(
            "   "
        )
        app.button(key="records-quality-table-save-78021-777").click()
        app.run(timeout=60)

        errors = " ".join(item.value for item in app.error)
        self.assertIn("Пустое объяснение", errors)
        self.assertIsNone(self.store().load("78021", "777"))

    @requires_streamlit
    def test_explanation_does_not_remove_problem_highlight(self) -> None:
        store = self.store()
        store.save(
            company_id="78021",
            record_id="777",
            text="Согласовано",
            snapshot=snapshot_from_row(row(
                "777",
                status=STATUS_EXCEEDS,
                reasons=(REASON_DURATION_EXCEEDS,),
                actual=90,
                normative=60,
                overrun=30,
            )),
        )
        app = run_screen(self.problem_quality(), store=store)
        record = app.dataframe[0].value.to_dict("records")[0]

        # Исходная причина подсветки сохраняется.
        self.assertEqual(record["Статус"], STATUS_EXCEEDS)
        self.assertIn("🔴", record["Причины проверки"])
        self.assertEqual(record["Статус объяснения"], "Объяснено")

    @requires_streamlit
    def test_without_explanation_filter_hides_explained_records(self) -> None:
        store = self.store()
        explained = row(
            "777",
            "Анна",
            status=STATUS_EXCEEDS,
            reasons=(REASON_DURATION_EXCEEDS,),
            actual=90,
            normative=60,
            overrun=30,
        )
        store.save(
            company_id="78021",
            record_id="777",
            text="Согласовано",
            snapshot=snapshot_from_row(explained),
        )
        unexplained = row(
            "888",
            "Борис",
            status=STATUS_EXCEEDS,
            reasons=(REASON_DURATION_EXCEEDS,),
            actual=100,
            normative=60,
            overrun=40,
        )
        quality = quality_with([explained, unexplained])

        app = run_screen(quality, store=store)
        self.assertEqual(len(app.dataframe[0].value), 2)

        app.checkbox(
            key="records-quality-without-explanation-78021"
        ).set_value(True).run(timeout=60)

        records = app.dataframe[0].value.to_dict("records")
        self.assertEqual([item["record_id"] for item in records], ["888"])

    @requires_streamlit
    def test_changed_snapshot_marks_recheck_on_screen(self) -> None:
        store = self.store()
        store.save(
            company_id="78021",
            record_id="777",
            text="Согласовано",
            snapshot=snapshot_from_row(row(
                "777",
                status=STATUS_EXCEEDS,
                reasons=(REASON_DURATION_EXCEEDS,),
                actual=90,
                normative=60,
                overrun=30,
            )),
        )
        # Норматив изменился — статус должен стать «Требует повторной проверки».
        changed = quality_with(
            [
                row(
                    "777",
                    "Анна",
                    status=STATUS_EXCEEDS,
                    reasons=(REASON_DURATION_EXCEEDS,),
                    actual=90,
                    normative=45,
                    overrun=45,
                )
            ]
        )
        app = run_screen(changed, store=store)
        record = app.dataframe[0].value.to_dict("records")[0]

        self.assertEqual(record["Объяснение"], "Согласовано")
        self.assertEqual(record["Статус объяснения"], "Требует повторной проверки")
        self.assertIn(
            "требуется повторная проверка",
            " ".join(item.value for item in app.warning).lower(),
        )


if __name__ == "__main__":
    unittest.main()