from __future__ import annotations

import unittest
from unittest.mock import patch

import export_yclients
import requests


class YclientsIntegrationTests(unittest.TestCase):
    def test_service_lookup_uses_requested_company_and_staff(self) -> None:
        with patch.object(
            export_yclients,
            "api_get",
            return_value={"data": {"services": []}},
        ) as api_get:
            export_yclients.fetch_staff_services(
                requests.Session(), 15, company_id=202
            )

        api_get.assert_called_once()
        self.assertEqual(api_get.call_args.args[1], "/book_services/202/")
        self.assertEqual(api_get.call_args.kwargs["params"], {"staff_id": 15})

    def test_company_timezone_uses_branch_timezone_name_from_working_api(self) -> None:
        with (
            patch("dashboard.yclients_data.yclients.load_config", return_value={
                "partner_token": "partner",
                "user_token": "user",
            }),
            patch("dashboard.yclients_data.yclients.build_session") as build_session,
            patch(
                "dashboard.yclients_data.yclients.api_get",
                return_value={"data": {"timezone_name": "Europe/Moscow"}},
            ) as api_get,
        ):
            from dashboard.yclients_data import fetch_company_timezones

            timezones = fetch_company_timezones(["78021"])

        self.assertEqual(timezones, {"78021": "Europe/Moscow"})
        build_session.assert_called_once_with("partner", "user")
        self.assertEqual(api_get.call_args.args[1], "/company/78021")

    def test_strict_staff_lookup_detects_incomplete_pagination(self) -> None:
        with (
            patch.object(export_yclients, "PAGE_SIZE", 2),
            patch.object(export_yclients, "ONLY_SCHEDULED_STAFF", False),
            patch.object(export_yclients, "fetch_bookable_staff_ids", return_value=set()),
            patch.object(export_yclients.time, "sleep"),
            patch.object(
                export_yclients,
                "api_get",
                side_effect=[
                    {"data": [{"id": 1}, {"id": 2}], "meta": {"total_count": 3}},
                    {"data": [], "meta": {"total_count": 3}},
                ],
            ),
        ):
            with self.assertRaisesRegex(export_yclients.YClientsError, "Неполная выгрузка"):
                export_yclients.fetch_all_staff(requests.Session(), 202, strict=True)

    def test_strict_staff_lookup_reads_next_page_without_total_metadata(self) -> None:
        with (
            patch.object(export_yclients, "PAGE_SIZE", 2),
            patch.object(export_yclients, "ONLY_SCHEDULED_STAFF", False),
            patch.object(export_yclients, "fetch_bookable_staff_ids", return_value=set()),
            patch.object(export_yclients.time, "sleep"),
            patch.object(
                export_yclients,
                "api_get",
                side_effect=[
                    {"data": [{"id": 1}, {"id": 2}]},
                    {"data": [{"id": 3}]},
                ],
            ),
        ):
            staff = export_yclients.fetch_all_staff(requests.Session(), 202, strict=True)

        self.assertEqual([item["id"] for item in staff], [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
