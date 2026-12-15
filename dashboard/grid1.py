"""Дашборд GRID1: состояние сетки, ордера и последние события.

Читает ``data/grid1_state.json`` и ``logs/grid.jsonl`` робота (пути из
``robot_grid1/.env``). Переключение режима — через control-файл, который
бот проверяет каждый тик.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from dashboard.config import PROJECT_ROOT

BOT_DIR = PROJECT_ROOT / "robot_grid1"

MAX_EVENTS = 5_000
MAX_RECENT = 25
MODES = ("long", "short", "neutral")


def _bot_env() -> dict[str, str]:
    """Значения .env робота (без изменения os.environ)."""
    try:
        raw = dotenv_values(BOT_DIR / ".env")
    except OSError:
        return {}
    return {key: value for key, value in raw.items() if value is not None}


def _path(key: str, default: str) -> Path:
    rel = _bot_env().get(key) or default
    path = Path(rel)
    return path if path.is_absolute() else PROJECT_ROOT / path


def load_state() -> dict[str, Any]:
    """Снимок состояния сетки (пусто, если робот ещё не запускался)."""
    path = _path("STATE_FILE", "data/grid1_state.json")
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def load_events(limit: int = MAX_EVENTS) -> list[dict[str, Any]]:
    """Последние события журнала (битые строки пропускаются)."""
    path = _path("JSONL_FILE", "logs/grid.jsonl")
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for line in lines[-limit:]:
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def _round_trips(events: list[dict[str, Any]]) -> tuple[int, float, float]:
    """(число кругов, сумма прибыли, winrate) по журналу."""
    profits = [
        float(event.get("profit_usd") or 0)
        for event in events
        if event.get("event") == "ROUND_TRIP_COMPLETED"
    ]
    if not profits:
        return 0, 0.0, 0.0
    wins = len([value for value in profits if value > 0])
    return len(profits), round(sum(profits), 4), round(wins / len(profits) * 100, 1)


def dashboard_payload(
    state: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Данные для GET /api/grid1."""
    grid = load_state() if state is None else state
    items = load_events() if events is None else events

    ledger = grid.get("ledger") or {}
    round_trips, profit_usd, winrate = _round_trips(items)
    lower = float(grid.get("lower") or 0)
    upper = float(grid.get("upper") or 0)
    stop_pct = float(grid.get("stop_loss_pct") or 0)
    summary = {
        "mode": grid.get("mode", ""),
        "symbol": grid.get("symbol", ""),
        "price": grid.get("price"),
        "lower": round(lower, 10),
        "upper": round(upper, 10),
        "levels": len(grid.get("levels") or []),
        "pending_orders": len(grid.get("pending") or []),
        "net_qty": ledger.get("qty", 0.0),
        "avg_price": ledger.get("avg_price", 0.0),
        "realized_usd": round(float(ledger.get("realized_usd") or 0), 4),
        "fees_usd": round(float(ledger.get("fees_usd") or 0), 4),
        "round_trips": round_trips,
        "profit_usd": profit_usd,
        "winrate": winrate,
        "halted": bool(grid.get("halted")),
        "dry_run": bool(grid.get("dry_run", True)),
        "order_size_usd": grid.get("order_size_usd"),
        "total_investment_usd": grid.get("total_investment_usd"),
        "stop_long": round(lower * (1 - stop_pct), 10) if lower else None,
        "stop_short": round(upper * (1 + stop_pct), 10) if upper else None,
        "updated_at": grid.get("updated_at", ""),
    }
    return {
        "ok": True,
        "summary": summary,
        "grid": {
            "levels": grid.get("levels") or [],
            "pending": grid.get("pending") or [],
        },
        "events": list(reversed(items[-MAX_RECENT:])),
    }


def _stamp() -> str:
    return (
        datetime.now(tz=UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def set_mode(mode: str, close: bool | None = None) -> dict[str, Any]:
    """Положить команду смены режима в control-файл робота."""
    value = mode.strip().lower()
    if value not in MODES:
        raise ValueError("режим должен быть long, short или neutral")
    path = _path("CONTROL_FILE", "data/grid1_control.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"mode": value, "ts": _stamp()}
    if close is not None:
        payload["close"] = bool(close)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return {"ok": True, "mode": value, "control_file": str(path)}
