"""Тесты сканера «Волатильность»: фильтры, сортировка и кэш."""

from __future__ import annotations

from typing import Any

import pytest

from dashboard import volatility


class FakeFetcher:
    """Данные биржи без сети."""

    def __init__(
        self, tickers: list[dict[str, Any]], candles: dict[str, list[dict]]
    ) -> None:
        self.tickers = tickers
        self.candles = candles
        self.kline_calls: list[str] = []

    async def get_tickers(self) -> list[dict[str, Any]]:
        return self.tickers

    async def get_klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 100,
        end: int | None = None,
    ) -> list[dict[str, Any]]:
        self.kline_calls.append(symbol)
        return self.candles.get(symbol, [])


@pytest.fixture(autouse=True)
def _no_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Не трогаем реальный кэш и глобальное состояние между тестами."""
    monkeypatch.setattr(volatility, "_save", lambda payload: None)
    monkeypatch.setattr(volatility, "_last", None)


def _ticker(
    symbol: str,
    turnover: float,
    bid: float = 100.0,
    ask: float = 100.05,
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "turnover24h": str(turnover),
        "bid1Price": str(bid),
        "ask1Price": str(ask),
        "lastPrice": "100",
        "price24hPcnt": "0.01",
    }


def _candles(low: float, high: float, count: int = 5) -> list[dict[str, Any]]:
    return [
        {"open": 100.0, "high": high, "low": low, "close": 100.0, "volume": 1.0}
        for _ in range(count)
    ]


def _settings(**overrides: Any) -> volatility.VolatilitySettings:
    base: dict[str, Any] = {
        "min_24h_volume_usd": 5_000_000.0,
        "max_spread_pct": 0.002,
        "min_range_pct": 0.003,
        "max_range_pct": 0.05,
        "candles": 5,
        "top_n": 10,
    }
    base.update(overrides)
    return volatility.VolatilitySettings(**base)


def test_scan_keeps_only_range_window() -> None:
    fetcher = FakeFetcher(
        [
            _ticker("AAAUSDT", 10_000_000),
            _ticker("BBBUSDT", 9_000_000),
            _ticker("CCCUSDT", 8_000_000),
        ],
        {
            "AAAUSDT": _candles(99.0, 101.0),  # 2% — в окне
            "BBBUSDT": _candles(99.99, 100.01),  # 0.02% — слишком мало
            "CCCUSDT": _candles(95.0, 105.0),  # 10% — слишком много
        },
    )

    result = __import__("asyncio").run(volatility.scan(fetcher, _settings()))

    assert result["ok"] is True
    assert result["scanned"] == 3
    assert [item["symbol"] for item in result["items"]] == ["AAAUSDT"]
    assert result["items"][0]["range_pct"] == pytest.approx(2.0)


def test_scan_filters_turnover_and_spread() -> None:
    fetcher = FakeFetcher(
        [
            _ticker("LOWVOLUSDT", 1_000_000),
            _ticker("WIDEUSDT", 10_000_000, bid=100.0, ask=101.0),
            _ticker("OKUSDT", 10_000_000),
        ],
        {
            "LOWVOLUSDT": _candles(99.0, 101.0),
            "WIDEUSDT": _candles(99.0, 101.0),
            "OKUSDT": _candles(99.0, 101.0),
        },
    )

    result = __import__("asyncio").run(volatility.scan(fetcher, _settings()))

    assert [item["symbol"] for item in result["items"]] == ["OKUSDT"]


def test_scan_filters_max_turnover() -> None:
    fetcher = FakeFetcher(
        [
            _ticker("MINUSDT", 5_000_000),
            _ticker("BIGUSDT", 50_000_000),
        ],
        {
            "MINUSDT": _candles(99.0, 101.0),
            "BIGUSDT": _candles(99.0, 101.0),
        },
    )

    result = __import__("asyncio").run(
        volatility.scan(
            fetcher,  # type: ignore[arg-type]
            _settings(max_24h_volume_usd=10_000_000.0),
        )
    )

    assert [item["symbol"] for item in result["items"]] == ["MINUSDT"]


def test_scan_sorts_by_range_desc() -> None:
    fetcher = FakeFetcher(
        [_ticker("AAAUSDT", 10_000_000), _ticker("BBBUSDT", 9_000_000)],
        {
            "AAAUSDT": _candles(99.0, 101.0),  # 2%
            "BBBUSDT": _candles(98.5, 101.5),  # 3%
        },
    )

    result = __import__("asyncio").run(volatility.scan(fetcher, _settings()))

    assert [item["symbol"] for item in result["items"]] == ["BBBUSDT", "AAAUSDT"]


def test_last_reads_cache_file(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = tmp_path / "volatility.json"
    cache.write_text('{"ok": true, "items": [{"symbol": "X"}], "scanned": 1}', "utf-8")
    monkeypatch.setattr(volatility, "CACHE_FILE", cache)
    monkeypatch.setattr(volatility, "_last", None)

    payload = volatility.last()

    assert payload["items"][0]["symbol"] == "X"
