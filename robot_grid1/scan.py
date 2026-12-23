"""Скан волатильности для ``SYMBOL=AUTO``.

Бот выбирает монету сам: берёт ликвидные инструменты Bybit, считает средний
размах 1m-свечей (high - low) / close за последние N свечей и оставляет те,
что попали в окно ``MIN_ATR_PCT .. MAX_ATR_PCT``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from core.bybit_client import BybitClient
from robot_grid1.config import GridConfig

logger = logging.getLogger(__name__)

# Стейблкоины и обратные пары не торгуем: у них нет волатильности
EXCLUDE = {
    "USDCUSDT",
    "DAIUSDT",
    "TUSDUSDT",
    "FDUSDUSDT",
    "USDEUSDT",
}


@dataclass(frozen=True)
class ScanPick:
    """Монета, прошедшая фильтры волатильности."""

    symbol: str
    range_pct: float
    turnover: float


def _spread_pct(row: dict[str, Any]) -> float:
    """Спред из тикера: (ask - bid) / mid."""
    try:
        bid = float(row.get("bid1Price") or 0)
        ask = float(row.get("ask1Price") or 0)
    except (TypeError, ValueError):
        return 1.0
    if bid <= 0 or ask <= 0 or ask < bid:
        return 1.0
    return (ask - bid) / ((ask + bid) / 2)


async def scan_symbols(
    client: BybitClient,
    cfg: GridConfig,
) -> tuple[list[ScanPick], int]:
    """Найти волатильные монеты; вернуть (подходящие, сколько проверено)."""
    tickers = await client.get_all_tickers()
    rows: list[dict[str, Any]] = []
    for row in tickers:
        symbol = str(row.get("symbol", "")).upper()
        if not symbol.endswith("USDT") or symbol in EXCLUDE:
            continue
        try:
            turnover = float(row.get("turnover24h") or 0)
        except (TypeError, ValueError):
            continue
        if turnover < cfg.min_24h_volume_usd:
            continue
        if cfg.max_24h_volume_usd > 0 and turnover > cfg.max_24h_volume_usd:
            continue
        if _spread_pct(row) > cfg.max_spread_pct:
            continue
        rows.append(row)
    rows.sort(key=lambda item: float(item.get("turnover24h") or 0), reverse=True)
    rows = rows[: cfg.scan_top]

    picks: list[ScanPick] = []
    checked = 0
    for row in rows:
        symbol = str(row.get("symbol", "")).upper()
        try:
            candles = await client.get_klines(
                symbol,
                interval="1",
                limit=cfg.scan_klines,
            )
        except Exception as exc:  # noqa: BLE001 - один сбойный символ не рушит скан
            logger.debug("свечи %s: %s", symbol, exc)
            continue
        checked += 1
        window = candles[-cfg.scan_range_candles :]
        if not window:
            continue
        ranges = [
            (candle.high - candle.low) / candle.close
            for candle in window
            if candle.close > 0
        ]
        if not ranges:
            continue
        average = sum(ranges) / len(ranges)
        if cfg.min_atr_pct <= average <= cfg.max_atr_pct:
            picks.append(
                ScanPick(
                    symbol=symbol,
                    range_pct=round(average, 6),
                    turnover=float(row.get("turnover24h") or 0),
                ),
            )
    picks.sort(key=lambda pick: pick.range_pct, reverse=True)
    return picks, checked


async def find_volatile_symbol(
    client: BybitClient,
    cfg: GridConfig,
) -> tuple[str | None, list[ScanPick]]:
    """Самая волатильная монета из подходящих (None — не нашлось)."""
    picks, _ = await scan_symbols(client, cfg)
    return (picks[0].symbol if picks else None), picks
