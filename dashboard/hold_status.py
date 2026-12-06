"""Почему робот не входит в сделку: причина ожидания по каждой монете.

Дашборд показывает не только «робот работает», но и какой фильтр сейчас
не пропустил вход. Данные читаются из того, что роботы уже пишут на диск:

* ``robot_trend`` — ``data/trend_state_<SYMBOL>.json`` (``phase``,
  ``hold_reason``, ``pending``);
* ``robot_yrovni_D`` — state-файл позиции, последний POC-сигнал дашборда
  и последнее осмысленное событие JSONL-журнала (``SIGNAL_SKIPPED`` и т.п.);
* остальные роботы — общий фолбэк: state-файл и последняя строка лога.

Модуль только читает файлы, торговлю не трогает: его можно расширять новыми
роботами, добавляя функцию ``_<robot>_row``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dashboard.robots import PROJECT_ROOT, RobotStatus, get_robot_symbols

# События журнала, которые не объясняют ожидание входа.
_NOISE_ACTIONS = {"TICK_SNAPSHOT", "DAILY_SUMMARY", "ERROR"}

_YROVNI_SKIP_REASONS: dict[str, str] = {
    "low_confidence": "низкая уверенность сигнала",
    "max_concurrent": "лимит одновременных позиций",
    "kill_switch": "сработал kill-switch",
    "cooldown": "пауза после закрытия сделки",
    "min_notional": "ордер меньше минимального объёма биржи",
    "atr_too_high": "волатильность ATR выше лимита",
    "price_far_from_poc": "цена ушла далеко от POC",
    "funding_window": "близко время финансирования",
}


def _iso_from_ts(ts: float) -> str:
    """Unix-время -> ISO-8601 UTC."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path) -> dict[str, Any]:
    """Прочитать JSON-объект; пустой dict при любой ошибке."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _read_tail(path: Path, limit: int = 64_000) -> list[str]:
    """Последние строки файла (читаем хвост, а не весь лог)."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - limit))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = text.splitlines()
    if size > limit and lines:
        lines = lines[1:]  # первая строка обрезана
    return lines


def _last_event(path: Path) -> dict[str, Any] | None:
    """Последнее осмысленное событие JSONL-журнала робота."""
    for line in reversed(_read_tail(path)):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if str(event.get("action") or "") in _NOISE_ACTIONS:
            continue
        return event
    return None


def _fmt_pct(value: Any) -> str:
    """Доля (0.03) -> проценты («3.0%»)."""
    try:
        return f"{float(value) * 100:.2f}%"
    except (TypeError, ValueError):
        return "—"


def _yrovni_skip_text(reason: str, extra: dict[str, Any]) -> str:
    """Человеческая расшифровка причины пропуска сигнала."""
    label = _YROVNI_SKIP_REASONS.get(reason, reason or "отказ без причины")
    if reason == "low_confidence":
        return (
            f"{label}: {extra.get('confidence', '—')} "
            f"< {extra.get('min_confidence', '—')}"
        )
    if reason == "max_concurrent":
        return f"{label}: {extra.get('active', '—')}/{extra.get('max_concurrent', '—')}"
    if reason == "cooldown":
        return (
            f"{label}: {extra.get('since_exit_sec', '—')} с "
            f"< {extra.get('cooldown_sec', '—')} с"
        )
    if reason == "min_notional":
        return (
            f"{label}: ${extra.get('order_notional', '—')} "
            f"< ${extra.get('min_notional', '—')}"
        )
    if reason == "atr_too_high":
        return f"{label}: ATR {_fmt_pct(extra.get('atr_pct'))} > {_fmt_pct(extra.get('max_atr_pct'))}"
    if reason == "price_far_from_poc":
        return (
            f"{label}: {_fmt_pct(extra.get('distance_pct'))} от POC "
            f"> {_fmt_pct(extra.get('max_distance_pct'))}"
        )
    if reason == "funding_window":
        return f"{label}: окно {extra.get('window_sec', '—')} с до фандинга"
    return label


def _trend_row(
    symbol: str,
    status: RobotStatus,
) -> dict[str, Any]:
    """Строка статуса robot_trend по монете."""
    state_path = PROJECT_ROOT / "data" / f"trend_state_{symbol}.json"
    state = _read_json(state_path)
    log_path = PROJECT_ROOT / "logs" / f"trend_{symbol}.log"
    tail = _read_tail(log_path, limit=4_000)
    last_log = tail[-1].strip()[:200] if tail else ""

    phase = str(state.get("phase") or "IDLE")
    hold_reason = str(state.get("hold_reason") or "")
    position = state.get("position")
    pending = state.get("pending")

    if state.get("kill"):
        reason = "kill-switch активен — новые входы запрещены"
    elif position:
        reason = "позиция открыта — ждём SL/TP"
    elif pending:
        reason = "лимитка выставлена — ждём цену"
    elif hold_reason:
        reason = hold_reason
    else:
        reason = "нет свежих данных: робот ещё не считал индикаторы"

    updated = _iso_from_ts(state_path.stat().st_mtime) if state_path.is_file() else ""
    return {
        "symbol": symbol,
        "running": symbol in status.symbol_pids,
        "pid": status.symbol_pids.get(symbol),
        "phase": phase,
        "reason": reason,
        "detail": last_log,
        "updated_at": updated,
    }


def _yrovni_limits(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Незакрытые лимитки из state-файла позиции."""
    trade = state.get("trade") if isinstance(state.get("trade"), dict) else {}
    result: list[dict[str, Any]] = []
    for item in trade.get("limits") or []:
        if not isinstance(item, dict) or item.get("cancelled"):
            continue
        try:
            qty = float(item.get("qty") or 0.0)
            filled = float(item.get("filled_qty") or 0.0)
        except (TypeError, ValueError):
            continue
        if filled >= qty:
            continue
        try:
            price = float(item.get("price") or 0.0)
        except (TypeError, ValueError):
            price = 0.0
        result.append({"level": item.get("level"), "price": price, "qty": qty})
    return result


def _yrovni_row(
    symbol: str,
    status: RobotStatus,
    latest_signals: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Строка статуса robot_yrovni_D по монете."""
    state_path = PROJECT_ROOT / "data" / f"robot_yrovni_D_state_{symbol}.json"
    state = _read_json(state_path)
    position = (
        state.get("position") if isinstance(state.get("position"), dict) else None
    )
    limits = _yrovni_limits(state)

    log_path = PROJECT_ROOT / "logs" / f"strategy_{symbol}.jsonl"
    event = _last_event(log_path)
    event_at = str((event or {}).get("ts") or "")

    signal = latest_signals.get(symbol) or {}
    signal_state = str(signal.get("state") or "")

    detail = ""
    if event:
        action = str(event.get("action") or "")
        if action == "SIGNAL_SKIPPED":
            extra = event.get("extra") if isinstance(event.get("extra"), dict) else {}
            detail = _yrovni_skip_text(str(event.get("reason") or ""), extra)
        elif action == "SIGNAL_RECEIVED":
            detail = (
                f"сигнал {event.get('side_hint', '')} @ "
                f"{event.get('poc_price', '—')}, проверяем фильтры"
            )
        elif action == "LIMITS_PLACED":
            detail = "три лимитки выставлены"
        elif action in ("LIMITS_CANCELLED", "CANCEL_ALL"):
            detail = f"сетка снята: {event.get('reason') or 'без причины'}"
        elif action == "POSITION_CLOSED":
            detail = f"позиция закрыта: {event.get('reason') or '—'}"
        elif action == "STARTUP_DIAG":
            detail = "старт процесса, ждём POC-сигнал"
        else:
            detail = action

    if position:
        qty = position.get("qty")
        reason = f"позиция открыта (qty {qty})"
    elif limits:
        prices = ", ".join(str(item["price"]) for item in limits)
        reason = f"сетка выставлена ({len(limits)}) — ждём цену: {prices}"
    elif signal_state == "pending":
        reason = "POC-сигнал ждёт подтверждения в дашборде"
    elif signal_state == "active":
        action = str((event or {}).get("action") or "")
        if action == "SIGNAL_SKIPPED":
            skipped = str((event or {}).get("reason") or "")
            if skipped == "funding_window":
                reason = f"сигнал отложен: {detail} — повторим после фандинга"
            else:
                reason = f"сигнал пропущен: {detail} — ждём новый"
        elif signal.get("stale"):
            reason = "последний POC-сигнал устарел — новых нет"
        else:
            reason = "POC-сигнал активен, ордеров нет — ждём подход цены к уровню"
    elif signal_state == "expired":
        reason = "последний POC-сигнал истёк — новых нет"
    elif event:
        reason = detail or "ждём новый POC-сигнал"
    else:
        reason = "нет POC-сигнала и событий — робот только запустился"

    updated = event_at or (
        _iso_from_ts(state_path.stat().st_mtime) if state_path.is_file() else ""
    )
    return {
        "symbol": symbol,
        "running": symbol in status.symbol_pids,
        "pid": status.symbol_pids.get(symbol),
        "phase": signal_state or ("POSITION" if position else "IDLE"),
        "reason": reason,
        "detail": detail if detail != reason else "",
        "updated_at": updated,
    }


def _generic_row(symbol: str, status: RobotStatus, robot_name: str) -> dict[str, Any]:
    """Фолбэк для будущих роботов: state-файл + последняя строка лога."""
    state_path = PROJECT_ROOT / "data" / f"{robot_name}_state_{symbol}.json"
    state = _read_json(state_path)
    reason = str(state.get("hold_reason") or state.get("reason") or "")
    phase = str(state.get("phase") or "IDLE")
    if not reason:
        tail = _read_tail(
            PROJECT_ROOT / "logs" / f"{robot_name}_{symbol}.log", limit=4_000
        )
        reason = tail[-1].strip()[:200] if tail else ""
    return {
        "symbol": symbol,
        "running": symbol in status.symbol_pids,
        "pid": status.symbol_pids.get(symbol),
        "phase": phase,
        "reason": reason or "робот не сообщает причину ожидания",
        "detail": "",
        "updated_at": (
            _iso_from_ts(state_path.stat().st_mtime) if state_path.is_file() else ""
        ),
    }


_ROW_BUILDERS: dict[str, Callable[..., dict[str, Any]]] = {
    "robot_trend": _trend_row,
    "robot_yrovni_D": _yrovni_row,
}


def build_hold_status(
    robot_name: str,
    status: RobotStatus,
    latest_signals: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Собрать причины ожидания входа по всем монетам робота.

    Args:
        robot_name: Имя робота (``robot_trend``, ``robot_yrovni_D``, ...).
        status: Статус робота из ``dashboard.robots``.
        latest_signals: Последние POC-сигналы по монетам (для уровней).

    Returns:
        Словарь с полями ``ok``, ``robot``, ``running``, ``symbols`` и
        ``generated_at``; каждая строка — ``symbol``, ``running``, ``phase``,
        ``reason``, ``detail``, ``updated_at``.
    """
    symbols = get_robot_symbols(robot_name)
    builder = _ROW_BUILDERS.get(robot_name)
    rows: list[dict[str, Any]] = []
    for symbol in sorted(symbols):
        if builder is _yrovni_row:
            row = builder(symbol, status, latest_signals or {})
        elif builder is not None:
            row = builder(symbol, status)
        else:
            row = _generic_row(symbol, status, robot_name)
        if not row["running"]:
            row["reason"] = "процесс по монете не запущен"
        rows.append(row)
    return {
        "ok": True,
        "robot": robot_name,
        "running": status.running,
        "symbols": rows,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
