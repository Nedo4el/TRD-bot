"""Тесты единого автоскана вкладок скринеров."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dashboard import auto_scan as auto_scan_module
from dashboard import impulse_mode as impulse_module
from dashboard import scan_mode as scan_mode_module
from dashboard import scheduler as scheduler_module
from dashboard import store as store_module
from dashboard.auto_scan import AutoScanConfig, AutoScanSettings
from dashboard.config import DashboardConfig, ScreenerSpec
from dashboard.models import Signal
from dashboard.scheduler import Scheduler
from dashboard.store import SignalStore

TREND = ScreenerSpec(
    name="trend",
    title="Тренд EMA/ADX",
    dir_name="bot_screener_trend",
    interval_sec=300,
    max_symbols=40,
)


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(auto_scan_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auto_scan_module, "AUTO_SCAN_FILE", tmp_path / "auto_scan.json")
    monkeypatch.setattr(scan_mode_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(scan_mode_module, "SCAN_MODE_FILE", tmp_path / "scan_mode.json")
    monkeypatch.setattr(impulse_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        impulse_module, "IMPULSE_MODE_FILE", tmp_path / "impulse_mode.json"
    )
    return tmp_path / "auto_scan.json"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SignalStore:
    monkeypatch.setattr(store_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store_module, "STATE_FILE", tmp_path / "latest.json")
    return SignalStore([TREND])


class FakeClock:
    """Ручные часы: таймер автоскана проверяется без реальных задержек."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def _wait_until(predicate: Any, timeout: float = 2.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=timeout)


def test_auto_scan_defaults_all_manual(files: Path) -> None:
    AutoScanConfig.defaults().save()

    loaded = AutoScanConfig.load()
    assert loaded.get("trend") == AutoScanSettings()
    assert loaded.get("yrovni").mode == "manual"
    # «Импульс» больше не подхватывает авто из legacy-файла при старте.
    assert loaded.get("impulse").mode == "manual"
    assert loaded.get("impulse").interval_sec == 600


def test_auto_scan_round_trip_and_validation(files: Path) -> None:
    config = AutoScanConfig.load()
    config.set("trend", AutoScanSettings(mode="auto", interval_sec=1800))
    config.save()

    stored = AutoScanConfig.load().get("trend")
    assert stored == AutoScanSettings(mode="auto", interval_sec=1800)
    assert AutoScanSettings.from_dict({"mode": "turbo"}).mode == "manual"
    assert AutoScanSettings.from_dict({"interval_sec": 15}).interval_sec == 600


def test_auto_scan_api_round_trip(files: Path) -> None:
    from dashboard.server import api_auto_scan_get, api_auto_scan_post

    async def run() -> None:
        get_request: Any = SimpleNamespace()
        current_response: Any = await api_auto_scan_get(get_request)
        assert current_response.status_code == 200
        assert b"trend" in current_response.body

        async def auto_json() -> dict[str, Any]:
            return {"screener": "trend", "enabled": True, "interval_sec": 1800}

        post_request: Any = SimpleNamespace(json=auto_json)
        posted_response: Any = await api_auto_scan_post(post_request)
        assert posted_response.status_code == 200
        assert b'"mode":"auto"' in posted_response.body

        stored_response: Any = await api_auto_scan_get(get_request)
        assert b'"interval_sec":1800' in stored_response.body

    asyncio.run(run())


def test_auto_scan_loop_scans_by_interval(
    store: SignalStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    scans: list[float] = []
    second_scan = asyncio.Event()

    async def fake_scan(spec: ScreenerSpec) -> list[Signal]:
        scans.append(clock.now)
        if len(scans) == 2:
            second_scan.set()
        return []

    monkeypatch.setitem(scheduler_module.ADAPTERS, "trend", fake_scan)
    config = AutoScanConfig()
    config.set("trend", AutoScanSettings(mode="auto", interval_sec=600))
    scheduler = Scheduler(
        [TREND],
        store,
        DashboardConfig(enabled=("trend",)),
        poll_sec=0.01,
        clock=clock,
        auto_scan_loader=lambda: config,
    )

    async def run() -> list[float]:
        scheduler.start()
        try:
            await _wait_until(lambda: len(scans) == 1)
            clock.advance(599)
            await asyncio.sleep(0.05)
            assert len(scans) == 1, "скан раньше интервала"
            clock.advance(2)
            await asyncio.wait_for(second_scan.wait(), timeout=2)
        finally:
            await scheduler.stop()
        return scans

    assert asyncio.run(run()) == [1000.0, 1601.0]


def test_clear_screener_touches_only_its_signals(store: SignalStore) -> None:
    from dashboard.models import make_signal

    signal = make_signal(screener="trend", title="Тренд", symbol="BTCUSDT")
    store.set_result("trend", [signal], 1.0, "")
    assert store.clear_screener("trend") == 1
    assert store.snapshot()["total_signals"] == 0
