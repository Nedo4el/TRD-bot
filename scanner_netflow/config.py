"""Конфигурация scanner_netflow (читается из scanner_netflow/.env).

Все параметры — из переменных окружения; значения по умолчанию совпадают
с ТЗ. SYMBOL_LIST по умолчанию пуст — заполняется пользователем в .env.
"""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from core.config import load_bot_env

BOT_DIR = Path(__file__).resolve().parent

VALID_WINDOWS = ("1h", "4h", "24h")
VALID_SOURCES = ("auto", "mock", "cryptoquant", "etherscan")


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


def _env_list(name: str, default: list[str]) -> list[str]:
    """CSV из окружения → список строк (пустое значение = default)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def _env_symbols() -> list[str]:
    """SYMBOL_LIST=SOL,AVAX → ["SOL", "AVAX"] (в верхнем регистре)."""
    return [s.upper() for s in _env_list("SYMBOL_LIST", [])]


class NetflowConfig(BaseModel):
    """Параметры NetflowScanner."""

    # --- Инструменты ---
    symbol_list: list[str] = Field(default_factory=_env_symbols)
    netflow_windows: list[str] = Field(
        default_factory=lambda: _env_list("NETFLOW_WINDOWS", ["1h", "4h", "24h"]),
    )

    # --- Пороги сигнала ---
    z_score_threshold: float = Field(
        default_factory=lambda: _env_float("Z_SCORE_THRESHOLD", 2.0),
    )
    min_netflow_usd: float = Field(
        default_factory=lambda: _env_float("MIN_NETFLOW_USD", 5_000_000.0),
    )
    history_days: int = Field(default_factory=lambda: _env_int("HISTORY_DAYS", 30))

    # --- Инфраструктура ---
    update_interval_sec: float = Field(
        default_factory=lambda: _env_float("UPDATE_INTERVAL_SEC", 300.0),
    )
    data_source: str = Field(
        default_factory=lambda: os.getenv("NETFLOW_SOURCE", "auto").strip().lower(),
    )
    cryptoquant_api_key: str = Field(
        default_factory=lambda: os.getenv("CRYPTOQUANT_API_KEY", ""),
    )
    cryptoquant_base_url: str = Field(
        default_factory=lambda: os.getenv(
            "CRYPTOQUANT_BASE_URL",
            "https://api.cryptoquant.com/v1",
        ),
    )
    etherscan_api_key: str = Field(
        default_factory=lambda: os.getenv("ETHERSCAN_API_KEY", ""),
    )
    etherscan_base_url: str = Field(
        default_factory=lambda: os.getenv(
            "ETHERSCAN_BASE_URL",
            "https://api.etherscan.io/api",
        ),
    )
    # "SOL:0x...contract,AVAX:0x...contract" — ERC-20 токены для Etherscan
    token_contracts: str = Field(
        default_factory=lambda: os.getenv("TOKEN_CONTRACTS", ""),
    )
    # "0xabc,0xdef" — адреса биржевых кошельков для Etherscan-фолбэка
    exchange_addresses: list[str] = Field(
        default_factory=lambda: _env_list("EXCHANGE_ADDRESSES", []),
    )
    # "SOL:150,AVAX:35" — цены токенов в USD для Etherscan-фолбэка
    token_prices: str = Field(
        default_factory=lambda: os.getenv("TOKEN_PRICES", ""),
    )
    request_timeout_sec: float = Field(
        default_factory=lambda: _env_float("REQUEST_TIMEOUT_SEC", 15.0),
    )
    log_file: str = Field(
        default_factory=lambda: os.getenv("LOG_FILE", "logs/netflow_scanner.jsonl"),
    )
    state_file: str = Field(
        default_factory=lambda: os.getenv("STATE_FILE", "data/netflow_state.json"),
    )
    log_level: str = Field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))

    # --- Валидация ---
    @field_validator("symbol_list")
    @classmethod
    def _symbols_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError(
                "SYMBOL_LIST пуст — укажите тикеры в scanner_netflow/.env, "
                "например SYMBOL_LIST=SOL,AVAX,LINK",
            )
        return [s.strip().upper() for s in v if s.strip()]

    @field_validator("netflow_windows")
    @classmethod
    def _windows_known(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("NETFLOW_WINDOWS пуст")
        bad = [item for item in v if item not in VALID_WINDOWS]
        if bad:
            raise ValueError(
                f"неизвестное окно {bad}; допустимо: {', '.join(VALID_WINDOWS)}",
            )
        return v

    @field_validator("data_source")
    @classmethod
    def _source_known(cls, v: str) -> str:
        if v not in VALID_SOURCES:
            raise ValueError(
                f"NETFLOW_SOURCE={v!r}; допустимо: {', '.join(VALID_SOURCES)}",
            )
        return v

    @field_validator("z_score_threshold", "min_netflow_usd")
    @classmethod
    def _non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("значение не может быть < 0")
        return v

    @field_validator("update_interval_sec", "request_timeout_sec")
    @classmethod
    def _seconds_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("интервал/таймаут должен быть > 0")
        return v

    @field_validator("history_days")
    @classmethod
    def _history_positive(cls, v: int) -> int:
        if v < 2:
            raise ValueError("HISTORY_DAYS должен быть >= 2 (для Z-score)")
        return v

    def token_contracts_map(self) -> dict[str, str]:
        """TOKEN_CONTRACTS → {"SOL": "0x..."}."""
        result: dict[str, str] = {}
        for item in self.token_contracts.split(","):
            symbol, _, contract = item.partition(":")
            if symbol.strip() and contract.strip():
                result[symbol.strip().upper()] = contract.strip()
        return result


def load_config() -> NetflowConfig:
    """Загрузить .env сканера и собрать конфигурацию."""
    load_bot_env(BOT_DIR)
    return NetflowConfig()
