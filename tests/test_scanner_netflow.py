"""Тесты NetflowScanner: mock-провайдер, Z-score, сигналы, логи, конфиг."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from scanner_netflow.config import NetflowConfig
from scanner_netflow.providers import (
    CryptoQuantProvider,
    EtherscanNetflowProvider,
    MockNetflowProvider,
    build_provider,
    zscore,
)
from scanner_netflow.scanner import NetflowScanner

CLOCK = 1_700_000_000.0


def _cfg(tmp_path: Path, **overrides: Any) -> NetflowConfig:
    data: dict[str, Any] = {
        "symbol_list": ["SOL"],
        "netflow_windows": ["1h", "4h", "24h"],
        "z_score_threshold": 2.0,
        "min_netflow_usd": 5_000_000.0,
        "history_days": 30,
        "update_interval_sec": 300.0,
        "data_source": "mock",
        "log_file": str(tmp_path / "netflow.jsonl"),
    }
    data.update(overrides)
    return NetflowConfig(**data)


def _provider(
    current: dict[tuple[str, str], float] | None = None,
    history: dict[tuple[str, str], list[float]] | None = None,
) -> MockNetflowProvider:
    """Провайдер с нулевыми окнами по умолчанию и явными переопределениями."""
    cur: dict[tuple[str, str], float] = {}
    hist: dict[tuple[str, str], list[float]] = {}
    for window in ("1h", "4h", "24h"):
        cur[("SOL", window)] = 0.0
        hist[("SOL", window)] = [-1_000_000.0, 1_000_000.0]
    cur.update(current or {})
    hist.update(history or {})
    return MockNetflowProvider(current=cur, history=hist, clock=lambda: CLOCK)


def _lines(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ============================== Z-score ==============================


def test_zscore_basic_and_degenerate() -> None:
    assert zscore([1.0, 2.0, 3.0], 4.0) == pytest.approx(2.449489743)
    assert zscore([], 10.0) == 0.0
    assert zscore([5.0], 10.0) == 0.0
    assert zscore([5.0, 5.0, 5.0], 10.0) == 0.0


def test_fetch_netflow_and_calc_zscore(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, min_netflow_usd=1.0)
    provider = _provider(current={("SOL", "1h"): 3_000_000.0})
    scanner = NetflowScanner(cfg, provider=provider, clock=lambda: CLOCK)
    assert scanner.fetch_netflow("sol", "1h") == 3_000_000.0
    assert scanner.calc_zscore("SOL", "1h") == pytest.approx(3.0)
    assert scanner.calc_zscore("SOL", "1h", current=5_000_000.0) == pytest.approx(
        5.0,
    )


# ============================== Сигналы ==============================


def test_bullish_signal_on_negative_netflow(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, min_netflow_usd=1.0)
    provider = _provider(current={("SOL", "1h"): -7_000_000.0})
    scanner = NetflowScanner(cfg, provider=provider, clock=lambda: CLOCK)
    signal = scanner.generate_signal("sol")
    assert signal is not None
    payload = signal.to_dict()
    assert payload["type"] == "NETFLOW_EXTREME"
    assert payload["symbol"] == "SOL"
    assert payload["direction"] == "bullish"
    assert payload["window"] == "1h"
    assert payload["netflow_usd"] == -7_000_000.0
    assert payload["z_score"] == pytest.approx(-7.0)
    assert 0.5 <= payload["confidence"] <= 1.0
    assert payload["ts"] == "2023-11-14T22:13:20Z"


def test_bearish_signal_on_positive_netflow(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, min_netflow_usd=1.0)
    provider = _provider(current={("SOL", "4h"): 8_000_000.0})
    scanner = NetflowScanner(cfg, provider=provider, clock=lambda: CLOCK)
    signal = scanner.generate_signal("SOL")
    assert signal is not None
    assert signal.direction == "bearish"
    assert signal.window == "4h"
    assert signal.z_score == pytest.approx(8.0)


def test_threshold_boundary_and_min_netflow(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, min_netflow_usd=1.0)
    # |z| == 2.0 не проходит строгое условие |z| > порога
    boundary = _provider(current={("SOL", "1h"): 2_000_000.0})
    scanner = NetflowScanner(cfg, provider=boundary, clock=lambda: CLOCK)
    assert scanner.generate_signal("SOL") is None

    above = _provider(current={("SOL", "1h"): 2_100_000.0})
    scanner = NetflowScanner(cfg, provider=above, clock=lambda: CLOCK)
    signal = scanner.generate_signal("SOL")
    assert signal is not None and signal.z_score == pytest.approx(2.1)

    # Сильный z, но сумма меньше MIN_NETFLOW_USD — сигнала нет
    strict_cfg = _cfg(tmp_path, min_netflow_usd=5_000_000.0)
    tiny = _provider(
        current={("SOL", "1h"): 2_100_000.0},
        history={("SOL", "1h"): [-100_000.0, 100_000.0]},
    )
    scanner = NetflowScanner(strict_cfg, provider=tiny, clock=lambda: CLOCK)
    assert scanner.generate_signal("SOL") is None


def test_strongest_window_selected(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, min_netflow_usd=1.0)
    provider = _provider(
        current={
            ("SOL", "1h"): 3_000_000.0,
            ("SOL", "4h"): -9_000_000.0,
            ("SOL", "24h"): 4_000_000.0,
        },
    )
    scanner = NetflowScanner(cfg, provider=provider, clock=lambda: CLOCK)
    signal = scanner.generate_signal("SOL")
    assert signal is not None
    assert signal.window == "4h"
    assert signal.direction == "bullish"
    assert signal.z_score == pytest.approx(-9.0)


def test_confidence_grows_with_zscore(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, min_netflow_usd=1.0)
    low = NetflowScanner(
        cfg,
        provider=_provider(current={("SOL", "1h"): 3_000_000.0}),
        clock=lambda: CLOCK,
    )._confidence(3.0)
    high = NetflowScanner(cfg, provider=_provider(), clock=lambda: CLOCK)._confidence(
        10.0,
    )
    assert 0.5 <= low < high <= 1.0
    scanner = NetflowScanner(cfg, provider=_provider(), clock=lambda: CLOCK)
    assert scanner._confidence(2.0) == 0.5
    assert scanner._confidence(100.0) == 1.0


# ============================== Цикл ==============================


def test_run_once_logs_signal_and_records(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, min_netflow_usd=1.0)
    provider = _provider(current={("SOL", "4h"): -6_000_000.0})
    scanner = NetflowScanner(cfg, provider=provider, clock=lambda: CLOCK)
    signals = scanner.run_once()
    assert len(signals) == 1
    records = _lines(tmp_path / "netflow.jsonl")
    signal_records = [r for r in records if r["event"] == "NETFLOW_SIGNAL"]
    assert len(signal_records) == 1
    record = signal_records[0]
    for key in (
        "ts",
        "symbol",
        "type",
        "netflow_usd",
        "z_score",
        "window",
        "direction",
        "confidence",
    ):
        assert key in record
    assert record["symbol"] == "SOL"


class _FailingProvider:
    """Провайдер, который падает на AVAX и отдаёт сигнал по SOL."""

    def fetch_netflow(self, symbol: str, window: str) -> float:
        if symbol == "AVAX":
            raise RuntimeError("source down")
        return -6_000_000.0 if window == "1h" else 0.0

    def fetch_history(self, symbol: str, window: str) -> list[float]:
        return [-1_000_000.0, 1_000_000.0]


def test_run_once_tolerates_symbol_error(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        symbol_list=["SOL", "AVAX"],
        min_netflow_usd=1.0,
    )
    scanner = NetflowScanner(
        cfg,
        provider=_FailingProvider(),
        clock=lambda: CLOCK,
    )
    signals = scanner.run_once()
    assert [s.symbol for s in signals] == ["SOL"]
    records = _lines(tmp_path / "netflow.jsonl")
    errors = [r for r in records if r["event"] == "ERROR"]
    assert len(errors) == 1
    assert errors[0]["symbol"] == "AVAX"
    assert "source down" in errors[0]["message"]


# ============================== Конфиг ==============================


def test_config_validation() -> None:
    with pytest.raises(ValidationError):
        NetflowConfig(symbol_list=[])
    with pytest.raises(ValidationError):
        NetflowConfig(symbol_list=["SOL"], netflow_windows=["2h"])
    with pytest.raises(ValidationError):
        NetflowConfig(symbol_list=["SOL"], data_source="unknown")
    with pytest.raises(ValidationError):
        NetflowConfig(symbol_list=["SOL"], history_days=1)
    with pytest.raises(ValidationError):
        NetflowConfig(symbol_list=["SOL"], update_interval_sec=0)


def test_config_token_contracts_map(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        token_contracts=" sol : 0xAbc , avax:0xDef, bad ",
    )
    assert cfg.token_contracts_map() == {
        "SOL": "0xAbc",
        "AVAX": "0xDef",
    }


def test_build_provider_selects_mock_by_default(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, data_source="auto", cryptoquant_api_key="")
    provider = build_provider(cfg)
    assert isinstance(provider, MockNetflowProvider)


# ============================== Провайдеры ==============================


def test_mock_provider_stable_within_bucket() -> None:
    provider = MockNetflowProvider(seed=1, clock=lambda: 600.0)
    first = provider.fetch_netflow("SOL", "1h")
    second = provider.fetch_netflow("SOL", "1h")
    assert first == second
    assert len(provider.fetch_history("SOL", "1h")) == 30


def test_cryptoquant_provider_parses_and_sorts() -> None:
    def fake_get(url: str, **kwargs: Any) -> dict[str, Any]:
        assert url.endswith("/sol/exchange-flows/netflow")
        assert kwargs["headers"]["Authorization"] == "Bearer key"
        return {
            "result": {
                "data": [
                    {"date": "2024-01-02", "netflow_total": 20.0},
                    {"date": "2024-01-01", "netflow_total": 10.0},
                    {"date": "2024-01-03", "netflow_total": 30.0},
                ],
            },
        }

    provider = CryptoQuantProvider(
        "key",
        get_json=fake_get,
        clock=lambda: 100.0,
    )
    assert provider.fetch_netflow("SOL", "1h") == 30.0
    assert provider.fetch_history("SOL", "1h") == [10.0, 20.0]


def test_cryptoquant_4h_aggregates_hourly() -> None:
    def fake_get(url: str, **kwargs: Any) -> dict[str, Any]:
        params = kwargs["params"]
        assert params["window"] == "hour"
        hourly = [
            {"date": f"2024-01-01T0{i}:00:00", "netflow_total": 1.0} for i in range(8)
        ]
        return {"result": {"data": list(reversed(hourly))}}

    provider = CryptoQuantProvider(
        "key",
        get_json=fake_get,
        clock=lambda: 100.0,
    )
    assert provider.fetch_netflow("SOL", "4h") == 4.0
    assert provider.fetch_history("SOL", "4h") == [4.0, 4.0, 4.0, 4.0]


def test_etherscan_provider_counts_inflow_and_outflow() -> None:
    # Ровно полночь UTC: последние 2 минуты ещё попадают во вчерашнюю корзину
    now = 1_700_006_400.0
    rows = [
        {
            "timeStamp": str(int(now - 60)),
            "from": "0xother",
            "to": "0xexchange",
            "value": str(5 * 10**18),
            "tokenDecimal": "18",
        },
        {
            "timeStamp": str(int(now - 120)),
            "from": "0xexchange",
            "to": "0xother",
            "value": str(2 * 10**18),
            "tokenDecimal": "18",
        },
        {
            "timeStamp": str(int(now - 31 * 86400)),
            "from": "0xother",
            "to": "0xexchange",
            "value": str(100 * 10**18),
            "tokenDecimal": "18",
        },
    ]

    def fake_get(url: str, **kwargs: Any) -> dict[str, Any]:
        return {"status": "1", "result": rows}

    provider = EtherscanNetflowProvider(
        "key",
        token_contracts={"SOL": "0xabc"},
        exchange_addresses=["0xExchange"],
        token_prices={"SOL": 10.0},
        get_json=fake_get,
        clock=lambda: now,
    )
    assert provider.fetch_netflow("SOL", "1h") == pytest.approx(30.0)
    history = provider.fetch_history("SOL", "1h")
    assert len(history) == 30
    assert sum(history) == pytest.approx(30.0)
