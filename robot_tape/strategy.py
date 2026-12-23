"""Чистая логика TapeScalper: скорость ленты, дельта, фильтры, позиция.

Здесь нет сети и asyncio — всё проверяется юнит-тестами без биржи.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

from robot_tape.config import TapeConfig

LONG = "long"
SHORT = "short"

# Причины пропуска (пишутся в FILTER_SKIP)
DEAD = "dead"
QUIET = "quiet"
NO_SPIKE = "no_spike"
NO_DIRECTION = "no_direction"
ATR_LOW = "atr_low"
ATR_HIGH = "atr_high"
SPREAD = "spread"
VOLUME = "volume"
ZONE = "zone"
POSITION = "position"
COOLDOWN = "cooldown"

# Причины, которые пишутся в журнал FILTER_SKIP
LOGGED_SKIPS = (
    DEAD,
    QUIET,
    NO_DIRECTION,
    ATR_LOW,
    ATR_HIGH,
    SPREAD,
    VOLUME,
    ZONE,
    COOLDOWN,
)


@dataclass
class Trade:
    """Сделка из ленты (trades stream)."""

    ts: float
    price: float
    qty: float
    side: str  # "Buy" | "Sell"


@dataclass
class Position:
    """Открытая позиция и состояние трейлинга."""

    symbol: str
    side: str  # "long" | "short"
    entry: float
    qty: float
    opened_at: float
    peak: float
    stop_price: float
    take_price: float
    trail_active: bool = False
    trail_stop: float = 0.0
    initial_qty: float = 0.0
    stop_order_id: str = ""
    tp_order_id: str = ""


@dataclass
class EntryDecision:
    """Результат проверки сигнала на вход."""

    side: str | None
    reason: str | None
    trades_per_sec: float
    avg_speed: float
    multiplier: float
    price_move_pct: float
    delta: float
    spike: bool


class TapeTracker:
    """Скользящие метрики ленты по одному символу."""

    def __init__(self, avg_window_sec: float = 60.0) -> None:
        self._avg_window = avg_window_sec
        self._trades: deque[Trade] = deque()

    def add(self, trade: Trade) -> None:
        """Добавить сделку и подрезать слишком старые."""
        self._trades.append(trade)
        self.prune(trade.ts)

    def prune(self, now: float) -> None:
        """Удалить сделки старше окна среднего (+ запас)."""
        keep = max(self._avg_window, 1.0) + max(self._avg_window, 1.0)
        cutoff = now - keep
        while self._trades and self._trades[0].ts < cutoff:
            self._trades.popleft()

    def _in_window(self, now: float, window_sec: float) -> list[Trade]:
        start = now - window_sec
        return [t for t in self._trades if start < t.ts <= now]

    def speed(self, now: float, window_sec: float) -> float:
        """Сделок в секунду за последние window_sec."""
        if window_sec <= 0:
            return 0.0
        count = sum(1 for t in self._trades if now - window_sec < t.ts <= now)
        return count / window_sec

    def avg_speed(self, now: float) -> float:
        """Средняя скорость ленты за окно TAPE_AVG_WINDOW_SEC."""
        return self.speed(now, self._avg_window)

    def buy_volume(self, now: float, window_sec: float) -> float:
        """Объём покупок (qty) за окно."""
        return sum(t.qty for t in self._in_window(now, window_sec) if t.side == "Buy")

    def sell_volume(self, now: float, window_sec: float) -> float:
        """Объём продаж (qty) за окно."""
        return sum(t.qty for t in self._in_window(now, window_sec) if t.side == "Sell")

    def delta(self, now: float, window_sec: float) -> float:
        """Дельта buy_volume - sell_volume за окно."""
        return self.buy_volume(now, window_sec) - self.sell_volume(now, window_sec)

    def last_price(self, now: float | None = None) -> float:
        """Последняя цена (0.0 — сделок нет)."""
        trades = (
            self._trades if now is None else [t for t in self._trades if t.ts <= now]
        )
        return float(trades[-1].price) if trades else 0.0

    def price_move_pct(self, now: float, window_sec: float) -> float:
        """Изменение цены за окно в долях (0.001 = 0.1%).

        Берём последнюю цену и цену последней сделки, которая была
        не позже now - window_sec; если такой нет — самую раннюю в окне.
        """
        trades = [t for t in self._trades if t.ts <= now]
        if not trades:
            return 0.0
        boundary = now - window_sec
        past = [t for t in trades if t.ts <= boundary]
        in_window = [t for t in trades if t.ts > boundary]
        current = trades[-1].price
        reference = (
            past[-1].price if past else (in_window[0].price if in_window else 0.0)
        )
        if reference <= 0:
            return 0.0
        return (current - reference) / reference


# ============================== Сигнал ==============================


def evaluate_entry(
    cfg: TapeConfig,
    *,
    trades_per_sec: float,
    avg_speed: float,
    price_move: float,
    delta: float,
    atr_pct: float,
    spread_pct: float,
    volume_24h: float,
    position_open: bool = False,
    cooldown_left: float = 0.0,
) -> EntryDecision:
    """Полная проверка входа по одной итерации метрик.

    Порядок: занятая позиция → cooldown → dead/quiet → всплеск →
    подтверждение направления (цена + дельта) → фильтры ATR/спред/объём.
    """
    multiplier = (
        trades_per_sec / avg_speed
        if avg_speed > 0
        else (math.inf if trades_per_sec > 0 else 0.0)
    )

    def decision(
        side: str | None,
        reason: str | None,
        *,
        spike: bool = False,
    ) -> EntryDecision:
        return EntryDecision(
            side=side,
            reason=reason,
            trades_per_sec=trades_per_sec,
            avg_speed=avg_speed,
            multiplier=multiplier,
            price_move_pct=price_move,
            delta=delta,
            spike=spike,
        )

    if position_open:
        return decision(None, POSITION)
    if cooldown_left > 0:
        return decision(None, COOLDOWN)
    if trades_per_sec < cfg.dead_threshold:
        return decision(None, DEAD)
    if trades_per_sec < cfg.quiet_threshold:
        return decision(None, QUIET)

    is_spike = (
        trades_per_sec >= cfg.spike_threshold and multiplier >= cfg.spike_multiplier
    )
    if not is_spike:
        return decision(None, NO_SPIKE)

    if abs(price_move) < cfg.min_price_move_pct or price_move == 0:
        return decision(None, NO_DIRECTION, spike=True)
    if price_move > 0:
        side = LONG
        delta_ok = (not cfg.delta_confirm) or delta > 0
    else:
        side = SHORT
        delta_ok = (not cfg.delta_confirm) or delta < 0
    if not delta_ok:
        return decision(None, NO_DIRECTION, spike=True)

    if math.isnan(atr_pct) or atr_pct < cfg.min_atr_pct:
        return decision(None, ATR_LOW, spike=True)
    if atr_pct > cfg.max_atr_pct:
        return decision(None, ATR_HIGH, spike=True)
    if math.isnan(spread_pct) or spread_pct > cfg.max_spread_pct:
        return decision(None, SPREAD, spike=True)
    if volume_24h < cfg.min_24h_volume_usd:
        return decision(None, VOLUME, spike=True)
    if cfg.max_24h_volume_usd > 0 and volume_24h > cfg.max_24h_volume_usd:
        return decision(None, VOLUME, spike=True)
    return decision(side, None, spike=True)


# ========================= Управление позицией =========================


def pnl_pct(position: Position, price: float) -> float:
    """Прибыль позиции в долях от входа (0.01 = +1%)."""
    if position.side == LONG:
        return (price - position.entry) / position.entry
    return (position.entry - price) / position.entry


def pnl_usd(position: Position, price: float) -> float:
    """Валовая прибыль позиции в USDT (без комиссий)."""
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


def net_pnl_usd(position: Position, price: float, cfg: TapeConfig) -> float:
    """Net-PnL позиции в USDT (с издержками)."""
    gross = pnl_usd(position, price)
    costs = trade_costs_usd(
        position,
        price,
        position.qty,
        cfg.taker_fee_pct,
        cfg.slippage_pct,
    )
    return gross - costs


def make_position(
    cfg: TapeConfig,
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
    cfg: TapeConfig,
) -> str | None:
    """Пересчитать стоп/тейк/трейлинг и вернуть причину выхода.

    Возможные значения: ``stop`` / ``take`` / ``trail`` / None.
    Порядок: жёсткий стоп → тейк → активация трейлинга (+TRAIL_ACTIVATE_PCT)
    → трейлинг-стоп от пика (TRAIL_PCT). Функция меняет ``peak``,
    ``trail_active`` и ``trail_stop`` у позиции.
    """
    move = pnl_pct(position, price)

    hard_stop = (
        price <= position.stop_price
        if position.side == LONG
        else price >= position.stop_price
    )
    if hard_stop:
        return "stop"

    take_hit = (
        price >= position.take_price
        if position.side == LONG
        else price <= position.take_price
    )
    if take_hit:
        return "take"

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


# ============================== Размер ==============================


def calc_qty(
    cfg: TapeConfig,
    price: float,
    equity: float,
    *,
    qty_step: float,
    min_qty: float,
    min_notional: float,
) -> float:
    """Объём сделки: риск RISK_PER_TRADE от депо при стопе STOP_PCT.

    risk_usd = equity * RISK_PER_TRADE,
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
