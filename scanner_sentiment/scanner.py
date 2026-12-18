"""SentimentScanner: расхождение настроения толпы и движения цены.

- Толпа в эйфории (Fear & Greed > 75), а цена НЕ растёт → bearish.
- Толпа в страхе (Fear & Greed < 25), а цена НЕ падает → bullish.
Confidence растёт с силой расхождения.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from core.jsonl_log import JsonlLogger
from scanner_sentiment.config import SentimentConfig
from scanner_sentiment.providers import (
    BybitMomentumProvider,
    FearGreedProvider,
    MockMomentumProvider,
    MockSentimentProvider,
    MomentumProvider,
    SentimentProvider,
)

logger = logging.getLogger(__name__)

SIGNAL_TYPE = "SENTIMENT_DIVERGENCE"
BULLISH = "bullish"
BEARISH = "bearish"


def _iso_utc(ts: float) -> str:
    """Timestamp → ISO-8601 UTC с секундами и Z."""
    return (
        datetime.fromtimestamp(ts, tz=UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


@dataclass
class SentimentSignal:
    """Сигнал SENTIMENT_DIVERGENCE (формат из ТЗ)."""

    ts: str
    symbol: str
    sentiment: float
    momentum_24h_pct: float
    divergence: str
    confidence: float
    type: str = SIGNAL_TYPE

    def to_dict(self) -> dict[str, Any]:
        """Словарь в порядке полей ТЗ (готов для JSON)."""
        return {
            "ts": self.ts,
            "symbol": self.symbol,
            "type": self.type,
            "sentiment": self.sentiment,
            "momentum_24h_pct": self.momentum_24h_pct,
            "divergence": self.divergence,
            "confidence": self.confidence,
        }


class SentimentScanner:
    """Сканер расхождения sentiment/price с записью сигналов в JSONL."""

    def __init__(
        self,
        cfg: SentimentConfig,
        *,
        sentiment_provider: SentimentProvider | None = None,
        momentum_provider: MomentumProvider | None = None,
        clock: Callable[[], float] = time.time,
        jsonl: JsonlLogger | None = None,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        if sentiment_provider is not None:
            self.sentiment_provider = sentiment_provider
        elif cfg.mock_data:
            self.sentiment_provider = MockSentimentProvider()
        else:
            self.sentiment_provider = FearGreedProvider(
                cfg.fng_api_url,
                timeout=cfg.request_timeout_sec,
                clock=clock,
            )
        if momentum_provider is not None:
            self.momentum_provider = momentum_provider
        elif cfg.mock_data:
            self.momentum_provider = MockMomentumProvider()
        else:
            self.momentum_provider = BybitMomentumProvider(
                cfg.bybit_base_url,
                category=cfg.category,
                timeout=cfg.request_timeout_sec,
                clock=clock,
            )
        self.jsonl = jsonl or JsonlLogger(cfg.log_file, clock=clock)

    # ============================== Данные ==============================

    def fetch_sentiment(self, symbol: str) -> float:
        """Sentiment символа (0..100)."""
        return float(self.sentiment_provider.fetch_sentiment(symbol.upper()))

    def fetch_momentum(self, symbol: str, window: str | None = None) -> float:
        """Изменение цены в % за окно (по умолчанию MOMENTUM_WINDOW)."""
        chosen = window or self.cfg.momentum_window
        return float(self.momentum_provider.fetch_momentum(symbol.upper(), chosen))

    # ============================== Сигнал ==============================

    def _confidence(
        self,
        sentiment: float,
        momentum: float,
        *,
        bearish: bool,
    ) -> float:
        """Уверенность 0.5..1.0: чем дальше экстрим и сильнее движение — тем выше."""
        high = self.cfg.sentiment_extreme_high
        low = self.cfg.sentiment_extreme_low
        if bearish:
            span = max(100.0 - high, 1e-9)
            sent_strength = min(1.0, max(0.0, (sentiment - high) / span))
        else:
            span = max(low, 1e-9)
            sent_strength = min(1.0, max(0.0, (low - sentiment) / span))
        move_ref = max(self.cfg.divergence_min_pct * 4.0, 1e-9)
        move_strength = min(1.0, abs(momentum) / move_ref)
        raw = 0.5 + 0.5 * (0.5 * sent_strength + 0.5 * move_strength)
        return round(max(0.5, min(1.0, raw)), 2)

    def detect_divergence(
        self,
        sentiment: float,
        momentum: float,
        symbol: str = "",
    ) -> SentimentSignal | None:
        """Определить расхождение sentiment и momentum.

        Args:
            sentiment: значение sentiment (0..100).
            momentum: изменение цены в % за окно.
            symbol: символ (для поля signal; можно не передавать при юнит-тесте).
        """
        high = self.cfg.sentiment_extreme_high
        low = self.cfg.sentiment_extreme_low
        min_pct = self.cfg.divergence_min_pct

        bearish = sentiment > high and momentum < 0 and abs(momentum) >= min_pct
        bullish = sentiment < low and momentum > 0 and abs(momentum) >= min_pct
        if not bearish and not bullish:
            return None
        return SentimentSignal(
            ts=_iso_utc(self._clock()),
            symbol=symbol.upper(),
            sentiment=round(float(sentiment), 2),
            momentum_24h_pct=round(float(momentum), 3),
            divergence=BEARISH if bearish else BULLISH,
            confidence=self._confidence(
                sentiment,
                momentum,
                bearish=bearish,
            ),
        )

    def generate_signal(self, symbol: str) -> SentimentSignal | None:
        """Полный проход по символу: sentiment → momentum → расхождение."""
        sentiment = self.fetch_sentiment(symbol)
        momentum = self.fetch_momentum(symbol, self.cfg.momentum_window)
        return self.detect_divergence(sentiment, momentum, symbol=symbol.upper())

    # ============================== Цикл ==============================

    def run_once(self) -> list[SentimentSignal]:
        """Один проход по всем символам; ошибки по символу не роняют скан."""
        signals: list[SentimentSignal] = []
        for symbol in self.cfg.symbol_list:
            try:
                signal = self.generate_signal(symbol)
            except Exception as exc:  # noqa: BLE001
                self.jsonl.log("ERROR", symbol=symbol, message=str(exc))
                logger.warning("sentiment %s: %s", symbol, exc)
                continue
            if signal is None:
                continue
            signals.append(signal)
            fields = signal.to_dict()
            fields.pop("ts", None)
            self.jsonl.log("SENTIMENT_SIGNAL", **fields)
            logger.info(
                "SENTIMENT_SIGNAL %s %s sentiment=%.0f momentum=%.2f%% conf=%.2f",
                signal.symbol,
                signal.divergence,
                signal.sentiment,
                signal.momentum_24h_pct,
                signal.confidence,
            )
        return signals

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Бесконечный цикл с интервалом UPDATE_INTERVAL_SEC."""
        logger.info(
            "SentimentScanner запущен: %s, mock=%s, интервал=%.0fс",
            ", ".join(self.cfg.symbol_list),
            self.cfg.mock_data,
            self.cfg.update_interval_sec,
        )
        while stop_event is None or not stop_event.is_set():
            self.run_once()
            try:
                if stop_event is None:
                    await asyncio.sleep(self.cfg.update_interval_sec)
                else:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self.cfg.update_interval_sec,
                    )
            except TimeoutError:
                continue
