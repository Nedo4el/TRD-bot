"""Адаптеры запуска всех скринеров и нормализация результатов.

Каждый адаптер читает .env своего скринера, сканирует ограниченное
число самых ликвидных пар и возвращает список Signal. Сетевые и
локальные ошибки по отдельным символам не роняют весь прогон.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.bybit_client import Candle
from core.indicators import atr as atr_ind
from core.logger import get_logger
from dashboard import progress
from dashboard.config import PROJECT_ROOT, ScreenerEnv, ScreenerSpec
from dashboard.fetcher import DashboardFetcher
from dashboard.models import Signal, make_signal
from dashboard.settings import AllCoinsSettings, ImpulseSettings

logger = get_logger(__name__)

Worker = Callable[[tuple[str, float]], Awaitable[list[Signal]]]

_STRONG = 10.0
_MEDIUM = 7.0
_WEAK = 5.0


def _now_iso() -> str:
    """Текущее время в UTC (ISO-8601)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _env(spec: ScreenerSpec) -> ScreenerEnv:
    """Прочитать .env скринера."""
    return ScreenerEnv(PROJECT_ROOT / spec.dir_name)


def _impulse_label(move_pct: float) -> str:
    """Словесная оценка силы импульса."""
    if move_pct >= _STRONG:
        return "очень сильный"
    if move_pct >= _MEDIUM:
        return "сильный"
    if move_pct >= _WEAK:
        return "средний"
    return "слабый"


def _new_fetcher(env: ScreenerEnv) -> DashboardFetcher:
    """Fetcher дашборда (общий, с ретраями на 403/429)."""
    return DashboardFetcher(
        api_key=env.string("BYBIT_API_KEY"),
        api_secret=env.string("BYBIT_API_SECRET"),
        testnet=env.boolean("TESTNET", False),
    )


async def _universe(
    fetcher: DashboardFetcher,
    env: ScreenerEnv,
    spec: ScreenerSpec,
    default_turnover: float,
) -> list[tuple[str, float]]:
    """Отфильтровать пары по обороту и обрезать до лимита."""
    min_turnover = env.number("MIN_TURNOVER_24H", default_turnover)
    exclude = set(env.names("EXCLUDE_SYMBOLS", ("BTCUSDT", "ETHUSDT")))
    filtered = await fetcher.get_filtered_symbols(min_turnover)
    return [(sym, tv) for sym, tv in filtered if sym not in exclude][: spec.max_symbols]


async def _batched(
    spec: ScreenerSpec,
    items: list[tuple[str, float]],
    size: int,
    worker: Worker,
) -> list[Signal]:
    """Выполнить worker пачками, переживая ошибки отдельных символов."""
    progress.set_total(spec.name, len(items))
    signals: list[Signal] = []
    for start in range(0, len(items), size):
        batch = items[start : start + size]
        results = await asyncio.gather(
            *(worker(item) for item in batch),
            return_exceptions=True,
        )
        progress.advance(spec.name, len(batch))
        for item, result in zip(batch, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning("Скринер: ошибка по %s: %s", item[0], result)
                continue
            signals.extend(result)
    return signals


async def scan_impulse(spec: ScreenerSpec) -> list[Signal]:
    """Импульс: движение цены за rolling-окно >= min_move_pct."""
    from bot_screener_impulse.scanner import ImpulseConfig, analyze_symbol

    env = _env(spec)
    dash = ImpulseSettings.load()
    if not dash.enabled:
        return []
    cfg = ImpulseConfig(
        min_move_pct=dash.min_move_pct,
        confirmation_candles=dash.confirmation_candles,
        window_sec=dash.window_sec,
        impulse_type=dash.impulse_type,
        max_price=env.number("MAX_PRICE", 0.0),
    )
    timeframe = dash.timeframe or env.string("TIMEFRAME", "1")
    lookback = env.integer("LOOKBACK_BARS", 100)
    fetcher = _new_fetcher(env)
    universe = await _universe(fetcher, env, spec, 30_000_000)

    async def work(item: tuple[str, float]) -> list[Signal]:
        symbol, turnover = item
        candles = await fetcher.get_klines(symbol, timeframe, lookback)
        result = analyze_symbol(
            symbol,
            timeframe,
            candles,
            cfg=cfg,
            turnover_24h=turnover,
        )
        if not result or not result.confirmed or result.move_pct <= 0:
            return []
        return [
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=symbol,
                side=result.direction,
                price=result.price,
                score=min(100.0, result.move_pct * 10),
                label=_impulse_label(result.move_pct),
                turnover_24h=turnover,
                found_at=_now_iso(),
                detail={
                    "move_pct": round(result.move_pct, 2),
                    "timeframe": timeframe,
                    "window_sec": result.window_sec,
                    "impulse_type": cfg.impulse_type,
                },
            )
        ]

    return await _batched(spec, universe, 10, work)


async def scan_klin(spec: ScreenerSpec) -> list[Signal]:
    """Сжатие диапазона: клинья, треугольники, BB/ATR-компрессия."""
    from bot_screener_klin.scanner import scan_symbol

    env = _env(spec)
    timeframes = env.names("TIMEFRAMES", ("1", "3", "5"))
    lookback = env.integer("LOOKBACK_BARS", 50)
    min_score = env.integer("MIN_SCORE", 40)
    max_price = env.number("MAX_PRICE", 0.0)
    spread_max = env.number("SPREAD_MAX_PCT", 0.05)
    fetcher = _new_fetcher(env)
    universe = await _universe(fetcher, env, spec, 10_000_000)
    spread_cache: dict[str, float] = {}

    async def work(item: tuple[str, float]) -> list[Signal]:
        symbol, turnover = item
        found: list[Signal] = []
        for timeframe in timeframes:
            candles = await fetcher.get_klines(symbol, timeframe, lookback)
            if not candles:
                continue
            if max_price > 0 and candles[-1]["close"] > max_price:
                continue
            spread = spread_cache.get(symbol)
            if spread is None:
                spread = await fetcher.get_spread(symbol)
                spread_cache[symbol] = spread
            if spread > spread_max:
                continue
            result = scan_symbol(
                symbol,
                f"{timeframe}m",
                candles,
                turnover_24h=turnover,
                spread_pct=spread,
            )
            if not result.squeeze_type or result.score < min_score:
                continue
            found.append(
                make_signal(
                    screener=spec.name,
                    title=spec.title,
                    symbol=symbol,
                    side=result.direction or "NEUTRAL",
                    price=result.price,
                    score=result.score,
                    label=result.squeeze_type.value,
                    turnover_24h=turnover,
                    found_at=_now_iso(),
                    detail={
                        "timeframe": f"{timeframe}m",
                        "adx": round(result.adx_value, 1),
                        "atr_pct": round(result.atr_percent, 2),
                        "bb_width": round(result.bb_width, 2),
                        "stop": round(result.stop_loss, 8),
                        "take": round(result.take_profit, 8),
                    },
                )
            )
        return found

    return await _batched(spec, universe, 10, work)


async def scan_uzkiy(spec: ScreenerSpec) -> list[Signal]:
    """Узкий диапазон: доля тихих свечей в выборке."""
    from bot_screener_uzkiy.scanner import ScanConfig, analyze_symbol

    env = _env(spec)
    cfg = ScanConfig(max_price=env.number("MAX_PRICE", 0.0))
    timeframe = env.string("TIMEFRAME", "1")
    lookback = env.integer("LOOKBACK_BARS", 100)
    fetcher = _new_fetcher(env)
    universe = await _universe(fetcher, env, spec, 30_000_000)

    async def work(item: tuple[str, float]) -> list[Signal]:
        symbol, turnover = item
        candles = await fetcher.get_klines(symbol, timeframe, lookback)
        result = analyze_symbol(
            symbol,
            timeframe,
            candles,
            cfg=cfg,
            turnover_24h=turnover,
        )
        if result.price <= 0:
            return []
        quiet_ratio = result.quiet_candles / max(1, result.total_candles)
        return [
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=symbol,
                price=result.price,
                score=round(quiet_ratio * 100, 1),
                label=result.status,
                turnover_24h=turnover,
                found_at=_now_iso(),
                detail={
                    "timeframe": timeframe,
                    "avg_width_pct": round(result.avg_width_pct, 2),
                    "max_width_pct": round(result.max_width_pct, 2),
                    "quiet": f"{result.quiet_candles}/{result.total_candles}",
                },
            )
        ]

    return await _batched(spec, universe, 10, work)


async def scan_krugloe(spec: ScreenerSpec) -> list[Signal]:
    """Круглые числа: близость цены к психологическому уровню."""
    from bot_screener_krugloe.scanner import scan_symbol

    env = _env(spec)
    timeframe = env.string("TIMEFRAME", "5")
    proximity = max(0.01, env.number("PROXIMITY_PCT", 5.0))
    max_price = env.number("MAX_PRICE", 0.0)
    fetcher = _new_fetcher(env)
    universe = await _universe(fetcher, env, spec, 10_000_000)

    async def work(item: tuple[str, float]) -> list[Signal]:
        symbol, turnover = item
        candles = await fetcher.get_klines(symbol, timeframe, 1)
        if not candles:
            return []
        result = scan_symbol(
            symbol,
            f"{timeframe}m",
            candles[-1]["close"],
            proximity_pct=proximity,
            max_price=max_price,
            turnover_24h=turnover,
        )
        if result is None:
            return []
        score = 100.0 * (1 - result.proximity_pct / proximity)
        return [
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=symbol,
                price=result.price,
                score=round(max(0.0, min(100.0, score)), 1),
                label=f"уровень {result.level:g}",
                turnover_24h=turnover,
                found_at=_now_iso(),
                detail={
                    "level": result.level,
                    "distance_pct": result.proximity_pct,
                    "up": result.nearest_up,
                    "down": result.nearest_down,
                },
            )
        ]

    return await _batched(spec, universe, 10, work)


async def scan_trend(spec: ScreenerSpec) -> list[Signal]:
    """Тренд по HTF EMA + ADX/DI — те же данные, что у robot_trend."""
    from bot_screener_trend.scanner import ScanConfig, analyze_symbol

    env = _env(spec)
    min_turnover = env.number("MIN_TURNOVER_24H", 10_000_000)
    exclude = env.names("EXCLUDE_SYMBOLS", ())
    cfg = ScanConfig(
        ema_fast=env.integer("EMA_FAST", 23),
        ema_slow=env.integer("EMA_SLOW", 50),
        ema_macro=env.integer("EMA_MACRO", 200),
        adx_period=env.integer("ADX_PERIOD", 14),
        adx_threshold=env.number("ADX_THRESHOLD", 26.0),
        min_turnover_24h=min_turnover,
        max_price=env.number("MAX_PRICE", 0.0),
        exclude_symbols=exclude,
    )
    timeframe = env.string("TIMEFRAME", "5")
    lookback = env.integer("LOOKBACK_BARS", 300)
    htf_timeframe = env.string("HTF_TIMEFRAME", "60")
    htf_lookback = env.integer("HTF_LOOKBACK_BARS", 300)
    fetcher = _new_fetcher(env)
    universe = await _universe(fetcher, env, spec, min_turnover)

    async def work(item: tuple[str, float]) -> list[Signal]:
        symbol, turnover = item
        candles = await fetcher.get_klines(symbol, timeframe, limit=lookback)
        if not candles:
            return []
        candles.sort(key=lambda candle: candle["open_time"])
        htf = await fetcher.get_klines(symbol, htf_timeframe, limit=htf_lookback)
        if not htf:
            return []
        htf.sort(key=lambda candle: candle["open_time"])
        result = analyze_symbol(
            symbol,
            candles,
            cfg=cfg,
            timeframe=timeframe,
            turnover_24h=turnover,
            htf_candles=htf,
            htf_timeframe=htf_timeframe,
        )
        if result is None:
            return []
        side = "LONG" if result.trend == "UP" else "SHORT"
        label = "восходящий" if result.trend == "UP" else "нисходящий"
        return [
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=symbol,
                side=side,
                price=result.price,
                score=min(100.0, float(result.score)),
                label=label,
                turnover_24h=turnover,
                found_at=_now_iso(),
                detail={
                    "timeframe": timeframe,
                    "htf_timeframe": result.htf_timeframe,
                    "htf_adx": round(result.htf_adx, 1),
                    "ema_fast": round(result.ema_fast, 6),
                    "ema_slow": round(result.ema_slow, 6),
                    "spread_pct": round(result.spread_pct, 2),
                    "adx": round(result.adx_value, 1),
                    "di_plus": round(result.di_plus, 1),
                    "di_minus": round(result.di_minus, 1),
                },
            )
        ]

    return await _batched(spec, universe, 5, work)


async def scan_flat(spec: ScreenerSpec) -> list[Signal]:
    """Флэт POC/VA: касание уровня сетки — те же правила, что у robot_flat.

    Параметры (окно POC, value area, ADX-гейт, шаг сетки, SL/TP) читаются из
    ``robot_flat/.env``, поэтому скринер показывает те же входы, что и робот.
    Берём закрытые свечи: последнюю незакрытую свечу отбрасываем, как в живом
    цикле ``OrderFlow``.
    """
    from robot_flat.strategy import FlatParams, FlatStrategy

    env = _env(spec)
    params = FlatParams.from_values(env.as_mapping())
    timeframe = env.string("TIMEFRAME", "5")
    lookback = max(120, params.adx_period * 4)
    fetcher = _new_fetcher(env)
    universe = await _universe(fetcher, env, spec, 30_000_000)

    async def work(item: tuple[str, float]) -> list[Signal]:
        symbol, turnover = item
        raw = await fetcher.get_klines(symbol, timeframe, lookback)
        if len(raw) < 2:
            return []
        rows = sorted(raw, key=lambda row: int(row["open_time"]))
        candles = [
            Candle(
                open_time=int(row["open_time"]),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
            )
            for row in rows[:-1]
        ]
        strategy = FlatStrategy(params)
        decision = strategy.check_signal(candles)
        if decision.action not in ("buy", "sell"):
            return []
        entry = decision.entry_price or 0.0
        side = "LONG" if decision.action == "buy" else "SHORT"
        detail: dict[str, Any] = {
            "timeframe": timeframe,
            "entry": round(entry, 8),
            "stop": round(decision.stop_loss or 0.0, 8),
            "tp1": round(decision.take_profit or 0.0, 8),
            "tp2": round(decision.take_profit2 or 0.0, 8),
            "reason": decision.reason,
        }
        profile = strategy.profile
        if profile is not None:
            detail.update(
                poc=round(profile.poc, 8),
                val=round(profile.val, 8),
                vah=round(profile.vah, 8),
            )
        return [
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=symbol,
                side=side,
                price=entry,
                score=None,
                label=f"сетка {side.lower()} @ {entry:g}",
                turnover_24h=turnover,
                found_at=_now_iso(),
                detail=detail,
            )
        ]

    return await _batched(spec, universe, 10, work)


async def scan_pump(spec: ScreenerSpec) -> list[Signal]:
    """Накопление: вероятность памп-движения по набору факторов."""
    from bot_screener_pump.scanner import (
        AccumulationConfig,
        analyze_symbol,
        passes_basic_filters,
    )

    env = _env(spec)
    cfg = AccumulationConfig(
        analysis_period=env.integer("ANALYSIS_PERIOD", 100),
        volume_lookback=env.integer("VOLUME_LOOKBACK", 20),
        obv_divergence_lookback=env.integer("OBV_LOOKBACK", 30),
        bb_period=env.integer("BB_PERIOD", 20),
        bb_dev=env.number("BB_DEV", 2.0),
        rsi_period=env.integer("RSI_PERIOD", 14),
        smart_money_lookback=env.integer("SMART_MONEY_LOOKBACK", 7),
        max_price=env.number("MAX_PRICE", 0.03),
        min_total_volume_usd=env.number("MIN_TOTAL_VOLUME_USD", 50_000_000),
        range_max=env.number("RANGE_MAX", 999.0),
        range_min=env.number("RANGE_MIN", 0.0),
        volume_spike=env.number("VOLUME_SPIKE", 0.0),
        bb_compression=env.number("BB_COMPRESSION", 999.0),
        min_volume_usd=env.number("MIN_VOLUME_USD", 0.0),
        min_trades=env.integer("MIN_TRADES", 0),
        max_spread=env.number("MAX_SPREAD", 999.0),
        min_days_listed=env.integer("MIN_DAYS_LISTED", 0),
        max_volatility_3d=env.number("MAX_VOLATILITY_3D", 999.0),
        max_drop_7d=env.number("MAX_DROP_7D", 999.0),
        min_pump_probability=env.number("MIN_PUMP_PROBABILITY", 0.0),
        weight_range=env.number("WEIGHT_RANGE", 0.0),
        weight_volume=env.number("WEIGHT_VOLUME", 0.0),
        weight_obv=env.number("WEIGHT_OBV", 0.0),
        weight_bb=env.number("WEIGHT_BB", 0.0),
        weight_smart_money=env.number("WEIGHT_SMART_MONEY", 0.0),
        weight_outflow=env.number("WEIGHT_OUTFLOW", 0.0),
        weight_rsi=env.number("WEIGHT_RSI", 0.0),
        weight_liquidity=env.number("WEIGHT_LIQUIDITY", 0.0),
    )
    threshold = max(0.3, cfg.min_pump_probability)
    timeframe = env.string("TIMEFRAME", "1D")
    lookback = env.integer("LOOKBACK_BARS", 100)
    fetcher = _new_fetcher(env)
    universe = await _universe(fetcher, env, spec, 1_000_000)
    spread_cache: dict[str, float] = {}

    async def work(item: tuple[str, float]) -> list[Signal]:
        symbol, turnover = item
        candles = await fetcher.get_klines(symbol, timeframe, lookback)
        if not candles:
            return []
        passed, _ = passes_basic_filters(candles=candles, cfg=cfg)
        if not passed:
            return []
        spread = spread_cache.get(symbol)
        if spread is None:
            spread = await fetcher.get_spread(symbol)
            spread_cache[symbol] = spread
        result = analyze_symbol(
            symbol,
            timeframe,
            candles,
            cfg=cfg,
            spread_pct=spread,
            turnover_24h=turnover,
        )
        if result.pump_probability < threshold:
            return []
        return [
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=symbol,
                price=result.price,
                score=round(result.pump_probability * 100, 1),
                label=result.status,
                turnover_24h=turnover,
                found_at=_now_iso(),
                detail={
                    "timeframe": timeframe,
                    "range_pct": round(result.range_pct, 2),
                    "spread_pct": round(result.spread_pct, 3),
                },
            )
        ]

    return await _batched(spec, universe, 10, work)


async def scan_all_coins(spec: ScreenerSpec) -> list[Signal]:
    """Все монеты: ATR(14) + volume trend + Δ24ч, сортировка по ATR."""
    settings = AllCoinsSettings.load()
    if not settings.enabled:
        return []

    env = _env(spec)
    fetcher = DashboardFetcher(
        api_key=env.string("BYBIT_API_KEY"),
        api_secret=env.string("BYBIT_API_SECRET"),
        testnet=env.boolean("TESTNET", False),
    )

    tickers = await fetcher.get_tickers()
    if not tickers:
        return []

    exclude = set(settings.exclude_symbols)
    candidates: list[dict] = []
    for t in tickers:
        symbol = str(t.get("symbol", ""))
        if not symbol.endswith("USDT") or symbol in exclude:
            continue
        try:
            turnover = float(t.get("turnover24h", "0"))
        except (ValueError, TypeError):
            continue
        if turnover < settings.min_turnover_24h:
            continue
        try:
            change_pct = float(t.get("priceChangePercent", "0"))
        except (ValueError, TypeError):
            change_pct = 0.0
        if abs(change_pct) < settings.min_abs_change_24h:
            continue
        last_price = float(t.get("lastPrice", "0"))
        if last_price <= 0:
            continue
        if settings.price_filter_enabled and last_price > settings.max_price_usd:
            continue
        candidates.append(
            {
                "symbol": symbol,
                "turnover": turnover,
                "change_pct": round(change_pct, 2),
                "price": last_price,
                "atr_pct": None,
                "vol_trend": None,
            }
        )

    candidates.sort(key=lambda x: x["turnover"], reverse=True)
    candidates = candidates[: settings.max_symbols]
    progress.set_total(spec.name, len(candidates))

    atr_period = settings.atr_period
    tf = settings.timeframe
    kline_limit = atr_period + 6

    async def enrich_all() -> None:
        """ATR + volume trend для всех кандидатов батчами по 10."""
        items = list(candidates)
        for start in range(0, len(items), 10):
            batch = items[start : start + 10]

            async def one(item: dict) -> None:
                candles = await fetcher.get_klines(item["symbol"], tf, kline_limit)
                if len(candles) >= atr_period + 1:
                    highs = [float(c["high"]) for c in candles]
                    lows = [float(c["low"]) for c in candles]
                    closes = [float(c["close"]) for c in candles]
                    atrs = atr_ind(highs, lows, closes, atr_period)
                    if atrs:
                        item["atr_pct"] = round(atrs[-1] / closes[-1] * 100, 2)
                if len(candles) >= 2:
                    prev_vol = float(candles[-2].get("volume", 0))
                    cur_vol = float(candles[-1].get("volume", 0))
                    if prev_vol > 0:
                        item["vol_trend"] = round(
                            (cur_vol - prev_vol) / prev_vol * 100, 1
                        )

            await asyncio.gather(*(one(item) for item in batch))
            progress.advance(spec.name, len(batch))

    await enrich_all()

    signals: list[Signal] = []
    for item in candidates:
        atr_pct = item.get("atr_pct")
        vol_trend = item.get("vol_trend")
        label = "—"
        if atr_pct is not None:
            label = f"ATR {atr_pct:.1f}%"
            if vol_trend is not None:
                label += f" · vol {vol_trend:+.0f}%"
        label += f" · Δ{item['change_pct']:+.1f}%"
        signals.append(
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=item["symbol"],
                side="NEUTRAL",
                price=item["price"],
                score=100.0,
                label=label,
                turnover_24h=item["turnover"],
                found_at=_now_iso(),
                detail={
                    "change_24h_pct": item["change_pct"],
                    "atr_pct": atr_pct,
                    "volume_trend_pct": vol_trend,
                    "timeframe": tf,
                },
            )
        )

    signals.sort(key=_all_coins_sort_key(settings.sort_mode))

    if settings.volume_trend == "up":
        signals = [s for s in signals if (s.detail.get("volume_trend_pct") or 0) > 0]
    elif settings.volume_trend == "down":
        signals = [s for s in signals if (s.detail.get("volume_trend_pct") or 0) < 0]

    return signals


def _all_coins_sort_key(sort_mode: str) -> Callable[[Signal], Any]:
    """Ключ сортировки для «Все монеты»: None — в конец (desc) / начало (asc)."""

    def _key(s: Signal) -> Any:
        atr = s.detail.get("atr_pct")
        chg = s.detail.get("change_24h_pct", 0)
        vol = s.detail.get("volume_trend_pct")
        if sort_mode == "atr_desc":
            return (atr is None, -(atr or 0.0))
        if sort_mode == "atr_asc":
            return (atr is not None, atr if atr is not None else 999.0)
        if sort_mode == "change_desc":
            return -chg
        if sort_mode == "change_asc":
            return chg
        if sort_mode == "turnover_desc":
            return -s.turnover_24h
        if sort_mode == "vol_trend_desc":
            return (vol is None, -(vol or 0.0))
        if sort_mode == "vol_trend_asc":
            return (vol is not None, vol if vol is not None else 999.0)
        return 0

    return _key


async def scan_zakonomer(spec: ScreenerSpec) -> list[Signal]:
    """Закономерность: частота прострелов >= SPIKE_PCT за период."""
    from bot_screener_zakonomer.scanner import SpikeConfig, analyze_symbol

    env = _env(spec)
    min_turnover = env.number("MIN_TURNOVER_24H", 30_000_000)
    exclude = env.names("EXCLUDE_SYMBOLS", ())
    lookback_days = env.integer("LOOKBACK_DAYS", 30)
    timeframe = env.string("TIMEFRAME", "1")
    cfg = SpikeConfig(
        spike_pct=env.number("SPIKE_PCT", 0.03),
        window_sec=env.integer("SPIKE_WINDOW_SEC", 20),
        cooldown_sec=env.integer("SPIKE_COOLDOWN_SEC", 60),
        lookback_days=lookback_days,
        interval=timeframe,
        min_turnover_24h=min_turnover,
        max_price=env.number("MAX_PRICE", 0.0),
        exclude_symbols=exclude,
    )
    fetcher = _new_fetcher(env)
    universe = await _universe(fetcher, env, spec, min_turnover)
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - lookback_days * 24 * 3600 * 1000

    async def work(item: tuple[str, float]) -> list[Signal]:
        symbol, turnover = item
        candles = await fetcher.get_klines_range(
            symbol=symbol,
            interval=timeframe,
            start_ms=start_ms,
            end_ms=now_ms,
            limit=1000,
        )
        if not candles:
            return []
        stats = analyze_symbol(symbol, candles, cfg=cfg)
        if stats is None or stats.total <= 0:
            return []
        if stats.longs > stats.shorts:
            side = "LONG"
        elif stats.shorts > stats.longs:
            side = "SHORT"
        else:
            side = "NEUTRAL"
        last_spike = stats.spikes[-1] if stats.spikes else None
        return [
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=symbol,
                side=side,
                price=last_spike.price if last_spike else 0.0,
                score=min(100.0, stats.total * 5.0),
                label=f"{stats.total} спайков",
                turnover_24h=turnover,
                found_at=_now_iso(),
                detail={
                    "longs": stats.longs,
                    "shorts": stats.shorts,
                    "days": lookback_days,
                    "max_bar_range_pct": round(
                        stats.max_bar_range_pct,
                        2,
                    ),
                    "last_spike": (
                        {
                            "ts_ms": last_spike.ts_ms,
                            "direction": last_spike.direction,
                            "move_pct": round(last_spike.move_pct, 2),
                        }
                        if last_spike
                        else None
                    ),
                },
            )
        ]

    return await _batched(spec, universe, 5, work)


def _refresh_poc(symbol: str, env_file: Path) -> Any:
    """Посчитать POC одного символа (sync: вызывается из потока)."""
    from bot_screener_yrovni.poc_scanner.config import POCConfig
    from bot_screener_yrovni.poc_scanner.scanner import POCScanner

    scanner = POCScanner(POCConfig.from_env(symbol, env_file), symbol)
    try:
        return scanner.refresh()
    finally:
        scanner.close()


async def _poc_universe(
    fetcher: DashboardFetcher,
    env: ScreenerEnv,
    settings: AllCoinsSettings,
) -> list[str]:
    """Символы POC: явные POC_SYMBOLS + рынок по общему фильтру дашборда."""
    manual = [symbol.upper() for symbol in env.names("POC_SYMBOLS", ())]
    exclude = set(settings.exclude_symbols) | set(manual)
    market: list[tuple[str, float]] = []
    for ticker in await fetcher.get_tickers():
        symbol = str(ticker.get("symbol", ""))
        if not symbol.endswith("USDT") or symbol in exclude:
            continue
        try:
            turnover = float(ticker.get("turnover24h", "0"))
            change = float(ticker.get("priceChangePercent", "0"))
            price = float(ticker.get("lastPrice", "0"))
        except (TypeError, ValueError):
            continue
        if turnover < settings.min_turnover_24h or price <= 0:
            continue
        if settings.price_filter_enabled and price > settings.max_price_usd:
            continue
        if abs(change) < settings.min_abs_change_24h:
            continue
        market.append((symbol, turnover))
    market.sort(key=lambda item: item[1], reverse=True)
    ordered = manual + [symbol for symbol, _ in market]
    return ordered[: settings.max_symbols]


async def scan_poc(spec: ScreenerSpec) -> list[Signal]:
    """Уровни POC: рынок по общему фильтру дашборда, сигнал при входе в зону.

    Явные ``POC_SYMBOLS`` сканируются всегда, остальные — по настройкам
    панели «Все монеты» (оборот, исключения, Δ24ч, число монет). История и
    состояние зоны лежат в ``data/poc_history.sqlite``, поэтому повторные
    сканы быстрые — качается только хвост.
    """
    env = _env(spec)
    env_file = PROJECT_ROOT / "bot_screener_yrovni" / ".env"
    settings = AllCoinsSettings.load()
    symbols = await _poc_universe(_new_fetcher(env), env, settings)
    if not symbols:
        return []
    progress.set_total(spec.name, len(symbols))
    signals: list[Signal] = []
    failed = 0
    for symbol in symbols:
        try:
            found = await asyncio.to_thread(_refresh_poc, symbol, env_file)
        except Exception as exc:  # noqa: BLE001 — символ не должен ронять скан
            logger.warning("POC: ошибка по %s: %s", symbol, exc)
            failed += 1
            progress.advance(spec.name)
            continue
        progress.advance(spec.name)
        if found is None:
            continue
        side = "LONG" if found.direction == "long" else "SHORT"
        signals.append(
            make_signal(
                screener=spec.name,
                title=spec.title,
                symbol=found.symbol,
                side=side,
                price=found.entry_price,
                score=None,
                label=f"кластер {found.entry_price:g} "
                f"({found.distance_pct * 100:.2f} % от уровня)",
                turnover_24h=0.0,
                found_at=found.ts,
                detail={
                    "signal_id": found.signal_id,
                    "price": round(found.price, 8),
                    "distance_pct": round(found.distance_pct, 6),
                    "zone_pct": round(found.zone_pct, 6),
                    "windows": ",".join(found.windows),
                    "volume": round(found.volume, 2),
                },
            )
        )
    if failed == len(symbols):
        # Ни один символ не посчитан — это сбой, а не «сигналов нет»:
        # иначе live-скринер сотрёт сигналы из-за недоступной биржи.
        raise RuntimeError(f"POC: недоступны все символы ({failed}/{len(symbols)})")
    return signals


ADAPTERS: dict[str, Callable[[ScreenerSpec], Awaitable[list[Signal]]]] = {
    "impulse": scan_impulse,
    "klin": scan_klin,
    "uzkiy": scan_uzkiy,
    "krugloe": scan_krugloe,
    "trend": scan_trend,
    "flat": scan_flat,
    "pump": scan_pump,
    "zakonomer": scan_zakonomer,
    "yrovni": scan_poc,
    "all": scan_all_coins,
}
