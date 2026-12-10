"""Единый автоскан скринеров дашборда: вкл/выкл и интервал для каждой вкладки.

Режим хранится в JSON и читается планировщиком на каждом тике, поэтому
переключается без перезапуска сервера. POC и «Импульс» дополнительно пишут
свои исторические файлы (``scan_mode.json``, ``impulse_mode.json``), чтобы
прежние фоновые петли оставались синхронными с новым UI.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

from core.logger import get_logger
from dashboard.config import ALL_SCREENERS, DATA_DIR
from dashboard.impulse_mode import ImpulseModeSettings
from dashboard.scan_mode import ScanModeSettings

logger = get_logger(__name__)

AUTO_SCAN_FILE = DATA_DIR / "auto_scan.json"

MODE_MANUAL = "manual"
MODE_AUTO = "auto"
MODES: tuple[str, ...] = (MODE_MANUAL, MODE_AUTO)

# Те же интервалы, что и у прежних автосканов: 1, 10, 30 мин, 1 час.
INTERVALS: tuple[int, ...] = (60, 600, 1800, 3600)
DEFAULT_INTERVAL_SEC = 600

# Эти два скринера обслуживают собственные фоновые петли планировщика.
LEGACY_AUTO_SCREENERS: frozenset[str] = frozenset({"yrovni", "impulse"})


@dataclass(slots=True)
class AutoScanSettings:
    """Режим автоскана одного скринера и интервал в секундах."""

    mode: str = MODE_MANUAL
    interval_sec: int = DEFAULT_INTERVAL_SEC

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AutoScanSettings:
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


class AutoScanConfig:
    """Настройки автоскана всех скринеров."""

    def __init__(self, items: dict[str, AutoScanSettings] | None = None) -> None:
        self._items = dict(items or {})

    @classmethod
    def defaults(cls) -> AutoScanConfig:
        """Настройки по умолчанию; POC и «Импульс» берут прежние файлы."""
        items = {name: AutoScanSettings() for name in ALL_SCREENERS}
        scan = ScanModeSettings.load()
        items["yrovni"] = AutoScanSettings(scan.mode, scan.interval_sec)
        impulse = ImpulseModeSettings.load()
        items["impulse"] = AutoScanSettings(impulse.mode, impulse.interval_sec)
        return cls(items)

    @classmethod
    def load(cls) -> AutoScanConfig:
        """Прочитать настройки с диска; ошибка чтения — ручной режим."""
        config = cls.defaults()
        try:
            raw = json.loads(AUTO_SCAN_FILE.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return config
        if not isinstance(raw, dict):
            return config
        for name, item in raw.items():
            if name not in ALL_SCREENERS or not isinstance(item, dict):
                continue
            config._items[name] = AutoScanSettings.from_dict(item)
        return config

    def save(self) -> None:
        """Атомарно записать настройки."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        temp = AUTO_SCAN_FILE.with_suffix(".tmp")
        payload = {name: item.to_dict() for name, item in self._items.items()}
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temp.replace(AUTO_SCAN_FILE)

    def get(self, name: str) -> AutoScanSettings:
        """Настройки скринера; неизвестное имя — ручной режим."""
        return self._items.get(name, AutoScanSettings())

    def set(self, name: str, settings: AutoScanSettings) -> None:
        """Обновить настройки одного скринера."""
        self._items[name] = settings

    def items(self) -> dict[str, AutoScanSettings]:
        """Копия всех настроек (для планировщика и API)."""
        return dict(self._items)

    def to_dict(self) -> dict[str, dict[str, Any]]:
        """Сериализовать все настройки для JSON-API."""
        return {name: item.to_dict() for name, item in self._items.items()}
