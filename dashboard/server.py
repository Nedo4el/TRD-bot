"""HTTP-сервер дашборда (Starlette + uvicorn)."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import webbrowser
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import uvicorn
from dotenv import dotenv_values
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from dashboard import alt_scanners, tiger
from dashboard import volatility as volatility_scan
from dashboard.alerts import AlertManager
from dashboard.auto_scan import (
    INTERVALS as AUTO_INTERVALS,
)
from dashboard.auto_scan import (
    AutoScanConfig,
    AutoScanSettings,
)
from dashboard.config import ALL_SCREENERS, DashboardConfig
from dashboard.fast01 import dashboard_payload as fast01_payload
from dashboard.fetcher import DashboardFetcher
from dashboard.grid1 import dashboard_payload as grid1_payload
from dashboard.grid1 import set_mode as grid1_set_mode
from dashboard.health import build_robot_health
from dashboard.hold_status import build_hold_status
from dashboard.impulse_mode import ImpulseModeSettings
from dashboard.poc_signals import AutoTradeFlag, PocSignalStore
from dashboard.positions import close_robot_position, list_open_positions
from dashboard.robots import (
    get_all_robots_status,
    get_robot_symbols,
    set_robot_symbols,
    start_robot,
    stop_all_robots,
    stop_robot,
)
from dashboard.scan_mode import AUTO_SCREENER, INTERVALS, ScanModeSettings
from dashboard.scheduler import Scheduler
from dashboard.screener_settings import (
    SCREENER_NOTES,
    fields_for,
    read_settings,
    write_settings,
)
from dashboard.settings import AllCoinsSettings, ImpulseSettings
from dashboard.store import SignalStore, now_iso
from dashboard.symbols import SymbolsCache
from dashboard.tape import dashboard_payload as tape_payload
from dashboard.trade_store import TradeStore
from dashboard.watchlist import (
    WatchlistStore,
    normalize_symbol,
    watchlist_payload,
)

logger = logging.getLogger(__name__)

INDEX_FILE = Path(__file__).resolve().parent / "static" / "index.html"
_NO_CACHE = {"Cache-Control": "no-store"}


@asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[None]:
    """Поднять планировщик при старте и остановить при выходе."""
    config = DashboardConfig.from_env()
    specs = config.resolved_specs()
    store = SignalStore(specs)
    poc_signals = PocSignalStore()
    trade_store = TradeStore()
    alerts = AlertManager()
    scheduler = Scheduler(
        specs,
        store,
        config,
        poc_signals,
        auto_scan_loader=AutoScanConfig.load,
        alerts=alerts,
    )
    watchlist = WatchlistStore()
    watchlist.sync_pinned(store.snapshot().get("signals", []))
    watchlist.sync_pinned(poc_signals.snapshot().get("signals", []), "poc")
    app.state.config = config
    app.state.store = store
    app.state.scheduler = scheduler
    app.state.trade_store = trade_store
    app.state.symbols_cache = SymbolsCache()
    app.state.poc_signals = poc_signals
    app.state.watchlist = watchlist
    app.state.alerts = alerts
    scheduler.start()
    try:
        yield
    finally:
        await scheduler.stop()


async def homepage(request: Request) -> HTMLResponse:
    """Отдать HTML-страницу дашборда."""
    return HTMLResponse(
        INDEX_FILE.read_text(encoding="utf-8"),
        headers=_NO_CACHE,
    )


async def api_signals(request: Request) -> JSONResponse:
    """Текущий снимок сигналов и статусов."""
    store: SignalStore = request.app.state.store
    return JSONResponse(store.snapshot(), headers=_NO_CACHE)


async def api_signals_clear(request: Request) -> JSONResponse:
    """Очистить все сигналы на дашборде; статусы скринеров остаются."""
    store: SignalStore = request.app.state.store
    keep_pinned = False
    screener = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            keep_pinned = bool(body.get("keep_pinned", False))
            screener = str(body.get("screener", "")).strip()
    except (ValueError, AttributeError):
        pass
    if screener:
        if screener not in ALL_SCREENERS:
            return JSONResponse(
                {"ok": False, "error": "unknown screener"}, status_code=404
            )
        cleared = store.clear_screener(screener, keep_pinned=keep_pinned)
    else:
        cleared = store.clear_signals(keep_pinned=keep_pinned)
    return JSONResponse({"ok": True, "cleared": cleared}, headers=_NO_CACHE)


async def api_signal_pin(request: Request) -> JSONResponse:
    """Закрепить/открепить обычный сигнал: {screener, symbol, pinned}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    screener = str(body.get("screener", "")).strip()
    symbol = str(body.get("symbol", "")).strip().upper()
    pinned = bool(body.get("pinned", False))
    if not screener or not symbol:
        return JSONResponse(
            {"ok": False, "error": "screener и symbol обязательны"}, status_code=400
        )
    store: SignalStore = request.app.state.store
    ok = store.pin_signal(screener, symbol, pinned)
    if not ok:
        return JSONResponse({"ok": False, "error": "сигнал не найден"}, status_code=404)
    if pinned:
        watchlist = getattr(request.app.state, "watchlist", None)
        if watchlist is not None:
            watchlist.add(symbol, source=screener)
    return JSONResponse({"ok": True, "pinned": pinned}, headers=_NO_CACHE)


async def api_signal_delete(request: Request) -> JSONResponse:
    """Удалить один обычный сигнал: {screener, symbol}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    screener = str(body.get("screener", "")).strip()
    symbol = str(body.get("symbol", "")).strip().upper()
    if not screener or not symbol:
        return JSONResponse(
            {"ok": False, "error": "screener и symbol обязательны"}, status_code=400
        )
    store: SignalStore = request.app.state.store
    ok = store.delete_signal(screener, symbol)
    if not ok:
        return JSONResponse({"ok": False, "error": "сигнал не найден"}, status_code=404)
    return JSONResponse({"ok": True}, headers=_NO_CACHE)


async def api_trend_signals(request: Request) -> JSONResponse:
    """Только тренд-сигналы (скринер 'trend')."""
    store: SignalStore = request.app.state.store
    snapshot = store.snapshot()
    trend_signals = [
        s for s in snapshot.get("signals", []) if s.get("screener") == "trend"
    ]
    return JSONResponse(
        {"ok": True, "signals": trend_signals, "count": len(trend_signals)},
        headers=_NO_CACHE,
    )


def _signal_error(body: dict[str, Any]) -> str | None:
    """Проверить тело POC-сигнала; вернуть текст ошибки или None."""
    signal_id = str(body.get("signal_id") or "").strip()
    symbol = str(body.get("symbol") or "").strip().upper()
    direction = str(body.get("direction") or "").strip().lower()
    if not signal_id:
        return "signal_id обязателен"
    if _bad_symbol(symbol):
        return "неверный тикер"
    if direction not in ("long", "short"):
        return "direction: long или short"
    try:
        if float(body.get("entry_price", 0)) <= 0:
            return "entry_price: положительное число ожидается"
        float(body.get("price", 0))
    except (TypeError, ValueError):
        return "цена: число ожидается"
    return None


async def api_signal_receive(request: Request) -> JSONResponse:
    """Принять сигнал POC-скринера (идемпотентно по signal_id)."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    error = _signal_error(body)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400)
    store: PocSignalStore = request.app.state.poc_signals
    record, created = store.add(body)
    return JSONResponse(
        {
            "ok": True,
            "duplicate": not created,
            "signal_id": record.signal_id,
            "state": record.state,
        },
        headers=_NO_CACHE,
    )


async def api_poc_signals(request: Request) -> JSONResponse:
    """Последние POC-сигналы и состояние AUTO_TRADE."""
    store: PocSignalStore = request.app.state.poc_signals
    return JSONResponse(store.snapshot(), headers=_NO_CACHE)


async def api_poc_levels(request: Request) -> JSONResponse:
    """Текущие POC-уровни (ближайший кластер) по вселенной скринера."""
    from dashboard.poc_levels import poc_level_snapshot

    try:
        rows = await poc_level_snapshot()
    except Exception as exc:  # noqa: BLE001 — сеть/БД не должны ронять UI
        logger.warning("POC-уровни недоступны: %s", exc)
        return JSONResponse(
            {"ok": False, "error": str(exc), "rows": []}, status_code=503
        )
    return JSONResponse(
        {"ok": True, "rows": rows, "checked_at": now_iso()}, headers=_NO_CACHE
    )


async def api_poc_confirm(request: Request) -> JSONResponse:
    """Подтвердить POC-сигнал: {"signal_id": "..."}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    signal_id = str(body.get("signal_id") or "").strip()
    if not signal_id:
        return JSONResponse(
            {"ok": False, "error": "signal_id обязателен"}, status_code=400
        )
    store: PocSignalStore = request.app.state.poc_signals
    record = store.confirm(signal_id)
    if record is None:
        return JSONResponse({"ok": False, "error": "сигнал не найден"}, status_code=404)
    return JSONResponse({"ok": True, "signal": record.to_dict()}, headers=_NO_CACHE)


async def api_poc_signals_clear(request: Request) -> JSONResponse:
    """Очистить список POC-сигналов; вернуть, сколько удалено."""
    store: PocSignalStore = request.app.state.poc_signals
    keep_pinned = False
    try:
        body = await request.json()
        if isinstance(body, dict):
            keep_pinned = bool(body.get("keep_pinned", False))
    except (ValueError, AttributeError):
        pass
    cleared = store.clear(keep_pinned=keep_pinned)
    return JSONResponse({"ok": True, "cleared": cleared}, headers=_NO_CACHE)


async def api_poc_signal_pin(request: Request) -> JSONResponse:
    """Закрепить/открепить POC-сигнал: {signal_id, pinned}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    signal_id = str(body.get("signal_id", "")).strip()
    pinned = bool(body.get("pinned", False))
    if not signal_id:
        return JSONResponse(
            {"ok": False, "error": "signal_id обязателен"}, status_code=400
        )
    store: PocSignalStore = request.app.state.poc_signals
    ok = store.pin_signal(signal_id, pinned)
    if not ok:
        return JSONResponse({"ok": False, "error": "сигнал не найден"}, status_code=404)
    if pinned:
        watchlist = getattr(request.app.state, "watchlist", None)
        symbol = store.get_symbol(signal_id)
        if watchlist is not None and symbol:
            watchlist.add(symbol, source="poc")
    return JSONResponse({"ok": True, "pinned": pinned}, headers=_NO_CACHE)


async def api_poc_signal_delete(request: Request) -> JSONResponse:
    """Удалить один POC-сигнал: {signal_id}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    signal_id = str(body.get("signal_id", "")).strip()
    if not signal_id:
        return JSONResponse(
            {"ok": False, "error": "signal_id обязателен"}, status_code=400
        )
    store: PocSignalStore = request.app.state.poc_signals
    ok = store.delete_signal(signal_id)
    if not ok:
        return JSONResponse({"ok": False, "error": "сигнал не найден"}, status_code=404)
    return JSONResponse({"ok": True}, headers=_NO_CACHE)


async def api_auto_trade_get(request: Request) -> JSONResponse:
    """Текущий режим AUTO_TRADE."""
    return JSONResponse(
        {"ok": True, "auto_trade": AutoTradeFlag.load().auto_trade},
        headers=_NO_CACHE,
    )


async def api_auto_trade_post(request: Request) -> JSONResponse:
    """Переключить AUTO_TRADE: {"auto_trade": true|false}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict) or "auto_trade" not in body:
        return JSONResponse(
            {"ok": False, "error": "auto_trade обязателен"}, status_code=400
        )
    flag = AutoTradeFlag(auto_trade=bool(body["auto_trade"]))
    flag.save()
    logger.info("AUTO_TRADE: %s", flag.auto_trade)
    return JSONResponse(
        {"ok": True, "auto_trade": flag.auto_trade},
        headers=_NO_CACHE,
    )


async def api_scan_mode_get(request: Request) -> JSONResponse:
    """Текущий режим скана POC и доступные интервалы таймера."""
    return JSONResponse(
        {
            "ok": True,
            **ScanModeSettings.load().to_dict(),
            "intervals": list(INTERVALS),
            "screener": AUTO_SCREENER,
        },
        headers=_NO_CACHE,
    )


async def api_scan_mode_post(request: Request) -> JSONResponse:
    """Переключить режим скана POC: {"mode": ..., "interval_sec": 60..3600}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    settings = ScanModeSettings.from_dict(body)
    settings.save()
    logger.info("Скан POC: %s, интервал %d с", settings.mode, settings.interval_sec)
    return JSONResponse({"ok": True, **settings.to_dict()}, headers=_NO_CACHE)


async def api_impulse_mode_get(request: Request) -> JSONResponse:
    """Текущий режим автоскана «Импульс» и доступные интервалы."""
    return JSONResponse(
        {
            "ok": True,
            **ImpulseModeSettings.load().to_dict(),
            "intervals": list(INTERVALS),
            "screener": "impulse",
        },
        headers=_NO_CACHE,
    )


async def api_impulse_mode_post(request: Request) -> JSONResponse:
    """Переключить режим автоскана «Импульс»: {"mode": ..., "interval_sec": 60..3600}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    settings = ImpulseModeSettings.from_dict(body)
    settings.save()
    logger.info(
        "Импульс автоскан: %s, интервал %d с", settings.mode, settings.interval_sec
    )
    return JSONResponse({"ok": True, **settings.to_dict()}, headers=_NO_CACHE)


async def api_auto_scan_get(request: Request) -> JSONResponse:
    """Настройки автоскана всех скринеров и доступные интервалы."""
    config = AutoScanConfig.load()
    return JSONResponse(
        {
            "ok": True,
            "intervals": list(AUTO_INTERVALS),
            "screeners": config.to_dict(),
        },
        headers=_NO_CACHE,
    )


async def api_auto_scan_post(request: Request) -> JSONResponse:
    """Сохранить автоскан одного скринера: {screener, mode|enabled, interval_sec}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    screener = str(body.get("screener", "")).strip()
    if screener not in ALL_SCREENERS:
        return JSONResponse({"ok": False, "error": "unknown screener"}, status_code=404)
    if "mode" not in body and "enabled" in body:
        body = {**body, "mode": "auto" if body["enabled"] else "manual"}
    settings = AutoScanSettings.from_dict(body)
    config = AutoScanConfig.load()
    config.set(screener, settings)
    config.save()
    # Держим прежние файлы синхронными: их читают отдельные фоновые петли.
    if screener == AUTO_SCREENER:
        ScanModeSettings(mode=settings.mode, interval_sec=settings.interval_sec).save()
    elif screener == "impulse":
        ImpulseModeSettings(
            mode=settings.mode, interval_sec=settings.interval_sec
        ).save()
    logger.info(
        "Автоскан %s: %s, интервал %d с",
        screener,
        settings.mode,
        settings.interval_sec,
    )
    return JSONResponse(
        {"ok": True, "screener": screener, **settings.to_dict()},
        headers=_NO_CACHE,
    )


async def api_screener_settings_get(request: Request) -> JSONResponse:
    """Поля настроек `.env` одного скринера и их текущие значения."""
    name = request.path_params.get("name", "").strip()
    fields = fields_for(name)
    if fields is None:
        return JSONResponse(
            {"ok": False, "error": "settings not editable"}, status_code=404
        )
    values = read_settings(name)
    return JSONResponse(
        {
            "ok": True,
            "screener": name,
            "note": SCREENER_NOTES.get(name, ""),
            "fields": [field.to_dict(values[field.key]) for field in fields],
        },
        headers=_NO_CACHE,
    )


async def api_screener_settings_post(request: Request) -> JSONResponse:
    """Сохранить поля одного скринера в его `.env`."""
    name = request.path_params.get("name", "").strip()
    if fields_for(name) is None:
        return JSONResponse(
            {"ok": False, "error": "settings not editable"}, status_code=404
        )
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    try:
        saved = write_settings(name, body)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse(
        {"ok": True, "screener": name, "saved": saved},
        headers=_NO_CACHE,
    )


async def api_fast01(request: Request) -> JSONResponse:
    """Сводка Fast01: сделки, winrate, серии и открытая позиция."""
    return JSONResponse(fast01_payload(), headers=_NO_CACHE)


async def api_grid1(request: Request) -> JSONResponse:
    """Состояние сетки GRID1: уровни, ордера, режим и события."""
    symbol = request.query_params.get("symbol") or None
    return JSONResponse(grid1_payload(symbol=symbol), headers=_NO_CACHE)


_volatility_fetcher: DashboardFetcher | None = None


def _scan_fetcher() -> DashboardFetcher:
    """Общий read-only клиент для скана волатильности."""
    global _volatility_fetcher
    if _volatility_fetcher is None:
        _volatility_fetcher = DashboardFetcher(api_key="", api_secret="")
    return _volatility_fetcher


async def api_volatility(request: Request) -> JSONResponse:
    """Последний результат скана волатильности."""
    return JSONResponse(volatility_scan.last(), headers=_NO_CACHE)


async def api_volatility_scan(request: Request) -> JSONResponse:
    """Запустить скан волатильности (топ монет по размаху 1m-свечи)."""
    try:
        payload = await volatility_scan.scan_locked(_scan_fetcher())
    except Exception as exc:
        logger.exception("скан волатильности")
        return JSONResponse(
            {"ok": False, "error": f"скан не удался: {exc}"},
            status_code=502,
        )
    return JSONResponse(payload, headers=_NO_CACHE)


async def api_tape(request: Request) -> JSONResponse:
    """Сводка TapeScalper: сделки, события, позиция и состояние."""
    return JSONResponse(tape_payload(), headers=_NO_CACHE)


async def api_alt_scanner(request: Request) -> JSONResponse:
    """Последние сигналы нового сканера из его JSONL-журнала."""
    name = request.path_params.get("name", "").strip()
    if name not in alt_scanners.SCANNERS:
        return JSONResponse({"ok": False, "error": "unknown scanner"}, status_code=404)
    return JSONResponse(alt_scanners.dashboard_payload(name), headers=_NO_CACHE)


async def api_scanners_list(request: Request) -> JSONResponse:
    """Список новых сканеров с их монетами и статусом процесса."""
    return JSONResponse(
        {"ok": True, "scanners": alt_scanners.scanners_summary()},
        headers=_NO_CACHE,
    )


async def api_algobigg_signals(request: Request) -> JSONResponse:
    """Сигналы AlgoBiggScanner по типу: ``/api/signals/whale`` или ``/bot``."""
    kind = request.path_params.get("kind", "").strip().lower()
    if kind not in alt_scanners.ALGOBIGG_SIGNAL_EVENTS:
        return JSONResponse(
            {"ok": False, "error": "unknown signal type (whale|bot)"},
            status_code=404,
        )
    return JSONResponse(alt_scanners.signal_payload(kind), headers=_NO_CACHE)


def _scanner_action_response(name: str, ok: bool, message: str) -> JSONResponse:
    """Ответ на действие со сканером (запуск/остановка/скан)."""
    return JSONResponse(
        {"ok": ok, "scanner": name, "message": message},
        status_code=200 if ok else 400,
        headers=_NO_CACHE,
    )


async def api_alt_scanner_start(request: Request) -> JSONResponse:
    """Запустить процесс нового сканера."""
    name = request.path_params.get("name", "").strip()
    if name not in alt_scanners.SCANNERS:
        return JSONResponse({"ok": False, "error": "unknown scanner"}, status_code=404)
    ok, message = alt_scanners.start_scanner(name)
    return _scanner_action_response(name, ok, message)


async def api_alt_scanner_stop(request: Request) -> JSONResponse:
    """Остановить процесс нового сканера."""
    name = request.path_params.get("name", "").strip()
    if name not in alt_scanners.SCANNERS:
        return JSONResponse({"ok": False, "error": "unknown scanner"}, status_code=404)
    ok, message = alt_scanners.stop_scanner(name)
    return _scanner_action_response(name, ok, message)


async def api_alt_scanner_scan(request: Request) -> JSONResponse:
    """Один проход сканера (``--once``) по кнопке «Сканировать»."""
    name = request.path_params.get("name", "").strip()
    if name not in alt_scanners.SCANNERS:
        return JSONResponse({"ok": False, "error": "unknown scanner"}, status_code=404)
    ok, message = await asyncio.to_thread(alt_scanners.run_once_scanner, name)
    return _scanner_action_response(name, ok, message)


async def api_alt_scanner_symbols(request: Request) -> JSONResponse:
    """Изменить список монет сканера: ``symbols`` / ``add`` / ``remove``."""
    name = request.path_params.get("name", "").strip()
    if name not in alt_scanners.SCANNERS:
        return JSONResponse({"ok": False, "error": "unknown scanner"}, status_code=404)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    was_running = alt_scanners.status(name)["running"]
    try:
        updated = alt_scanners.change_symbols(name, body)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    if was_running:
        alt_scanners.stop_scanner(name)
        if alt_scanners.symbols(name):
            alt_scanners.start_scanner(name)
            message = "Монеты сохранены, сканер перезапущен"
        else:
            message = "Монеты сохранены, сканер остановлен (список пуст)"
    else:
        message = "Монеты сохранены"
    return JSONResponse(
        {
            "ok": True,
            "scanner": name,
            "symbols": updated,
            "message": message,
        },
        headers=_NO_CACHE,
    )


async def api_grid1_mode(request: Request) -> JSONResponse:
    """Сменить режим сетки GRID1 на лету: {"mode": "long", "close": true}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"},
            status_code=400,
        )
    mode = str(body.get("mode") or "").strip().lower()
    close_raw = body.get("close")
    close = None if close_raw is None else bool(close_raw)
    try:
        result = grid1_set_mode(mode, close)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse(result, headers=_NO_CACHE)


async def api_scan_all(request: Request) -> JSONResponse:
    """Запустить сканирование всех скринеров сейчас."""
    scheduler: Scheduler = request.app.state.scheduler
    await scheduler.trigger()
    return JSONResponse({"ok": True})


async def api_scan_one(request: Request) -> JSONResponse:
    """Запустить сканирование одного скринера сейчас."""
    scheduler: Scheduler = request.app.state.scheduler
    name = request.path_params["name"]
    if not await scheduler.trigger(name):
        return JSONResponse(
            {"ok": False, "error": "unknown screener"},
            status_code=404,
        )
    return JSONResponse({"ok": True, "screener": name})


async def api_scan_stop(request: Request) -> JSONResponse:
    """Остановить текущее сканирование одного скринера."""
    scheduler: Scheduler = request.app.state.scheduler
    name = request.path_params["name"]
    if not scheduler.cancel(name):
        return JSONResponse(
            {"ok": False, "error": "скринер не сканирует"},
            status_code=409,
        )
    return JSONResponse({"ok": True, "screener": name})


async def api_health(request: Request) -> JSONResponse:
    """Проверка живости сервера."""
    return JSONResponse({"ok": True})


async def api_settings_all_get(request: Request) -> JSONResponse:
    """Текущие настройки «Все монеты»."""
    return JSONResponse(AllCoinsSettings.load().to_dict(), headers=_NO_CACHE)


async def api_settings_all_post(request: Request) -> JSONResponse:
    """Сохранить настройки «Все монеты» и пересканировать."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    settings = AllCoinsSettings.from_dict(body)
    settings.save()
    scheduler: Scheduler = request.app.state.scheduler
    await scheduler.trigger("all")
    return JSONResponse({"ok": True, "settings": settings.to_dict()})


def _bad_symbol(symbol: str) -> bool:
    """Тикер должен быть коротким алфанумерическим кодом."""
    return not symbol or len(symbol) > 24 or not symbol.isalnum()


async def api_settings_impulse_get(request: Request) -> JSONResponse:
    """Текущие настройки скринера «Импульс»."""
    return JSONResponse(
        ImpulseSettings.load().to_dict(),
        headers=_NO_CACHE,
    )


async def api_settings_impulse_post(request: Request) -> JSONResponse:
    """Сохранить настройки «Импульс» и пересканировать."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    settings = ImpulseSettings.from_dict(body)
    settings.save()
    scheduler: Scheduler = request.app.state.scheduler
    await scheduler.trigger("impulse")
    return JSONResponse({"ok": True, "settings": settings.to_dict()})


async def api_robots_list(request: Request) -> JSONResponse:
    """Список всех роботов, их статусы и последний POC-сигнал по монете."""
    statuses = get_all_robots_status()
    data = [
        {
            "name": s.name,
            "running": s.running,
            "pid": s.pid,
            "error": s.error,
            "symbols": s.symbols,
            "symbol_pids": s.symbol_pids,
        }
        for s in statuses
    ]
    poc_store = getattr(request.app.state, "poc_signals", None)
    symbol_signals = poc_store.latest_by_symbol() if poc_store is not None else {}
    return JSONResponse(
        {"ok": True, "robots": data, "symbol_signals": symbol_signals},
        headers=_NO_CACHE,
    )


async def api_bybit_symbols(request: Request) -> JSONResponse:
    """Список монет Bybit USDT-M (для окна выбора)."""
    cache: SymbolsCache = request.app.state.symbols_cache
    force = request.query_params.get("refresh", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    symbols = await cache.get(force=force)
    return JSONResponse(
        {"ok": True, "symbols": symbols, "total": len(symbols)},
        headers=_NO_CACHE,
    )


async def api_robot_symbols_get(request: Request) -> JSONResponse:
    """Список торгуемых монет робота."""
    name = request.path_params.get("name", "").strip()
    if not name:
        return JSONResponse(
            {"ok": False, "error": "robot name required"}, status_code=400
        )
    status = get_all_robots_status()
    current = next((s for s in status if s.name == name), None)
    return JSONResponse(
        {
            "ok": True,
            "robot": name,
            "symbols": get_robot_symbols(name),
            "symbol_pids": current.symbol_pids if current else {},
        },
        headers=_NO_CACHE,
    )


async def api_robot_symbols_post(request: Request) -> JSONResponse:
    """Изменить список монет робота: add / remove / symbols."""
    name = request.path_params.get("name", "").strip()
    if not name:
        return JSONResponse(
            {"ok": False, "error": "robot name required"}, status_code=400
        )
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )

    current = get_robot_symbols(name)
    if "symbols" in body:
        raw = body.get("symbols")
        if not isinstance(raw, list):
            return JSONResponse(
                {"ok": False, "error": "symbols: список ожидается"}, status_code=400
            )
        wanted = [str(s).strip().upper() for s in raw if str(s).strip()]
        bad = [s for s in wanted if _bad_symbol(s)]
        if bad:
            return JSONResponse(
                {"ok": False, "error": f"неверные тикеры: {', '.join(bad)}"},
                status_code=400,
            )
        ok, message = set_robot_symbols(name, wanted)
    else:
        add_raw = body.get("add") or []
        remove_raw = body.get("remove") or []
        if not isinstance(add_raw, list) or not isinstance(remove_raw, list):
            return JSONResponse(
                {"ok": False, "error": "add/remove: списки ожидаются"},
                status_code=400,
            )
        add = [str(s).strip().upper() for s in add_raw if str(s).strip()]
        remove = [str(s).strip().upper() for s in remove_raw if str(s).strip()]
        bad = [s for s in [*add, *remove] if _bad_symbol(s)]
        if bad:
            return JSONResponse(
                {"ok": False, "error": f"неверные тикеры: {', '.join(bad)}"},
                status_code=400,
            )
        symbols = [s for s in current if s not in remove]
        for symbol in add:
            if symbol not in symbols:
                symbols.append(symbol)
        ok, message = set_robot_symbols(name, symbols)
        if not ok:
            return JSONResponse(
                {"ok": False, "error": message}, status_code=400, headers=_NO_CACHE
            )
    if not ok:
        return JSONResponse(
            {"ok": False, "error": message}, status_code=400, headers=_NO_CACHE
        )
    logger.info("Монеты робота %s: %s", name, message)
    return JSONResponse(
        {
            "ok": True,
            "robot": name,
            "symbols": get_robot_symbols(name),
            "message": message,
        },
        headers=_NO_CACHE,
    )


async def api_robot_start(request: Request) -> JSONResponse:
    """Запустить робота."""
    name = request.path_params.get("name", "").strip()
    if not name:
        return JSONResponse(
            {"ok": False, "error": "robot name required"}, status_code=400
        )
    success, message = start_robot(name)
    return JSONResponse(
        {"ok": success, "message": message, "robot": name},
        status_code=200 if success else 400,
        headers=_NO_CACHE,
    )


async def api_robot_stop(request: Request) -> JSONResponse:
    """Остановить робота."""
    name = request.path_params.get("name", "").strip()
    if not name:
        return JSONResponse(
            {"ok": False, "error": "robot name required"}, status_code=400
        )
    success, message = stop_robot(name)
    return JSONResponse(
        {"ok": success, "message": message, "robot": name},
        status_code=200 if success else 400,
        headers=_NO_CACHE,
    )


async def api_robots_stop_all(request: Request) -> JSONResponse:
    """Остановить все роботы."""
    results = stop_all_robots()
    return JSONResponse(
        {
            "ok": True,
            "results": {
                name: {"success": ok, "message": msg}
                for name, (ok, msg) in results.items()
            },
        },
        headers=_NO_CACHE,
    )


async def api_robot_statistics(request: Request) -> JSONResponse:
    """Статистика сделок робота за период."""
    trade_store: TradeStore = request.app.state.trade_store
    robot = request.query_params.get("robot", "all")
    days_raw = request.query_params.get("days", "30")
    try:
        days = int(days_raw)
    except ValueError:
        days = 30
    if days < 1 or days > 365:
        days = 30
    robot_param: str | None = None if robot == "all" else robot
    stats = trade_store.stats(robot_param, days)
    trades = trade_store.get_trades(robot_param, days)
    return JSONResponse(
        {
            "ok": True,
            "robot": robot or "all",
            "days": days,
            "metrics": asdict(stats),
            "trades": [t.to_dict() for t in trades[:200]],
        },
        headers=_NO_CACHE,
    )


async def api_robot_statistics_clear(request: Request) -> JSONResponse:
    """Очистить историю сделок (всех или одного робота: ?robot=name)."""
    trade_store: TradeStore = request.app.state.trade_store
    robot = request.query_params.get("robot", "").strip() or None
    removed = trade_store.clear(robot)
    logger.info("История сделок очищена (%s): %d записей", robot or "все", removed)
    return JSONResponse(
        {"ok": True, "removed": removed, "robot": robot or "all"},
        headers=_NO_CACHE,
    )


async def api_positions(request: Request) -> JSONResponse:
    """Открытые позиции всех роботов (биржа + state-файлы)."""
    positions, errors, notes = await list_open_positions()
    return JSONResponse(
        {
            "ok": True,
            "generated_at": now_iso(),
            "positions": positions,
            "errors": errors,
            "notes": notes,
        },
        headers=_NO_CACHE,
    )


async def api_positions_close(request: Request) -> JSONResponse:
    """Закрыть позицию робота по рынку: {robot, symbol, pct?}."""
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse(
            {"ok": False, "error": "JSON object required"}, status_code=400
        )
    robot = str(body.get("robot") or "").strip()
    symbol = str(body.get("symbol") or "").strip().upper()
    if not robot:
        return JSONResponse({"ok": False, "error": "robot обязателен"}, status_code=400)
    if _bad_symbol(symbol):
        return JSONResponse({"ok": False, "error": "неверный тикер"}, status_code=400)
    try:
        pct = float(body.get("pct", 100))
    except (TypeError, ValueError):
        return JSONResponse(
            {"ok": False, "error": "pct: число ожидается"}, status_code=400
        )
    ok, message = await close_robot_position(robot, symbol, pct)
    return JSONResponse(
        {"ok": ok, "message": message, "robot": robot, "symbol": symbol},
        status_code=200 if ok else 400,
        headers=_NO_CACHE,
    )


async def api_robot_health(request: Request) -> JSONResponse:
    """Здоровье роботов: процессы, ошибки логов, лимит Bybit, stderr, state."""
    payload = await asyncio.to_thread(build_robot_health)
    return JSONResponse({"ok": True, **payload}, headers=_NO_CACHE)


async def api_trend_status(request: Request) -> JSONResponse:
    """Статус robot_trend по каждой монете: hold_reason, параметры, фаза."""
    from dashboard.robots import PROJECT_ROOT as _PROJECT_ROOT

    robots = get_all_robots_status()
    trend_status = next((s for s in robots if s.name == "robot_trend"), None)
    trend_running = bool(trend_status and trend_status.running)
    trend_pids = trend_status.symbol_pids if trend_status else {}
    symbols = get_robot_symbols("robot_trend")

    env_path = _PROJECT_ROOT / "robot_trend" / ".env"
    params: dict[str, str] = {}
    if env_path.is_file():
        try:
            raw = dotenv_values(env_path)
            params = {
                k: (v or "")
                for k, v in raw.items()
                if k
                in (
                    "SYMBOL",
                    "TIMEFRAME",
                    "HTF_TIMEFRAME",
                    "POSITION_PCT",
                    "DEPOSIT_USD",
                    "SL_PCT",
                    "TAKE_PCT",
                    "ADX_THRESHOLD",
                    "EMA_MIN_SPREAD_PCT",
                    "VOLUME_MULTIPLIER",
                    "CHOP_MIN_ER",
                    "MAX_EXT_ATR",
                    "MAX_ENTRY_DEVIATION_PCT",
                    "ENTRY_ON_PULLBACK",
                    "ENTRY_ZONE_FRACTION",
                    "GUARD_ENABLED",
                    "GUARD_DRY_RUN",
                )
            }
        except OSError:
            params = {}

    rows: list[dict[str, Any]] = []
    for symbol in sorted(symbols):
        state_path = _PROJECT_ROOT / "data" / f"trend_state_{symbol}.json"
        log_path = _PROJECT_ROOT / "logs" / f"trend_{symbol}.log"
        pid = trend_pids.get(symbol)
        from dashboard.robots import is_running as _is_running

        alive = pid is not None and _is_running(pid)

        state = {"phase": "IDLE", "hold_reason": "", "position": None, "pending": None}
        if state_path.is_file():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass

        last_log = ""
        if log_path.is_file():
            try:
                with log_path.open("rb") as fh:
                    fh.seek(0, 2)
                    size = fh.tell()
                    fh.seek(max(0, size - 4000))
                    tail = fh.read().decode("utf-8", errors="replace").splitlines()
                if tail:
                    last_log = tail[-1].strip()[:200]
            except OSError:
                pass

        rows.append(
            {
                "symbol": symbol,
                "running": alive,
                "pid": pid,
                "phase": state.get("phase", "IDLE"),
                "hold_reason": state.get("hold_reason", ""),
                "position": state.get("position"),
                "pending": state.get("pending"),
                "last_log": last_log,
            }
        )

    return JSONResponse(
        {
            "ok": True,
            "robot": "robot_trend",
            "running": trend_running,
            "params": params,
            "symbols": rows,
            "generated_at": __import__("datetime").datetime.now().isoformat(),
        },
        headers=_NO_CACHE,
    )


async def api_hold_status(request: Request) -> JSONResponse:
    """Почему робот не входит: причина ожидания по каждой монете."""
    robot = request.query_params.get("robot", "").strip()
    if not robot:
        return JSONResponse({"ok": False, "error": "robot обязателен"}, status_code=400)
    statuses = get_all_robots_status()
    current = next((s for s in statuses if s.name == robot), None)
    if current is None:
        return JSONResponse(
            {"ok": False, "error": f"робот {robot} не найден"}, status_code=404
        )
    poc_store = getattr(request.app.state, "poc_signals", None)
    latest = poc_store.latest_by_symbol() if poc_store is not None else {}
    payload = build_hold_status(robot, current, latest)
    return JSONResponse(payload, headers=_NO_CACHE)


async def api_open_tiger(request: Request) -> JSONResponse:
    """Открыть инструмент в терминале Tiger Trade через его локальный API."""
    config: DashboardConfig = request.app.state.config
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    symbol = str(body.get("symbol") or "").strip().upper()
    mode = str(body.get("mode") or config.tiger_mode).strip().lower()
    if _bad_symbol(symbol):
        return JSONResponse(
            {"ok": False, "error": "неверный тикер"},
            status_code=400,
        )
    if mode not in tiger.MODES:
        return JSONResponse(
            {"ok": False, "error": "неизвестный режим"},
            status_code=400,
        )
    if mode == "combo":
        ok, message = await tiger.open_combo(
            symbol,
            link_group=config.tiger_link_group,
            url=config.tiger_url,
        )
    else:
        ok, message = await tiger.send(
            tiger.build_request(
                symbol,
                mode=mode,
                link_group=config.tiger_link_group,
            ),
            url=config.tiger_url,
        )
    if not ok:
        logger.info("Tiger: %s (%s) — %s", symbol, mode, message)
    return JSONResponse(
        {"ok": ok, "message": message, "symbol": symbol, "mode": mode},
        headers=_NO_CACHE,
    )


async def api_watchlist_get(request: Request) -> JSONResponse:
    """Список наблюдения с живыми метриками (цена, Δ24ч, оборот, ATR)."""
    store: WatchlistStore = request.app.state.watchlist
    payload = await watchlist_payload(store)
    return JSONResponse(payload, headers=_NO_CACHE)


async def _json_object(request: Request) -> dict[str, Any] | None:
    """Тело запроса как JSON-объект; None — не JSON или не объект."""
    try:
        body = await request.json()
    except (ValueError, AttributeError):
        return None
    return body if isinstance(body, dict) else None


def _watchlist_error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": message}, status_code=status)


async def api_watchlist_add(request: Request) -> JSONResponse:
    """Добавить монету вручную: {symbol}."""
    body = await _json_object(request)
    if body is None:
        return _watchlist_error("JSON object required")
    symbol = normalize_symbol(str(body.get("symbol", "")))
    if symbol is None:
        return _watchlist_error("неверный тикер")
    store: WatchlistStore = request.app.state.watchlist
    item = store.add(symbol, source="manual")
    if item is None:
        return _watchlist_error("неверный тикер")
    return JSONResponse({"ok": True, "item": item.to_dict()}, headers=_NO_CACHE)


async def api_watchlist_update(request: Request) -> JSONResponse:
    """Изменить флажок и/или заметку: {symbol, color?, note?}."""
    body = await _json_object(request)
    if body is None:
        return _watchlist_error("JSON object required")
    symbol = normalize_symbol(str(body.get("symbol", "")))
    if symbol is None:
        return _watchlist_error("неверный тикер")
    if "color" not in body and "note" not in body:
        return _watchlist_error("color или note обязательны")
    store: WatchlistStore = request.app.state.watchlist
    try:
        item = store.update(
            symbol,
            color=body.get("color") if "color" in body else None,
            note=body.get("note") if "note" in body else None,
        )
    except ValueError as exc:
        return _watchlist_error(str(exc))
    if item is None:
        return _watchlist_error("монета не найдена", 404)
    return JSONResponse({"ok": True, "item": item.to_dict()}, headers=_NO_CACHE)


async def api_watchlist_remove(request: Request) -> JSONResponse:
    """Удалить монету из списка наблюдения: {symbol}."""
    body = await _json_object(request)
    if body is None:
        return _watchlist_error("JSON object required")
    symbol = normalize_symbol(str(body.get("symbol", "")))
    if symbol is None:
        return _watchlist_error("неверный тикер")
    store: WatchlistStore = request.app.state.watchlist
    if not store.remove(symbol):
        return _watchlist_error("монета не найдена", 404)
    return JSONResponse({"ok": True}, headers=_NO_CACHE)


async def api_alerts(request: Request) -> JSONResponse:
    """Правила, настройки и история алертов."""
    manager: AlertManager = request.app.state.alerts
    return JSONResponse(manager.payload(), headers=_NO_CACHE)


async def api_alerts_settings_post(request: Request) -> JSONResponse:
    """Сохранить общие настройки алертов."""
    body = await _json_object(request)
    if body is None:
        return _watchlist_error("JSON object required")
    manager: AlertManager = request.app.state.alerts
    try:
        manager.store.update_settings(body)
    except ValueError as exc:
        return _watchlist_error(str(exc))
    return JSONResponse(manager.payload(), headers=_NO_CACHE)


async def api_alerts_add(request: Request) -> JSONResponse:
    """Добавить правило алерта."""
    body = await _json_object(request)
    if body is None:
        return _watchlist_error("JSON object required")
    manager: AlertManager = request.app.state.alerts
    try:
        manager.store.add_rule(body)
    except ValueError as exc:
        return _watchlist_error(str(exc))
    return JSONResponse(manager.payload(), headers=_NO_CACHE)


async def api_alerts_update(request: Request) -> JSONResponse:
    """Изменить правило: {id, ...поля}."""
    body = await _json_object(request)
    if body is None:
        return _watchlist_error("JSON object required")
    rule_id = str(body.get("id", "")).strip()
    if not rule_id:
        return _watchlist_error("id обязателен")
    manager: AlertManager = request.app.state.alerts
    fields = {key: value for key, value in body.items() if key != "id"}
    try:
        rule = manager.store.update_rule(rule_id, fields)
    except ValueError as exc:
        return _watchlist_error(str(exc))
    if rule is None:
        return _watchlist_error("правило не найдено", 404)
    return JSONResponse(manager.payload(), headers=_NO_CACHE)


async def api_alerts_delete(request: Request) -> JSONResponse:
    """Удалить правило алерта: {id}."""
    body = await _json_object(request)
    if body is None:
        return _watchlist_error("JSON object required")
    rule_id = str(body.get("id", "")).strip()
    if not rule_id:
        return _watchlist_error("id обязателен")
    manager: AlertManager = request.app.state.alerts
    if not manager.store.remove_rule(rule_id):
        return _watchlist_error("правило не найдено", 404)
    return JSONResponse(manager.payload(), headers=_NO_CACHE)


async def api_alerts_check(request: Request) -> JSONResponse:
    """Проверить правила сейчас (ручная кнопка в дашборде)."""
    manager: AlertManager = request.app.state.alerts
    try:
        new_events = await manager.check(force=True)
    except Exception as exc:  # noqa: BLE001 — сеть/БД не должны ронять UI
        logger.warning("Проверка алертов не удалась: %s", exc)
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=503
        )
    payload = manager.payload()
    payload["new_events"] = new_events
    return JSONResponse(payload, headers=_NO_CACHE)


async def api_alerts_test(request: Request) -> JSONResponse:
    """Отправить тестовое сообщение в Telegram."""
    manager: AlertManager = request.app.state.alerts
    ok, message = await manager.test_telegram()
    if not ok:
        return _watchlist_error(message, 400)
    return JSONResponse({"ok": True, "message": message}, headers=_NO_CACHE)


def create_app() -> Starlette:
    """Собрать ASGI-приложение."""
    routes = [
        Route("/", homepage),
        Route("/api/signals", api_signals),
        Route("/api/signals/clear", api_signals_clear, methods=["POST"]),
        Route("/api/signals/pin", api_signal_pin, methods=["POST"]),
        Route("/api/signals/delete", api_signal_delete, methods=["POST"]),
        Route("/api/signals/{kind}", api_algobigg_signals),
        Route("/api/trend-signals", api_trend_signals),
        Route("/api/signal", api_signal_receive, methods=["POST"]),
        Route("/api/poc-signals", api_poc_signals),
        Route("/api/poc-levels", api_poc_levels),
        Route("/api/poc-signals/confirm", api_poc_confirm, methods=["POST"]),
        Route("/api/poc-signals/clear", api_poc_signals_clear, methods=["POST"]),
        Route("/api/poc-signals/pin", api_poc_signal_pin, methods=["POST"]),
        Route("/api/poc-signals/delete", api_poc_signal_delete, methods=["POST"]),
        Route("/api/auto-trade", api_auto_trade_get),
        Route("/api/auto-trade", api_auto_trade_post, methods=["POST"]),
        Route("/api/scan-mode", api_scan_mode_get),
        Route("/api/scan-mode", api_scan_mode_post, methods=["POST"]),
        Route("/api/impulse-mode", api_impulse_mode_get),
        Route("/api/impulse-mode", api_impulse_mode_post, methods=["POST"]),
        Route("/api/auto-scan", api_auto_scan_get),
        Route("/api/auto-scan", api_auto_scan_post, methods=["POST"]),
        Route("/api/screener-settings/{name}", api_screener_settings_get),
        Route(
            "/api/screener-settings/{name}",
            api_screener_settings_post,
            methods=["POST"],
        ),
        Route("/api/fast01", api_fast01),
        Route("/api/tape", api_tape),
        Route("/api/watchlist", api_watchlist_get),
        Route("/api/watchlist/add", api_watchlist_add, methods=["POST"]),
        Route("/api/watchlist/update", api_watchlist_update, methods=["POST"]),
        Route("/api/watchlist/remove", api_watchlist_remove, methods=["POST"]),
        Route("/api/alerts", api_alerts),
        Route(
            "/api/alerts/settings",
            api_alerts_settings_post,
            methods=["POST"],
        ),
        Route("/api/alerts/add", api_alerts_add, methods=["POST"]),
        Route("/api/alerts/update", api_alerts_update, methods=["POST"]),
        Route("/api/alerts/delete", api_alerts_delete, methods=["POST"]),
        Route("/api/alerts/check", api_alerts_check, methods=["POST"]),
        Route("/api/alerts/test", api_alerts_test, methods=["POST"]),
        Route("/api/scanners", api_scanners_list),
        Route("/api/scanners/{name}", api_alt_scanner),
        Route("/api/scanners/{name}/start", api_alt_scanner_start, methods=["POST"]),
        Route("/api/scanners/{name}/stop", api_alt_scanner_stop, methods=["POST"]),
        Route("/api/scanners/{name}/scan", api_alt_scanner_scan, methods=["POST"]),
        Route(
            "/api/scanners/{name}/symbols",
            api_alt_scanner_symbols,
            methods=["POST"],
        ),
        Route("/api/grid1", api_grid1),
        Route("/api/grid1/mode", api_grid1_mode, methods=["POST"]),
        Route("/api/volatility", api_volatility),
        Route("/api/volatility/scan", api_volatility_scan, methods=["POST"]),
        Route("/api/scan", api_scan_all, methods=["POST"]),
        Route("/api/scan/{name}", api_scan_one, methods=["POST"]),
        Route("/api/scan/{name}/stop", api_scan_stop, methods=["POST"]),
        Route("/api/open-tiger", api_open_tiger, methods=["POST"]),
        Route("/api/positions", api_positions),
        Route("/api/positions/close", api_positions_close, methods=["POST"]),
        Route("/api/robot-health", api_robot_health),
        Route("/api/hold-status", api_hold_status),
        Route("/api/trend-status", api_trend_status),
        Route("/api/health", api_health),
        Route("/api/settings/all", api_settings_all_get),
        Route("/api/settings/all", api_settings_all_post, methods=["POST"]),
        Route("/api/settings/impulse", api_settings_impulse_get),
        Route(
            "/api/settings/impulse",
            api_settings_impulse_post,
            methods=["POST"],
        ),
        Route("/api/robots", api_robots_list),
        Route("/api/bybit/symbols", api_bybit_symbols),
        Route("/api/robots/{name}/start", api_robot_start, methods=["POST"]),
        Route("/api/robots/{name}/stop", api_robot_stop, methods=["POST"]),
        Route("/api/robots/{name}/symbols", api_robot_symbols_get),
        Route(
            "/api/robots/{name}/symbols",
            api_robot_symbols_post,
            methods=["POST"],
        ),
        Route("/api/robots/stop-all", api_robots_stop_all, methods=["POST"]),
        Route("/api/robots/statistics", api_robot_statistics, methods=["GET"]),
        Route(
            "/api/robots/statistics/clear",
            api_robot_statistics_clear,
            methods=["POST"],
        ),
        Route("/favicon.ico", lambda request: Response(status_code=204)),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


def _open_browser(url: str) -> None:
    """Открыть дашборд в браузере по умолчанию."""
    try:
        webbrowser.open(url)
    except OSError as exc:
        logger.warning("Не удалось открыть браузер: %s", exc)


def run(config: DashboardConfig | None = None) -> None:
    """Запустить сервер одной командой."""
    settings = config or DashboardConfig.from_env()
    host = "127.0.0.1" if settings.host in ("0.0.0.0", "::") else settings.host
    url = f"http://{host}:{settings.port}"
    logger.info("Дашборд: %s (скринеры: %s)", url, ", ".join(settings.enabled))
    if settings.open_browser:
        timer = threading.Timer(1.5, _open_browser, args=(url,))
        timer.daemon = True
        timer.start()
    uvicorn.run(
        create_app(),
        host=settings.host,
        port=settings.port,
        log_level="info",
        access_log=False,
    )
