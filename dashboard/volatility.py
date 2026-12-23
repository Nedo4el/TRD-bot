"""Скринер «Волатильность»: список монет по среднему размаху 1m-свечи.

Живёт в дашборде (отдельного процесса нет): один запрос тикеров и по одному
запросу 1m-свечей на монету из топа по обороту. Настройки — в
``bot_screener_volatility/.env`` (редактируются через ⚙ на вкладке).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from dashboard.config import DATA_DIR, PROJECT_ROOT
from dashboard.fetcher import DashboardFetcher

logger = logging.getLogger(__name__)

BOT_DIR = PROJECT_ROOT / "bot_screener_volatility"
ENV_FILE = BOT_DIR / ".env"
CACHE_FILE = DATA_DIR / "volatility.json"

# Стейблкоины и обратные пары: у них нет размаха.
EXCLUDE = {
    "USDCUSDT",
    "DAIUSDT",
    "TUSDUSDT",
    "FDUSDUSDT",
    "USDEUSDT",
}


@dataclass(frozen=True)
class VolatilitySettings:
    """Пороги скана (доли, не проценты)."""

    min_24h_volume_usd: float = 5_000_000.0
    max_24h_volume_usd: float = 0.0
    max_spread_pct: float = 0.0015
    min_range_pct: float = 0.0015
    max_range_pct: float = 0.05
    candles: int = 15
    top_n: int = 40


def _float(raw: dict[str, str | None], key: str, default: float) -> float:
    try:
        return float(str(raw.get(key) or default))
    except (TypeError, ValueError):
        return default


def _int(raw: dict[str, str | None], key: str, default: int) -> int:
    try:
        return int(float(str(raw.get(key) or default)))
    except (TypeError, ValueError):
        return default


def load_settings() -> VolatilitySettings:
    """Прочитать настройки скана из .env скринера."""
    try:
        raw = dotenv_values(ENV_FILE)
    except OSError:
        raw = {}
    return VolatilitySettings(
        min_24h_volume_usd=_float(raw, "MIN_24H_VOLUME_USD", 5_000_000.0),
        max_24h_volume_usd=_float(raw, "MAX_24H_VOLUME_USD", 0.0),
        max_spread_pct=_float(raw, "MAX_SPREAD_PCT", 0.0015),
        min_range_pct=_float(raw, "MIN_RANGE_PCT", 0.0015),
        max_range_pct=_float(raw, "MAX_RANGE_PCT", 0.05),
        candles=max(1, _int(raw, "CANDLES", 15)),
        top_n=max(1, _int(raw, "TOP_N", 40)),
    )


def _spread_pct(row: dict[str, Any]) -> float:
    """Спред (ask − bid) / mid из тикера."""
    try:
        bid = float(row.get("bid1Price") or 0)
        ask = float(row.get("ask1Price") or 0)
    except (TypeError, ValueError):
        return 1.0
    if bid <= 0 or ask <= 0 or ask < bid:
        return 1.0
    return (ask - bid) / ((ask + bid) / 2)


def _candle_ranges(candles: list[dict[str, Any]]) -> tuple[float, float]:
    """(средний, максимальный) размах свечей в долях цены."""
    ranges = [
        (float(candle["high"]) - float(candle["low"])) / float(candle["close"])
        for candle in candles
        if float(candle.get("close") or 0) > 0
    ]
    if not ranges:
        return 0.0, 0.0
    return sum(ranges) / len(ranges), max(ranges)


def _payload(
    items: list[dict[str, Any]],
    settings: VolatilitySettings,
    scanned: int,
) -> dict[str, Any]:
    return {
        "ok": True,
        "items": items,
        "scanned": scanned,
        "settings": asdict(settings),
        "updated_at": datetime.now(tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
    }


async def scan(
    fetcher: DashboardFetcher,
    settings: VolatilitySettings | None = None,
) -> dict[str, Any]:
    """Просканировать монеты и вернуть список по размаху (убыв.)."""
    cfg = settings or load_settings()
    tickers = await fetcher.get_tickers()

    candidates: list[dict[str, Any]] = []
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
        candidates.append(row)
    candidates.sort(key=lambda item: float(item.get("turnover24h") or 0), reverse=True)
    candidates = candidates[: cfg.top_n]

    items: list[dict[str, Any]] = []
    scanned = 0
    for row in candidates:
        symbol = str(row.get("symbol", "")).upper()
        candles = await fetcher.get_klines(symbol, interval="1", limit=cfg.candles)
        if not candles:
            continue
        scanned += 1
        window = candles[-cfg.candles :]
        average, peak = _candle_ranges(window)
        if average < cfg.min_range_pct:
            continue
        if cfg.max_range_pct > 0 and average > cfg.max_range_pct:
            continue
        try:
            change = float(row.get("price24hPcnt") or 0) * 100
            price = float(row.get("lastPrice") or 0)
            turnover = float(row.get("turnover24h") or 0)
        except (TypeError, ValueError):
            change, price, turnover = 0.0, 0.0, 0.0
        items.append(
            {
                "symbol": symbol,
                "range_pct": round(average * 100, 3),
                "max_range_pct": round(peak * 100, 3),
                "spread_pct": round(_spread_pct(row) * 100, 3),
                "turnover_24h": round(turnover, 2),
                "change_24h_pct": round(change, 2),
                "price": price,
            }
        )
    items.sort(key=lambda item: item["range_pct"], reverse=True)
    payload = _payload(items, cfg, scanned)
    _save(payload)
    return payload


# ---------------------------- Кэш последнего скана ----------------------------

_last: dict[str, Any] | None = None
_lock = asyncio.Lock()


def _save(payload: dict[str, Any]) -> None:
    """Запомнить результат в памяти и на диске."""
    global _last
    _last = payload
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = CACHE_FILE.with_suffix(".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(CACHE_FILE)
    except (OSError, ValueError) as exc:
        logger.warning("кэш волатильности не сохранён: %s", exc)


def last() -> dict[str, Any]:
    """Последний результат скана (из памяти или с диска)."""
    if _last is not None:
        return _last
    if not CACHE_FILE.exists():
        return {"ok": True, "items": [], "scanned": 0, "updated_at": ""}
    try:
        payload = json.loads(CACHE_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {"ok": True, "items": [], "scanned": 0, "updated_at": ""}
    return payload if isinstance(payload, dict) else {"ok": True, "items": []}


async def scan_locked(
    fetcher: DashboardFetcher,
    settings: VolatilitySettings | None = None,
) -> dict[str, Any]:
    """Скан с защитой от параллельных запусков."""
    async with _lock:
        return await scan(fetcher, settings)


def env_file() -> Path:
    """Путь .env скринера (для тестов)."""
    return ENV_FILE
