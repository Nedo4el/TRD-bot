"""Тесты вкладок новых сканеров: чтение JSONL-журналов и настройки `.env`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dashboard import alt_scanners, screener_settings


def _write_log(path: Path, rows: list[dict[str, Any]]) -> None:
    """Записать события в JSONL-файл (плюс битую строку)."""
    lines = ['{"event": "OTHER", "ts": "2026-12-18T09:00:00Z"}', "not json"]
    lines += [json.dumps(row, ensure_ascii=False) for row in rows]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "event", "field", "value"),
    [
        ("netflow", "NETFLOW_SIGNAL", "direction", "bullish"),
        ("sentiment", "SENTIMENT_SIGNAL", "divergence", "bearish"),
        ("orderbook", "SPOOFING_DETECTED", "action", "bullish_spoofing"),
        ("news", "NEWS_SIGNAL", "signal", "bullish"),
        ("algobigg", "WHALE_SIGNAL", "direction_hint", "long"),
    ],
)
def test_payload_filters_signals_from_scanner_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    event: str,
    field: str,
    value: str,
) -> None:
    """Журнал читается по пути из `.env`, в items только сигналы, новые сверху."""
    log = tmp_path / "logs" / f"{name}.jsonl"
    _write_log(
        log,
        [
            {
                "ts": "2026-12-18T10:00:00Z",
                "event": event,
                "symbol": "BTC",
                field: value,
            },
            {
                "ts": "2026-12-18T10:01:00Z",
                "event": event,
                "symbol": "ETH",
                field: value,
            },
        ],
    )
    scanner_dir = tmp_path / alt_scanners.SCANNERS[name]["dir"]
    scanner_dir.mkdir()
    (scanner_dir / ".env").write_text(f"LOG_FILE={log.as_posix()}\n", encoding="utf-8")
    monkeypatch.setattr(alt_scanners, "PROJECT_ROOT", tmp_path)

    data = alt_scanners.dashboard_payload(name)

    assert data["ok"] is True
    assert data["count"] == 2
    assert [item["symbol"] for item in data["items"]] == ["ETH", "BTC"]
    assert data["items"][0][field] == value
    assert data["last_event"] == "2026-12-18T10:01:00Z"
    assert data["exists"] is True


def test_payload_missing_log_is_empty_not_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Если журнала ещё нет — пустой ответ без падения."""
    monkeypatch.setattr(alt_scanners, "PROJECT_ROOT", tmp_path)

    data = alt_scanners.dashboard_payload("news")

    assert data["ok"] is True
    assert data["items"] == []
    assert data["exists"] is False


def test_unknown_scanner_raises_key_error() -> None:
    with pytest.raises(KeyError):
        alt_scanners.dashboard_payload("unknown")


def test_algobigg_signal_payload_splits_whale_and_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/api/signals/whale|bot`` отдают сигналы только своего типа."""
    log = tmp_path / "logs" / "algobigg.jsonl"
    _write_log(
        log,
        [
            {
                "ts": "2026-12-18T10:00:00Z",
                "event": "WHALE_SIGNAL",
                "type": "WHALE_ACTIVITY",
                "symbol": "SOLUSDT",
            },
            {
                "ts": "2026-12-18T10:01:00Z",
                "event": "BOT_SIGNAL",
                "type": "BOT_ACTIVITY",
                "symbol": "AVAXUSDT",
            },
            {
                "ts": "2026-12-18T10:02:00Z",
                "event": "BASIS_DIVERGENCE",
                "type": "BASIS_DIVERGENCE",
                "symbol": "SOLUSDT",
            },
            {
                "ts": "2026-12-18T10:03:00Z",
                "event": "FILTER_SKIP",
                "symbol": "SOLUSDT",
            },
        ],
    )
    scanner_dir = tmp_path / "scanner_algobigg"
    scanner_dir.mkdir()
    (scanner_dir / ".env").write_text(f"LOG_FILE={log.as_posix()}\n", encoding="utf-8")
    monkeypatch.setattr(alt_scanners, "PROJECT_ROOT", tmp_path)

    whale = alt_scanners.signal_payload("whale")
    bot = alt_scanners.signal_payload("bot")

    assert whale["ok"] is True
    assert whale["signal_type"] == "whale"
    assert whale["count"] == 2
    assert [item["event"] for item in whale["items"]] == [
        "BASIS_DIVERGENCE",
        "WHALE_SIGNAL",
    ]
    assert bot["ok"] is True
    assert bot["signal_type"] == "bot"
    assert bot["count"] == 1
    assert [item["symbol"] for item in bot["items"]] == ["AVAXUSDT"]
    assert alt_scanners.SCANNERS["algobigg"]["quote"] == "pair"
    with pytest.raises(KeyError):
        alt_scanners.signal_payload("unknown")


@pytest.mark.parametrize(
    ("name", "folder", "fraction_key", "pct_input", "expected"),
    [
        ("netflow", "scanner_netflow", None, None, None),
        ("sentiment", "scanner_sentiment", None, None, None),
        ("orderbook", "scanner_orderbook", "LARGE_ORDER_PCT", "7.5", "0.075"),
        ("news", "scanner_news", None, None, None),
        ("tape", "robot_tape", "STOP_PCT", "0.5", "0.005"),
        ("algobigg", "scanner_algobigg", "WHALE_OI_CHANGE_PCT", "0.5", "0.005"),
    ],
)
def test_new_scanner_settings_write_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    folder: str,
    fraction_key: str | None,
    pct_input: str | None,
    expected: str | None,
) -> None:
    """Поля новых сканеров/робота читаются и пишутся в свой `.env`."""
    env_dir = tmp_path / folder
    env_dir.mkdir()
    monkeypatch.setattr(screener_settings, "PROJECT_ROOT", tmp_path)

    fields = screener_settings.fields_for(name)
    assert fields
    symbol = "SOL" if fields[0].kind == "names" else "SOLUSDT"
    body: dict[str, Any] = {fields[0].key: symbol}
    if fraction_key is not None:
        body[fraction_key] = pct_input

    saved = screener_settings.write_settings(name, body)

    assert saved[fields[0].key] == symbol
    if fraction_key is not None:
        assert saved[fraction_key] == expected
        text = (env_dir / ".env").read_text(encoding="utf-8")
        assert f"{fraction_key}={expected}" in text
        values = screener_settings.read_settings(name)
        assert values[fraction_key] == expected


def test_tape_fields_do_not_expose_secrets() -> None:
    keys = {field.key for field in screener_settings.fields_for("tape") or ()}
    assert "BYBIT_API_KEY" not in keys
    assert "BYBIT_API_SECRET" not in keys
    assert {"SYMBOL_LIST", "STOP_PCT", "TAKE_PCT", "DRY_RUN"} <= keys


def test_scanner_fields_do_not_expose_api_keys() -> None:
    netflow_keys = {
        field.key for field in screener_settings.fields_for("netflow") or ()
    }
    assert "CRYPTOQUANT_API_KEY" not in netflow_keys
    assert "ETHERSCAN_API_KEY" not in netflow_keys
    assert {"NETFLOW_WINDOWS", "Z_SCORE_THRESHOLD"} <= netflow_keys


def test_ensure_env_created_from_example_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Первый запуск сам создаёт `.env` из примера и не перезаписывает его."""
    monkeypatch.setattr(screener_settings, "PROJECT_ROOT", tmp_path)
    bot_dir = tmp_path / "scanner_news"
    bot_dir.mkdir()
    (bot_dir / ".env.example").write_text(
        "# пример\nSYMBOL_LIST=SOL,AVAX\nBYBIT_API_KEY=\n",
        encoding="utf-8",
    )

    assert screener_settings.ensure_env_file("news") is True
    env_path = bot_dir / ".env"
    assert env_path.exists()
    assert "SYMBOL_LIST=SOL,AVAX" in env_path.read_text(encoding="utf-8")
    env_path.write_text("SYMBOL_LIST=BTC\n", encoding="utf-8")

    assert screener_settings.ensure_env_file("news") is False
    assert env_path.read_text(encoding="utf-8") == "SYMBOL_LIST=BTC\n"


def test_change_symbols_normalizes_coin_and_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Монеты сканера: coin-сканер хранит тикер без USDT, pair — пару."""
    monkeypatch.setattr(alt_scanners, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(screener_settings, "PROJECT_ROOT", tmp_path)
    (tmp_path / "scanner_netflow").mkdir()
    (tmp_path / "scanner_netflow" / ".env").write_text(
        "SYMBOL_LIST=SOL\n", encoding="utf-8"
    )
    (tmp_path / "scanner_orderbook").mkdir()
    (tmp_path / "scanner_orderbook" / ".env").write_text(
        "SYMBOL_LIST=SOLUSDT\n", encoding="utf-8"
    )

    coins = alt_scanners.change_symbols(
        "netflow", {"add": ["BTCUSDT", "ETH"], "remove": ["SOLUSDT"]}
    )
    pairs = alt_scanners.change_symbols("orderbook", {"add": ["avaxusdt"]})

    assert coins == ["BTC", "ETH"]
    assert pairs == ["SOLUSDT", "AVAXUSDT"]
    assert alt_scanners.symbols("netflow") == ["BTC", "ETH"]
    assert alt_scanners.symbols("orderbook") == ["SOLUSDT", "AVAXUSDT"]
    assert "SYMBOL_LIST=BTC,ETH" in (tmp_path / "scanner_netflow" / ".env").read_text(
        encoding="utf-8"
    )


def test_start_and_stop_scanner_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сканер запускается фоновым процессом и останавливается по pid-файлу."""
    monkeypatch.setattr(alt_scanners, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(screener_settings, "PROJECT_ROOT", tmp_path)
    bot_dir = tmp_path / "scanner_orderbook"
    bot_dir.mkdir()
    (bot_dir / ".env.example").write_text("SYMBOL_LIST=SOLUSDT\n", encoding="utf-8")
    alive = {"value": True, "kill": None}

    class FakeProc:
        pid = 4321

    def fake_popen(*args: Any, **kwargs: Any) -> FakeProc:
        return FakeProc()

    def fake_kill(pid: int, sig: int) -> None:
        alive["value"] = False
        alive["kill"] = (pid, sig)

    monkeypatch.setattr(alt_scanners.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(alt_scanners.robots, "is_running", lambda pid: alive["value"])
    monkeypatch.setattr(alt_scanners.os, "kill", fake_kill)

    ok, message = alt_scanners.start_scanner("orderbook")
    assert ok is True
    assert "4321" in message
    assert (bot_dir / ".env").exists()
    assert alt_scanners.status("orderbook") == {"running": True, "pid": 4321}

    ok, message = alt_scanners.stop_scanner("orderbook")
    assert ok is True
    assert "остановлен" in message
    assert alive["kill"][0] == 4321
    assert alt_scanners.status("orderbook") == {"running": False, "pid": None}


def test_run_once_rejected_for_orderbook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """У orderbook нет режима --once — подсказка запустить постоянно."""
    monkeypatch.setattr(alt_scanners, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(screener_settings, "PROJECT_ROOT", tmp_path)
    (tmp_path / "scanner_orderbook").mkdir()

    ok, message = alt_scanners.run_once_scanner("orderbook")

    assert ok is False
    assert "Запустить" in message
