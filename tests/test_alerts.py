"""Тесты алертов POC/уровней: правила, пороги, дедупликация, API."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dashboard.alerts import (
    AlertManager,
    AlertStore,
    _in_quiet_hours,
    _nearest_round_level,
    _poc_level,
    format_event_message,
)


def _store(tmp_path: Path) -> AlertStore:
    return AlertStore(tmp_path / "alerts.json", tmp_path / "alerts_state.json")


class _FakeFetcher:
    def __init__(self, prices: dict[str, float] | None = None) -> None:
        self.prices = prices or {"BTCUSDT": 100.0}
        self.klines: list[dict[str, Any]] = []

    async def get_tickers(self) -> list[dict[str, Any]]:
        return [
            {"symbol": symbol, "lastPrice": str(price)}
            for symbol, price in self.prices.items()
        ]

    async def get_klines(
        self, symbol: str, interval: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        del symbol, interval, limit
        return list(self.klines)


class _FakeNotifier:
    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.messages: list[str] = []

    async def notify(self, text: str) -> None:
        self.messages.append(text)


def _manager(
    tmp_path: Path,
    *,
    fetcher: _FakeFetcher | None = None,
    notifier: _FakeNotifier | None = None,
) -> tuple[AlertManager, _FakeFetcher, _FakeNotifier]:
    fake_fetcher = fetcher or _FakeFetcher()
    fake_notifier = notifier or _FakeNotifier()
    manager = AlertManager(
        _store(tmp_path),
        events_log=tmp_path / "alerts.jsonl",
        fetcher_factory=lambda: fake_fetcher,
        notifier_factory=lambda: fake_notifier,
    )
    return manager, fake_fetcher, fake_notifier


def test_store_add_update_delete_persist(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rule = store.add_rule(
        {
            "symbol": "btc",
            "level_type": "manual",
            "price": "65000",
            "direction": "above",
            "threshold_mode": "pct",
            "threshold_value": "1.5",
            "cooldown_min": "30",
            "once_per_day": True,
            "note": "  жду  ",
        }
    )
    assert rule.symbol == "BTCUSDT"
    assert rule.price == 65000.0
    assert rule.threshold_value == 1.5
    assert rule.once_per_day is True
    assert rule.note == "жду"

    updated = store.update_rule(rule.id, {"enabled": False, "note": "пауза"})
    assert updated is not None
    assert updated.enabled is False
    assert updated.note == "пауза"

    reloaded = _store(tmp_path)
    assert len(reloaded.rules) == 1
    assert reloaded.rules[0].enabled is False
    assert reloaded.rules[0].note == "пауза"

    assert store.remove_rule(rule.id) is True
    assert store.remove_rule(rule.id) is False
    assert _store(tmp_path).rules == []


def test_store_validation_and_settings(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        store.add_rule({"symbol": "!!!", "level_type": "poc"})
    with pytest.raises(ValueError):
        store.add_rule({"symbol": "BTCUSDT", "level_type": "manual"})
    with pytest.raises(ValueError):
        store.add_rule(
            {
                "symbol": "BTCUSDT",
                "level_type": "manual",
                "price": -1,
            }
        )
    with pytest.raises(ValueError):
        store.add_rule(
            {
                "symbol": "BTCUSDT",
                "level_type": "poc",
                "direction": "sideways",
            }
        )
    with pytest.raises(ValueError):
        store.update_settings({"poll_sec": 1})
    with pytest.raises(ValueError):
        store.update_settings({"quiet_from": "25:00"})

    settings = store.update_settings(
        {
            "enabled": False,
            "poll_sec": 45,
            "default_threshold_pct": 2.5,
            "default_cooldown_min": 15,
            "quiet_hours_enabled": True,
            "quiet_from": "23:30",
            "quiet_to": "06:45",
            "send_telegram": False,
        }
    )
    assert settings.enabled is False
    assert settings.poll_sec == 45
    assert settings.quiet_from == "23:30"
    reloaded = _store(tmp_path).settings
    assert reloaded.default_threshold_pct == 2.5
    assert reloaded.default_cooldown_min == 15
    assert reloaded.quiet_hours_enabled is True
    assert reloaded.send_telegram is False


def test_store_handles_broken_files(tmp_path: Path) -> None:
    (tmp_path / "alerts.json").write_text("{bad", encoding="utf-8")
    (tmp_path / "alerts_state.json").write_text("[]", encoding="utf-8")
    store = _store(tmp_path)
    assert store.rules == []
    assert store.events == []
    assert store.state == {}


def test_helpers_round_and_message_and_quiet() -> None:
    assert _nearest_round_level(1234.0) == 1200.0
    assert _nearest_round_level(0.523) == 0.52
    event = {
        "symbol": "BTCUSDT",
        "level_type": "poc",
        "level": 100.0,
        "price": 99.5,
        "distance_pct": 0.5,
        "threshold_pct": 1.0,
        "note": "тест",
        "ts": "2026-12-28T10:00:00+00:00",
    }
    text = format_event_message(event)
    assert "BTCUSDT" in text
    assert "POC" in text
    assert "тест" in text
    assert "13:00:00 МСК" in text

    from dashboard.alerts import AlertSettings

    settings = AlertSettings(
        quiet_hours_enabled=True, quiet_from="23:00", quiet_to="07:00"
    )
    assert _in_quiet_hours(
        settings, datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc)
    )
    assert not _in_quiet_hours(
        settings, datetime(2026, 12, 29, 5, 0, tzinfo=timezone.utc)
    )


def test_poc_level_uses_nearest_confirmed_cluster() -> None:
    from bot_screener_yrovni.poc_scanner.store import LevelState

    levels = [
        LevelState(
            symbol="BTCUSDT",
            poc_price=100.0,
            total_volume_at_level=10.0,
            source_windows=("w1",),
            poc_age_days=30,
            confirmed=True,
        ),
        LevelState(
            symbol="BTCUSDT",
            poc_price=104.0,
            total_volume_at_level=10.0,
            source_windows=("w2",),
            poc_age_days=30,
            confirmed=True,
        ),
    ]
    fake_store = SimpleNamespace(levels=lambda symbol: levels)
    config = SimpleNamespace(
        min_poc_age_days=7,
        max_poc_age_days=730,
        cluster_merge_pct=0.05,
    )
    assert _poc_level(fake_store, config, "BTCUSDT", 102.0) == 102.0


def test_check_enters_zone_then_waits_for_exit_and_cooldown(
    tmp_path: Path,
) -> None:
    manager, fetcher, notifier = _manager(tmp_path)
    manager.store.add_rule(
        {
            "symbol": "BTCUSDT",
            "level_type": "manual",
            "price": 101.0,
            "threshold_value": 2.0,
            "cooldown_min": 60,
        }
    )
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)

    events = asyncio.run(manager.check(now=t0))
    assert len(events) == 1
    assert events[0]["symbol"] == "BTCUSDT"
    assert events[0]["telegram"] is True
    assert len(notifier.messages) == 1
    assert (tmp_path / "alerts.jsonl").exists()

    # Остаёмся в зоне — повторно не шлём.
    assert asyncio.run(manager.check(now=t0 + timedelta(minutes=5))) == []

    # Вышли из зоны и вернулись раньше cooldown — не шлём.
    fetcher.prices["BTCUSDT"] = 90.0
    assert asyncio.run(manager.check(now=t0 + timedelta(minutes=10))) == []
    fetcher.prices["BTCUSDT"] = 100.0
    assert asyncio.run(manager.check(now=t0 + timedelta(minutes=20))) == []

    # Вышли и вернулись после cooldown — шлём снова.
    fetcher.prices["BTCUSDT"] = 90.0
    assert asyncio.run(manager.check(now=t0 + timedelta(minutes=70))) == []
    fetcher.prices["BTCUSDT"] = 100.0
    events = asyncio.run(manager.check(now=t0 + timedelta(minutes=80)))
    assert len(events) == 1
    assert len(notifier.messages) == 2
    assert len(manager.store.events) == 2


def test_check_once_per_day_and_direction(tmp_path: Path) -> None:
    manager, fetcher, notifier = _manager(tmp_path)
    manager.store.add_rule(
        {
            "symbol": "BTCUSDT",
            "level_type": "manual",
            "price": 100.0,
            "direction": "above",
            "threshold_value": 2.0,
            "cooldown_min": 0,
            "once_per_day": True,
        }
    )
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    fetcher.prices["BTCUSDT"] = 99.0
    assert asyncio.run(manager.check(now=t0)) == []

    fetcher.prices["BTCUSDT"] = 101.0
    assert len(asyncio.run(manager.check(now=t0 + timedelta(minutes=1)))) == 1

    fetcher.prices["BTCUSDT"] = 95.0
    asyncio.run(manager.check(now=t0 + timedelta(minutes=2)))
    fetcher.prices["BTCUSDT"] = 101.0
    assert asyncio.run(manager.check(now=t0 + timedelta(minutes=3))) == []
    assert len(notifier.messages) == 1

    # Следующие сутки по МСК — снова можно.
    fetcher.prices["BTCUSDT"] = 95.0
    next_day = t0 + timedelta(days=1, hours=1)
    asyncio.run(manager.check(now=next_day))
    fetcher.prices["BTCUSDT"] = 101.0
    assert len(asyncio.run(manager.check(now=next_day))) == 1
    assert len(notifier.messages) == 2


def test_check_quiet_hours_and_disabled(tmp_path: Path) -> None:
    manager, fetcher, notifier = _manager(tmp_path)
    manager.store.update_settings(
        {
            "quiet_hours_enabled": True,
            "quiet_from": "23:00",
            "quiet_to": "07:00",
        }
    )
    manager.store.add_rule(
        {
            "symbol": "BTCUSDT",
            "level_type": "manual",
            "price": 100.0,
            "threshold_value": 2.0,
        }
    )
    night = datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc)  # 01:30 МСК
    assert asyncio.run(manager.check(now=night)) == []
    assert notifier.messages == []

    morning = datetime(2026, 12, 29, 5, 0, tzinfo=timezone.utc)  # 08:00 МСК
    assert len(asyncio.run(manager.check(now=morning))) == 1

    manager.store.update_settings({"enabled": False})
    fetcher.prices["BTCUSDT"] = 90.0
    asyncio.run(manager.check(now=morning + timedelta(minutes=1)))
    fetcher.prices["BTCUSDT"] = 100.0
    assert (
        asyncio.run(manager.check(now=morning + timedelta(minutes=2))) == []
    )
    assert len(notifier.messages) == 1


def test_check_atr_threshold(tmp_path: Path) -> None:
    manager, fetcher, notifier = _manager(tmp_path)
    fetcher.klines = [
        {
            "open_time": i,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
        }
        for i in range(30)
    ]
    manager.store.add_rule(
        {
            "symbol": "BTCUSDT",
            "level_type": "manual",
            "price": 101.0,
            "threshold_mode": "atr",
            "threshold_value": 0.5,
        }
    )
    # ATR ≈ 2 (2%); 0.5×ATR = 1%. Цена 100.0 -> 0.99% от 101 -> в зоне.
    events = asyncio.run(
        manager.check(now=datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc))
    )
    assert len(events) == 1
    assert events[0]["threshold_pct"] == pytest.approx(0.99, abs=0.05)
    assert len(notifier.messages) == 1


class _Req:
    def __init__(self, state: Any, body: Any = None) -> None:
        self.app = SimpleNamespace(state=state)
        self._body = body

    async def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def test_alerts_api_flow(tmp_path: Path) -> None:
    from dashboard.server import (
        api_alerts,
        api_alerts_add,
        api_alerts_check,
        api_alerts_delete,
        api_alerts_settings_post,
        api_alerts_test,
        api_alerts_update,
    )

    manager, fetcher, _notifier = _manager(tmp_path)
    state = SimpleNamespace(alerts=manager)

    resp = asyncio.run(api_alerts(_Req(state)))
    body = json.loads(bytes(resp.body))
    assert resp.status_code == 200
    assert body["ok"] is True
    assert "telegram_ready" in body
    assert body["rules"] == []

    resp = asyncio.run(
        api_alerts_settings_post(
            _Req(state, {"poll_sec": 45, "default_threshold_pct": 1.5})
        )
    )
    assert resp.status_code == 200
    assert json.loads(bytes(resp.body))["settings"]["poll_sec"] == 45

    resp = asyncio.run(
        api_alerts_add(
            _Req(
                state,
                {
                    "symbol": "btc",
                    "level_type": "manual",
                    "price": 100,
                    "threshold_value": 2,
                },
            )
        )
    )
    body = json.loads(bytes(resp.body))
    assert resp.status_code == 200
    rule_id = body["rules"][0]["id"]
    assert body["rules"][0]["symbol"] == "BTCUSDT"

    resp = asyncio.run(
        api_alerts_add(_Req(state, {"symbol": "!!!", "level_type": "poc"}))
    )
    assert resp.status_code == 400
    resp = asyncio.run(api_alerts_add(_Req(state, ["bad"])))
    assert resp.status_code == 400

    resp = asyncio.run(
        api_alerts_update(_Req(state, {"id": rule_id, "enabled": False}))
    )
    assert json.loads(bytes(resp.body))["rules"][0]["enabled"] is False
    resp = asyncio.run(api_alerts_update(_Req(state, {"id": "nope"})))
    assert resp.status_code == 404
    resp = asyncio.run(api_alerts_update(_Req(state, {"enabled": True})))
    assert resp.status_code == 400
    resp = asyncio.run(
        api_alerts_update(_Req(state, {"id": rule_id, "enabled": True}))
    )
    assert resp.status_code == 200
    assert json.loads(bytes(resp.body))["rules"][0]["enabled"] is True

    resp = asyncio.run(api_alerts_check(_Req(state, {})))
    body = json.loads(bytes(resp.body))
    assert resp.status_code == 200
    assert len(body["new_events"]) == 1
    assert len(body["events"]) == 1
    assert fetcher.prices["BTCUSDT"] == 100.0

    resp = asyncio.run(api_alerts_test(_Req(state)))
    assert resp.status_code == 200
    assert len(_notifier.messages) == 2

    resp = asyncio.run(api_alerts_delete(_Req(state, {"id": rule_id})))
    assert resp.status_code == 200
    assert json.loads(bytes(resp.body))["rules"] == []
    resp = asyncio.run(api_alerts_delete(_Req(state, {"id": rule_id})))
    assert resp.status_code == 404


def test_alerts_test_telegram_success(tmp_path: Path) -> None:
    from dashboard.server import api_alerts_test

    notifier = _FakeNotifier(enabled=True)
    manager, _, _ = _manager(tmp_path, notifier=notifier)
    state = SimpleNamespace(alerts=manager)
    resp = asyncio.run(api_alerts_test(_Req(state)))
    assert resp.status_code == 200
    assert len(notifier.messages) == 1


def test_alerts_routes_registered() -> None:
    from dashboard.server import create_app

    paths = {str(getattr(route, "path", "")) for route in create_app().routes}
    assert {
        "/api/alerts",
        "/api/alerts/settings",
        "/api/alerts/add",
        "/api/alerts/update",
        "/api/alerts/delete",
        "/api/alerts/check",
        "/api/alerts/test",
    } <= paths
