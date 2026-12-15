"""Чистая логика GRID1: уровни, ордера, парные сделки, стоп, учёт PnL.

Здесь нет сети и asyncio — всё проверяется юнит-тестами без биржи.
"""

from __future__ import annotations

from dataclasses import dataclass

from robot_grid1.config import LONG, NEUTRAL, SHORT

BUY = "Buy"
SELL = "Sell"


# ============================== Сетка ==============================


def calc_grid_levels(lower: float, upper: float, levels: int) -> list[float]:
    """Уровни сетки: ``levels`` цен от lower до upper (lower не входит).

    Пример: 40-50, 10 уровней → 41, 42, ..., 50.
    """
    if upper <= lower or levels < 2:
        raise ValueError("нужно upper > lower и levels >= 2")
    step = (upper - lower) / levels
    return [lower + step * (index + 1) for index in range(levels)]


def auto_range(
    price: float,
    step_pct: float,
    levels: int,
    mode: str,
) -> tuple[float, float]:
    """Диапазон от текущей цены под режим: сетка ставится в сторону входа."""
    width = step_pct * levels
    if mode == LONG:
        return price * (1 - width), price
    if mode == SHORT:
        return price, price * (1 + width)
    half = width / 2
    return price * (1 - half), price * (1 + half)


def initial_orders(
    mode: str,
    levels: list[float],
    price: float,
) -> list[tuple[str, int]]:
    """Стартовые ордера: ``[(side, level_idx), ...]``.

    LONG  — BUY на всех уровнях ниже цены (кроме верхнего).
    SHORT — SELL на всех уровнях выше цены (кроме нижнего).
    NEUTRAL — BUY ниже цены и SELL выше цены одновременно.
    """
    count = len(levels)
    orders: list[tuple[str, int]] = []
    if mode in (LONG, NEUTRAL):
        last = count - 1 if mode == LONG else count
        for index in range(last):
            if levels[index] < price:
                orders.append((BUY, index))
    if mode in (SHORT, NEUTRAL):
        first = 1 if mode == SHORT else 0
        for index in range(first, count):
            if levels[index] > price:
                orders.append((SELL, index))
    return orders


def counter_order(
    side: str,
    level_idx: int,
    levels_count: int,
) -> tuple[str, int] | None:
    """Парный ордер после исполнения: BUY → SELL выше, SELL → BUY ниже."""
    if side == BUY and level_idx + 1 < levels_count:
        return SELL, level_idx + 1
    if side == SELL and level_idx - 1 >= 0:
        return BUY, level_idx - 1
    return None


def stop_triggered(
    mode: str,
    price: float,
    lower: float,
    upper: float,
    stop_pct: float,
) -> bool:
    """Пробой границы на STOP_LOSS_PCT: для neutral — любая сторона."""
    if stop_pct <= 0:
        return False
    if mode in (LONG, NEUTRAL) and price <= lower * (1 - stop_pct):
        return True
    return mode in (SHORT, NEUTRAL) and price >= upper * (1 + stop_pct)


# ============================== Учёт ==============================


@dataclass(frozen=True)
class RoundTrip:
    """Итог пары buy/sell (или sell/buy) с учётом комиссий."""

    profit_usd: float
    profit_pct: float
    fees_usd: float


def round_trip_profit(
    buy_price: float,
    sell_price: float,
    qty: float,
    fee_pct: float,
) -> RoundTrip:
    """Чистая прибыль круга: ``fee_pct`` — комиссия на одну сторону."""
    gross = (sell_price - buy_price) * qty
    fees = fee_pct * (buy_price + sell_price) * qty
    net = gross - fees
    base = buy_price * qty
    return RoundTrip(
        profit_usd=net,
        profit_pct=net / base if base else 0.0,
        fees_usd=fees,
    )


@dataclass(frozen=True)
class FillResult:
    """Результат исполнения одного ордера для учёта позиции."""

    realized_usd: float
    fee_usd: float
    closed_qty: float
    closed_side: str  # "long" | "short" | ""


@dataclass
class Ledger:
    """Позиция one-way в нетто-виде и накопленный результат."""

    qty: float = 0.0  # >0 — лонг, <0 — шорт
    avg_price: float = 0.0
    realized_usd: float = 0.0
    fees_usd: float = 0.0

    def apply_fill(
        self,
        side: str,
        qty: float,
        price: float,
        fee_pct: float,
    ) -> FillResult:
        """Провести исполнение ордера; вернуть закрытый объём и PnL."""
        qty = abs(qty)
        delta = qty if side == BUY else -qty
        fee = fee_pct * qty * price
        realized = 0.0
        closed_qty = 0.0
        closed_side = ""

        opening = self.qty == 0 or self.qty * delta > 0
        if opening:
            total = abs(self.qty) + qty
            self.avg_price = (self.avg_price * abs(self.qty) + price * qty) / total
            self.qty += delta
        else:
            closed_qty = min(qty, abs(self.qty))
            closed_side = "long" if self.qty > 0 else "short"
            if self.qty > 0:
                realized = (price - self.avg_price) * closed_qty
            else:
                realized = (self.avg_price - price) * closed_qty
            self.qty += delta
            if abs(self.qty) < 1e-12:
                self.qty = 0.0
                self.avg_price = 0.0
            elif abs(delta) > closed_qty:
                # переворот через ноль: остаток — новая позиция по цене входа
                self.avg_price = price

        net = realized - fee
        self.realized_usd += net
        self.fees_usd += fee
        return FillResult(net, fee, closed_qty, closed_side)
