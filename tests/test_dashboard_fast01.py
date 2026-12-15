"""Тесты панели Fast01: сводка по логу сделок и настройки `.env`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dashboard import fast01, screener_settings


def _closed(symbol: str, pnl: float, reason: str = "take") -> dict[str, Any]:
    """Событие закрытия сделки в формате jsonl-журнала."""
    return {
        "ts": "2026-12-14T10:00:00Z",
        "event": "POSITION_CLOSED",
        "symbol": symbol,
        "side": "long",
        "reason": reason,
        "entry": 100.0,
        "exit": 101.0,
        "pnl_pct": 1.0,
        "pnl_usd": pnl,
        "costs_usd": 0.12,
    }


def test_build_summary_counts_and_streaks() -> None:
    events = [
        _closed("SOLUSDT", 2.0),
        _closed("SOLUSDT", 1.0),
        _closed("DOGEUSDT", -1.5, reason="stop"),
        _closed("SOLUSDT", -0.5, reason="trail"),
        _closed("DOGEUSDT", 3.0),
    ]

    summary = fast01.build_summary(events)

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


def test_trades_ignore_open_events() -> None:
    events = [
        {"ts": "2026-12-14T10:00:00Z", "event": "POSITION_OPENED", "symbol": "SOLUSDT"},
        _closed("SOLUSDT", 1.0),
    ]

    rows = fast01.trades(events)

    assert len(rows) == 1
    assert rows[0]["pnl_usd"] == 1.0


def test_dashboard_payload_reads_jsonl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = tmp_path / "scalper.jsonl"
    journal.write_text(
        '{"event": "POSITION_CLOSED", "ts": "2026-12-14T10:00:00Z",'
        ' "symbol": "SOLUSDT", "pnl_usd": 1.0}\n'
        "not json\n",
        encoding="utf-8",
    )
    bot_dir = tmp_path / "robot_fast01"
    bot_dir.mkdir()
    (bot_dir / ".env").write_text(
        f"JSONL_FILE={journal.as_posix()}\nSTATE_FILE={tmp_path / 'state.json'}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(fast01, "BOT_DIR", bot_dir)

    data = fast01.dashboard_payload()

    assert data["ok"] is True
    assert data["summary"]["trades"] == 1
    assert data["trades"][0]["symbol"] == "SOLUSDT"
    assert data["position"] is None


def test_fast01_settings_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir = tmp_path / "robot_fast01"
    env_dir.mkdir()
    (env_dir / ".env").write_text("STOP_PCT=0.003\n# комментарий\n", encoding="utf-8")
    monkeypatch.setattr(screener_settings, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(screener_settings, "EXTRA_ENV_DIRS", {"fast01": "robot_fast01"})

    values = screener_settings.read_settings("fast01")
    assert values["STOP_PCT"] == "0.003"

    saved = screener_settings.write_settings(
        "fast01", {"STOP_PCT": "0.5", "PARTIAL_TAKE": False}
    )

    assert saved["STOP_PCT"] == "0.005"
    assert saved["PARTIAL_TAKE"] == "false"
    text = (env_dir / ".env").read_text(encoding="utf-8")
    assert "STOP_PCT=0.005" in text
    assert "# комментарий" in text

    fields = {
        field.key: field for field in screener_settings.fields_for("fast01") or ()
    }
    shown = fields["STOP_PCT"].to_dict("0.005")
    assert shown["value"] == "0.5"
    for toggle in (
        "RSI_FILTER",
        "ATR_FILTER",
        "SPREAD_FILTER",
        "VOLUME_FILTER",
        "VOLUME_24H_FILTER",
    ):
        assert fields[toggle].kind == "bool"
