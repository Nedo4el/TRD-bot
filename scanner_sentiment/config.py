"""Конфигурация scanner_sentiment (читается из scanner_sentiment/.env)."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from core.config import load_bot_env

BOT_DIR = Path(__file__).resolve().parent

VALID_WINDOWS = ("1h", "4h", "24h", "7d")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_symbols() -> list[str]:
    raw = os.getenv("SYMBOL_LIST", "")
    return [s.strip().upper() for s in raw.split(",") if s.strip()]


class SentimentConfig(BaseModel):
    """Параметры SentimentScanner."""

    symbol_list: list[str] = Field(default_factory=_env_symbols)
    sentiment_extreme_high: float = Field(
        default_factory=lambda: _env_float("SENTIMENT_EXTREME_HIGH", 75.0),
    )
    sentiment_extreme_low: float = Field(
        default_factory=lambda: _env_float("SENTIMENT_EXTREME_LOW", 25.0),
    )
    momentum_window: str = Field(
        default_factory=lambda: os.getenv("MOMENTUM_WINDOW", "24h").strip().lower(),
    )
    divergence_min_pct: float = Field(
        default_factory=lambda: _env_float("DIVERGENCE_MIN_PCT", 0.5),
    )
    update_interval_sec: float = Field(
        default_factory=lambda: _env_float("UPDATE_INTERVAL_SEC", 600.0),
    )

    # --- Источники данных ---
    mock_data: bool = Field(default_factory=lambda: _env_bool("MOCK_DATA", False))
    fng_api_url: str = Field(
        default_factory=lambda: os.getenv(
            "FNG_API_URL",
            "https://api.alternative.me/fng/",
        ),
    )
    bybit_base_url: str = Field(
        default_factory=lambda: os.getenv(
            "BYBIT_BASE_URL",
            "https://api.bybit.com",
        ),
    )
    category: str = Field(default_factory=lambda: os.getenv("CATEGORY", "linear"))
    request_timeout_sec: float = Field(
        default_factory=lambda: _env_float("REQUEST_TIMEOUT_SEC", 15.0),
    )

    # --- Инфраструктура ---
    log_file: str = Field(
        default_factory=lambda: os.getenv("LOG_FILE", "logs/sentiment_scanner.jsonl"),
    )
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))

    @field_validator("symbol_list")
    @classmethod
    def _symbols_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError(
                "SYMBOL_LIST пуст — укажите тикеры в scanner_sentiment/.env, "
                "например SYMBOL_LIST=SOL,AVAX,LINK",
            )
        return v

    @field_validator("momentum_window")
    @classmethod
    def _window_known(cls, v: str) -> str:
        if v not in VALID_WINDOWS:
            raise ValueError(
                f"MOMENTUM_WINDOW={v!r}; допустимо: {', '.join(VALID_WINDOWS)}",
            )
        return v

    @field_validator("sentiment_extreme_high", "sentiment_extreme_low")
    @classmethod
    def _sentiment_range(cls, v: float) -> float:
        if not (0.0 <= v <= 100.0):
            raise ValueError("порог sentiment должен быть в [0, 100]")
        return v

    @field_validator("divergence_min_pct")
    @classmethod
    def _min_pct_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("DIVERGENCE_MIN_PCT не может быть < 0")
        return v

    @field_validator("update_interval_sec", "request_timeout_sec")
    @classmethod
    def _seconds_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("интервал/таймаут должен быть > 0")
        return v

    def validate_ranges(self) -> None:
        """Дополнительная сверка границ (после загрузки)."""
        if self.sentiment_extreme_low >= self.sentiment_extreme_high:
            raise ValueError(
                "SENTIMENT_EXTREME_LOW должен быть меньше SENTIMENT_EXTREME_HIGH",
            )


def load_config() -> SentimentConfig:
    """Загрузить .env сканера и собрать конфигурацию."""
    load_bot_env(BOT_DIR)
    cfg = SentimentConfig()
    cfg.validate_ranges()
    return cfg
