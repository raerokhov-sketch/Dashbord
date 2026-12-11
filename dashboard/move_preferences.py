"""Persistent local opt-outs for manual appointment-move recommendations."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any

from dashboard.service_timings import normalize_identifier


def load_move_denials(path: Path) -> set[tuple[str, str]]:
    if not path.exists():
        return set()
    try:
        with path.open(encoding="utf-8") as source:
            payload: Any = json.load(source)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Не удалось прочитать запреты переноса: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("denied"), list):
        raise ValueError("Файл запретов переноса имеет некорректный формат.")
    denials = set()
    for entry in payload["denied"]:
        if not isinstance(entry, dict):
            raise ValueError("Запись запрета переноса имеет некорректный формат.")
        company_id = normalize_identifier(entry.get("company_id"))
        record_id = normalize_identifier(entry.get("record_id"))
        if company_id is None or record_id is None:
            raise ValueError("Запрет переноса должен содержать филиал и ID записи.")
        denials.add((company_id, record_id))
    return denials


def save_move_denials(path: Path, denials: set[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = []
    for company_id, record_id in denials:
        normalized_company = normalize_identifier(company_id)
        normalized_record = normalize_identifier(record_id)
        if normalized_company is None or normalized_record is None:
            raise ValueError("Запрет переноса должен содержать филиал и ID записи.")
        normalized.append(
            {"company_id": normalized_company, "record_id": normalized_record}
        )
    payload = {"denied": sorted(normalized, key=lambda item: (item["company_id"], item["record_id"]))}

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as destination:
            temporary_path = Path(destination.name)
            json.dump(payload, destination, ensure_ascii=False, indent=2)
            destination.write("\n")
            destination.flush()
            os.fsync(destination.fileno())
        os.replace(temporary_path, path)
    except OSError as exc:
        raise ValueError(f"Не удалось сохранить запреты переноса: {exc}") from exc
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
