"""Публичный WebSocket тикеров Bybit для символов Fast01.

Цена и bid/ask приходят пушем (точнее трейлинг, меньше REST-запросов).
Тред живёт сам: переподключение с backoff, heartbeat, потокобезопасный
доступ к последним тикерам. Если данные устарели — бот берёт REST-тикер.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from core.config import Config
from core.logger import get_logger
from core.utils import exponential_backoff

logger = get_logger(__name__)

# Поля тикера, которые нужны скальперу
_KEEP = ("lastPrice", "bid1Price", "ask1Price", "turnover24h")


class TickerFeed:
    """Последние тикеры по списку символов из публичного WS."""

    def __init__(
        self,
        config: Config,
        symbols: list[str],
        reconnect_sec: float = 2.0,
        heartbeat_sec: float = 1.0,
    ) -> None:
        self._config = config
        self._symbols = list(symbols)
        self._reconnect_sec = reconnect_sec
        self._heartbeat_sec = heartbeat_sec
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._tickers: dict[str, dict[str, Any]] = {}
        self._thread: threading.Thread | None = None
        self._up = False

    def is_connected(self) -> bool:
        """WS жив (после первого успешного подключения)."""
        return self._up

    def start(self) -> None:
        """Запустить WS-тред."""
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._worker,
            name="fast01-ws-tickers",
            daemon=True,
        )
        self._thread.start()
        logger.info("TickerFeed запущен (%d символов)", len(self._symbols))

    def stop(self) -> None:
        """Остановить WS-тред."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        logger.info("TickerFeed остановлен")

    def get(self, symbol: str) -> dict[str, Any] | None:
        """Последний тикер символа и возраст данных, сек."""
        with self._lock:
            data = self._tickers.get(symbol)
            return dict(data) if data else None

    def _on_ticker(self, message: dict[str, Any]) -> None:
        """Колбэк pybit: сохранить нужные поля тикера."""
        raw = message.get("data", {})
        rows = raw if isinstance(raw, list) else [raw]
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("symbol") or "")
            if symbol not in self._symbols:
                continue
            data = {key: row.get(key) for key in _KEEP}
            if data.get("lastPrice") in (None, ""):
                continue
            with self._lock:
                self._tickers[symbol] = {**data, "ts": time.time()}

    def _worker(self) -> None:
        """Цикл подключения с переподключением."""
        from pybit.unified_trading import WebSocket

        attempt = 0
        while not self._stop.is_set():
            ws: Any = None
            try:
                ws = WebSocket(
                    testnet=self._config.testnet,
                    channel_type=self._config.category,
                )
                for symbol in self._symbols:
                    ws.ticker_stream(symbol=symbol, callback=self._on_ticker)
                self._up = True
                attempt = 0
                while not self._stop.is_set():
                    if not ws.is_connected():
                        raise ConnectionError("ticker ws down")
                    time.sleep(self._heartbeat_sec)
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                delay = exponential_backoff(
                    attempt,
                    base=self._reconnect_sec,
                    cap=max(self._reconnect_sec, 60.0),
                )
                attempt += 1
                logger.warning("ticker WS: %s, retry %.1fs", exc, delay)
                time.sleep(delay)
            finally:
                self._up = False
                if ws is not None:
                    try:
                        ws.exit()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("ticker ws close: %s", exc)
