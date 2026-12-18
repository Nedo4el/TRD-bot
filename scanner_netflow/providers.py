"""Источники данных для NetflowScanner.

- ``MockNetflowProvider`` — синтетические данные (по умолчанию, без ключей).
- ``CryptoQuantProvider`` — CryptoQuant API (нужен CRYPTOQUANT_API_KEY).
- ``EtherscanNetflowProvider`` — on-chain fallback для ERC-20 через Etherscan
  (нужны ETHERSCAN_API_KEY, TOKEN_CONTRACTS, EXCHANGE_ADDRESSES, TOKEN_PRICES).

Все провайдеры умеют две вещи:
- ``fetch_netflow(symbol, window) -> float`` — текущий netflow в USD
  (приток на биржи минус отток с бирж);
- ``fetch_history(symbol, window) -> list[float]`` — прошлые значения для
  расчёта Z-score (без текущего).
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable
from typing import Any, Protocol

import requests

from scanner_netflow.config import NetflowConfig

# Сколько секунд в окне
WINDOW_SECONDS = {"1h": 3600, "4h": 4 * 3600, "24h": 24 * 3600}

# Размер выборки для Z-score в mock-режиме
MOCK_HISTORY_SIZE = 30
MOCK_STD_USD = 5_000_000.0

# Как CryptoQuant называет окна
_CQ_WINDOW = {"1h": "hour", "4h": "hour", "24h": "day"}

# Поля с netflow в ответе CryptoQuant (берём первое непустое)
_CQ_FIELDS = ("netflow_total", "netflow", "value", "netflow_usd")


class NetflowProvider(Protocol):
    """Интерфейс источника netflow-данных."""

    def fetch_netflow(self, symbol: str, window: str) -> float:
        """Текущий netflow в USD за окно."""
        ...

    def fetch_history(self, symbol: str, window: str) -> list[float]:
        """Прошлые значения netflow (USD) за окно."""
        ...


def _quote_asset(symbol: str) -> str:
    """SOLUSDT → SOL; SOL → SOL (нижний регистр)."""
    upper = symbol.strip().upper()
    for suffix in ("USDT", "USDC", "USD"):
        if upper.endswith(suffix) and len(upper) > len(suffix):
            return upper[: -len(suffix)].lower()
    return upper.lower()


class MockNetflowProvider:
    """Детерминированные mock-данные для тестирования логики.

    ``current`` и ``history`` можно передать явно (ключ ``(SYMBOL, window)``,
    символ в верхнем регистре) — так пишутся юнит-тесты.
    """

    def __init__(
        self,
        *,
        current: dict[tuple[str, str], float] | None = None,
        history: dict[tuple[str, str], list[float]] | None = None,
        seed: int = 42,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._current = {
            (k[0].upper(), k[1]): float(v) for k, v in (current or {}).items()
        }
        self._history = {
            (k[0].upper(), k[1]): [float(x) for x in v]
            for k, v in (history or {}).items()
        }
        self._seed = seed
        self._clock = clock

    def _rng(self, symbol: str, window: str, bucket: str = "") -> random.Random:
        """Свой генератор на (seed, symbol, window, bucket) — стабильные числа."""
        return random.Random(f"{self._seed}:{symbol}:{window}:{bucket}")

    def fetch_netflow(self, symbol: str, window: str) -> float:
        key = (symbol.upper(), window)
        if key in self._current:
            return self._current[key]
        # Одно значение на 5-минутный бакет, чтобы опрос в рамках бакета был стабилен
        bucket = str(int(self._clock() // 300))
        rng = self._rng(key[0], key[1], bucket)
        return round(rng.gauss(0.0, MOCK_STD_USD), 2)

    def fetch_history(self, symbol: str, window: str) -> list[float]:
        key = (symbol.upper(), window)
        if key in self._history:
            return list(self._history[key])
        rng = self._rng(key[0], key[1], "history")
        return [round(rng.gauss(0.0, MOCK_STD_USD), 2) for _ in range(
            MOCK_HISTORY_SIZE
        )]


def _http_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> Any:
    """GET JSON с проверкой статуса (одна точка для тестов/моков)."""
    response = requests.get(url, params=params, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()


class CryptoQuantProvider:
    """CryptoQuant API: /v1/{asset}/exchange-flows/netflow.

    Требует платный ключ CRYPTOQUANT_API_KEY. 4h-окно собирается из
    четырёх часовых значений. Если API недоступен/ответ неожиданный —
    исключение уходит в сканер (он логирует ERROR и продолжает).
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.cryptoquant.com/v1",
        timeout: float = 15.0,
        get_json: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
        cache_ttl_sec: float = 60.0,
    ) -> None:
        if not api_key:
            raise ValueError("CRYPTOQUANT_API_KEY не задан")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._get_json = get_json or _http_get_json
        self._clock = clock
        self._cache_ttl = cache_ttl_sec
        self._cache: dict[tuple[str, str], tuple[float, list[float]]] = {}

    def _limit(self, window: str, history_days: int = 30) -> int:
        if window == "1h":
            return min(1000, history_days * 24 + 1)
        if window == "4h":
            return min(1000, history_days * 6 * 4 + 4)
        return history_days + 1

    def _raw_series(self, symbol: str, window: str, limit: int) -> list[float]:
        asset = _quote_asset(symbol)
        url = f"{self._base_url}/{asset}/exchange-flows/netflow"
        payload = self._get_json(
            url,
            params={
                "window": _CQ_WINDOW[window],
                "exchange": "all_exchange",
                "limit": limit,
            },
            headers={"Authorization": f"Bearer {self._api_key}"},
            timeout=self._timeout,
        )
        if not isinstance(payload, dict):
            raise TypeError(f"CryptoQuant: неожиданный ответ {type(payload)}")
        rows = (payload.get("result") or {}).get("data")
        if not isinstance(rows, list) or not rows:
            raise ValueError("CryptoQuant: пустой result.data")
        values: list[float] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            for field in _CQ_FIELDS:
                raw = row.get(field)
                if raw is not None:
                    values.append(float(raw))
                    break
        if not values:
            raise ValueError("CryptoQuant: в ответе нет поля netflow")
        # API отдаёт от старых к новым; если пришло наоборот — не ломаемся:
        # сортировка по date, когда поле есть
        if all(isinstance(r, dict) and "date" in r for r in rows):
            paired = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                for field in _CQ_FIELDS:
                    if row.get(field) is not None:
                        paired.append((str(row.get("date", "")), float(row[field])))
                        break
            if paired:
                paired.sort(key=lambda item: item[0])
                values = [value for _, value in paired]
        return values

    def _series(self, symbol: str, window: str) -> list[float]:
        """Ряд значений окна от старых к новым (с коротким кэшем)."""
        key = (symbol.upper(), window)
        cached = self._cache.get(key)
        now = self._clock()
        if cached is not None and now - cached[0] < self._cache_ttl:
            return cached[1]
        limit = self._limit(window)
        if window == "4h":
            hourly = self._raw_series(symbol, "1h", limit)
            values = [
                sum(hourly[i : i + 4])
                for i in range(len(hourly) - 3)
            ]
        else:
            values = self._raw_series(symbol, window, limit)
        if not values:
            raise ValueError(f"CryptoQuant: нет данных для {symbol} {window}")
        self._cache[key] = (now, values)
        return values

    def fetch_netflow(self, symbol: str, window: str) -> float:
        return float(self._series(symbol, window)[-1])

    def fetch_history(self, symbol: str, window: str) -> list[float]:
        return list(self._series(symbol, window)[:-1])


class EtherscanNetflowProvider:
    """On-chain fallback для ERC-20: tokentx по биржевым кошелькам.

    Считает приток на биржевые адреса (to in exchanges) минус отток
    (from in exchanges), переводит токены в USD по TOKEN_PRICES.
    Ограничение бесплатного Etherscan — 1000 переводов на адрес за запрос,
    поэтому история приблизительная (дневные корзины из тех же переводов).
    """

    def __init__(
        self,
        api_key: str,
        *,
        token_contracts: dict[str, str],
        exchange_addresses: list[str],
        token_prices: dict[str, float],
        base_url: str = "https://api.etherscan.io/api",
        timeout: float = 15.0,
        get_json: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not api_key:
            raise ValueError("ETHERSCAN_API_KEY не задан")
        if not token_contracts:
            raise ValueError("TOKEN_CONTRACTS пуст (SYMBOL:contract,...)")
        if not exchange_addresses:
            raise ValueError("EXCHANGE_ADDRESSES пуст")
        self._api_key = api_key
        self._contracts = {k.upper(): v for k, v in token_contracts.items()}
        self._addresses = [a.lower() for a in exchange_addresses]
        self._prices = {k.upper(): float(v) for k, v in token_prices.items()}
        self._base_url = base_url
        self._timeout = timeout
        self._get_json = get_json or _http_get_json
        self._clock = clock

    def _fetch_transfers(self, contract: str, address: str) -> list[dict[str, Any]]:
        payload = self._get_json(
            self._base_url,
            params={
                "module": "account",
                "action": "tokentx",
                "contractaddress": contract,
                "address": address,
                "page": 1,
                "offset": 1000,
                "sort": "desc",
                "apikey": self._api_key,
            },
            timeout=self._timeout,
        )
        if not isinstance(payload, dict):
            raise TypeError("Etherscan: неожиданный ответ")
        result = payload.get("result")
        if not isinstance(result, list):
            message = payload.get("message") or payload.get("result")
            raise RuntimeError(f"Etherscan: {message}")
        return [row for row in result if isinstance(row, dict)]

    def _transfers(self, symbol: str) -> list[dict[str, Any]]:
        upper = symbol.upper()
        contract = self._contracts.get(upper)
        if not contract:
            raise ValueError(f"Etherscan: нет контракта для {upper}")
        if upper not in self._prices:
            raise ValueError(f"Etherscan: нет цены для {upper} в TOKEN_PRICES")
        rows: list[dict[str, Any]] = []
        for address in self._addresses:
            rows.extend(self._fetch_transfers(contract, address))
        return rows

    def _usd_value(self, row: dict[str, Any], symbol: str) -> float:
        decimals = int(row.get("tokenDecimal") or 18)
        amount = int(row.get("value") or 0) / (10**decimals)
        return amount * self._prices.get(symbol.upper(), 0.0)

    def _signed_flow(self, row: dict[str, Any], symbol: str) -> float:
        """+приток на биржу, -отток с биржи."""
        to_addr = str(row.get("to") or "").lower()
        from_addr = str(row.get("from") or "").lower()
        value = self._usd_value(row, symbol)
        flow = 0.0
        if to_addr in self._addresses:
            flow += value
        if from_addr in self._addresses:
            flow -= value
        return flow

    def fetch_netflow(self, symbol: str, window: str) -> float:
        cutoff = self._clock() - WINDOW_SECONDS[window]
        rows = self._transfers(symbol)
        total = 0.0
        for row in rows:
            ts = float(row.get("timeStamp") or 0)
            if ts >= cutoff:
                total += self._signed_flow(row, symbol)
        return total

    def fetch_history(self, symbol: str, window: str) -> list[float]:
        """Дневные значения за HISTORY_DAYS (из доступных переводов)."""
        rows = self._transfers(symbol)
        day_sec = WINDOW_SECONDS["24h"]
        now = self._clock()
        today = int(now // day_sec)
        buckets: dict[int, float] = {}
        for row in rows:
            ts = float(row.get("timeStamp") or 0)
            bucket = int(ts // day_sec)
            if today - 30 <= bucket < today:
                buckets[bucket] = buckets.get(bucket, 0.0) + self._signed_flow(
                    row,
                    symbol,
                )
        return [buckets.get(today - offset, 0.0) for offset in range(30, 0, -1)]


def build_provider(
    cfg: NetflowConfig,
    *,
    clock: Callable[[], float] = time.time,
) -> NetflowProvider:
    """Выбрать провайдер по настройкам (auto: ключ → API, иначе mock)."""
    source = cfg.data_source
    if source == "auto":
        if cfg.cryptoquant_api_key:
            source = "cryptoquant"
        elif cfg.etherscan_api_key and cfg.token_contracts:
            source = "etherscan"
        else:
            source = "mock"

    if source == "mock":
        return MockNetflowProvider(clock=clock)
    if source == "cryptoquant":
        return CryptoQuantProvider(
            cfg.cryptoquant_api_key,
            base_url=cfg.cryptoquant_base_url,
            timeout=cfg.request_timeout_sec,
            clock=clock,
        )
    if source == "etherscan":
        prices: dict[str, float] = {}
        for item in cfg.token_prices.split(","):
            sym, _, raw = item.partition(":")
            if sym.strip() and raw.strip():
                prices[sym.strip().upper()] = float(raw)
        return EtherscanNetflowProvider(
            cfg.etherscan_api_key,
            token_contracts=cfg.token_contracts_map(),
            exchange_addresses=cfg.exchange_addresses,
            token_prices=prices,
            base_url=cfg.etherscan_base_url,
            timeout=cfg.request_timeout_sec,
            clock=clock,
        )
    raise ValueError(f"неизвестный источник данных: {source}")


def zscore(values: list[float], current: float) -> float:
    """Z-score текущего значения относительно выборки (population std).

    Меньше двух значений или нулевой разброс → 0.0 (сигнала нет).
    """
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / len(values)
    std = math.sqrt(variance)
    if std == 0.0:
        return 0.0
    return (current - mean) / std
