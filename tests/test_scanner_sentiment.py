"""Тесты SentimentScanner: Fear & Greed, Bybit klines, расхождения, логи."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from scanner_sentiment.config import SentimentConfig
from scanner_sentiment.providers import (
    BybitMomentumProvider,
    FearGreedProvider,
    MockMomentumProvider,
    MockSentimentProvider,
    bybit_symbol,
)
from scanner_sentiment.scanner import SentimentScanner

CLOCK = 1_700_000_000.0


def _cfg(tmp_path: Path, **overrides: Any) -> SentimentConfig:
    data: dict[str, Any] = {
        "symbol_list": ["SOL"],
        "sentiment_extreme_high": 75.0,
        "sentiment_extreme_low": 25.0,
        "momentum_window": "24h",
        "divergence_min_pct": 0.5,
        "update_interval_sec": 600.0,
        "mock_data": True,
        "log_file": str(tmp_path / "sentiment.jsonl"),
    }
    data.update(overrides)
    return SentimentConfig(**data)


class _Sentiment:
    def __init__(self, values: dict[str, float] | None = None, default: float = 78.0):
        self.values = values or {}
        self.default = default

    def fetch_sentiment(self, symbol: str) -> float:
        if symbol.upper() in self.values:
            return self.values[symbol.upper()]
        return self.default


class _Momentum:
    def __init__(self, values: dict[str, float] | None = None, default: float = -1.2):
        self.values = values or {}
        self.default = default

    def fetch_momentum(self, symbol: str, window: str) -> float:
        if symbol.upper() in self.values:
            return self.values[symbol.upper()]
        return self.default


def _scanner(
    tmp_path: Path,
    *,
    sentiment: float = 78.0,
    momentum: float = -1.2,
    **cfg_overrides: Any,
) -> SentimentScanner:
    cfg = _cfg(tmp_path, **cfg_overrides)
    return SentimentScanner(
        cfg,
        sentiment_provider=_Sentiment(default=sentiment),
        momentum_provider=_Momentum(default=momentum),
        clock=lambda: CLOCK,
    )


def _lines(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ============================== Расхождение ==============================


def test_bearish_divergence_high_sentiment_falling_price(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path, sentiment=78.0, momentum=-1.2)
    signal = scanner.detect_divergence(78.0, -1.2, symbol="SOL")
    assert signal is not None
    payload = signal.to_dict()
    assert payload["type"] == "SENTIMENT_DIVERGENCE"
    assert payload["symbol"] == "SOL"
    assert payload["sentiment"] == 78.0
    assert payload["momentum_24h_pct"] == -1.2
    assert payload["divergence"] == "bearish"
    assert 0.5 <= payload["confidence"] <= 1.0
    assert payload["ts"] == "2023-11-14T22:13:20Z"


def test_bullish_divergence_low_sentiment_rising_price(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path, sentiment=18.0, momentum=1.5)
    signal = scanner.detect_divergence(18.0, 1.5, symbol="SOL")
    assert signal is not None
    assert signal.divergence == "bullish"
    assert signal.momentum_24h_pct == 1.5


def test_no_divergence_when_price_confirms_sentiment(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path)
    assert scanner.detect_divergence(80.0, 1.0) is None
    assert scanner.detect_divergence(20.0, -1.0) is None
    assert scanner.detect_divergence(50.0, -2.0) is None


def test_extreme_boundaries_are_strict(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path)
    # ровно 75 и 25 — ещё не экстремум
    assert scanner.detect_divergence(75.0, -1.0) is None
    assert scanner.detect_divergence(25.0, 1.0) is None
    assert scanner.detect_divergence(75.01, -0.5) is not None
    assert scanner.detect_divergence(24.99, 0.5) is not None


def test_min_momentum_boundary(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path)
    assert scanner.detect_divergence(80.0, -0.49) is None
    assert scanner.detect_divergence(80.0, -0.5) is not None
    assert scanner.detect_divergence(20.0, 0.5) is not None
    assert scanner.detect_divergence(80.0, 0.0) is None


def test_confidence_grows_with_divergence_strength(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path)
    weak = scanner.detect_divergence(76.0, -0.5)
    strong = scanner.detect_divergence(95.0, -5.0)
    assert weak is not None and strong is not None
    assert 0.5 <= weak.confidence < strong.confidence <= 1.0


def test_generate_signal_uses_providers(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, symbol_list=["SOL", "AVAX"])
    sentiment = _Sentiment({"SOL": 80.0, "AVAX": 20.0}, default=50.0)
    momentum = _Momentum({"SOL": -0.8, "AVAX": 0.6}, default=0.0)
    scanner = SentimentScanner(
        cfg,
        sentiment_provider=sentiment,
        momentum_provider=momentum,
        clock=lambda: CLOCK,
    )
    sol = scanner.generate_signal("sol")
    avax = scanner.generate_signal("AVAX")
    assert sol is not None and sol.divergence == "bearish"
    assert avax is not None and avax.divergence == "bullish"


# ============================== Цикл и логи ==============================


def test_run_once_logs_signals_for_symbols(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        symbol_list=["SOL", "AVAX"],
        momentum_window="4h",
    )
    scanner = SentimentScanner(
        cfg,
        sentiment_provider=_Sentiment({"SOL": 80.0, "AVAX": 20.0}),
        momentum_provider=_Momentum({"SOL": -0.8, "AVAX": 0.6}),
        clock=lambda: CLOCK,
    )
    signals = scanner.run_once()
    assert {s.symbol for s in signals} == {"SOL", "AVAX"}
    records = [
        r
        for r in _lines(tmp_path / "sentiment.jsonl")
        if r["event"] == "SENTIMENT_SIGNAL"
    ]
    assert len(records) == 2
    assert {r["symbol"] for r in records} == {"SOL", "AVAX"}
    assert all("ts" in r and r["type"] == "SENTIMENT_DIVERGENCE" for r in records)


class _FailingSentiment(_Sentiment):
    def fetch_sentiment(self, symbol: str) -> float:
        if symbol.upper() == "AVAX":
            raise RuntimeError("fng down")
        return super().fetch_sentiment(symbol)


def test_run_once_tolerates_provider_error(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, symbol_list=["SOL", "AVAX"])
    scanner = SentimentScanner(
        cfg,
        sentiment_provider=_FailingSentiment({"SOL": 80.0}),
        momentum_provider=_Momentum(default=-0.8),
        clock=lambda: CLOCK,
    )
    signals = scanner.run_once()
    assert [s.symbol for s in signals] == ["SOL"]
    records = _lines(tmp_path / "sentiment.jsonl")
    errors = [r for r in records if r["event"] == "ERROR"]
    assert len(errors) == 1
    assert errors[0]["symbol"] == "AVAX"
    assert "fng down" in errors[0]["message"]


# ============================== Провайдеры ==============================


def test_bybit_symbol_aliases() -> None:
    assert bybit_symbol("SOL") == "SOLUSDT"
    assert bybit_symbol("SOLUSDT") == "SOLUSDT"
    assert bybit_symbol("btc") == "BTCUSDT"
    assert bybit_symbol("ETHUSDC") == "ETHUSDC"


def test_fear_greed_provider_parses_and_caches() -> None:
    calls: list[dict[str, Any]] = []

    def fake_get(url: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"data": [{"value": "78"}]}

    now = [100.0]
    provider = FearGreedProvider(
        "https://api.alternative.me/fng/",
        get_json=fake_get,
        clock=lambda: now[0],
        cache_ttl_sec=60.0,
    )
    assert provider.fetch_sentiment("SOL") == 78.0
    assert provider.fetch_sentiment("AVAX") == 78.0
    assert len(calls) == 1
    now[0] += 60.0
    assert provider.fetch_sentiment("SOL") == 78.0
    assert len(calls) == 2


def test_fear_greed_provider_rejects_bad_payload() -> None:
    provider = FearGreedProvider(get_json=lambda *a, **k: {"data": []})
    with pytest.raises(ValueError):
        provider.fetch_sentiment("SOL")


def test_bybit_momentum_provider_calculates_pct_and_caches() -> None:
    calls: list[dict[str, Any]] = []

    def fake_get(url: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        # Bybit отдаёт от новых к старым: close [0] — последняя, [-1] — старая
        return {
            "result": {
                "list": [["0", "0", "0", "0", "110"], ["0", "0", "0", "0", "100"]]
            }
        }

    now = [100.0]
    provider = BybitMomentumProvider(
        "https://api.bybit.com",
        get_json=fake_get,
        clock=lambda: now[0],
        cache_ttl_sec=30.0,
    )
    assert provider.fetch_momentum("SOL", "24h") == pytest.approx(10.0)
    assert provider.fetch_momentum("SOL", "24h") == pytest.approx(10.0)
    assert len(calls) == 1
    params = calls[0]["params"]
    assert params["symbol"] == "SOLUSDT"
    assert params["category"] == "linear"
    assert params["interval"] == "60"


def test_mock_providers_support_per_symbol_values() -> None:
    sentiment = MockSentimentProvider(value=50.0, values={"sol": 80.0})
    momentum = MockMomentumProvider(value=0.0, values={"SOL": -1.0})
    assert sentiment.fetch_sentiment("SOL") == 80.0
    assert sentiment.fetch_sentiment("AVAX") == 50.0
    assert momentum.fetch_momentum("sol", "24h") == -1.0
    assert momentum.fetch_momentum("AVAX", "24h") == 0.0


def test_momentum_window_changes_interval() -> None:
    seen: list[str] = []

    def fake_get(url: str, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs["params"]["interval"])
        return {
            "result": {
                "list": [["0", "0", "0", "0", "105"], ["0", "0", "0", "0", "100"]]
            }
        }

    provider = BybitMomentumProvider(get_json=fake_get, clock=lambda: 1.0)
    for window in ("1h", "4h", "24h", "7d"):
        provider.fetch_momentum("SOL", window)
    assert seen == ["1", "5", "60", "240"]


# ============================== Конфиг ==============================


def test_config_validation() -> None:
    with pytest.raises(ValidationError):
        SentimentConfig(symbol_list=[])
    with pytest.raises(ValidationError):
        SentimentConfig(symbol_list=["SOL"], momentum_window="2h")
    with pytest.raises(ValidationError):
        SentimentConfig(symbol_list=["SOL"], sentiment_extreme_high=120.0)
    with pytest.raises(ValidationError):
        SentimentConfig(symbol_list=["SOL"], divergence_min_pct=-0.1)
    with pytest.raises(ValidationError):
        SentimentConfig(symbol_list=["SOL"], update_interval_sec=0)
    with pytest.raises(ValueError):
        SentimentConfig(
            symbol_list=["SOL"],
            sentiment_extreme_low=80.0,
            sentiment_extreme_high=75.0,
        ).validate_ranges()
