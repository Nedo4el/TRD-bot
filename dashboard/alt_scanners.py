"""Логи и управление новыми сканерами для вкладок дашборда.

Сканеры ``scanner_netflow``, ``scanner_sentiment``, ``scanner_orderbook`` и
``scanner_news`` работают отдельными процессами и пишут сигналы в JSONL.
Модуль читает их журналы (путь из ``.env`` сканера), запускает/останавливает
процессы по кнопкам дашборда и правит список монет ``SYMBOL_LIST``.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from dashboard import robots
from dashboard.config import PROJECT_ROOT
from dashboard.screener_settings import ensure_env_file, write_settings

# Сколько строк журнала читать с конца и сколько событий отдавать в UI.
MAX_EVENTS = 20_000
MAX_ITEMS = 200
MAX_SYMBOLS = 20
ONCE_TIMEOUT_SEC = 180.0
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,24}$")
_QUOTE_SUFFIXES = ("USDT", "USDC", "USD")
_STATE_LOCK = threading.Lock()

# name -> описание сканера (папка, модуль запуска, журнал, события, монеты).
SCANNERS: dict[str, dict[str, Any]] = {
    "netflow": {
        "title": "NetflowScanner — потоки на/с биржи",
        "dir": "scanner_netflow",
        "module": "scanner_netflow.main",
        "default_log": "logs/netflow_scanner.jsonl",
        "events": ("NETFLOW_SIGNAL",),
        "quote": "coin",
        "default_symbols": ("SOL", "AVAX", "LINK"),
        "once": True,
    },
    "sentiment": {
        "title": "SentimentScanner — расхождение настроения и цены",
        "dir": "scanner_sentiment",
        "module": "scanner_sentiment.main",
        "default_log": "logs/sentiment_scanner.jsonl",
        "events": ("SENTIMENT_SIGNAL",),
        "quote": "coin",
        "default_symbols": ("SOL", "AVAX", "LINK"),
        "once": True,
    },
    "orderbook": {
        "title": "OrderbookScanner — спуфинг в стакане",
        "dir": "scanner_orderbook",
        "module": "scanner_orderbook.main",
        "default_log": "logs/orderbook_scanner.jsonl",
        "events": ("SPOOFING_DETECTED",),
        "quote": "pair",
        "default_symbols": ("SOLUSDT", "AVAXUSDT"),
        "once": False,
    },
    "news": {
        "title": "NewsScanner — новости и сигналы",
        "dir": "scanner_news",
        "module": "scanner_news.main",
        "default_log": "logs/news_scanner.jsonl",
        "events": ("NEWS_SIGNAL", "NEWS_ALERT"),
        "quote": "coin",
        "default_symbols": ("SOL", "AVAX", "LINK"),
        "once": True,
    },
    "algobigg": {
        "title": "AlgoBiggScanner — киты и торговые роботы",
        "dir": "scanner_algobigg",
        "module": "scanner_algobigg.main",
        "default_log": "logs/activity_scanner.jsonl",
        "events": ("WHALE_SIGNAL", "BOT_SIGNAL", "BASIS_DIVERGENCE"),
        "quote": "pair",
        "default_symbols": (),
        "once": True,
    },
}

# Типы сигналов AlgoBiggScanner для GET /api/signals/whale|bot.
ALGOBIGG_SIGNAL_EVENTS: dict[str, tuple[str, ...]] = {
    "whale": ("WHALE_SIGNAL", "BASIS_DIVERGENCE"),
    "bot": ("BOT_SIGNAL",),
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


# ------------------------------- Монеты ------------------------------------


def normalize_symbol(raw: Any, quote: str = "pair") -> str:
    """Привести тикер к формату сканера (coin → без USDT, pair → пара)."""
    symbol = "".join(str(raw).split()).upper()
    if quote == "coin":
        for suffix in _QUOTE_SUFFIXES:
            if symbol.endswith(suffix) and len(symbol) > len(suffix):
                symbol = symbol[: -len(suffix)]
                break
    return symbol


def symbols(name: str) -> list[str]:
    """Текущий список монет сканера (``SYMBOL_LIST`` из ``.env``)."""
    spec = SCANNERS[name]
    raw = _env_values(name).get("SYMBOL_LIST")
    if raw is None:
        return list(spec["default_symbols"])
    return [item.strip().upper() for item in raw.split(",") if item.strip()]


def change_symbols(name: str, body: dict[str, Any]) -> list[str]:
    """Изменить список монет: ``symbols`` / ``add`` / ``remove``."""
    spec = SCANNERS[name]
    quote = str(spec["quote"])
    ensure_env_file(name)
    current = symbols(name)

    if "symbols" in body:
        raw_list = body.get("symbols")
        if not isinstance(raw_list, list):
            raise ValueError("symbols: список ожидается")
        wanted = [normalize_symbol(item, quote) for item in raw_list]
    else:
        add_raw = body.get("add") or []
        remove_raw = body.get("remove") or []
        if not isinstance(add_raw, list) or not isinstance(remove_raw, list):
            raise ValueError("add/remove: списки ожидаются")
        add = [normalize_symbol(item, quote) for item in add_raw]
        remove = {normalize_symbol(item, quote) for item in remove_raw}
        wanted = [item for item in current if item not in remove]
        for item in add:
            if item and item not in wanted:
                wanted.append(item)

    wanted = [item for item in wanted if item]
    bad = [item for item in wanted if not _SYMBOL_RE.match(item)]
    if bad:
        raise ValueError(f"неверные тикеры: {', '.join(bad)}")
    wanted = wanted[:MAX_SYMBOLS]
    write_settings(name, {"SYMBOL_LIST": ",".join(wanted)})
    return wanted


# --------------------------- Процесс сканера -------------------------------


def _pid_path(name: str) -> Path:
    return PROJECT_ROOT / "data" / f"alt_scanner_{name}.pid"


def _stderr_path(name: str) -> Path:
    return PROJECT_ROOT / "logs" / f"scanner_{name}.stderr.log"


def _read_pid(name: str) -> int:
    path = _pid_path(name)
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def status(name: str) -> dict[str, Any]:
    """Запущен ли процесс сканера: {"running": bool, "pid": int | None}."""
    if name not in SCANNERS:
        raise KeyError(name)
    pid = _read_pid(name)
    alive = bool(pid and robots.is_running(pid))
    if pid and not alive:
        _pid_path(name).unlink(missing_ok=True)
    return {"running": alive, "pid": pid if alive else None}


def start_scanner(name: str) -> tuple[bool, str]:
    """Запустить процесс сканера в фоне. Возвращает (успех, сообщение)."""
    if name not in SCANNERS:
        raise KeyError(name)
    spec = SCANNERS[name]
    ensure_env_file(name)
    with _STATE_LOCK:
        st = status(name)
        if st["running"]:
            return True, f"Сканер {name} уже работает"
        if not symbols(name):
            return False, "Список монет пуст — добавьте монеты кнопкой «＋ Монеты»"
        err_path = _stderr_path(name)
        err_path.parent.mkdir(parents=True, exist_ok=True)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            with err_path.open("ab") as stderr:
                proc = subprocess.Popen(
                    [sys.executable, "-m", str(spec["module"])],
                    cwd=str(PROJECT_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                    creationflags=flags,
                )
        except OSError as exc:
            return False, f"Ошибка запуска: {exc}"
        pid_path = _pid_path(name)
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(str(proc.pid), encoding="utf-8")
    return True, f"Сканер запущен: {spec['title']} (pid {proc.pid})"


def stop_scanner(name: str) -> tuple[bool, str]:
    """Остановить процесс сканера. Возвращает (успех, сообщение)."""
    if name not in SCANNERS:
        raise KeyError(name)
    with _STATE_LOCK:
        pid = _read_pid(name)
        _pid_path(name).unlink(missing_ok=True)
        if not pid or not robots.is_running(pid):
            return False, "Сканер уже остановлен"
        try:
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and robots.is_running(pid):
                time.sleep(0.1)
            if robots.is_running(pid):
                sig = getattr(signal, "SIGKILL", signal.SIGTERM)
                os.kill(pid, sig)
        except OSError as exc:
            return False, f"Не удалось остановить: {exc}"
    return True, f"Сканер остановлен: {SCANNERS[name]['title']}"


def run_once_scanner(
    name: str,
    *,
    timeout: float = ONCE_TIMEOUT_SEC,
) -> tuple[bool, str]:
    """Выполнить один проход ``--once`` и вернуть (успех, сообщение)."""
    if name not in SCANNERS:
        raise KeyError(name)
    spec = SCANNERS[name]
    ensure_env_file(name)
    if not spec.get("once"):
        return False, "Сканер работает постоянно — нажмите «▶ Запустить»"
    if not symbols(name):
        return False, "Список монет пуст — добавьте монеты кнопкой «＋ Монеты»"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", str(spec["module"]), "--once"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=flags,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"Скан не уложился в {int(timeout)} с"
    except OSError as exc:
        return False, f"Ошибка запуска: {exc}"
    if proc.returncode != 0:
        tail = ((proc.stderr or proc.stdout or "").strip().splitlines() or ["?"])[-1]
        return False, f"Скан завершился с ошибкой: {tail}"
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    if lines:
        return True, f"Скан выполнен, сигналов: {len(lines)}"
    return True, "Скан выполнен, новых сигналов нет"


# ------------------------------ Данные UI ----------------------------------


def dashboard_payload(name: str) -> dict[str, Any]:
    """Данные для ``GET /api/scanners/{name}``."""
    if name not in SCANNERS:
        raise KeyError(name)
    spec = SCANNERS[name]
    path = log_path(name)
    events = load_events(name)
    signals = filter_signals(name, events)
    last_ts = ""
    if signals:
        last_ts = str(signals[-1].get("ts") or "")
    st = status(name)
    return {
        "ok": True,
        "scanner": name,
        "title": spec["title"],
        "items": list(reversed(signals[-MAX_ITEMS:])),
        "count": len(signals),
        "last_event": last_ts,
        "exists": path.exists(),
        "path": str(path),
        "events_total": len(events),
        "running": st["running"],
        "pid": st["pid"],
        "symbols": symbols(name),
        "quote": spec["quote"],
        "once_supported": bool(spec.get("once")),
    }


def signal_payload(kind: str) -> dict[str, Any]:
    """Сигналы AlgoBiggScanner одного типа: ``whale`` или ``bot``."""
    if kind not in ALGOBIGG_SIGNAL_EVENTS:
        raise KeyError(kind)
    wanted = set(ALGOBIGG_SIGNAL_EVENTS[kind])
    events = load_events("algobigg")
    signals = [event for event in events if event.get("event") in wanted]
    last_ts = str(signals[-1].get("ts") or "") if signals else ""
    st = status("algobigg")
    path = log_path("algobigg")
    return {
        "ok": True,
        "scanner": "algobigg",
        "signal_type": kind,
        "items": list(reversed(signals[-MAX_ITEMS:])),
        "count": len(signals),
        "last_event": last_ts,
        "exists": path.exists(),
        "path": str(path),
        "running": st["running"],
        "pid": st["pid"],
        "symbols": symbols("algobigg"),
        "quote": SCANNERS["algobigg"]["quote"],
    }


def scanners_summary() -> list[dict[str, Any]]:
    """Краткий список сканеров (для окна выбора монет)."""
    result: list[dict[str, Any]] = []
    for name, spec in SCANNERS.items():
        st = status(name)
        result.append(
            {
                "name": name,
                "title": spec["title"],
                "dir": spec["dir"],
                "quote": spec["quote"],
                "once_supported": bool(spec.get("once")),
                "symbols": symbols(name),
                "running": st["running"],
                "pid": st["pid"],
            }
        )
    return result
