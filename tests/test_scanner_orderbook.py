"""Тесты OrderbookScanner: спуфинг, жизненный цикл ордера, стакан, конфиг."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from scanner_orderbook.config import OrderbookConfig
from scanner_orderbook.scanner import (
    ACTION_BEARISH,
    ACTION_BULLISH,
    LargeOrder,
    OrderbookScanner,
)

CLOCK = 1_700_000_000.0


class _Clock:
    def __init__(self, value: float = CLOCK) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def adv(self, seconds: float) -> float:
        self.value += seconds
        return self.value


def _cfg(tmp_path: Path, **overrides: Any) -> OrderbookConfig:
    data: dict[str, Any] = {
        "symbol_list": ["SOLUSDT"],
        "large_order_pct": 0.05,
        "proximity_pct": 0.002,
        "cancel_window_sec": 2.0,
        "min_lifetime_sec": 5.0,
        "update_interval_sec": 1.0,
        "log_file": str(tmp_path / "orderbook.jsonl"),
    }
    data.update(overrides)
    return OrderbookConfig(**data)


def _snapshot(
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    *,
    symbol: str = "SOLUSDT",
) -> dict[str, Any]:
    return {
        "topic": f"orderbook.50.{symbol}",
        "type": "snapshot",
        "data": {
            "s": symbol,
            "b": [[str(p), str(q)] for p, q in bids],
            "a": [[str(p), str(q)] for p, q in asks],
        },
    }


def _delta(
    bids: list[tuple[float, float]],
    asks: list[tuple[float, float]],
    *,
    symbol: str = "SOLUSDT",
) -> dict[str, Any]:
    return {
        "topic": f"orderbook.50.{symbol}",
        "type": "delta",
        "data": {
            "s": symbol,
            "b": [[str(p), str(q)] for p, q in bids],
            "a": [[str(p), str(q)] for p, q in asks],
        },
    }


def _lines(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _far_bid_snapshot() -> dict[str, Any]:
    # Крупный bid 90 (9000 USD) далеко от mid=100
    return _snapshot([(99.9, 10), (90.0, 100)], [(100.1, 10)])


def _approach_bid_delta() -> dict[str, Any]:
    # Цена уходит вниз к 90.1: крупный bid 90 остаётся, mid=90.1 (0.11%)
    return _delta(
        [(99.9, 0), (90.05, 10)],
        [(100.1, 0), (90.15, 10)],
    )


def _far_ask_snapshot() -> dict[str, Any]:
    # Крупный ask 110 (11000 USD) далеко от mid=100
    return _snapshot([(99.9, 10)], [(100.1, 10), (110.0, 100)])


def _approach_ask_delta() -> dict[str, Any]:
    # Цена уходит вверх к 109.9: крупный ask 110 остаётся, mid=109.9 (0.09%)
    return _delta(
        [(99.9, 0), (109.85, 10)],
        [(100.1, 0), (109.95, 10)],
    )


# ============================== Спуфинг ==============================


def test_bid_wall_spoof_generates_bearish_signal(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path), clock=clock)
    assert scanner.on_orderbook_update(_far_bid_snapshot()) == []

    clock.adv(6.0)
    assert scanner.on_orderbook_update(_approach_bid_delta()) == []

    clock.adv(1.0)
    signals = scanner.on_orderbook_update(_delta([(90.0, 0)], []))
    assert len(signals) == 1
    signal = signals[0]
    payload = signal.to_dict()
    assert payload["type"] == "SPOOFING_DETECTED"
    assert payload["symbol"] == "SOLUSDT"
    assert payload["side"] == "bid"
    assert payload["price"] == 90.0
    assert payload["qty"] == 100.0
    assert payload["lifetime_sec"] == 7.0
    assert payload["distance_to_price_pct"] == pytest.approx(0.110988, rel=1e-3)
    assert payload["action"] == "bearish_continuation"
    assert payload["ts"] == "2023-11-14T22:13:27Z"

    records = _lines(tmp_path / "orderbook.jsonl")
    spoof = [r for r in records if r["event"] == "SPOOFING_DETECTED"]
    assert len(spoof) == 1
    assert spoof[0]["side"] == "bid"
    assert spoof[0]["action"] == ACTION_BEARISH


def test_ask_wall_spoof_generates_bullish_signal(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path), clock=clock)
    scanner.on_orderbook_update(_far_ask_snapshot())

    clock.adv(6.0)
    assert scanner.on_orderbook_update(_approach_ask_delta()) == []

    clock.adv(1.0)
    signals = scanner.on_orderbook_update(_delta([], [(110.0, 0)]))
    assert len(signals) == 1
    assert signals[0].side == "ask"
    assert signals[0].action == "bullish_continuation"
    assert signals[0].action == ACTION_BULLISH
    assert signals[0].qty == 100.0
    assert signals[0].lifetime_sec == 7.0


def test_order_removed_before_min_lifetime_ignored(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path), clock=clock)
    # Крупный bid 99.9 сразу рядом с mid=100
    scanner.on_orderbook_update(_snapshot([(99.9, 100)], [(100.1, 10)]))
    clock.adv(3.0)
    signals = scanner.on_orderbook_update(_delta([(99.9, 0)], []))
    assert signals == []


def test_order_removed_after_cancel_window_ignored(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path), clock=clock)
    scanner.on_orderbook_update(_far_bid_snapshot())

    clock.adv(6.0)
    scanner.on_orderbook_update(_approach_bid_delta())
    clock.adv(3.0)  # > CANCEL_WINDOW_SEC (2 c) после подхода
    signals = scanner.on_orderbook_update(_delta([(90.0, 0)], []))
    assert signals == []


def test_order_removed_far_from_price_ignored(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path), clock=clock)
    scanner.on_orderbook_update(_far_bid_snapshot())
    clock.adv(10.0)
    # Цена всё ещё около 100, а bid 90 (10% от mid) исчез
    signals = scanner.on_orderbook_update(_delta([(90.0, 0)], []))
    assert signals == []


def test_executed_wall_is_not_spoofing(tmp_path: Path) -> None:
    clock = _Clock(100.0)
    scanner = OrderbookScanner(_cfg(tmp_path), clock=clock)
    bid = LargeOrder(
        symbol="SOLUSDT",
        side="bid",
        price=90.0,
        qty=100.0,
        first_seen=90.0,
        last_seen=100.0,
        near_since=99.0,
        peak_qty=100.0,
    )
    # Цена ушла ниже bid — ордер исполнен, а не отменён
    assert scanner.detect_spoofing(bid, 89.9, now=100.0) is None
    # Цена ещё выше bid, но в пределах 0.2% — отмена выглядит как спуф
    assert scanner.detect_spoofing(bid, 90.1, now=100.0) is not None

    ask = LargeOrder(
        symbol="SOLUSDT",
        side="ask",
        price=110.0,
        qty=100.0,
        first_seen=90.0,
        last_seen=100.0,
        near_since=99.0,
        peak_qty=100.0,
    )
    assert scanner.detect_spoofing(ask, 110.1, now=100.0) is None
    assert scanner.detect_spoofing(ask, 109.9, now=100.0) is not None


def test_reduced_level_is_not_cancellation(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path), clock=clock)
    scanner.on_orderbook_update(_far_bid_snapshot())
    clock.adv(6.0)
    scanner.on_orderbook_update(_approach_bid_delta())
    clock.adv(1.0)
    # Уровень 90 уменьшился (100 → 1), но не исчез: это не отмена
    assert scanner.on_orderbook_update(_delta([(90.0, 1)], [])) == []
    # Если потом остаток исчезнет — ордер уже не отслеживается как крупный
    clock.adv(1.0)
    assert scanner.on_orderbook_update(_delta([(90.0, 0)], [])) == []


def test_small_order_not_tracked(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, large_order_pct=0.51)
    scanner = OrderbookScanner(cfg, clock=_Clock())
    scanner.on_orderbook_update(
        _snapshot([(99.9, 1)], [(100.1, 1)]),
    )
    assert scanner.track_large_orders("SOLUSDT") == []
    signals = scanner.on_orderbook_update(
        _delta([(99.9, 0)], [(100.1, 0)]),
    )
    assert signals == []


def test_snapshot_resets_tracked_orders(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path, large_order_pct=0.6), clock=clock)
    scanner.on_orderbook_update(_far_bid_snapshot())
    clock.adv(6.0)
    scanner.on_orderbook_update(_approach_bid_delta())
    clock.adv(1.0)
    # Новый снапшот без крупного bid — трекер сбрасывается, спуфинга нет
    signals = scanner.on_orderbook_update(
        _snapshot([(90.05, 10)], [(90.15, 10)]),
    )
    assert signals == []
    assert scanner.track_large_orders("SOLUSDT") == []


# ============================== Стакан и API ==============================


def test_track_large_orders_returns_tracked_levels(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path, large_order_pct=0.5), clock=clock)
    scanner.subscribe_orderbook("solusdt")
    scanner.subscribe_orderbook("SOLUSDT")
    scanner.on_orderbook_update(_far_bid_snapshot())

    tracked = scanner.track_large_orders("SOLUSDT")
    assert len(tracked) == 1
    order = tracked[0]
    assert (order.symbol, order.side, order.price, order.qty) == (
        "SOLUSDT",
        "bid",
        90.0,
        100.0,
    )
    assert order.first_seen == clock.value
    assert order.peak_qty == 100.0


def test_on_orderbook_update_accepts_symbol_and_flat_payload(tmp_path: Path) -> None:
    scanner = OrderbookScanner(
        _cfg(tmp_path, large_order_pct=0.5),
        clock=_Clock(),
    )
    flat = {
        "type": "snapshot",
        "b": [["99.9", "100"]],
        "a": [["100.1", "10"]],
    }
    assert scanner.on_orderbook_update(flat, "SOLUSDT") == []
    assert len(scanner.track_large_orders("SOLUSDT")) == 1


def test_orderbook_message_without_symbol_ignored(tmp_path: Path) -> None:
    scanner = OrderbookScanner(_cfg(tmp_path), clock=_Clock())
    assert scanner.on_orderbook_update({"type": "delta", "data": {}}) == []


def test_delta_updates_best_prices(tmp_path: Path) -> None:
    clock = _Clock()
    scanner = OrderbookScanner(_cfg(tmp_path, large_order_pct=0.9), clock=clock)
    scanner.on_orderbook_update(_snapshot([(99.9, 1)], [(100.1, 1)]))
    # после delta лучший bid/ask сдвинулись
    scanner.on_orderbook_update(
        _delta([(99.9, 0), (99.8, 1)], [(100.1, 0), (100.2, 1)]),
    )
    book = scanner._book("SOLUSDT")
    assert book._best_bid() == 99.8
    assert book._best_ask() == 100.2
    assert book.mid == pytest.approx(100.0)


# ============================== Конфиг ==============================


def test_config_validation() -> None:
    with pytest.raises(ValidationError):
        OrderbookConfig(symbol_list=[])
    with pytest.raises(ValidationError):
        OrderbookConfig(symbol_list=["SOLUSDT"], large_order_pct=0.0)
    with pytest.raises(ValidationError):
        OrderbookConfig(symbol_list=["SOLUSDT"], proximity_pct=2.0)
    with pytest.raises(ValidationError):
        OrderbookConfig(symbol_list=["SOLUSDT"], cancel_window_sec=0)
    with pytest.raises(ValidationError):
        OrderbookConfig(symbol_list=["SOLUSDT"], min_lifetime_sec=-1)
    with pytest.raises(ValidationError):
        OrderbookConfig(symbol_list=["SOLUSDT"], depth=10)


def test_config_symbols_normalized(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, symbol_list=[" solusdt "])
    assert cfg.symbol_list == ["SOLUSDT"]
