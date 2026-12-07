"""Тесты robot_trend: config, state, risk, стаб-стратегия, order_flow."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import time
from pathlib import Path
from typing import Any, cast

import pytest

from core.bybit_client import BybitClient, Candle, Position
from robot_trend.config import TrendConfig
from robot_trend.guard import (
    GuardAction,
    GuardParams,
    GuardVerdict,
    PositionGuard,
)
from robot_trend.main import _core_config
from robot_trend.order_flow import OrderFlow
from robot_trend.risk import (
    cooldown_remaining,
    daily_stop_reason,
    entry_qty,
    on_price,
    position_pnl,
    should_kill,
    slippage_ok,
)
from robot_trend.state import (
    PHASE_IDLE,
    PHASE_IN_POSITION,
    PHASE_STOPPED,
    OpenPosition,
    StateStore,
)
from robot_trend.strategy import (
    Instruction,
    TrendParams,
    TrendStrategy,
    _HTFSnapshot,
    _Snapshot,
)

# ============================== config ==============================


def _cfg(**overrides: Any) -> TrendConfig:
    base: dict[str, Any] = {
        "api_key": "k",
        "api_secret": "s",
        "testnet": False,
        "category": "linear",
        "symbol": "BTCUSDT",
        "timeframe": "5",
        "deposit_usd": 100.0,
        "fixed_qty": 0.0,
        "position_pct": 10.0,
        "candles_warmup": 5,
        "poll_sec": 0.3,
        "pos_check_sec": 30.0,
        "wake_jitter_ms": 0,
        "max_loss_usd": 0.0,
        "max_drawdown_pct": 0.0,
        "slippage_pct": 0.005,
        "cooldown_sec": 0.0,
        "daily_loss_limit": 0.0,
        "max_trades_per_day": 0,
        "reconnect_sec": 2.0,
        "heartbeat_sec": 1.0,
        "recv_window": 10000,
        "time_sync": True,
        "kill_switch_file": "",
        "order_link_prefix": "tr-",
        "funding_aware": False,
        "funding_window_sec": 60.0,
        "requests_per_second": 100.0,
        "log_level": "INFO",
        "log_file": "logs/trend.log",
        "state_file": "data/trend_state.json",
        "ws_enabled": True,
    }
    base.update(overrides)
    return TrendConfig(**base)


def test_config_defaults() -> None:
    cfg = _cfg()
    assert cfg.symbol == "BTCUSDT"
    assert cfg.order_link_prefix == "tr-"
    assert cfg.timeframe == "5"
    assert cfg.htf_timeframe == "60"
    assert cfg.htf_candle_warmup == 250


def test_config_timeframe_must_be_positive_int() -> None:
    with pytest.raises(ValueError, match="TIMEFRAME"):
        _cfg(timeframe="abc")
    with pytest.raises(ValueError, match="TIMEFRAME"):
        _cfg(timeframe="0")
    with pytest.raises(ValueError, match="TIMEFRAME"):
        _cfg(htf_timeframe="abc")


def test_config_htf_must_be_slower_than_tf() -> None:
    # 30м/30м и 30м/15м — старший ТФ обязан быть медленнее рабочего
    with pytest.raises(ValueError, match="HTF_TIMEFRAME"):
        _cfg(timeframe="30", htf_timeframe="30")
    with pytest.raises(ValueError, match="HTF_TIMEFRAME"):
        _cfg(timeframe="30", htf_timeframe="15")
    # а корректная пара проходит
    assert _cfg(timeframe="5", htf_timeframe="60").htf_timeframe == "60"


def test_config_position_pct_range() -> None:
    with pytest.raises(ValueError, match="POSITION_PCT"):
        _cfg(position_pct=0.0)
    with pytest.raises(ValueError, match="POSITION_PCT"):
        _cfg(position_pct=150.0)


def test_config_slippage_and_prefix_validation() -> None:
    with pytest.raises(ValueError, match="SLIPPAGE_PCT"):
        _cfg(slippage_pct=1.5)
    with pytest.raises(ValueError, match="ORDER_LINK_ID_PREFIX"):
        _cfg(order_link_prefix="")


def test_config_negative_seconds_rejected() -> None:
    with pytest.raises(ValueError):
        _cfg(cooldown_sec=-1.0)
    with pytest.raises(ValueError):
        _cfg(poll_sec=0.0)
    with pytest.raises(ValueError):
        _cfg(recv_window=0)


def test_validate_for_live_requires_keys() -> None:
    cfg = _cfg(api_key="", api_secret="")
    with pytest.raises(ValueError, match="BYBIT_API_KEY"):
        cfg.validate_for_live()


def test_validate_for_live_rejects_spot_and_no_size() -> None:
    with pytest.raises(ValueError, match="linear"):
        _cfg(category="spot").validate_for_live()
    with pytest.raises(ValueError, match="QTY"):
        _cfg(fixed_qty=0.0, deposit_usd=0.0).validate_for_live()
    with pytest.raises(ValueError, match="WS_ENABLED"):
        _cfg(ws_enabled=False).validate_for_live()


def test_order_notional() -> None:
    assert _cfg(deposit_usd=200.0, position_pct=10.0).order_notional() == 20.0
    assert _cfg(fixed_qty=0.01).order_notional() == 0.0


# ============================== state ==============================


def test_state_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    store = StateStore(path, symbol="BTCUSDT")
    store.state.position = OpenPosition(
        entry_price=100.0, qty=0.1, side="long", stop_loss=95.0, take_profit=110.0
    )
    store.state.phase = PHASE_IN_POSITION
    store.state.day = "2026-09-29"
    store.state.day_pnl = -3.5
    store.state.day_trades = 2
    store.state.last_close_at = 123.0
    store.state.kill = True
    asyncio.run(store.save())

    loaded = StateStore(path, symbol="BTCUSDT")
    st = loaded.state
    assert st.phase == PHASE_IN_POSITION
    assert st.position is not None
    assert st.position.entry_price == 100.0
    assert st.position.stop_loss == 95.0
    assert st.day_pnl == -3.5
    assert st.day_trades == 2
    assert st.last_close_at == 123.0
    assert st.kill is True
    assert st.symbol == "BTCUSDT"


def test_state_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{oops", encoding="utf-8")
    store = StateStore(path, symbol="BTCUSDT")
    assert store.state.position is None
    assert store.state.phase == PHASE_IDLE


def test_state_reads_utf16_file(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps(
            {
                "symbol": "BTCUSDT",
                "phase": "IN_POSITION",
                "position": {"entry_price": 100.0, "qty": 0.1, "side": "long"},
                "day_trades": 3,
            }
        ),
        encoding="utf-16",
    )
    store = StateStore(path, symbol="BTCUSDT")
    assert store.state.phase == PHASE_IN_POSITION
    assert store.state.position is not None
    assert store.state.day_trades == 3


def test_state_wrong_symbol_raises(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"symbol": "ETHUSDT"}), encoding="utf-8")
    with pytest.raises(ValueError, match="другого инструмента"):
        StateStore(path, symbol="BTCUSDT")


def test_state_newer_schema_raises(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps({"symbol": "BTCUSDT", "schema_version": 99}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="новее кода"):
        StateStore(path, symbol="BTCUSDT")


# ============================== risk ==============================


def test_entry_qty_fixed_and_pct() -> None:
    assert entry_qty(0.01, 100.0, 10.0, 50.0) == 0.01
    # 100$ * 10% / 50 = 0.2
    assert entry_qty(0.0, 100.0, 10.0, 50.0) == pytest.approx(0.2)
    assert entry_qty(0.0, 100.0, 10.0, 0.0) == 0.0


def test_position_pnl_long_short() -> None:
    assert position_pnl(100.0, 110.0, 2.0, "long") == 20.0
    assert position_pnl(100.0, 110.0, 2.0, "short") == -20.0


def test_slippage_ok() -> None:
    assert slippage_ok(100.0, 100.4, 0.005)
    assert not slippage_ok(100.0, 102.0, 0.005)
    assert slippage_ok(100.0, 102.0, 0.0)  # выключено
    assert not slippage_ok(0.0, 100.0, 0.01)


def test_cooldown_remaining() -> None:
    now = 1000.0
    assert cooldown_remaining(now - 10.0, now, 60.0) == pytest.approx(50.0)
    assert cooldown_remaining(now - 120.0, now, 60.0) == 0.0
    assert cooldown_remaining(now, now, 0.0) == 0.0
    assert cooldown_remaining(0.0, now, 60.0) == 0.0


def test_daily_stop_reason() -> None:
    assert daily_stop_reason(-10.0, 0, 10.0, 0) == "daily_loss"
    assert daily_stop_reason(0.0, 5, 0.0, 5) == "max_trades"
    assert daily_stop_reason(0.0, 0, 0.0, 0) is None
    assert daily_stop_reason(-100.0, 100, 0.0, 0) is None  # всё выключено


def test_should_kill() -> None:
    # убыток сессии
    assert should_kill(-10.0, 0.0, 100.0, 10.0, 0.0)
    # просадка от пика: пик 10, сейчас -1, порог 5 → kill
    assert should_kill(-1.0, 10.0, 100.0, 0.0, 0.05)
    # ничего не включено
    assert not should_kill(-1000.0, 0.0, 100.0, 0.0, 0.0)


# ---- on_price: BE + трейлинг (активация +2%, стоп двигается только в плюс) ----


def _on_price(**overrides: Any) -> Any:
    base: dict[str, Any] = {
        "entry": 100.0,
        "peak": 100.0,
        "price": 100.0,
        "current_stop": 98.0,
        "stop_pct": 0.02,
        "be_trigger_pct": 0.02,
        "be_offset_pct": 0.0,
        "trail_pct": 0.02,
        "be_active": False,
        "side": "long",
    }
    base.update(overrides)
    return on_price(**base)


def test_on_price_before_trigger_keeps_initial_stop() -> None:
    # +1.9%:BE/trail ещё не включены, стоп остаётся -2%
    d = _on_price(price=101.9, peak=101.9)
    assert d.stop_loss == pytest.approx(98.0)
    assert not d.be_active
    assert not d.update_server


def test_on_price_be_moves_stop_to_entry() -> None:
    # +2%: безубыток — стоп на цену входа
    d = _on_price(price=102.0, peak=102.0)
    assert d.be_active
    assert d.stop_loss == pytest.approx(100.0)
    assert d.update_server


def test_on_price_trail_follows_peak() -> None:
    # +5%: trail = пик - 2% = 105 * 0.98 = 102.9 (выше безубытка)
    d = _on_price(price=105.0, peak=105.0)
    assert d.be_active
    assert d.stop_loss == pytest.approx(102.9)
    # откат: стоп не опускается (монотонность)
    d2 = _on_price(price=103.0, peak=105.0, current_stop=d.stop_loss, be_active=True)
    assert d2.stop_loss == pytest.approx(102.9)
    assert not d2.update_server


def test_on_price_short_mirrored() -> None:
    # шорт: активация при цене <= входа - 2%, стоп сверху
    # trail = минимум цены * 1.02
    d = _on_price(
        price=95.0,
        peak=95.0,
        current_stop=102.0,
        side="short",
    )
    assert d.be_active
    assert d.stop_loss == pytest.approx(95.0 * 1.02)  # 96.9
    # до активации стоп остаётся +2% от входа
    d0 = _on_price(price=98.5, peak=98.5, current_stop=102.0, side="short")
    assert not d0.be_active
    assert d0.stop_loss == pytest.approx(102.0)


def test_on_price_trail_disabled_when_zero() -> None:
    # trail_pct=0: только BE, стоп стоит на входе даже откатываясь с пика
    d = _on_price(price=110.0, peak=110.0, trail_pct=0.0)
    assert d.be_active
    assert d.stop_loss == pytest.approx(100.0)


# ---- отдельный порог включения трейлинга (TRAIL_TRIGGER) ----
# BE на +5% -> стоп +1%, трейлинг 2% ждёт +9%


def _be5_trail9(**overrides: Any) -> Any:
    base: dict[str, Any] = {
        "be_trigger_pct": 0.05,
        "be_offset_pct": 0.01,
        "trail_pct": 0.02,
        "trail_trigger_pct": 0.09,
    }
    base.update(overrides)
    return _on_price(**base)


def test_trail_waits_for_trigger_after_be() -> None:
    # +6%: BE уже перевёл стоп в +1%, но пик < +9% — трейлинг ещё спит
    d = _be5_trail9(price=106.0, peak=106.0)
    assert d.be_active
    assert d.stop_loss == pytest.approx(101.0)


def test_trail_arms_at_trigger() -> None:
    # +9.5%: трейлинг включился -> стоп = пик - 2%
    d = _be5_trail9(price=109.5, peak=109.5)
    assert d.stop_loss == pytest.approx(109.5 * 0.98)


def test_trail_stays_armed_after_pullback() -> None:
    # пик 110 дал стоп 107.8; цена вернулась к 108 — трейлинг не разоружается
    d = _be5_trail9(price=108.0, peak=110.0, current_stop=107.8, be_active=True)
    assert d.stop_loss == pytest.approx(107.8)
    assert not d.update_server


def test_trail_trigger_short_mirrored() -> None:
    # шорт: BE на -5%, трейлинг 2% включается на -9%
    d = _be5_trail9(price=90.5, peak=90.5, current_stop=102.0, side="short")
    assert d.stop_loss == pytest.approx(90.5 * 1.02)
    d0 = _be5_trail9(price=94.0, peak=94.0, current_stop=102.0, side="short")
    assert d0.stop_loss == pytest.approx(99.0)


# ============================== стратегия ==============================


def _trend_candles(
    flat: int = 260,
    rally: int = 20,
    pull: int = 6,
    resume: int = 4,
    vol: float = 600.0,
) -> list[Candle]:
    """Флэт → рост → откат → возобновление.

    На последних двух свечах происходит отскок от EMA_FAST:
    précédente свеча падает к EMA_FAST (откат), текущая закрывается выше неё.
    """
    out: list[Candle] = []
    price = 100.0
    ts = 0

    def add(o: float, c: float, v: float) -> None:
        nonlocal price, ts
        out.append(
            Candle(ts * 300_000, o, max(o, c) * 1.002, min(o, c) * 0.999, c, v),
        )
        price = c
        ts += 1

    for i in range(flat):
        add(price, price + (0.05 if i % 2 else -0.05), 100.0)
    for _ in range(rally):
        add(price, price * 1.008, 300.0)
    for _ in range(pull):
        add(price, price * 0.99, 150.0)
    for _ in range(resume):
        add(price, price * 1.012, vol)
    # отскок от EMA_FAST: свеча падает глубоко (дотрагивается до EMA),
    # затем закрывается nettement выше неё
    add(price, price * 0.95, vol)
    add(price * 0.95, price * 0.95 * 1.08, vol)
    return out


def _htf_candles(direction: int = 1, flat: int = 200, trend: int = 30) -> list[Candle]:
    """Старший ТФ (30м): длинный флэт → тренд direction (+1 вверх / -1 вниз).

    После флэта EMA сходится; 30 импульсных свечей дают ADX >= 25
    и явное направление (trend_up при +1, trend_down при -1).
    """
    out: list[Candle] = []
    price = 100.0
    ts = 0

    def add(o: float, c: float, v: float) -> None:
        nonlocal price, ts
        out.append(
            Candle(ts * 1_800_000, o, max(o, c) * 1.002, min(o, c) * 0.999, c, v),
        )
        price = c
        ts += 1

    step = 1.012 if direction >= 1 else 0.988
    for i in range(flat):
        add(price, price + (0.05 if i % 2 else -0.05), 100.0)
    for _ in range(trend):
        add(price, price * step, 300.0)
    return out


def test_params_defaults_match_table() -> None:
    p = TrendParams()
    assert (p.timeframe_min, p.htf_min, p.htf_warmup) == (5, 60, 250)
    assert (p.ema_fast, p.ema_slow, p.ema_macro) == (23, 50, 200)
    assert (p.adx_period, p.adx_threshold) == (14, 30.0)
    assert (p.sl_pct, p.take_pct) == (0.03, 0.10)
    assert (p.be_trigger_pct, p.be_offset_pct, p.trail_pct) == (0.0, 0.0, 0.0)
    assert (p.vol_period, p.vol_mult) == (20, 1.0)
    assert p.ema_min_spread_pct == 0.1
    assert p.entry_on_pullback is True


def test_params_validation() -> None:
    with pytest.raises(ValueError, match="EMA"):
        TrendParams(ema_fast=50, ema_slow=20)
    with pytest.raises(ValueError, match=">= 2"):
        TrendParams(vol_period=1)
    with pytest.raises(ValueError, match="SL_PCT"):
        TrendParams(sl_pct=0.0)
    with pytest.raises(ValueError, match="TAKE_PCT"):
        TrendParams(take_pct=-0.01)
    with pytest.raises(ValueError, match="TRAIL_PCT"):
        TrendParams(trail_pct=-0.01)
    with pytest.raises(ValueError, match="ADX_THRESHOLD"):
        TrendParams(adx_threshold=-1.0)
    with pytest.raises(ValueError, match="TIMEFRAME"):
        TrendParams(timeframe_min=30, htf_min=5)
    with pytest.raises(ValueError, match="HTF_WARMUP"):
        TrendParams(htf_warmup=100)


def test_params_from_env_symbol_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    # ТФ берутся из окружения
    monkeypatch.setenv("TIMEFRAME", "15")
    monkeypatch.setenv("HTF_TIMEFRAME", "60")
    p = TrendParams.from_env("SOLUSDT")
    assert (p.timeframe_min, p.htf_min) == (15, 60)
    monkeypatch.setenv("ADX_THRESHOLD", "30")
    assert TrendParams.from_env("SOLUSDT").adx_threshold == 30.0
    monkeypatch.setenv("TAKE_PCT", "0.15")
    assert TrendParams.from_env("SOLUSDT").take_pct == 0.15


def test_decide_hold_on_insufficient_data() -> None:
    strat = TrendStrategy()
    assert strat.decide([], [], None) is None
    pos = OpenPosition(entry_price=100.0, qty=0.1, side="long")
    # мало свечей рабочего ТФ (нужно >= VOL_PERIOD + 2)
    assert strat.decide(_trend_candles(flat=10, rally=0, resume=0), [], pos) is None
    # мало свечей старшего ТФ — входа нет
    assert strat.decide(_trend_candles(), [], None) is None


def test_decide_enter_long_on_ema_pullback() -> None:
    strat = TrendStrategy()
    candles = _trend_candles()
    ltf = strat._snapshot(candles)
    assert ltf is not None
    # после отката и возобновления роста цена выше EMA_FAST, предыдущая дотронулась до него
    assert ltf.pullback_long
    htf = strat._htf_snapshot(_htf_candles())
    assert htf is not None and htf.trend_up
    assert strat._entry(ltf, htf)[0] == "long"

    ins = strat.decide(candles, _htf_candles(), None)
    assert ins is not None and ins.action == "enter"
    assert ins.side == "long"
    # стоп -3%, тейк +10% от цены входа
    assert ins.stop == pytest.approx(ltf.close * 0.97)
    assert ins.take == pytest.approx(ltf.close * 1.10)
    assert "EMA pullback long" in ins.reason
    assert "HTF ADX" in ins.reason


def test_htf_snapshot_direction_and_strength() -> None:
    strat = TrendStrategy()
    up = strat._htf_snapshot(_htf_candles(1))
    assert up is not None
    assert up.trend_up and not up.trend_down
    assert up.adx >= 25.0 and up.di_plus > up.di_minus

    down = strat._htf_snapshot(_htf_candles(-1))
    assert down is not None
    assert down.trend_down and not down.trend_up
    assert down.adx >= 25.0 and down.di_minus > down.di_plus

    assert strat._htf_snapshot([]) is None
    assert strat._htf_snapshot(_htf_candles()[:100]) is None  # < EMA_MACRO + 2


def test_entry_requires_htf_direction() -> None:
    strat = TrendStrategy()
    ltf = strat._snapshot(_trend_candles())
    assert ltf is not None and ltf.pullback_long
    up = strat._htf_snapshot(_htf_candles(1))
    down = strat._htf_snapshot(_htf_candles(-1))
    assert up is not None and down is not None
    # направление HTF совпадает — вход есть
    assert strat._entry(ltf, up)[0] == "long"
    # HTF вниз — лонг запрещён
    assert strat._entry(ltf, down)[0] is None
    # слабый тренд старшего ТФ (ADX < порога) — входа нет
    weak = dataclasses.replace(up, adx=10.0)
    assert strat._entry(ltf, weak)[0] is None


def test_decide_enter_requires_htf() -> None:
    strat = TrendStrategy()
    candles = _trend_candles()
    assert strat.decide(candles, _htf_candles(-1), None) is None
    ins = strat.decide(candles, _htf_candles(1), None)
    assert ins is not None and ins.action == "enter" and ins.side == "long"


def test_decide_no_entry_without_volume() -> None:
    # объём свечи ниже VOL_MULT x SMA20 — пробой не подтверждён
    strat = TrendStrategy()
    ltf = strat._snapshot(_trend_candles(vol=100.0))
    assert ltf is not None and ltf.vol_ratio < 1.3
    htf = strat._htf_snapshot(_htf_candles())
    assert htf is not None
    assert strat._entry(ltf, htf)[0] is None
    assert strat.decide(_trend_candles(vol=100.0), _htf_candles(), None) is None


def test_decide_no_entry_when_adx_filter_blocks() -> None:
    # ADX-порог применяется к свечам старшего ТФ (30м)
    strat = TrendStrategy(TrendParams(adx_threshold=1000.0))
    assert strat.decide(_trend_candles(), _htf_candles(), None) is None


def test_entry_short_and_stop_take_mirror() -> None:
    # зеркальный путь: отскок вниз + медвежий режим старшего ТФ
    ltf = _Snapshot(
        close=100.0,
        ema_fast=99.0,
        ema_slow=100.0,
        spread_pct=1.0,
        vol_ratio=2.0,
        pullback_long=False,
        pullback_short=True,
    )
    htf = _HTFSnapshot(
        trend_up=False, trend_down=True, adx=30.0, di_plus=5.0, di_minus=50.0
    )
    strat = TrendStrategy()
    assert strat._entry(ltf, htf)[0] == "short"
    stop, take = strat._stop_take(ltf, "short")
    assert stop == pytest.approx(100.0 * 1.03)
    assert take == pytest.approx(100.0 * 0.90)
    # без отскака — входа нет
    assert strat._entry(dataclasses.replace(ltf, pullback_short=False), htf)[0] is None
    assert strat._entry(dataclasses.replace(ltf, vol_ratio=0.5), htf)[0] is None
    # старший ТФ вверх — шорт запрещён
    up = dataclasses.replace(htf, trend_up=True, trend_down=False)
    assert strat._entry(ltf, up)[0] is None


def test_decide_hold_when_position_open() -> None:
    # с открытой позицией стратегия не закрывает по сигналу:
    # выход только по серверному SL / TP биржи
    strat = TrendStrategy()
    pos = OpenPosition(entry_price=110.0, qty=0.1, side="long")
    assert strat.decide(_trend_candles(), [], pos) is None
    assert strat.decide(_trend_candles(resume=0), [], pos) is None
    short = OpenPosition(entry_price=110.0, qty=0.1, side="short")
    assert strat.decide(_trend_candles(), [], short) is None


def test_check_signal_entry_then_hold() -> None:
    strat = TrendStrategy()
    assert strat.check_signal([]).action == "hold"
    # без свечей старшего ТФ вход невозможен
    no_htf = strat.check_signal(_trend_candles())
    assert no_htf.action == "hold" and "старшего ТФ" in no_htf.reason

    # длинный рабочий ряд: к концу накопилось достаточно закрытых HTF свечей
    strat.set_htf(_htf_candles())
    candles = _trend_candles(flat=1300)
    sig = strat.check_signal(candles)
    assert sig.action == "buy"
    assert sig.stop_loss is not None and sig.take_profit is not None
    # позиция в памяти — повторного входа нет
    assert strat.check_signal(candles).action == "hold"

    # после закрытия сделки память сбрасывается и тот же сигнал снова валиден
    strat.on_position_closed("long")
    after = strat.check_signal(candles)
    assert after.action == "buy"


def test_closed_htf_no_hindsight() -> None:
    # свечи HTF считаются закрытыми только к моменту закрытия рабочей свечи
    strat = TrendStrategy()
    strat.set_htf(_htf_candles())
    # закрытие первой 5м-свечи (t=300с): HTF-свеча [0..60м) ещё открыта
    assert strat._closed_htf(Candle(0, 100.0, 101.0, 99.0, 100.0, 1.0)) == []
    # закрытие в t=60м: HTF-свеча [0..60м) закрыта и включается
    closed = strat._closed_htf(Candle(3_600_000, 100.0, 101.0, 99.0, 100.0, 1.0))
    assert closed and closed[-1].open_time == 0
    assert all(c.open_time + 3_600_000 <= 3_600_000 for c in closed)


# ============================== фейки для order_flow ==============================


def _candles(n: int = 6, offset: int = 0) -> list[Candle]:
    """n свечей, последняя — формирующаяся (её order_flow отрезает)."""
    out: list[Candle] = []
    for i in range(n):
        t = (offset + i) * 300_000
        out.append(
            Candle(
                open_time=t, open=100.0, high=101.0, low=99.0, close=100.0, volume=1.0
            )
        )
    return out


class FakeClient:
    def __init__(self) -> None:
        self.price = 100.0
        self.candles: list[Candle] = _candles()
        self.position: Position | None = None
        self.placed: list[dict[str, Any]] = []
        self.sl_calls: list[tuple[float, float | None]] = []
        self.closed = 0
        self.cancelled_all = 0
        self.last_pnl: float | None = None
        self.last_exit_price = 0.0
        self.funding_at: float | None = None
        self.fail_sl = False
        self.open_orders: list[dict[str, Any]] = []
        self.cancelled_orders: list[str] = []

    async def get_price(self, symbol: str) -> float:
        return self.price

    async def get_klines(
        self,
        symbol: str,
        interval: str | None = None,
        limit: int | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> list[Candle]:
        return list(self.candles)

    async def place_order(
        self,
        symbol: str,
        side: str,
        qty: float,
        order_type: str = "Market",
        price: float | None = None,
        *,
        post_only: bool = False,
        reduce_only: bool = False,
        position_idx: int | None = None,
        order_link_id: str | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
    ) -> dict[str, Any]:
        self.placed.append(
            {
                "side": side,
                "qty": qty,
                "type": order_type,
                "price": price,
                "link": order_link_id,
                "reduce_only": reduce_only,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
            }
        )
        if order_type == "Market" and not reduce_only:
            self.position = Position(
                symbol=symbol,
                side=side,
                size=qty,
                avg_price=self.price,
                unrealised_pnl=0.0,
            )
        elif reduce_only and self.position is not None:
            left = self.position.size - qty
            self.position = (
                None
                if left <= 0
                else Position(
                    symbol=symbol,
                    side=self.position.side,
                    size=left,
                    avg_price=self.position.avg_price,
                    unrealised_pnl=0.0,
                )
            )
        return {"result": {"orderId": "oid-1"}}

    async def set_stop_loss_take_profit(
        self,
        symbol: str,
        stop_loss: float,
        take_profit: float | None = None,
    ) -> dict[str, Any]:
        if self.fail_sl:
            raise RuntimeError("set_trading_stop failed")
        self.sl_calls.append((stop_loss, take_profit))
        return {}

    async def get_position(self, symbol: str) -> Position | None:
        return self.position

    async def close_position(
        self, symbol: str, qty: float, side: str
    ) -> dict[str, Any]:
        self.closed += 1
        self.position = None
        return {}

    async def get_last_closed_pnl(self, symbol: str) -> float | None:
        return self.last_pnl

    async def get_last_closed_pnl_info(self, symbol: str) -> dict[str, float] | None:
        if self.last_pnl is None:
            return None
        return {"pnl": self.last_pnl, "exit_price": self.last_exit_price}

    async def get_next_funding_time(self, symbol: str) -> float | None:
        return self.funding_at

    async def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        return list(self.open_orders)

    async def cancel_order(self, symbol: str, order_id: str) -> dict[str, Any]:
        self.cancelled_orders.append(order_id)
        self.open_orders = [
            row for row in self.open_orders if row.get("orderId") != order_id
        ]
        return {}

    async def cancel_all_orders(self, symbol: str) -> dict[str, Any]:
        self.cancelled_all += 1
        self.open_orders.clear()
        return {}


class FakeFeed:
    def __init__(self) -> None:
        self.candles: asyncio.Queue[Any] = asyncio.Queue()
        self.prices: asyncio.Queue[Any] = asyncio.Queue()
        self.order_events: asyncio.Queue[Any] = asyncio.Queue()
        self.exec_events: asyncio.Queue[Any] = asyncio.Queue()
        self.wallet_events: asyncio.Queue[Any] = asyncio.Queue()
        self.position_events: asyncio.Queue[Any] = asyncio.Queue()
        self.last_price = 100.0
        self.last_balance = 0.0
        self.resync_needed = False


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def notify(self, text: str) -> None:
        self.sent.append(text)


class CountingStrategy(TrendStrategy):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.instruction: Instruction | None = None
        self.htf: list[Candle] = []

    def decide(
        self, candles: list[Candle], htf: list[Candle], position: Any
    ) -> Instruction | None:
        self.calls += 1
        self.htf = htf
        return self.instruction


def _filters() -> BybitClient.InstrumentFilters:
    return BybitClient.InstrumentFilters(
        tick_size=0.1,
        qty_step=0.001,
        min_qty=0.001,
        min_notional=5.0,
    )


def _make_flow(
    tmp_path: Path,
    cfg: TrendConfig | None = None,
    client: FakeClient | None = None,
    feed: FakeFeed | None = None,
    notifier: FakeNotifier | None = None,
    strategy: CountingStrategy | None = None,
) -> tuple[OrderFlow, FakeClient, FakeFeed, CountingStrategy, StateStore]:
    cfg = cfg or _cfg()
    client = client or FakeClient()
    feed = feed or FakeFeed()
    notifier = notifier or FakeNotifier()
    strategy = strategy or CountingStrategy()
    store = StateStore(tmp_path / "state.json", symbol=cfg.symbol)
    flow = OrderFlow(  # type: ignore[arg-type]
        cfg=cfg,
        client=client,  # type: ignore[arg-type]
        feed=feed,  # type: ignore[arg-type]
        store=store,
        notifier=notifier,  # type: ignore[arg-type]
        strategy=strategy,
        filters=_filters(),
    )
    return flow, client, feed, strategy, store


def _enter_instruction() -> Instruction:
    return Instruction(
        action="enter",
        side="long",
        stop=95.0,
        take=105.0,
        reason="test",
    )


# ============================== order_flow: вход ==============================


def test_enter_full_flow(tmp_path: Path) -> None:
    flow, client, _feed, strategy, store = _make_flow(tmp_path)
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())

    assert len(client.placed) == 1
    order = client.placed[0]
    assert order["side"] == "Buy"
    assert order["qty"] == pytest.approx(0.1)  # 100$*10% / 100$
    assert order["type"] == "Market"
    assert order["link"] is not None
    assert order["link"].startswith("tr-")
    assert len(order["link"]) <= 36

    assert client.sl_calls == [(95.0, 105.0)]
    st = store.state
    assert st.phase == PHASE_IN_POSITION
    assert st.position is not None
    assert st.position.entry_price == 100.0
    assert st.position.side == "long"
    assert st.position.stop_loss == 95.0


def test_enter_without_stop_rejected(tmp_path: Path) -> None:
    flow, client, _feed, strategy, store = _make_flow(tmp_path)
    strategy.instruction = Instruction(action="enter", side="long", reason="no sl")
    asyncio.run(flow._tick())
    assert client.placed == []
    assert store.state.position is None


def test_enter_bad_side_rejected(tmp_path: Path) -> None:
    flow, client, _feed, strategy, store = _make_flow(tmp_path)
    strategy.instruction = Instruction(
        action="enter", side="long!", stop=95.0, reason="bad"
    )
    asyncio.run(flow._tick())
    assert client.placed == []
    assert store.state.position is None


def test_enter_blocked_by_kill_file(tmp_path: Path) -> None:
    kill = tmp_path / "trend.kill"
    kill.write_text("", encoding="utf-8")
    cfg = _cfg(kill_switch_file=str(kill))
    flow, client, _feed, strategy, store = _make_flow(tmp_path, cfg=cfg)
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    assert client.placed == []
    assert store.state.kill is True
    assert store.state.phase == PHASE_STOPPED
    assert flow._stop.is_set()


def test_enter_blocked_by_cooldown(tmp_path: Path) -> None:
    cfg = _cfg(cooldown_sec=60.0)
    flow, client, _feed, strategy, store = _make_flow(tmp_path, cfg=cfg)
    store.state.last_close_at = time.time()
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    assert client.placed == []
    assert store.state.position is None


def test_enter_blocked_by_daily(tmp_path: Path) -> None:
    cfg = _cfg(daily_loss_limit=10.0, max_trades_per_day=3)
    flow, client, _feed, strategy, store = _make_flow(tmp_path, cfg=cfg)
    asyncio.run(flow._roll_day())  # зафиксировать текущие сутки UTC
    store.state.day_pnl = -10.0
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    assert client.placed == []
    # порог по числу сделок
    store.state.day_pnl = 0.0
    store.state.day_trades = 3
    client.candles = _candles(6, offset=10)
    asyncio.run(flow._tick())
    assert client.placed == []


def test_enter_blocked_by_funding(tmp_path: Path) -> None:
    cfg = _cfg(funding_aware=True, funding_window_sec=60.0)
    flow, client, _feed, strategy, _store = _make_flow(tmp_path, cfg=cfg)
    client.funding_at = time.time() + 30.0
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    assert client.placed == []


def test_enter_blocked_by_slippage(tmp_path: Path) -> None:
    flow, client, feed, strategy, store = _make_flow(tmp_path)
    feed.last_price = 90.0  # REST даёт 100 — расхождение 10% > 0.5%
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    assert client.placed == []
    assert store.state.position is None


def test_enter_sl_setup_failure_closes_position(tmp_path: Path) -> None:
    flow, client, _feed, strategy, store = _make_flow(tmp_path)
    client.fail_sl = True
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    # позиция открылась, SL не встала → аварийное закрытие
    assert client.closed == 1
    st = store.state
    assert st.position is None
    assert st.phase == PHASE_IDLE
    assert st.day_trades == 1


def test_enter_unconfirmed_fill_requests_resync(tmp_path: Path) -> None:
    flow, client, feed, strategy, store = _make_flow(tmp_path)
    strategy.instruction = _enter_instruction()

    async def _no_position(symbol: str) -> Position | None:
        return None

    client.get_position = _no_position  # type: ignore[method-assign]
    asyncio.run(flow._tick())
    assert len(client.placed) == 1
    assert store.state.position is None
    assert feed.resync_needed is True


def test_enter_order_error_requests_resync(tmp_path: Path) -> None:
    flow, client, feed, strategy, store = _make_flow(tmp_path)
    strategy.instruction = _enter_instruction()

    async def _reject(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("timeout")

    client.place_order = _reject  # type: ignore[method-assign]
    asyncio.run(flow._tick())
    assert store.state.position is None
    assert feed.resync_needed is True


# ============================== order_flow: выход ==============================


def _open_position(flow: OrderFlow, store: StateStore) -> None:
    store.state.position = OpenPosition(
        entry_price=100.0,
        qty=0.1,
        side="long",
        stop_loss=95.0,
        take_profit=105.0,
        opened_at=time.time(),
    )
    store.state.phase = PHASE_IN_POSITION
    flow.client.position = Position(
        symbol="BTCUSDT", side="Buy", size=0.1, avg_price=100.0, unrealised_pnl=0.0
    )


def test_exit_flow_finalizes_counters(tmp_path: Path) -> None:
    flow, client, _feed, strategy, store = _make_flow(tmp_path)
    _open_position(flow, store)
    client.last_pnl = 7.5
    strategy.instruction = Instruction(action="exit", reason="take")
    client.candles = _candles(6, offset=10)
    asyncio.run(flow._tick())

    assert client.closed == 1
    st = store.state
    assert st.position is None
    assert st.phase == PHASE_IDLE
    assert st.day_pnl == pytest.approx(7.5)
    assert st.day_trades == 1
    assert st.session_pnl == pytest.approx(7.5)
    assert st.peak_session_pnl == pytest.approx(7.5)
    assert st.last_close_at > 0


def test_exit_without_position_ignored(tmp_path: Path) -> None:
    flow, client, _feed, strategy, _store = _make_flow(tmp_path)
    strategy.instruction = Instruction(action="exit", reason="x")
    asyncio.run(flow._tick())
    assert client.closed == 0


def test_position_gone_finalizes_as_server(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    _open_position(flow, store)
    client.position = None  # биржа закрыла по SL
    client.last_pnl = -3.0
    asyncio.run(flow._tick())
    st = store.state
    assert st.position is None
    assert st.session_pnl == pytest.approx(-3.0)
    assert st.day_trades == 1
    assert st.day_pnl == pytest.approx(-3.0)


def test_position_gone_reason_stop(tmp_path: Path) -> None:
    """Биржа закрыла по SL — в статистику пишется stop, а не server."""
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    _open_position(flow, store)
    client.position = None
    client.last_pnl = -3.0
    client.last_exit_price = 94.9
    asyncio.run(flow._tick())

    trades = flow._trades.get_trades("robot_trend")
    assert trades and trades[-1].exit_reason == "stop"


def test_position_gone_reason_take(tmp_path: Path) -> None:
    """Биржа закрыла по TP — в статистику пишется take."""
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    _open_position(flow, store)
    client.position = None
    client.last_pnl = 5.0
    client.last_exit_price = 105.1
    asyncio.run(flow._tick())

    trades = flow._trades.get_trades("robot_trend")
    assert trades and trades[-1].exit_reason == "take"


def test_position_gone_reason_server_without_exit_price(
    tmp_path: Path,
) -> None:
    """Цены выхода нет — остаётся server (не выдумываем причину)."""
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    _open_position(flow, store)
    client.position = None
    client.last_pnl = -3.0
    client.last_exit_price = 0.0
    asyncio.run(flow._tick())

    trades = flow._trades.get_trades("robot_trend")
    assert trades and trades[-1].exit_reason == "server"


def test_unknown_action_logged_not_crash(tmp_path: Path) -> None:
    flow, client, _feed, strategy, _store = _make_flow(tmp_path)
    strategy.instruction = Instruction(action="dance", reason="?")
    asyncio.run(flow._tick())
    assert client.placed == []
    assert client.closed == 0


# ============================== kill / день ==============================


def test_kill_by_drawdown_stops_cycle(tmp_path: Path) -> None:
    cfg = _cfg(deposit_usd=100.0, max_drawdown_pct=0.05)  # порог 5$
    flow, client, _feed, _strategy, store = _make_flow(tmp_path, cfg=cfg)
    store.state.session_pnl = -1.0
    store.state.peak_session_pnl = 10.0  # просадка 11 >= 5
    asyncio.run(flow._tick())
    assert store.state.kill is True
    assert store.state.phase == PHASE_STOPPED
    assert flow._stop.is_set()
    assert client.placed == []


def test_kill_by_session_loss(tmp_path: Path) -> None:
    cfg = _cfg(max_loss_usd=10.0)
    flow, _client, _feed, _strategy, store = _make_flow(tmp_path, cfg=cfg)
    store.state.session_pnl = -10.0
    asyncio.run(flow._tick())
    assert store.state.kill is True


def test_roll_day_resets_counters(tmp_path: Path) -> None:
    flow, _client, _feed, _strategy, store = _make_flow(tmp_path)
    store.state.day = "2020-01-01"
    store.state.day_pnl = 5.0
    store.state.day_trades = 7
    asyncio.run(flow._roll_day())
    assert store.state.day != "2020-01-01"
    assert store.state.day_pnl == 0.0
    assert store.state.day_trades == 0


# ============================== order_flow: свечи / wake ==============================


def test_tick_dedup_decides_once(tmp_path: Path) -> None:
    flow, _client, _feed, strategy, _store = _make_flow(tmp_path)
    asyncio.run(flow._tick())
    assert strategy.calls == 1
    asyncio.run(flow._tick())  # те же свечи — решения нет
    assert strategy.calls == 1


def test_tick_new_candle_decides_again(tmp_path: Path) -> None:
    flow, client, _feed, strategy, _store = _make_flow(tmp_path)
    asyncio.run(flow._tick())
    client.candles = _candles(6, offset=10)
    asyncio.run(flow._tick())
    assert strategy.calls == 2


def test_tick_passes_htf_to_strategy(tmp_path: Path) -> None:
    flow, _client, _feed, strategy, _store = _make_flow(tmp_path)
    asyncio.run(flow._tick())
    assert strategy.calls == 1
    # старший ТФ запрошен отдельно и передан в decide()
    assert strategy.htf


def test_tick_htf_failure_defers_decision(tmp_path: Path) -> None:
    flow, client, _feed, strategy, _store = _make_flow(tmp_path)
    orig = client.get_klines

    async def flaky(
        symbol: str,
        interval: str | None = None,
        limit: int | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> list[Candle]:
        if interval == flow.cfg.htf_timeframe:
            raise RuntimeError("api down")
        return await orig(symbol, interval=interval, limit=limit, start=start, end=end)

    client.get_klines = flaky  # type: ignore[method-assign]
    asyncio.run(flow._tick())
    assert strategy.calls == 0  # свечей 30м нет — решение отложено

    client.get_klines = orig  # type: ignore[method-assign]
    asyncio.run(flow._tick())
    assert strategy.calls == 1  # доступны — решили (дедуп 5м не сработал)


def test_order_link_prefix_and_len(tmp_path: Path) -> None:
    flow, _client, _feed, _strategy, _store = _make_flow(tmp_path)
    link = flow._order_link_id()
    assert link.startswith("tr-")
    assert len(link) <= 36
    assert flow._order_link_id() != link  # идемпотентность: каждый раз новый


def test_wait_wake_returns_on_candle_and_stop(tmp_path: Path) -> None:
    flow, _client, feed, _strategy, _store = _make_flow(tmp_path)

    async def _case_candle() -> bool:
        feed.candles.put_nowait({"confirm": True})
        return await flow._wait_wake()

    async def _case_stop() -> bool:
        flow.request_stop()
        return await flow._wait_wake()

    async def _case_timeout() -> bool:
        flow2, *_ = _make_flow(tmp_path / "b")
        start = time.monotonic()
        ok = await flow2._wait_wake()
        elapsed = time.monotonic() - start
        return ok and elapsed >= 0.3

    assert asyncio.run(_case_candle()) is True
    assert asyncio.run(_case_stop()) is False
    assert asyncio.run(_case_timeout()) is True


def test_wake_jitter_spread_and_stop(tmp_path: Path) -> None:
    flow, *_ = _make_flow(tmp_path / "a", cfg=_cfg(wake_jitter_ms=200))
    assert 0 <= flow._wake_jitter_ms <= 200
    assert _make_flow(tmp_path / "c")[0]._wake_jitter_ms == 0

    flow._wake_jitter_ms = 120
    start = time.monotonic()
    asyncio.run(flow._wake_jitter())
    assert time.monotonic() - start >= 0.11

    async def _stopped() -> float:
        flow2, *_ = _make_flow(tmp_path / "b")
        flow2._wake_jitter_ms = 500
        asyncio.get_running_loop().call_later(0.05, flow2.request_stop)
        began = time.monotonic()
        await flow2._wake_jitter()
        return time.monotonic() - began

    assert asyncio.run(_stopped()) < 0.45


def test_tick_applies_wake_jitter(tmp_path: Path) -> None:
    flow, _client, _feed, _strategy, _store = _make_flow(tmp_path)
    flow._wake_jitter_ms = 80
    start = time.monotonic()
    asyncio.run(flow._tick())
    assert time.monotonic() - start >= 0.07


def test_htf_cache_lives_until_next_bar(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, _store = _make_flow(tmp_path)
    htf_ms = 3_600_000
    now_ms = int(time.time() * 1000)
    last_closed = now_ms // htf_ms * htf_ms - htf_ms
    client.candles = [
        Candle(last_closed - htf_ms * i, 100.0, 101.0, 99.0, 100.0, 1.0)
        for i in reversed(range(3))
    ]
    client.candles.append(Candle(last_closed + htf_ms, 100.0, 101.0, 99.0, 100.0, 1.0))

    calls = 0
    orig = client.get_klines

    async def counted(*args: Any, **kwargs: Any) -> list[Candle]:
        nonlocal calls
        calls += 1
        return await orig(*args, **kwargs)

    client.get_klines = counted  # type: ignore[method-assign]

    first = asyncio.run(flow._fetch_htf())
    second = asyncio.run(flow._fetch_htf())
    assert calls == 1  # второй вызов — из кэша
    assert second == first
    assert len(second or []) == 3
    # Кэш живёт до следующего закрытого бара плюс случайный разброс 0..20 с:
    # так 10+ копий робота не бьют kline одновременно на границе часа.
    assert last_closed + htf_ms * 2 <= flow._htf_cache_until_ms
    assert flow._htf_cache_until_ms <= last_closed + htf_ms * 2 + 20_000
    assert flow._htf_cache_until_ms > now_ms

    flow._htf_cache_until_ms = 0  # как будто бар закрылся
    assert asyncio.run(flow._fetch_htf()) == first
    assert calls == 2


# ============================== recover ==============================


def test_recover_finalizes_position_closed_offline(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    store.state.position = OpenPosition(
        entry_price=100.0, qty=0.1, side="long", stop_loss=95.0
    )
    store.state.phase = PHASE_IN_POSITION
    client.position = None
    client.last_pnl = 5.0
    assert asyncio.run(flow.recover()) is True
    st = store.state
    assert st.position is None
    assert st.phase == PHASE_IDLE
    assert st.session_pnl == pytest.approx(5.0)


def test_recover_adopts_external_position(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    client.position = Position(
        symbol="BTCUSDT",
        side="Sell",
        size=0.42,
        avg_price=99.0,
        unrealised_pnl=0.0,
        stop_loss=105.0,
        take_profit=90.0,
    )
    assert asyncio.run(flow.recover()) is True
    st = store.state
    assert st.position is not None
    assert st.position.side == "short"
    assert st.position.qty == 0.42
    assert st.position.stop_loss == 105.0
    assert st.phase == PHASE_IN_POSITION


def test_recover_syncs_qty_and_ensures_sl(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    store.state.position = OpenPosition(
        entry_price=100.0, qty=0.1, side="long", stop_loss=95.0, take_profit=110.0
    )
    store.state.phase = PHASE_IN_POSITION
    client.position = Position(
        symbol="BTCUSDT", side="Buy", size=0.05, avg_price=101.0, unrealised_pnl=0.0
    )
    assert asyncio.run(flow.recover()) is True
    assert store.state.position is not None
    assert store.state.position.qty == 0.05
    assert store.state.position.entry_price == 101.0
    assert client.sl_calls == [(95.0, 110.0)]


def test_recover_takes_side_from_exchange(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    store.state.position = OpenPosition(
        entry_price=100.0, qty=0.1, side="long", stop_loss=105.0
    )
    store.state.phase = PHASE_IN_POSITION
    client.position = Position(
        symbol="BTCUSDT", side="Sell", size=0.1, avg_price=100.0, unrealised_pnl=0.0
    )
    assert asyncio.run(flow.recover()) is True
    assert store.state.position is not None
    assert store.state.position.side == "short"


def test_recover_cancels_stray_orders_when_flat(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, _store = _make_flow(tmp_path)
    assert asyncio.run(flow.recover()) is True
    assert client.cancelled_all == 1
    assert client.sl_calls == []


def test_recover_returns_false_when_exchange_down(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, _store = _make_flow(tmp_path)

    async def _boom(symbol: str) -> Position | None:
        raise RuntimeError("api down")

    client.get_position = _boom  # type: ignore[method-assign]
    assert asyncio.run(flow.recover()) is False


# ============================== shutdown ==============================


def test_shutdown_closes_position_and_cancels(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    client.position = Position(
        symbol="BTCUSDT",
        side="Buy",
        size=0.1,
        avg_price=100.0,
        unrealised_pnl=0.0,
    )
    store.state.position = OpenPosition(
        entry_price=100.0,
        qty=0.1,
        side="long",
        stop_loss=95.0,
        take_profit=105.0,
        opened_at=time.time(),
    )
    store.state.phase = PHASE_IN_POSITION
    asyncio.run(flow._on_shutdown())

    st = store.state
    assert client.closed == 1  # закрытие по рынку
    assert client.cancelled_all == 1  # остатки сняты после закрытия
    assert st.position is None
    assert st.phase == PHASE_IDLE


def test_shutdown_flat_cancels_orders(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)
    store.state.kill = True
    store.state.phase = PHASE_STOPPED
    asyncio.run(flow._on_shutdown())

    assert client.closed == 0
    assert client.cancelled_all == 1
    assert store.state.phase == PHASE_STOPPED  # kill → STOPPED


def test_shutdown_close_fails_keeps_position(tmp_path: Path) -> None:
    flow, client, _feed, _strategy, store = _make_flow(tmp_path)

    async def _boom(symbol: str, qty: float, side: str) -> dict[str, Any]:
        raise RuntimeError("api down")

    client.close_position = _boom  # type: ignore[method-assign]
    store.state.position = OpenPosition(
        entry_price=100.0,
        qty=0.1,
        side="long",
        stop_loss=95.0,
        take_profit=105.0,
        opened_at=time.time(),
    )
    store.state.phase = PHASE_IN_POSITION
    asyncio.run(flow._on_shutdown())

    st = store.state
    assert st.position is not None  # позиция остаётся — SL/TP работает
    assert client.cancelled_all == 0  # заявки не снимаем
    assert st.phase == PHASE_IN_POSITION


def test_partial_level_fallback_once(tmp_path: Path) -> None:
    flow, client, feed, strategy, store = _make_flow(tmp_path)
    flow._guard = PositionGuard(
        _guard_params(partial_mode="level", partial_fallback_pct=0.15)
    )
    strategy.instruction = Instruction(
        action="enter", side="long", stop=97.0, take=115.0, reason="test"
    )
    asyncio.run(flow._tick())
    assert store.state.position is not None

    feed.last_price = 112.0
    asyncio.run(flow._update_risk())
    assert [o for o in client.placed if o["reduce_only"]] == []

    feed.last_price = 116.0
    asyncio.run(flow._update_risk())
    partials = [o for o in client.placed if o["reduce_only"]]
    assert len(partials) == 1
    assert partials[0]["qty"] == pytest.approx(0.05)
    pos = store.state.position
    assert pos is not None and pos.partial_done
    assert pos.qty == pytest.approx(0.05)

    feed.last_price = 120.0
    asyncio.run(flow._update_risk())
    assert len([o for o in client.placed if o["reduce_only"]]) == 1


def test_signal_partial_needs_profit_and_allowed_module(tmp_path: Path) -> None:
    flow, _client, feed, _strategy, _store = _make_flow(tmp_path)
    pos = OpenPosition(entry_price=100.0, qty=0.1, side="long")
    verdict = GuardVerdict(GuardAction.EXIT_PARTIAL, "cvd", "bearish_divergence")
    flow._guard = PositionGuard(_guard_params(partial_mode="signal"))

    feed.last_price = 103.0
    assert flow._signal_partial_ok(verdict, pos) is False
    feed.last_price = 106.0
    assert flow._signal_partial_ok(verdict, pos) is True

    pos.partial_done = True
    assert flow._signal_partial_ok(verdict, pos) is False

    pos.partial_done = False
    flow._guard = PositionGuard(
        _guard_params(partial_mode="signal", partial_signal="oi")
    )
    assert flow._signal_partial_ok(verdict, pos) is False

    flow._guard = PositionGuard(_guard_params(partial_mode="level"))
    assert flow._signal_partial_ok(verdict, pos) is False


def test_guard_signal_cuts_half_once(tmp_path: Path) -> None:
    flow, client, feed, strategy, store = _make_flow(tmp_path)
    strategy.instruction = Instruction(
        action="enter", side="long", stop=97.0, take=115.0, reason="test"
    )
    asyncio.run(flow._tick())

    flow._guard = PositionGuard(
        _guard_params(
            partial_mode="signal",
            partial_min_profit=0.0,
            dry_run=False,
        )
    )
    flow._guard_feed = cast(Any, StubGuardFeed(_diverging_cvd()))
    feed.last_price = 100.3
    asyncio.run(flow._guard_step(_guard_candles()))

    partials = [o for o in client.placed if o["reduce_only"]]
    assert len(partials) == 1
    assert partials[0]["qty"] == pytest.approx(0.05)
    pos = store.state.position
    assert pos is not None and pos.partial_done

    asyncio.run(flow._guard_step(_guard_candles()))
    assert len([o for o in client.placed if o["reduce_only"]]) == 1


# ============================== main ==============================


def test_core_config_mapping() -> None:
    trend = _cfg(
        recv_window=5000,
        time_sync=False,
        timeframe="15",
        requests_per_second=42.0,
    )
    cfg = _core_config(trend)
    assert cfg.symbol == "BTCUSDT"
    assert cfg.timeframe == "15"
    assert cfg.recv_window == 5000
    assert cfg.time_sync is False
    assert cfg.requests_per_second == 42.0
    assert cfg.simulation_mode is False
    assert cfg.ws_enabled is False


def test_qty_floors_to_step(tmp_path: Path) -> None:
    cfg = _cfg(position_pct=10.0)  # 0.1 BTC при цене 100
    flow, client, _feed, strategy, _store = _make_flow(tmp_path, cfg=cfg)
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    qty = client.placed[0]["qty"]
    assert qty == math.floor(qty / 0.001) * 0.001


def test_entry_below_min_notional_skipped(tmp_path: Path) -> None:
    cfg = _cfg(deposit_usd=1.0, position_pct=10.0)  # notional 0.1$ < 5$
    flow, client, _feed, strategy, _store = _make_flow(tmp_path, cfg=cfg)
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    assert client.placed == []


# ============================== order_flow: guard ==============================


class StubGuardFeed:
    def __init__(self, cvd: list[float]) -> None:
        self._cvd = cvd
        self.polls = 0

    async def poll(self, candles: list[Candle]) -> None:
        self.polls += 1

    def cvd_series(self, candles: list[Candle]) -> list[float]:
        return self._cvd

    def oi_points(self) -> list[Any]:
        return []

    def funding(self) -> float:
        return 0.0


def _guard_candles() -> list[Candle]:
    out = [
        Candle(
            open_time=i * 300_000,
            open=100.0,
            high=100.2,
            low=99.5,
            close=100.0,
            volume=5000.0,
        )
        for i in range(29)
    ]
    out.append(
        Candle(
            open_time=29 * 300_000,
            open=100.0,
            high=100.4,
            low=99.9,
            close=100.3,
            volume=5000.0,
        )
    )
    return out


def _diverging_cvd() -> list[float]:
    return [50.0] + [float(i) for i in range(1, 29)] + [29.0]


def _guard_params(**overrides: Any) -> GuardParams:
    base: dict[str, Any] = {
        "min_volume_usd": 0.0,
        "cvd_window": 30,
        "absorption_enabled": False,
        "oi_enabled": False,
    }
    base.update(overrides)
    return GuardParams(**base)


def test_guard_dry_run_logs_without_orders(tmp_path: Path) -> None:
    cfg = _cfg(log_file=str(tmp_path / "trend.log"))
    flow, client, _feed, strategy, store = _make_flow(tmp_path, cfg=cfg)
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())
    assert len(client.placed) == 1

    flow._guard = PositionGuard(_guard_params(dry_run=True))
    flow._guard_feed = cast(Any, StubGuardFeed(_diverging_cvd()))
    asyncio.run(flow._guard_step(_guard_candles()))

    assert len(client.placed) == 1
    assert store.state.position is not None
    assert store.state.position.qty == pytest.approx(0.1)
    payload = json.loads(
        (tmp_path / "guard_log.jsonl").read_text(encoding="utf-8").strip()
    )
    assert payload["action"] == "EXIT_PARTIAL"
    assert payload["module"] == "cvd"
    assert payload["dry_run"] is True


def test_guard_live_closes_half_reduce_only(tmp_path: Path) -> None:
    cfg = _cfg(log_file=str(tmp_path / "trend.log"))
    flow, client, _feed, strategy, store = _make_flow(tmp_path, cfg=cfg)
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())

    flow._guard = PositionGuard(_guard_params(dry_run=False, partial_min_profit=0.0))
    flow._guard_feed = cast(Any, StubGuardFeed(_diverging_cvd()))
    client.position = Position(
        symbol=cfg.symbol, side="Buy", size=0.05, avg_price=100.0, unrealised_pnl=0.0
    )
    asyncio.run(flow._guard_step(_guard_candles()))

    last = client.placed[-1]
    assert last["side"] == "Sell"
    assert last["qty"] == pytest.approx(0.05)
    assert last["reduce_only"] is True
    assert store.state.position is not None
    assert store.state.position.qty == pytest.approx(0.05)


def test_position_check_by_ws_event_and_timer(tmp_path: Path) -> None:
    """Позиция закрыта: REST по таймеру, WS-событие снимает позицию сразу."""
    cfg = _cfg(pos_check_sec=60.0)
    flow, client, feed, _strategy, store = _make_flow(tmp_path, cfg=cfg)
    _open_position(flow, store)

    asyncio.run(flow._tick())
    assert store.state.position is not None

    client.position = None
    flow._last_pos_check = time.monotonic()
    asyncio.run(flow._tick())
    assert store.state.position is not None

    feed.position_events.put_nowait(
        {"topic": "position", "data": [{"symbol": cfg.symbol, "size": "0"}]}
    )
    asyncio.run(flow._tick())
    assert store.state.position is None


def test_guard_poll_skipped_when_disabled(tmp_path: Path) -> None:
    flow, client, _feed, strategy, _store = _make_flow(tmp_path)
    strategy.instruction = _enter_instruction()
    asyncio.run(flow._tick())

    flow._guard = PositionGuard(_guard_params(enabled=False))
    feed = StubGuardFeed(_diverging_cvd())
    flow._guard_feed = cast(Any, feed)
    asyncio.run(flow._guard_step(_guard_candles()))

    assert len(client.placed) == 1
    assert feed.polls == 0
