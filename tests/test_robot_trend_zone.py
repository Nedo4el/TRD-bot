"""Новая зона входа robot_trend: лимитка EMA23, pending и стоп-лестница."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core.bybit_client import Position
from robot_trend.risk import arm_stop, soft_stop_step
from robot_trend.state import OpenOrder
from robot_trend.strategy import (
    Instruction,
    TrendParams,
    TrendStrategy,
    _HTFSnapshot,
    _Snapshot,
)
from tests.test_robot_trend import _make_flow


def _ltf(close: float = 110.0) -> _Snapshot:
    return _Snapshot(
        close=close,
        ema_fast=100.0,
        ema_slow=90.0,
        spread_pct=1.0,
        vol_ratio=1.0,
        pullback_long=False,
        pullback_short=False,
    )


def test_zone_decide_emits_limit_and_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    strategy = TrendStrategy(
        TrendParams(
            entry_on_pullback=False,
            adx_threshold=0.0,
            vol_mult=0.0,
            ema_min_spread_pct=0.0,
            stop_floor_pct=0.06,
            take_pct=0.20,
        )
    )
    htf = _HTFSnapshot(
        trend_up=True,
        trend_down=False,
        adx=0.0,
        di_plus=1.0,
        di_minus=0.0,
    )
    monkeypatch.setattr(strategy, "_snapshot", lambda _candles: _ltf())
    monkeypatch.setattr(strategy, "_htf_snapshot", lambda _candles: htf)

    instruction = strategy.decide([], [], None)

    assert instruction is not None
    assert instruction.order_type == "limit"
    assert instruction.limit_price == pytest.approx(100.0)
    assert instruction.zone_low == pytest.approx(90.0)
    assert instruction.zone_high == pytest.approx(100.0)
    assert instruction.stop == pytest.approx(94.0)
    assert instruction.take == pytest.approx(120.0)
    assert instruction.sl_pct == pytest.approx(0.06)
    assert instruction.take_pct == pytest.approx(0.20)


def test_zone_entry_market_inside_zone(tmp_path: Path) -> None:
    flow, client, feed, _strategy, store = _make_flow(tmp_path)
    client.price = 95.0
    feed.last_price = 95.0
    instruction = Instruction(
        action="enter",
        side="long",
        stop=90.0,
        take=110.0,
        order_type="limit",
        limit_price=100.0,
        zone_low=90.0,
        zone_high=100.0,
        sl_pct=0.06,
        take_pct=0.20,
        ref_price=95.0,
    )

    asyncio.run(flow._enter(instruction))

    assert store.state.position is not None
    assert store.state.pending is None
    assert client.placed[0]["type"] == "Market"
    assert client.sl_calls[0][0] == pytest.approx(89.3)
    assert client.sl_calls[0][1] == pytest.approx(114.0)


def test_zone_entry_places_limit_above_ema23(tmp_path: Path) -> None:
    flow, client, feed, _strategy, store = _make_flow(tmp_path)
    client.price = 110.0
    feed.last_price = 110.0
    instruction = Instruction(
        action="enter",
        side="long",
        stop=94.0,
        take=120.0,
        order_type="limit",
        limit_price=100.0,
        zone_low=90.0,
        zone_high=100.0,
        sl_pct=0.06,
        take_pct=0.20,
        ref_price=110.0,
    )

    asyncio.run(flow._enter(instruction))

    pending = store.state.pending
    assert pending is not None
    assert pending.limit_price == pytest.approx(100.0)
    assert pending.sl_pct == pytest.approx(0.06)
    assert pending.take_pct == pytest.approx(0.20)
    assert store.state.position is None
    assert client.placed[0]["type"] == "Limit"
    assert client.placed[0]["price"] == pytest.approx(100.0)
    assert client.placed[0]["stop_loss"] == pytest.approx(94.0)
    assert client.placed[0]["take_profit"] == pytest.approx(120.0)


def test_pending_fill_adopts_position_and_sets_stop(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    store.state.pending = OpenOrder(
        order_id="oid-1",
        side="long",
        qty=0.1,
        limit_price=100.0,
        stop_loss=94.0,
        take_profit=120.0,
        sl_pct=0.06,
        take_pct=0.20,
    )
    client.open_orders = []
    client.position = Position(
        symbol="BTCUSDT",
        side="Buy",
        size=0.1,
        avg_price=100.0,
        unrealised_pnl=0.0,
    )

    asyncio.run(flow._sync_pending())

    position = store.state.position
    assert store.state.pending is None
    assert position is not None
    assert position.entry_price == pytest.approx(100.0)
    assert position.stop_loss == pytest.approx(94.0)
    assert position.take_profit == pytest.approx(120.0)
    assert client.sl_calls[0][0] == pytest.approx(94.0)
    assert client.sl_calls[0][1] == pytest.approx(120.0)


def test_soft_stop_steps_only_after_closed_breach() -> None:
    assert soft_stop_step(100.0, 97.0, 96.5, "long", 0.03, 0.01, 0.06) == (
        pytest.approx(96.0),
        False,
    )
    assert soft_stop_step(100.0, 96.0, 93.5, "long", 0.03, 0.01, 0.06) == (
        pytest.approx(95.0),
        False,
    )
    assert soft_stop_step(100.0, 95.0, 93.5, "long", 0.03, 0.01, 0.06) == (
        pytest.approx(94.0),
        True,
    )


def test_arm_stop_keeps_entry_and_is_monotonic() -> None:
    assert arm_stop(100.0, 94.0, 98.0, "long", 108.0, 0.001) == pytest.approx(100.0)
    assert arm_stop(100.0, 101.0, 98.0, "long", 108.0, 0.001) == pytest.approx(101.0)
    assert arm_stop(100.0, 106.0, 102.0, "short", 92.0, 0.001) == pytest.approx(100.0)
