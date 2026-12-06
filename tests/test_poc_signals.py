"""Тесты приёмника POC-сигналов: идемпотентность, подтверждение, AUTO_TRADE."""

from __future__ import annotations

from pathlib import Path

import pytest

from dashboard import poc_signals as module


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> module.PocSignalStore:
    monkeypatch.setattr(module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(module, "POC_SIGNALS_FILE", tmp_path / "poc_signals.json")
    monkeypatch.setattr(module, "AUTO_TRADE_FILE", tmp_path / "auto_trade.json")
    monkeypatch.setattr(module, "_managed_symbols", lambda: frozenset())
    return module.PocSignalStore()


def payload(signal_id: str = "SOLUSDT:50:long:1") -> dict[str, object]:
    return {
        "signal_id": signal_id,
        "symbol": "SOLUSDT",
        "direction": "long",
        "entry_price": 50.0,
        "price": 50.1,
        "distance_pct": 0.002,
        "zone_pct": 0.1,
        "ts": "2026-11-22T00:00:00+00:00",
    }


def test_duplicate_signal_id_is_not_stored_twice(
    store: module.PocSignalStore,
) -> None:
    first, created = store.add(payload())
    again, created_again = store.add(payload())

    assert created is True
    assert created_again is False
    assert again.signal_id == first.signal_id
    assert store.snapshot()["pending"] == 1


def test_confirm_moves_signal_to_active(store: module.PocSignalStore) -> None:
    record, _ = store.add(payload())

    confirmed = store.confirm(record.signal_id)

    assert confirmed is not None
    assert confirmed.state == module.STATE_ACTIVE
    assert confirmed.confirmed_at is not None
    assert store.snapshot()["active"] == 1


def test_auto_trade_makes_new_signal_active(
    store: module.PocSignalStore,
) -> None:
    module.AutoTradeFlag(auto_trade=True).save()

    record, _ = store.add(payload("SOLUSDT:50:long:2"))

    assert record.state == module.STATE_ACTIVE
    assert store.snapshot()["auto_trade"] is True


def test_signal_for_managed_symbol_is_active_without_confirm(
    store: module.PocSignalStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Монета из списка робота уровней торгуется без ручного подтверждения."""
    monkeypatch.setattr(module, "_managed_symbols", lambda: frozenset({"SOLUSDT"}))

    record, _ = store.add(payload("SOLUSDT:50:long:8"))

    assert record.state == module.STATE_ACTIVE
    assert store.snapshot()["pending"] == 0


def test_pending_signal_activates_after_symbol_added_to_robot(
    store: module.PocSignalStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending становится active, как только монета попала в робота."""
    record, _ = store.add(payload("SOLUSDT:50:long:9"))
    assert record.state == module.STATE_PENDING
    monkeypatch.setattr(module, "_managed_symbols", lambda: frozenset({"SOLUSDT"}))

    snapshot = store.snapshot()

    assert snapshot["pending"] == 0
    assert snapshot["signals"][0]["state"] == module.STATE_ACTIVE


def test_clear_removes_all_signals(store: module.PocSignalStore) -> None:
    """Очистка убирает все сигналы и не возвращает их после перезагрузки."""
    store.add(payload("SOLUSDT:50:long:3"))
    store.add(payload("SOLUSDT:60:long:1"))

    cleared = store.clear()

    assert cleared == 2
    assert store.snapshot()["signals"] == []
    assert module.PocSignalStore().snapshot()["signals"] == []


def test_signal_state_survives_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "DATA_DIR", tmp_path)
    monkeypatch.setattr(module, "POC_SIGNALS_FILE", tmp_path / "poc_signals.json")
    monkeypatch.setattr(module, "AUTO_TRADE_FILE", tmp_path / "auto_trade.json")
    first = module.PocSignalStore()
    first.add(payload())

    reopened = module.PocSignalStore()
    again, created = reopened.add(payload())

    assert created is False
    assert again.signal_id == payload()["signal_id"]


def test_active_signal_becomes_stale_after_threshold(
    store: module.PocSignalStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Старый active помечается stale, но состояние остаётся active."""
    monkeypatch.setenv("POC_ACTIVE_STALE_MIN", "60")
    module.AutoTradeFlag(auto_trade=True).save()
    record, _ = store.add(payload("SOLUSDT:50:long:4"))
    record.received_at = "2020-01-01T00:00:00+00:00"

    snapshot = store.snapshot()

    assert snapshot["signals"][0]["state"] == module.STATE_ACTIVE
    assert snapshot["signals"][0]["stale"] is True
    assert snapshot["active"] == 1
    assert snapshot["active_stale"] == 1
    assert snapshot["active_stale_min"] == 60


def test_fresh_active_signal_is_not_stale(
    store: module.PocSignalStore,
) -> None:
    module.AutoTradeFlag(auto_trade=True).save()
    store.add(payload("SOLUSDT:50:long:5"))

    snapshot = store.snapshot()

    assert snapshot["signals"][0]["stale"] is False
    assert snapshot["active_stale"] == 0


def test_latest_by_symbol_returns_newest_signal(
    store: module.PocSignalStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В карту по монете попадает самый свежий сигнал, stale считается по нему."""
    monkeypatch.setenv("POC_ACTIVE_STALE_MIN", "60")
    module.AutoTradeFlag(auto_trade=True).save()
    old, _ = store.add(payload("SOLUSDT:50:long:6"))
    old.received_at = "2020-01-01T00:00:00+00:00"
    store.add(payload("SOLUSDT:51:long:7"))

    latest = store.latest_by_symbol()["SOLUSDT"]

    assert latest["state"] == module.STATE_ACTIVE
    assert latest["stale"] is False
    assert latest["direction"] == "long"
