"""Режим автосканирования скринера «Импульс»: вкл/выкл + интервал.

Работает независимо от автоскана POC-уровней. Режим и интервал хранятся в JSON
и читаются планировщиком на каждом тике, поэтому переключаются без перезапуска
сервера.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

from core.logger import get_logger
from dashboard.config import DATA_DIR

logger = get_logger(__name__)

IMPULSE_MODE_FILE = DATA_DIR / "impulse_mode.json"

MODE_MANUAL = "manual"
MODE_AUTO = "auto"
MODES: tuple[str, ...] = (MODE_MANUAL, MODE_AUTO)

# Те же интервалы, что и у автоскана POC: 1, 10, 30 мин, 1 час.
INTERVALS: tuple[int, ...] = (60, 600, 1800, 3600)
DEFAULT_INTERVAL_SEC = 300


@dataclass(slots=True)
class ImpulseModeSettings:
    """Режим автоскана «Импульс» и интервал в секундах."""

    mode: str = MODE_MANUAL
    interval_sec: int = DEFAULT_INTERVAL_SEC

    @classmethod
    def load(cls) -> "ImpulseModeSettings":
        """Прочитать настройку с диска; ошибка чтения — безопасный ручной режим."""
        try:
            raw = json.loads(IMPULSE_MODE_FILE.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        return cls.from_dict(raw)

    def save(self) -> None:
        """Атомарно записать настройку."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        temp = IMPULSE_MODE_FILE.with_suffix(".tmp")
        temp.write_text(
            json.dumps(asdict(self), ensure_ascii=False),
            encoding="utf-8",
        )
        temp.replace(IMPULSE_MODE_FILE)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ImpulseModeSettings":
        """Собрать настройку из произвольного dict (API-вход) с валидацией."""
        defaults = cls()
        mode = str(raw.get("mode", defaults.mode)).strip().lower()
        if mode not in MODES:
            mode = defaults.mode
        try:
            interval = int(raw.get("interval_sec", defaults.interval_sec))
        except (TypeError, ValueError):
            interval = defaults.interval_sec
        if interval not in INTERVALS:
            interval = defaults.interval_sec
        return cls(mode=mode, interval_sec=interval)

    def to_dict(self) -> dict[str, Any]:
        """Сериализовать для JSON-API."""
        return asdict(self)
