"""Серии подряд идущих однонаправленных закрытых свечей."""

from __future__ import annotations


def last_streak(candles: list[dict]) -> tuple[str, int]:
    """Сторона и длина серии последних закрытых свечей.

    Args:
        candles: Закрытые свечи от старых к новым.

    Returns:
        ``("LONG", n)`` для роста, ``("SHORT", n)`` для падения,
        ``("", 0)`` если последняя свеча дожи (close == open).
    """
    if not candles:
        return "", 0

    last = candles[-1]
    close = float(last["close"])
    open_ = float(last["open"])
    if close == open_:
        return "", 0
    side = "LONG" if close > open_ else "SHORT"

    count = 0
    for row in reversed(candles):
        close = float(row["close"])
        open_ = float(row["open"])
        is_bull = close > open_
        if close != open_ and is_bull == (side == "LONG"):
            count += 1
        else:
            break
    return side, count
