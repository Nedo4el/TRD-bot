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


def last_mixed(
    candles: list[dict],
    window: int = 7,
    min_same: int = 6,
    min_move_pct: float = 3.0,
) -> tuple[str, int, float]:
    """Окно последних свечей: почти все однонаправленные + ход цены.

    Ищет ``min_same`` (из ``window``) свечей в одну сторону и ровно
    ``window - min_same`` в обратную. Дожи ломают паттерн.

    Args:
        candles: Закрытые свечи от старых к новым.
        window: Сколько последних свечей смотреть.
        min_same: Сколько из них должны быть однонаправленными.
        min_move_pct: Минимальный суммарный ход цены, %.

    Returns:
        ``(side, same, move_pct)``, где ``move_pct`` — ход от open первой
        до close последней свечи окна. ``("", 0, 0.0)`` если паттерна нет.
    """
    if window < 2 or min_same >= window or len(candles) < window:
        return "", 0, 0.0

    rows = candles[-window:]
    bulls = 0
    bears = 0
    for row in rows:
        close = float(row["close"])
        open_ = float(row["open"])
        if close > open_:
            bulls += 1
        elif close < open_:
            bears += 1
    if bulls + bears != window:
        return "", 0, 0.0
    if bulls >= min_same:
        side, same = "LONG", bulls
    elif bears >= min_same:
        side, same = "SHORT", bears
    else:
        return "", 0, 0.0

    first_open = float(rows[0]["open"])
    last_close = float(rows[-1]["close"])
    if first_open <= 0:
        return "", 0, 0.0
    move_pct = (last_close - first_open) / first_open * 100.0
    if side == "LONG" and move_pct < min_move_pct:
        return "", 0, 0.0
    if side == "SHORT" and move_pct > -min_move_pct:
        return "", 0, 0.0
    return side, same, move_pct
