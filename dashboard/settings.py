"""Настройки «Все монеты»: JSON-хранилище + dataclass."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from dashboard.config import DATA_DIR

SETTINGS_FILE = DATA_DIR / "settings.json"

_VALID_SORT_MODES = (
    "atr_desc",
    "atr_asc",
    "change_desc",
    "change_asc",
    "turnover_desc",
    "vol_trend_desc",
    "vol_trend_asc",
)
_VALID_TREND_FILTERS = ("all", "up", "down")
_VALID_INTERVALS = (30, 60, 120, 300)
_MAX_PRICE_USD = 1_000_000.0


@dataclass(slots=True)
class AllCoinsSettings:
    """Настройки скринера «Все монеты» (панель в дашборде)."""

    enabled: bool = True
    interval_sec: int = 60
    timeframe: str = "5"
    atr_period: int = 14
    min_turnover_24h: float = 10_000_000
    max_turnover_24h: float = 0.0
    max_symbols: int = 100
    price_filter_enabled: bool = True
    max_price_usd: float = 10_000.0
    exclude_symbols: list[str] = field(
        default_factory=lambda: [
            "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT",
            "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "DOTUSDT", "LINKUSDT",
        ]
    )
    min_abs_change_24h: float = 0.0
    volume_trend: str = "all"
    sort_mode: str = "atr_desc"

    @classmethod
    def load(cls) -> AllCoinsSettings:
        """Прочитать JSON, при ошибке — дефолты."""
        try:
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        return cls.from_dict(raw)

    def save(self) -> None:
        """Атомарно записать JSON."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        temp = SETTINGS_FILE.with_suffix(".tmp")
        payload = json.dumps(asdict(self), ensure_ascii=False, indent=2)
        temp.write_text(payload, encoding="utf-8")
        temp.replace(SETTINGS_FILE)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AllCoinsSettings:
        """Собрать настройки из произвольного dict (API-вход)."""
        defaults = cls()
        enabled = bool(raw.get("enabled", defaults.enabled))
        interval = int(raw.get("interval_sec", defaults.interval_sec))
        if interval not in _VALID_INTERVALS:
            interval = defaults.interval_sec
        timeframe = str(raw.get("timeframe", defaults.timeframe))
        atr_period = int(raw.get("atr_period", defaults.atr_period))
        min_turnover = float(raw.get("min_turnover_24h", defaults.min_turnover_24h))
        max_turnover = max(
            0.0, float(raw.get("max_turnover_24h", defaults.max_turnover_24h))
        )
        max_symbols = int(raw.get("max_symbols", defaults.max_symbols))
        price_filter_enabled = bool(
            raw.get("price_filter_enabled", defaults.price_filter_enabled)
        )
        max_price = float(raw.get("max_price_usd", defaults.max_price_usd))
        max_price = max(0.0, min(_MAX_PRICE_USD, max_price))
        exclude = [
            str(s).upper() for s in raw.get("exclude_symbols", defaults.exclude_symbols)
        ]
        min_abs_change = float(
            raw.get("min_abs_change_24h", defaults.min_abs_change_24h)
        )
        volume_trend = str(raw.get("volume_trend", defaults.volume_trend))
        if volume_trend not in _VALID_TREND_FILTERS:
            volume_trend = defaults.volume_trend
        sort_mode = str(raw.get("sort_mode", defaults.sort_mode))
        if sort_mode not in _VALID_SORT_MODES:
            sort_mode = defaults.sort_mode
        return cls(
            enabled=enabled,
            interval_sec=interval,
            timeframe=timeframe,
            atr_period=atr_period,
            min_turnover_24h=min_turnover,
            max_turnover_24h=max_turnover,
            max_symbols=max(1, min(500, max_symbols)),
            price_filter_enabled=price_filter_enabled,
            max_price_usd=max_price,
            exclude_symbols=exclude,
            min_abs_change_24h=min_abs_change,
            volume_trend=volume_trend,
            sort_mode=sort_mode,
        )

    def to_dict(self) -> dict[str, Any]:
        """Сериализовать для JSON-API."""
        return asdict(self)


IMPULSE_SETTINGS_FILE = DATA_DIR / "impulse_settings.json"

_MIN_PCT_LIMIT = (0.1, 50.0)
_MAX_CONFIRM = 10


@dataclass(slots=True)
class ImpulseSettings:
    """Настройки скринера «Импульс» (порог срабатывания %)."""

    min_move_pct: float = 4.0
    confirmation_candles: int = 0
    timeframe: str = "1"
    window_sec: int = 60
    impulse_type: str = "price"
    fresh_candles: int = 3
    enabled: bool = True
    notify_popup: bool = True

    @classmethod
    def load(cls) -> ImpulseSettings:
        """Прочитать JSON, при ошибке — дефолты."""
        try:
            raw = json.loads(IMPULSE_SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cls()
        return cls.from_dict(raw)

    def save(self) -> None:
        """Атомарно записать JSON."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        temp = IMPULSE_SETTINGS_FILE.with_suffix(".tmp")
        payload = json.dumps(asdict(self), ensure_ascii=False, indent=2)
        temp.write_text(payload, encoding="utf-8")
        temp.replace(IMPULSE_SETTINGS_FILE)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ImpulseSettings:
        """Собрать настройки из произвольного dict (API-вход)."""
        defaults = cls()
        min_pct = float(raw.get("min_move_pct", defaults.min_move_pct))
        min_pct = max(_MIN_PCT_LIMIT[0], min(_MIN_PCT_LIMIT[1], min_pct))
        confirm = int(raw.get("confirmation_candles", defaults.confirmation_candles))
        confirm = max(0, min(_MAX_CONFIRM, confirm))
        timeframe = str(raw.get("timeframe", defaults.timeframe))
        if timeframe not in ("1", "3", "5", "15", "30", "60"):
            timeframe = defaults.timeframe
        window_sec = int(raw.get("window_sec", defaults.window_sec))
        if window_sec not in (5, 60):
            window_sec = defaults.window_sec
        impulse_type = str(raw.get("impulse_type", defaults.impulse_type))
        if impulse_type not in ("price", "candle"):
            impulse_type = defaults.impulse_type
        fresh_candles = int(raw.get("fresh_candles", defaults.fresh_candles))
        fresh_candles = max(1, min(3, fresh_candles))
        enabled = bool(raw.get("enabled", defaults.enabled))
        notify_popup = bool(raw.get("notify_popup", defaults.notify_popup))
        return cls(
            min_move_pct=round(min_pct, 2),
            confirmation_candles=confirm,
            timeframe=timeframe,
            window_sec=window_sec,
            impulse_type=impulse_type,
            fresh_candles=fresh_candles,
            enabled=enabled,
            notify_popup=notify_popup,
        )

    def to_dict(self) -> dict[str, Any]:
        """Сериализовать для JSON-API."""
        return asdict(self)
