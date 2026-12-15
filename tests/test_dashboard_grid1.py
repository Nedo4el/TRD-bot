"""Тесты панели GRID1: сводка по state/jsonl и команда смены режима."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dashboard import grid1


def _state(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "symbol": "SOLUSDT",
        "mode": "neutral",
        "lower": 40.0,
        "upper": 50.0,
        "levels": [41.0, 42.0, 43.0, 44.0, 45.0],
        "price": 45.0,
        "stop_loss_pct": 0.15,
        "dry_run": True,
        "halted": False,
        "pending": [
            {"side": "Buy", "level_idx": 0, "price": 41.0, "qty": 1.0},
            {"side": "Sell", "level_idx": 4, "price": 49.0, "qty": 1.0},
        ],
        "ledger": {
            "qty": 0.0,
            "avg_price": 0.0,
            "realized_usd": 1.25,
            "fees_usd": 0.1,
        },
        "updated_at": "2026-12-16T10:00:00Z",
    }
    return {**base, **overrides}


def _events() -> list[dict[str, Any]]:
    return [
        {"event": "GRID_STARTED", "ts": "2026-12-16T10:00:00Z"},
        {"event": "ROUND_TRIP_COMPLETED", "profit_usd": 0.4},
        {"event": "ROUND_TRIP_COMPLETED", "profit_usd": -0.1},
    ]


def test_payload_summary() -> None:
    payload = grid1.dashboard_payload(state=_state(), events=_events())
    summary = payload["summary"]

    assert payload["ok"] is True
    assert summary["mode"] == "neutral"
    assert summary["pending_orders"] == 2
    assert summary["round_trips"] == 2
    assert summary["profit_usd"] == pytest.approx(0.3)
    assert summary["winrate"] == 50.0
    assert summary["stop_long"] == pytest.approx(34.0)
    assert summary["stop_short"] == pytest.approx(57.5)
    assert payload["grid"]["levels"][0] == 41.0
    assert payload["events"][0]["event"] == "ROUND_TRIP_COMPLETED"


def test_payload_without_state() -> None:
    payload = grid1.dashboard_payload(state={}, events=[])

    assert payload["summary"]["pending_orders"] == 0
    assert payload["summary"]["round_trips"] == 0
    assert payload["grid"]["levels"] == []


def test_set_mode_writes_control_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_dir = tmp_path / "robot_grid1"
    bot_dir.mkdir()
    control = tmp_path / "grid1_control.json"
    (bot_dir / ".env").write_text(
        f"CONTROL_FILE={control.as_posix()}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(grid1, "BOT_DIR", bot_dir)

    result = grid1.set_mode("long", close=True)

    assert result["ok"] is True
    saved = json.loads(control.read_text(encoding="utf-8"))
    assert saved["mode"] == "long"
    assert saved["close"] is True


def test_set_mode_rejects_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_dir = tmp_path / "robot_grid1"
    bot_dir.mkdir()
    monkeypatch.setattr(grid1, "BOT_DIR", bot_dir)

    with pytest.raises(ValueError):
        grid1.set_mode("both")


def test_multi_states_aggregate_and_mode_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_dir = tmp_path / "robot_grid1"
    bot_dir.mkdir()
    state_base = tmp_path / "grid1_state.json"
    control_base = tmp_path / "grid1_control.json"
    (bot_dir / ".env").write_text(
        f"STATE_FILE={state_base.as_posix()}\nCONTROL_FILE={control_base.as_posix()}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(grid1, "BOT_DIR", bot_dir)

    for symbol, realized in (("AAAUSDT", 1.0), ("BBBUSDT", 2.0)):
        payload = _state(
            symbol=symbol,
            ledger={
                "qty": 0.0,
                "avg_price": 0.0,
                "realized_usd": realized,
                "fees_usd": 0.0,
            },
        )
        (tmp_path / f"grid1_state_{symbol}.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    data = grid1.dashboard_payload(events=[])

    assert {row["symbol"] for row in data["by_symbol"]} == {"AAAUSDT", "BBBUSDT"}
    assert data["summary"]["realized_usd"] == pytest.approx(3.0)
    assert data["summary"]["pending_orders"] == 4  # по 2 ордера в каждой сетке

    selected = grid1.dashboard_payload(events=[], symbol="BBBUSDT")
    assert selected["grid"]["symbol"] == "BBBUSDT"

    result = grid1.set_mode("short", close=False)
    assert result["targets"] == 2
    for symbol in ("AAAUSDT", "BBBUSDT"):
        saved = json.loads(
            (tmp_path / f"grid1_control_{symbol}.json").read_text(encoding="utf-8")
        )
        assert saved["mode"] == "short"
        assert saved["close"] is False
