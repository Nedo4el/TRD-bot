"""Конфигурация scanner_algobigg (читается из scanner_algobigg/.env)."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from core.config import load_bot_env

BOT_DIR = Path(__file__).resolve().parent

VALID_DEPTHS = (1, 50, 200, 500)


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(float(raw))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_symbols() -> list[str]:
    raw = os.getenv("SYMBOL_LIST", "")
    return [s.strip().upper() for s in raw.split(",") if s.strip()]


class ActivityConfig(BaseModel):
    """Параметры ActivityScanner (минимальные пороги — повышать в .env)."""

    symbol_list: list[str] = Field(default_factory=_env_symbols)

    # --- WHALE: крупный игрок (минимальные пороги) ---
    whale_enabled: bool = Field(
        default_factory=lambda: _env_bool("WHALE_ENABLED", True)
    )
    whale_volume_mult: float = Field(
        default_factory=lambda: _env_float("WHALE_VOLUME_MULT", 3.0)
    )
    # доля (0.005 = 0.5%) изменение OI за 3 минуты
    whale_oi_change_pct: float = Field(
        default_factory=lambda: _env_float("WHALE_OI_CHANGE_PCT", 0.005)
    )
    whale_spot_volume_mult: float = Field(
        default_factory=lambda: _env_float("WHALE_SPOT_VOLUME_MULT", 1.5)
    )
    whale_wick_ratio: float = Field(
        default_factory=lambda: _env_float("WHALE_WICK_RATIO", 0.5)
    )
    # доля (0.0005 = 0.05%) премия Coinbase (опционально)
    whale_premium_pct: float = Field(
        default_factory=lambda: _env_float("WHALE_PREMIUM_PCT", 0.0005)
    )

    # --- BOT: алгоритмы / манипуляции (минимальные пороги) ---
    bot_enabled: bool = Field(default_factory=lambda: _env_bool("BOT_ENABLED", True))
    bot_tape_speed: float = Field(
        default_factory=lambda: _env_float("BOT_TAPE_SPEED", 500.0)
    )
    bot_qtr_min: float = Field(
        default_factory=lambda: _env_float("BOT_QTR_MIN", 10.0)
    )
    bot_cluster_size: int = Field(
        default_factory=lambda: _env_int("BOT_CLUSTER_SIZE", 5)
    )
    bot_cluster_window_sec: float = Field(
        default_factory=lambda: _env_float("BOT_CLUSTER_WINDOW_SEC", 5.0)
    )
    # доля (0.05 = 5%) от нотционала стакана
    bot_large_order_pct: float = Field(
        default_factory=lambda: _env_float("BOT_LARGE_ORDER_PCT", 0.05)
    )
    bot_cancel_window_sec: float = Field(
        default_factory=lambda: _env_float("BOT_CANCEL_WINDOW_SEC", 2.0)
    )
    # доля (0.002 = 0.2%) расстояние до цены
    bot_proximity_pct: float = Field(
        default_factory=lambda: _env_float("BOT_PROXIMITY_PCT", 0.002)
    )
    bot_churn_min: int = Field(default_factory=lambda: _env_int("BOT_CHURN_MIN", 50))
    bot_churn_window_sec: float = Field(
        default_factory=lambda: _env_float("BOT_CHURN_WINDOW_SEC", 10.0)
    )

    # --- Общие ---
    basis_threshold: float = Field(
        default_factory=lambda: _env_float("BASIS_THRESHOLD", 0.001)
    )
    update_interval_sec: float = Field(
        default_factory=lambda: _env_float("UPDATE_INTERVAL_SEC", 5.0)
    )
    dry_run: bool = Field(default_factory=lambda: _env_bool("DRY_RUN", True))
    log_file: str = Field(
        default_factory=lambda: os.getenv("LOG_FILE", "logs/activity_scanner.jsonl")
    )
    state_file: str = Field(
        default_factory=lambda: os.getenv("STATE_FILE", "data/activity_state.json")
    )

    # --- Инфраструктура ---
    category: str = Field(default_factory=lambda: os.getenv("CATEGORY", "linear"))
    testnet: bool = Field(default_factory=lambda: _env_bool("TESTNET", False))
    orderbook_depth: int = Field(
        default_factory=lambda: _env_int("ORDERBOOK_DEPTH", 50)
    )
    recv_window: int = Field(default_factory=lambda: _env_int("RECV_WINDOW", 10000))
    time_sync: bool = Field(default_factory=lambda: _env_bool("TIME_SYNC", True))
    kline_limit: int = Field(default_factory=lambda: _env_int("KLINE_LIMIT", 30))
    request_timeout_sec: float = Field(
        default_factory=lambda: _env_float("REQUEST_TIMEOUT_SEC", 5.0)
    )
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    log_filter_skips: bool = Field(
        default_factory=lambda: _env_bool("LOG_FILTER_SKIPS", True)
    )

    # --- Coinbase Premium (опционально) ---
    coinbase_enabled: bool = Field(
        default_factory=lambda: _env_bool("COINBASE_ENABLED", False)
    )
    coinbase_api_url: str = Field(
        default_factory=lambda: os.getenv(
            "COINBASE_API_URL",
            "https://api.exchange.coinbase.com/products/{symbol}/ticker",
        )
    )

    @field_validator("symbol_list")
    @classmethod
    def _normalize_symbols(cls, value: list[str]) -> list[str]:
        result: list[str] = []
        for item in value:
            symbol = str(item).strip().upper()
            if symbol and symbol not in result:
                result.append(symbol)
        return result

    @field_validator("category")
    @classmethod
    def _category_known(cls, value: str) -> str:
        if value not in ("linear", "spot"):
            raise ValueError("CATEGORY должен быть linear или spot")
        return value

    @field_validator("orderbook_depth")
    @classmethod
    def _depth_known(cls, value: int) -> int:
        if value not in VALID_DEPTHS:
            raise ValueError("ORDERBOOK_DEPTH должен быть 1, 50, 200 или 500")
        return value

    @field_validator(
        "whale_volume_mult",
        "whale_spot_volume_mult",
        "bot_tape_speed",
        "bot_cluster_window_sec",
        "bot_cancel_window_sec",
        "bot_churn_window_sec",
        "update_interval_sec",
        "request_timeout_sec",
    )
    @classmethod
    def _positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("значение должно быть > 0")
        return value

    @field_validator("bot_qtr_min")
    @classmethod
    def _non_negative(cls, value: float) -> float:
        if value < 0:
            raise ValueError("значение не может быть < 0")
        return value

    @field_validator(
        "whale_oi_change_pct",
        "whale_wick_ratio",
        "whale_premium_pct",
        "bot_large_order_pct",
        "bot_proximity_pct",
        "basis_threshold",
    )
    @classmethod
    def _fraction(cls, value: float) -> float:
        if not (0 < value <= 1):
            raise ValueError("доля должна быть в (0, 1]")
        return value

    @field_validator("bot_cluster_size", "bot_churn_min", "kline_limit")
    @classmethod
    def _positive_int(cls, value: int) -> int:
        if value < 1:
            raise ValueError("целое должно быть >= 1")
        return value


def load_config() -> ActivityConfig:
    """Загрузить .env сканера и собрать конфигурацию."""
    load_bot_env(BOT_DIR)
    return ActivityConfig()
