"""Конфигурация scanner_news (читается из scanner_news/.env)."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from core.config import load_bot_env

BOT_DIR = Path(__file__).resolve().parent

DEFAULT_RSS_FEEDS = [
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://www.theblock.co/rss.xml",
    "https://bitcoinmagazine.com/feed",
    "https://cryptoslate.com/feed/",
    "https://blockworks.co/feed/",
    "https://www.dlnews.com/arc/outboundfeeds/rss/",
    "https://u.today/rss",
    "https://www.newsbtc.com/feed/",
    "https://cryptopotato.com/feed/",
    "https://ambcrypto.com/feed/",
    "https://www.theguardian.com/technology/rss",
    "https://www.cnbc.com/id/100727362/device/rss/rss.html",
    "https://finance.yahoo.com/rss/cryptocurrency",
]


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


def _env_feeds() -> list[str]:
    raw = os.getenv("RSS_FEEDS")
    if raw is None or not raw.strip():
        return list(DEFAULT_RSS_FEEDS)
    return [item.strip() for item in raw.split(",") if item.strip()]


class NewsConfig(BaseModel):
    """Параметры NewsScanner."""

    # --- Символы ---
    symbol_list: list[str] = Field(default_factory=_env_symbols)

    # --- Источники (все бесплатные) ---
    opennews_enabled: bool = Field(
        default_factory=lambda: _env_bool("OPENNEWS_ENABLED", True),
    )
    opennews_category: str = Field(
        default_factory=lambda: os.getenv("OPENNEWS_CATEGORY", "crypto"),
    )
    opennews_subcategory: str = Field(
        default_factory=lambda: os.getenv("OPENNEWS_SUBCATEGORY", ""),
    )
    opennews_base_url: str = Field(
        default_factory=lambda: os.getenv("OPENNEWS_BASE_URL", "https://ai.6551.io"),
    )
    opennews_endpoint: str = Field(
        default_factory=lambda: os.getenv("OPENNEWS_ENDPOINT", "/open/free_hot"),
    )
    cryptopanic_enabled: bool = Field(
        default_factory=lambda: _env_bool("CRYPTOPANIC_ENABLED", True),
    )
    cryptopanic_base_url: str = Field(
        default_factory=lambda: os.getenv(
            "CRYPTOPANIC_BASE_URL",
            "https://cryptopanic.com/api/v1",
        ),
    )
    cryptopanic_filter: str = Field(
        default_factory=lambda: os.getenv("CRYPTOPANIC_FILTER", "rising"),
    )
    rss_enabled: bool = Field(default_factory=lambda: _env_bool("RSS_ENABLED", True))
    rss_feeds: list[str] = Field(default_factory=_env_feeds)

    # --- Фильтры ---
    importance_threshold: float = Field(
        default_factory=lambda: _env_float("IMPORTANCE_THRESHOLD", 70.0),
    )
    panic_threshold: float = Field(
        default_factory=lambda: _env_float("PANIC_THRESHOLD", 50.0),
    )
    dedup_window_sec: float = Field(
        default_factory=lambda: _env_float("DEDUP_WINDOW_SEC", 3600.0),
    )
    news_poll_sec: float = Field(
        default_factory=lambda: _env_float("NEWS_POLL_SEC", 60.0),
    )

    # --- Инфраструктура ---
    dry_run: bool = Field(default_factory=lambda: _env_bool("DRY_RUN", True))
    # POST /api/signal в робота (используется только при DRY_RUN=false)
    signal_url: str = Field(
        default_factory=lambda: os.getenv(
            "SIGNAL_URL",
            "http://127.0.0.1:8000/api/signal",
        ),
    )
    request_timeout_sec: float = Field(
        default_factory=lambda: _env_float("REQUEST_TIMEOUT_SEC", 15.0),
    )
    opennews_retry_sec: float = Field(
        default_factory=lambda: _env_float("OPENNEWS_RETRY_SEC", 30.0),
    )
    cryptopanic_backoff_sec: float = Field(
        default_factory=lambda: _env_float("CRYPTOPANIC_BACKOFF_SEC", 60.0),
    )
    log_file: str = Field(
        default_factory=lambda: os.getenv("LOG_FILE", "logs/news_scanner.jsonl"),
    )
    state_file: str = Field(
        default_factory=lambda: os.getenv("STATE_FILE", "data/news_state.json"),
    )
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))

    @field_validator("symbol_list")
    @classmethod
    def _symbols_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError(
                "SYMBOL_LIST пуст — укажите тикеры в scanner_news/.env, "
                "например SYMBOL_LIST=SOL,AVAX,LINK",
            )
        return v

    @field_validator("importance_threshold", "panic_threshold")
    @classmethod
    def _threshold_range(cls, v: float) -> float:
        if not (0.0 <= v <= 100.0):
            raise ValueError("порог важности должен быть в [0, 100]")
        return v

    @field_validator(
        "dedup_window_sec",
        "news_poll_sec",
        "request_timeout_sec",
        "opennews_retry_sec",
        "cryptopanic_backoff_sec",
    )
    @classmethod
    def _seconds_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("секунды должны быть > 0")
        return v


def load_config() -> NewsConfig:
    """Загрузить .env сканера и собрать конфигурацию."""
    load_bot_env(BOT_DIR)
    return NewsConfig()
