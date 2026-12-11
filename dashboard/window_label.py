"""Подписи начала окна: одно место на весь проект.

Очередь дня не назначает время: карточке ставится началом полночь, это ключ
дня, а не время записи. Поэтому полночь нигде не печатается как «00:00» —
вместо времени показывается «(на день)», одинаково в карточке, сообщении,
задаче администратору, черновике, файле и выгрузке.

Реальное окно с началом в 00:00 невозможно: смены салона начинаются позже,
поэтому такая подпись всегда означает очередь на день.
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any

DAY_START_TEXT = "(на день)"


def is_day_start(moment: Any) -> bool:
    """Начало суток: полночь — признак очереди на день, а не времени записи."""
    return isinstance(moment, datetime) and moment.time() == time.min


def window_label(moment: Any, *, with_year: bool = True) -> str:
    """Подпись окна для таблиц: «10.12.2026 16:00» или «10.12.2026 (на день)»."""
    if not isinstance(moment, datetime):
        return "" if moment is None else str(moment)
    day = f"{moment:%d.%m.%Y}" if with_year else f"{moment:%d.%m}"
    if is_day_start(moment):
        return f"{day} {DAY_START_TEXT}"
    return f"{day} {moment:%H:%M}"


def message_label(moment: Any, *, with_year: bool = False) -> str:
    """Подпись окна в тексте: «10.12 в 16:00» или «10.12 (на день)»."""
    if not isinstance(moment, datetime):
        return "" if moment is None else str(moment)
    day = f"{moment:%d.%m.%Y}" if with_year else f"{moment:%d.%m}"
    if is_day_start(moment):
        return f"{day} {DAY_START_TEXT}"
    return f"{day} в {moment:%H:%M}"


__all__ = ["DAY_START_TEXT", "is_day_start", "message_label", "window_label"]
