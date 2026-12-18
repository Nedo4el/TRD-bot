"""Логи новых сканеров для вкладок дашборда.

Сканеры ``scanner_netflow``, ``scanner_sentiment``, ``scanner_orderbook`` и
``scanner_news`` работают отдельными процессами и пишут сигналы в JSONL.
Модуль читает их журналы (путь из ``.env`` сканера) и отдаёт последние
события для вкладок дашборда. Ничего не запускает и не меняет.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from dashboard.config import PROJECT_ROOT

# Сколько строк журнала читать с конца и сколько событий отдавать в UI.
MAX_EVENTS = 20_000
MAX_ITEMS = 200

# name -> (папка, ключ .env с путём журнала, путь по умолчанию, события)
SCANNERS: dict[str, dict[str, Any]] = {
    "netflow": {
        "title": "NetflowScanner — потоки на/с биржи",
        "dir": "scanner_netflow",
        "default_log": "logs/netflow_scanner.jsonl",
        "events": ("NETFLOW_SIGNAL",),
    },
    "sentiment": {
        "title": "SentimentScanner — расхождение настроения и цены",
        "dir": "scanner_sentiment",
        "default_log": "logs/sentiment_scanner.jsonl",
        "events": ("SENTIMENT_SIGNAL",),
    },
    "orderbook": {
        "title": "OrderbookScanner — спуфинг в стакане",
        "dir": "scanner_orderbook",
        "default_log": "logs/orderbook_scanner.jsonl",
        "events": ("SPOOFING_DETECTED",),
    },
    "news": {
        "title": "NewsScanner — новости и сигналы",
        "dir": "scanner_news",
        "default_log": "logs/news_scanner.jsonl",
        "events": ("NEWS_SIGNAL", "NEWS_ALERT"),
    },
}

ALT_SCANNER_NAMES: tuple[str, ...] = tuple(SCANNERS)


def _env_values(name: str) -> dict[str, str]:
    """Значения ``.env`` сканера (без изменения окружения)."""
    spec = SCANNERS.get(name)
    if spec is None:
        return {}
    env_file = PROJECT_ROOT / spec["dir"] / ".env"
    try:
        raw = dotenv_values(env_file)
    except OSError:
        return {}
    return {key: str(value) for key, value in raw.items() if value is not None}


def log_path(name: str) -> Path:
    """Путь к JSONL-журналу сканера (из ``LOG_FILE`` или по умолчанию)."""
    spec = SCANNERS[name]
    rel = _env_values(name).get("LOG_FILE") or spec["default_log"]
    path = Path(rel)
    return path if path.is_absolute() else PROJECT_ROOT / path


def load_events(
    name: str,
    limit: int = MAX_EVENTS,
) -> list[dict[str, Any]]:
    """Прочитать последние события журнала (битые строки пропускаются)."""
    path = log_path(name)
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
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def filter_signals(
    name: str,
    events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Оставить только сигнальные события сканера (в порядке журнала)."""
    wanted = set(SCANNERS[name]["events"])
    return [event for event in events if event.get("event") in wanted]


def dashboard_payload(name: str) -> dict[str, Any]:
    """Данные для ``GET /api/scanners/{name}``."""
    if name not in SCANNERS:
        raise KeyError(name)
    path = log_path(name)
    events = load_events(name)
    signals = filter_signals(name, events)
    last_ts = ""
    if signals:
        last_ts = str(signals[-1].get("ts") or "")
    return {
        "ok": True,
        "scanner": name,
        "title": SCANNERS[name]["title"],
        "items": list(reversed(signals[-MAX_ITEMS:])),
        "count": len(signals),
        "last_event": last_ts,
        "exists": path.exists(),
        "path": str(path),
        "events_total": len(events),
    }
