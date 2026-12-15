"""Тесты мульти-роботов в дашборде: список монет и статус процессов."""

from __future__ import annotations

from typing import Any

import pytest

from dashboard import robots


def test_grid1_is_per_symbol_robot() -> None:
    assert robots.is_multi_symbol("robot_fast01") is True
    assert robots.is_multi_symbol("robot_grid1") is False


def test_available_robots_include_ui_robots() -> None:
    names = robots.get_available_robots()
    assert "robot_fast01" in names
    assert "robot_grid1" in names


def test_multi_symbols_fall_back_to_env_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(robots.RobotCoins, "symbols_for", lambda self, name: [])
    monkeypatch.setattr(
        robots,
        "_env_symbol_list",
        lambda name: ["AVAXUSDT", "DOGEUSDT"],
    )

    assert robots.get_robot_symbols("robot_fast01") == ["AVAXUSDT", "DOGEUSDT"]
    assert robots.get_robot_symbols("robot_grid1") == []


def test_multi_status_maps_every_symbol_to_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        robots, "get_robot_symbols", lambda name: ["AAAUSDT", "BBBUSDT"]
    )
    monkeypatch.setattr(robots, "_read_procs", lambda name: {robots.MULTI_KEY: 4321})
    monkeypatch.setattr(robots, "is_running", lambda pid: True)
    monkeypatch.setattr(robots, "_write_procs", lambda name, procs: None)
    monkeypatch.setattr(robots, "_write_legacy_pid", lambda name, procs: None)

    status: Any = robots.get_robot_status("robot_fast01")

    assert status.running is True
    assert status.pid == 4321
    assert status.symbol_pids == {"AAAUSDT": 4321, "BBBUSDT": 4321}
