"""Тесты Google-транспорта (этап 0): только поддельные объекты, без сети."""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from dashboard.sheets.client import (
    RETRYABLE_STATUSES,
    GoogleSheetsClient,
    build_layout_requests,
)
from dashboard.sheets.errors import (
    SheetNotFoundError,
    SheetsConfigError,
    SheetsError,
    SheetsNotFoundError,
    SheetsPermissionError,
    SheetsUnavailableError,
)
from dashboard.sheets.schema import a1_range, column_index, column_letter

ROOT = Path(__file__).resolve().parents[1]


def _load_smoke_module():
    path = ROOT / "tools" / "sheets_smoke_test.py"
    spec = importlib.util.spec_from_file_location("sheets_smoke_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke = _load_smoke_module()


class FakeRequest:
    """Ответ Google API: результат или ошибка при `execute()`."""

    def __init__(self, result=None, error: BaseException | None = None) -> None:
        self._result = result
        self._error = error

    def execute(self):
        if self._error is not None:
            raise self._error
        return self._result


class ApiError(Exception):
    """Ошибка Google API со статусом, как у `googleapiclient.errors.HttpError`."""

    def __init__(self, status: int) -> None:
        super().__init__(f"Google API вернул статус {status}")
        self.resp = SimpleNamespace(status=status)


class Recorder:
    """Записывает вызовы и отдаёт заранее заданные ответы по имени метода."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._responses: dict[str, list] = {}

    def queue(self, name: str, *results) -> None:
        self._responses.setdefault(name, []).extend(results)

    def request(self, name: str, **kwargs) -> FakeRequest:
        self.calls.append((name, kwargs))
        queue = self._responses.get(name, [])
        result = queue.pop(0) if queue else {}
        if isinstance(result, BaseException):
            return FakeRequest(error=result)
        return FakeRequest(result=result)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]

    def last(self, name: str) -> dict:
        selected = [kwargs for call_name, kwargs in self.calls if call_name == name]
        if not selected:
            raise AssertionError(f"Вызов {name} не выполнялся.")
        return selected[-1]


class ValuesResource:
    def __init__(self, recorder: Recorder) -> None:
        self._recorder = recorder

    def get(self, **kwargs):
        return self._recorder.request("values.get", **kwargs)

    def append(self, **kwargs):
        return self._recorder.request("values.append", **kwargs)

    def clear(self, **kwargs):
        return self._recorder.request("values.clear", **kwargs)

    def update(self, **kwargs):
        return self._recorder.request("values.update", **kwargs)


class SpreadsheetsResource:
    def __init__(self, recorder: Recorder) -> None:
        self._recorder = recorder

    def get(self, **kwargs):
        return self._recorder.request("spreadsheets.get", **kwargs)

    def batchUpdate(self, **kwargs):
        return self._recorder.request("spreadsheets.batchUpdate", **kwargs)

    def values(self) -> ValuesResource:
        return ValuesResource(self._recorder)


class FakeService:
    def __init__(self, recorder: Recorder) -> None:
        self._recorder = recorder

    def spreadsheets(self) -> SpreadsheetsResource:
        return SpreadsheetsResource(self._recorder)


def make_client(recorder: Recorder, *, retries: int = 3):
    sleeps: list[float] = []
    client = GoogleSheetsClient(
        service_account_json="no-key.json",
        spreadsheet_id="spreadsheet-test",
        retries=retries,
        sleep=sleeps.append,
        service=FakeService(recorder),
    )
    return client, sleeps


class SchemaTests(unittest.TestCase):
    def test_a1_range_quotes_sheet_name(self) -> None:
        self.assertEqual(a1_range("Сводка", "A1:C1"), "'Сводка'!A1:C1")
        self.assertEqual(a1_range("О'Лист", "A1"), "'О''Лист'!A1")

    def test_column_index_and_letter_round_trip(self) -> None:
        for index in (1, 26, 27, 52, 703):
            self.assertEqual(column_index(column_letter(index)), index)


class LayoutRequestTests(unittest.TestCase):
    def test_freeze_width_wrap_hidden_and_protection_requests(self) -> None:
        requests = build_layout_requests(
            5,
            column_widths={1: 140, 0: 80},
            wrap_columns=(2, 3),
            hidden_columns=(4,),
            frozen_rows=1,
            frozen_columns=2,
            protected_ranges=("A1:A1",),
        )

        self.assertEqual(len(requests), 6)
        self.assertEqual(
            requests[0],
            {
                "updateSheetProperties": {
                    "properties": {
                        "sheetId": 5,
                        "gridProperties": {
                            "frozenRowCount": 1,
                            "frozenColumnCount": 2,
                        },
                    },
                    "fields": (
                        "gridProperties.frozenRowCount,"
                        "gridProperties.frozenColumnCount"
                    ),
                }
            },
        )
        widths = [item["updateDimensionProperties"] for item in requests[1:3]]
        self.assertEqual([item["range"]["startIndex"] for item in widths], [0, 1])
        self.assertEqual(
            [item["properties"]["pixelSize"] for item in widths], [80, 140]
        )
        hidden = requests[3]["updateDimensionProperties"]
        self.assertTrue(hidden["properties"]["hiddenByUser"])
        self.assertTrue(hidden["range"]["endIndex"] == 5)
        wrap = requests[4]["repeatCell"]
        self.assertEqual(wrap["range"]["startColumnIndex"], 2)
        self.assertEqual(wrap["range"]["endColumnIndex"], 4)
        self.assertEqual(wrap["cell"]["userEnteredFormat"]["wrapStrategy"], "WRAP")
        protection = requests[5]["addProtectedRange"]["protectedRange"]
        self.assertEqual(
            protection["range"],
            {
                "sheetId": 5,
                "startColumnIndex": 0,
                "endColumnIndex": 1,
                "startRowIndex": 0,
                "endRowIndex": 1,
            },
        )
        self.assertTrue(protection["warningOnly"])

    def test_protected_range_without_rows_covers_whole_columns(self) -> None:
        requests = build_layout_requests(7, protected_ranges=("A:B",))
        grid = requests[0]["addProtectedRange"]["protectedRange"]["range"]
        self.assertEqual(
            grid, {"sheetId": 7, "startColumnIndex": 0, "endColumnIndex": 2}
        )

    def test_layout_requests_validate_input(self) -> None:
        with self.assertRaises(ValueError):
            build_layout_requests(1, column_widths={0: 0})
        with self.assertRaises(ValueError):
            build_layout_requests(1, frozen_rows=-1)
        with self.assertRaises(ValueError):
            build_layout_requests(1, protected_ranges=("B:A",))


class ClientReadWriteTests(unittest.TestCase):
    def test_read_values_uses_quoted_range(self) -> None:
        recorder = Recorder()
        recorder.queue("values.get", {"values": [["a", None, 1]]})
        client, _ = make_client(recorder)

        rows = client.read_values("Сводка", "A1:C1")

        self.assertEqual(rows, [["a", "", "1"]])
        self.assertEqual(recorder.last("values.get")["range"], "'Сводка'!A1:C1")
        self.assertEqual(
            recorder.last("values.get")["valueRenderOption"], "FORMATTED_VALUE"
        )

    def test_copied_writes_keep_raw_value_input(self) -> None:
        recorder = Recorder()
        recorder.queue("values.append", {"updates": {"updatedRange": "'Журнал'!A5"}})
        recorder.queue("values.update", {})
        client, _ = make_client(recorder)

        self.assertEqual(client.append_rows("Журнал", [["x"]]), "'Журнал'!A5")
        client.update_values("Журнал", "A1", [["x"]])

        self.assertEqual(recorder.last("values.append")["valueInputOption"], "RAW")
        self.assertEqual(
            recorder.last("values.append")["insertDataOption"], "INSERT_ROWS"
        )
        self.assertEqual(recorder.last("values.update")["valueInputOption"], "RAW")

    def test_write_values_uses_user_entered_by_default(self) -> None:
        recorder = Recorder()
        client, _ = make_client(recorder)

        client.write_values("Кого позвать", "B2", [["текст", "=1+1"]])

        kwargs = recorder.last("values.update")
        self.assertEqual(kwargs["valueInputOption"], "USER_ENTERED")
        self.assertEqual(kwargs["range"], "'Кого позвать'!B2")
        self.assertEqual(kwargs["body"]["values"], [["текст", "=1+1"]])

    def test_write_values_accepts_explicit_value_input_option(self) -> None:
        recorder = Recorder()
        client, _ = make_client(recorder)

        client.write_values("Журнал", "A1", [["1"]], value_input_option="RAW")

        self.assertEqual(recorder.last("values.update")["valueInputOption"], "RAW")

    def test_clear_values_uses_quoted_range(self) -> None:
        recorder = Recorder()
        recorder.queue(
            "values.clear",
            {
                "spreadsheetId": "spreadsheet-test",
                "clearedRange": "'Кого позвать'!A1:J10",
            },
        )
        client, _ = make_client(recorder)

        answer = client.clear_values("Кого позвать", "A1:J10")

        kwargs = recorder.last("values.clear")
        self.assertEqual(kwargs["spreadsheetId"], "spreadsheet-test")
        self.assertEqual(kwargs["range"], "'Кого позвать'!A1:J10")
        self.assertEqual(answer["clearedRange"], "'Кого позвать'!A1:J10")


class ClientSheetOperationTests(unittest.TestCase):
    def test_create_sheet_returns_new_id(self) -> None:
        recorder = Recorder()
        recorder.queue(
            "spreadsheets.batchUpdate",
            {"replies": [{"addSheet": {"properties": {"sheetId": 12}}}]},
        )
        client, _ = make_client(recorder)

        sheet_id = client.create_sheet("Сводка", rows=50, columns=10, index=1)

        self.assertEqual(sheet_id, 12)
        body = recorder.last("spreadsheets.batchUpdate")["body"]
        self.assertEqual(
            body["requests"][0]["addSheet"]["properties"],
            {
                "title": "Сводка",
                "gridProperties": {"rowCount": 50, "columnCount": 10},
                "index": 1,
            },
        )

    def test_create_sheet_rejects_missing_id_and_blank_title(self) -> None:
        recorder = Recorder()
        recorder.queue("spreadsheets.batchUpdate", {"replies": []})
        client, _ = make_client(recorder)

        with self.assertRaises(SheetsError):
            client.create_sheet("Сводка")
        with self.assertRaises(ValueError):
            client.create_sheet("   ")

    def test_sheet_id_raises_with_available_titles(self) -> None:
        recorder = Recorder()
        recorder.queue(
            "spreadsheets.get",
            {"sheets": [{"properties": {"sheetId": 1, "title": "Сводка"}}]},
        )
        client, _ = make_client(recorder)

        with self.assertRaises(SheetNotFoundError) as raised:
            client.sheet_id("Кого позвать")
        self.assertIn("Сводка", str(raised.exception))

    def test_ensure_sheet_returns_existing_without_create(self) -> None:
        recorder = Recorder()
        recorder.queue(
            "spreadsheets.get",
            {"sheets": [{"properties": {"sheetId": 3, "title": "Сводка"}}]},
        )
        client, _ = make_client(recorder)

        self.assertEqual(client.ensure_sheet("Сводка"), 3)
        self.assertNotIn("spreadsheets.batchUpdate", recorder.names())

    def test_ensure_sheet_creates_missing(self) -> None:
        recorder = Recorder()
        recorder.queue("spreadsheets.get", {"sheets": []})
        recorder.queue(
            "spreadsheets.batchUpdate",
            {"replies": [{"addSheet": {"properties": {"sheetId": 9}}}]},
        )
        client, _ = make_client(recorder)

        self.assertEqual(client.ensure_sheet("Журнал"), 9)

    def test_delete_rows_uses_sheet_id_and_one_based_rows(self) -> None:
        recorder = Recorder()
        recorder.queue(
            "spreadsheets.get",
            {"sheets": [{"properties": {"sheetId": 4, "title": "Журнал"}}]},
        )
        client, _ = make_client(recorder)

        client.delete_rows("Журнал", 5, 5)

        request = recorder.last("spreadsheets.batchUpdate")["body"]["requests"][0]
        self.assertEqual(
            request["deleteDimension"]["range"],
            {"sheetId": 4, "dimension": "ROWS", "startIndex": 4, "endIndex": 5},
        )

    def test_apply_layout_sends_one_batch_update(self) -> None:
        recorder = Recorder()
        recorder.queue(
            "spreadsheets.get",
            {"sheets": [{"properties": {"sheetId": 6, "title": "Кого позвать"}}]},
        )
        recorder.queue("spreadsheets.batchUpdate", {"replies": []})
        client, _ = make_client(recorder)

        client.apply_layout(
            "Кого позвать",
            column_widths={0: 120},
            hidden_columns=(9,),
            frozen_rows=1,
            protected_ranges=("A1:A1",),
        )

        body = recorder.last("spreadsheets.batchUpdate")["body"]
        self.assertEqual(len(body["requests"]), 4)
        self.assertEqual(
            [name for request in body["requests"] for name in request],
            [
                "updateSheetProperties",
                "updateDimensionProperties",
                "updateDimensionProperties",
                "addProtectedRange",
            ],
        )

    def test_empty_batch_update_does_not_call_api(self) -> None:
        recorder = Recorder()
        client, _ = make_client(recorder)

        self.assertEqual(client.batch_update([]), {})
        self.assertEqual(recorder.calls, [])


class RetryAndErrorMappingTests(unittest.TestCase):
    def test_retryable_status_is_retried(self) -> None:
        recorder = Recorder()
        recorder.queue("values.get", ApiError(429), {"values": [["ok"]]})
        client, sleeps = make_client(recorder, retries=2)

        self.assertEqual(client.read_values("Сводка", "A1"), [["ok"]])
        self.assertEqual(len(recorder.calls), 2)
        self.assertEqual(sleeps, [1.0])

    def test_permission_error_is_not_retried(self) -> None:
        recorder = Recorder()
        recorder.queue("values.get", ApiError(403))
        client, sleeps = make_client(recorder, retries=3)

        with self.assertRaises(SheetsPermissionError):
            client.read_values("Сводка", "A1")
        self.assertEqual(len(recorder.calls), 1)
        self.assertEqual(sleeps, [])

    def test_not_found_maps_to_not_found_error(self) -> None:
        recorder = Recorder()
        recorder.queue("values.get", ApiError(404))
        client, _ = make_client(recorder)

        with self.assertRaises(SheetsNotFoundError):
            client.read_values("Сводка", "A1")

    def test_unavailable_after_last_attempt(self) -> None:
        recorder = Recorder()
        recorder.queue("values.get", ApiError(500), ApiError(502))
        client, sleeps = make_client(recorder, retries=1)

        with self.assertRaises(SheetsUnavailableError):
            client.read_values("Сводка", "A1")
        self.assertEqual(len(recorder.calls), 2)
        self.assertEqual(sleeps, [1.0])

    def test_network_error_is_retried_then_succeeds(self) -> None:
        recorder = Recorder()
        recorder.queue("values.get", TimeoutError("timed out"), {"values": []})
        client, sleeps = make_client(recorder, retries=1)

        self.assertEqual(client.read_values("Сводка", "A1"), [])
        self.assertEqual(len(recorder.calls), 2)
        self.assertEqual(sleeps, [1.0])

    def test_retryable_statuses_constant_is_unchanged(self) -> None:
        self.assertEqual(RETRYABLE_STATUSES, frozenset({429, 500, 502, 503, 504}))


class SmokeSettingsTests(unittest.TestCase):
    def test_defaults_without_env(self) -> None:
        settings = smoke.load_settings(env={})

        self.assertEqual(settings["spreadsheet_id"], "")
        self.assertEqual(settings["service_account_json"], "")
        self.assertEqual(settings["sheet_summary"], "Сводка")
        self.assertEqual(settings["sheet_calls"], "Кого позвать")
        self.assertEqual(settings["sheet_log"], "Журнал")
        self.assertEqual(settings["timeout"], 30.0)
        self.assertEqual(settings["retries"], 3)

    def test_env_overrides_settings(self) -> None:
        settings = smoke.load_settings(
            env={
                "GOOGLE_SPREADSHEET_ID": " copy-id ",
                "GOOGLE_SHEET_LOG": "Лог",
                "GOOGLE_SHEETS_TIMEOUT": "12.5",
                "GOOGLE_SHEETS_RETRIES": "5",
            }
        )

        self.assertEqual(settings["spreadsheet_id"], "copy-id")
        self.assertEqual(settings["sheet_log"], "Лог")
        self.assertEqual(settings["timeout"], 12.5)
        self.assertEqual(settings["retries"], 5)

    def test_invalid_numbers_are_reported(self) -> None:
        with self.assertRaises(SheetsConfigError):
            smoke.load_settings(env={"GOOGLE_SHEETS_TIMEOUT": "abc"})
        with self.assertRaises(SheetsConfigError):
            smoke.load_settings(env={"GOOGLE_SHEETS_RETRIES": "many"})
        with self.assertRaises(SheetsConfigError):
            smoke.load_settings(env={"GOOGLE_SHEETS_RETRIES": "-1"})

    def test_write_requires_explicit_flag(self) -> None:
        with self.assertRaises(SheetsConfigError):
            smoke.assert_write_allowed(
                write_test=False,
                spreadsheet_id="copy-id",
                service_account_json="key.json",
            )

    def test_write_requires_id_and_existing_key_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SheetsConfigError):
                smoke.assert_write_allowed(
                    write_test=True,
                    spreadsheet_id="",
                    service_account_json=str(Path(tmp) / "key.json"),
                )

            key_path = Path(tmp) / "key.json"
            key_path.write_text("{}", encoding="utf-8")
            with self.assertRaises(SheetsConfigError):
                smoke.assert_write_allowed(
                    write_test=True,
                    spreadsheet_id="copy-id",
                    service_account_json=str(Path(tmp) / "missing.json"),
                )

            smoke.assert_write_allowed(
                write_test=True,
                spreadsheet_id="copy-id",
                service_account_json=str(key_path),
            )



