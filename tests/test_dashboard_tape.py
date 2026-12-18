"""Тесты панели TapeScalper: сделки из JSONL и state-файл."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dashboard import tape


def _closed(
    symbol: str,
    pnl: float,
    *,
    reason: str = "take",
    side: str | None = None,
) -> dict[str, Any]:
    """Событие закрытия позиции в формате jsonl-журнала robot_tape."""
    row: dict[str, Any] = {
        "ts": "2026-12-18T10:00:00Z",
        "event": "POSITION_CLOSED",
        "symbol": symbol,
        "reason": reason,
        "entry": 100.0,
        "exit": 101.0,
        "pnl_pct": 1.0,
        "pnl_usd": pnl,
        "costs_usd": 0.12,
    }
    if side:
        row["side"] = side
    return row


def test_trades_restore_side_from_opened_event() -> None:
    events = [
        {
            "ts": "2026-12-18T09:59:00Z",
            "event": "POSITION_OPENED",
            "symbol": "SOLUSDT",
            "side": "long",
        },
        _closed("SOLUSDT", 1.5),
    ]

    rows = tape.trades(events)

    assert len(rows) == 1
    assert rows[0]["side"] == "long"
    assert rows[0]["pnl_usd"] == 1.5


def test_summary_counts_and_streaks() -> None:
    events = [
        _closed("SOLUSDT", 2.0, side="long"),
        _closed("SOLUSDT", 1.0, side="long"),
        _closed("DOGEUSDT", -1.5, reason="stop", side="short"),
        _closed("SOLUSDT", -0.5, reason="trail", side="long"),
        _closed("DOGEUSDT", 3.0, side="short"),
    ]

    summary = tape.build_summary(events)

    assert summary["trades"] == 5
    assert summary["wins"] == 3
    assert summary["losses"] == 2
    assert summary["winrate"] == 60.0
    assert summary["net_pnl"] == pytest.approx(4.0)
    assert summary["max_win_streak"] == 2
    assert summary["max_loss_streak"] == 2
    assert summary["current_streak"] == 1
    assert summary["profit_factor"] == pytest.approx(6.0 / 2.0)
    assert summary["costs"] == pytest.approx(0.6)
    assert summary["reasons"] == {"take": 3, "stop": 1, "trail": 1}
    assert summary["by_symbol"][0]["symbol"] in {"SOLUSDT", "DOGEUSDT"}


def test_dashboard_payload_reads_log_and_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = tmp_path / "tape.jsonl"
    journal.write_text(
        "\n".join(
            [
                json.dumps(_closed("SOLUSDT", 1.0, side="long")),
                "not json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    state_file = tmp_path / "tape_state.json"
    state_file.write_text(
        json.dumps(
            {
                "state": {
                    "trades_today": 1,
                    "daily_pnl": 1.0,
                    "halted": False,
                    "halt_reason": "",
                    "cooldown_until": {"SOLUSDT": 1.0},
                },
                "position": {
                    "symbol": "SOLUSDT",
                    "side": "long",
                    "entry": 100.0,
                    "qty": 1.0,
                    "peak": 101.0,
                    "stop_price": 99.0,
                    "take_price": 102.0,
                    "trail_stop": 100.5,
                    "trail_active": True,
                },
            }
        ),
        encoding="utf-8",
    )
    bot_dir = tmp_path / "robot_tape"
    bot_dir.mkdir()
    (bot_dir / ".env").write_text(
        f"LOG_FILE={journal.as_posix()}\nSTATE_FILE={state_file.as_posix()}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(tape, "BOT_DIR", bot_dir)

    data = tape.dashboard_payload()

    assert data["ok"] is True
    assert data["summary"]["trades"] == 1
    assert data["trades"][0]["symbol"] == "SOLUSDT"
    assert data["position"]["side"] == "long"
    assert data["position"]["trail_active"] is True
    assert data["position"]["stop"] == 99.0
    assert data["state"]["trades_today"] == 1
