"""Конфигурация robot_fast01 (Fast01): скальпер 1m, Bybit v5 linear.

Все значения читаются из ``robot_fast01/.env`` (или корневого .env).
Параметры сгруппированы как в ТЗ: инструмент, сигнал, фильтры, риск,
ограничения, инфраструктура.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from core.config import load_bot_env

BOT_DIR = Path(__file__).resolve().parent

DEFAULT_SYMBOLS = ["AVAXUSDT", "DOGEUSDT", "LINKUSDT", "POLUSDT"]

# Делистинг/переименование на Bybit: старый тикер → актуальный.
SYMBOL_ALIASES = {"MATICUSDT": "POLUSDT"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_symbols(name: str, default: list[str]) -> list[str]:
    """SYMBOL_LIST=SOLUSDT,AVAXUSDT -> ["SOLUSDT", "AVAXUSDT"]."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)
    return [item.strip().upper() for item in raw.split(",") if item.strip()]


def _env_overrides(name: str) -> dict[str, float]:
    """SYMBOL_MIN_VOLUME_USD=DOGEUSDT:50000,MATICUSDT:20000 -> dict."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return {}
    overrides: dict[str, float] = {}
    for item in raw.split(","):
        symbol, _, value = item.partition(":")
        if symbol.strip() and value.strip():
            overrides[symbol.strip().upper()] = float(value)
    return overrides


class Fast01Config(BaseModel):
    """Параметры Fast01 из окружения."""

    # --- Доступ и инструмент ---
    api_key: str = Field(default_factory=lambda: os.getenv("BYBIT_API_KEY", ""))
    api_secret: str = Field(default_factory=lambda: os.getenv("BYBIT_API_SECRET", ""))
    testnet: bool = Field(default_factory=lambda: _env_bool("TESTNET", True))
    dry_run: bool = Field(default_factory=lambda: _env_bool("DRY_RUN", True))
    category: str = Field(default_factory=lambda: os.getenv("CATEGORY", "linear"))
    symbol_list: list[str] = Field(
        default_factory=lambda: _env_symbols("SYMBOL_LIST", DEFAULT_SYMBOLS),
    )
    deposit_usd: float = Field(default_factory=lambda: _env_float("DEPOSIT_USD", 100.0))
    leverage: float = Field(default_factory=lambda: _env_float("LEVERAGE", 3.0))
    margin_mode: str = Field(
        default_factory=lambda: os.getenv("MARGIN_MODE", "isolated").lower(),
    )

    # --- Сигнал ---
    ema_fast: int = Field(default_factory=lambda: _env_int("EMA_FAST", 9))
    ema_slow: int = Field(default_factory=lambda: _env_int("EMA_SLOW", 21))
    rsi_period: int = Field(default_factory=lambda: _env_int("RSI_PERIOD", 14))
    atr_period: int = Field(default_factory=lambda: _env_int("ATR_PERIOD", 14))
    rsi_long_min: float = Field(default_factory=lambda: _env_float("RSI_LONG_MIN", 55))
    rsi_short_max: float = Field(
        default_factory=lambda: _env_float("RSI_SHORT_MAX", 45)
    )
    # false — RSI не участвует в сигнале (только EMA + направление свечи)
    rsi_filter: bool = Field(default_factory=lambda: _env_bool("RSI_FILTER", True))
    signal_tf: str = Field(default_factory=lambda: os.getenv("SIGNAL_TF", "1"))
    kline_limit: int = Field(default_factory=lambda: _env_int("KLINE_LIMIT", 100))

    # --- Фильтры монет ---
    min_atr_pct: float = Field(default_factory=lambda: _env_float("MIN_ATR_PCT", 0.002))
    max_atr_pct: float = Field(default_factory=lambda: _env_float("MAX_ATR_PCT", 0.015))
    max_spread_pct: float = Field(
        default_factory=lambda: _env_float("MAX_SPREAD_PCT", 0.001)
    )
    min_volume_usd: float = Field(
        default_factory=lambda: _env_float("MIN_VOLUME_USD", 10_000.0)
    )
    min_24h_volume_usd: float = Field(
        default_factory=lambda: _env_float("MIN_24H_VOLUME_USD", 5_000_000.0)
    )
    max_24h_volume_usd: float = Field(
        default_factory=lambda: _env_float("MAX_24H_VOLUME_USD", 0.0)
    )
    # Per-symbol override: на неликвидах 1m-оборот можно поднять
    min_volume_overrides: dict[str, float] = Field(
        default_factory=lambda: _env_overrides("SYMBOL_MIN_VOLUME_USD"),
    )
    # Выключатели фильтров: false — фильтр не проверяется совсем
    atr_filter: bool = Field(default_factory=lambda: _env_bool("ATR_FILTER", True))
    spread_filter: bool = Field(
        default_factory=lambda: _env_bool("SPREAD_FILTER", True)
    )
    volume_filter: bool = Field(
        default_factory=lambda: _env_bool("VOLUME_FILTER", True)
    )
    volume_24h_filter: bool = Field(
        default_factory=lambda: _env_bool("VOLUME_24H_FILTER", True)
    )

    # --- Риск ---
    risk_per_trade: float = Field(
        default_factory=lambda: _env_float("RISK_PER_TRADE", 0.01)
    )
    stop_pct: float = Field(default_factory=lambda: _env_float("STOP_PCT", 0.003))
    take_pct: float = Field(default_factory=lambda: _env_float("TAKE_PCT", 0.01))
    trail_pct: float = Field(default_factory=lambda: _env_float("TRAIL_PCT", 0.003))
    trail_activate_pct: float = Field(
        default_factory=lambda: _env_float("TRAIL_ACTIVATE_PCT", 0.005)
    )
    # Частичное закрытие на PARTIAL_TAKE_PCT, остаток — трейлингом
    partial_take: bool = Field(default_factory=lambda: _env_bool("PARTIAL_TAKE", True))
    partial_take_pct: float = Field(
        default_factory=lambda: _env_float("PARTIAL_TAKE_PCT", 0.005)
    )
    partial_close_frac: float = Field(
        default_factory=lambda: _env_float("PARTIAL_CLOSE_FRAC", 0.5)
    )
    # Издержки: taker-фи (0.055%) и проскальзывание market-ордера
    taker_fee_pct: float = Field(
        default_factory=lambda: _env_float("TAKER_FEE_PCT", 0.00055)
    )
    slippage_pct: float = Field(
        default_factory=lambda: _env_float("SLIPPAGE_PCT", 0.0002)
    )

    # --- Ограничения ---
    max_concurrent: int = Field(default_factory=lambda: _env_int("MAX_CONCURRENT", 1))
    cooldown_sec: float = Field(default_factory=lambda: _env_float("COOLDOWN_SEC", 30))
    max_trades_per_day: int = Field(
        default_factory=lambda: _env_int("MAX_TRADES_PER_DAY", 50)
    )
    # Дневной стоп-кран: доля от equity (0.10 = 10% депо)
    daily_loss_pct: float = Field(
        default_factory=lambda: _env_float("DAILY_LOSS_PCT", 0.10)
    )
    max_drawdown_pct: float = Field(
        default_factory=lambda: _env_float("MAX_DRAWDOWN_PCT", 0.05)
    )

    # --- Фандинг и данные ---
    funding_aware: bool = Field(
        default_factory=lambda: _env_bool("FUNDING_AWARE", True)
    )
    funding_window_sec: float = Field(
        default_factory=lambda: _env_float("FUNDING_WINDOW_SEC", 60.0)
    )
    ws_enabled: bool = Field(default_factory=lambda: _env_bool("WS_ENABLED", True))
    ws_stale_sec: float = Field(default_factory=lambda: _env_float("WS_STALE_SEC", 3.0))

    # --- Защита ---
    # Файл-переключатель ручной остановки (есть файл — торговля стоп)
    kill_switch_file: str = Field(
        default_factory=lambda: os.getenv("KILL_SWITCH", "data/fast01.kill")
    )
    # Файл блокировки единственного экземпляра
    lock_file: str = Field(
        default_factory=lambda: os.getenv("LOCK_FILE", "data/robot_fast01.lock")
    )

    # --- Инфраструктура ---
    poll_sec: float = Field(default_factory=lambda: _env_float("POLL_SEC", 5.0))
    recv_window: int = Field(default_factory=lambda: _env_int("RECV_WINDOW", 10000))
    time_sync: bool = Field(default_factory=lambda: _env_bool("TIME_SYNC", True))
    requests_per_second: float = Field(
        default_factory=lambda: _env_float("REQUESTS_PER_SECOND", 10.0)
    )
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    log_file: str = Field(
        default_factory=lambda: os.getenv("LOG_FILE", "logs/fast01.log")
    )
    jsonl_file: str = Field(
        default_factory=lambda: os.getenv("JSONL_FILE", "logs/scalper.jsonl")
    )
    state_file: str = Field(
        default_factory=lambda: os.getenv("STATE_FILE", "data/fast01_state.json")
    )

    # --- Валидация ---
    @field_validator("category")
    @classmethod
    def _category_linear(cls, v: str) -> str:
        if v != "linear":
            raise ValueError("CATEGORY должен быть linear (perpetual)")
        return v

    @field_validator("margin_mode")
    @classmethod
    def _margin_mode_known(cls, v: str) -> str:
        if v not in ("isolated", "cross"):
            raise ValueError("MARGIN_MODE должен быть isolated или cross")
        return v

    @field_validator("symbol_list")
    @classmethod
    def _symbols_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("SYMBOL_LIST пуст")
        return v

    @field_validator(
        "stop_pct",
        "take_pct",
        "trail_pct",
        "trail_activate_pct",
        "partial_take_pct",
        "partial_close_frac",
        "max_spread_pct",
        "max_drawdown_pct",
        "daily_loss_pct",
    )
    @classmethod
    def _fraction_range(cls, v: float) -> float:
        if not (0 < v < 1):
            raise ValueError("доля должна быть в (0, 1)")
        return v

    @field_validator("min_atr_pct", "max_atr_pct")
    @classmethod
    def _atr_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("ATR-порог не может быть < 0")
        return v

    @field_validator("poll_sec", "cooldown_sec", "funding_window_sec", "ws_stale_sec")
    @classmethod
    def _seconds_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("секунды должны быть > 0")
        return v

    @field_validator("risk_per_trade", "taker_fee_pct", "slippage_pct")
    @classmethod
    def _money_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("значение не может быть < 0")
        return v

    @field_validator("leverage")
    @classmethod
    def _leverage_range(cls, v: float) -> float:
        if not (1 <= v <= 100):
            raise ValueError("LEVERAGE должен быть в [1, 100]")
        return v

    @field_validator("ema_fast", "ema_slow", "rsi_period", "atr_period", "kline_limit")
    @classmethod
    def _periods_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("период должен быть > 0")
        return v

    @field_validator("max_concurrent")
    @classmethod
    def _max_concurrent_one(cls, v: int) -> int:
        if v != 1:
            raise ValueError("MAX_CONCURRENT=1 — архитектура Fast01 на одну позицию")
        return v

    def min_volume_usd_for(self, symbol: str) -> float:
        """Порог 1m-оборота для символа (с учётом per-symbol override)."""
        return self.min_volume_overrides.get(symbol.upper(), self.min_volume_usd)

    def validate_for_live(self) -> None:
        """Проверить обязательные поля перед live-запуском."""
        if self.dry_run:
            return
        if not self.api_key or not self.api_secret:
            raise ValueError("DRY_RUN=false требует BYBIT_API_KEY и BYBIT_API_SECRET")
        if self.min_atr_pct >= self.max_atr_pct:
            raise ValueError("MIN_ATR_PCT должен быть меньше MAX_ATR_PCT")


def load_config() -> Fast01Config:
    """Загрузить .env бота и собрать конфигурацию."""
    load_bot_env(BOT_DIR)
    return Fast01Config()
