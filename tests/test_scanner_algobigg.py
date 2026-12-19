"""Тесты AlgoBiggScanner (ActivityScanner): WHALE, BOT, спуфинг, спот, dry-run."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from scanner_algobigg.config import ActivityConfig
from scanner_algobigg.scanner import (
    BASIS_TYPE,
    BOT_TYPE,
    WHALE_TYPE,
    ActivityScanner,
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


def _cfg(tmp_path: Path, **overrides: Any) -> ActivityConfig:
    data: dict[str, Any] = {
        "symbol_list": ["SOLUSDT"],
        "whale_volume_mult": 3.0,
        "whale_oi_change_pct": 0.005,
        "whale_spot_volume_mult": 1.5,
        "whale_wick_ratio": 0.5,
        "whale_premium_pct": 0.0005,
        "bot_tape_speed": 500.0,
        "bot_qtr_min": 10.0,
        "bot_cluster_size": 5,
        "bot_cluster_window_sec": 5.0,
        "bot_large_order_pct": 0.05,
        "bot_cancel_window_sec": 2.0,
        "bot_proximity_pct": 0.002,
        "bot_churn_min": 50,
        "bot_churn_window_sec": 10.0,
        "basis_threshold": 0.001,
        "update_interval_sec": 5.0,
        "dry_run": True,
        "log_file": str(tmp_path / "activity.jsonl"),
        "state_file": str(tmp_path / "state.json"),
        "log_filter_skips": False,
        "coinbase_enabled": False,
        "time_sync": False,
    }
    data.update(overrides)
    return ActivityConfig(**data)


class FakeRest:
    """Мини-заглушка BybitRest: свечи, OI, тикеры, спот-инструменты."""

    def __init__(
        self,
        *,
        linear: list[dict[str, Any]] | None = None,
        spot: list[dict[str, Any]] | None = None,
        oi: float = 1000.0,
        perp_price: float = 100.0,
        spot_price: float = 100.0,
        has_spot: bool = True,
    ) -> None:
        self.linear = linear or []
        self.spot = spot or []
        self.oi = oi
        self.perp_price = perp_price
        self.spot_price = spot_price
        self.has_spot = has_spot
        self.instrument_calls = 0
        self.kline_calls = 0

    def instruments_info(self, category: str, symbol: str) -> dict[str, Any]:
        self.instrument_calls += 1
        if self.has_spot and category == "spot":
            return {"list": [{"symbol": symbol}]}
        return {"list": []}

    def klines(
        self,
        category: str,
        symbol: str,
        interval: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        self.kline_calls += 1
        return list(self.spot if category == "spot" else self.linear)

    def open_interest(self, symbol: str) -> float:
        return self.oi

    def ticker_price(self, symbol: str, category: str) -> float:
        return self.spot_price if category == "spot" else self.perp_price

    def sync_time(self) -> float:
        return 0.0


def _klines(
    *,
    count: int = 25,
    base_volume: float = 10.0,
    last_volume: float = 100.0,
    start: float = 100.0,
    step: float = 0.1,
    last_high: float | None = None,
    last_low: float | None = None,
    last_close: float | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    price = start
    for i in range(count):
        is_last = i == count - 1
        close = price + step
        open_ = price
        high = max(open_, close) * 1.001
        low = min(open_, close) * 0.999
        if is_last:
            if last_high is not None:
                high = last_high
            if last_low is not None:
                low = last_low
            if last_close is not None:
                close = last_close
        volume = last_volume if is_last else base_volume
        rows.append(
            {
                "ts": 1_700_000_000_000 + i * 60_000,
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
                "turnover": volume * close,
            }
        )
        price = close
    return rows


def _lines(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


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


def _trades(
    clock: _Clock,
    scanner: ActivityScanner,
    *,
    count: int,
    qty: float = 1.0,
    symbol: str = "SOLUSDT",
    spread_sec: float = 0.0,
) -> None:
    """Отправить ``count`` сделок (опционально растянутых по времени)."""
    for i in range(count):
        ts = clock.value - (spread_sec * i / max(count - 1, 1))
        scanner.on_trade(
            {
                "topic": f"publicTrade.{symbol}",
                "data": [
                    {
                        "s": symbol,
                        "T": int(ts * 1000),
                        "v": str(qty),
                    }
                ],
            }
        )


# ============================== WHALE ==============================


def test_whale_signal_with_volume_spike_oi_sync_and_spot(tmp_path: Path) -> None:
    """Всплеск объёма + рост OI + рост цены + спот-объём → WHALE_ACTIVITY."""
    clock = _Clock()
    klines = _klines(step=0.1)
    rest = FakeRest(
        linear=klines,
        spot=_klines(step=0.1),
        oi=1100.0,
        perp_price=102.5,
        spot_price=102.5,
    )
    scanner = ActivityScanner(
        _cfg(tmp_path, log_filter_skips=True),
        rest=rest,
        clock=clock,
    )
    # Давний замер OI ~3 минуты назад: 1000 → 1100 (+10%)
    scanner.record_oi("SOLUSDT", 1000.0, ts=clock.value - 200.0)

    signal = scanner.calc_whale_signals("SOLUSDT")

    assert signal is not None
    payload = signal.to_dict()
    assert payload["type"] == WHALE_TYPE
    assert payload["symbol"] == "SOLUSDT"
    assert payload["spot_available"] is True
    assert payload["volume_ratio"] == pytest.approx(10.0, rel=1e-3)
    assert payload["oi_change_pct"] == pytest.approx(10.0, rel=1e-3)
    assert payload["price_change_pct"] > 0
    assert payload["spot_volume_ratio"] == pytest.approx(10.0, rel=1e-3)
    assert payload["absorption"] is None
    assert payload["direction_hint"] == "long"
    assert 0.5 <= payload["confidence"] <= 0.99
    # Проверка спота закэширована
    assert scanner.check_spot_availability("SOLUSDT") is True
    assert rest.instrument_calls == 1


def test_whale_without_spot_marks_spot_available_false(tmp_path: Path) -> None:
    """Нет спот-рынка: whale работает без подтверждения спот-объёмом."""
    clock = _Clock()
    rest = FakeRest(
        linear=_klines(step=0.1),
        has_spot=False,
        oi=1100.0,
    )
    scanner = ActivityScanner(_cfg(tmp_path), rest=rest, clock=clock)
    scanner.record_oi("SOLUSDT", 1000.0, ts=clock.value - 200.0)

    signal = scanner.calc_whale_signals("SOLUSDT")

    assert signal is not None
    payload = signal.to_dict()
    assert payload["spot_available"] is False
    assert payload["spot_volume_ratio"] is None
    assert payload["direction_hint"] == "long"
    assert scanner.calc_basis_signal("SOLUSDT") is None
    # SPOT_CHECK пишется только в _prepare_symbols/run_once, не в calc_*
    assert not (tmp_path / "activity.jsonl").exists()


def test_whale_absorption_without_oi_sync_and_volume_filter(tmp_path: Path) -> None:
    """Поглощение (длинная тень) даёт сигнал; без всплеска объёма — FILTER_SKIP."""
    clock = _Clock()
    absorbing = _klines(
        step=0.0,
        start=100.0,
        last_high=100.0,
        last_low=92.0,
        last_close=98.4,
    )
    rest = FakeRest(linear=absorbing, has_spot=False, oi=1000.0)
    cfg = _cfg(tmp_path, log_filter_skips=True)
    scanner = ActivityScanner(cfg, rest=rest, clock=clock)
    scanner.record_oi("SOLUSDT", 1000.0, ts=clock.value - 200.0)

    signal = scanner.calc_whale_signals("SOLUSDT")
    assert signal is not None
    assert signal.absorption == "long_lower_wick"
    assert signal.direction_hint == "long"

    # Последняя свеча без всплеска объёма: volume_ratio < WHALE_VOLUME_MULT
    flat = _klines(step=0.0, last_volume=10.0)
    scanner2 = ActivityScanner(
        _cfg(tmp_path / "flat", log_filter_skips=True),
        rest=FakeRest(linear=flat, has_spot=False),
        clock=clock,
    )
    assert scanner2.calc_whale_signals("SOLUSDT") is None
    skips = [
        row
        for row in _lines(tmp_path / "flat" / "activity.jsonl")
        if row["event"] == "FILTER_SKIP"
    ]
    assert skips and skips[0]["type"] == "whale"


# ============================== BASIS ==============================


def test_basis_divergence_signal_with_spot(tmp_path: Path) -> None:
    """Расхождение perp/spot сверх BASIS_THRESHOLD → BASIS_DIVERGENCE."""
    clock = _Clock()
    rest = FakeRest(
        linear=_klines(last_volume=10.0, step=0.0),
        spot=_klines(last_volume=10.0, step=0.0),
        perp_price=101.0,
        spot_price=100.0,
    )
    scanner = ActivityScanner(_cfg(tmp_path), rest=rest, clock=clock)

    signal = scanner.calc_basis_signal("SOLUSDT")

    assert signal is not None
    payload = signal.to_dict()
    assert payload["type"] == BASIS_TYPE
    assert payload["spot_available"] is True
    assert payload["basis_pct"] == pytest.approx(1.0, abs=1e-3)
    assert payload["direction_hint"] == "short"

    # В пределах порога сигнала нет
    rest.perp_price = 100.05
    scanner2 = ActivityScanner(_cfg(tmp_path / "near"), rest=rest, clock=clock)
    assert scanner2.calc_basis_signal("SOLUSDT") is None


# ============================== BOT ==============================


def test_bot_tape_speed_and_clusters_signal(tmp_path: Path) -> None:
    """Скорость ленты >= BOT_TAPE_SPEED + кластер одинаковых сделок."""
    clock = _Clock()
    cfg = _cfg(
        tmp_path,
        bot_tape_speed=100.0,
        bot_qtr_min=10.0,
        bot_cluster_size=5,
        log_filter_skips=False,
    )
    scanner = ActivityScanner(cfg, rest=FakeRest(has_spot=False), clock=clock)
    _trades(clock, scanner, count=120, qty=1.0, spread_sec=0.9)

    signal = scanner.calc_bot_signals("SOLUSDT")

    assert signal is not None
    payload = signal.to_dict()
    assert payload["type"] == BOT_TYPE
    assert payload["symbol"] == "SOLUSDT"
    assert payload["tape_speed"] >= 100
    assert payload["identical_clusters"] >= 5
    assert payload["direction_hint"] is None
    assert payload["spoofing_detected"] is False
    assert payload["confidence"] > 0.5


def test_bot_identical_clusters_alone(tmp_path: Path) -> None:
    """5 одинаковых сделок в окне — сигнал даже без скорости ленты."""
    clock = _Clock()
    scanner = ActivityScanner(
        _cfg(tmp_path, bot_cluster_size=5, bot_cluster_window_sec=5.0),
        rest=FakeRest(has_spot=False),
        clock=clock,
    )
    _trades(clock, scanner, count=4, qty=2.5, spread_sec=1.0)
    assert scanner.calc_bot_signals("SOLUSDT") is None

    _trades(clock, scanner, count=1, qty=2.5)
    signal = scanner.calc_bot_signals("SOLUSDT")

    assert signal is not None
    assert signal.identical_clusters == 5
    assert signal.tape_speed < 500
    assert signal.spoofing_detected is False


def test_bot_spoofing_detected_and_not_when_executed_or_late(tmp_path: Path) -> None:
    """Крупный bid у цены исчез за ≤2с — спуфинг; исполнение/поздняя отмена — нет."""
    clock = _Clock()
    scanner = ActivityScanner(
        _cfg(tmp_path, log_filter_skips=False),
        rest=FakeRest(has_spot=False),
        clock=clock,
    )
    # Крупный bid 99.9 (9990$) и мелкий ask 100.1 — mid=100, близость 0.1%
    scanner.on_orderbook_update(_snapshot([(99.9, 100.0)], [(100.1, 1.0)]))
    clock.adv(0.5)
    scanner.on_orderbook_update(_delta([(99.9, 0.0)], []))

    signal = scanner.calc_bot_signals("SOLUSDT")
    assert signal is not None
    payload = signal.to_dict()
    assert payload["spoofing_detected"] is True
    assert payload["spoofing_side"] == "bid"
    assert payload["spoofing_price"] == pytest.approx(99.9)
    assert payload["direction_hint"] is None

    # Поздняя отмена: > CANCEL_WINDOW_SEC после подхода к цене — не спуфинг
    late = _Clock()
    scanner_late = ActivityScanner(
        _cfg(tmp_path / "late"),
        rest=FakeRest(has_spot=False),
        clock=late,
    )
    scanner_late.on_orderbook_update(_snapshot([(99.9, 100.0)], [(100.1, 1.0)]))
    late.adv(3.0)
    scanner_late.on_orderbook_update(_delta([(99.9, 0.0)], []))
    assert scanner_late.calc_bot_signals("SOLUSDT") is None

    # Исполнение: цена ушла ниже крупного bid — это не спуф, а сделка
    executed = _Clock()
    scanner_exec = ActivityScanner(
        _cfg(tmp_path / "exec"),
        rest=FakeRest(has_spot=False),
        clock=executed,
    )
    scanner_exec.on_orderbook_update(_snapshot([(99.9, 100.0)], [(100.1, 1.0)]))
    executed.adv(0.5)
    scanner_exec.on_orderbook_update(_delta([(99.9, 0.0), (99.0, 1.0)], []))
    assert scanner_exec.calc_bot_signals("SOLUSDT") is None


def test_bot_churn_without_trades(tmp_path: Path) -> None:
    """>= BOT_CHURN_MIN обновлений стакана без сделок — BOT_ACTIVITY (churn)."""
    clock = _Clock()
    scanner = ActivityScanner(
        _cfg(tmp_path, bot_churn_min=50, bot_churn_window_sec=10.0),
        rest=FakeRest(has_spot=False),
        clock=clock,
    )
    # Крупные уровни далеко, чтобы не ловить спуфинг; 50 delta-обновлений
    scanner.on_orderbook_update(_snapshot([(99.5, 1.0)], [(100.5, 1.0)]))
    for _ in range(50):
        clock.adv(0.01)
        scanner.on_orderbook_update(_delta([(99.4, 1.0)], [(100.6, 1.0)]))

    signal = scanner.calc_bot_signals("SOLUSDT")

    assert signal is not None
    payload = signal.to_dict()
    assert payload["churn_events"] == 50
    assert payload["tape_speed"] == 0
    assert payload["spoofing_detected"] is False


# ============================== DRY_RUN и конфиг ==============================


def test_dry_run_logs_only_and_real_run_calls_sender(tmp_path: Path) -> None:
    """DRY_RUN=true — сигнал только в JSONL; DRY_RUN=false — вызывается sender."""
    for idx, dry_run in enumerate((True, False)):
        clock = _Clock()
        sent: list[tuple[str, dict[str, Any]]] = []
        log = tmp_path / f"run{idx}" / "activity.jsonl"
        cfg = _cfg(
            tmp_path / f"run{idx}",
            dry_run=dry_run,
            symbol_list=["SOLUSDT"],
            log_file=str(log),
            state_file=str(tmp_path / f"run{idx}" / "state.json"),
        )
        scanner = ActivityScanner(
            cfg,
            rest=FakeRest(has_spot=False),
            clock=clock,
            sender=lambda event, payload, sent=sent: sent.append((event, payload)),
        )
        _trades(clock, scanner, count=5, qty=3.0)

        emitted = scanner.run_once()

        assert len(emitted) == 1
        assert emitted[0]["type"] == BOT_TYPE
        records = _lines(log)
        assert any(row["event"] == "BOT_SIGNAL" for row in records)
        assert any(row["event"] == "SPOT_CHECK" for row in records)
        if dry_run:
            assert sent == []
        else:
            assert len(sent) == 1
            assert sent[0][0] == "BOT_SIGNAL"
            assert sent[0][1]["symbol"] == "SOLUSDT"


def test_config_defaults_and_validation(tmp_path: Path) -> None:
    """Дефолты конфига, нормализация символов и валидация опасных значений."""
    cfg = ActivityConfig(log_file=str(tmp_path / "x.jsonl"))
    assert cfg.symbol_list == []
    assert cfg.whale_enabled is True
    assert cfg.bot_enabled is True
    assert cfg.update_interval_sec == 5.0
    assert cfg.dry_run is True
    assert cfg.log_file == str(tmp_path / "x.jsonl")
    assert cfg.state_file == "data/activity_state.json"

    assert _cfg(tmp_path, symbol_list=[" solusdt ", "SOLUSDT"]).symbol_list == [
        "SOLUSDT"
    ]
    with pytest.raises(ValidationError):
        ActivityConfig(symbol_list=[], orderbook_depth=10)
    with pytest.raises(ValidationError):
        ActivityConfig(symbol_list=[], whale_volume_mult=0)
    with pytest.raises(ValidationError):
        ActivityConfig(symbol_list=[], bot_large_order_pct=0)
    with pytest.raises(ValidationError):
        ActivityConfig(symbol_list=[], basis_threshold=1.5)
    with pytest.raises(ValidationError):
        ActivityConfig(symbol_list=[], category="options")
