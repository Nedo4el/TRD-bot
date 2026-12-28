"""Конфигурация GRID1: сеточный робот, Bybit v5 linear.

Значения читаются из ``robot_grid1/.env`` (или корневого .env).
DIRECTION_MODE — главный переключатель: long / short / neutral.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator, model_validator

from core.config import load_bot_env

BOT_DIR = Path(__file__).resolve().parent

# Режимы направления сетки
LONG = "long"
SHORT = "short"
NEUTRAL = "neutral"
DIRECTION_MODES = (LONG, SHORT, NEUTRAL)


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


class GridConfig(BaseModel):
    """Параметры GRID1 из окружения."""

    # --- Доступ и инструмент ---
    api_key: str = Field(default_factory=lambda: os.getenv("BYBIT_API_KEY", ""))
    api_secret: str = Field(default_factory=lambda: os.getenv("BYBIT_API_SECRET", ""))
    testnet: bool = Field(default_factory=lambda: _env_bool("TESTNET", True))
    dry_run: bool = Field(default_factory=lambda: _env_bool("DRY_RUN", True))
    category: str = Field(default_factory=lambda: os.getenv("CATEGORY", "linear"))
    # "" или "AUTO" — выбрать монету сканом волатильности на старте
    symbol: str = Field(default_factory=lambda: os.getenv("SYMBOL", ""))
    deposit_usd: float = Field(default_factory=lambda: _env_float("DEPOSIT_USD", 100.0))
    leverage: float = Field(default_factory=lambda: _env_float("LEVERAGE", 2.0))
    margin_mode: str = Field(
        default_factory=lambda: os.getenv("MARGIN_MODE", "isolated").lower(),
    )

    # --- Направление ---
    direction_mode: str = Field(
        default_factory=lambda: os.getenv("DIRECTION_MODE", NEUTRAL).lower(),
    )
    # Что делать с позициями при смене режима: закрыть или оставить
    close_on_switch: bool = Field(
        default_factory=lambda: _env_bool("CLOSE_ON_SWITCH", True),
    )

    # --- Сетка ---
    grid_levels: int = Field(default_factory=lambda: _env_int("GRID_LEVELS", 10))
    upper_price: float = Field(default_factory=lambda: _env_float("UPPER_PRICE", 0.0))
    lower_price: float = Field(default_factory=lambda: _env_float("LOWER_PRICE", 0.0))
    grid_step_pct: float = Field(
        default_factory=lambda: _env_float("GRID_STEP_PCT", 0.005),
    )
    total_investment_usd: float = Field(
        default_factory=lambda: _env_float("TOTAL_INVESTMENT_USD", 100.0),
    )
    # 0 — авто: total/levels (long/short) или total/2/levels (neutral)
    order_size_usd: float = Field(
        default_factory=lambda: _env_float("ORDER_SIZE_USD", 0.0),
    )

    # --- Исполнение ---
    take_profit_pct: float = Field(
        default_factory=lambda: _env_float("TAKE_PROFIT_PCT", 0.005),
    )
    # Комиссия на одну сторону: taker 0.055%, maker 0.02%
    fee_pct: float = Field(default_factory=lambda: _env_float("FEE_PCT", 0.00055))
    post_only: bool = Field(default_factory=lambda: _env_bool("POST_ONLY", True))

    # --- Защита ---
    stop_loss_pct: float = Field(
        default_factory=lambda: _env_float("STOP_LOSS_PCT", 0.15),
    )
    max_hold_hours: float = Field(
        default_factory=lambda: _env_float("MAX_HOLD_HOURS", 72.0),
    )
    regrid_after_hours: float = Field(
        default_factory=lambda: _env_float("REGRID_AFTER_HOURS", 24.0),
    )
    regrid_out_pct: float = Field(
        default_factory=lambda: _env_float("REGRID_OUT_PCT", 0.05),
    )

    # --- Скан волатильности (SYMBOL=AUTO) ---
    min_atr_pct: float = Field(
        default_factory=lambda: _env_float("MIN_ATR_PCT", 0.003),
    )
    max_atr_pct: float = Field(
        default_factory=lambda: _env_float("MAX_ATR_PCT", 0.03),
    )
    min_24h_volume_usd: float = Field(
        default_factory=lambda: _env_float("MIN_24H_VOLUME_USD", 5_000_000.0),
    )
    max_24h_volume_usd: float = Field(
        default_factory=lambda: _env_float("MAX_24H_VOLUME_USD", 0.0),
    )
    max_spread_pct: float = Field(
        default_factory=lambda: _env_float("MAX_SPREAD_PCT", 0.001),
    )
    scan_top: int = Field(default_factory=lambda: _env_int("SCAN_TOP", 30))
    scan_klines: int = Field(default_factory=lambda: _env_int("SCAN_KLINES", 30))
    scan_range_candles: int = Field(
        default_factory=lambda: _env_int("SCAN_RANGE_CANDLES", 10),
    )

    # --- Защита ---
    # Дневной лимит убытка в USD (20 = -$20 за сутки UTC, 0 = выключено)
    daily_loss_limit: float = Field(
        default_factory=lambda: _env_float("DAILY_LOSS_LIMIT", 20.0),
    )
    # Файл-переключатель ручной остановки (есть файл — закрыть всё и стоп)
    kill_switch_file: str = Field(
        default_factory=lambda: os.getenv("KILL_SWITCH", "data/grid1.kill"),
    )
    # Файл блокировки единственного экземпляра
    lock_file: str = Field(
        default_factory=lambda: os.getenv("LOCK_FILE", "data/robot_grid1.lock"),
    )

    # --- Инфраструктура ---
    poll_sec: float = Field(default_factory=lambda: _env_float("POLL_SEC", 5.0))
    requests_per_second: int = Field(
        default_factory=lambda: _env_int("REQUESTS_PER_SECOND", 10),
    )
    recv_window: int = Field(default_factory=lambda: _env_int("RECV_WINDOW", 10000))
    time_sync: bool = Field(default_factory=lambda: _env_bool("TIME_SYNC", True))
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    log_file: str = Field(
        default_factory=lambda: os.getenv("LOG_FILE", "logs/grid1.log"),
    )
    jsonl_file: str = Field(
        default_factory=lambda: os.getenv("JSONL_FILE", "logs/grid.jsonl"),
    )
    state_file: str = Field(
        default_factory=lambda: os.getenv("STATE_FILE", "data/grid1_state.json"),
    )
    control_file: str = Field(
        default_factory=lambda: os.getenv("CONTROL_FILE", "data/grid1_control.json"),
    )

    # --- Валидация ---
    @field_validator("direction_mode")
    @classmethod
    def _mode_valid(cls, value: str) -> str:
        if value not in DIRECTION_MODES:
            raise ValueError(
                f"DIRECTION_MODE должен быть одним из {DIRECTION_MODES}",
            )
        return value

    @field_validator("margin_mode")
    @classmethod
    def _margin_valid(cls, value: str) -> str:
        if value not in ("isolated", "cross"):
            raise ValueError("MARGIN_MODE: isolated или cross")
        return value

    @field_validator("grid_levels")
    @classmethod
    def _levels_range(cls, value: int) -> int:
        if not 2 <= value <= 100:
            raise ValueError("GRID_LEVELS должен быть в [2, 100]")
        return value

    @field_validator(
        "upper_price",
        "lower_price",
        "total_investment_usd",
        "order_size_usd",
        "fee_pct",
        "min_atr_pct",
        "max_atr_pct",
        "min_24h_volume_usd",
        "max_24h_volume_usd",
        "max_spread_pct",
    )
    @classmethod
    def _non_negative(cls, value: float) -> float:
        if value < 0:
            raise ValueError("значение не может быть < 0")
        return value

    @field_validator("grid_step_pct")
    @classmethod
    def _step_positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("GRID_STEP_PCT должен быть > 0")
        return value

    @field_validator("stop_loss_pct")
    @classmethod
    def _stop_range(cls, value: float) -> float:
        if not 0 <= value < 0.9:
            raise ValueError("STOP_LOSS_PCT должен быть в [0, 0.9)")
        return value

    @field_validator("poll_sec")
    @classmethod
    def _poll_positive(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("POLL_SEC должен быть > 0")
        return value

    @field_validator("daily_loss_limit")
    @classmethod
    def _daily_limit_non_negative(cls, value: float) -> float:
        if value < 0:
            raise ValueError("DAILY_LOSS_LIMIT не может быть < 0")
        return value

    @model_validator(mode="after")
    def _bounds_order(self) -> GridConfig:
        if (
            self.upper_price > 0
            and self.lower_price > 0
            and (self.upper_price <= self.lower_price)
        ):
            raise ValueError("UPPER_PRICE должен быть больше LOWER_PRICE")
        if self.min_atr_pct >= self.max_atr_pct:
            raise ValueError("MIN_ATR_PCT должен быть меньше MAX_ATR_PCT")
        return self

    def order_size(self, mode: str) -> float:
        """Размер одного ордера в USD (для neutral капитал делится пополам)."""
        if self.order_size_usd > 0:
            return self.order_size_usd
        if mode == NEUTRAL:
            return self.total_investment_usd / 2 / self.grid_levels
        return self.total_investment_usd / self.grid_levels

    def validate_for_live(self) -> None:
        """Проверить обязательные поля перед live-запуском."""
        if self.dry_run:
            return
        if not self.api_key or not self.api_secret:
            raise ValueError("DRY_RUN=false требует BYBIT_API_KEY и BYBIT_API_SECRET")


def load_config() -> GridConfig:
    """Загрузить .env робота и собрать конфигурацию."""
    load_bot_env(BOT_DIR)
    return GridConfig()
