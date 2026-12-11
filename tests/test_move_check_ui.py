from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

try:
    from streamlit.testing.v1 import AppTest
except ImportError:  # Streamlit нужен только экрану.
    AppTest = None

from dashboard.move_check import (
    NO_SCENARIOS_MESSAGE,
    PRELIMINARY_NOTICE,
    STATUS_PRELIMINARY,
    MoveCheck,
    MoveScenario,
)
from dashboard.move_check_ui import row_to_display

APP_SCRIPT = """
from dashboard.move_check_ui import render_move_check
render_move_check(__import__("streamlit").session_state["move_check"])
"""

TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)

requires_streamlit = unittest.skipIf(
    AppTest is None,
    "Экранный тест требует Streamlit: pip install -r dashboard\\requirements.txt",
)


def scenario(
    record_id: str = "1",
    shift: int = -30,
    before: int = 0,
    after: int = 1,
    scenario_type: str = "Основной сценарий",
) -> MoveScenario:
    old_start = datetime(2026, 11, 1, 10, 30, tzinfo=TZ)
    return MoveScenario(
        staff_id="11",
        staff_name="Анна",
        record_id=record_id,
        appointment_service="Стрижка",
        old_start=old_start,
        new_start=old_start + timedelta(minutes=shift),
        shift_minutes=shift,
        free_before=(
            (datetime(2026, 11, 1, 10, 0, tzinfo=TZ),
             datetime(2026, 11, 1, 10, 30, tzinfo=TZ)),
        ),
        free_after=(
            (datetime(2026, 11, 1, 10, 30, tzinfo=TZ),
             datetime(2026, 11, 1, 12, 0, tzinfo=TZ)),
        ),
        target_service_id="501",
        target_service_name="Целевая услуга",
        target_normative_minutes=90.0,
        capacity_before=before,
        capacity_after=after,
        capacity_gain=after - before,
        reason="Подтверждён прирост вместимости для целевой услуги.",
        scenario_type=scenario_type,
        status=STATUS_PRELIMINARY,
    )


def move_check_with(
    scenarios: list[MoveScenario],
    excluded: tuple[str, ...] = (),
) -> MoveCheck:
    return MoveCheck(
        company_id="78021",
        day=DAY,
        timezone_name="Europe/Moscow",
        scenarios=tuple(scenarios),
        status=STATUS_PRELIMINARY,
        constraints_confirmed=False,
        technical_staff_ids=("1652036",),
        candidates_considered=3,
        excluded_record_ids=excluded,
    )


def run_screen(move_check: MoveCheck) -> AppTest:
    app = AppTest.from_string(APP_SCRIPT)
    app.session_state["move_check"] = move_check
    app.run(timeout=60)
    return app


class MoveCheckScreenTests(unittest.TestCase):
    @requires_streamlit
    def test_scenario_columns_and_values(self) -> None:
        app = run_screen(move_check_with([scenario()]))

        self.assertEqual(list(app.exception), [])
        record = app.dataframe[0].value.to_dict("records")[0]
        self.assertEqual(record["Мастер"], "Анна")
        self.assertEqual(record["record_id"], "1")
        self.assertEqual(record["Перемещаемая услуга"], "Стрижка")
        self.assertEqual(record["Было"], "10:30")
        self.assertEqual(record["Станет"], "10:00")
        self.assertEqual(record["Смещение, мин"], "-30")
        self.assertEqual(record["Целевая услуга"], "Целевая услуга")
        self.assertEqual(record["Норматив, мин"], "90")
        self.assertEqual(record["Вместимость до"], 0)
        self.assertEqual(record["Вместимость после"], 1)
        self.assertEqual(record["Статус"], STATUS_PRELIMINARY)

    @requires_streamlit
    def test_preliminary_status_is_always_shown(self) -> None:
        app = run_screen(move_check_with([scenario()]))

        warnings = " ".join(item.value for item in app.warning)
        self.assertIn(PRELIMINARY_NOTICE, warnings)
        self.assertIn("ручной", warnings)
        self.assertIn("не передаётся в подбор клиентов", warnings)
        self.assertIn(
            "Статус: " + STATUS_PRELIMINARY,
            " ".join(item.value for item in app.caption),
        )

    @requires_streamlit
    def test_no_scenarios_is_stated_explicitly(self) -> None:
        app = run_screen(move_check_with([], excluded=("9", "10")))

        infos = " ".join(item.value for item in app.info)
        self.assertIn(NO_SCENARIOS_MESSAGE, infos)
        self.assertEqual(len(app.dataframe), 0)
        captions = " ".join(item.value for item in app.caption)
        self.assertIn("Не рассматривались", captions)

    @requires_streamlit
    def test_alternative_conflict_is_labelled(self) -> None:
        app = run_screen(
            move_check_with(
                [
                    scenario("1"),
                    scenario("2", scenario_type="Альтернатива"),
                ]
            )
        )

        records = app.dataframe[0].value.to_dict("records")
        self.assertEqual([item["Тип"] for item in records],
                         ["Основной сценарий", "Альтернатива"])

    @requires_streamlit
    def test_technical_staff_note_is_shown(self) -> None:
        app = run_screen(move_check_with([scenario()]))

        captions = " ".join(item.value for item in app.caption)
        self.assertIn("Предварительная запись", captions)
        self.assertIn("1652036", captions)


class MoveDisplayTests(unittest.TestCase):
    def test_free_intervals_are_rendered(self) -> None:
        display = row_to_display(scenario())

        self.assertEqual(display["Свободно до"], "10:00–10:30")
        self.assertEqual(display["Свободно после"], "10:30–12:00")

    def test_positive_shift_has_plus_sign(self) -> None:
        display = row_to_display(scenario(shift=15))

        self.assertEqual(display["Смещение, мин"], "+15")

    def test_unknown_normative_is_no_data(self) -> None:
        item = scenario()
        replaced = MoveScenario(**{**item.__dict__, "target_normative_minutes": None})

        self.assertEqual(row_to_display(replaced)["Норматив, мин"], "нет данных")


if __name__ == "__main__":
    unittest.main()
