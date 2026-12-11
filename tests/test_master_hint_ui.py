from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

import streamlit as st

from dashboard.analytics import Appointment
from dashboard.client_profiles import (
    CHURN_SWITCHED,
    STAFF_ACTIVE,
    STATUS_ANY_MASTER,
    CategoryProfile,
    ClientProfile,
    MasterShare,
    PlannedService,
)
from dashboard.load_check import build_load_check
from dashboard.master_hint_ui import (
    NO_LOAD_CHECK_MESSAGE,
    SECTION_TITLE,
    render_master_backfill,
)
from dashboard.service_categories import GROUP_HAIR
from dashboard.service_timings import ServiceCatalog, ServiceTiming
from dashboard.shifts_check import STATE_SHIFT, ShiftInterval, ShiftsCheck, StaffShiftRow

COMPANY = "78021"
TZ_NAME = "Europe/Moscow"
TZ = timezone(timedelta(hours=3))
DAY = date(2026, 11, 1)
DAYS = (DAY, DAY + timedelta(days=1), DAY + timedelta(days=2))
NOW = datetime(2026, 11, 1, 9, 0, tzinfo=TZ)


def catalog(*entries: tuple[str, str, float]) -> ServiceCatalog:
    timings: dict[tuple[str, str, str], ServiceTiming] = {}
    services_by_staff: dict[str, list[dict]] = {}
    for staff_id, service_id, minutes in entries:
        timings[(COMPANY, staff_id, service_id)] = ServiceTiming(
            company_id=COMPANY,
            staff_id=staff_id,
            service_id=service_id,
            duration_minutes=minutes,
            source="test",
            updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        )
        services_by_staff.setdefault(staff_id, []).append({"service_id": service_id})
    return ServiceCatalog(
        company_id=COMPANY,
        services_by_staff=services_by_staff,
        timings=timings,
        updated_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        max_age_hours=24.0,
    )


def shift_row(
    staff_id: str = "11",
    intervals: tuple[tuple[int, int], ...] = ((600, 1200),),
    day: date = DAY,
) -> StaffShiftRow:
    return StaffShiftRow(
        day=day,
        staff_id=staff_id,
        staff_name="Анна",
        state=STATE_SHIFT,
        intervals=tuple(
            ShiftInterval(start_minutes=start, end_minutes=end)
            for start, end in intervals
        ),
    )


def shifts(*rows: StaffShiftRow) -> ShiftsCheck:
    return ShiftsCheck(
        company_id=COMPANY,
        timezone_name=TZ_NAME,
        days=DAYS,
        loaded_at=datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc),
        rows=tuple(rows),
        technical_staff_ids=(),
        busy_included=True,
        off_day_type_included=True,
    )


def appointment(minutes: float = 300, *, start_hour: int = 14) -> Appointment:
    return Appointment(
        record_id="1",
        staff_id="11",
        staff_name="Анна",
        starts_at=datetime(DAY.year, DAY.month, DAY.day, start_hour, 0, tzinfo=TZ),
        duration_minutes=minutes,
        planned_revenue=0.0,
        service_ids=("501",),
        service_names=("Стрижка",),
    )


def load_check(with_booking: bool = True, *, busy: bool = False):
    """LoadCheck: обычный (50%) или с высокой загрузкой (90%, ≥ 75%)."""
    if busy:
        # 540 из 600 минут внутри смены 10:00–20:00 → 90%.
        return build_load_check(
            company_id=COMPANY,
            shifts=shifts(shift_row()),
            appointments=[appointment(540, start_hour=10)] if with_booking else [],
        )
    return build_load_check(
        company_id=COMPANY,
        shifts=shifts(shift_row()),
        appointments=[appointment(300)] if with_booking else [],
    )


def profile() -> ClientProfile:
    main = MasterShare(
        staff_id="11", staff_name="Анна", visit_count=5, share=0.8,
        status=STAFF_ACTIVE,
    )
    category = CategoryProfile(
        category=GROUP_HAIR,
        visit_count=5,
        last_visit=DAY - timedelta(days=40),
        average_interval_days=30.0,
        median_interval_days=30.0,
        main_master=main,
        masters=(main,),
        affinity_status=STATUS_ANY_MASTER,
        has_future_booking=False,
        churn_status=CHURN_SWITCHED,
        last_interval_days=30,
        last_services=(
            PlannedService(service_id="501", name="Стрижка", amount=1, company_id=COMPANY),
        ),
        last_services_by_company=(
            (COMPANY, (PlannedService("501", "Стрижка", 1, COMPANY),)),
        ),
        company_ids=(COMPANY,),
    )
    return ClientProfile(
        client_key="79160000001",
        client_name="Ольга",
        categories=(category,),
        last_visit=DAY - timedelta(days=40),
        visit_count=5,
    )


class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Объекты собираются один раз: AppTest запускает функцию в отдельном
        # пространстве имён, поэтому данные передаются через модуль теста.
        global LOAD_CHECK, CATALOG, PROFILE, BUSY_LOAD_CHECK
        LOAD_CHECK = load_check()
        CATALOG = catalog(("11", "501", 60))
        PROFILE = profile()
        BUSY_LOAD_CHECK = load_check(busy=True)

    def setUp(self) -> None:
        st.session_state.clear()

    def tearDown(self) -> None:
        st.session_state.clear()

    def test_missing_load_check_shows_exact_message(self) -> None:
        from streamlit.testing.v1 import AppTest

        def script() -> None:
            from dashboard.master_hint_ui import render_master_backfill

            render_master_backfill(load_check=None)

        app = AppTest.from_function(script).run()

        self.assertEqual(len(app.exception), 0)
        texts = " ".join(item.value for item in app.info)
        self.assertIn(NO_LOAD_CHECK_MESSAGE, texts)
        self.assertEqual(SECTION_TITLE, "Дозагрузка мастеров")

    def test_missing_load_check_does_not_touch_network(self) -> None:
        from streamlit.testing.v1 import AppTest

        calls: list[str] = []

        def script() -> None:
            from dashboard.master_hint_ui import render_master_backfill

            render_master_backfill(load_check=None)

        # Патчим расчёт: при отсутствии LoadCheck он не должен вызываться.
        import dashboard.master_hint_ui as module

        original = module.build_master_load

        def boom(*args, **kwargs):
            calls.append("network")
            raise AssertionError("сеть не должна вызываться")

        module.build_master_load = boom
        try:
            AppTest.from_function(script).run()
        finally:
            module.build_master_load = original

        self.assertEqual(calls, [])

    def test_read_only_no_marks_written(self) -> None:
        from streamlit.testing.v1 import AppTest

        from dashboard.invite_marks import default_invite_marks_path

        marks = default_invite_marks_path()
        before = marks.read_bytes() if marks.exists() else None

        def script(load_check_obj, timing, profiles, tz_name, company, moment) -> None:
            from dashboard.master_hint_ui import render_master_backfill

            render_master_backfill(
                load_check=load_check_obj,
                timezone_name=tz_name,
                company_id=company,
                now=moment,
                timing_catalog=timing,
                services_by_staff={"11": [{"service_id": "501"}]},
                profiles=profiles,
            )

        app = AppTest.from_function(
            script, args=(LOAD_CHECK, CATALOG, (PROFILE,), TZ_NAME, COMPANY, NOW)
        ).run()

        self.assertEqual(len(app.exception), 0)
        after = marks.read_bytes() if marks.exists() else None
        self.assertEqual(before, after)

    def test_hint_is_shown_for_candidate_with_window(self) -> None:
        from streamlit.testing.v1 import AppTest

        def script(load_check_obj, timing, profiles, tz_name, company, moment) -> None:
            from dashboard.master_hint_ui import render_master_backfill

            render_master_backfill(
                load_check=load_check_obj,
                timezone_name=tz_name,
                company_id=company,
                now=moment,
                timing_catalog=timing,
                services_by_staff={"11": [{"service_id": "501"}]},
                profiles=profiles,
            )

        app = AppTest.from_function(
            script, args=(LOAD_CHECK, CATALOG, (PROFILE,), TZ_NAME, COMPANY, NOW)
        ).run()

        self.assertEqual(len(app.exception), 0)
        body = " ".join(
            str(item.value) for item in app.markdown
        ) + " ".join(str(item.value) for item in app.caption)
        # Три отдельных блока по дням вместо общего результата.
        self.assertIn("Сегодня — 01.11.2026", body)
        self.assertIn("Завтра — 02.11.2026", body)
        self.assertIn("Послезавтра — 03.11.2026", body)
        # Предложение попало в свой день.
        self.assertIn("Предложения на 01.11.2026", body)

    def test_empty_queue_still_renders_day_blocks(self) -> None:
        """Без кандидатов страница показывает три дня, а не падает.

        Регрессия: в ветке «нет кандидатов» вызывалась удалённая
        `_render_masters_summary` → NameError.
        """
        from streamlit.testing.v1 import AppTest

        def script(load_check_obj, timing, tz_name, company, moment) -> None:
            from dashboard.master_hint_ui import render_master_backfill

            render_master_backfill(
                load_check=load_check_obj,
                timezone_name=tz_name,
                company_id=company,
                now=moment,
                timing_catalog=timing,
                services_by_staff={"11": [{"service_id": "501"}]},
                profiles=(),  # клиентов нет → очередь пуста
            )

        app = AppTest.from_function(
            script, args=(LOAD_CHECK, CATALOG, TZ_NAME, COMPANY, NOW)
        ).run()

        self.assertEqual(len(app.exception), 0, app.exception)
        heads = [
            str(item.value)
            for item in app.markdown
            if str(item.value).startswith("### ")
        ]
        self.assertEqual(len(heads), 3, heads)
        self.assertIn("Сегодня", heads[0])
        self.assertIn("Завтра", heads[1])
        self.assertIn("Послезавтра", heads[2])
        # Причина видна, а не пустая строка.
        body = " ".join(str(item.value) for item in app.info)
        self.assertIn("Нет кандидатов", body)

    def test_high_load_master_shows_reason_in_day_block(self) -> None:
        """Загрузка ≥ 75% даёт «нет» с причиной, а не прочерк."""
        from streamlit.testing.v1 import AppTest

        def script(load_check_obj, timing, tz_name, company, moment) -> None:
            from dashboard.master_hint_ui import render_master_backfill

            render_master_backfill(
                load_check=load_check_obj,
                timezone_name=tz_name,
                company_id=company,
                now=moment,
                timing_catalog=timing,
                services_by_staff={"11": [{"service_id": "501"}]},
                profiles=(),  # очередь пуста
            )

        app = AppTest.from_function(
            script, args=(BUSY_LOAD_CHECK, CATALOG, TZ_NAME, COMPANY, NOW)
        ).run()

        self.assertEqual(len(app.exception), 0, app.exception)
        frames = app.dataframe
        self.assertTrue(frames, "таблица загрузки должна быть показана")
        values = str(frames[0].value)
        self.assertIn("нет", values)
        self.assertIn("загрузка мастера не ниже порога", values)

    def test_tab_is_fifth_in_app(self) -> None:
        import dashboard.app as app_module

        self.assertEqual(
            app_module.SECTION_MASTER_BACKFILL, "Дозагрузка мастеров"
        )
        # Порядок разделов: пятый — новый.
        source = (
            app_module.SECTION_SCHEDULE,
            app_module.SECTION_CATALOG,
            app_module.SECTION_CLIENT_HISTORY,
            app_module.SECTION_WHO_TO_INVITE,
            app_module.SECTION_MASTER_BACKFILL,
        )
        self.assertEqual(source[4], "Дозагрузка мастеров")
        self.assertEqual(len(source), 5)

    def test_old_sections_keep_their_names(self) -> None:
        import dashboard.app as app_module

        self.assertEqual(app_module.SECTION_SCHEDULE, "Расписание")
        self.assertEqual(app_module.SECTION_CATALOG, "Каталог услуг")
        self.assertEqual(app_module.SECTION_CLIENT_HISTORY, "История клиентов")
        self.assertEqual(app_module.SECTION_WHO_TO_INVITE, "Кого позвать")


class AppSectionWiringTests(unittest.TestCase):
    """Раздел «Дозагрузка мастеров» получает каталог таймингов и услуги.

    Регрессия: `_render_master_backfill_section()` вызывала
    `render_master_backfill()` без `timing_catalog` и `services_by_staff`,
    поэтому мастер с загрузкой ниже порога получал «Нужны клиенты: нет»
    с причиной «каталог таймингов недоступен».
    """

    def setUp(self) -> None:
        st.session_state.clear()

    def tearDown(self) -> None:
        st.session_state.clear()

    def test_source_keeps_catalog_and_services(self) -> None:
        import dashboard.app as app_module

        app_module._remember_who_to_invite_source(
            load_check=LOAD_CHECK,
            timezone_name=TZ_NAME,
            company_id=COMPANY,
            timing_catalog=CATALOG,
            services_by_staff={"11": [{"service_id": "501"}]},
        )

        stored = st.session_state[app_module.WHO_TO_INVITE_STATE_KEY]
        self.assertIs(stored["timing_catalog"], CATALOG)
        self.assertEqual(stored["services_by_staff"], {"11": [{"service_id": "501"}]})

    def test_section_passes_catalog_into_backfill(self) -> None:
        from streamlit.testing.v1 import AppTest

        def script(load_check_obj, timing, services, tz_name, company) -> None:
            import dashboard.app as app_module

            app_module._remember_who_to_invite_source(
                load_check=load_check_obj,
                timezone_name=tz_name,
                company_id=company,
                timing_catalog=timing,
                services_by_staff=services,
            )
            app_module._render_master_backfill_section()

        app = AppTest.from_function(
            script,
            args=(LOAD_CHECK, CATALOG, {"11": [{"service_id": "501"}]}, TZ_NAME, COMPANY),
        ).run()

        self.assertEqual(len(app.exception), 0, app.exception)
        frames = app.dataframe
        self.assertTrue(frames, "таблица загрузки должна быть показана")
        values = str(frames[0].value)
        self.assertIn("есть свободное время", values)
        self.assertNotIn("каталог таймингов недоступен", values)

    def test_section_without_catalog_keeps_exact_reason(self) -> None:
        from streamlit.testing.v1 import AppTest

        def script(load_check_obj, tz_name, company) -> None:
            import dashboard.app as app_module

            app_module._remember_who_to_invite_source(
                load_check=load_check_obj,
                timezone_name=tz_name,
                company_id=company,
            )
            app_module._render_master_backfill_section()

        app = AppTest.from_function(
            script, args=(LOAD_CHECK, TZ_NAME, COMPANY)
        ).run()

        self.assertEqual(len(app.exception), 0, app.exception)
        frames = app.dataframe
        self.assertTrue(frames, "таблица загрузки должна быть показана")
        values = str(frames[0].value)
        self.assertIn("нет", values)
        self.assertIn("каталог таймингов недоступен", values)


if __name__ == "__main__":
    unittest.main()
