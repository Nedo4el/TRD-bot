"""Тесты мульти-роботов в дашборде: список монет и статус процессов."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dashboard import robots


def test_grid1_is_per_symbol_robot() -> None:
    assert robots.is_multi_symbol("robot_fast01") is True
    assert robots.is_multi_symbol("robot_tape") is True
    assert robots.is_multi_symbol("robot_grid1") is False


def test_available_robots_include_ui_robots() -> None:
    names = robots.get_available_robots()
    assert "robot_fast01" in names
    assert "robot_grid1" in names
    assert "robot_tape" in names


def test_multi_symbols_fall_back_to_env_list_when_absent(monkeypatch):
    # Робота нет в файле монет → мульти-робот берёт SYMBOL_LIST из .env.
    monkeypatch.setattr(
        robots.RobotCoins, "load",
        classmethod(lambda cls: robots.RobotCoins()),
    )
    monkeypatch.setattr(
        robots, "_env_symbol_list", lambda name: ["AVAXUSDT", "DOGEUSDT"],
    )

    assert robots.get_robot_symbols("robot_fast01") == ["AVAXUSDT", "DOGEUSDT"]
    # robot_grid1 не мульти-робот и без SYMBOL в .env — пусто.
    assert robots.get_robot_symbols("robot_grid1") == []


def test_explicit_empty_list_stays_empty(monkeypatch):
    # Явно пустой список в robot_coins.json авторитетен:
    # не восстанавливается из SYMBOL_LIST в .env (фикс возвращения монет).
    monkeypatch.setattr(
        robots.RobotCoins, "load",
        classmethod(
            lambda cls: robots.RobotCoins(robots={"robot_fast01": []})
        ),
    )
    monkeypatch.setattr(
        robots, "_env_symbol_list", lambda name: ["AVAXUSDT", "DOGEUSDT"],
    )

    assert robots.get_robot_symbols("robot_fast01") == []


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


def test_robot_env_created_from_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """При первом запуске робота `.env` создаётся из `.env.example`."""
    monkeypatch.setattr(robots, "PROJECT_ROOT", tmp_path)
    bot_dir = tmp_path / "robot_tape"
    bot_dir.mkdir()
    (bot_dir / ".env.example").write_text(
        "SYMBOL_LIST=SOLUSDT\nBYBIT_API_KEY=\n", encoding="utf-8"
    )

    robots._ensure_robot_env("robot_tape")

    env = bot_dir / ".env"
    assert env.exists()
    assert "SYMBOL_LIST=SOLUSDT" in env.read_text(encoding="utf-8")
    env.write_text("SYMBOL_LIST=ETHUSDT\n", encoding="utf-8")
    robots._ensure_robot_env("robot_tape")
    assert env.read_text(encoding="utf-8") == "SYMBOL_LIST=ETHUSDT\n"
