"""Рыночные метрики для фильтров TapeScalper (ATR, спред, оборот 24ч)."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.indicators import atr
from core.logger import get_logger
from core.volume_profile import build_volume_profile, find_poc
from robot_tape.config import TapeConfig

logger = get_logger(__name__)


@dataclass
class MarketMetrics:
    """Снимок метрик символа для фильтров входа."""

    atr_pct: float
    spread_pct: float
    volume_24h: float
    price: float = 0.0
    poc: float | None = None


class BybitMarketData:
    """ATR(1m), спред и 24h-оборот через BybitClient (REST) с кэшем."""

    def __init__(
        self,
        cfg: TapeConfig,
        client: Any,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._cfg = cfg
        self._client = client
        self._clock = clock
        self._cache: dict[str, tuple[float, MarketMetrics]] = {}

    async def metrics(self, symbol: str, *, now: float | None = None) -> MarketMetrics:
        """Вернуть метрики символа (кэш MARKET_REFRESH_SEC)."""
        moment = self._clock() if now is None else now
        cached = self._cache.get(symbol)
        if cached is not None and moment - cached[0] < self._cfg.market_refresh_sec:
            return cached[1]
        ticker = await self._client.get_ticker(symbol)
        price = float(ticker.get("lastPrice") or 0.0)
        bid = float(ticker.get("bid1Price") or 0.0)
        ask = float(ticker.get("ask1Price") or 0.0)
        mid = (bid + ask) / 2.0
        spread_pct = (ask - bid) / mid if mid > 0 else math.nan
        volume_24h = float(ticker.get("turnover24h") or 0.0)

        candles = await self._client.get_klines(
            symbol,
            interval=self._cfg.atr_tf,
            limit=self._cfg.kline_limit,
        )
        highs = [float(c.high) for c in candles]
        lows = [float(c.low) for c in candles]
        closes = [float(c.close) for c in candles]
        atr_values = atr(highs, lows, closes, self._cfg.atr_period)
        atr_pct = (
            atr_values[-1] / closes[-1]
            if atr_values and closes and closes[-1] > 0
            else math.nan
        )
        poc: float | None = None
        if self._cfg.poc_zone_enabled:
            try:
                poc_candles = await self._client.get_klines(
                    symbol,
                    interval=self._cfg.poc_tf,
                    limit=self._cfg.poc_lookback_bars,
                )
                poc = find_poc(
                    build_volume_profile(poc_candles, self._cfg.poc_bins),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("POC %s не посчитан: %s", symbol, exc)
        result = MarketMetrics(
            atr_pct=atr_pct,
            spread_pct=spread_pct,
            volume_24h=volume_24h,
            price=price,
            poc=poc,
        )
        self._cache[symbol] = (moment, result)
        return result
