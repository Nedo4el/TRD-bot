"""Список наблюдения: сохранённые монеты, цветные флажки и заметки.

Хранится отдельно от сигналов скринеров в ``data/dashboard/watchlist.json``:
монета попадает сюда при закреплении звёздочкой в любом скринере или
вручную, затем её можно пометить цветом и оставить комментарий.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from core.indicators import atr as atr_ind
from core.logger import get_logger
from dashboard.config import DATA_DIR, SCREENERS
from dashboard.fetcher import DashboardFetcher
from dashboard.settings import AllCoinsSettings
from dashboard.store import now_iso

logger = get_logger(__name__)

WATCHLIST_FILE = DATA_DIR / "watchlist.json"

COLORS: tuple[str, ...] = ("red", "yellow", "green", "blue", "purple")
COLOR_TITLES: dict[str, str] = {
    "red": "Красный",
    "yellow": "Жёлтый",
    "green": "Зелёный",
    "blue": "Синий",
    "purple": "Фиолетовый",
}
SOURCE_TITLES: dict[str, str] = {
    **{spec.name: spec.title for spec in SCREENERS},
    "poc": "POC-сигналы",
    "manual": "Вручную",
}
NOTE_MAX = 500
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,24}USDT$")


def normalize_symbol(raw: str) -> str | None:
    """Привести тикер к виду ``BTCUSDT``; None — некорректный ввод."""
    value = re.sub(r"[^A-Z0-9]", "", str(raw or "").upper())
    if not value:
        return None
    if not value.endswith("USDT"):
        value += "USDT"
    if not _SYMBOL_RE.match(value):
        return None
    return value


@dataclass(slots=True)
class WatchItem:
    """Монета в списке наблюдения."""

    symbol: str
    added_at: str
    updated_at: str
    color: str = ""
    note: str = ""
    sources: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Сериализовать запись для JSON-API."""
        return asdict(self)


class WatchlistStore:
    """JSON-хранилище списка наблюдения."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or WATCHLIST_FILE
        self._items: dict[str, WatchItem] = {}
        self._load()

    def snapshot(self) -> list[dict[str, Any]]:
        """Все записи в порядке добавления."""
        return [item.to_dict() for item in self._items.values()]

    def get(self, symbol: str) -> WatchItem | None:
        """Найти запись по тикеру."""
        key = normalize_symbol(symbol)
        return self._items.get(key) if key else None

    def add(self, symbol: str, source: str = "") -> WatchItem | None:
        """Добавить монету; повторное добавление лишь дополняет источники."""
        key = normalize_symbol(symbol)
        if key is None:
            return None
        now = now_iso()
        item = self._items.get(key)
        if item is None:
            item = WatchItem(
                symbol=key,
                added_at=now,
                updated_at=now,
                sources=[source] if source else [],
            )
            self._items[key] = item
            self._save()
        elif source and source not in item.sources:
            item.sources.append(source)
            item.updated_at = now
            self._save()
        return item

    def update(
        self,
        symbol: str,
        *,
        color: Any = None,
        note: Any = None,
    ) -> WatchItem | None:
        """Изменить флажок и/или комментарий; None — поле не менять."""
        item = self.get(symbol)
        if item is None:
            return None
        changed = False
        if color is not None:
            value = str(color).strip().lower()
            if value not in ("", *COLORS):
                raise ValueError("неизвестный цвет флажка")
            if item.color != value:
                item.color = value
                changed = True
        if note is not None:
            text = str(note).strip()[:NOTE_MAX]
            if item.note != text:
                item.note = text
                changed = True
        if changed:
            item.updated_at = now_iso()
            self._save()
        return item

    def remove(self, symbol: str) -> bool:
        """Удалить монету из наблюдения."""
        key = normalize_symbol(symbol) or str(symbol or "").strip().upper()
        if key not in self._items:
            return False
        del self._items[key]
        self._save()
        return True

    def sync_pinned(
        self,
        signals: list[dict[str, Any]],
        source: str = "",
    ) -> None:
        """Добавить закреплённые сигналы скринера в наблюдение."""
        for signal in signals:
            if not signal.get("pinned"):
                continue
            symbol = str(signal.get("symbol", ""))
            src = source or str(signal.get("screener", ""))
            self.add(symbol, source=src)

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            logger.warning("Не удалось прочитать список наблюдения: %s", exc)
            return
        entries = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(entries, list):
            return
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            symbol = normalize_symbol(str(entry.get("symbol", "")))
            if symbol is None:
                continue
            color = str(entry.get("color") or "").strip().lower()
            if color not in COLORS:
                color = ""
            note = str(entry.get("note") or "")[:NOTE_MAX]
            sources = [str(src) for src in entry.get("sources", []) if str(src)]
            added_at = str(entry.get("added_at") or now_iso())
            updated_at = str(entry.get("updated_at") or added_at)
            self._items[symbol] = WatchItem(
                symbol=symbol,
                added_at=added_at,
                updated_at=updated_at,
                color=color,
                note=note,
                sources=sources,
            )

    def _save(self) -> None:
        """Атомарно записать список на диск."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._path.with_suffix(".tmp")
        payload = {"items": [item.to_dict() for item in self._items.values()]}
        try:
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(self._path)
        except OSError as exc:
            logger.warning("Не удалось сохранить список наблюдения: %s", exc)


def _ticker_row(ticker: dict[str, Any]) -> dict[str, Any] | None:
    """Цена/изменение/оборот из тикера Bybit; None — битые данные."""
    try:
        price = float(ticker.get("lastPrice") or 0)
        turnover = float(ticker.get("turnover24h") or 0)
        pct = ticker.get("price24hPcnt")
        if pct is not None:
            change = float(pct or 0) * 100
        else:
            change = float(ticker.get("priceChangePercent") or 0)
    except (TypeError, ValueError):
        return None
    return {
        "price": price,
        "change_24h_pct": round(change, 2),
        "turnover_24h": turnover,
        "atr_pct": None,
    }


async def _enrich_atr(
    fetcher: DashboardFetcher,
    market: dict[str, dict[str, Any]],
    symbols: list[str],
    timeframe: str,
    period: int,
) -> None:
    """Досчитать ATR(%) по последним свечам для найденных монет."""
    semaphore = asyncio.Semaphore(5)

    async def one(symbol: str) -> None:
        async with semaphore:
            candles = await fetcher.get_klines(symbol, timeframe, period + 6)
        if len(candles) < period + 1:
            return
        candles = sorted(candles, key=lambda candle: candle["open_time"])
        highs = [float(c["high"]) for c in candles]
        lows = [float(c["low"]) for c in candles]
        closes = [float(c["close"]) for c in candles]
        atrs = atr_ind(highs, lows, closes, period)
        if atrs and closes[-1] > 0:
            market[symbol]["atr_pct"] = round(atrs[-1] / closes[-1] * 100, 2)

    present = [symbol for symbol in symbols if symbol in market]
    await asyncio.gather(
        *(one(symbol) for symbol in present),
        return_exceptions=True,
    )


async def market_snapshot(
    symbols: list[str],
    *,
    fetcher: DashboardFetcher | None = None,
    settings: AllCoinsSettings | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Живые данные по монетам: цена, Δ24ч, оборот, ATR.

    Returns:
        (данные по символам, удалось ли получить тикеры биржи).
    """
    if not symbols:
        return {}, True
    client = fetcher or DashboardFetcher(api_key="", api_secret="")
    tickers = await client.get_tickers()
    if not tickers:
        return {}, False
    wanted = set(symbols)
    market: dict[str, dict[str, Any]] = {}
    for ticker in tickers:
        symbol = str(ticker.get("symbol", "")).upper()
        if symbol not in wanted:
            continue
        row = _ticker_row(ticker)
        if row is not None:
            market[symbol] = row
    cfg = settings or AllCoinsSettings.load()
    if market:
        await _enrich_atr(
            client,
            market,
            list(market),
            cfg.timeframe,
            max(2, cfg.atr_period),
        )
    return market, True


async def watchlist_payload(
    store: WatchlistStore,
    *,
    fetcher: DashboardFetcher | None = None,
    settings: AllCoinsSettings | None = None,
) -> dict[str, Any]:
    """Данные для ``GET /api/watchlist``: записи + живые метрики."""
    items = store.snapshot()
    symbols = [str(item["symbol"]) for item in items]
    try:
        market, market_ok = await market_snapshot(
            symbols,
            fetcher=fetcher,
            settings=settings,
        )
    except Exception as exc:  # noqa: BLE001 — сеть не должна ронять UI
        logger.warning("Список наблюдения: рынок недоступен: %s", exc)
        market, market_ok = {}, False
    for item in items:
        quote = market.get(str(item["symbol"]), {})
        item["price"] = quote.get("price")
        item["change_24h_pct"] = quote.get("change_24h_pct")
        item["turnover_24h"] = quote.get("turnover_24h")
        item["atr_pct"] = quote.get("atr_pct")
    return {
        "ok": True,
        "items": items,
        "market_ok": market_ok,
        "updated_at": now_iso(),
        "colors": list(COLORS),
        "color_titles": COLOR_TITLES,
        "source_titles": SOURCE_TITLES,
    }
