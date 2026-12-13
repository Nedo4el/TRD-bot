"""Чистая логика Fast01: индикаторы, фильтры, сигнал, ведение позиции.

Здесь нет сети и asyncio — всё проверяется юнит-тестами без биржи.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import pandas as pd

from core.indicators import atr, ema, rsi
from robot_fast01.config import Fast01Config

# Причины пропуска (пишутся в журнал FILTER_SKIP)
ATR_LOW = "atr_low"
ATR_HIGH = "atr_high"
SPREAD = "spread"
VOLUME = "volume"
VOLUME_24H = "volume_24h"
NO_DATA = "no_data"
SIZE = "size"

LONG = "long"
SHORT = "short"


@dataclass
class Position:
    """Открытая позиция и состояние трейлинга."""

    symbol: str
    side: str  # "long" | "short"
    entry: float
    qty: float
    opened_at: float
    peak: float  # лучшая цена после входа: max для long, min для short
    stop_price: float
    take_price: float
    trail_active: bool = False
    trail_stop: float = 0.0
    stop_order_id: str = ""  # id серверного страховочного стопа
    order_ids: dict[str, str] = field(default_factory=dict)


# ============================ Индикаторы ============================


def _pad(values: list[float], size: int) -> list[float]:
    """Выровнять ряд индикатора по длине свечей (NaN в начале)."""
    return [math.nan] * (size - len(values)) + values


def calc_indicators(df: pd.DataFrame, cfg: Fast01Config) -> pd.DataFrame:
    """Добавить в DataFrame колонки EMA, RSI, ATR и ATR% от цены.

    Ожидает колонки ``open``, ``high``, ``low``, ``close``, ``volume``.
    Возвращает копию: исходные данные не меняются.
    """
    out = df.copy()
    size = len(out)
    if size == 0:
        return out
    closes = out["close"].astype(float).tolist()
    highs = out["high"].astype(float).tolist()
    lows = out["low"].astype(float).tolist()

    fast = ema(closes, cfg.ema_fast)
    slow = ema(closes, cfg.ema_slow)
    strength = rsi(closes, cfg.rsi_period)
    volatility = atr(highs, lows, closes, cfg.atr_period)

    out["ema_fast"] = _pad(fast, size)
    out["ema_slow"] = _pad(slow, size)
    out["rsi"] = _pad(strength, size)
    out["atr"] = _pad(volatility, size)
    out["atr_pct"] = out["atr"] / out["close"]
    return out


def _last(df: pd.DataFrame, column: str) -> float:
    """Последнее значение колонки (NaN, если строки нет)."""
    if df.empty or column not in df:
        return math.nan
    return float(df[column].iloc[-1])


# ============================= Фильтры =============================


def filter_reason(
    cfg: Fast01Config,
    df: pd.DataFrame,
    *,
    spread_pct: float,
    volume_usd: float,
    turnover_24h: float,
    symbol: str = "",
) -> str | None:
    """Проверить фильтры монеты. None — можно торговать, иначе причина.

    Args:
        cfg: параметры бота.
        df: свечи с уже посчитанными индикаторами.
        spread_pct: (ask - bid) / mid.
        volume_usd: оборот последней 1m-свечи в USDT.
        turnover_24h: оборот за 24 часа в USDT.
        symbol: инструмент (для per-symbol порога объёма).
    """
    atr_pct = _last(df, "atr_pct")
    if math.isnan(atr_pct):
        return NO_DATA
    if atr_pct < cfg.min_atr_pct:
        return ATR_LOW
    if atr_pct > cfg.max_atr_pct:
        return ATR_HIGH
    if math.isnan(spread_pct) or spread_pct > cfg.max_spread_pct:
        return SPREAD
    if volume_usd < cfg.min_volume_usd_for(symbol):
        return VOLUME
    if turnover_24h < cfg.min_24h_volume_usd:
        return VOLUME_24H
    return None


# ============================== Сигнал ==============================


def generate_signal(cfg: Fast01Config, df: pd.DataFrame) -> str | None:
    """Сигнал на вход: "long", "short" или None.

    LONG:  EMA9 > EMA21, RSI(14) > 55, close > close[1].
    SHORT: EMA9 < EMA21, RSI(14) < 45, close < close[1].
    """
    if len(df) < 2:
        return None
    row = df.iloc[-1]
    prev_close = float(df["close"].iloc[-2])
    fast = float(row["ema_fast"])
    slow = float(row["ema_slow"])
    strength = float(row["rsi"])
    close = float(row["close"])
    if any(math.isnan(value) for value in (fast, slow, strength)):
        return None

    if fast > slow and strength > cfg.rsi_long_min and close > prev_close:
        return LONG
    if fast < slow and strength < cfg.rsi_short_max and close < prev_close:
        return SHORT
    return None


# ========================= Управление позицией =========================


def pnl_pct(position: Position, price: float) -> float:
    """Прибыль позиции в долях от входа (0.01 = +1%)."""
    if position.side == LONG:
        return (price - position.entry) / position.entry
    return (position.entry - price) / position.entry


def pnl_usd(position: Position, price: float) -> float:
    """Прибыль позиции в USDT."""
    if position.side == LONG:
        return (price - position.entry) * position.qty
    return (position.entry - price) * position.qty


def make_position(
    cfg: Fast01Config,
    symbol: str,
    side: str,
    entry: float,
    qty: float,
    opened_at: float,
) -> Position:
    """Собрать позицию с уровнями стопа и тейка от цены входа."""
    if side == LONG:
        stop_price = entry * (1 - cfg.stop_pct)
        take_price = entry * (1 + cfg.take_pct)
    else:
        stop_price = entry * (1 + cfg.stop_pct)
        take_price = entry * (1 - cfg.take_pct)
    return Position(
        symbol=symbol,
        side=side,
        entry=entry,
        qty=qty,
        opened_at=opened_at,
        peak=entry,
        stop_price=stop_price,
        take_price=take_price,
    )


def update_position(
    position: Position,
    price: float,
    cfg: Fast01Config,
) -> str | None:
    """Пересчитать трейлинг и вернуть причину выхода: stop/trail/take/None.

    Порядок проверок: жёсткий стоп → тейк → трейлинг. Функция меняет
    ``peak``, ``trail_active`` и ``trail_stop`` у позиции.
    """
    move = pnl_pct(position, price)

    # 1. Жёсткий стоп — всегда первым (сравнение цен, без ошибок округления)
    hard_stop = price <= position.stop_price
    if position.side == SHORT:
        hard_stop = price >= position.stop_price
    if hard_stop:
        return "stop"

    # 2. Тейк: цель достигнута — закрываем
    take_hit = price >= position.take_price
    if position.side == SHORT:
        take_hit = price <= position.take_price
    if take_hit:
        return "take"

    # 3. Трейлинг: лучшая цена, затем откат на TRAIL_PCT
    if position.side == LONG:
        position.peak = max(position.peak, price)
        if not position.trail_active and move >= cfg.trail_activate_pct:
            position.trail_active = True
        if position.trail_active:
            position.trail_stop = max(
                position.trail_stop,
                position.peak * (1 - cfg.trail_pct),
            )
            if price <= position.trail_stop:
                return "trail"
    else:
        position.peak = min(position.peak, price)
        if not position.trail_active and move >= cfg.trail_activate_pct:
            position.trail_active = True
        if position.trail_active:
            stop = position.peak * (1 + cfg.trail_pct)
            position.trail_stop = (
                min(position.trail_stop, stop) if position.trail_stop else stop
            )
            if price >= position.trail_stop:
                return "trail"
    return None


# ============================= Размер =============================


def calc_qty(
    cfg: Fast01Config,
    price: float,
    equity: float,
    *,
    qty_step: float,
    min_qty: float,
    min_notional: float,
) -> float:
    """Объём сделки: риск RISK_PER_TRADE от депо при стопе STOP_PCT.

    risk_usd = equity * RISK_PER_TRADE (0.01 = 1% депо),
    notional = min(risk_usd / STOP_PCT, equity * LEVERAGE).
    """
    if price <= 0 or qty_step <= 0:
        return 0.0
    equity = equity if equity > 0 else cfg.deposit_usd
    risk_usd = equity * cfg.risk_per_trade
    notional = min(risk_usd / cfg.stop_pct, equity * cfg.leverage)
    qty = math.floor((notional / price) / qty_step) * qty_step
    if qty < min_qty:
        return 0.0
    if qty * price < min_notional:
        return 0.0
    return round(qty, 12)
