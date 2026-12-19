"""REST-клиент Bybit v5 для ActivityScanner (retry 2 раза с backoff)."""

from __future__ import annotations

import logging
import time
from typing import Any

from core.utils import exponential_backoff
from scanner_algobigg.config import ActivityConfig

logger = logging.getLogger(__name__)


class BybitRest:
    """Обёртка pybit HTTP: публичные market-запросы + повторы при сбоях."""

    def __init__(self, cfg: ActivityConfig) -> None:
        self.cfg = cfg
        from pybit.unified_trading import HTTP

        self._http = HTTP(testnet=cfg.testnet, recv_window=cfg.recv_window)

    def _call(self, method_name: str, **params: Any) -> Any:
        """Вызвать REST-метод pybit; при ошибке 2 повтора с backoff."""
        method = getattr(self._http, method_name)
        for attempt in range(3):
            try:
                return method(**params)
            except Exception as exc:  # retry любых сбоев сети/API
                if attempt >= 2:
                    raise
                delay = exponential_backoff(attempt, base=0.5, cap=8.0)
                logger.warning(
                    "Bybit %s: %s, повтор через %.1fс (%d/2)",
                    method_name,
                    exc,
                    delay,
                    attempt + 1,
                )
                time.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    def instruments_info(self, category: str, symbol: str) -> dict[str, Any]:
        """Сырой result /v5/market/instruments-info (проверка спота)."""
        resp = self._call(
            "get_instruments_info",
            category=category,
            symbol=symbol,
        )
        return dict(resp.get("result") or {})

    def klines(
        self,
        category: str,
        symbol: str,
        interval: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Свечи от старых к новым: ts, open, high, low, close, volume, turnover."""
        resp = self._call(
            "get_kline",
            category=category,
            symbol=symbol,
            interval=interval,
            limit=limit,
        )
        rows = list((resp.get("result") or {}).get("list") or [])
        rows.reverse()  # Bybit отдаёт новые первыми
        candles: list[dict[str, Any]] = []
        for row in rows:
            if len(row) < 6:
                continue
            candles.append(
                {
                    "ts": int(float(row[0])),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": float(row[5]),
                    "turnover": float(row[6]) if len(row) > 6 else 0.0,
                }
            )
        return candles

    def open_interest(self, symbol: str) -> float:
        """Текущий открытый интерес (контракты) по символу."""
        resp = self._call(
            "get_open_interest",
            category="linear",
            symbol=symbol,
            intervalTime="5min",
            limit=1,
        )
        rows = list((resp.get("result") or {}).get("list") or [])
        if not rows:
            raise ValueError(f"open interest {symbol}: пустой ответ")
        return float(rows[0]["openInterest"])

    def ticker_price(self, symbol: str, category: str) -> float:
        """Последняя цена инструмента категории (linear/spot)."""
        resp = self._call(
            "get_tickers",
            category=category,
            symbol=symbol,
        )
        rows = list((resp.get("result") or {}).get("list") or [])
        if not rows:
            raise ValueError(f"тикер {symbol} ({category}) не найден")
        return float(rows[0]["lastPrice"])

    def sync_time(self) -> float:
        """Сверить часы с Bybit; вернуть сдвиг (сервер − локально), сек."""
        resp = self._call("get_server_time")
        result = resp.get("result") or {}
        server_ms = int(result.get("timeNano") or 0) // 1_000_000
        if not server_ms:
            server_ms = int(result.get("timeSecond") or 0) * 1000
        if not server_ms:
            return 0.0
        return (server_ms - int(time.time() * 1000)) / 1000.0


def build_rest(cfg: ActivityConfig) -> BybitRest:
    """Создать боевой REST-клиент."""
    return BybitRest(cfg)
