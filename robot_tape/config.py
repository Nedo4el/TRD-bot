"""Конфигурация robot_tape (TapeScalper), читается из robot_tape/.env."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from core.config import load_bot_env

BOT_DIR = Path(__file__).resolve().parent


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


class TapeConfig(BaseModel):
    """Параметры TapeScalper."""

    # --- Доступ ---
    api_key: str = Field(default_factory=lambda: os.getenv("BYBIT_API_KEY", ""))
    api_secret: str = Field(
        default_factory=lambda: os.getenv("BYBIT_API_SECRET", ""),
    )

    # --- Инструмент ---
    symbol_list: list[str] = Field(default_factory=_env_symbols)
    category: str = Field(default_factory=lambda: os.getenv("CATEGORY", "linear"))
    deposit_usd: float = Field(default_factory=lambda: _env_float("DEPOSIT_USD", 100))
    leverage: float = Field(default_factory=lambda: _env_float("LEVERAGE", 3.0))
    margin_mode: str = Field(
        default_factory=lambda: os.getenv("MARGIN_MODE", "isolated").lower(),
    )

    # --- Скорость ленты ---
    tape_window_sec: float = Field(
        default_factory=lambda: _env_float("TAPE_WINDOW_SEC", 1.0),
    )
    tape_avg_window_sec: float = Field(
        default_factory=lambda: _env_float("TAPE_AVG_WINDOW_SEC", 60.0),
    )
    spike_threshold: float = Field(
        default_factory=lambda: _env_float("SPIKE_THRESHOLD", 500.0),
    )
    spike_multiplier: float = Field(
        default_factory=lambda: _env_float("SPIKE_MULTIPLIER", 3.0),
    )
    quiet_threshold: float = Field(
        default_factory=lambda: _env_float("QUIET_THRESHOLD", 200.0),
    )
    dead_threshold: float = Field(
        default_factory=lambda: _env_float("DEAD_THRESHOLD", 50.0),
    )

    # --- Подтверждение направления ---
    # за сколько секунд считать движение цены и дельту
    confirm_window_sec: float = Field(
        default_factory=lambda: _env_float("CONFIRM_WINDOW_SEC", 2.0),
    )
    min_price_move_pct: float = Field(
        default_factory=lambda: _env_float("MIN_PRICE_MOVE_PCT", 0.001),
    )
    delta_confirm: bool = Field(
        default_factory=lambda: _env_bool("DELTA_CONFIRM", True),
    )

    # --- Фильтры ---
    atr_period: int = Field(default_factory=lambda: _env_int("ATR_PERIOD", 14))
    atr_tf: str = Field(default_factory=lambda: os.getenv("ATR_TF", "1"))
    kline_limit: int = Field(default_factory=lambda: _env_int("KLINE_LIMIT", 50))
    min_atr_pct: float = Field(default_factory=lambda: _env_float("MIN_ATR_PCT", 0.002))
    max_atr_pct: float = Field(default_factory=lambda: _env_float("MAX_ATR_PCT", 0.015))
    max_spread_pct: float = Field(
        default_factory=lambda: _env_float("MAX_SPREAD_PCT", 0.001),
    )
    min_24h_volume_usd: float = Field(
        default_factory=lambda: _env_float("MIN_24H_VOLUME_USD", 5_000_000.0),
    )
    max_24h_volume_usd: float = Field(
        default_factory=lambda: _env_float("MAX_24H_VOLUME_USD", 0.0),
    )

    # --- Зоны вероятного ускорения ленты ---
    # POC-уровень (объёмный профиль) и круглые числа; можно включать отдельно
    poc_zone_enabled: bool = Field(
        default_factory=lambda: _env_bool("POC_ZONE_ENABLED", True),
    )
    round_zone_enabled: bool = Field(
        default_factory=lambda: _env_bool("ROUND_ZONE_ENABLED", True),
    )
    # Вход только в зоне с приоритетом >= MIN_ZONE_PRIORITY
    zone_filter_enabled: bool = Field(
        default_factory=lambda: _env_bool("ZONE_FILTER_ENABLED", False),
    )
    # 1 — круглое, 2 — POC, 3 — POC + круглое
    min_zone_priority: int = Field(
        default_factory=lambda: _env_int("MIN_ZONE_PRIORITY", 1),
    )
    poc_tf: str = Field(default_factory=lambda: os.getenv("POC_TF", "5"))
    poc_lookback_bars: int = Field(
        default_factory=lambda: _env_int("POC_LOOKBACK_BARS", 300),
    )
    poc_bins: int = Field(default_factory=lambda: _env_int("POC_BINS", 100))
    poc_zone_pct: float = Field(
        default_factory=lambda: _env_float("POC_ZONE_PCT", 0.005),
    )
    round_zone_pct: float = Field(
        default_factory=lambda: _env_float("ROUND_ZONE_PCT", 0.005),
    )

    # --- Риск ---
    risk_per_trade: float = Field(
        default_factory=lambda: _env_float("RISK_PER_TRADE", 0.01),
    )
    stop_pct: float = Field(default_factory=lambda: _env_float("STOP_PCT", 0.003))
    take_pct: float = Field(default_factory=lambda: _env_float("TAKE_PCT", 0.01))
    trail_pct: float = Field(default_factory=lambda: _env_float("TRAIL_PCT", 0.003))
    trail_activate_pct: float = Field(
        default_factory=lambda: _env_float("TRAIL_ACTIVATE_PCT", 0.005),
    )
    taker_fee_pct: float = Field(
        default_factory=lambda: _env_float("TAKER_FEE_PCT", 0.00055),
    )
    slippage_pct: float = Field(
        default_factory=lambda: _env_float("SLIPPAGE_PCT", 0.0002),
    )

    # --- Ограничения ---
    max_concurrent: int = Field(default_factory=lambda: _env_int("MAX_CONCURRENT", 1))
    cooldown_sec: float = Field(
        default_factory=lambda: _env_float("COOLDOWN_SEC", 30.0)
    )
    max_trades_per_day: int = Field(
        default_factory=lambda: _env_int("MAX_TRADES_PER_DAY", 50),
    )
    # Дневной лимит убытка в USD (3 = -$3 за день)
    daily_loss_limit: float = Field(
        default_factory=lambda: _env_float("DAILY_LOSS_LIMIT", 3.0),
    )
    max_drawdown_pct: float = Field(
        default_factory=lambda: _env_float("MAX_DRAWDOWN_PCT", 0.05),
    )

    # --- Защита ---
    # Файл-переключатель ручной остановки (есть файл — торговля стоп)
    kill_switch_file: str = Field(
        default_factory=lambda: os.getenv("KILL_SWITCH", "data/tape.kill")
    )
    # Файл блокировки единственного экземпляра
    lock_file: str = Field(
        default_factory=lambda: os.getenv("LOCK_FILE", "data/robot_tape.lock")
    )

    # --- Инфраструктура ---
    dry_run: bool = Field(default_factory=lambda: _env_bool("DRY_RUN", True))
    testnet: bool = Field(default_factory=lambda: _env_bool("TESTNET", True))
    log_file: str = Field(
        default_factory=lambda: os.getenv("LOG_FILE", "logs/tape_scalper.jsonl"),
    )
    text_log_file: str = Field(
        default_factory=lambda: os.getenv("TEXT_LOG_FILE", "logs/tape_scalper.log"),
    )
    state_file: str = Field(
        default_factory=lambda: os.getenv(
            "STATE_FILE",
            "data/tape_scalper_state.json",
        ),
    )
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))
    recv_window: int = Field(default_factory=lambda: _env_int("RECV_WINDOW", 10000))
    time_sync: bool = Field(default_factory=lambda: _env_bool("TIME_SYNC", True))
    poll_sec: float = Field(default_factory=lambda: _env_float("POLL_SEC", 1.0))
    market_refresh_sec: float = Field(
        default_factory=lambda: _env_float("MARKET_REFRESH_SEC", 2.0),
    )

    # --- Валидация ---
    @field_validator("symbol_list")
    @classmethod
    def _symbols_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError(
                "SYMBOL_LIST пуст — укажите пары в robot_tape/.env, "
                "например SYMBOL_LIST=SOLUSDT,AVAXUSDT",
            )
        return [s.strip().upper() for s in v if s.strip()]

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

    @field_validator(
        "stop_pct",
        "take_pct",
        "trail_pct",
        "trail_activate_pct",
        "max_spread_pct",
        "max_drawdown_pct",
        "poc_zone_pct",
        "round_zone_pct",
    )
    @classmethod
    def _fraction_range(cls, v: float) -> float:
        if not (0 < v < 1):
            raise ValueError("доля должна быть в (0, 1)")
        return v

    @field_validator("min_price_move_pct", "min_atr_pct", "max_atr_pct")
    @classmethod
    def _non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("значение не может быть < 0")
        return v

    @field_validator(
        "tape_window_sec",
        "tape_avg_window_sec",
        "confirm_window_sec",
        "cooldown_sec",
        "poll_sec",
        "market_refresh_sec",
    )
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

    @field_validator("max_concurrent")
    @classmethod
    def _max_concurrent_one(cls, v: int) -> int:
        if v != 1:
            raise ValueError(
                "MAX_CONCURRENT=1 — архитектура TapeScalper на одну позицию"
            )
        return v

    @field_validator(
        "max_trades_per_day",
        "atr_period",
        "kline_limit",
        "poc_lookback_bars",
        "poc_bins",
    )
    @classmethod
    def _positive_int(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("значение должно быть > 0")
        return v

    @field_validator("min_zone_priority")
    @classmethod
    def _priority_range(cls, v: int) -> int:
        if not (0 <= v <= 3):
            raise ValueError("MIN_ZONE_PRIORITY должен быть в [0, 3]")
        return v

    @field_validator(
        "spike_threshold",
        "spike_multiplier",
        "quiet_threshold",
        "dead_threshold",
    )
    @classmethod
    def _speed_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("порог скорости должен быть > 0")
        return v

    @field_validator("daily_loss_limit")
    @classmethod
    def _loss_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("DAILY_LOSS_LIMIT не может быть < 0")
        return v

    def validate_for_live(self) -> None:
        """Проверить обязательные поля перед live-запуском."""
        if self.min_atr_pct >= self.max_atr_pct:
            raise ValueError("MIN_ATR_PCT должен быть меньше MAX_ATR_PCT")
        if self.tape_window_sec > self.tape_avg_window_sec:
            raise ValueError("TAPE_WINDOW_SEC должен быть <= TAPE_AVG_WINDOW_SEC")
        if self.zone_filter_enabled and not (
            self.poc_zone_enabled or self.round_zone_enabled
        ):
            raise ValueError(
                "ZONE_FILTER_ENABLED=true требует POC_ZONE_ENABLED или "
                "ROUND_ZONE_ENABLED"
            )
        if self.dry_run:
            return
        if not self.api_key or not self.api_secret:
            raise ValueError("DRY_RUN=false требует BYBIT_API_KEY и BYBIT_API_SECRET")


def load_config() -> TapeConfig:
    """Загрузить .env бота и собрать конфигурацию."""
    load_bot_env(BOT_DIR)
    cfg = TapeConfig()
    cfg.validate_for_live()
    return cfg
