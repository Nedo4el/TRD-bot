"""Дашборд GRID1: состояние сеток, ордера и последние события.

Робот может работать несколькими процессами (по одному на монету), поэтому
читаем все ``grid1_state_*.json`` и собираем сводку. Смена режима пишет
control-файл на каждую монету — процессы забирают его на следующем тике.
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


def _state_paths() -> list[Path]:
    """Базовый state-файл и state-файлы отдельных процессов (по монетам)."""
    base = _path("STATE_FILE", "data/grid1_state.json")
    paths = sorted(base.parent.glob(f"{base.stem}_*.json"))
    if base.exists():
        paths.append(base)
    return paths


def load_states() -> list[dict[str, Any]]:
    """Все снимки сетки (по одному на процесс), свежие первыми."""
    states: list[dict[str, Any]] = []
    for path in _state_paths():
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("symbol"):
            states.append(payload)
    states.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return states


def load_state() -> dict[str, Any]:
    """Снимок основной сетки (для совместимости; пусто, если не было запуска)."""
    states = load_states()
    return states[0] if states else {}


def load_events(limit: int = MAX_EVENTS) -> list[dict[str, Any]]:
    """События всех процессов GRID1 (базовый и пофайловые журналы)."""
    base = _path("JSONL_FILE", "logs/grid.jsonl")
    paths = sorted(base.parent.glob(f"{base.stem}_*.jsonl"))
    if base.exists():
        paths.append(base)
    events: list[dict[str, Any]] = []
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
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
    events.sort(key=lambda item: str(item.get("ts") or ""))
    return events[-limit:]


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


def _row(grid: dict[str, Any]) -> dict[str, Any]:
    """Строка по одной монете."""
    ledger = grid.get("ledger") or {}
    lower = float(grid.get("lower") or 0)
    upper = float(grid.get("upper") or 0)
    stop_pct = float(grid.get("stop_loss_pct") or 0)
    return {
        "symbol": grid.get("symbol", ""),
        "mode": grid.get("mode", ""),
        "price": grid.get("price"),
        "lower": round(lower, 10),
        "upper": round(upper, 10),
        "pending_orders": len(grid.get("pending") or []),
        "net_qty": ledger.get("qty", 0.0),
        "avg_price": ledger.get("avg_price", 0.0),
        "realized_usd": round(float(ledger.get("realized_usd") or 0), 4),
        "fees_usd": round(float(ledger.get("fees_usd") or 0), 4),
        "halted": bool(grid.get("halted")),
        "stop_long": round(lower * (1 - stop_pct), 10) if lower else None,
        "stop_short": round(upper * (1 + stop_pct), 10) if upper else None,
    }


def dashboard_payload(
    state: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
    symbol: str | None = None,
) -> dict[str, Any]:
    """Данные для GET /api/grid1 (все сетки + одна выбранная для таблицы)."""
    states = [state] if state is not None else load_states()
    if state == {}:
        states = []
    items = load_events() if events is None else events

    rows = [_row(grid) for grid in states if grid]
    primary = next(
        (grid for grid in states if str(grid.get("symbol")) == str(symbol)),
        states[0] if states else {},
    )
    round_trips, profit_usd, winrate = _round_trips(items)

    modes = {row["mode"] for row in rows if row["mode"]}
    summary = {
        "mode": modes.pop() if len(modes) == 1 else ("mixed" if modes else ""),
        "symbol": primary.get("symbol", ""),
        "symbols": [row["symbol"] for row in rows],
        "price": primary.get("price"),
        "lower": round(float(primary.get("lower") or 0), 10),
        "upper": round(float(primary.get("upper") or 0), 10),
        "levels": len(primary.get("levels") or []),
        "pending_orders": sum(row["pending_orders"] for row in rows),
        "net_qty": primary.get("ledger", {}).get("qty", 0.0),
        "avg_price": primary.get("ledger", {}).get("avg_price", 0.0),
        "realized_usd": round(sum(row["realized_usd"] for row in rows), 4),
        "fees_usd": round(sum(row["fees_usd"] for row in rows), 4),
        "round_trips": round_trips,
        "profit_usd": profit_usd,
        "winrate": winrate,
        "halted": any(row["halted"] for row in rows),
        "dry_run": bool(primary.get("dry_run", True)),
        "order_size_usd": primary.get("order_size_usd"),
        "total_investment_usd": primary.get("total_investment_usd"),
        "stop_long": round(
            float(primary.get("lower") or 0)
            * (1 - float(primary.get("stop_loss_pct") or 0)),
            10,
        )
        if primary.get("lower")
        else None,
        "stop_short": round(
            float(primary.get("upper") or 0)
            * (1 + float(primary.get("stop_loss_pct") or 0)),
            10,
        )
        if primary.get("upper")
        else None,
        "updated_at": max(
            (str(grid.get("updated_at") or "") for grid in states),
            default="",
        ),
    }
    return {
        "ok": True,
        "summary": summary,
        "by_symbol": rows,
        "grid": {
            "symbol": primary.get("symbol", ""),
            "levels": primary.get("levels") or [],
            "pending": primary.get("pending") or [],
        },
        "events": list(reversed(items[-MAX_RECENT:])),
    }


def _stamp() -> str:
    return (
        datetime.now(tz=UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def _control_paths() -> list[Path]:
    """Control-файлы: по одному на монету, иначе базовый."""
    base = _path("CONTROL_FILE", "data/grid1_control.json")
    symbols = [str(grid.get("symbol")) for grid in load_states() if grid.get("symbol")]
    if not symbols:
        try:
            from dashboard.robot_coins import RobotCoins

            symbols = RobotCoins.load().symbols_for("robot_grid1")
        except (OSError, ValueError):
            symbols = []
    if not symbols:
        return [base]
    return [base.with_name(f"{base.stem}_{symbol}{base.suffix}") for symbol in symbols]


def set_mode(mode: str, close: bool | None = None) -> dict[str, Any]:
    """Положить команду смены режима в control-файлы процессов GRID1."""
    value = mode.strip().lower()
    if value not in MODES:
        raise ValueError("режим должен быть long, short или neutral")
    payload: dict[str, Any] = {"mode": value, "ts": _stamp()}
    if close is not None:
        payload["close"] = bool(close)
    paths = _control_paths()
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    return {
        "ok": True,
        "mode": value,
        "control_file": str(paths[0]),
        "targets": len(paths),
    }
