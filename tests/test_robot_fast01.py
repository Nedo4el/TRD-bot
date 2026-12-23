"""Тесты Fast01: фильтры, сигнал, трейлинг, стоп, тейк, MAX_CONCURRENT."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import pandas as pd
import pytest

from core.bybit_client import BybitClient
from robot_fast01.bot import ScalperBot
from robot_fast01.config import Fast01Config
from robot_fast01.jsonl_log import JsonlLogger
from robot_fast01.strategy import (
    LONG,
    SHORT,
    calc_indicators,
    calc_qty,
    filter_reason,
    generate_signal,
    make_position,
    net_pnl_usd,
)

CFG_KEYS: dict[str, Any] = {
    "dry_run": True,
    "testnet": True,
    "symbol_list": ["SOLUSDT"],
    "deposit_usd": 100.0,
    "leverage": 3.0,
    "min_atr_pct": 0.002,
    "max_atr_pct": 0.015,
    "max_spread_pct": 0.001,
    "min_volume_usd": 10_000.0,
    "min_24h_volume_usd": 5_000_000.0,
    "stop_pct": 0.003,
    "take_pct": 0.01,
    "trail_pct": 0.003,
    "trail_activate_pct": 0.005,
    # в юнит-тестах издержки выключены, чтобы сравнивать чистые числа
    "taker_fee_pct": 0.0,
    "slippage_pct": 0.0,
    "partial_take": False,
    "daily_loss_pct": 0.10,
}


def _cfg(**overrides: Any) -> Fast01Config:
    """Конфиг по умолчанию + точечные правки."""
    data = {**CFG_KEYS, **overrides}
    return Fast01Config(**data)


def _df(
    closes: list[float],
    *,
    high_pad: float = 0.0002,
    low_pad: float = 0.0002,
    volume: float = 500.0,
) -> pd.DataFrame:
    """Синтетические свечи: high/low чуть шире close."""
    highs = [c * (1 + high_pad) for c in closes]
    lows = [c * (1 - low_pad) for c in closes]
    return pd.DataFrame(
        {
            "open_time": [i * 60_000 for i in range(len(closes))],
            "open": closes,
            "high": highs,
            "low": lows,
            "close": closes,
            "volume": [volume] * len(closes),
        },
    )


def _indicators(closes: list[float], **overrides: Any) -> pd.DataFrame:
    """Свечи + индикаторы для фильтров/сигналов."""
    return calc_indicators(_df(closes, **overrides), _cfg())


def _bot(tmp_path: Path, client: Any = None, **overrides: Any) -> ScalperBot:
    """Бот в dry-run: ничего не отправляет, файлы в tmp."""
    cfg = _cfg(
        state_file=str(tmp_path / "state.json"),
        jsonl_file=str(tmp_path / "events.jsonl"),
        **overrides,
    )
    return ScalperBot(
        cfg,
        client=cast(BybitClient, client if client is not None else object()),
        jsonl=JsonlLogger(cfg.jsonl_file),
    )


def _events(tmp_path: Path) -> list[dict[str, Any]]:
    """Прочитать JSONL событий бота."""
    path = tmp_path / "events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


# ============================ 1-2: сигналы ============================


def test_long_signal() -> None:
    closes = [100 + i * 0.1 for i in range(40)]
    df = calc_indicators(_df(closes), _cfg())
    assert generate_signal(_cfg(), df) == LONG


def test_short_signal() -> None:
    closes = [100 - i * 0.1 for i in range(40)]
    df = calc_indicators(_df(closes), _cfg())
    assert generate_signal(_cfg(), df) == SHORT


# ============================ 3-5: фильтры ============================


def test_atr_too_low() -> None:
    df = _indicators([100.0] * 40, high_pad=0.00001, low_pad=0.00001)
    reason = filter_reason(
        _cfg(),
        df,
        spread_pct=0.0,
        volume_usd=50_000.0,
        turnover_24h=10_000_000.0,
    )
    assert reason == "atr_low"


def test_atr_too_high() -> None:
    df = _indicators([100.0] * 40, high_pad=0.02, low_pad=0.02)
    reason = filter_reason(
        _cfg(),
        df,
        spread_pct=0.0,
        volume_usd=50_000.0,
        turnover_24h=10_000_000.0,
    )
    assert reason == "atr_high"


def test_spread_too_wide() -> None:
    df = _indicators(
        [100.0 + i * 0.01 for i in range(40)], high_pad=0.002, low_pad=0.002
    )
    reason = filter_reason(
        _cfg(),
        df,
        spread_pct=0.002,  # 0.2% > 0.1%
        volume_usd=50_000.0,
        turnover_24h=10_000_000.0,
    )
    assert reason == "spread"


def test_filter_toggles_disable_checks() -> None:
    df = _indicators([100.0] * 40, high_pad=0.00001, low_pad=0.00001)
    cfg = _cfg(
        atr_filter=False,
        spread_filter=False,
        volume_filter=False,
        volume_24h_filter=False,
    )
    reason = filter_reason(
        cfg,
        df,
        spread_pct=0.5,
        volume_usd=0.0,
        turnover_24h=0.0,
    )
    assert reason is None


def test_volume_24h_max_filter() -> None:
    df = _indicators([100.0] * 40, high_pad=0.00001, low_pad=0.00001)
    cfg = _cfg(
        max_24h_volume_usd=20_000_000.0,
        atr_filter=False,
        spread_filter=False,
        volume_filter=False,
    )
    reason = filter_reason(
        cfg,
        df,
        spread_pct=0.0,
        volume_usd=50_000.0,
        turnover_24h=50_000_000.0,
    )
    assert reason == "volume_24h"
    assert (
        filter_reason(
            cfg,
            df,
            spread_pct=0.0,
            volume_usd=50_000.0,
            turnover_24h=10_000_000.0,
        )
        is None
    )


def test_rsi_filter_toggle() -> None:
    closes = [100 + i * 0.1 for i in range(40)]
    df = calc_indicators(_df(closes), _cfg())
    df.loc[df.index[-1], "rsi"] = 10.0  # RSI ниже порога LONG
    assert generate_signal(_cfg(rsi_long_min=55), df) is None
    assert generate_signal(_cfg(rsi_long_min=55, rsi_filter=False), df) == LONG


def test_filter_env_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATR_FILTER", "false")
    monkeypatch.setenv("RSI_FILTER", "false")
    monkeypatch.delenv("SPREAD_FILTER", raising=False)
    cfg = Fast01Config()

    assert cfg.atr_filter is False
    assert cfg.rsi_filter is False
    assert cfg.spread_filter is True


# ======================= 6: MAX_CONCURRENT = 1 =======================


def test_second_signal_ignored_while_in_position(tmp_path: Path) -> None:
    bot = _bot(tmp_path)
    bot._position = make_position(_cfg(), "SOLUSDT", LONG, 100.0, 1.0, 0.0)

    assert bot.can_open() is False
    opened = asyncio.run(bot.open_position("SOLUSDT", LONG, 100.5))
    assert opened is None
    assert bot.position is not None


# ========================= 7-9: выходы =========================


def test_take_closes_position(tmp_path: Path) -> None:
    bot = _bot(tmp_path)
    position = make_position(_cfg(), "SOLUSDT", LONG, 100.0, 1.0, 0.0)
    bot._position = position

    action = asyncio.run(bot.manage_position(position, 101.0))

    assert action == "take"
    assert bot.position is None
    closed = [e for e in _events(tmp_path) if e["event"] == "POSITION_CLOSED"]
    assert closed and closed[-1]["reason"] == "take"
    assert closed[-1]["pnl_usd"] == pytest.approx(1.0)
    assert bot.state.trades_today == 1


def test_trailing_activates_then_closes(tmp_path: Path) -> None:
    bot = _bot(tmp_path)
    position = make_position(_cfg(), "SOLUSDT", LONG, 100.0, 1.0, 0.0)
    bot._position = position

    asyncio.run(bot.manage_position(position, 100.6))  # +0.6% -> трейлинг
    assert position.trail_active is True
    assert any(e["event"] == "TRAIL_ACTIVATED" for e in _events(tmp_path))

    action = asyncio.run(bot.manage_position(position, 100.29))  # откат >0.3%
    assert action == "trail"
    assert bot.position is None
    closed = [e for e in _events(tmp_path) if e["event"] == "POSITION_CLOSED"]
    assert closed[-1]["reason"] == "trail"


def test_stop_closes_position(tmp_path: Path) -> None:
    bot = _bot(tmp_path)
    position = make_position(_cfg(), "SOLUSDT", LONG, 100.0, 1.0, 0.0)
    bot._position = position

    action = asyncio.run(bot.manage_position(position, 99.7))  # -0.3%

    assert action == "stop"
    assert bot.position is None
    closed = [e for e in _events(tmp_path) if e["event"] == "POSITION_CLOSED"]
    assert closed[-1]["reason"] == "stop"
    assert closed[-1]["pnl_usd"] == pytest.approx(-0.3)


# ==================== дополнительно: шорт-зеркало ====================


def test_short_trailing_mirror(tmp_path: Path) -> None:
    bot = _bot(tmp_path)
    position = make_position(_cfg(), "SOLUSDT", SHORT, 100.0, 1.0, 0.0)
    bot._position = position

    asyncio.run(bot.manage_position(position, 99.4))  # +0.6% для шорта
    assert position.trail_active is True

    action = asyncio.run(bot.manage_position(position, 99.7))  # откат вверх 0.3%
    assert action == "trail"
    assert bot.position is None


# ==================== дополнительно: размер позиции ====================


def test_qty_capped_by_leverage() -> None:
    # риск 1% от 100$ = 1$; при стопе 0.3% это 333$ notional,
    # но плечо 3 даёт максимум 300$ -> 300$ / цена 100 = 3.0
    qty = calc_qty(
        _cfg(),
        100.0,
        100.0,
        qty_step=0.001,
        min_qty=0.0,
        min_notional=0.0,
    )
    assert qty == pytest.approx(3.0)


# ==================== дополнительно: издержки и частичный выход ====================


def test_net_pnl_includes_fees_and_slippage() -> None:
    cfg = _cfg(taker_fee_pct=0.00055, slippage_pct=0.0002)
    position = make_position(cfg, "SOLUSDT", LONG, 100.0, 1.0, 0.0)

    net = net_pnl_usd(position, 101.0, cfg)

    expected = 1.0 - (100.0 + 101.0) * (0.00055 + 0.0002)
    assert net == pytest.approx(expected)
    assert net < 0.9  # фи съедают заметную часть тейка


def test_partial_close_then_trailing(tmp_path: Path) -> None:
    bot = _bot(tmp_path, partial_take=True, partial_take_pct=0.005)
    position = make_position(bot.cfg, "SOLUSDT", LONG, 100.0, 1.0, 0.0)
    bot._position = position

    action = asyncio.run(bot.manage_position(position, 100.5))

    assert action == "partial"
    assert position.partial_done is True
    assert position.qty == pytest.approx(0.5)
    assert position.realized_usd == pytest.approx(0.25)
    assert bot.position is position  # позиция ещё открыта
    assert any(e["event"] == "PARTIAL_CLOSED" for e in _events(tmp_path))

    # остаток закрывается трейлингом
    asyncio.run(bot.manage_position(position, 100.6))
    action = asyncio.run(bot.manage_position(position, 100.29))
    assert action == "trail"
    assert bot.position is None


def test_daily_loss_pct_halts(tmp_path: Path) -> None:
    bot = _bot(tmp_path)
    bot._state.day = "2026-12-14"
    bot._state.daily_pnl = -10.5  # 10% от депо 100 = лимит
    assert bot._guards_block(0.0) is True
    assert bot.state.halt_reason == "daily_loss"


# ==================== дополнительно: фандинг и символы ====================


class _FundingClient:
    """Клиент только для проверки фандинг-окна."""

    def __init__(self, next_at: float | None) -> None:
        self._next_at = next_at

    async def get_next_funding_time(self, symbol: str) -> float | None:
        return self._next_at


def test_funding_window_blocks_entry(tmp_path: Path) -> None:
    bot = _bot(tmp_path, client=_FundingClient(1_060_030.0))
    assert asyncio.run(bot._funding_block("SOLUSDT", 1_060_000.0)) is True
    assert asyncio.run(bot._funding_block("SOLUSDT", 1_000_000.0)) is False


class _SymbolClient:
    """Клиент-каталог инструментов: MATICUSDT уже нет, POLUSDT есть."""

    async def get_instrument_filters(self, symbol: str) -> None:
        if symbol not in ("SOLUSDT", "POLUSDT"):
            raise ValueError("instrument not found")


def test_matic_alias_resolved(tmp_path: Path) -> None:
    bot = _bot(tmp_path, client=_SymbolClient(), symbol_list=["MATICUSDT", "SOLUSDT"])
    resolved = asyncio.run(bot.resolve_symbols())
    assert resolved == ["POLUSDT", "SOLUSDT"]
    assert bot.cfg.symbol_list == ["POLUSDT", "SOLUSDT"]
    assert any(e["event"] == "SYMBOL_ALIAS" for e in _events(tmp_path))
