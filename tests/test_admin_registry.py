"""Реестр администраторов: выбор ответственного и отказ при неоднозначности."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from dashboard.admin_registry import (
    AdminRegistryError,
    default_admin_registry_path,
    load_admin_registry,
)


def write_registry(directory: str, text: str) -> Path:
    path = Path(directory) / "78021.yaml"
    path.write_text(text, encoding="utf-8")
    return path


class RegistryParsingTests(unittest.TestCase):
    def test_missing_file_gives_empty_registry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = load_admin_registry(Path(directory) / "78021.yaml")

        self.assertEqual(registry.administrators, ())
        self.assertEqual(registry.active, ())

    def test_empty_list_is_not_an_error_but_has_no_administrators(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory, "company_id: '78021'\nadministrators: []\n"
            )
            registry = load_admin_registry(path)

        self.assertEqual(registry.administrators, ())
        with self.assertRaises(AdminRegistryError):
            registry.require_default()

    def test_entries_are_read_with_name_and_activity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory,
                "company_id: '78021'\n"
                "administrators:\n"
                "  - id: 'adm-01'\n"
                "    name: 'Иванова Мария'\n"
                "    active: true\n"
                "  - id: 'adm-02'\n"
                "    name: 'Петрова Ольга'\n"
                "    active: false\n",
            )
            registry = load_admin_registry(path)

        self.assertEqual(len(registry.administrators), 2)
        self.assertEqual(registry.administrators[0].title, "Иванова Мария")
        self.assertEqual([item.id for item in registry.active], ["adm-01"])
        self.assertEqual(registry.require("adm-01").name, "Иванова Мария")

    def test_title_falls_back_to_id_when_name_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory,
                "administrators:\n"
                "  - id: 'adm-07'\n"
                "    name: ''\n",
            )
            registry = load_admin_registry(path)

        self.assertEqual(registry.administrators[0].title, "adm-07")


class RegistrySelectionTests(unittest.TestCase):
    def test_default_requires_exactly_one_active_administrator(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory,
                "administrators:\n"
                "  - id: 'adm-01'\n"
                "    name: 'Иванова Мария'\n",
            )
            registry = load_admin_registry(path)

        self.assertEqual(registry.require_default().id, "adm-01")

    def test_two_active_administrators_are_ambiguous(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory,
                "administrators:\n"
                "  - id: 'adm-01'\n"
                "    name: 'Иванова Мария'\n"
                "  - id: 'adm-02'\n"
                "    name: 'Петрова Ольга'\n",
            )
            registry = load_admin_registry(path)

        with self.assertRaises(AdminRegistryError) as context:
            registry.require_default()
        self.assertIn("несколько активных", str(context.exception))
        self.assertEqual(registry.require("adm-02").id, "adm-02")

    def test_disabled_administrator_cannot_be_selected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory,
                "administrators:\n"
                "  - id: 'adm-01'\n"
                "    name: 'Иванова Мария'\n"
                "    active: false\n",
            )
            registry = load_admin_registry(path)

        with self.assertRaises(AdminRegistryError) as context:
            registry.require("adm-01")
        self.assertIn("отключён", str(context.exception))

    def test_unknown_administrator_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory,
                "administrators:\n"
                "  - id: 'adm-01'\n"
                "    name: 'Иванова Мария'\n",
            )
            registry = load_admin_registry(path)

        with self.assertRaises(AdminRegistryError):
            registry.require("нет-такого")


class RegistryValidationTests(unittest.TestCase):
    def test_duplicate_id_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory,
                "administrators:\n"
                "  - id: 'adm-01'\n"
                "    name: 'Иванова Мария'\n"
                "  - id: 'adm-01'\n"
                "    name: 'Другая'\n",
            )
            with self.assertRaises(AdminRegistryError):
                load_admin_registry(path)

    def test_entry_without_id_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(
                directory,
                "administrators:\n"
                "  - name: 'Без идентификатора'\n",
            )
            with self.assertRaises(AdminRegistryError):
                load_admin_registry(path)

    def test_registry_is_not_a_dict(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = write_registry(directory, "- просто\n- список\n")
            with self.assertRaises(AdminRegistryError):
                load_admin_registry(path)

    def test_default_path_is_built_from_company_id(self) -> None:
        path = default_admin_registry_path("78021")
        self.assertEqual(path.name, "78021.yaml")
        self.assertEqual(path.parent.name, "users")

    def test_masters_export_is_never_used_as_a_source(self) -> None:
        """Справочник мастеров YCLIENTS не читается: модуль о нём не знает."""
        module_source = (
            Path(__file__).resolve().parents[1] / "dashboard" / "admin_registry.py"
        ).read_text(encoding="utf-8")

        self.assertNotIn("services_catalog", module_source)
        self.assertNotIn("staff_services_price", module_source)
        self.assertNotIn("read_export_catalog", module_source)


if __name__ == "__main__":
    unittest.main()


class RegistryDefaultTests(unittest.TestCase):
    """Необязательное поле default в config/users/<филиал>.yaml."""

    def _load(self, text: str):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "78021.yaml"
        path.write_text(text, encoding="utf-8")
        return load_admin_registry(path)

    def test_default_is_parsed(self) -> None:
        registry = self._load(
            "default: 'adm-02'\n"
            "administrators:\n"
            "  - id: 'adm-01'\n"
            "  - id: 'adm-02'\n"
        )

        self.assertEqual(registry.default_id, "adm-02")

    def test_default_selects_among_several_active(self) -> None:
        registry = self._load(
            "default: 'adm-02'\n"
            "administrators:\n"
            "  - id: 'adm-01'\n"
            "  - id: 'adm-02'\n"
        )

        self.assertEqual(registry.require_default().id, "adm-02")

    def test_default_to_disabled_admin_is_reported(self) -> None:
        registry = self._load(
            "default: 'adm-02'\n"
            "administrators:\n"
            "  - id: 'adm-01'\n"
            "  - id: 'adm-02'\n"
            "    active: false\n"
        )

        with self.assertRaises(AdminRegistryError) as context:
            registry.require_default()
        message = str(context.exception)
        self.assertIn("по умолчанию", message)
        self.assertIn("отключён", message)

    def test_default_to_unknown_admin_is_reported(self) -> None:
        registry = self._load(
            "default: 'adm-99'\n"
            "administrators:\n"
            "  - id: 'adm-01'\n"
        )

        with self.assertRaises(AdminRegistryError) as context:
            registry.require_default()
        self.assertIn("не найден", str(context.exception))

    def test_without_default_several_active_is_ambiguous(self) -> None:
        registry = self._load(
            "administrators:\n"
            "  - id: 'adm-01'\n"
            "  - id: 'adm-02'\n"
        )

        with self.assertRaises(AdminRegistryError) as context:
            registry.require_default()
        self.assertIn("default", str(context.exception))

    def test_default_and_single_active_work_together(self) -> None:
        registry = self._load(
            "default: 'adm-01'\n"
            "administrators:\n"
            "  - id: 'adm-01'\n"
        )

        self.assertEqual(registry.require_default().id, "adm-01")
