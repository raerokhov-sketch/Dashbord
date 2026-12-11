from __future__ import annotations

import unittest
from typing import Any, Mapping

from dashboard.client_profiles import (
    STAFF_ACTIVE,
    STAFF_DISMISSED,
    STAFF_INACTIVE,
    STAFF_UNKNOWN,
)
from dashboard.staff_status_api import (
    VERIFIED_ENV,
    StaffStatusError,
    StaffStatusMap,
    build_status_map,
    load_staff_statuses,
    status_from_record,
)

COMPANY = "78021"


def fake_api(pages: Mapping[int, Mapping[str, Any]]):
    def _call(path: str, params: Mapping[str, Any] | None = None):
        assert path == f"/staff/{COMPANY}", path
        page = int((params or {}).get("page", 1))
        return pages.get(page, {"data": [], "meta": {"total_count": 0}})

    return _call


class StatusMappingTests(unittest.TestCase):
    def test_fired_one_is_dismissed_when_verified(self) -> None:
        self.assertEqual(
            status_from_record({"fired": 1}, verified=True), STAFF_DISMISSED
        )

    def test_fired_one_is_unknown_when_not_verified(self) -> None:
        # Финальное решение 1: без проверки DISMISSED не выставляется.
        self.assertEqual(
            status_from_record({"fired": 1}, verified=False), STAFF_UNKNOWN
        )

    def test_fired_zero_is_active(self) -> None:
        for verified in (True, False):
            with self.subTest(verified=verified):
                self.assertEqual(
                    status_from_record({"fired": 0}, verified=verified),
                    STAFF_ACTIVE,
                )

    def test_missing_field_is_unknown(self) -> None:
        self.assertEqual(status_from_record({}, verified=True), STAFF_UNKNOWN)

    def test_non_numeric_field_is_unknown(self) -> None:
        for value in ("неизвестно", None, True, object()):
            with self.subTest(value=value):
                self.assertEqual(
                    status_from_record({"fired": value}, verified=True),
                    STAFF_UNKNOWN,
                )

    def test_inactive_status_is_not_dismissal(self) -> None:
        self.assertEqual(
            status_from_record({"fired": 0, "status": 2}, verified=True),
            STAFF_INACTIVE,
        )


class StatusMapTests(unittest.TestCase):
    def test_missing_employee_is_unknown_not_dismissed(self) -> None:
        result = build_status_map(
            [{"id": 11, "fired": 0}], company_id=COMPANY, verified=True
        )

        self.assertEqual(result.status_of("11"), STAFF_ACTIVE)
        # Сотрудника нет в ответе — это не увольнение.
        self.assertEqual(result.status_of("99"), STAFF_UNKNOWN)

    def test_records_without_id_are_skipped(self) -> None:
        result = build_status_map(
            [{"name": "Без ID", "fired": 1}, {"id": 12, "fired": 0}],
            company_id=COMPANY,
            verified=True,
        )

        self.assertEqual(result.known_staff_ids, ("12",))

    def test_dismissed_ids_empty_when_not_verified(self) -> None:
        result = build_status_map(
            [{"id": 11, "fired": 1}], company_id=COMPANY, verified=False
        )

        self.assertEqual(result.dismissed_ids, ())
        self.assertEqual(result.dismissed_in_response, 1)
        self.assertEqual(result.status_of("11"), STAFF_UNKNOWN)

    def test_dismissed_ids_present_when_verified(self) -> None:
        result = build_status_map(
            [{"id": 11, "fired": 1}], company_id=COMPANY, verified=True
        )

        self.assertEqual(result.dismissed_ids, ("11",))

    def test_empty_map_has_no_error(self) -> None:
        result = build_status_map([], company_id=COMPANY)
        self.assertFalse(result.has_error)
        self.assertEqual(result.status_of("11"), STAFF_UNKNOWN)


class PagingTests(unittest.TestCase):
    def test_all_pages_are_read(self) -> None:
        pages = {
            1: {
                "data": [{"id": index, "fired": 0} for index in range(1, 101)],
                "meta": {"total_count": 150},
            },
            2: {
                "data": [{"id": index, "fired": 0} for index in range(101, 151)],
                "meta": {"total_count": 150},
            },
        }
        result = load_staff_statuses(
            company_id=COMPANY, api_get=fake_api(pages), verified=True
        )

        self.assertFalse(result.has_error)
        self.assertEqual(len(result.known_staff_ids), 150)

    def test_duplicate_page_does_not_loop(self) -> None:
        same = {"data": [{"id": 1, "fired": 0}], "meta": {"total_count": 500}}
        result = load_staff_statuses(
            company_id=COMPANY,
            api_get=fake_api({1: same, 2: same, 3: same}),
            verified=True,
        )

        self.assertEqual(result.known_staff_ids, ("1",))

    def test_empty_response_is_not_an_error(self) -> None:
        result = load_staff_statuses(
            company_id=COMPANY, api_get=fake_api({}), verified=True
        )

        self.assertFalse(result.has_error)
        self.assertEqual(result.known_staff_ids, ())

    def test_short_page_stops_reading(self) -> None:
        pages = {1: {"data": [{"id": 1, "fired": 0}], "meta": {}}}
        result = load_staff_statuses(
            company_id=COMPANY, api_get=fake_api(pages), verified=True
        )

        self.assertEqual(result.known_staff_ids, ("1",))


class ErrorHandlingTests(unittest.TestCase):
    def test_api_error_is_not_active_or_dismissed(self) -> None:
        def broken(path: str, params: Any = None):
            raise RuntimeError("HTTP 500")

        result = load_staff_statuses(
            company_id=COMPANY, api_get=broken, verified=True
        )

        self.assertTrue(result.has_error)
        self.assertIn("HTTP 500", result.error or "")
        self.assertEqual(result.status_of("11"), STAFF_UNKNOWN)
        self.assertEqual(result.dismissed_ids, ())

    def test_invalid_company_id_is_rejected(self) -> None:
        with self.assertRaises(StaffStatusError):
            load_staff_statuses(company_id="", api_get=fake_api({}))

    def test_malformed_payload_is_an_error_not_a_status(self) -> None:
        def bad(path: str, params: Any = None):
            return "не словарь"

        result = load_staff_statuses(
            company_id=COMPANY, api_get=bad, verified=True
        )

        # Некорректный ответ — ошибка, но не выдуманный статус.
        self.assertTrue(result.has_error or result.known_staff_ids == ())


class VerificationFlagTests(unittest.TestCase):
    def test_env_flag_enables_dismissed(self) -> None:
        pages = {1: {"data": [{"id": 11, "fired": 1}], "meta": {"total_count": 1}}}

        unverified = load_staff_statuses(
            company_id=COMPANY,
            api_get=fake_api(pages),
            env={},
        )
        verified = load_staff_statuses(
            company_id=COMPANY,
            api_get=fake_api(pages),
            env={VERIFIED_ENV: "1"},
        )

        self.assertFalse(unverified.verified)
        self.assertEqual(unverified.status_of("11"), STAFF_UNKNOWN)
        self.assertTrue(verified.verified)
        self.assertEqual(verified.status_of("11"), STAFF_DISMISSED)

    def test_explicit_flag_overrides_env(self) -> None:
        pages = {1: {"data": [{"id": 11, "fired": 1}], "meta": {"total_count": 1}}}
        result = load_staff_statuses(
            company_id=COMPANY,
            api_get=fake_api(pages),
            verified=True,
            env={},
        )

        self.assertEqual(result.status_of("11"), STAFF_DISMISSED)


class ReadOnlyTests(unittest.TestCase):
    def test_no_network_without_explicit_call(self) -> None:
        # Импорт и сборка карты сети не требуют.
        result = build_status_map([{"id": 11, "fired": 0}], company_id=COMPANY)
        self.assertIsInstance(result, StaffStatusMap)


if __name__ == "__main__":
    unittest.main()
