from __future__ import annotations

import os
import unittest
from datetime import date
from unittest.mock import MagicMock, patch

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


class YclientsApiBaseTests(unittest.TestCase):
    """Адрес API берётся из YCLIENTS_API_BASE; сеть не используется."""

    def _ok_response(self) -> MagicMock:
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"success": True, "data": []}
        return response

    def _env_without_api_base(self) -> dict[str, str]:
        return {
            key: value
            for key, value in os.environ.items()
            if key != "YCLIENTS_API_BASE"
        }

    def test_default_api_base_is_partner_api(self) -> None:
        session = MagicMock()
        session.get.return_value = self._ok_response()

        with patch.dict(os.environ, self._env_without_api_base(), clear=True):
            export_yclients.api_get(session, "/companies", params={"my": 1})

        self.assertEqual(
            session.get.call_args.args[0],
            "https://partner-api.yclients.ru/api/v1/companies",
        )

    def test_env_overrides_api_base_for_old_address(self) -> None:
        session = MagicMock()
        session.get.return_value = self._ok_response()

        with patch.dict(
            os.environ,
            {"YCLIENTS_API_BASE": "https://api.yclients.com/api/v1"},
            clear=True,
        ):
            export_yclients.api_get(session, "/companies")

        self.assertEqual(
            session.get.call_args.args[0],
            "https://api.yclients.com/api/v1/companies",
        )

    def test_trailing_slash_does_not_double_slash(self) -> None:
        session = MagicMock()
        session.get.return_value = self._ok_response()

        with patch.dict(
            os.environ,
            {"YCLIENTS_API_BASE": "https://partner-api.yclients.ru/api/v1/"},
            clear=True,
        ):
            export_yclients.api_get(session, "/companies")

        url = session.get.call_args.args[0]
        self.assertEqual(url, "https://partner-api.yclients.ru/api/v1/companies")
        self.assertEqual(url.count("//"), 1)

    def test_blank_env_falls_back_to_default_api_base(self) -> None:
        for value in ("", "   "):
            session = MagicMock()
            session.get.return_value = self._ok_response()

            with patch.dict(os.environ, {"YCLIENTS_API_BASE": value}, clear=True):
                export_yclients.api_get(session, "/companies")

            self.assertEqual(
                session.get.call_args.args[0],
                "https://partner-api.yclients.ru/api/v1/companies",
            )

    def test_retries_retry_429_but_not_403(self) -> None:
        rate_limited = MagicMock()
        rate_limited.status_code = 429
        rate_limited.json.return_value = {"meta": {"message": "rate limit"}}
        forbidden = MagicMock()
        forbidden.status_code = 403
        forbidden.json.return_value = {"meta": {"message": "forbidden"}}

        session = MagicMock()
        session.get.side_effect = [rate_limited, self._ok_response()]
        with (
            patch.dict(os.environ, self._env_without_api_base(), clear=True),
            patch.object(export_yclients.time, "sleep"),
        ):
            payload = export_yclients.api_get(session, "/companies")

        self.assertEqual(payload["data"], [])
        self.assertEqual(session.get.call_count, 2)

        session_403 = MagicMock()
        session_403.get.return_value = forbidden
        with (
            patch.dict(os.environ, self._env_without_api_base(), clear=True),
            patch.object(export_yclients.time, "sleep"),
        ):
            with self.assertRaisesRegex(export_yclients.YClientsError, "HTTP 403"):
                export_yclients.api_get(session_403, "/companies")

        self.assertEqual(session_403.get.call_count, 1)


if __name__ == "__main__":
    unittest.main()

