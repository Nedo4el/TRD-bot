"""Тесты TapeScalper: скорость ленты, фильтры, трейлинг, стоп, тейк, логи."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from robot_tape import strategy as st
from robot_tape.bot import TapeScalper
from robot_tape.config import TapeConfig
from robot_tape.ws_feed import TradesFeed, parse_trade_message

CLOCK = 1_700_000_000.0


class _Clock:
    def __init__(self, value: float = CLOCK) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def adv(self, seconds: float) -> float:
        self.value += seconds
        return self.value


def _cfg(tmp_path: Path, **overrides: Any) -> TapeConfig:
    data: dict[str, Any] = {
        "api_key": "",
        "api_secret": "",
        "symbol_list": ["SOLUSDT"],
        "category": "linear",
        "deposit_usd": 100.0,
        "leverage": 3.0,
        "margin_mode": "isolated",
        "dry_run": True,
        "testnet": True,
        "log_file": str(tmp_path / "tape.jsonl"),
        "text_log_file": str(tmp_path / "tape.log"),
        "state_file": str(tmp_path / "tape_state.json"),
    }
    data.update(overrides)
    return TapeConfig(**data)


def _bot(tmp_path: Path, clock: _Clock | None = None, **overrides: Any) -> TapeScalper:
    cfg = _cfg(tmp_path, **overrides)
    return TapeScalper(cfg, client=None, clock=clock or _Clock())


def _lines(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _events(path: Path, event: str) -> list[dict[str, Any]]:
    return [r for r in _lines(path) if r["event"] == event]


def _healthy_metrics(bot: TapeScalper, symbol: str = "SOLUSDT") -> None:
    bot.set_metrics(
        symbol,
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=10_000_000.0,
        price=100.0,
    )


def _fill_tape(
    bot: TapeScalper,
    symbol: str,
    now: float,
    *,
    background: int,
    spike: int,
    price_start: float = 100.0,
    price_end: float = 100.5,
    side: str = "Buy",
    qty: float = 1.0,
) -> None:
    """Залить фон (до now-2) и всплеск (последние <1 c).

    Всего background + spike = 9000 сделок → avg = 150 trades/sec за 60 c.
    """
    # фон: от now-59.5 до now-2.0, последняя сделка ровно на границе okна
    for i in range(background):
        frac = i / max(background - 1, 1)
        ts = now - 59.5 + frac * (59.5 - 2.0)
        bot.on_trade(
            {
                "symbol": symbol,
                "ts": ts,
                "price": price_start,
                "qty": qty,
                "side": side,
            },
        )
    # всплеск: ровно внутри последней секунды
    for j in range(spike):
        frac = j / max(spike - 1, 1)
        ts = now - 0.95 + frac * 0.95
        price = price_start + (price_end - price_start) * frac
        bot.on_trade(
            {
                "symbol": symbol,
                "ts": ts,
                "price": price,
                "qty": qty,
                "side": side,
            },
        )


def _open(bot: TapeScalper, side: str = st.LONG, price: float = 100.0) -> Any:
    return asyncio.run(bot.open_position("SOLUSDT", side, price=price))


# ============================== Сигнал и фильтры ==============================


def test_spike_4x_rising_price_and_positive_delta_is_long(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    _healthy_metrics(bot)
    now = clock()
    _fill_tape(
        bot,
        "SOLUSDT",
        now,
        background=8400,
        spike=600,
        price_start=100.0,
        price_end=100.5,
        side="Buy",
    )
    assert bot.calc_tape_speed("SOLUSDT", now) == pytest.approx(600.0)
    assert bot.calc_avg_speed("SOLUSDT", now) == pytest.approx(150.0)
    assert bot.calc_delta("SOLUSDT", now=now) == pytest.approx(600.0)

    signal = bot.check_spike("SOLUSDT", now=now)
    assert signal is not None
    assert signal.side == st.LONG
    assert signal.trades_per_sec == pytest.approx(600.0)
    assert signal.avg_trades_per_sec == pytest.approx(150.0)
    assert signal.multiplier == pytest.approx(4.0)
    assert signal.price == pytest.approx(100.5)
    assert signal.price_move_pct == pytest.approx(0.005)
    assert signal.delta == pytest.approx(600.0)
    assert signal.reason == "tape_spike"

    spikes = _events(tmp_path / "tape.jsonl", "TAPE_SPIKE")
    assert len(spikes) == 1
    for key in (
        "ts",
        "symbol",
        "trades_per_sec",
        "avg_trades_per_sec",
        "multiplier",
        "price",
        "delta",
    ):
        assert key in spikes[0]
    signals = _events(tmp_path / "tape.jsonl", "SIGNAL")
    assert len(signals) == 1
    assert signals[0]["side"] == st.LONG
    assert signals[0]["price_move_pct"] == pytest.approx(0.005)


def test_400_trades_per_sec_below_3x_multiplier_no_signal(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    decision = st.evaluate_entry(
        cfg,
        trades_per_sec=400.0,
        avg_speed=150.0,
        price_move=0.002,
        delta=100.0,
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=10_000_000.0,
    )
    assert decision.side is None
    assert decision.reason == st.NO_SPIKE
    assert decision.spike is False
    assert decision.multiplier == pytest.approx(400.0 / 150.0)


def test_quiet_tape_logs_filter_skip(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    _healthy_metrics(bot)
    now = clock()
    for i in range(100):
        bot.on_trade(
            {
                "symbol": "SOLUSDT",
                "ts": now - 0.5 + i * 0.005,
                "price": 100.0,
                "qty": 1.0,
                "side": "Buy",
            },
        )
    assert bot.calc_tape_speed("SOLUSDT", now) == pytest.approx(100.0)
    assert bot.check_spike("SOLUSDT", now=now) is None
    skipped = _events(tmp_path / "tape.jsonl", "FILTER_SKIP")
    assert skipped[-1]["reason"] == "quiet"
    assert skipped[-1]["symbol"] == "SOLUSDT"
    assert _events(tmp_path / "tape.jsonl", "SIGNAL") == []


def test_dead_tape_logs_filter_skip(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    _healthy_metrics(bot)
    now = clock()
    for i in range(30):
        bot.on_trade(
            {
                "symbol": "SOLUSDT",
                "ts": now - 0.5 + i * 0.015,
                "price": 100.0,
                "qty": 1.0,
                "side": "Buy",
            },
        )
    assert bot.calc_tape_speed("SOLUSDT", now) == pytest.approx(30.0)
    assert bot.check_spike("SOLUSDT", now=now) is None
    skipped = _events(tmp_path / "tape.jsonl", "FILTER_SKIP")
    assert skipped[-1]["reason"] == "dead"
    assert _events(tmp_path / "tape.jsonl", "SIGNAL") == []


def test_spike_but_delta_opposite_direction_skipped(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    decision = st.evaluate_entry(
        cfg,
        trades_per_sec=600.0,
        avg_speed=150.0,
        price_move=0.002,
        delta=-50.0,
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=10_000_000.0,
    )
    assert decision.side is None
    assert decision.reason == st.NO_DIRECTION
    assert decision.spike is True

    # без подтверждения дельты вход разрешён по направлению цены
    cfg_no_delta = _cfg(tmp_path, delta_confirm=False)
    allowed = st.evaluate_entry(
        cfg_no_delta,
        trades_per_sec=600.0,
        avg_speed=150.0,
        price_move=0.002,
        delta=-50.0,
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=10_000_000.0,
    )
    assert allowed.side == st.LONG


def test_spike_short_on_falling_price_negative_delta(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    decision = st.evaluate_entry(
        cfg,
        trades_per_sec=700.0,
        avg_speed=150.0,
        price_move=-0.003,
        delta=-200.0,
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=10_000_000.0,
    )
    assert decision.side == st.SHORT
    assert decision.reason is None
    assert decision.spike is True


def test_spike_with_flat_price_logs_no_direction(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    _healthy_metrics(bot)
    now = clock()
    _fill_tape(
        bot,
        "SOLUSDT",
        now,
        background=8400,
        spike=600,
        price_start=100.0,
        price_end=100.0,
        side="Buy",
    )
    assert bot.check_spike("SOLUSDT", now=now) is None
    skipped = _events(tmp_path / "tape.jsonl", "FILTER_SKIP")
    assert skipped[-1]["reason"] == "no_direction"
    assert len(_events(tmp_path / "tape.jsonl", "TAPE_SPIKE")) == 1
    assert _events(tmp_path / "tape.jsonl", "SIGNAL") == []


def test_wide_spread_logs_filter_skip(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    bot.set_metrics(
        "SOLUSDT",
        atr_pct=0.005,
        spread_pct=0.002,
        volume_24h=10_000_000.0,
    )
    assert bot.check_filters("SOLUSDT") is False
    now = clock()
    _fill_tape(
        bot,
        "SOLUSDT",
        now,
        background=8400,
        spike=600,
        price_start=100.0,
        price_end=100.5,
        side="Buy",
    )
    assert bot.check_spike("SOLUSDT", now=now) is None
    skipped = _events(tmp_path / "tape.jsonl", "FILTER_SKIP")
    assert skipped[-1]["reason"] == "spread"


def test_max_turnover_blocks_high_volume(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock, max_24h_volume_usd=20_000_000.0)
    bot.set_metrics(
        "SOLUSDT",
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=50_000_000.0,
    )
    assert bot.check_filters("SOLUSDT") is False

    decision = st.evaluate_entry(
        bot.cfg,
        trades_per_sec=600.0,
        avg_speed=150.0,
        price_move=0.002,
        delta=50.0,
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=50_000_000.0,
    )
    assert decision.side is None
    assert decision.reason == st.VOLUME


def test_position_open_ignores_new_signal(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    _healthy_metrics(bot)
    now = clock()
    position = _open(bot, st.LONG, 100.0)
    assert position is not None
    assert bot.can_open() is False
    _fill_tape(
        bot,
        "SOLUSDT",
        now,
        background=8400,
        spike=600,
        price_start=100.0,
        price_end=100.5,
        side="Buy",
    )
    assert bot.check_spike("SOLUSDT", now=now) is None
    assert asyncio.run(bot.open_position("SOLUSDT", st.LONG, price=100.5)) is None
    assert len(_events(tmp_path / "tape.jsonl", "POSITION_OPENED")) == 1
    assert _events(tmp_path / "tape.jsonl", "SIGNAL") == []


def test_cooldown_blocks_entry_and_logs(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    _healthy_metrics(bot)
    now = clock()
    bot.state.cooldown_until["SOLUSDT"] = now + 30.0
    assert bot.check_spike("SOLUSDT", now=now) is None
    skipped = _events(tmp_path / "tape.jsonl", "FILTER_SKIP")
    assert skipped[-1]["reason"] == "cooldown"


# ============================== Позиция ==============================


def test_take_profit_closes_position(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    position = _open(bot, st.LONG, 100.0)
    assert position is not None

    action = asyncio.run(bot.manage_position(position, 101.0, now=clock()))
    assert action == "take"
    assert bot.position is None
    closed = _events(tmp_path / "tape.jsonl", "POSITION_CLOSED")
    assert len(closed) == 1
    record = closed[0]
    assert record["reason"] == "take"
    assert record["symbol"] == "SOLUSDT"
    assert record["entry"] == 100.0
    assert record["exit"] == 101.0
    assert record["pnl_usd"] > 0
    assert record["pnl_pct"] > 0
    assert "costs_usd" in record
    assert bot.state.trades_today == 1
    assert bot.state.daily_pnl == pytest.approx(record["pnl_usd"], abs=1e-4)
    assert bot.state.cooldown_until["SOLUSDT"] == pytest.approx(clock() + 30.0)


def test_trailing_activates_at_half_percent_then_closes_on_pullback(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    position = _open(bot, st.LONG, 100.0)
    assert position is not None

    action = asyncio.run(bot.manage_position(position, 100.6, now=clock()))
    assert action is None
    assert position.trail_active is True
    assert position.trail_stop == pytest.approx(100.6 * 0.997)
    activated = _events(tmp_path / "tape.jsonl", "TRAIL_ACTIVATED")
    assert len(activated) == 1
    assert activated[0]["max_price"] == pytest.approx(100.6)
    assert activated[0]["trail_stop"] == pytest.approx(100.6 * 0.997)

    action = asyncio.run(bot.manage_position(position, 100.2, now=clock()))
    assert action == "trail"
    assert bot.position is None
    closed = _events(tmp_path / "tape.jsonl", "POSITION_CLOSED")
    assert closed[-1]["reason"] == "trail"
    assert closed[-1]["exit"] == 100.2


def test_stop_loss_closes_position(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(tmp_path, clock)
    position = _open(bot, st.LONG, 100.0)
    assert position is not None

    action = asyncio.run(bot.manage_position(position, 99.7, now=clock()))
    assert action == "stop"
    assert bot.position is None
    closed = _events(tmp_path / "tape.jsonl", "POSITION_CLOSED")
    assert closed[-1]["reason"] == "stop"
    assert closed[-1]["pnl_usd"] < 0


def test_short_position_levels_and_exits(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    position = st.make_position(cfg, "SOLUSDT", st.SHORT, 100.0, 1.0, 0.0)
    assert position.stop_price == pytest.approx(100.3)
    assert position.take_price == pytest.approx(99.0)
    assert st.update_position(position, 99.0, cfg) == "take"

    trailing = st.make_position(cfg, "SOLUSDT", st.SHORT, 100.0, 1.0, 0.0)
    assert st.update_position(trailing, 99.4, cfg) is None
    assert trailing.trail_active is True
    assert trailing.trail_stop == pytest.approx(99.4 * 1.003)
    assert st.update_position(trailing, 99.75, cfg) == "trail"

    stopped = st.make_position(cfg, "SOLUSDT", st.SHORT, 100.0, 1.0, 0.0)
    assert st.update_position(stopped, 100.3, cfg) == "stop"


def test_calc_qty_respects_risk_cap_and_exchange_limits(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    qty = st.calc_qty(
        cfg,
        100.0,
        100.0,
        qty_step=0.001,
        min_qty=0.001,
        min_notional=5.0,
    )
    # риск 1 USD / стоп 0.3% = 333.3, но плечо 3x ограничивает 300 USD
    assert qty == pytest.approx(3.0)

    higher_leverage = st.calc_qty(
        _cfg(tmp_path, leverage=10.0),
        100.0,
        100.0,
        qty_step=0.001,
        min_qty=0.001,
        min_notional=5.0,
    )
    assert higher_leverage == pytest.approx(3.333)

    assert (
        st.calc_qty(
            cfg,
            100.0,
            100.0,
            qty_step=0.001,
            min_qty=10.0,
            min_notional=0.0,
        )
        == 0.0
    )
    assert (
        st.calc_qty(
            cfg,
            100.0,
            100.0,
            qty_step=0.001,
            min_qty=0.0,
            min_notional=1000.0,
        )
        == 0.0
    )


# ============================== Логи и WS ==============================


def test_calibration_logs_average_and_finalizes(tmp_path: Path) -> None:
    clock = _Clock(1000.0)
    bot = _bot(tmp_path, clock)
    bot._started_at = 1000.0
    bot._calib_next = {"SOLUSDT": 1010.0}

    bot._maybe_log_calibration(1010.0)
    records = _events(tmp_path / "tape.jsonl", "CALIBRATION")
    assert len(records) == 1
    record = records[0]
    assert record["symbol"] == "SOLUSDT"
    assert record["window_sec"] == 60.0
    assert record["spike_threshold"] == 500.0
    assert record["quiet_threshold"] == 200.0
    assert record["dead_threshold"] == 50.0
    assert record["final"] is False

    # следующая точка — 1020; финальная запись после 60 секунд
    bot._maybe_log_calibration(1060.0)
    records = _events(tmp_path / "tape.jsonl", "CALIBRATION")
    assert len(records) == 2
    assert records[-1]["final"] is True
    assert "SOLUSDT" in bot._calibrated

    bot._maybe_log_calibration(1070.0)
    assert len(_events(tmp_path / "tape.jsonl", "CALIBRATION")) == 2


def test_parse_trade_message_and_feed_callback(tmp_path: Path) -> None:
    message = {
        "topic": "trades.SOLUSDT",
        "data": [
            {
                "T": 1_700_000_000_123,
                "p": "100.5",
                "v": "2",
                "S": "Buy",
                "s": "SOLUSDT",
            },
            {
                "T": 1_700_000_000_456,
                "p": "100.4",
                "v": "1.5",
                "S": "Sell",
                "s": "SOLUSDT",
            },
            {"T": 1_700_000_000_789, "p": "0", "v": "1", "S": "Buy", "s": "SOLUSDT"},
        ],
    }
    trades = parse_trade_message(message)
    assert len(trades) == 2
    assert trades[0] == {
        "symbol": "SOLUSDT",
        "ts": pytest.approx(1_700_000_000.123),
        "price": 100.5,
        "qty": 2.0,
        "side": "Buy",
    }
    assert trades[1]["side"] == "Sell"
    assert trades[1]["ts"] == pytest.approx(1_700_000_000.456)

    received: list[dict[str, Any]] = []
    feed = TradesFeed(_cfg(tmp_path), ["SOLUSDT"], received.append)
    feed._callback(message)
    assert len(received) == 2
    assert received[0]["side"] == "Buy"


def test_guards_halt_on_daily_loss_and_max_trades(tmp_path: Path) -> None:
    bot = _bot(tmp_path)
    bot._state.daily_pnl = -3.0
    assert bot._guards_block(100.0) is True
    assert bot.state.halted is True
    assert bot.state.halt_reason == "daily_loss_limit"
    records = _events(tmp_path / "tape.jsonl", "HALT")
    assert records[-1]["reason"] == "daily_loss_limit"

    bot2 = _bot(tmp_path)
    bot2._state.trades_today = 50
    assert bot2._guards_block(100.0) is True
    assert bot2.state.halt_reason == "max_trades"

    bot3 = _bot(tmp_path)
    bot3._state.equity_peak = 100.0
    bot3._equity = 94.0
    assert bot3._guards_block(100.0) is True
    assert bot3.state.halt_reason == "drawdown"


# ============================== Конфиг ==============================


def test_config_defaults_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.delenv("TESTNET", raising=False)
    cfg = TapeConfig(
        symbol_list=["solusdt"],
        log_file=str(tmp_path / "x.jsonl"),
        text_log_file=str(tmp_path / "x.log"),
        state_file=str(tmp_path / "x.json"),
    )
    assert cfg.symbol_list == ["SOLUSDT"]
    assert cfg.dry_run is True
    assert cfg.testnet is True
    assert cfg.max_concurrent == 1
    cfg.validate_for_live()

    with pytest.raises(ValidationError):
        TapeConfig(symbol_list=[])
    with pytest.raises(ValidationError):
        TapeConfig(symbol_list=["SOLUSDT"], leverage=0)
    with pytest.raises(ValidationError):
        TapeConfig(symbol_list=["SOLUSDT"], max_concurrent=2)
    with pytest.raises(ValidationError):
        TapeConfig(symbol_list=["SOLUSDT"], stop_pct=1.0)
    with pytest.raises(ValidationError):
        TapeConfig(symbol_list=["SOLUSDT"], tape_window_sec=0)
    with pytest.raises(ValidationError):
        TapeConfig(symbol_list=["SOLUSDT"], min_atr_pct=-0.1)
    with pytest.raises(ValueError):
        TapeConfig(
            symbol_list=["SOLUSDT"],
            min_atr_pct=0.02,
            max_atr_pct=0.01,
        ).validate_for_live()
    with pytest.raises(ValueError):
        TapeConfig(
            symbol_list=["SOLUSDT"],
            dry_run=False,
            api_key="",
            api_secret="",
        ).validate_for_live()


# ============================== Зоны POC / круглые ==============================


def test_zones_priority_round_poc_combo(tmp_path: Path) -> None:
    from robot_tape import zones

    cfg = _cfg(
        tmp_path,
        poc_zone_pct=0.01,
        round_zone_pct=0.01,
    )
    # 100.5: круглое 100 (0.5%), POC 100.4 (0.1%) → оба, высший приоритет
    combo = zones.detect_zone(cfg, 100.5, 100.4)
    assert combo.priority == zones.PRIORITY_COMBO
    assert combo.kind == zones.COMBO_ZONE
    assert combo.round_level == pytest.approx(100.0)
    assert combo.poc == pytest.approx(100.4)

    # POC далеко — только круглое
    only_round = zones.detect_zone(cfg, 100.5, 90.0)
    assert only_round.priority == zones.PRIORITY_ROUND
    assert only_round.kind == zones.ROUND_ZONE

    # круглое далеко (узкая зона) — только POC
    cfg_narrow = _cfg(tmp_path, poc_zone_pct=0.01, round_zone_pct=0.001)
    only_poc = zones.detect_zone(cfg_narrow, 100.5, 100.4)
    assert only_poc.priority == zones.PRIORITY_POC
    assert only_poc.kind == zones.POC_ZONE

    none = zones.detect_zone(cfg_narrow, 100.5, 90.0)
    assert none.priority == zones.PRIORITY_NONE
    assert none.in_zone is False

    # выключатель POC убирает POC-зону
    cfg_no_poc = _cfg(tmp_path, poc_zone_enabled=False, poc_zone_pct=0.01)
    skip_poc = zones.detect_zone(cfg_no_poc, 100.5, 100.5)
    assert skip_poc.poc is None
    assert skip_poc.priority == zones.PRIORITY_ROUND


def test_zones_round_step_scales_with_price() -> None:
    from robot_tape import zones

    assert zones.round_step(0.5) == pytest.approx(0.01)
    assert zones.round_step(143.2) == pytest.approx(10.0)
    assert zones.round_step(60_000.0) == pytest.approx(1000.0)
    level, dist = zones.nearest_round_level(143.2)
    assert level == pytest.approx(140.0)
    assert dist == pytest.approx(3.2 / 143.2)


def test_zone_filter_skips_outside_zone(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(
        tmp_path,
        clock,
        zone_filter_enabled=True,
        min_zone_priority=2,
        poc_zone_pct=0.01,
        round_zone_pct=0.001,
    )
    bot.set_metrics(
        "SOLUSDT",
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=10_000_000.0,
        price=100.5,
        poc=90.0,
    )
    now = clock()
    _fill_tape(
        bot,
        "SOLUSDT",
        now,
        background=8400,
        spike=600,
        price_start=100.0,
        price_end=100.5,
        side="Buy",
    )
    assert bot.check_spike("SOLUSDT", now=now) is None
    skipped = _events(tmp_path / "tape.jsonl", "FILTER_SKIP")
    assert skipped[-1]["reason"] == "zone"
    assert skipped[-1]["zone_priority"] == 0
    spikes = _events(tmp_path / "tape.jsonl", "TAPE_SPIKE")
    assert spikes[-1]["zone_priority"] == 0
    assert _events(tmp_path / "tape.jsonl", "SIGNAL") == []


def test_zone_filter_allows_poc_plus_round_top_priority(tmp_path: Path) -> None:
    clock = _Clock()
    bot = _bot(
        tmp_path,
        clock,
        zone_filter_enabled=True,
        min_zone_priority=3,
        poc_zone_pct=0.01,
        round_zone_pct=0.01,
    )
    bot.set_metrics(
        "SOLUSDT",
        atr_pct=0.005,
        spread_pct=0.0005,
        volume_24h=10_000_000.0,
        price=100.5,
        poc=100.4,
    )
    now = clock()
    _fill_tape(
        bot,
        "SOLUSDT",
        now,
        background=8400,
        spike=600,
        price_start=100.0,
        price_end=100.5,
        side="Buy",
    )
    signal = bot.check_spike("SOLUSDT", now=now)
    assert signal is not None
    assert signal.zone_priority == 3
    assert signal.zone_kind == "poc+round"
    logged = _events(tmp_path / "tape.jsonl", "SIGNAL")
    assert logged[-1]["zone_priority"] == 3
    assert logged[-1]["zone_kind"] == "poc+round"
    assert logged[-1]["zone_poc"] == pytest.approx(100.4)
    assert logged[-1]["zone_round"] == pytest.approx(100.0)


def test_zone_filter_requires_enabled_zone_source(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        zone_filter_enabled=True,
        poc_zone_enabled=False,
        round_zone_enabled=False,
    )
    with pytest.raises(ValueError):
        cfg.validate_for_live()
