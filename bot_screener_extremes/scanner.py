"""Исторический хай/лой и зона до них.

Монета даёт сигнал, когда цена подходит к своему историческому максимуму
(ждём отбой вниз) или минимуму (ждём отбой вверх) ближе, чем на
``zone_pct`` процентов. Свечи считаются только закрытыми.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Extreme:
    """Исторические границы цены за доступную историю."""

    ath: float
    atl: float
    candles: int
    first_open_time: int
    last_open_time: int


@dataclass(frozen=True, slots=True)
class ExtremeSignal:
    """Сигнал у исторической границы."""

    side: str
    extreme: str  # "ath" | "atl"
    level: float
    distance_pct: float


def find_extremes(candles: list[dict]) -> Extreme | None:
    """Посчитать максимум/минимум по закрытым свечам."""
    if not candles:
        return None
    highs = [float(row["high"]) for row in candles]
    lows = [float(row["low"]) for row in candles]
    ath = max(highs)
    atl = min(lows)
    if ath <= 0 or atl <= 0:
        return None
    return Extreme(
        ath=ath,
        atl=atl,
        candles=len(candles),
        first_open_time=int(candles[0]["open_time"]),
        last_open_time=int(candles[-1]["open_time"]),
    )


def detect_signal(
    candles: list[dict],
    zone_pct: float,
) -> tuple[Extreme, ExtremeSignal | None]:
    """Найти ближайшую историческую границу в пределах зоны.

    Returns:
        История и сигнал (или None, если цена вне зоны).
    """
    extremes = find_extremes(candles)
    if extremes is None or zone_pct <= 0:
        return Extreme(0.0, 0.0, 0, 0, 0), None

    price = float(candles[-1]["close"])
    if price <= 0:
        return extremes, None

    dist_ath = (extremes.ath - price) / extremes.ath * 100
    dist_atl = (price - extremes.atl) / extremes.atl * 100

    candidates: list[ExtremeSignal] = []
    if 0 <= dist_ath <= zone_pct:
        candidates.append(
            ExtremeSignal("SHORT", "ath", extremes.ath, dist_ath)
        )
    if 0 <= dist_atl <= zone_pct:
        candidates.append(
            ExtremeSignal("LONG", "atl", extremes.atl, dist_atl)
        )
    if not candidates:
        return extremes, None
    return extremes, min(candidates, key=lambda item: item.distance_pct)
