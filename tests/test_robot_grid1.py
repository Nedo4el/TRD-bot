"""Тесты GRID1: уровни, режимы, парные сделки, стоп, DRY_RUN, смена режима."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from core.bybit_client import BybitClient
from robot_grid1.bot import GridBot
from robot_grid1.config import GridConfig
from robot_grid1.jsonl_log import JsonlLogger
from robot_grid1.strategy import (
    BUY,
    SELL,
    Ledger,
    calc_grid_levels,
    counter_order,
    initial_orders,
    round_trip_profit,
    stop_triggered,
)

CFG_KEYS: dict[str, Any] = {
    "dry_run": True,
    "testnet": True,
    "symbol": "SOLUSDT",
    "category": "linear",
    "direction_mode": "neutral",
    "close_on_switch": True,
    "grid_levels": 10,
    "upper_price": 50.0,
    "lower_price": 40.0,
    "grid_step_pct": 0.005,
    "total_investment_usd": 100.0,
    "order_size_usd": 0.0,
    "take_profit_pct": 0.005,
    "fee_pct": 0.0,
    "post_only": True,
    "stop_loss_pct": 0.15,
    "max_hold_hours": 72.0,
    "regrid_after_hours": 24.0,
    "regrid_out_pct": 0.05,
    "min_atr_pct": 0.003,
    "max_atr_pct": 0.03,
    "min_24h_volume_usd": 5_000_000.0,
    "max_spread_pct": 0.001,
    "poll_sec": 1.0,
    "time_sync": False,
}


def _cfg(**overrides: Any) -> GridConfig:
    """Конфиг по умолчанию + точечные правки."""
    return GridConfig(**{**CFG_KEYS, **overrides})


class FakeClient:
    """Клиент без сети: цена, фильтры и запрет реальных ордеров."""

    def __init__(self, price: float = 45.0) -> None:
        self.price = price
        self.placed: list[dict[str, Any]] = []
        self.filters = BybitClient.InstrumentFilters(
            tick_size=0.01,
            qty_step=0.001,
            min_qty=0.001,
            min_notional=5.0,
        )

    async def sync_time(self) -> int:
        return 1

    async def get_price(self, symbol: str) -> float:
        return self.price

    async def get_instrument_filters(
        self,
        symbol: str,
    ) -> BybitClient.InstrumentFilters:
        return self.filters

    async def place_order(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.placed.append({"args": args, **kwargs})
        return {"result": {"orderId": "fake"}}

    async def cancel_order(self, symbol: str, order_id: str) -> dict[str, Any]:
        return {"result": {}}

    async def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        return []


def _bot(
    tmp_path: Path,
    client: FakeClient | None = None,
    **overrides: Any,
) -> GridBot:
    cfg = _cfg(
        state_file=str(tmp_path / "state.json"),
        jsonl_file=str(tmp_path / "events.jsonl"),
        control_file=str(tmp_path / "control.json"),
        **overrides,
    )
    return GridBot(
        cfg,
        client=client if client is not None else FakeClient(),  # type: ignore[arg-type]
        jsonl=JsonlLogger(cfg.jsonl_file),
    )


def _levels() -> list[float]:
    return calc_grid_levels(40.0, 50.0, 10)


def _sides(orders: list[tuple[str, int]]) -> list[tuple[str, float]]:
    levels = _levels()
    return [(side, levels[idx]) for side, idx in orders]


# ========================= 1-3: стартовые ордера =========================


def test_long_initial_orders() -> None:
    orders = _sides(initial_orders("long", _levels(), 50.0))
    assert orders == [(BUY, float(level)) for level in range(41, 50)]


def test_short_initial_orders() -> None:
    orders = _sides(initial_orders("short", _levels(), 40.0))
    assert orders == [(SELL, float(level)) for level in range(42, 51)]


def test_neutral_initial_orders() -> None:
    orders = _sides(initial_orders("neutral", _levels(), 45.0))
    assert orders == (
        [(BUY, float(level)) for level in range(41, 45)]
        + [(SELL, float(level)) for level in range(46, 51)]
    )


# ========================= 4-6: парные ордера =========================


def test_long_round_trip_counter() -> None:
    assert counter_order(BUY, 0, 10) == (SELL, 1)  # BUY 41 → SELL 42


def test_short_round_trip_counter() -> None:
    assert counter_order(SELL, 8, 10) == (BUY, 7)  # SELL 49 → BUY 48


def test_neutral_both_counters() -> None:
    assert counter_order(BUY, 0, 10) == (SELL, 1)
    assert counter_order(SELL, 8, 10) == (BUY, 7)
    assert counter_order(BUY, 9, 10) is None
    assert counter_order(SELL, 0, 10) is None


# ========================= 7-9: стоп за границей =========================


def test_long_stop_loss() -> None:
    assert stop_triggered("long", 33.0, 40.0, 50.0, 0.15)
    assert not stop_triggered("long", 35.0, 40.0, 50.0, 0.15)


def test_short_stop_loss() -> None:
    assert stop_triggered("short", 58.0, 40.0, 50.0, 0.15)
    assert not stop_triggered("short", 57.0, 40.0, 50.0, 0.15)


def test_neutral_stop_loss_both_sides() -> None:
    assert stop_triggered("neutral", 33.0, 40.0, 50.0, 0.15)
    assert stop_triggered("neutral", 58.0, 40.0, 50.0, 0.15)


# ========================= 10: смена режима =========================


def test_switch_mode_rebuilds_orders(tmp_path: Path) -> None:
    client = FakeClient(price=45.0)
    bot = _bot(tmp_path, client)
    asyncio.run(bot.prepare())
    assert bot.pending  # neutral: buy ниже, sell выше

    asyncio.run(bot.switch_mode("short"))

    assert bot.mode == "short"
    assert {order.side for order in bot.pending} == {SELL}
    assert all(order.price > 45.0 for order in bot.pending)
    assert client.placed == []


# ========================= 11: комиссия =========================


def test_round_trip_profit_with_fee() -> None:
    result = round_trip_profit(100.0, 100.5, 1.0, 0.00055)
    assert result.profit_pct * 100 == pytest.approx(0.39, abs=0.01)
    assert result.fees_usd == pytest.approx(0.11, abs=0.01)


def test_ledger_closes_long_with_profit() -> None:
    ledger = Ledger()
    ledger.apply_fill(BUY, 1.0, 100.0, 0.0)
    result = ledger.apply_fill(SELL, 1.0, 100.5, 0.0)

    assert result.closed_qty == 1.0
    assert result.closed_side == "long"
    assert result.realized_usd == pytest.approx(0.5)
    assert ledger.qty == 0.0


# ========================= 12: DRY_RUN =========================


def test_dry_run_places_no_exchange_orders(tmp_path: Path) -> None:
    client = FakeClient(price=45.0)
    bot = _bot(tmp_path, client)
    asyncio.run(bot.prepare())

    assert bot.pending
    assert client.placed == []

    # цена дошла до нижнего уровня — dry-run «исполняет» лимитку
    asyncio.run(bot._simulate(41.0))
    events = [
        line
        for line in (tmp_path / "events.jsonl").read_text("utf-8").splitlines()
        if '"ORDER_FILLED"' in line
    ]
    assert events
    assert client.placed == []
    # после исполнения BUY 41 выставлен парный SELL 42
    assert any(
        order.side == SELL and order.price == pytest.approx(42.0)
        for order in bot.pending
    )


def test_stop_loss_closes_and_halts(tmp_path: Path) -> None:
    client = FakeClient(price=45.0)
    bot = _bot(tmp_path, client)
    asyncio.run(bot.prepare())
    asyncio.run(bot._simulate(41.0))
    assert bot.ledger.qty > 0

    client.price = 30.0
    assert asyncio.run(bot._check_stop(30.0)) is True
    assert bot.halted is True
    assert bot.ledger.qty == 0.0
    assert bot.pending == []


def test_kill_switch_closes_and_halts(tmp_path: Path) -> None:
    """Kill-switch: старт без ордеров, а на тике закрывает всё и стоп."""
    kill = tmp_path / "grid1.kill"
    kill.write_text("1", encoding="utf-8")
    bot = _bot(tmp_path, kill_switch_file=str(kill))
    asyncio.run(bot.prepare())
    assert bot.pending == []

    # Позиция открыта — kill-switch закрывает её и останавливает цикл.
    kill.unlink()
    bot = _bot(tmp_path, kill_switch_file=str(kill))
    asyncio.run(bot.prepare())
    asyncio.run(bot._simulate(41.0))
    assert bot.ledger.qty > 0
    kill.write_text("1", encoding="utf-8")
    asyncio.run(bot._tick())

    assert bot.halted is True
    assert bot.ledger.qty == 0.0
    events = [
        line
        for line in (tmp_path / "events.jsonl").read_text("utf-8").splitlines()
        if '"KILL_SWITCH"' in line
    ]
    assert events


def test_daily_loss_limit_blocks_entries(tmp_path: Path) -> None:
    """Дневной лимит отменяет ордера и не даёт новых входов."""
    bot = _bot(tmp_path, daily_loss_limit=20.0)
    asyncio.run(bot.prepare())
    assert bot.pending

    bot._day_pnl = -20.0
    asyncio.run(bot._tick())

    assert bot.pending == []
    assert bot._daily_halted is True
    assert bot.halted is False  # робот жив, запрещены только входы
    asyncio.run(bot.place_initial_orders())
    assert bot.pending == []
    state = bot.state_dict()
    assert state["daily_halted"] is True
    assert state["daily_pnl"] == pytest.approx(-20.0)

    # Новые сутки UTC снимают блокировку и заново выставляют сетку.
    bot._day = "1999-01-01"
    asyncio.run(bot._tick())
    assert bot._day != "1999-01-01"
    assert bot._day_pnl == 0.0
    assert bot._daily_halted is False
    assert bot.pending


def test_state_snapshot(tmp_path: Path) -> None:
    bot = _bot(tmp_path)
    asyncio.run(bot.prepare())

    state = bot.state_dict()

    assert state["symbol"] == "SOLUSDT"
    assert state["mode"] == "neutral"
    assert len(state["levels"]) == 10
    assert state["pending"]
    assert state["dry_run"] is True


def test_scan_symbols_filters_max_turnover() -> None:
    from types import SimpleNamespace

    from robot_grid1.scan import scan_symbols

    class FakeScanClient:
        async def get_all_tickers(self) -> list[dict[str, Any]]:
            return [
                {
                    "symbol": "MINUSDT",
                    "turnover24h": "5000000",
                    "bid1Price": "100",
                    "ask1Price": "100.05",
                },
                {
                    "symbol": "BIGUSDT",
                    "turnover24h": "50000000",
                    "bid1Price": "100",
                    "ask1Price": "100.05",
                },
            ]

        async def get_klines(
            self, symbol: str, interval: str = "1", limit: int = 10
        ) -> list[Any]:
            candle = SimpleNamespace(high=101.0, low=99.0, close=100.0)
            return [candle] * limit

    cfg = _cfg(max_24h_volume_usd=10_000_000.0)
    picks, checked = asyncio.run(scan_symbols(FakeScanClient(), cfg))  # type: ignore[arg-type]

    assert [pick.symbol for pick in picks] == ["MINUSDT"]
    assert checked == 1
