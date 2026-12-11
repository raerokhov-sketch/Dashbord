from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dashboard.client_profiles import (
    CATEGORY_KEYS,
    CHURN_NO_DATA,
    CHURN_STOPPED,
    CHURN_SWITCHED,
    CONFIRMATION_LEAD_HOURS,
    FUTURE_ATTENDANCE_CONFIRMED,
    FUTURE_ATTENDANCE_PENDING,
    FUTURE_BOOKING_HORIZON_DAYS,
    MIN_VISITS_FOR_AFFINITY,
    PERSONAL_MASTER_SHARE,
    RECENT_VISITS_MIN,
    RECENT_VISITS_WINDOW,
    STAFF_STATUS_HINT,
    STATUS_ANY_MASTER,
    STATUS_LOW_DATA,
    STATUS_NO_MASTER_DATA,
    STATUS_PERSONAL,
    STAFF_ACTIVE,
    STAFF_DISMISSED,
    STAFF_INACTIVE,
    STAFF_UNKNOWN,
    UNCATEGORIZED,
    build_client_profile,
    category_catalog,
    dismissed_staff_ids,
    load_client_profiles_page,
    profile_summary_rows,
    resolve_category,
    staff_statuses,
)
from dashboard.services_catalog import ServiceCatalogRow, StaffRecord
from dashboard.visit_history import (
    ALL_COMPANIES,
    ClientVisit,
    VisitHistoryStore,
    sync_all_visit_history_paged,
)


TZ = timezone(timedelta(hours=3))
START = date(2025, 1, 1)
END = date(2026, 12, 31)
TODAY = date(2026, 11, 5)
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=TZ)
CLIENT = "79163114859"

HAIR = "Парикмахерский зал"
NAILS = "Ногтевой сервис"
COSMETOLOGY = "Косметология"

# Статусы мастеров, подтверждённых в источнике данных: без подтверждения
# мастер не становится «персональным», даже при 100% визитов.
ACTIVE_STAFF = {
    "11": STAFF_ACTIVE,
    "22": STAFF_ACTIVE,
    "33": STAFF_ACTIVE,
}


def visit(
    record_id: str,
    starts_at: str,
    *,
    staff_id: str | None = "11",
    staff_name: str = "Анна",
    services: tuple[dict, ...] = (),
) -> ClientVisit:
    return ClientVisit(
        company_id="78021",
        company_title="Салон",
        record_id=record_id,
        client_id="5",
        client_key=CLIENT,
        client_name="Иван",
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=starts_at,
        status="Состоялся",
        services=services,
    )


def hair(name: str = "Женская стрижка") -> dict:
    return {"service_id": "101", "name": name, "amount": 1}


def nails(name: str = "Маникюр классический") -> dict:
    return {"service_id": "201", "name": name, "amount": 1}


def cosmetology(name: str = "Чистка лица") -> dict:
    return {"service_id": "301", "name": name, "amount": 1}


def profile(visits, **kwargs):
    """Профиль по умолчанию с подтверждёнными статусами мастеров.

    Статус мастера влияет на «персонального мастера», поэтому по умолчанию
    мастера считаются активными; тесты про неизвестный статус передают свой
    набор явно.
    """
    kwargs.setdefault("statuses", ACTIVE_STAFF)
    return build_client_profile(
        visits, CLIENT, client_name="Иван", today=TODAY, **kwargs
    )


class CategorySeparationTests(unittest.TestCase):
    def test_categories_are_counted_separately(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-10T10:00:00", services=(hair(),)),
                visit("2", "2026-02-10T10:00:00", services=(hair(),)),
                visit("3", "2026-03-10T10:00:00", services=(hair(),)),
                visit("4", "2026-04-10T10:00:00", services=(nails(),)),
            ]
        )

        hair_profile = result.category(HAIR)
        nails_profile = result.category(NAILS)
        self.assertIsNotNone(hair_profile)
        self.assertIsNotNone(nails_profile)
        self.assertEqual(hair_profile.visit_count, 3)
        self.assertEqual(nails_profile.visit_count, 1)
        # Категории не смешиваются: суммы по категориям не складываются в одно.
        self.assertEqual(result.visit_count, 4)

    def test_one_visit_with_two_categories_counts_once_per_category(self) -> None:
        result = profile(
            [
                visit(
                    "1",
                    "2026-01-10T10:00:00",
                    services=(hair(), nails()),
                )
            ]
        )

        self.assertEqual(result.category(HAIR).visit_count, 1)
        self.assertEqual(result.category(NAILS).visit_count, 1)
        # Но это один визит клиента, а не два.
        self.assertEqual(result.visit_count, 1)

    def test_intervals_computed_inside_category_only(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", services=(hair(),)),
                # Визит в другой категории не разрывает интервал стрижек.
                visit("2", "2026-01-11T10:00:00", services=(nails(),)),
                visit("3", "2026-01-31T10:00:00", services=(hair(),)),
            ]
        )

        hair_profile = result.category(HAIR)
        self.assertEqual(hair_profile.visit_count, 2)
        self.assertEqual(hair_profile.average_interval_days, 30.0)
        self.assertEqual(hair_profile.median_interval_days, 30.0)

    def test_median_differs_from_average_when_intervals_skew(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", services=(hair(),)),
                visit("2", "2026-01-11T10:00:00", services=(hair(),)),
                visit("3", "2026-01-31T10:00:00", services=(hair(),)),
                visit("4", "2026-03-01T10:00:00", services=(hair(),)),
            ]
        )

        hair_profile = result.category(HAIR)
        # Интервалы 10, 20, 29 дней.
        self.assertEqual(hair_profile.average_interval_days, 19.7)
        self.assertEqual(hair_profile.median_interval_days, 20.0)

    def test_last_visit_is_per_category(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-10T10:00:00", services=(hair(),)),
                visit("2", "2026-05-10T10:00:00", services=(nails(),)),
            ]
        )

        self.assertEqual(result.category(HAIR).last_visit, date(2026, 1, 10))
        self.assertEqual(result.category(NAILS).last_visit, date(2026, 5, 10))
        self.assertEqual(result.last_visit, date(2026, 5, 10))

    def test_unknown_service_falls_back_to_uncategorized(self) -> None:
        result = profile(
            [visit("1", "2026-01-10T10:00:00", services=({"name": "Загадка"},))]
        )

        self.assertIsNotNone(result.category(UNCATEGORIZED))


class MainMasterShareTests(unittest.TestCase):
    def test_share_is_computed_inside_category(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="11", staff_name="Анна", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="11", staff_name="Анна", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
                # Другая категория не влияет на долю мастера в стрижках.
                visit("4", "2026-04-01T10:00:00", staff_id="33", staff_name="Вера", services=(nails(),)),
            ]
        )

        hair_profile = result.category(HAIR)
        self.assertEqual(hair_profile.main_master_id, "11")
        self.assertEqual(hair_profile.main_master_name, "Анна")
        self.assertEqual(hair_profile.main_master.visit_count, 2)
        self.assertAlmostEqual(hair_profile.share, 2 / 3)
        self.assertEqual(hair_profile.masters[0].staff_id, "11")

    def test_seventy_percent_is_personal_master(self) -> None:
        # 7 из 10 визитов у Анны, но в окне последних визитов она уже не
        # основная: актуальный мастер считается по недавним визитам.
        visits = [
            visit(f"{index}", f"2026-0{index}-01T10:00:00", staff_id="11", services=(hair(),))
            for index in range(1, 8)
        ] + [
            visit("90", "2026-08-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
            visit("91", "2026-09-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
            visit("92", "2026-10-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
        ]
        result = profile(visits)
        hair_profile = result.category(HAIR)

        # По всей истории 7 из 10 = 70%, но в последних пяти визитах 3 из 5
        # у Бориса, поэтому персональным мастером он не становится.
        self.assertAlmostEqual(hair_profile.history_share, 0.7)
        self.assertAlmostEqual(hair_profile.share, 0.6)
        self.assertEqual(hair_profile.affinity_status, STATUS_ANY_MASTER)
        self.assertEqual(PERSONAL_MASTER_SHARE, 0.7)

    def test_recent_seventy_percent_is_personal(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="11", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="11", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
                visit("4", "2026-04-01T10:00:00", staff_id="11", services=(hair(),)),
                visit("5", "2026-05-01T10:00:00", staff_id="11", services=(hair(),)),
            ]
        )

        hair_profile = result.category(HAIR)
        # В окне последних визитов 4 из 5 у Анны = 80%.
        self.assertAlmostEqual(hair_profile.share, 0.8)
        self.assertEqual(hair_profile.main_master_id, "11")
        self.assertEqual(hair_profile.affinity_status, STATUS_PERSONAL)

    def test_share_below_threshold_is_not_personal(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="11", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="11", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
                visit("4", "2026-04-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
            ]
        )

        hair_profile = result.category(HAIR)
        self.assertAlmostEqual(hair_profile.share, 0.5)
        self.assertEqual(hair_profile.affinity_status, STATUS_ANY_MASTER)

    def test_single_master_with_enough_visits_is_personal(self) -> None:
        result = profile(
            [
                visit(f"{index}", f"2026-0{index}-10T10:00:00", services=(hair(),))
                for index in range(1, 4)
            ]
        )

        hair_profile = result.category(HAIR)
        self.assertEqual(hair_profile.affinity_status, STATUS_PERSONAL)
        self.assertEqual(hair_profile.share, 1.0)


class LowDataTests(unittest.TestCase):
    def test_two_visits_is_low_data_even_with_one_master(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", services=(hair(),)),
            ]
        )

        hair_profile = result.category(HAIR)
        self.assertEqual(hair_profile.share, 1.0)
        self.assertEqual(hair_profile.affinity_status, STATUS_LOW_DATA)
        self.assertEqual(MIN_VISITS_FOR_AFFINITY, 3)

    def test_single_visit_is_low_data(self) -> None:
        result = profile([visit("1", "2026-01-01T10:00:00", services=(hair(),))])

        self.assertEqual(result.category(HAIR).affinity_status, STATUS_LOW_DATA)

    def test_threshold_boundary_three_visits_is_enough(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", services=(hair(),)),
            ]
        )

        self.assertEqual(result.category(HAIR).affinity_status, STATUS_PERSONAL)

    def test_low_data_per_category_is_independent(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", services=(hair(),), staff_id="11"),
                visit("2", "2026-02-01T10:00:00", services=(hair(),), staff_id="11"),
                visit("3", "2026-03-01T10:00:00", services=(hair(),), staff_id="11"),
                visit("4", "2026-04-01T10:00:00", services=(nails(),), staff_id="33"),
            ]
        )

        self.assertEqual(result.category(HAIR).affinity_status, STATUS_PERSONAL)
        self.assertEqual(result.category(NAILS).affinity_status, STATUS_LOW_DATA)


class FutureBookingTests(unittest.TestCase):
    def test_future_flag_is_not_a_visit(self) -> None:
        visits = [
            visit("1", "2026-01-01T10:00:00", services=(hair(),)),
            visit("2", "2026-02-01T10:00:00", services=(hair(),)),
            visit("3", "2026-03-01T10:00:00", services=(hair(),)),
        ]
        result = profile(visits, has_future_booking=True)

        self.assertTrue(result.has_future_booking)
        self.assertEqual(result.category(HAIR).visit_count, 3)
        self.assertEqual(result.visit_count, 3)
        self.assertEqual(result.category(HAIR).last_visit, date(2026, 3, 1))

    def test_future_dated_record_is_not_counted_even_if_passed_as_visit(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", services=(hair(),)),
                # Дата позже TODAY (2026-11-05): визитом быть не может.
                visit("3", "2026-12-01T10:00:00", services=(hair(),)),
            ]
        )

        hair_profile = result.category(HAIR)
        self.assertEqual(hair_profile.visit_count, 2)
        self.assertEqual(result.visit_count, 2)
        self.assertEqual(hair_profile.last_visit, date(2026, 2, 1))
        # Двух визитов мало для вывода о привязанности.
        self.assertEqual(hair_profile.affinity_status, STATUS_LOW_DATA)

    def test_today_may_be_datetime(self) -> None:
        result = build_client_profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            CLIENT,
            today=datetime(2026, 11, 5, 12, 0, tzinfo=TZ),
        )

        self.assertEqual(result.category(HAIR).visit_count, 1)

    def test_default_has_no_future_booking(self) -> None:
        result = profile([visit("1", "2026-01-01T10:00:00", services=(hair(),))])

        self.assertFalse(result.has_future_booking)
        self.assertFalse(result.category(HAIR).has_future_booking)

    def test_future_flag_does_not_spread_across_categories(self) -> None:
        # Категории не смешиваются: будущая запись в одной категории не делает
        # будущую запись во всех категориях клиента.
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(), nails()))],
            has_future_booking=True,
        )

        self.assertTrue(result.has_future_booking)
        self.assertFalse(result.category(HAIR).has_future_booking)
        self.assertFalse(result.category(NAILS).has_future_booking)

    def test_future_visit_flags_only_its_own_category(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", services=(nails(),)),
            ],
            future_visits=[
                ClientVisit(
                    company_id="78021",
                    company_title="Салон",
                    record_id="90",
                    client_id="5",
                    client_key=CLIENT,
                    client_name="Иван",
                    staff_id="11",
                    staff_name="Анна",
                    starts_at="2026-12-01T10:00:00",
                    status="Подтверждена",
                    services=(hair(),),
                )
            ],
        )

        self.assertTrue(result.has_future_booking)
        self.assertTrue(result.category(HAIR).has_future_booking)
        self.assertFalse(result.category(NAILS).has_future_booking)
        # Будущая запись не стала визитом ни в одной категории.
        self.assertEqual(result.category(HAIR).visit_count, 1)
        self.assertEqual(result.visit_count, 2)

    def test_future_visit_is_detected_without_client_flag(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                ClientVisit(
                    company_id="78021",
                    company_title="Салон",
                    record_id="90",
                    client_id="5",
                    client_key=CLIENT,
                    client_name="Иван",
                    staff_id="11",
                    staff_name="Анна",
                    starts_at="2026-12-01T10:00:00",
                    status="Подтверждена",
                    services=(hair(),),
                )
            ],
        )

        self.assertTrue(result.has_future_booking)
        self.assertTrue(result.category(HAIR).has_future_booking)


class DismissedStaffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.staff = (
            StaffRecord(staff_id="11", name="Анна", position="", active=True),
            StaffRecord(
                staff_id="22", name="Борис", position="", active=False, dismissed=True
            ),
        )

    def test_dismissed_master_visits_are_counted(self) -> None:
        statuses = staff_statuses(self.staff)
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="11", staff_name="Анна", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
                visit("4", "2026-04-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
            ],
            statuses=statuses,
        )
        hair_profile = result.category(HAIR)

        # Визиты уволенного мастера остаются в истории и периодичности.
        self.assertEqual(hair_profile.visit_count, 4)
        self.assertEqual(hair_profile.history_master.staff_id, "22")
        self.assertEqual(hair_profile.history_master.visit_count, 3)
        self.assertEqual(hair_profile.history_master.status, STAFF_DISMISSED)
        # Но актуальным мастером уволенный быть не может: остаётся Анна.
        self.assertEqual(hair_profile.main_master_id, "11")
        self.assertEqual(hair_profile.main_master_status, STAFF_ACTIVE)
        self.assertIsNone(
            next(
                (
                    master.staff_id
                    for master in hair_profile.masters
                    if master.dismissed and master.staff_id == hair_profile.main_master_id
                ),
                None,
            )
        )

    def test_dismissed_main_master_is_not_recommended(self) -> None:
        statuses = staff_statuses(self.staff)
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="22", staff_name="Борис", services=(hair(),)),
            ],
            statuses=statuses,
        )
        hair_profile = result.category(HAIR)

        # Уволенный мастер не может быть актуальным персональным мастером.
        self.assertNotEqual(hair_profile.affinity_status, STATUS_PERSONAL)
        self.assertIsNone(hair_profile.recommended_master_id)
        self.assertIsNone(hair_profile.main_master)
        # Но в истории он остаётся.
        self.assertEqual(hair_profile.history_master.status, STAFF_DISMISSED)
        self.assertTrue(hair_profile.history_master.dismissed)

    def test_inactive_master_is_not_recommended_but_not_dismissed(self) -> None:
        inactive = (StaffRecord("22", "Борис", "", False),)
        result = profile(
            [
                visit(f"{index}", f"2026-0{index}-01T10:00:00", staff_id="22", services=(hair(),))
                for index in range(1, 4)
            ],
            statuses=staff_statuses(inactive),
        )
        hair_profile = result.category(HAIR)

        self.assertEqual(hair_profile.main_master_status, STAFF_INACTIVE)
        self.assertFalse(hair_profile.main_master.dismissed)
        self.assertIsNone(hair_profile.recommended_master_id)

    def test_active_master_is_recommended(self) -> None:
        statuses = staff_statuses(self.staff)
        result = profile(
            [
                visit(f"{index}", f"2026-0{index}-01T10:00:00", staff_id="11", services=(hair(),))
                for index in range(1, 4)
            ],
            statuses=statuses,
        )
        hair_profile = result.category(HAIR)

        self.assertEqual(hair_profile.main_master_status, STAFF_ACTIVE)
        self.assertEqual(hair_profile.recommended_master_id, "11")

    def test_master_missing_from_export_is_unknown_not_dismissed(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="99", staff_name="Гость", services=(hair(),)),
            ],
            statuses=staff_statuses(self.staff),
        )
        hair_profile = result.category(HAIR)

        self.assertEqual(hair_profile.main_master_status, STAFF_UNKNOWN)
        # Неизвестный мастер не считается уволенным.
        self.assertEqual(hair_profile.recommended_master_id, "99")

    def test_explicit_dismissal_list_marks_master_dismissed(self) -> None:
        dismissed = dismissed_staff_ids((), dismissed=["99"])

        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="99", services=(hair(),)),
            ],
            statuses={staff_id: STAFF_DISMISSED for staff_id in dismissed},
        )

        hair_profile = result.category(HAIR)
        # Явно уволенный мастер остаётся в истории, но не актуальным.
        self.assertEqual(hair_profile.history_master.status, STAFF_DISMISSED)
        self.assertIsNone(hair_profile.main_master)
        self.assertIsNone(hair_profile.recommended_master_id)

    def test_profile_flags_dismissals_present(self) -> None:
        statuses = {**staff_statuses(self.staff), "22": STAFF_DISMISSED}
        result = profile(
            [visit("1", "2026-01-01T10:00:00", staff_id="22", services=(hair(),))],
            statuses=statuses,
        )

        self.assertTrue(result.dismissals_present)

    def test_dismissed_status_can_be_overridden_explicitly(self) -> None:
        dismissed = dismissed_staff_ids(self.staff, dismissed=["11"])
        self.assertEqual(dismissed, {"11", "22"})
        # Явный список уволенных важнее признака «Активен» в выгрузке.
        statuses = {
            record.staff_id: (STAFF_DISMISSED if record.staff_id in dismissed else STAFF_ACTIVE)
            for record in self.staff
        }
        result = profile(
            [visit("1", "2026-01-01T10:00:00", staff_id="11", services=(hair(),))],
            statuses=statuses,
        )

        hair_profile = result.category(HAIR)
        self.assertEqual(hair_profile.history_master.status, STAFF_DISMISSED)
        self.assertIsNone(hair_profile.main_master)
        self.assertIsNone(hair_profile.recommended_master_id)


class CategoryResolutionTests(unittest.TestCase):
    def test_detailed_catalog_category_is_collapsed(self) -> None:
        # Детальная категория выгрузки сворачивается в укрупнённую.
        self.assertEqual(
            resolve_category("101", "Стрижка", {"101": "Стрижки и укладки"}),
            HAIR,
        )
        self.assertEqual(
            resolve_category("201", "Маникюр", {"201": "Маникюр"}),
            NAILS,
        )

    def test_unknown_detailed_category_falls_back_to_name(self) -> None:
        self.assertEqual(
            resolve_category("101", "Стрижка", {"101": "Спецкатегория"}),
            HAIR,
        )

    def test_keyword_fallback_by_name(self) -> None:
        self.assertEqual(resolve_category("999", "Маникюр классический"), NAILS)
        self.assertEqual(resolve_category("999", "Женская стрижка"), HAIR)

    def test_unknown_name_is_uncategorized(self) -> None:
        self.assertEqual(resolve_category("999", "Неизвестная услуга"), UNCATEGORIZED)
        self.assertEqual(resolve_category(None, None), UNCATEGORIZED)

    def test_resolved_category_is_one_of_known_keys(self) -> None:
        for name in ("Маникюр", "Педикюр", "Стрижка", "Окрашивание", "Брови"):
            with self.subTest(name=name):
                self.assertIn(resolve_category(None, name), CATEGORY_KEYS)

    def test_category_catalog_reads_rows(self) -> None:
        rows = (
            ServiceCatalogRow(
                service_name="Стрижка",
                service_id="101",
                company_id="78021",
                staff_name=None,
                staff_id=None,
                price_min=None,
                price_max=None,
                duration_minutes=None,
                updated_at=None,
                category="Стрижки и укладки'",
            ),
        )

        self.assertEqual(category_catalog(rows), {"101": HAIR})


class StaffStatusTests(unittest.TestCase):
    def test_status_mapping(self) -> None:
        records = (
            StaffRecord("11", "Анна", "", True),
            StaffRecord("22", "Борис", "", False),
            StaffRecord("33", "Вера", "", None),
        )

        self.assertEqual(
            staff_statuses(records),
            {"11": STAFF_ACTIVE, "22": STAFF_INACTIVE, "33": STAFF_UNKNOWN},
        )

    def test_dismissed_ids_union(self) -> None:
        records = (
            StaffRecord("11", "Анна", "", True),
            StaffRecord("22", "Борис", "", True, dismissed=True),
        )

        self.assertEqual(dismissed_staff_ids(records), {"22"})
        self.assertEqual(
            dismissed_staff_ids(records, dismissed=["33", ""]), {"22", "33"}
        )
        self.assertEqual(
            dismissed_staff_ids((StaffRecord("11", "Анна", "", True),)), set()
        )

    def test_dismissed_record_without_active_flag_is_dismissed(self) -> None:
        records = (StaffRecord("22", "Борис", "", None, dismissed=True),)

        self.assertEqual(staff_statuses(records), {"22": STAFF_DISMISSED})


class StoreIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.path = Path(self._temporary_directory.name) / "visits.sqlite3"

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def seed(self, records: list[dict]) -> VisitHistoryStore:
        sync_all_visit_history_paged(
            self.path,
            [{"id": 78021, "public_title": "Салон"}],
            START,
            END,
            lambda company_id, start, end: iter([records]),
        )
        return VisitHistoryStore(self.path)

    @staticmethod
    def record(
        record_id: int,
        day: str,
        *,
        phone: str = CLIENT,
        staff_id: int = 11,
        service: str = "Женская стрижка",
        attendance: int = 1,
    ) -> dict:
        return {
            "id": record_id,
            "date": day,
            "time": "10:00",
            "attendance": attendance,
            "staff": {"id": staff_id, "name": f"Мастер {staff_id}"},
            "services": [{"id": service, "title": service}],
            "client": {"id": 5, "name": "Иван", "phone": phone},
        }

    def test_page_profiles_use_store_future_flag(self) -> None:
        store = self.seed(
            [
                self.record(1, "2026-01-10"),
                self.record(2, "2026-02-10"),
                self.record(3, "2026-03-10"),
                # 20.11.2026 — в пределах горизонта 30 дней от NOW (05.11.2026).
                self.record(4, "2026-11-20", attendance=2),
            ]
        )

        profiles, page = load_client_profiles_page(
            store, START, END, today=NOW
        )

        self.assertEqual(page.total, 1)
        self.assertEqual(len(profiles), 1)
        self.assertTrue(profiles[0].has_future_booking)
        # Будущая запись не визит.
        self.assertEqual(profiles[0].visit_count, 3)

    def test_page_profiles_respect_search(self) -> None:
        store = self.seed(
            [
                self.record(1, "2026-01-10"),
                self.record(2, "2026-02-10", phone="79001112233"),
            ]
        )

        profiles, page = load_client_profiles_page(
            store, START, END, search="0011", today=NOW
        )

        self.assertEqual(page.total, 1)
        self.assertEqual([item.client_key for item in profiles], ["79001112233"])

    def test_empty_page_returns_no_profiles(self) -> None:
        store = self.seed([self.record(1, "2026-01-10")])

        profiles, page = load_client_profiles_page(
            store, START, END, search="99999999999", today=NOW
        )

        self.assertEqual(profiles, [])
        self.assertEqual(page.total, 0)

    def test_visits_may_be_cancelled_without_becoming_visits(self) -> None:
        store = self.seed(
            [
                self.record(1, "2026-01-10"),
                self.record(2, "2026-02-10"),
                self.record(3, "2026-03-10"),
                self.record(4, "2026-04-10", attendance=-1),
            ]
        )

        profiles, _ = load_client_profiles_page(store, START, END, today=NOW)

        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0].visit_count, 3)

    def test_category_from_catalog_is_used(self) -> None:
        store = self.seed([self.record(1, "2026-01-10", service="777")])

        profiles, _ = load_client_profiles_page(
            store,
            START,
            END,
            catalog={"777": NAILS},
            today=NOW,
        )

        self.assertIsNotNone(profiles[0].category(NAILS))

    def test_summary_rows_contain_main_master_and_status(self) -> None:
        store = self.seed(
            [
                self.record(1, "2026-01-10"),
                self.record(2, "2026-02-10"),
                self.record(3, "2026-03-10"),
            ]
        )
        profiles, _ = load_client_profiles_page(
            store, START, END, statuses={"11": STAFF_ACTIVE}, today=NOW
        )

        rows = profile_summary_rows(profiles)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["Телефон (ключ)"], CLIENT)
        self.assertIn(HAIR, row["Категории и основной мастер"])
        self.assertIn(STATUS_PERSONAL, row["Статус привязанности"])
        # Будущих записей нет вообще — прочерк.
        self.assertEqual(row["Будущая запись"], "—")
        self.assertEqual(row["Подтверждённая запись"], "нет")
        self.assertEqual(row["Ожидает подтверждения"], "нет")
        self.assertEqual(row["Визитов"], 3)
        # Статус мастера виден в списке клиентов.
        self.assertIn(STAFF_ACTIVE, row["Категории и основной мастер"])

    def test_future_booking_is_not_a_visit_and_stays_in_its_category(self) -> None:
        store = self.seed(
            [
                self.record(1, "2026-01-10", service="Женская стрижка"),
                self.record(2, "2026-02-10", service="Женская стрижка"),
                self.record(3, "2026-03-10", service="Маникюр классический"),
                self.record(4, "2026-11-20", service="Маникюр классический", attendance=2),
            ]
        )

        profiles, _ = load_client_profiles_page(store, START, END, today=NOW)

        self.assertEqual(len(profiles), 1)
        profile = profiles[0]
        self.assertTrue(profile.has_future_booking)
        # Будущая запись не визит: в категории остаётся один состоявшийся визит.
        self.assertEqual(profile.category(NAILS).visit_count, 1)
        self.assertEqual(profile.category(HAIR).visit_count, 2)
        self.assertTrue(profile.category(NAILS).has_future_booking)
        self.assertFalse(profile.category(HAIR).has_future_booking)
        self.assertEqual(profile.visit_count, 3)

    def test_dismissed_master_visits_counted_but_not_recommended(self) -> None:
        store = self.seed(
            [
                self.record(1, "2026-01-10", staff_id=22),
                self.record(2, "2026-02-10", staff_id=22),
                self.record(3, "2026-03-10", staff_id=22),
            ]
        )
        statuses = staff_statuses(
            (StaffRecord("22", "Борис", "", False, dismissed=True),)
        )

        profiles, _ = load_client_profiles_page(
            store, START, END, statuses=statuses, today=NOW
        )

        hair_profile = profiles[0].category(HAIR)
        # История и периодичность уволенного мастера сохранены.
        self.assertEqual(hair_profile.visit_count, 3)
        self.assertEqual(hair_profile.history_master.status, STAFF_DISMISSED)
        self.assertEqual(hair_profile.history_master.visit_count, 3)
        # Уволенный не может быть актуальным персональным мастером.
        self.assertNotEqual(hair_profile.affinity_status, STATUS_PERSONAL)
        self.assertIsNone(hair_profile.main_master)
        # Но в будущих рекомендациях он не участвует.
        self.assertIsNone(hair_profile.recommended_master_id)
        self.assertTrue(profiles[0].dismissals_present)
        # Последний визит был у уволенного, новых визитов нет.
        self.assertEqual(hair_profile.churn_status, CHURN_STOPPED)
        self.assertTrue(hair_profile.needs_win_back)
        self.assertTrue(profiles[0].needs_win_back)


class RecentMasterAffinityTests(unittest.TestCase):
    """Актуальный персональный мастер считается по последним визитам."""

    def test_recent_active_master_beats_old_dismissed_history(self) -> None:
        # Сценарий клиента 79015040890: 7 старых визитов у уволенной Полины,
        # затем 9 визитов у активного Антона.
        statuses = {"5000929": STAFF_ACTIVE, "3763550": STAFF_DISMISSED}
        visits = [
            visit(
                f"p{index}",
                f"2025-{index + 4:02d}-01T10:00:00",
                staff_id="3763550",
                staff_name="Полина",
                services=(hair(),),
            )
            for index in range(1, 8)
        ] + [
            visit(
                f"a{index}",
                f"2026-{index:02d}-01T10:00:00",
                staff_id="5000929",
                staff_name="Антон",
                services=(hair(),),
            )
            for index in range(1, 10)
        ]
        result = profile(visits, statuses=statuses)
        hair_profile = result.category(HAIR)

        # По всей истории у Антона 9 из 16 = 56%, а Полина уволена; в последних
        # пяти визитах 100% у Антона, поэтому он актуальный персональный.
        self.assertEqual(hair_profile.visit_count, 16)
        self.assertEqual(hair_profile.main_master_id, "5000929")
        self.assertEqual(hair_profile.main_master_name, "Антон")
        self.assertEqual(hair_profile.main_master_status, STAFF_ACTIVE)
        self.assertEqual(hair_profile.share, 1.0)
        self.assertEqual(hair_profile.affinity_status, STATUS_PERSONAL)
        self.assertEqual(hair_profile.recommended_master_id, "5000929")
        # Визиты бывшей Полины остаются в истории категории.
        dismissed_masters = [
            master for master in hair_profile.masters if master.dismissed
        ]
        self.assertEqual(len(dismissed_masters), 1)
        self.assertEqual(dismissed_masters[0].staff_id, "3763550")
        self.assertEqual(dismissed_masters[0].visit_count, 7)
        # После увольнения есть визиты к работающему мастеру.
        self.assertEqual(hair_profile.churn_status, CHURN_SWITCHED)
        self.assertFalse(hair_profile.needs_win_back)

    def test_eight_old_visits_of_dismissed_master_do_not_win(self) -> None:
        statuses = {"5000929": STAFF_ACTIVE, "3763550": STAFF_DISMISSED}
        visits = [
            visit(
                f"p{index}",
                f"2025-{index:02d}-01T10:00:00",
                staff_id="3763550",
                staff_name="Полина",
                services=(hair(),),
            )
            for index in range(1, 9)
        ] + [
            visit(
                f"a{index}",
                f"2026-{index:02d}-01T10:00:00",
                staff_id="5000929",
                staff_name="Антон",
                services=(hair(),),
            )
            for index in range(1, 10)
        ]
        result = profile(visits, statuses=statuses)

        hair_profile = result.category(HAIR)
        # 8 старых визитов Полины меньше 9 последних визитов Антона.
        self.assertEqual(hair_profile.main_master_id, "5000929")
        self.assertEqual(hair_profile.affinity_status, STATUS_PERSONAL)
        self.assertGreater(
            hair_profile.share, hair_profile.history_master.share
        )

    def test_dismissed_master_cannot_be_current_personal(self) -> None:
        statuses = {"3763550": STAFF_DISMISSED}
        result = profile(
            [
                visit(
                    f"{index}",
                    f"2026-0{index}-01T10:00:00",
                    staff_id="3763550",
                    staff_name="Полина",
                    services=(hair(),),
                )
                for index in range(1, 6)
            ],
            statuses=statuses,
        )
        hair_profile = result.category(HAIR)

        # 100% визитов, но мастер уволен: актуальным персональным не становится.
        self.assertEqual(hair_profile.history_master.share, 1.0)
        self.assertIsNone(hair_profile.main_master)
        self.assertEqual(hair_profile.affinity_status, STATUS_NO_MASTER_DATA)
        self.assertNotEqual(hair_profile.affinity_status, STATUS_PERSONAL)
        self.assertIsNone(hair_profile.recommended_master_id)
        # История сохранена, последний визит был у уволенного.
        self.assertEqual(hair_profile.visit_count, 5)
        self.assertEqual(hair_profile.churn_status, CHURN_STOPPED)
        self.assertTrue(hair_profile.needs_win_back)

    def test_full_share_with_unknown_status_is_not_personal(self) -> None:
        # 6 визитов у Заремы, её статуса нет в источнике данных.
        result = profile(
            [
                visit(
                    f"{index}",
                    f"2026-{index:02d}-01T10:00:00",
                    staff_id="3141189",
                    staff_name="Апажева Зарема",
                    services=(nails(),),
                )
                for index in range(1, 7)
            ],
            statuses={},
        )
        nails_profile = result.category(NAILS)

        # 100% визитов у мастера с неизвестным статусом не дают «персонального».
        self.assertEqual(nails_profile.share, 1.0)
        self.assertEqual(nails_profile.main_master_status, STAFF_UNKNOWN)
        self.assertEqual(nails_profile.affinity_status, STATUS_ANY_MASTER)
        self.assertNotEqual(nails_profile.affinity_status, STATUS_PERSONAL)
        # Неизвестный мастер не считается уволенным.
        self.assertFalse(nails_profile.main_master.dismissed)
        self.assertEqual(nails_profile.recommended_master_id, "3141189")
        # Нужен статус сотрудника в источнике данных.
        self.assertTrue(nails_profile.needs_staff_status)
        self.assertEqual(result.staff_status_hint, STAFF_STATUS_HINT)

    def test_window_length_is_bounded(self) -> None:
        self.assertEqual(RECENT_VISITS_WINDOW, 5)
        self.assertEqual(RECENT_VISITS_MIN, 3)

    def test_recent_window_ignores_old_master(self) -> None:
        statuses = {"11": STAFF_ACTIVE, "22": STAFF_ACTIVE}
        visits = [
            visit(
                f"b{index}",
                f"2026-0{index}-01T10:00:00",
                staff_id="22",
                staff_name="Борис",
                services=(hair(),),
            )
            for index in range(1, 4)
        ] + [
            visit(
                f"a{index}",
                f"2026-{(index + 3):02d}-01T10:00:00",
                staff_id="11",
                staff_name="Анна",
                services=(hair(),),
            )
            for index in range(1, 6)
        ]
        result = profile(visits, statuses=statuses)
        hair_profile = result.category(HAIR)

        # В последних пяти визитах 100% у Анны; Борис был только раньше.
        self.assertEqual(hair_profile.recent_visit_count, 5)
        self.assertEqual(hair_profile.main_master_id, "11")
        self.assertEqual(hair_profile.share, 1.0)
        self.assertEqual(hair_profile.affinity_status, STATUS_PERSONAL)
        # Доля по всей истории меньше: 5 из 8.
        self.assertAlmostEqual(hair_profile.history_share, 5 / 8)
        # Актуальная доля выше исторической.
        self.assertGreater(hair_profile.share, hair_profile.history_share)


class ChurnStatusTests(unittest.TestCase):
    """Статус после увольнения мастера, отдельно по каждой категории."""

    def test_stopped_visiting_is_per_category(self) -> None:
        statuses = {
            "3763550": STAFF_DISMISSED,
            "5000929": STAFF_ACTIVE,
            "3141189": STAFF_ACTIVE,
        }
        result = profile(
            [
                # Стрижки: последний визит у уволенной Полины, новых нет.
                visit("1", "2026-01-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                # Маникюр: визиты у работающей Заремы.
                visit("4", "2026-04-01T10:00:00", staff_id="3141189", staff_name="Апажева Зарема", services=(nails(),)),
            ],
            statuses=statuses,
        )

        hair_profile = result.category(HAIR)
        nails_profile = result.category(NAILS)

        self.assertEqual(hair_profile.churn_status, CHURN_STOPPED)
        self.assertTrue(hair_profile.needs_win_back)
        # У маникюра уволенных не было, поэтому «нет данных», а не «перестал».
        self.assertEqual(nails_profile.churn_status, CHURN_NO_DATA)
        self.assertFalse(nails_profile.needs_win_back)

    def test_switched_to_another_master(self) -> None:
        statuses = {"3763550": STAFF_DISMISSED, "5000929": STAFF_ACTIVE}
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("4", "2026-06-01T10:00:00", staff_id="5000929", staff_name="Антон", services=(hair(),)),
            ],
            statuses=statuses,
        )
        hair_profile = result.category(HAIR)

        self.assertEqual(hair_profile.churn_status, CHURN_SWITCHED)
        self.assertFalse(hair_profile.needs_win_back)
        self.assertEqual(hair_profile.main_master_id, "5000929")
        self.assertEqual(hair_profile.affinity_status, STATUS_LOW_DATA)

    def test_visit_before_dismissal_is_not_a_switch(self) -> None:
        statuses = {"3763550": STAFF_DISMISSED, "5000929": STAFF_ACTIVE}
        result = profile(
            [
                # Визит к Антону был раньше, чем последний визит к Полине:
                # после увольнения новых визитов нет.
                visit("1", "2026-01-01T10:00:00", staff_id="5000929", staff_name="Антон", services=(hair(),)),
                visit("2", "2026-05-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
            ],
            statuses=statuses,
        )
        hair_profile = result.category(HAIR)

        self.assertEqual(hair_profile.churn_status, CHURN_STOPPED)
        self.assertTrue(hair_profile.needs_win_back)

    def test_no_dismissed_master_is_no_data(self) -> None:
        result = profile(
            [
                visit(f"{index}", f"2026-0{index}-01T10:00:00", staff_id="11", services=(hair(),))
                for index in range(1, 4)
            ]
        )
        hair_profile = result.category(HAIR)

        self.assertEqual(hair_profile.churn_status, CHURN_NO_DATA)
        self.assertFalse(hair_profile.needs_win_back)
        self.assertFalse(result.needs_win_back)
        self.assertFalse(result.dismissals_present)

    def test_future_booking_is_not_a_visit_and_not_a_switch(self) -> None:
        statuses = {"3763550": STAFF_DISMISSED, "5000929": STAFF_ACTIVE}
        future = ClientVisit(
            company_id="78021",
            company_title="Салон",
            record_id="90",
            client_id="5",
            client_key=CLIENT,
            client_name="Иван",
            staff_id="5000929",
            staff_name="Антон",
            starts_at="2026-12-01T10:00:00",
            status="Подтверждена",
            services=(hair(),),
        )
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
            ],
            statuses=statuses,
            future_visits=[future],
        )
        hair_profile = result.category(HAIR)

        # Будущая запись не визит: новых визитов после увольнения нет.
        self.assertEqual(hair_profile.visit_count, 3)
        self.assertEqual(hair_profile.churn_status, CHURN_STOPPED)
        self.assertTrue(hair_profile.needs_win_back)
        self.assertTrue(result.has_future_booking)
        self.assertTrue(hair_profile.has_future_booking)


class StaffStatusHintTests(unittest.TestCase):
    def test_unknown_status_produces_hint(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", staff_id="99", services=(hair(),))],
            statuses={},
        )

        self.assertTrue(result.needs_staff_status)
        self.assertEqual(result.staff_status_hint, STAFF_STATUS_HINT)
        # Неизвестный статус не делает мастера уволенным.
        self.assertFalse(result.dismissals_present)
        self.assertFalse(result.category(HAIR).main_master.dismissed)

    def test_known_statuses_produce_no_hint(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", staff_id="11", services=(hair(),))],
            statuses=ACTIVE_STAFF,
        )

        self.assertFalse(result.needs_staff_status)
        self.assertEqual(result.staff_status_hint, "")


def booking(
    record_id: str,
    starts_at: str,
    *,
    attendance: int = 2,
    staff_id: str | None = "11",
    staff_name: str = "Анна",
    services: tuple[dict, ...] = (),
) -> ClientVisit:
    """Будущая запись: ``attendance`` 2 — «Подтверждена», 0 — «Ожидание»."""
    payload = dict(
        company_id="78021",
        company_title="Салон",
        record_id=record_id,
        client_id="5",
        client_key=CLIENT,
        client_name="Иван",
        staff_id=staff_id,
        staff_name=staff_name,
        starts_at=starts_at,
        status="Подтверждена" if attendance == 2 else "Ожидание",
        services=services,
    )
    return ClientVisit(**payload, future_attendance=attendance)


class FutureBookingSplitTests(unittest.TestCase):
    """«Подтверждена» и «Ожидание» — разные значения отчёта."""

    def test_pending_booking_is_shown_but_not_confirmed(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[booking("90", "2026-11-12T10:00:00", attendance=0, services=(hair(),))],
        )
        hair_profile = result.category(HAIR)

        # Запись видна в отчёте и не скрыта.
        self.assertTrue(result.has_pending_booking)
        self.assertFalse(result.has_confirmed_booking)
        self.assertTrue(hair_profile.has_pending_booking)
        self.assertFalse(hair_profile.has_confirmed_booking)
        self.assertEqual(
            result.future_booking_text, "Ожидание: 12.11.2026, Женская стрижка"
        )
        # Ожидание не подтверждено и не стало визитом.
        self.assertFalse(hair_profile.has_confirmed_booking)
        self.assertEqual(hair_profile.visit_count, 1)

    def test_confirmed_and_pending_are_distinct_values(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                booking("90", "2026-11-12T10:00:00", attendance=2, services=(hair(),)),
                booking("91", "2026-11-13T10:00:00", attendance=0, services=(hair(),)),
            ],
        )

        self.assertEqual(
            result.future_booking_text,
            "Подтверждена: 12.11.2026, Женская стрижка; "
            "Ожидание: 13.11.2026, Женская стрижка",
        )
        self.assertTrue(result.has_confirmed_booking)
        self.assertTrue(result.has_pending_booking)
        self.assertEqual(len(result.confirmed_bookings), 1)
        self.assertEqual(len(result.pending_bookings), 1)

    def test_future_booking_is_never_a_visit(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                booking("90", "2026-11-12T10:00:00", attendance=2, services=(hair(),)),
                booking("91", "2026-11-13T10:00:00", attendance=0, services=(hair(),)),
            ],
        )
        hair_profile = result.category(HAIR)

        self.assertEqual(hair_profile.visit_count, 1)
        self.assertEqual(result.visit_count, 1)
        self.assertEqual(hair_profile.last_visit, date(2026, 1, 1))

    def test_booking_categories_do_not_mix(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", services=(nails(),)),
            ],
            future_visits=[
                booking("90", "2026-11-12T10:00:00", attendance=0, services=(nails(),)),
            ],
        )

        self.assertTrue(result.category(NAILS).has_pending_booking)
        self.assertFalse(result.category(NAILS).has_confirmed_booking)
        # Запись в маникюре не помечает ожидание стрижкам.
        self.assertFalse(result.category(HAIR).has_pending_booking)
        self.assertFalse(result.category(HAIR).has_booking)
        self.assertIn("Ожидание", result.category(NAILS).future_booking_text)
        self.assertEqual(result.category(HAIR).future_booking_text, "—")

    def test_unknown_category_is_shown_as_undefined(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                booking("90", "2026-11-12T10:00:00", attendance=0, services=()),
            ],
        )

        self.assertEqual(
            result.future_booking_text,
            "Ожидание: 12.11.2026, категория не определена",
        )
        # Запись не приписана категории стрижек.
        self.assertFalse(result.category(HAIR).has_booking)

    def test_dash_only_when_no_bookings_at_all(self) -> None:
        result = profile([visit("1", "2026-01-01T10:00:00", services=(hair(),))])

        self.assertEqual(result.future_booking_text, "—")
        self.assertEqual(result.category(HAIR).future_booking_text, "—")
        self.assertFalse(result.has_future_booking)

    def test_booking_in_category_without_visits_is_visible(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                booking("90", "2026-11-12T10:00:00", attendance=2, services=(nails(),)),
            ],
        )
        nails_profile = result.category(NAILS)

        # Категория без визитов всё равно видна из-за будущей записи.
        self.assertIsNotNone(nails_profile)
        self.assertEqual(nails_profile.visit_count, 0)
        self.assertTrue(nails_profile.has_confirmed_booking)
        self.assertIn("Подтверждена", nails_profile.future_booking_text)

    def test_summary_row_separates_confirmed_and_pending(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                booking("90", "2026-11-12T10:00:00", attendance=0, services=(hair(),)),
            ],
        )

        row = profile_summary_rows([result])[0]

        self.assertEqual(row["Подтверждённая запись"], "нет")
        self.assertEqual(row["Ожидает подтверждения"], "да")
        self.assertIn("Ожидание: 12.11.2026", row["Будущая запись"])
        self.assertNotIn("Подтверждена:", row["Будущая запись"])
        self.assertIn("Ожидание", row["Будущая запись по категориям"])

    def test_confirmation_lead_is_twelve_hours(self) -> None:
        self.assertEqual(CONFIRMATION_LEAD_HOURS, 12)
        self.assertEqual(FUTURE_ATTENDANCE_CONFIRMED, 2)
        self.assertEqual(FUTURE_ATTENDANCE_PENDING, 0)


class FutureBookingHorizonTests(unittest.TestCase):
    """Горизонт будущих записей — 30 календарных дней от текущей даты."""

    def setUp(self) -> None:
        # TODAY = 05.11.2026; горизонт заканчивается 05.12.2026.
        self.visits = [
            booking("80", f"{TODAY.isoformat()}T10:00:00", attendance=2, services=(hair(),))
        ]

    def booking_on(self, days_ahead: int, attendance: int = 2) -> list:
        day = TODAY + timedelta(days=days_ahead)
        return [
            booking(
                f"b{days_ahead}",
                f"{day.isoformat()}T10:00:00",
                attendance=attendance,
                services=(hair(),),
            )
        ]

    def test_booking_on_thirty_first_day_is_ignored(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=self.booking_on(31),
        )

        self.assertFalse(result.has_future_booking)
        self.assertFalse(result.has_confirmed_booking)
        self.assertFalse(result.has_pending_booking)
        self.assertEqual(result.future_booking_text, "—")
        self.assertFalse(result.category(HAIR).has_booking)

    def test_booking_on_twenty_ninth_day_is_counted(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=self.booking_on(29),
        )

        self.assertTrue(result.has_future_booking)
        self.assertTrue(result.has_confirmed_booking)
        self.assertIn("Подтверждена:", result.future_booking_text)

    def test_booking_on_thirtieth_day_is_counted(self) -> None:
        # Граница горизонта включительно.
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=self.booking_on(30),
        )

        self.assertTrue(result.has_confirmed_booking)

    def test_past_booking_is_not_future(self) -> None:
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=self.booking_on(-1),
        )

        self.assertFalse(result.has_future_booking)
        self.assertEqual(result.future_booking_text, "—")

    def test_horizon_keeps_confirmed_and_pending_distinct(self) -> None:
        day = TODAY + timedelta(days=29)
        stale = TODAY + timedelta(days=31)
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                booking("p", f"{day.isoformat()}T10:00:00", attendance=0, services=(hair(),)),
                booking("stale", f"{stale.isoformat()}T10:00:00", attendance=2, services=(hair(),)),
            ],
        )

        # «Ожидание» в горизонте показано, запись за горизонтом отброшена.
        self.assertTrue(result.has_pending_booking)
        self.assertFalse(result.has_confirmed_booking)
        self.assertEqual(len(result.pending_bookings), 1)
        self.assertIn("Ожидание:", result.future_booking_text)
        self.assertNotIn("Подтверждена:", result.future_booking_text)

    def test_horizon_constant_is_thirty_days(self) -> None:
        self.assertEqual(FUTURE_BOOKING_HORIZON_DAYS, 30)

    def test_cancelled_booking_does_not_block_client(self) -> None:
        # «Неявка/отмена» (-1) клиента не занимает, хотя день ещё впереди.
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                booking(
                    "c1",
                    f"{(TODAY + timedelta(days=3)).isoformat()}T10:00:00",
                    attendance=-1,
                    services=(hair(),),
                )
            ],
        )

        self.assertFalse(result.has_future_booking)
        self.assertFalse(result.has_confirmed_booking)
        self.assertFalse(result.has_pending_booking)
        self.assertEqual(result.future_booking_text, "—")

    def test_booking_today_occupies_client_for_whole_day(self) -> None:
        # Запись сегодня: сборка профиля не зависит от времени начала, клиент
        # занят весь день записи, а не только до её старта.
        result = profile(
            [visit("1", "2026-01-01T10:00:00", services=(hair(),))],
            future_visits=[
                booking(
                    "t1",
                    f"{TODAY.isoformat()}T10:00:00",
                    attendance=0,
                    services=(hair(),),
                )
            ],
        )

        self.assertTrue(result.has_future_booking)
        self.assertTrue(result.has_pending_booking)
        self.assertIn("Ожидание:", result.future_booking_text)


class CoarseCategoryProfileTests(unittest.TestCase):
    """Укрупнённые категории в профилях: три направления и «Другое»."""

    def test_one_record_serves_two_categories(self) -> None:
        # Услуги одной записи могут относиться к разным категориям, но это
        # один визит, а не два.
        result = profile(
            [
                visit(
                    "1",
                    "2026-01-10T10:00:00",
                    services=(hair(), nails()),
                )
            ]
        )

        self.assertIsNotNone(result.category(HAIR))
        self.assertIsNotNone(result.category(NAILS))
        self.assertEqual(result.category(HAIR).visit_count, 1)
        self.assertEqual(result.category(NAILS).visit_count, 1)
        self.assertEqual(result.visit_count, 1)

    def test_cosmetology_and_nails_do_not_mix(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-10T10:00:00", services=(nails(),)),
                visit("2", "2026-02-10T10:00:00", services=(cosmetology(),)),
            ]
        )

        self.assertEqual(result.category(NAILS).visit_count, 1)
        self.assertEqual(result.category(COSMETOLOGY).visit_count, 1)
        self.assertIsNone(result.category(HAIR))

    def test_detailed_service_names_collapse_to_coarse(self) -> None:
        # Детальные названия услуг сворачиваются в одну категорию.
        result = profile(
            [
                visit("1", "2026-01-10T10:00:00", services=(hair("Стрижка"),)),
                visit("2", "2026-02-10T10:00:00", services=(hair("Окрашивание"),)),
                visit("3", "2026-03-10T10:00:00", services=(hair("Укладка"),)),
            ]
        )
        hair_profile = result.category(HAIR)

        self.assertEqual(hair_profile.visit_count, 3)
        self.assertEqual(len(result.categories), 1)

    def test_unknown_service_goes_to_other_not_to_a_real_category(self) -> None:
        result = profile(
            [
                visit("1", "2026-01-10T10:00:00", services=(hair(),)),
                visit("2", "2026-02-10T10:00:00", services=({"name": "Загадка"},)),
            ]
        )

        other = result.category(UNCATEGORIZED)
        self.assertIsNotNone(other)
        self.assertEqual(other.visit_count, 1)
        self.assertEqual(UNCATEGORIZED, "Другое")
        # «Другое» не приписывается парикмахерскому залу.
        self.assertEqual(result.category(HAIR).visit_count, 1)

    def test_catalog_collapses_detailed_category(self) -> None:
        rows = (
            ServiceCatalogRow(
                service_name="Услуга",
                service_id="777",
                company_id="78021",
                staff_name=None,
                staff_id=None,
                price_min=None,
                price_max=None,
                duration_minutes=None,
                updated_at=None,
                category="Стрижки и укладки'",
            ),
        )
        catalog = category_catalog(rows)

        result = profile(
            [visit("1", "2026-01-10T10:00:00", services=({"service_id": "777", "name": "Услуга"},))],
            catalog=catalog,
        )

        self.assertIsNotNone(result.category(HAIR))
        self.assertEqual(result.category(HAIR).visit_count, 1)


class SummaryRowStatusTests(unittest.TestCase):
    def test_row_shows_current_master_churn_and_win_back(self) -> None:
        statuses = {"3763550": STAFF_DISMISSED, "5000929": STAFF_ACTIVE}
        result = profile(
            [
                visit("1", "2026-01-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("2", "2026-02-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("3", "2026-03-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),)),
                visit("4", "2026-06-01T10:00:00", staff_id="5000929", staff_name="Антон", services=(hair(),)),
                visit("5", "2026-07-01T10:00:00", staff_id="5000929", staff_name="Антон", services=(hair(),)),
                visit("6", "2026-08-01T10:00:00", staff_id="5000929", staff_name="Антон", services=(hair(),)),
            ],
            statuses=statuses,
        )

        row = profile_summary_rows([result])[0]

        self.assertIn("Антон", row["Категории и основной мастер"])
        self.assertIn("последних", row["Категории и основной мастер"])
        self.assertIn("ранее Полина", row["Категории и основной мастер"])
        self.assertIn(CHURN_SWITCHED, row["После увольнения"])
        self.assertEqual(row["Вернуть клиента"], "нет")
        self.assertEqual(row["Уволенные мастера в истории"], "Полина")

    def test_row_shows_win_back_for_stopped_client(self) -> None:
        statuses = {"3763550": STAFF_DISMISSED}
        result = profile(
            [
                visit(f"{index}", f"2026-0{index}-01T10:00:00", staff_id="3763550", staff_name="Полина", services=(hair(),))
                for index in range(1, 4)
            ],
            statuses=statuses,
        )

        row = profile_summary_rows([result])[0]

        self.assertIn(CHURN_STOPPED, row["После увольнения"])
        self.assertEqual(row["Вернуть клиента"], "да")


if __name__ == "__main__":
    unittest.main()
