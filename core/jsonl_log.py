"""Журнал событий в JSONL (одно событие — одна строка).

Формат одинаковый для всех событий::

    {"ts": "2026-12-18T10:00:00.123Z", "event": "NEWS_SIGNAL", ...}

Файл дописывается и читается как есть (grep, дашборд, тесты).
Используется новыми сканерами и роботом robot_tape.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.config import PROJECT_ROOT


class JsonlLogger:
    """Потокобезопасная запись событий в JSONL-файл."""

    def __init__(self, path: str | Path, clock: Any = time.time) -> None:
        self.path = Path(path)
        if not self.path.is_absolute():
            self.path = PROJECT_ROOT / self.path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._clock = clock

    def _ts(self) -> str:
        """Текущее время UTC в ISO-8601 с миллисекундами."""
        return (
            datetime.fromtimestamp(self._clock(), tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

    def log(self, event: str, **fields: Any) -> dict[str, Any]:
        """Записать событие и вернуть словарь (удобно для тестов).

        Args:
            event: имя события (NEWS_SIGNAL, TAPE_SPIKE, ERROR, ...).
            fields: произвольные поля события.

        Returns:
            Записанный словарь целиком.
        """
        record: dict[str, Any] = {"ts": self._ts(), "event": event, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock, self.path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        return record
