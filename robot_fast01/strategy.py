"""Чистая логика Fast01: индикаторы, фильтры, сигнал, ведение позиции.

Здесь нет сети и asyncio — всё проверяется юнит-тестами без биржи.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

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
    """Открытая позиция и состояние трейлинга/частичного закрытия."""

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
    tp_order_id: str = ""  # id серверного тейк-лимита
    initial_qty: float = 0.0  # объём на входе (для процентов PnL)
    realized_usd: float = 0.0  # уже зафиксированный net-PnL (частичные выходы)
    partial_done: bool = False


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
    if cfg.atr_filter and atr_pct < cfg.min_atr_pct:
        return ATR_LOW
    if cfg.atr_filter and atr_pct > cfg.max_atr_pct:
        return ATR_HIGH
    if cfg.spread_filter and (
        math.isnan(spread_pct) or spread_pct > cfg.max_spread_pct
    ):
        return SPREAD
    if cfg.volume_filter and volume_usd < cfg.min_volume_usd_for(symbol):
        return VOLUME
    if cfg.volume_24h_filter and (
        turnover_24h < cfg.min_24h_volume_usd
        or (cfg.max_24h_volume_usd > 0 and turnover_24h > cfg.max_24h_volume_usd)
    ):
        return VOLUME_24H
    return None


# ============================== Сигнал ==============================


def generate_signal(cfg: Fast01Config, df: pd.DataFrame) -> str | None:
    """Сигнал на вход: "long", "short" или None.

    LONG:  EMA9 > EMA21, RSI(14) > 55, close > close[1].
    SHORT: EMA9 < EMA21, RSI(14) < 45, close < close[1].
    При ``RSI_FILTER=false`` условия по RSI не проверяются.
    """
    if len(df) < 2:
        return None
    row = df.iloc[-1]
    prev_close = float(df["close"].iloc[-2])
    fast = float(row["ema_fast"])
    slow = float(row["ema_slow"])
    strength = float(row["rsi"])
    close = float(row["close"])
    if any(math.isnan(value) for value in (fast, slow)):
        return None
    if cfg.rsi_filter and math.isnan(strength):
        return None

    long_ok = fast > slow and close > prev_close
    short_ok = fast < slow and close < prev_close
    if cfg.rsi_filter:
        long_ok = long_ok and strength > cfg.rsi_long_min
        short_ok = short_ok and strength < cfg.rsi_short_max
    if long_ok:
        return LONG
    if short_ok:
        return SHORT
    return None


# ========================= Управление позицией =========================


def pnl_pct(position: Position, price: float) -> float:
    """Прибыль позиции в долях от входа (0.01 = +1%)."""
    if position.side == LONG:
        return (price - position.entry) / position.entry
    return (position.entry - price) / position.entry


def pnl_usd(position: Position, price: float) -> float:
    """Валовая прибыль остатка позиции в USDT (без комиссий)."""
    if position.side == LONG:
        return (price - position.entry) * position.qty
    return (position.entry - price) * position.qty


def trade_costs_usd(
    position: Position,
    price: float,
    qty: float,
    fee_pct: float,
    slippage_pct: float,
) -> float:
    """Издержки сделки: taker-фи + проскальзывание на вход и выход."""
    entry_notional = position.entry * qty
    exit_notional = price * qty
    return (entry_notional + exit_notional) * (fee_pct + slippage_pct)


def net_pnl_usd(position: Position, price: float, cfg: Fast01Config) -> float:
    """Net-PnL позиции (с учётом уже закрытой части и издержек)."""
    gross = pnl_usd(position, price)
    costs = trade_costs_usd(
        position,
        price,
        position.qty,
        cfg.taker_fee_pct,
        cfg.slippage_pct,
    )
    return position.realized_usd + gross - costs


def net_pnl_pct(position: Position, price: float, cfg: Fast01Config) -> float:
    """Net-PnL в процентах от изначального объёма позиции."""
    base = position.entry * (position.initial_qty or position.qty)
    if base <= 0:
        return 0.0
    return net_pnl_usd(position, price, cfg) / base * 100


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
        initial_qty=qty,
    )


def update_position(
    position: Position,
    price: float,
    cfg: Fast01Config,
) -> str | None:
    """Пересчитать трейлинг и вернуть причину выхода.

    Возможные значения: ``stop`` / ``take`` / ``partial`` / ``trail`` / None.
    Порядок: жёсткий стоп → тейк → частичное закрытие → трейлинг.
    Функция меняет ``peak``, ``trail_active`` и ``trail_stop`` у позиции.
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

    # 2b. Частичное закрытие: фиксируем половину на +0.5%
    if cfg.partial_take and not position.partial_done and move >= cfg.partial_take_pct:
        return "partial"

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


def apply_partial(
    position: Position,
    closed_qty: float,
    price: float,
    cfg: Fast01Config,
) -> float:
    """Зафиксировать часть позиции: обновить qty и realized_usd.

    Args:
        position: открытая позиция.
        closed_qty: сколько закрыть (уже округлено по шагу биржи).
        price: цена закрытия.
        cfg: параметры (комиссии и проскальзывание).

    Returns:
        Net-PnL закрытой части в USDT.
    """
    gross = pnl_usd(position, price) * (closed_qty / position.qty)
    costs = trade_costs_usd(
        position,
        price,
        closed_qty,
        cfg.taker_fee_pct,
        cfg.slippage_pct,
    )
    net = gross - costs
    position.realized_usd += net
    position.qty -= closed_qty
    position.partial_done = True
    return net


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
