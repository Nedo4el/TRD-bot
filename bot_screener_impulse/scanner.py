"""Скринер импульсов: резкое движение цены за rolling-окно.

Режимы:
- "candle" — тело свечи (close - open) / open >= min_move_pct
- "price"  — движение цены за rolling-окно window_sec (5 или 60 сек)

Логика:
- LONG: цена выросла на min_move_pct и более за окно
- SHORT: цена упала на min_move_pct и более за окно
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))

from core.logger import get_logger

logger = get_logger(__name__)


# Нас интересуют только свежие импульсы: движение в последних 1–3 свечах.
MAX_FRESH_CANDLES = 3


@dataclass
class ImpulseConfig:
    min_move_pct: float = 4.0
    confirmation_candles: int = 0
    window_sec: int = 60
    impulse_type: str = "price"
    max_price: float = 0.0
    fresh_candles: int = MAX_FRESH_CANDLES


@dataclass
class ImpulseSignal:
    symbol: str
    timeframe: str
    price: float
    direction: str = ""
    move_pct: float = 0.0
    confirmed: bool = False
    turnover_24h: float = 0.0
    signal_time: str = ""
    window_sec: int = 60
    # Начало свечи, в которой найден импульс (мс, UTC) — для проверки свежести.
    open_time_ms: int = 0


def analyze_symbol(
    symbol: str,
    timeframe: str,
    candles: list[dict],
    *,
    cfg: ImpulseConfig | None = None,
    turnover_24h: float = 0.0,
) -> ImpulseSignal | None:
    if cfg is None:
        cfg = ImpulseConfig()

    # Bybit отдаёт свечи от новых к старым, остальные расчёты — от старых к новым.
    candles = sorted(candles, key=lambda candle: int(candle["open_time"]))

    if cfg.impulse_type == "price":
        return _analyze_price_window(symbol, timeframe, candles, cfg, turnover_24h)
    return _analyze_candle_body(symbol, timeframe, candles, cfg, turnover_24h)


def _analyze_price_window(
    symbol: str,
    timeframe: str,
    candles: list[dict],
    cfg: ImpulseConfig,
    turnover_24h: float,
) -> ImpulseSignal | None:
    """Движение цены за rolling-окно window_sec (последние свечи)."""
    if len(candles) < 2:
        return None

    last_idx = len(candles) - 1
    now_ms = int(candles[-1]["open_time"])
    cutoff_ms = now_ms - cfg.window_sec * 1000

    # Находим самую старую свечу, которая ещё попадает в окно.
    base_idx = 0
    for i in range(last_idx, -1, -1):
        if int(candles[i]["open_time"]) <= cutoff_ms:
            base_idx = i
            break

    # Но окно не должно уходить в прошлое дальше last N свечей:
    # импульс, начавшийся 2–3 свечи назад, ещё свежий, а старее — уже нет.
    fresh = max(1, min(MAX_FRESH_CANDLES, int(cfg.fresh_candles)))
    base_idx = max(base_idx, last_idx - fresh)

    base_price = float(candles[base_idx]["close"])
    if base_price <= 0:
        return None

    current_price = float(candles[-1]["close"])
    if current_price <= 0:
        return None
    if cfg.max_price > 0 and current_price > cfg.max_price:
        return None

    move_pct = (current_price - base_price) / base_price * 100.0
    if abs(move_pct) < cfg.min_move_pct:
        return None

    direction = "LONG" if move_pct > 0 else "SHORT"

    return ImpulseSignal(
        symbol=symbol,
        timeframe=timeframe,
        price=current_price,
        direction=direction,
        move_pct=round(abs(move_pct), 2),
        confirmed=True,
        turnover_24h=turnover_24h,
        signal_time=datetime.now(MSK).strftime("%H:%M:%S"),
        window_sec=cfg.window_sec,
        open_time_ms=now_ms,
    )


def _analyze_candle_body(
    symbol: str,
    timeframe: str,
    candles: list[dict],
    cfg: ImpulseConfig,
    turnover_24h: float,
) -> ImpulseSignal | None:
    """Тело свечи (close - open) / open >= min_move_pct."""
    min_candles = cfg.confirmation_candles + 2
    if len(candles) < min_candles:
        return None

    search_end = len(candles) - cfg.confirmation_candles

    # Только последние N свечей: старые импульсы (2–3+ минуты назад) не нужны.
    fresh = max(1, min(MAX_FRESH_CANDLES, int(cfg.fresh_candles)))
    start = max(1, search_end - fresh)

    for i in range(search_end - 1, start - 1, -1):
        c = candles[i]
        op = float(c["open"])
        cl = float(c["close"])

        if op <= 0:
            continue

        body = cl - op
        move_pct = abs(body) / op * 100

        if move_pct < cfg.min_move_pct:
            continue
        if cfg.max_price > 0 and cl > cfg.max_price:
            continue

        direction = "LONG" if cl > op else "SHORT"

        confirmed = _check_confirmation(candles, i, cfg.confirmation_candles, direction)
        if not confirmed:
            continue

        return ImpulseSignal(
            symbol=symbol,
            timeframe=timeframe,
            price=cl,
            direction=direction,
            move_pct=round(move_pct, 2),
            confirmed=True,
            turnover_24h=turnover_24h,
            signal_time=datetime.now(MSK).strftime("%H:%M:%S"),
            open_time_ms=int(c["open_time"]),
        )

    return None


def _check_confirmation(
    candles: list[dict],
    impulse_idx: int,
    num_candles: int,
    direction: str,
) -> bool:
    """Следующие свечи не перекрывают тело импульса."""
    body_top = max(
        float(candles[impulse_idx]["open"]), float(candles[impulse_idx]["close"])
    )
    body_bottom = min(
        float(candles[impulse_idx]["open"]), float(candles[impulse_idx]["close"])
    )

    for j in range(1, num_candles + 1):
        idx = impulse_idx + j
        if idx >= len(candles):
            return False

        c = candles[idx]
        if direction == "LONG" and float(c["low"]) < body_bottom:
            return False
        if direction == "SHORT" and float(c["high"]) > body_top:
            return False

    return True
