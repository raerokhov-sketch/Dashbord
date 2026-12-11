from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from dashboard.move_preferences import load_move_denials, save_move_denials


class MovePreferencesTests(unittest.TestCase):
    def test_manual_denials_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "reschedule_overrides.json"
            save_move_denials(path, {("78021", "123")})

            loaded = load_move_denials(path)

        self.assertEqual(loaded, {("78021", "123")})

    def test_invalid_manual_denial_data_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "reschedule_overrides.json"
            path.write_text('{"denied":[{"company_id":"78021"}]}', encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "филиал и ID записи"):
                load_move_denials(path)


if __name__ == "__main__":
    unittest.main()
