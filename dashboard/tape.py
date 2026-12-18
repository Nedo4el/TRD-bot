"""Дашборд TapeScalper: журнал сделок, события и состояние робота.

Читает ``logs/tape_scalper.jsonl`` и ``data/tape_scalper_state.json`` (пути
из ``robot_tape/.env``). Ничего не запускает.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from dashboard.config import PROJECT_ROOT
from dashboard.robots import get_robot_status

BOT_DIR = PROJECT_ROOT / "robot_tape"
MSK = timezone(timedelta(hours=3))

MAX_EVENTS = 20_000
MAX_TRADES = 200
MAX_LOG_EVENTS = 100


def _bot_env() -> dict[str, str]:
    """Значения ``.env`` робота (без изменения окружения)."""
    try:
        raw = dotenv_values(BOT_DIR / ".env")
    except OSError:
        return {}
    return {key: str(value) for key, value in raw.items() if value is not None}


def _path_from_env(key: str, default: str) -> Path:
    """Относительный путь из ``.env`` → путь от корня проекта."""
    rel = _bot_env().get(key) or default
    path = Path(rel)
    return path if path.is_absolute() else PROJECT_ROOT / path


def jsonl_path() -> Path:
    """Путь к журналу событий робота."""
    return _path_from_env("LOG_FILE", "logs/tape_scalper.jsonl")


def state_path() -> Path:
    """Путь к state-файлу робота."""
    return _path_from_env("STATE_FILE", "data/tape_scalper_state.json")


def load_events(limit: int = MAX_EVENTS) -> list[dict[str, Any]]:
    """Прочитать последние события журнала (битые строки пропускаются)."""
    path = jsonl_path()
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


def _moscow_day(ts: str) -> str:
    """Дата по МСК из ISO-времени события (пусто, если не разобрать)."""
    try:
        moment = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(MSK).strftime("%Y-%m-%d")


def _streaks(results: list[bool]) -> tuple[int, int, int]:
    """(макс. серия побед, макс. серия поражений, текущая серия ±)."""
    max_win = max_loss = current = 0
    for won in results:
        if won:
            current = current + 1 if current > 0 else 1
            max_win = max(max_win, current)
        else:
            current = current - 1 if current < 0 else -1
            max_loss = max(max_loss, -current)
    return max_win, max_loss, current


def trades(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Закрытые сделки с восстановлением стороны из POSITION_OPENED."""
    rows: list[dict[str, Any]] = []
    open_sides: dict[str, str] = {}
    for event in events:
        kind = event.get("event")
        symbol = str(event.get("symbol") or "")
        if kind == "POSITION_OPENED":
            if symbol:
                open_sides[symbol] = str(event.get("side") or "")
            continue
        if kind != "POSITION_CLOSED":
            continue
        side = str(event.get("side") or open_sides.pop(symbol, ""))
        rows.append(
            {
                "ts": event.get("ts", ""),
                "symbol": symbol,
                "side": side,
                "reason": event.get("reason", ""),
                "entry": event.get("entry"),
                "exit": event.get("exit"),
                "pnl_pct": event.get("pnl_pct"),
                "pnl_usd": event.get("pnl_usd"),
                "costs_usd": event.get("costs_usd"),
            },
        )
    return rows


def _pnl_key(item: dict[str, Any]) -> float:
    """Ключ сортировки по PnL."""
    return float(item.get("pnl") or 0.0)


def build_summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Свести события в показатели для панели TapeScalper."""
    rows = trades(events)
    pnls = [float(row["pnl_usd"]) for row in rows if row["pnl_usd"] is not None]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    max_win, max_loss, current = _streaks([value > 0 for value in pnls])

    today = datetime.now(tz=MSK).strftime("%Y-%m-%d")
    today_rows = [row for row in rows if _moscow_day(str(row["ts"])) == today]
    today_pnl = sum(float(row["pnl_usd"]) for row in today_rows if row["pnl_usd"])

    by_symbol: dict[str, dict[str, float]] = {}
    for row in rows:
        symbol = str(row["symbol"])
        bucket = by_symbol.setdefault(symbol, {"trades": 0, "pnl": 0.0, "wins": 0})
        bucket["trades"] += 1
        pnl = float(row["pnl_usd"] or 0)
        bucket["pnl"] += pnl
        if pnl > 0:
            bucket["wins"] += 1
    symbols: list[dict[str, Any]] = [
        {
            "symbol": symbol,
            "trades": int(data["trades"]),
            "pnl": round(data["pnl"], 4),
            "winrate": round(data["wins"] / data["trades"] * 100, 1)
            if data["trades"]
            else 0.0,
        }
        for symbol, data in by_symbol.items()
    ]
    symbols.sort(key=_pnl_key, reverse=True)

    reasons = Counter(row["reason"] for row in rows)
    return {
        "trades": len(rows),
        "wins": len(wins),
        "losses": len(losses),
        "winrate": round(len(wins) / len(rows) * 100, 1) if rows else 0.0,
        "net_pnl": round(sum(pnls), 4),
        "avg_pnl": round(sum(pnls) / len(pnls), 4) if pnls else 0.0,
        "best": round(max(pnls), 4) if pnls else 0.0,
        "worst": round(min(pnls), 4) if pnls else 0.0,
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss else 0.0,
        "max_win_streak": max_win,
        "max_loss_streak": max_loss,
        "current_streak": current,
        "today_pnl": round(today_pnl, 4),
        "today_trades": len(today_rows),
        "costs": round(sum(float(row["costs_usd"] or 0) for row in rows), 4),
        "by_symbol": symbols,
        "reasons": dict(reasons),
        "last_event": str(events[-1].get("ts", "")) if events else "",
    }


def _load_state() -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Прочитать state-файл: (счётчики, открытая позиция)."""
    path = state_path()
    if not path.exists():
        return {}, None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}, None
    if not isinstance(payload, dict):
        return {}, None
    raw_state = payload.get("state")
    state = raw_state if isinstance(raw_state, dict) else {}
    raw_position = payload.get("position")
    if not isinstance(raw_position, dict):
        return state, None
    position = {
        "symbol": raw_position.get("symbol", ""),
        "side": raw_position.get("side", ""),
        "entry": raw_position.get("entry"),
        "qty": raw_position.get("qty"),
        "opened_at": raw_position.get("opened_at"),
        "peak": raw_position.get("peak"),
        "stop": raw_position.get("stop_price"),
        "take": raw_position.get("take_price"),
        "trail": raw_position.get("trail_stop"),
        "trail_active": bool(raw_position.get("trail_active", False)),
    }
    return state, position


def dashboard_payload(events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Данные для ``GET /api/tape``."""
    items = load_events() if events is None else events
    rows = trades(items)
    state, position = _load_state()
    robot = get_robot_status("robot_tape")
    return {
        "ok": True,
        "summary": build_summary(items),
        "trades": list(reversed(rows[-MAX_TRADES:])),
        "events": list(reversed(items[-MAX_LOG_EVENTS:])),
        "position": position,
        "state": state,
        "robot": {
            "name": robot.name,
            "running": robot.running,
            "pid": robot.pid,
        },
    }
