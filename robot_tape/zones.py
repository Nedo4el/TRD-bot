"""Зоны вероятного ускорения ленты: POC и круглые числа.

Чистая логика без сети и asyncio. Приоритеты зон:
  3 — POC и круглое число одновременно (высший)
  2 — только POC
  1 — только круглое число
  0 — вне зон

Включение источников и минимальный приоритет задаются в ``TapeConfig``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from robot_tape.config import TapeConfig

NO_ZONE = "none"
ROUND_ZONE = "round"
POC_ZONE = "poc"
COMBO_ZONE = "poc+round"

PRIORITY_NONE = 0
PRIORITY_ROUND = 1
PRIORITY_POC = 2
PRIORITY_COMBO = 3

ZONE_LABELS: dict[int, str] = {
    PRIORITY_NONE: "вне зон",
    PRIORITY_ROUND: "круглое число",
    PRIORITY_POC: "POC",
    PRIORITY_COMBO: "POC + круглое",
}


@dataclass(frozen=True)
class ZoneInfo:
    """Ближайшие зоны и приоритет цены."""

    priority: int
    kind: str
    poc: float | None = None
    poc_distance_pct: float | None = None
    round_level: float | None = None
    round_distance_pct: float | None = None

    @property
    def in_zone(self) -> bool:
        """Цена попала хотя бы в одну включённую зону."""
        return self.priority > PRIORITY_NONE

    @property
    def label(self) -> str:
        """Человекочитаемое название приоритета."""
        return ZONE_LABELS.get(self.priority, NO_ZONE)


def round_step(price: float) -> float:
    """Шаг круглого уровня ≈ 10% порядка цены.

    Примеры: 0.5 → 0.01; 100 → 10; 60000 → 1000.
    """
    if price <= 0:
        return 0.0
    return 10.0 ** (math.floor(math.log10(price)) - 1)


def nearest_round_level(price: float) -> tuple[float, float]:
    """Ближайшее круглое число и расстояние до него (в долях цены)."""
    step = round_step(price)
    if step <= 0:
        return 0.0, math.inf
    level = round(price / step) * step
    return level, abs(price - level) / price


def detect_zone(
    cfg: TapeConfig,
    price: float,
    poc: float | None = None,
) -> ZoneInfo:
    """Определить зону цены и её приоритет по POC и круглым числам."""
    if price <= 0:
        return ZoneInfo(PRIORITY_NONE, NO_ZONE)

    poc_level: float | None = None
    poc_dist: float | None = None
    if cfg.poc_zone_enabled and poc is not None and poc > 0:
        poc_level = float(poc)
        poc_dist = abs(price - poc_level) / price

    round_level: float | None = None
    round_dist: float | None = None
    if cfg.round_zone_enabled:
        level, dist = nearest_round_level(price)
        if level > 0:
            round_level = level
            round_dist = dist

    in_poc = poc_dist is not None and poc_dist <= cfg.poc_zone_pct
    in_round = round_dist is not None and round_dist <= cfg.round_zone_pct

    if in_poc and in_round:
        priority, kind = PRIORITY_COMBO, COMBO_ZONE
    elif in_poc:
        priority, kind = PRIORITY_POC, POC_ZONE
    elif in_round:
        priority, kind = PRIORITY_ROUND, ROUND_ZONE
    else:
        priority, kind = PRIORITY_NONE, NO_ZONE
    return ZoneInfo(
        priority=priority,
        kind=kind,
        poc=poc_level,
        poc_distance_pct=poc_dist,
        round_level=round_level,
        round_distance_pct=round_dist,
    )
