"""Тесты вкладки «Почему ждёт»: расшифровка причин и сборка строк."""

from __future__ import annotations

import json
from pathlib import Path

from dashboard import hold_status
from dashboard.robots import RobotStatus


def test_yrovni_skip_text_translates_reasons() -> None:
    """Причина пропуска POC-сигнала превращается в понятный текст."""
    text = hold_status._yrovni_skip_text(
        "price_far_from_poc",
        {"distance_pct": 0.0503, "max_distance_pct": 0.03},
    )
    assert "далеко от POC" in text
    assert "5.03%" in text
    assert "3.00%" in text


def test_build_hold_status_generic_robot(tmp_path: Path, monkeypatch) -> None:
    """Фолбэк читает hold_reason из state-файла будущего робота."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "robot_future_state_BTCUSDT.json").write_text(
        json.dumps(
            {"phase": "IDLE", "hold_reason": "ждём условия"}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(hold_status, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(hold_status, "get_robot_symbols", lambda _name: ["BTCUSDT"])
    status = RobotStatus(
        name="robot_future",
        running=True,
        symbol_pids={"BTCUSDT": 123},
    )

    payload = hold_status.build_hold_status("robot_future", status)

    assert payload["ok"] is True
    assert payload["symbols"][0]["reason"] == "ждём условия"
    assert payload["symbols"][0]["running"] is True


def test_yrovni_funding_skip_says_retry(tmp_path: Path, monkeypatch) -> None:
    """Пропуск по фандингу показывается как «отложен — повторим», а не «ждёт сейчас»."""
    logs = tmp_path / "logs"
    logs.mkdir()
    event = {
        "ts": "2026-12-06T07:55:04+00:00",
        "action": "SIGNAL_SKIPPED",
        "reason": "funding_window",
        "extra": {"window_sec": 300.0, "next_funding_ts": 1796544000.0},
    }
    (logs / "strategy_BTCUSDT.jsonl").write_text(
        json.dumps(event, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(hold_status, "PROJECT_ROOT", tmp_path)
    status = RobotStatus(
        name="robot_yrovni_D", running=True, symbol_pids={"BTCUSDT": 1}
    )

    row = hold_status._yrovni_row("BTCUSDT", status, {"BTCUSDT": {"state": "active"}})

    assert row["reason"].startswith("сигнал отложен")
    assert "фандинг" in row["reason"]
    assert "повторим" in row["reason"]


def test_build_hold_status_marks_stopped_symbol(tmp_path: Path, monkeypatch) -> None:
    """Незапущенный процесс по монете объясняет отсутствие ордеров."""
    monkeypatch.setattr(hold_status, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(hold_status, "get_robot_symbols", lambda _name: ["ETHUSDT"])
    status = RobotStatus(name="robot_trend", running=False)

    payload = hold_status.build_hold_status("robot_trend", status)

    assert payload["symbols"][0]["reason"] == "процесс по монете не запущен"
