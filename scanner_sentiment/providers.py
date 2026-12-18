"""Источники данных SentimentScanner: Fear & Greed и Bybit v5 klines.

Провайдеры можно подменить в тестах (mock-классы или свои реализации).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, Protocol

import requests

# Длительность свечи и количество свечей под окно момента (Bybit interval)
BYBIT_INTERVALS = {
    "1h": ("1", 61),
    "4h": ("5", 49),
    "24h": ("60", 25),
    "7d": ("240", 43),
}

QUOTE_SUFFIXES = ("USDT", "USDC", "USD")


class SentimentProvider(Protocol):
    """Источник sentiment (0..100) по символу."""

    def fetch_sentiment(self, symbol: str) -> float:
        ...


class MomentumProvider(Protocol):
    """Источник изменения цены в % за окно."""

    def fetch_momentum(self, symbol: str, window: str) -> float:
        ...


def _http_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> Any:
    """GET JSON с проверкой статуса (одна точка для тестов/моков)."""
    response = requests.get(url, params=params, timeout=timeout)
    response.raise_for_status()
    return response.json()


def bybit_symbol(symbol: str) -> str:
    """SOL → SOLUSDT; SOLUSDT остаётся как есть."""
    upper = symbol.strip().upper()
    if upper.endswith(("USDT", "USDC")):
        return upper
    return f"{upper}USDT"


class MockSentimentProvider:
    """Mock sentiment: значение по умолчанию или per-symbol."""

    def __init__(
        self,
        value: float = 78.0,
        values: dict[str, float] | None = None,
    ) -> None:
        self._default = float(value)
        self._values = {k.upper(): float(v) for k, v in (values or {}).items()}

    def fetch_sentiment(self, symbol: str) -> float:
        return self._values.get(symbol.upper(), self._default)


class MockMomentumProvider:
    """Mock momentum (в %): значение по умолчанию или per-symbol."""

    def __init__(
        self,
        value: float = -1.2,
        values: dict[str, float] | None = None,
    ) -> None:
        self._default = float(value)
        self._values = {k.upper(): float(v) for k, v in (values or {}).items()}

    def fetch_momentum(self, symbol: str, window: str) -> float:
        return self._values.get(symbol.upper(), self._default)


class FearGreedProvider:
    """Fear & Greed Index (alternative.me, бесплатно, без ключа).

    Индекс общий для рынка; ``symbol`` оставлен в интерфейсе, чтобы позже
    можно было подмешать собственный индекс по соцсетям конкретной монеты.
    """

    def __init__(
        self,
        api_url: str = "https://api.alternative.me/fng/",
        *,
        timeout: float = 15.0,
        get_json: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
        cache_ttl_sec: float = 60.0,
    ) -> None:
        self._api_url = api_url
        self._timeout = timeout
        self._get_json = get_json or _http_get_json
        self._clock = clock
        self._cache_ttl = cache_ttl_sec
        self._cache: tuple[float, float] | None = None

    def fetch_sentiment(self, symbol: str) -> float:
        now = self._clock()
        if self._cache is not None and now - self._cache[0] < self._cache_ttl:
            return self._cache[1]
        payload = self._get_json(
            self._api_url,
            params={"limit": 1, "format": "json"},
            timeout=self._timeout,
        )
        if not isinstance(payload, dict):
            raise TypeError("Fear & Greed: неожиданный ответ")
        data = payload.get("data")
        if not isinstance(data, list) or not data:
            raise ValueError("Fear & Greed: пустой data")
        value = float(data[0]["value"])
        self._cache = (now, value)
        return value


class BybitMomentumProvider:
    """Изменение цены в % через Bybit v5 kline (публичный REST)."""

    def __init__(
        self,
        base_url: str = "https://api.bybit.com",
        *,
        category: str = "linear",
        timeout: float = 15.0,
        get_json: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
        cache_ttl_sec: float = 30.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._category = category
        self._timeout = timeout
        self._get_json = get_json or _http_get_json
        self._clock = clock
        self._cache_ttl = cache_ttl_sec
        self._cache: dict[tuple[str, str], tuple[float, float]] = {}

    def fetch_momentum(self, symbol: str, window: str) -> float:
        key = (symbol.upper(), window)
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None and now - cached[0] < self._cache_ttl:
            return cached[1]
        interval, limit = BYBIT_INTERVALS[window]
        payload = self._get_json(
            f"{self._base_url}/v5/market/kline",
            params={
                "category": self._category,
                "symbol": bybit_symbol(symbol),
                "interval": interval,
                "limit": limit,
            },
            timeout=self._timeout,
        )
        if not isinstance(payload, dict):
            raise TypeError("Bybit: неожиданный ответ")
        rows = (payload.get("result") or {}).get("list")
        if not isinstance(rows, list) or len(rows) < 2:
            raise ValueError(f"Bybit: мало свечей для {symbol}")
        # Bybit отдаёт от новых к старым: [0] — последняя, [-1] — старая
        last = float(rows[0][4])
        first = float(rows[-1][4])
        if first <= 0:
            raise ValueError(f"Bybit: нулевая цена для {symbol}")
        momentum = (last - first) / first * 100.0
        self._cache[key] = (now, momentum)
        return momentum
