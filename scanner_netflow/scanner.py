"""NetflowScanner: сигналы по экстремальным потокам на/с биржи.

Логика: netflow = (приток на биржи) - (отток с бирж) в USD за окно.
Z-score считается относительно истории за 30 дней.
- netflow < 0 и |z| > порога → bullish (монеты уходят с биржи);
- netflow > 0 и |z| > порога → bearish (монеты готовят к продаже).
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
from scanner_netflow.config import NetflowConfig
from scanner_netflow.providers import NetflowProvider, build_provider, zscore

logger = logging.getLogger(__name__)

SIGNAL_TYPE = "NETFLOW_EXTREME"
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
class NetflowSignal:
    """Сигнал NETFLOW_EXTREME (формат из ТЗ)."""

    ts: str
    symbol: str
    netflow_usd: float
    z_score: float
    window: str
    direction: str
    confidence: float
    type: str = SIGNAL_TYPE

    def to_dict(self) -> dict[str, Any]:
        """Словарь в порядке полей ТЗ (готов для JSON)."""
        return {
            "ts": self.ts,
            "symbol": self.symbol,
            "type": self.type,
            "netflow_usd": self.netflow_usd,
            "z_score": self.z_score,
            "window": self.window,
            "direction": self.direction,
            "confidence": self.confidence,
        }


class NetflowScanner:
    """Сканер netflow с Z-score фильтром и записью сигналов в JSONL."""

    def __init__(
        self,
        cfg: NetflowConfig,
        *,
        provider: NetflowProvider | None = None,
        clock: Callable[[], float] = time.time,
        jsonl: JsonlLogger | None = None,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self.provider = provider or build_provider(cfg, clock=clock)
        self.jsonl = jsonl or JsonlLogger(cfg.log_file, clock=clock)

    # ============================== Данные ==============================

    def fetch_netflow(self, symbol: str, window: str) -> float:
        """Текущий netflow (USD) за окно по символу."""
        return float(self.provider.fetch_netflow(symbol.upper(), window))

    def calc_zscore(
        self,
        symbol: str,
        window: str,
        *,
        current: float | None = None,
    ) -> float:
        """Z-score текущего netflow к истории за HISTORY_DAYS (по умолчанию 30)."""
        value = self.fetch_netflow(symbol, window) if current is None else current
        history = list(self.provider.fetch_history(symbol.upper(), window))
        return zscore(history, value)

    # ============================== Сигнал ==============================

    def _confidence(self, z_abs: float) -> float:
        """Уверенность 0.5..1.0: растёт с превышением порога Z-score."""
        threshold = self.cfg.z_score_threshold or 1.0
        raw = 0.5 + (z_abs - threshold) / (2.0 * threshold)
        return round(max(0.5, min(1.0, raw)), 2)

    def _make_signal(
        self,
        symbol: str,
        window: str,
        netflow: float,
        z: float,
    ) -> NetflowSignal:
        direction = BULLISH if netflow < 0 else BEARISH
        return NetflowSignal(
            ts=_iso_utc(self._clock()),
            symbol=symbol.upper(),
            netflow_usd=round(netflow, 2),
            z_score=round(z, 3),
            window=window,
            direction=direction,
            confidence=self._confidence(abs(z)),
        )

    def generate_signal(self, symbol: str) -> NetflowSignal | None:
        """Самый сильный сигнал по окнам символа или None."""
        symbol = symbol.upper()
        best: NetflowSignal | None = None
        base = symbol
        for window in self.cfg.netflow_windows:
            current = self.fetch_netflow(base, window)
            if abs(current) < self.cfg.min_netflow_usd:
                continue
            history = list(self.provider.fetch_history(base, window))
            z = zscore(history, current)
            if abs(z) <= self.cfg.z_score_threshold:
                continue
            candidate = self._make_signal(base, window, current, z)
            if best is None or abs(candidate.z_score) > abs(best.z_score):
                best = candidate
        return best

    # ============================== Цикл ==============================

    def run_once(self) -> list[NetflowSignal]:
        """Один проход по всем символам; ошибки по символу не роняют скан."""
        signals: list[NetflowSignal] = []
        for symbol in self.cfg.symbol_list:
            try:
                signal = self.generate_signal(symbol)
            except Exception as exc:  # noqa: BLE001
                self.jsonl.log("ERROR", symbol=symbol, message=str(exc))
                logger.warning("netflow %s: %s", symbol, exc)
                continue
            if signal is None:
                continue
            signals.append(signal)
            fields = signal.to_dict()
            fields.pop("ts", None)
            self.jsonl.log("NETFLOW_SIGNAL", **fields)
            logger.info(
                "NETFLOW_SIGNAL %s %s %s z=%.2f netflow=%.0f",
                signal.symbol,
                signal.window,
                signal.direction,
                signal.z_score,
                signal.netflow_usd,
            )
        return signals

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Бесконечный цикл с интервалом UPDATE_INTERVAL_SEC."""
        logger.info(
            "NetflowScanner запущен: %s, источник=%s, интервал=%.0fс",
            ", ".join(self.cfg.symbol_list),
            type(self.provider).__name__,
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
