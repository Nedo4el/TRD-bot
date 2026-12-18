"""Публичный WebSocket ленты сделок Bybit v5 (trades stream).

Тред живёт сам: переподключение с backoff, heartbeat, потокобезопасная
передача каждой сделки в ``on_trade``. Сообщение pybit разбирается в
нормализованный словарь {"symbol", "ts", "price", "qty", "side"}.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from core.utils import exponential_backoff
from robot_tape.config import TapeConfig

logger = logging.getLogger(__name__)

# Колбэк одной сделки
TradeCallback = Callable[[dict[str, Any]], None]


def parse_trade_message(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Разобрать сообщение trade stream в список нормализованных сделок."""
    rows = message.get("data") or []
    if isinstance(rows, dict):
        rows = [rows]
    topic = str(message.get("topic") or "")
    topic_symbol = topic.split(".")[-1] if topic else ""
    trades: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        price = float(row.get("p") or 0.0)
        qty = float(row.get("v") or 0.0)
        if price <= 0 or qty <= 0:
            continue
        symbol = str(row.get("s") or topic_symbol).upper()
        raw_ts = row.get("T") or row.get("ts")
        if raw_ts is not None:
            ts = float(raw_ts)
            if ts > 1e12:  # миллисекунды Bybit
                ts /= 1000.0
        else:
            ts = time.time()
        side = str(row.get("S") or "").strip().lower()
        trades.append(
            {
                "symbol": symbol,
                "ts": ts,
                "price": price,
                "qty": qty,
                "side": "Buy" if side == "buy" else "Sell",
            },
        )
    return trades


def _default_ws_factory(cfg: TapeConfig) -> Any:
    """Собрать pybit WebSocket (вынесено для подмены в тестах)."""
    from pybit.unified_trading import WebSocket

    return WebSocket(channel_type=cfg.category, testnet=cfg.testnet)


class TradesFeed:
    """Поток сделок по списку символов из публичного WS Bybit."""

    def __init__(
        self,
        cfg: TapeConfig,
        symbols: list[str],
        on_trade: TradeCallback,
        *,
        reconnect_sec: float = 2.0,
        heartbeat_sec: float = 1.0,
        ws_factory: Callable[[TapeConfig], Any] | None = None,
    ) -> None:
        self._cfg = cfg
        self._symbols = [s.upper() for s in symbols]
        self._on_trade = on_trade
        self._reconnect_sec = reconnect_sec
        self._heartbeat_sec = heartbeat_sec
        self._ws_factory = ws_factory or _default_ws_factory
        self._stop = threading.Event()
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
            name="tape-ws-trades",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Остановить WS-тред."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _callback(self, message: dict[str, Any]) -> None:
        """Колбэк pybit: нормализовать пачку сделок и отдать в on_trade."""
        for trade in parse_trade_message(message):
            try:
                self._on_trade(trade)
            except Exception as exc:  # noqa: BLE001
                # ошибка обработки одной сделки не должна ронять WS-поток
                logger.warning("trades callback: %s", exc)

    def _worker(self) -> None:
        """Цикл подключения с переподключением и backoff."""
        attempt = 0
        while not self._stop.is_set():
            ws: Any = None
            try:
                ws = self._ws_factory(self._cfg)
                for symbol in self._symbols:
                    ws.trade_stream(symbol=symbol, callback=self._callback)
                self._up = True
                attempt = 0
                while not self._stop.is_set():
                    if not ws.is_connected():
                        raise ConnectionError("trades ws down")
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
                _ = exc
                time.sleep(delay)
            finally:
                self._up = False
                if ws is not None:
                    try:
                        ws.exit()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("trades ws close: %s", exc)
