"""Тесты новых скринеров: исторические хай/лой и серии свечей."""

from __future__ import annotations

import pytest

from bot_screener_extremes.scanner import detect_signal, find_extremes
from bot_screener_streak.scanner import last_mixed, last_streak


def _candle(open_: float, close: float, high: float, low: float, ts: int) -> dict:
    return {
        "open_time": ts,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": 1.0,
    }


def test_find_extremes() -> None:
    candles = [
        _candle(60, 80, 100, 50, 1),
        _candle(80, 90, 95, 70, 2),
    ]

    extremes = find_extremes(candles)

    assert extremes is not None
    assert extremes.ath == 100
    assert extremes.atl == 50
    assert extremes.candles == 2


def test_near_ath_gives_short() -> None:
    candles = [
        _candle(60, 80, 100, 50, 1),
        _candle(80, 90, 92, 80, 2),
    ]

    extremes, signal = detect_signal(candles, zone_pct=20)

    assert extremes.ath == 100
    assert signal is not None
    assert signal.side == "SHORT"
    assert signal.extreme == "ath"
    assert signal.distance_pct == 10.0


def test_near_atl_gives_long() -> None:
    candles = [
        _candle(60, 80, 100, 50, 1),
        _candle(60, 55, 62, 52, 2),
    ]

    _, signal = detect_signal(candles, zone_pct=20)

    assert signal is not None
    assert signal.side == "LONG"
    assert signal.extreme == "atl"
    assert signal.distance_pct == 10.0


def test_between_levels_gives_no_signal() -> None:
    candles = [
        _candle(60, 80, 100, 50, 1),
        _candle(70, 70, 70, 70, 2),
    ]

    _, signal = detect_signal(candles, zone_pct=20)

    assert signal is None


def test_last_streak_bullish() -> None:
    candles = [_candle(1, 2, 2, 1, i) for i in range(4)]

    assert last_streak(candles) == ("LONG", 4)


def test_last_streak_bearish() -> None:
    candles = [_candle(2, 1, 2, 1, i) for i in range(3)]

    assert last_streak(candles) == ("SHORT", 3)


def test_last_streak_doji_breaks() -> None:
    candles = [
        _candle(1, 2, 2, 1, 1),
        _candle(2, 2, 2, 2, 2),
        _candle(1, 2, 2, 1, 3),
        _candle(1, 2, 2, 1, 4),
    ]

    assert last_streak(candles) == ("LONG", 2)


def test_last_mixed_six_of_seven_long() -> None:
    candles = [_candle(100, 104, 104, 100, i) for i in range(6)]
    candles.append(_candle(104, 103, 104, 102, 6))  # одна обратная

    assert last_mixed(candles) == ("LONG", 6, pytest.approx(3.0))


def test_last_mixed_needs_three_percent_move() -> None:
    candles = [_candle(100, 100.4, 100.4, 100, i) for i in range(6)]
    candles.append(_candle(100.4, 100.3, 100.4, 100.2, 6))

    assert last_mixed(candles) == ("", 0, 0.0)


def test_last_mixed_doji_breaks_pattern() -> None:
    candles = [_candle(100, 104, 104, 100, i) for i in range(5)]
    candles.append(_candle(104, 104, 104, 104, 5))  # дожи
    candles.append(_candle(104, 105, 105, 104, 6))

    assert last_mixed(candles) == ("", 0, 0.0)


def test_last_mixed_short() -> None:
    candles = [_candle(104, 100, 104, 100, i) for i in range(6)]
    candles.append(_candle(100.5, 100.88, 101, 100.4, 6))

    assert last_mixed(candles) == ("SHORT", 6, pytest.approx(-3.0))
