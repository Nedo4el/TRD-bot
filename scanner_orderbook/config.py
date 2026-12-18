"""Конфигурация scanner_orderbook (читается из scanner_orderbook/.env)."""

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
    return int(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_symbols() -> list[str]:
    raw = os.getenv("SYMBOL_LIST", "")
    return [s.strip().upper() for s in raw.split(",") if s.strip()]


class OrderbookConfig(BaseModel):
    """Параметры OrderbookScanner."""

    symbol_list: list[str] = Field(default_factory=_env_symbols)

    # --- Детекция спуфинга ---
    # ордер > LARGE_ORDER_PCT (доля) от общего нотционала стакана
    large_order_pct: float = Field(
        default_factory=lambda: _env_float("LARGE_ORDER_PCT", 0.05),
    )
    # цена в PROXIMITY_PCT (доля) от ордера
    proximity_pct: float = Field(
        default_factory=lambda: _env_float("PROXIMITY_PCT", 0.002),
    )
    # отмена не позже CANCEL_WINDOW_SEC после подхода цены
    cancel_window_sec: float = Field(
        default_factory=lambda: _env_float("CANCEL_WINDOW_SEC", 2.0),
    )
    # ордер должен простоять минимум MIN_LIFETIME_SEC
    min_lifetime_sec: float = Field(
        default_factory=lambda: _env_float("MIN_LIFETIME_SEC", 5.0),
    )
    # период контрольной проверки стаканов (сек)
    update_interval_sec: float = Field(
        default_factory=lambda: _env_float("UPDATE_INTERVAL_SEC", 1.0),
    )

    # --- Bybit WS ---
    category: str = Field(default_factory=lambda: os.getenv("CATEGORY", "linear"))
    testnet: bool = Field(default_factory=lambda: _env_bool("TESTNET", False))
    depth: int = Field(default_factory=lambda: _env_int("ORDERBOOK_DEPTH", 50))

    # --- Инфраструктура ---
    log_file: str = Field(
        default_factory=lambda: os.getenv("LOG_FILE", "logs/orderbook_scanner.jsonl"),
    )
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))

    @field_validator("symbol_list")
    @classmethod
    def _symbols_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError(
                "SYMBOL_LIST пуст — укажите пары в scanner_orderbook/.env, "
                "например SYMBOL_LIST=SOLUSDT,AVAXUSDT",
            )
        return [s.strip().upper() for s in v if s.strip()]

    @field_validator("large_order_pct", "proximity_pct")
    @classmethod
    def _fraction(cls, v: float) -> float:
        if not (0 < v <= 1):
            raise ValueError("доля должна быть в (0, 1]")
        return v

    @field_validator(
        "cancel_window_sec",
        "update_interval_sec",
    )
    @classmethod
    def _seconds_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("секунды должны быть > 0")
        return v

    @field_validator("min_lifetime_sec")
    @classmethod
    def _lifetime_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("MIN_LIFETIME_SEC не может быть < 0")
        return v

    @field_validator("depth")
    @classmethod
    def _depth_known(cls, v: int) -> int:
        if v not in VALID_DEPTHS:
            raise ValueError("ORDERBOOK_DEPTH должен быть 1, 50, 200 или 500")
        return v


def load_config() -> OrderbookConfig:
    """Загрузить .env сканера и собрать конфигурацию."""
    load_bot_env(BOT_DIR)
    return OrderbookConfig()
