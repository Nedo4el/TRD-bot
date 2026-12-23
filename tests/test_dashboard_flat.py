"""Тесты скринера flat: параметры robot_flat и нормализация сигнала."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.strategies import Signal as StrategySignal
from dashboard.config import ScreenerSpec


def _spec() -> ScreenerSpec:
    return ScreenerSpec(
        name="flat",
        title="Флэт POC/VA",
        dir_name="robot_flat",
        interval_sec=300,
        max_symbols=10,
    )


def _fake_env() -> object:
    class FakeEnv:
        def as_mapping(self) -> dict[str, str]:
            return {"TIMEFRAME": "5", "ADX_THRESHOLD": "30"}

        def string(self, key: str, default: str = "") -> str:
            return {"TIMEFRAME": "5"}.get(key, default)

        def integer(self, key: str, default: int) -> int:
            return default

        def number(self, key: str, default: float) -> float:
            return default

        def boolean(self, key: str, default: bool) -> bool:
            return default

        def names(self, key: str, default: tuple[str, ...] = ()) -> list[str]:
            return list(default)

    return FakeEnv()


class _FakeFetcher:
    async def get_filtered_symbols(
        self, min_turnover_24h: float, max_turnover_24h: float = 0
    ) -> list[tuple[str, float]]:
        return [("AAAUSDT", 50_000_000.0)]

    async def get_klines(
        self, symbol: str, interval: str, limit: int = 100
    ) -> list[dict]:
        return [
            {
                "open_time": i * 300_000,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 10.0,
            }
            for i in range(10)
        ]


def test_scan_flat_maps_strategy_entry_to_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Вход стратегии robot_flat превращается в сигнал «flat» для робота."""
    import dashboard.adapters as adapters_module
    import robot_flat.strategy as flat_strategy
    from dashboard.adapters import scan_flat

    class FakeStrategy:
        def __init__(self, params: object) -> None:
            self.params = params
            self._profile = SimpleNamespace(poc=100.0, val=97.0, vah=103.0)

        @property
        def profile(self) -> object:
            return self._profile

        def check_signal(self, candles: list) -> StrategySignal:
            # последняя (незакрытая) свеча не должна доходить до стратегии
            assert len(candles) == 9
            return StrategySignal(
                action="buy",
                entry_price=97.0,
                stop_loss=92.0,
                take_profit=100.0,
                take_profit2=103.0,
                reason="grid long",
            )

    monkeypatch.setattr(adapters_module, "_env", lambda spec: _fake_env())
    monkeypatch.setattr(
        adapters_module,
        "DashboardFetcher",
        lambda *args, **kwargs: _FakeFetcher(),
    )
    monkeypatch.setattr(flat_strategy, "FlatStrategy", FakeStrategy)

    signals = asyncio.run(scan_flat(_spec()))

    assert len(signals) == 1
    signal = signals[0]
    assert signal.screener == "flat"
    assert signal.symbol == "AAAUSDT"
    assert signal.side == "LONG"
    assert signal.price == 97.0
    assert signal.detail["poc"] == 100.0
    assert signal.detail["stop"] == 92.0


def test_scan_flat_skips_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Стратегия в hold — сигналов нет."""
    import dashboard.adapters as adapters_module
    import robot_flat.strategy as flat_strategy
    from dashboard.adapters import scan_flat

    class FakeStrategy:
        def __init__(self, params: object) -> None:
            self.params = params
            self._profile = None

        @property
        def profile(self) -> object:
            return None

        def check_signal(self, candles: list) -> StrategySignal:
            return StrategySignal(action="hold", reason="уровней не коснулись")

    monkeypatch.setattr(adapters_module, "_env", lambda spec: _fake_env())
    monkeypatch.setattr(
        adapters_module,
        "DashboardFetcher",
        lambda *args, **kwargs: _FakeFetcher(),
    )
    monkeypatch.setattr(flat_strategy, "FlatStrategy", FakeStrategy)

    assert asyncio.run(scan_flat(_spec())) == []
