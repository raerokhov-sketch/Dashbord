from __future__ import annotations

import unittest
from datetime import date
from unittest.mock import patch

from dashboard.yclients_data import (
    MAX_VISIT_HISTORY_PAGE_SIZE,
    VISIT_HISTORY_PAGE_SIZE,
    _fetch_records,
    _fetch_records_range,
    _fetch_slots,
    _records_page_size,
)
import export_yclients


class YclientsDataTests(unittest.TestCase):
    def test_book_times_request_uses_selected_company_id(self) -> None:
        with (
            patch("dashboard.yclients_data.time.sleep"),
            patch(
                "dashboard.yclients_data.yclients.api_get",
                return_value={"data": []},
            ) as api_get,
            patch("dashboard.yclients_data.normalize_service_slots", return_value=[]),
        ):
            _fetch_slots(
                object(),
                date(2026, 10, 18),
                "78021",
                "11",
                "Мастер",
                [{"id": "50"}],
                ("50",),
                "20202",
            )

        self.assertEqual(
            api_get.call_args.args[1],
            "/book_times/20202/11/2026-10-18",
        )

    def test_records_fetch_all_pages_without_total_metadata(self) -> None:
        page_payloads = [
            {"data": [{"id": 1}, {"id": 2}]},
            {"data": [{"id": 3}]},
            {"data": []},
        ]
        requested_pages: list[int] = []

        def fetch_page(
            session: object, path: str, params: dict[str, object]
        ) -> dict[str, object]:
            self.assertIsNotNone(session)
            self.assertIn("/records/", path)
            requested_pages.append(int(params["page"]))
            return page_payloads[len(requested_pages) - 1]

        with (
            patch("dashboard.yclients_data.VISIT_HISTORY_PAGE_SIZE", 2),
            patch("dashboard.yclients_data.time.sleep"),
            patch(
                "dashboard.yclients_data.yclients.api_get",
                side_effect=fetch_page,
            ),
        ):
            records = _fetch_records(object(), date(2026, 10, 18))

        self.assertEqual([item["id"] for item in records], [1, 2, 3])
        self.assertEqual(requested_pages, [1, 2, 3])

    def test_records_fetch_range_reads_all_pages_and_preserves_selected_dates(self) -> None:
        page_payloads = [
            {"data": [{"id": 1}, {"id": 2}], "meta": {"total_count": 3}},
            {"data": [{"id": 3}], "meta": {"total_count": 3}},
        ]
        requests: list[dict[str, object]] = []

        def fetch_page(
            session: object, path: str, params: dict[str, object]
        ) -> dict[str, object]:
            requests.append(dict(params))
            return page_payloads[len(requests) - 1]

        with (
            patch("dashboard.yclients_data.VISIT_HISTORY_PAGE_SIZE", 2),
            patch("dashboard.yclients_data.time.sleep"),
            patch("dashboard.yclients_data.yclients.api_get", side_effect=fetch_page),
        ):
            records = _fetch_records_range(
                object(),
                date(2025, 4, 1),
                date(2026, 10, 1),
                "20202",
            )

        self.assertEqual([item["id"] for item in records], [1, 2, 3])
        self.assertEqual([item["page"] for item in requests], [1, 2])
        self.assertEqual(requests[0]["start_date"], "2025-04-01")
        self.assertEqual(requests[0]["end_date"], "2026-10-01")
        self.assertTrue(all(item["count"] == 2 for item in requests))

    def test_records_fetch_rejects_incomplete_reported_total(self) -> None:
        with (
            patch("dashboard.yclients_data.VISIT_HISTORY_PAGE_SIZE", 2),
            patch("dashboard.yclients_data.time.sleep"),
            patch(
                "dashboard.yclients_data.yclients.api_get",
                side_effect=[
                    {"data": [{"id": 1}, {"id": 2}], "meta": {"total_count": 3}},
                    {"data": []},
                ],
            ),
        ):
            with self.assertRaisesRegex(
                export_yclients.YClientsError, "Неполная выгрузка записей"
            ):
                _fetch_records(object(), date(2026, 10, 18))

    def test_records_fetch_rejects_repeated_page(self) -> None:
        page = {"data": [{"id": 1}, {"id": 2}]}
        with (
            patch("dashboard.yclients_data.VISIT_HISTORY_PAGE_SIZE", 2),
            patch("dashboard.yclients_data.time.sleep"),
            patch(
                "dashboard.yclients_data.yclients.api_get",
                side_effect=[page, page],
            ),
        ):
            with self.assertRaisesRegex(
                export_yclients.YClientsError, "повторила страницу"
            ):
                _fetch_records(object(), date(2026, 10, 18))

    def test_default_page_size_is_one_thousand(self) -> None:
        self.assertEqual(VISIT_HISTORY_PAGE_SIZE, 1000)
        self.assertEqual(_records_page_size(), 1000)

    def test_page_size_is_capped_at_api_limit(self) -> None:
        # YCLIENTS при count > 1000 молча отдаёт 100 записей, поэтому значение
        # ограничивается сверху, а не передаётся как есть.
        self.assertEqual(MAX_VISIT_HISTORY_PAGE_SIZE, 1000)
        with patch("dashboard.yclients_data.VISIT_HISTORY_PAGE_SIZE", 5000):
            self.assertEqual(_records_page_size(), MAX_VISIT_HISTORY_PAGE_SIZE)

    def test_page_size_never_below_one(self) -> None:
        for value in (0, -10):
            with patch("dashboard.yclients_data.VISIT_HISTORY_PAGE_SIZE", value):
                self.assertEqual(_records_page_size(), 1)

    def test_page_size_survives_invalid_value(self) -> None:
        with patch("dashboard.yclients_data.VISIT_HISTORY_PAGE_SIZE", "abc"):
            self.assertEqual(_records_page_size(), MAX_VISIT_HISTORY_PAGE_SIZE)

    def test_page_size_is_sent_to_api_not_export_constant(self) -> None:
        requests: list[dict[str, object]] = []

        def fetch_page(
            session: object, path: str, params: dict[str, object]
        ) -> dict[str, object]:
            requests.append(dict(params))
            return {"data": [{"id": 1}], "meta": {"total_count": 1}}

        with (
            patch("dashboard.yclients_data.VISIT_HISTORY_PAGE_SIZE", 777),
            patch.object(export_yclients, "PAGE_SIZE", 100),
            patch("dashboard.yclients_data.time.sleep"),
            patch(
                "dashboard.yclients_data.yclients.api_get", side_effect=fetch_page
            ),
        ):
            _fetch_records_range(
                object(), date(2025, 4, 1), date(2026, 10, 1), "20202"
            )

        self.assertEqual(requests[0]["count"], 777)


if __name__ == "__main__":
    unittest.main()

