"""Тесты редактирования `.env`-настроек скринеров."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dashboard import screener_settings as module


def _env_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setattr(module, "PROJECT_ROOT", tmp_path)
    bot_dir = tmp_path / "bot_screener_trend"
    bot_dir.mkdir()
    env = bot_dir / ".env"
    env.write_text(
        "# комментарий\n"
        "TIMEFRAME=5\n"
        "MAX_PRICE=0.0                # без лимита\n"
        "ADX_THRESHOLD=26\n",
        encoding="utf-8",
    )
    return bot_dir, env


def test_read_settings_falls_back_to_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env_dir(tmp_path, monkeypatch)

    values = module.read_settings("trend")

    assert values["TIMEFRAME"] == "5"
    assert values["ADX_THRESHOLD"] == "26"
    assert values["EMA_FAST"] == "23"
    assert values["MIN_TURNOVER_24H"] == "30000000"


def test_write_settings_updates_keys_and_keeps_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, env_path = _env_dir(tmp_path, monkeypatch)

    saved = module.write_settings(
        "trend",
        {
            "TIMEFRAME": "15",
            "ADX_THRESHOLD": "31.5",
            "EXCLUDE_SYMBOLS": "btcusdt, ethusdt",
            "EMA_FAST": "20",
        },
    )

    text = env_path.read_text(encoding="utf-8")
    assert saved["TIMEFRAME"] == "15"
    assert "TIMEFRAME=15" in text
    assert "# комментарий" in text
    assert "MAX_PRICE=0.0                # без лимита" in text
    assert "ADX_THRESHOLD=31.5" in text
    assert "EXCLUDE_SYMBOLS=BTCUSDT,ETHUSDT" in text
    assert "EMA_FAST=20" in text


def test_write_settings_clamps_and_rejects_bad_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env_dir(tmp_path, monkeypatch)

    saved = module.write_settings("trend", {"ADX_THRESHOLD": "500", "EMA_FAST": 1})
    assert saved["ADX_THRESHOLD"] == "100"
    assert saved["EMA_FAST"] == "2"

    with pytest.raises(ValueError):
        module.write_settings("trend", {"EXCLUDE_SYMBOLS": "BTC USDT"})


def test_screener_settings_api_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _env_dir(tmp_path, monkeypatch)
    from dashboard.server import (
        api_screener_settings_get,
        api_screener_settings_post,
    )

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        get_request: Any = SimpleNamespace(path_params={"name": "trend"})
        current_response: Any = await api_screener_settings_get(get_request)
        current = json.loads(current_response.body)

        async def body_json() -> dict[str, Any]:
            return {"TIMEFRAME": "30", "EMA_SLOW": 60}

        post_request: Any = SimpleNamespace(
            path_params={"name": "trend"}, json=body_json
        )
        posted_response: Any = await api_screener_settings_post(post_request)
        return current, json.loads(posted_response.body)

    current, posted = asyncio.run(run())

    assert current["ok"] is True
    assert current["screener"] == "trend"
    assert any(field["key"] == "TIMEFRAME" for field in current["fields"])
    assert posted["ok"] is True
    assert posted["saved"] == {"TIMEFRAME": "30", "EMA_SLOW": "60"}
    assert module.read_settings("trend")["TIMEFRAME"] == "30"
