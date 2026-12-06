"""Тесты режима автоскана скринера «Импульс»: настройки, API, таймер."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dashboard import impulse_mode as impulse_module
from dashboard import scheduler as scheduler_module
from dashboard import store as store_module
from dashboard.config import DashboardConfig, ScreenerSpec
from dashboard.impulse_mode import INTERVALS, ImpulseModeSettings
from dashboard.models import Signal
from dashboard.scan_mode import ScanModeSettings
from dashboard.scheduler import Scheduler
from dashboard.store import SignalStore

IMPULSE = ScreenerSpec(
    name="impulse",
    title="Импульс",
    dir_name="bot_screener_impulse",
    interval_sec=60,
    max_symbols=60,
)


@pytest.fixture
def mode_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(impulse_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(impulse_module, "IMPULSE_MODE_FILE", tmp_path / "impulse_mode.json")
    return tmp_path / "impulse_mode.json"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SignalStore:
    monkeypatch.setattr(store_module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(store_module, "STATE_FILE", tmp_path / "latest.json")
    return SignalStore([IMPULSE])


class FakeClock:
    """Ручные часы: таймер автоскана проверяется без реальных задержек."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_missing_file_falls_back_to_manual_mode(mode_file: Path) -> None:
    settings = ImpulseModeSettings.load()

    assert settings.mode == "manual"
    assert settings.interval_sec in INTERVALS
    assert not mode_file.exists()


def test_broken_file_falls_back_to_manual_mode(mode_file: Path) -> None:
    mode_file.write_text("{not json", encoding="utf-8")

    assert ImpulseModeSettings.load() == ImpulseModeSettings()


def test_from_dict_rejects_unknown_mode_and_interval() -> None:
    settings = ImpulseModeSettings.from_dict({"mode": "turbo", "interval_sec": 15})

    assert settings.mode == "manual"
    assert settings.interval_sec == 600

    accepted = ImpulseModeSettings.from_dict({"mode": "AUTO", "interval_sec": 1800})
    assert accepted.mode == "auto"
    assert accepted.interval_sec == 1800


def test_save_round_trip(mode_file: Path) -> None:
    ImpulseModeSettings(mode="auto", interval_sec=60).save()

    raw = json.loads(mode_file.read_text(encoding="utf-8"))
    assert raw == {"mode": "auto", "interval_sec": 60}
    assert ImpulseModeSettings.load().to_dict() == raw


def test_impulse_mode_api_round_trip(mode_file: Path) -> None:
    from dashboard.server import api_impulse_mode_get, api_impulse_mode_post

    async def run() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        request: Any = SimpleNamespace()
        current_response: Any = await api_impulse_mode_get(request)
        current = json.loads(current_response.body)

        async def auto_json() -> dict[str, Any]:
            return {"mode": "auto", "interval_sec": 3600}

        post_request: Any = SimpleNamespace(json=auto_json)
        posted_response: Any = await api_impulse_mode_post(post_request)
        posted = json.loads(posted_response.body)
        stored_response: Any = await api_impulse_mode_get(request)
        stored = json.loads(stored_response.body)
        return current, posted, stored

    current, posted, stored = asyncio.run(run())

    assert current["ok"] is True
    assert current["mode"] == "manual"
    assert current["intervals"] == [60, 600, 1800, 3600]
    assert current["screener"] == "impulse"
    assert posted["mode"] == "auto"
    assert posted["interval_sec"] == 3600
    assert stored["mode"] == "auto"
    assert stored["interval_sec"] == 3600


def test_impulse_mode_api_rejects_non_object(mode_file: Path) -> None:
    from dashboard.server import api_impulse_mode_post

    async def bad_json() -> list[Any]:
        return []

    request: Any = SimpleNamespace(json=bad_json)
    response = asyncio.run(api_impulse_mode_post(request))

    assert response.status_code == 400


def test_impulse_auto_loop_scans_strictly_by_interval(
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

    monkeypatch.setitem(scheduler_module.ADAPTERS, "impulse", fake_scan)
    settings = ImpulseModeSettings(mode="auto", interval_sec=600)
    scheduler = Scheduler(
        [IMPULSE],
        store,
        DashboardConfig(enabled=("impulse",)),
        poll_sec=0.01,
        mode_loader=lambda: ScanModeSettings(mode="manual", interval_sec=600),
        impulse_mode_loader=lambda: settings,
        clock=clock,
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

    measured = asyncio.run(run())

    assert measured == [1000.0, 1601.0]


def test_impulse_manual_mode_ignores_elapsed_time(
    store: SignalStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    scans: list[int] = []
    settings = ImpulseModeSettings(mode="manual", interval_sec=60)

    async def fake_scan(spec: ScreenerSpec) -> list[Signal]:
        scans.append(1)
        return []

    monkeypatch.setitem(scheduler_module.ADAPTERS, "impulse", fake_scan)
    scheduler = Scheduler(
        [IMPULSE],
        store,
        DashboardConfig(enabled=("impulse",)),
        poll_sec=0.01,
        mode_loader=lambda: ScanModeSettings(mode="manual", interval_sec=600),
        impulse_mode_loader=lambda: settings,
        clock=clock,
    )

    async def run() -> None:
        scheduler.start()
        try:
            clock.advance(7200)
            await asyncio.sleep(0.05)
            assert scans == [], "ручной режим не должен сканировать сам"
            settings.mode = "auto"
            await _wait_until(lambda: len(scans) == 1)
        finally:
            await scheduler.stop()

    asyncio.run(run())

    assert len(scans) == 1


async def _wait_until(predicate: Any, timeout: float = 2.0) -> None:
    """Дождаться условия, не привязываясь к фиксированной задержке."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise TimeoutError("условие не выполнено за отведённое время")
        await asyncio.sleep(0.005)
