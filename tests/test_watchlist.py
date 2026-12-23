"""Тесты списка наблюдения: хранилище, метрики, API и авто-добавление."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dashboard import watchlist
from dashboard.settings import AllCoinsSettings
from dashboard.watchlist import WatchlistStore, normalize_symbol


def _candles() -> list[dict[str, Any]]:
    return [
        {
            "open_time": i,
            "open": 100.0,
            "high": 110.0,
            "low": 90.0,
            "close": 100.0,
            "volume": 1.0,
        }
        for i in range(10)
    ]


class _FakeFetcher:
    async def get_tickers(self) -> list[dict[str, Any]]:
        return [
            {
                "symbol": "BTCUSDT",
                "lastPrice": "100",
                "turnover24h": "50000000",
                "price24hPcnt": "0.025",
            },
            {
                "symbol": "ETHUSDT",
                "lastPrice": "10",
                "turnover24h": "1000",
                "priceChangePercent": "1.5",
            },
            {
                "symbol": "OTHERUSDT",
                "lastPrice": "1",
                "turnover24h": "100",
                "price24hPcnt": "0",
            },
        ]

    async def get_klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if symbol == "BTCUSDT":
            return _candles()
        return []


class _EmptyFetcher:
    async def get_tickers(self) -> list[dict[str, Any]]:
        return []


def _settings() -> AllCoinsSettings:
    return AllCoinsSettings(atr_period=3, timeframe="5")


def test_normalize_symbol_variants() -> None:
    assert normalize_symbol("btc") == "BTCUSDT"
    assert normalize_symbol(" eth/usdt ") == "ETHUSDT"
    assert normalize_symbol("1000PEPEUSDT") == "1000PEPEUSDT"
    assert normalize_symbol("") is None
    assert normalize_symbol("USDT") is None
    assert normalize_symbol("!!!") is None


def test_store_add_update_remove_persist(tmp_path: Path) -> None:
    path = tmp_path / "watchlist.json"
    store = WatchlistStore(path)

    item = store.add("btc", source="impulse")
    assert item is not None
    assert item.symbol == "BTCUSDT"
    assert item.sources == ["impulse"]

    store.add("BTCUSDT", source="manual")
    store.add("BTCUSDT", source="manual")
    existing = store.get("BTCUSDT")
    assert existing is not None
    assert existing.sources == ["impulse", "manual"]
    assert store.add("!!!") is None

    updated = store.update("btcusdt", color="red", note="  жду пробой  ")
    assert updated is not None
    assert updated.color == "red"
    assert updated.note == "жду пробой"

    with pytest.raises(ValueError):
        store.update("BTCUSDT", color="black")
    assert store.update("ETHUSDT", color="red") is None

    reloaded = WatchlistStore(path)
    snapshot = reloaded.snapshot()
    assert len(snapshot) == 1
    assert snapshot[0]["color"] == "red"
    assert snapshot[0]["note"] == "жду пробой"
    assert snapshot[0]["sources"] == ["impulse", "manual"]

    assert reloaded.remove("BTCUSDT") is True
    assert reloaded.remove("BTCUSDT") is False
    assert WatchlistStore(path).snapshot() == []


def test_store_handles_broken_file(tmp_path: Path) -> None:
    path = tmp_path / "watchlist.json"
    path.write_text("{not json", encoding="utf-8")

    assert WatchlistStore(path).snapshot() == []


def test_sync_pinned_adds_only_pinned(tmp_path: Path) -> None:
    store = WatchlistStore(tmp_path / "watchlist.json")

    store.sync_pinned(
        [
            {"symbol": "AAAUSDT", "pinned": True, "screener": "impulse"},
            {"symbol": "BBBUSDT", "pinned": False, "screener": "trend"},
        ]
    )

    items = store.snapshot()
    assert [item["symbol"] for item in items] == ["AAAUSDT"]
    assert items[0]["sources"] == ["impulse"]


def test_watchlist_payload_adds_market_metrics(tmp_path: Path) -> None:
    store = WatchlistStore(tmp_path / "watchlist.json")
    store.add("BTCUSDT", source="impulse")
    store.add("ETHUSDT", source="manual")
    store.update("BTCUSDT", color="green", note="жду")

    payload = asyncio.run(
        watchlist.watchlist_payload(
            store,
            fetcher=_FakeFetcher(),  # type: ignore[arg-type]
            settings=_settings(),
        )
    )

    assert payload["ok"] is True
    assert payload["market_ok"] is True
    by_symbol = {item["symbol"]: item for item in payload["items"]}
    btc = by_symbol["BTCUSDT"]
    assert btc["price"] == 100.0
    assert btc["change_24h_pct"] == 2.5
    assert btc["turnover_24h"] == 50_000_000.0
    assert btc["atr_pct"] == pytest.approx(20.0)
    assert btc["color"] == "green"
    assert btc["note"] == "жду"
    eth = by_symbol["ETHUSDT"]
    assert eth["price"] == 10.0
    assert eth["change_24h_pct"] == 1.5
    assert eth["atr_pct"] is None
    assert payload["color_titles"]["red"] == "Красный"
    assert payload["source_titles"]["impulse"] == "Импульс"


def test_watchlist_payload_keeps_items_without_market(tmp_path: Path) -> None:
    store = WatchlistStore(tmp_path / "watchlist.json")
    store.add("AAAUSDT", source="manual")

    payload = asyncio.run(
        watchlist.watchlist_payload(
            store,
            fetcher=_EmptyFetcher(),  # type: ignore[arg-type]
            settings=_settings(),
        )
    )

    assert payload["market_ok"] is False
    assert len(payload["items"]) == 1
    assert payload["items"][0]["price"] is None


class _Req:
    def __init__(self, state: Any, body: Any = None) -> None:
        self.app = SimpleNamespace(state=state)
        self._body = body

    async def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _req(state: Any, body: Any = None) -> Any:
    return _Req(state, body)


def _state(**kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(**kwargs)


def test_watchlist_api_add_update_remove(tmp_path: Path) -> None:
    from dashboard.server import (
        api_watchlist_add,
        api_watchlist_remove,
        api_watchlist_update,
    )

    store = WatchlistStore(tmp_path / "watchlist.json")
    state = _state(watchlist=store)

    resp = asyncio.run(api_watchlist_add(_req(state, {"symbol": "sol"})))
    body = json.loads(bytes(resp.body))
    assert resp.status_code == 200
    assert body["item"]["symbol"] == "SOLUSDT"
    assert body["item"]["sources"] == ["manual"]

    resp = asyncio.run(
        api_watchlist_update(
            _req(state, {"symbol": "SOLUSDT", "color": "blue", "note": "тест"})
        )
    )
    body = json.loads(bytes(resp.body))
    assert resp.status_code == 200
    assert body["item"]["color"] == "blue"
    assert body["item"]["note"] == "тест"

    resp = asyncio.run(
        api_watchlist_update(_req(state, {"symbol": "SOLUSDT", "color": "pink"}))
    )
    assert resp.status_code == 400

    resp = asyncio.run(
        api_watchlist_update(_req(state, {"symbol": "NOPEUSDT", "note": "x"}))
    )
    assert resp.status_code == 404

    resp = asyncio.run(api_watchlist_add(_req(state, {"symbol": "!!!"})))
    assert resp.status_code == 400

    resp = asyncio.run(api_watchlist_add(_req(state, ["not", "object"])))
    assert resp.status_code == 400

    resp = asyncio.run(api_watchlist_add(_req(state, ValueError("bad json"))))
    assert resp.status_code == 400

    resp = asyncio.run(api_watchlist_remove(_req(state, {"symbol": "SOLUSDT"})))
    assert resp.status_code == 200
    assert store.snapshot() == []

    resp = asyncio.run(api_watchlist_remove(_req(state, {"symbol": "SOLUSDT"})))
    assert resp.status_code == 404


class _FakeSignalStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []

    def pin_signal(self, screener: str, symbol: str, pinned: bool) -> bool:
        self.calls.append((screener, symbol, pinned))
        return True


class _FakePocStore:
    def pin_signal(self, signal_id: str, pinned: bool) -> bool:
        return signal_id == "SIG1"

    def get_symbol(self, signal_id: str) -> str | None:
        return "XYZUSDT" if signal_id == "SIG1" else None


def test_pin_signal_adds_to_watchlist(tmp_path: Path) -> None:
    from dashboard.server import api_signal_pin

    watchlist_store = WatchlistStore(tmp_path / "watchlist.json")
    state = _state(store=_FakeSignalStore(), watchlist=watchlist_store)

    resp = asyncio.run(
        api_signal_pin(
            _req(
                state,
                {"screener": "impulse", "symbol": "BTCUSDT", "pinned": True},
            )
        )
    )
    assert resp.status_code == 200
    item = watchlist_store.get("BTCUSDT")
    assert item is not None
    assert item.sources == ["impulse"]

    resp = asyncio.run(
        api_signal_pin(
            _req(
                state,
                {"screener": "trend", "symbol": "ETHUSDT", "pinned": False},
            )
        )
    )
    assert resp.status_code == 200
    assert watchlist_store.get("ETHUSDT") is None


def test_pin_poc_signal_adds_to_watchlist(tmp_path: Path) -> None:
    from dashboard.server import api_poc_signal_pin

    watchlist_store = WatchlistStore(tmp_path / "watchlist.json")
    state = _state(poc_signals=_FakePocStore(), watchlist=watchlist_store)

    resp = asyncio.run(
        api_poc_signal_pin(_req(state, {"signal_id": "SIG1", "pinned": True}))
    )

    assert resp.status_code == 200
    item = watchlist_store.get("XYZUSDT")
    assert item is not None
    assert item.sources == ["poc"]


def test_watchlist_routes_registered() -> None:
    from dashboard.server import create_app

    paths = {str(getattr(route, "path", "")) for route in create_app().routes}

    assert {
        "/api/watchlist",
        "/api/watchlist/add",
        "/api/watchlist/update",
        "/api/watchlist/remove",
    } <= paths
