"""TapeScalper: скальпер по скорости ленты (Bybit v5 WS trades).

Один экземпляр = одна позиция в моменте (MAX_CONCURRENT=1).
Вход — market при всплеске trades/sec, выход — тейк/стоп/трейлинг.
DRY_RUN=true по умолчанию: ордера не отправляются, только журнал.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from core.bybit_client import BybitClient
from core.config import PROJECT_ROOT
from core.jsonl_log import JsonlLogger
from core.logger import get_logger
from core.notifier import Notifier
from core.utils import read_json_file
from robot_tape import strategy as st
from robot_tape import zones
from robot_tape.config import TapeConfig
from robot_tape.market import BybitMarketData, MarketMetrics
from robot_tape.ws_feed import TradesFeed

logger = get_logger(__name__)

# Как часто обновлять equity с биржи (сек)
EQUITY_REFRESH_SEC = 60.0
# Шаг промежуточных записей калибровки (сек)
CALIBRATION_STEP_SEC = 10.0


def _iso_utc(ts: float) -> str:
    """Timestamp → ISO-8601 UTC с миллисекундами и Z."""
    return (
        datetime.fromtimestamp(ts, tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _utc_day(ts: float) -> str:
    """Дата UTC в формате YYYY-MM-DD (сброс дневных счётчиков)."""
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")


@dataclass
class BotState:
    """Счётчики дня и предохранители (переживают перезапуск)."""

    day: str = ""
    trades_today: int = 0
    daily_pnl: float = 0.0
    equity_peak: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    cooldown_until: dict[str, float] = field(default_factory=dict)


@dataclass
class TapeSignal:
    """Сигнал на вход от check_spike (для журнала SIGNAL)."""

    ts: str
    symbol: str
    side: str
    trades_per_sec: float
    avg_trades_per_sec: float
    multiplier: float
    price: float
    price_move_pct: float
    delta: float
    reason: str = "tape_spike"
    type: str = "SIGNAL"
    zone_priority: int = 0
    zone_kind: str = zones.NO_ZONE

    def to_dict(self) -> dict[str, Any]:
        """Словарь для JSON."""
        return {
            "ts": self.ts,
            "type": self.type,
            "symbol": self.symbol,
            "side": self.side,
            "trades_per_sec": self.trades_per_sec,
            "avg_trades_per_sec": self.avg_trades_per_sec,
            "multiplier": self.multiplier,
            "price": self.price,
            "price_move_pct": self.price_move_pct,
            "delta": self.delta,
            "reason": self.reason,
            "zone_priority": self.zone_priority,
            "zone_kind": self.zone_kind,
        }


class TapeScalper:
    """Скальпер по скорости ленты: вход по всплеску trades/sec."""

    def __init__(
        self,
        cfg: TapeConfig,
        client: BybitClient | None = None,
        *,
        jsonl: JsonlLogger | None = None,
        notifier: Notifier | None = None,
        clock: Any = time.time,
        market_data: Any = None,
        feed: TradesFeed | None = None,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self._clock = clock
        self.jsonl = jsonl or JsonlLogger(cfg.log_file, clock=clock)
        self.notifier = notifier
        self.feed = feed
        self._market = market_data
        self._position: st.Position | None = None
        self._state = BotState()
        self._stop_event = asyncio.Event()
        self._equity = 0.0
        self._equity_at = 0.0
        self._exchange_stop = 0.0
        self._lock = __import__("threading").RLock()
        self._trackers: dict[str, st.TapeTracker] = {
            symbol.upper(): st.TapeTracker(cfg.tape_avg_window_sec)
            for symbol in cfg.symbol_list
        }
        self._last_price: dict[str, float] = {}
        self._metrics: dict[str, MarketMetrics] = {}
        self._started_at = 0.0
        self._calib_next: dict[str, float] = {}
        self._calibrated: set[str] = set()

    # ============================== Служебное ==============================

    @property
    def position(self) -> st.Position | None:
        """Текущая позиция (None — свободен)."""
        return self._position

    @property
    def state(self) -> BotState:
        """Счётчики и предохранители."""
        return self._state

    def stop(self) -> None:
        """Попросить цикл завершиться (graceful shutdown)."""
        self._stop_event.set()

    def _log(self, event: str, **fields: Any) -> None:
        """Записать событие в JSONL и продублировать важное в лог."""
        record = self.jsonl.log(event, **fields)
        if event in (
            "SIGNAL",
            "POSITION_OPENED",
            "POSITION_CLOSED",
            "ERROR",
            "HALT",
        ):
            logger.info("%s %s", event, fields)
        _ = record

    async def _notify(self, text: str) -> None:
        """Телеграм-уведомление (если настроено); ошибки не роняют бота."""
        if self.notifier is None:
            return
        try:
            await self.notifier.notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("уведомление не отправлено: %s", exc)

    # ============================== Лента ==============================

    def subscribe_trades(self, symbol: str) -> None:
        """Завести трекер ленты для символа."""
        name = symbol.strip().upper()
        with self._lock:
            self._trackers.setdefault(
                name,
                st.TapeTracker(self.cfg.tape_avg_window_sec),
            )

    def on_trade(self, trade: dict[str, Any]) -> None:
        """Обработать одну сделку (вызывается из WS-потока и тестов)."""
        symbol = str(trade.get("symbol") or "").strip().upper()
        if not symbol:
            return
        price = float(trade.get("price") or 0.0)
        qty = float(trade.get("qty") or 0.0)
        if price <= 0 or qty <= 0:
            return
        ts = float(trade.get("ts") or self._clock())
        side = str(trade.get("side") or "Buy").strip().lower()
        with self._lock:
            tracker = self._trackers.get(symbol)
            if tracker is None:
                tracker = st.TapeTracker(self.cfg.tape_avg_window_sec)
                self._trackers[symbol] = tracker
            tracker.add(
                st.Trade(
                    ts=ts,
                    price=price,
                    qty=qty,
                    side="Buy" if side == "buy" else "Sell",
                ),
            )
            self._last_price[symbol] = price

    def calc_tape_speed(self, symbol: str, now: float | None = None) -> float:
        """Сделок/сек за окно TAPE_WINDOW_SEC."""
        moment = self._clock() if now is None else now
        name = symbol.upper()
        with self._lock:
            tracker = self._trackers.get(name)
            if tracker is None:
                return 0.0
            return tracker.speed(moment, self.cfg.tape_window_sec)

    def calc_avg_speed(self, symbol: str, now: float | None = None) -> float:
        """Средняя скорость ленты за TAPE_AVG_WINDOW_SEC."""
        moment = self._clock() if now is None else now
        name = symbol.upper()
        with self._lock:
            tracker = self._trackers.get(name)
            if tracker is None:
                return 0.0
            return tracker.avg_speed(moment)

    def calc_delta(
        self,
        symbol: str,
        window: float | None = None,
        *,
        now: float | None = None,
    ) -> float:
        """buy_volume - sell_volume за окно (по умолчанию CONFIRM_WINDOW_SEC)."""
        moment = self._clock() if now is None else now
        span = self.cfg.confirm_window_sec if window is None else window
        name = symbol.upper()
        with self._lock:
            tracker = self._trackers.get(name)
            if tracker is None:
                return 0.0
            return tracker.delta(moment, span)

    def _price_move(self, symbol: str, now: float) -> float:
        """Изменение цены за CONFIRM_WINDOW_SEC (доли)."""
        name = symbol.upper()
        with self._lock:
            tracker = self._trackers.get(name)
            if tracker is None:
                return 0.0
            return tracker.price_move_pct(now, self.cfg.confirm_window_sec)

    def last_price(self, symbol: str) -> float:
        """Последняя цена по сделкам (0.0 — данных нет)."""
        name = symbol.upper()
        with self._lock:
            tracker = self._trackers.get(name)
            price = tracker.last_price() if tracker is not None else 0.0
            if price <= 0:
                price = self._last_price.get(name, 0.0)
            return float(price)

    def set_metrics(
        self,
        symbol: str,
        *,
        atr_pct: float,
        spread_pct: float,
        volume_24h: float,
        price: float = 0.0,
        poc: float | None = None,
    ) -> None:
        """Задать рыночные метрики символа (используется провайдером/тестами)."""
        self._metrics[symbol.upper()] = MarketMetrics(
            atr_pct=atr_pct,
            spread_pct=spread_pct,
            volume_24h=volume_24h,
            price=price,
            poc=poc,
        )

    async def _refresh_metrics(self, symbol: str, now: float) -> None:
        """Обновить ATR/спред/объём через провайдер (если он есть)."""
        if self._market is None and self.client is not None:
            self._market = BybitMarketData(self.cfg, self.client, clock=self._clock)
        if self._market is None:
            return
        try:
            metrics = await self._market.metrics(symbol, now=now)
            self._metrics[symbol.upper()] = metrics
        except Exception as exc:  # noqa: BLE001
            self._log("ERROR", symbol=symbol, message=f"метрики: {exc}")

    # ============================== Фильтры ==============================

    def check_filters(self, symbol: str) -> bool:
        """Проверить ATR/спред/объём по последним метрикам символа."""
        metrics = self._metrics.get(symbol.upper())
        if metrics is None:
            return False
        if math.isnan(metrics.atr_pct):
            return False
        if not (self.cfg.min_atr_pct <= metrics.atr_pct <= self.cfg.max_atr_pct):
            return False
        if math.isnan(metrics.spread_pct):
            return False
        if metrics.spread_pct > self.cfg.max_spread_pct:
            return False
        if metrics.volume_24h < self.cfg.min_24h_volume_usd:
            return False
        return not (
            self.cfg.max_24h_volume_usd > 0
            and metrics.volume_24h > self.cfg.max_24h_volume_usd
        )

    def _cooldown_left(self, symbol: str, now: float) -> float:
        """Сколько секунд ещё нельзя входить по символу."""
        until = self._state.cooldown_until.get(symbol.upper(), 0.0)
        return max(0.0, until - now)

    def check_spike(
        self,
        symbol: str,
        now: float | None = None,
    ) -> TapeSignal | None:
        """Проверить всплеск и вернуть сигнал входа или None.

        Логирует TAPE_SPIKE при всплеске, FILTER_SKIP при отказе,
        SIGNAL при подтверждённом входе.
        """
        name = symbol.upper()
        moment = self._clock() if now is None else now
        with self._lock:
            tracker = self._trackers.get(name)
            if tracker is None:
                return None
            tps = tracker.speed(moment, self.cfg.tape_window_sec)
            avg = tracker.avg_speed(moment)
            move = tracker.price_move_pct(moment, self.cfg.confirm_window_sec)
            delta = tracker.delta(moment, self.cfg.confirm_window_sec)
            price = tracker.last_price(moment) or self._last_price.get(name, 0.0)
        metrics = self._metrics.get(name)
        atr_pct = metrics.atr_pct if metrics is not None else math.nan
        spread_pct = metrics.spread_pct if metrics is not None else math.nan
        volume = metrics.volume_24h if metrics is not None else 0.0
        poc = metrics.poc if metrics is not None else None
        zone = zones.detect_zone(self.cfg, price, poc)
        zone_fields: dict[str, Any] = {
            "zone_priority": zone.priority,
            "zone_kind": zone.kind,
            "zone_poc": round(zone.poc, 8) if zone.poc is not None else None,
            "zone_round": (
                round(zone.round_level, 8) if zone.round_level is not None else None
            ),
        }
        decision = st.evaluate_entry(
            self.cfg,
            trades_per_sec=tps,
            avg_speed=avg,
            price_move=move,
            delta=delta,
            atr_pct=atr_pct,
            spread_pct=spread_pct,
            volume_24h=volume,
            position_open=self._position is not None,
            cooldown_left=self._cooldown_left(name, moment),
        )
        mult = (
            round(decision.multiplier, 3) if math.isfinite(decision.multiplier) else 0.0
        )
        if decision.spike:
            self._log(
                "TAPE_SPIKE",
                symbol=name,
                trades_per_sec=round(tps, 3),
                avg_trades_per_sec=round(avg, 3),
                multiplier=mult,
                price=price,
                delta=round(delta, 8),
                **zone_fields,
            )
        skip_fields: dict[str, Any] = {
            "symbol": name,
            "trades_per_sec": round(tps, 3),
            "avg_trades_per_sec": round(avg, 3),
            "price_move_pct": round(move, 6),
            "delta": round(delta, 8),
            "atr_pct": None if math.isnan(atr_pct) else round(atr_pct, 6),
            "spread_pct": None if math.isnan(spread_pct) else round(spread_pct, 6),
            "volume_24h": round(volume, 2),
            **zone_fields,
        }
        if decision.side is None:
            if decision.reason in st.LOGGED_SKIPS:
                self._log(
                    "FILTER_SKIP",
                    reason=decision.reason,
                    **skip_fields,
                )
            return None
        if self.cfg.zone_filter_enabled and zone.priority < self.cfg.min_zone_priority:
            self._log("FILTER_SKIP", reason=st.ZONE, **skip_fields)
            return None
        signal = TapeSignal(
            ts=_iso_utc(moment),
            symbol=name,
            side=decision.side,
            trades_per_sec=round(tps, 3),
            avg_trades_per_sec=round(avg, 3),
            multiplier=mult,
            price=price,
            price_move_pct=round(move, 6),
            delta=round(delta, 8),
            zone_priority=zone.priority,
            zone_kind=zone.kind,
        )
        self._log(
            "SIGNAL",
            symbol=name,
            side=decision.side,
            trades_per_sec=signal.trades_per_sec,
            avg_trades_per_sec=signal.avg_trades_per_sec,
            multiplier=signal.multiplier,
            price=price,
            price_move_pct=signal.price_move_pct,
            delta=signal.delta,
            reason="tape_spike",
            **zone_fields,
        )
        return signal

    # ============================== Позиция ==============================

    def can_open(self) -> bool:
        """Можно ли открыть новую позицию (MAX_CONCURRENT=1)."""
        return (
            self._position is None
            and not self._state.halted
            and self.cfg.max_concurrent == 1
        )

    async def equity(self) -> float:
        """Текущий equity (USDT); dry-run — DEPOSIT_USD."""
        if self._equity <= 0:
            if self.cfg.dry_run or self.client is None:
                self._equity = self.cfg.deposit_usd
            else:
                try:
                    self._equity = await self.client.get_balance()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("equity недоступен: %s", exc)
                    self._equity = self.cfg.deposit_usd
        return self._equity or self.cfg.deposit_usd

    def _order_link_id(self, tag: str) -> str:
        """Идемпотентный orderLinkId (Bybit: до 36 символов)."""
        return f"tp-{tag}-{uuid.uuid4().hex[:16]}"

    async def _instrument_filters(self, symbol: str) -> Any:
        """Фильтры инструмента или безопасный fallback для dry-run."""
        if self.client is not None:
            try:
                return await self.client.get_instrument_filters(symbol)
            except Exception as exc:  # noqa: BLE001
                self._log("ERROR", symbol=symbol, message=f"фильтры: {exc}")
        return SimpleNamespace(qty_step=1e-6, min_qty=0.0, min_notional=0.0)

    async def open_position(
        self,
        symbol: str,
        side: str,
        price: float | None = None,
        opened_at: float | None = None,
    ) -> st.Position | None:
        """Открыть позицию market-ордером и поставить защиту (live)."""
        if not self.can_open():
            return None
        name = symbol.upper()
        moment = self._clock() if opened_at is None else opened_at
        entry = float(price) if price and price > 0 else self.last_price(name)
        if entry <= 0:
            return None
        filters = await self._instrument_filters(name)
        qty = st.calc_qty(
            self.cfg,
            entry,
            await self.equity(),
            qty_step=float(getattr(filters, "qty_step", 1e-6)),
            min_qty=float(getattr(filters, "min_qty", 0.0)),
            min_notional=float(getattr(filters, "min_notional", 0.0)),
        )
        if qty <= 0:
            self._log("ERROR", symbol=name, message="qty=0 (размер отклонён)")
            return None
        if not self.cfg.dry_run:
            if self.client is None:
                self._log("ERROR", symbol=name, message="нет клиента для live-ордера")
                return None
            order_side = "Buy" if side == st.LONG else "Sell"
            try:
                await self.client.place_order(
                    name,
                    order_side,
                    qty,
                    "Market",
                    order_link_id=self._order_link_id("ent"),
                )
            except Exception as exc:  # noqa: BLE001
                self._log("ERROR", symbol=name, message=f"вход: {exc}")
                return None
        position = st.make_position(self.cfg, name, side, entry, qty, moment)
        if not self.cfg.dry_run:
            await self._place_safety_stop(position)
            await self._place_take_limit(position)
        self._position = position
        self._log(
            "POSITION_OPENED",
            symbol=name,
            side=side,
            entry=entry,
            qty=qty,
            stop=round(position.stop_price, 8),
            take=round(position.take_price, 8),
            dry_run=self.cfg.dry_run,
        )
        await self._notify(
            f"TapeScalper OPEN {name} {side} qty={qty:g} @ {entry:g}",
        )
        await self._save_state()
        return position

    async def _place_safety_stop(self, position: st.Position) -> None:
        """Серверный stop-market reduce-only — защита при падении процесса."""
        if self.client is None:
            return
        exit_side = "Sell" if position.side == st.LONG else "Buy"
        direction = 2 if position.side == st.LONG else 1  # 2=падение, 1=рост
        try:
            resp = await self.client.place_stop_market(
                position.symbol,
                exit_side,
                position.qty,
                position.stop_price,
                trigger_direction=direction,
                reduce_only=True,
                order_link_id=self._order_link_id("sl"),
            )
            position.stop_order_id = str(
                (resp.get("result") or {}).get("orderId") or "",
            )
            self._exchange_stop = position.stop_price
        except Exception as exc:  # noqa: BLE001
            self._log("ERROR", symbol=position.symbol, message=f"стоп: {exc}")

    async def _place_take_limit(self, position: st.Position) -> None:
        """Серверный тейк-лимит reduce-only на уровне +TAKE_PCT."""
        if self.client is None:
            return
        exit_side = "Sell" if position.side == st.LONG else "Buy"
        try:
            resp = await self.client.place_order(
                position.symbol,
                exit_side,
                position.qty,
                "Limit",
                price=position.take_price,
                reduce_only=True,
                order_link_id=self._order_link_id("tp"),
            )
            position.tp_order_id = str(
                (resp.get("result") or {}).get("orderId") or "",
            )
        except Exception as exc:  # noqa: BLE001
            self._log("ERROR", symbol=position.symbol, message=f"тейк: {exc}")

    async def _move_safety_stop(self, position: st.Position) -> None:
        """Переставить страховочный стоп на уровень трейлинга."""
        target = position.trail_stop
        if target <= 0 or self.cfg.dry_run or self.client is None:
            return
        if abs(target - self._exchange_stop) / position.entry < 0.0005:
            return
        if position.stop_order_id:
            try:
                await self.client.cancel_order(
                    position.symbol,
                    position.stop_order_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("отмена стопа %s: %s", position.symbol, exc)
        position.stop_order_id = ""
        exit_side = "Sell" if position.side == st.LONG else "Buy"
        direction = 2 if position.side == st.LONG else 1
        try:
            resp = await self.client.place_stop_market(
                position.symbol,
                exit_side,
                position.qty,
                target,
                trigger_direction=direction,
                reduce_only=True,
                order_link_id=self._order_link_id("tr"),
            )
            position.stop_order_id = str(
                (resp.get("result") or {}).get("orderId") or "",
            )
            self._exchange_stop = target
        except Exception as exc:  # noqa: BLE001
            self._log("ERROR", symbol=position.symbol, message=f"трейл-стоп: {exc}")

    async def _cancel_protection(self, position: st.Position) -> None:
        """Снять серверные стоп и тейк перед закрытием позиции."""
        if self.client is None:
            return
        for attr in ("stop_order_id", "tp_order_id"):
            order_id = getattr(position, attr)
            if not order_id:
                continue
            try:
                await self.client.cancel_order(position.symbol, order_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("отмена %s %s: %s", attr, position.symbol, exc)
            setattr(position, attr, "")
        self._exchange_stop = 0.0

    async def manage_position(
        self,
        position: st.Position,
        price: float | None = None,
        now: float | None = None,
    ) -> str | None:
        """Проверить стоп/тейк/трейлинг и закрыть позицию при срабатывании."""
        moment = self._clock() if now is None else now
        px = (
            float(price)
            if price is not None and price > 0
            else self.last_price(
                position.symbol,
            )
        )
        if px <= 0:
            return None
        was_trailing = position.trail_active
        action = st.update_position(position, px, self.cfg)
        if position.trail_active and not was_trailing:
            self._log(
                "TRAIL_ACTIVATED",
                symbol=position.symbol,
                trail_stop=round(position.trail_stop, 8),
                max_price=round(position.peak, 8),
            )
            if not self.cfg.dry_run:
                await self._move_safety_stop(position)
        if action is not None:
            await self.close_position(position, action, px, now=moment)
        return action

    async def close_position(
        self,
        position: st.Position,
        reason: str,
        price: float,
        *,
        now: float | None = None,
    ) -> None:
        """Закрыть позицию reduce-only и обновить счётчики/состояние."""
        if self._position is not position:
            return
        moment = self._clock() if now is None else now
        exit_price = float(price)
        if not self.cfg.dry_run and self.client is not None:
            exit_side = "Sell" if position.side == st.LONG else "Buy"
            try:
                await self._cancel_protection(position)
                await self.client.place_order(
                    position.symbol,
                    exit_side,
                    position.qty,
                    "Market",
                    reduce_only=True,
                    order_link_id=self._order_link_id("cls"),
                )
            except Exception as exc:  # noqa: BLE001
                self._log(
                    "ERROR",
                    symbol=position.symbol,
                    message=f"закрытие ({reason}): {exc}",
                )
                try:
                    live = await self.client.get_position(position.symbol)
                except Exception as check_exc:  # noqa: BLE001
                    logger.debug("проверка позиции %s: %s", position.symbol, check_exc)
                    return
                if live is not None and getattr(live, "size", 0) > 0:
                    return
                await self._cancel_protection(position)
        gross = st.pnl_usd(position, exit_price)
        costs = st.trade_costs_usd(
            position,
            exit_price,
            position.qty,
            self.cfg.taker_fee_pct,
            self.cfg.slippage_pct,
        )
        pnl_usd = st.net_pnl_usd(position, exit_price, self.cfg)
        base = position.entry * (position.initial_qty or position.qty)
        pnl_percent = pnl_usd / base * 100.0 if base > 0 else 0.0
        self._state.trades_today += 1
        self._state.daily_pnl += pnl_usd
        self._state.cooldown_until[position.symbol] = moment + self.cfg.cooldown_sec
        self._position = None
        self._exchange_stop = 0.0
        self._log(
            "POSITION_CLOSED",
            symbol=position.symbol,
            reason=reason,
            entry=position.entry,
            exit=exit_price,
            pnl_pct=round(pnl_percent, 4),
            pnl_usd=round(pnl_usd, 4),
            pnl_gross_usd=round(gross, 4),
            costs_usd=round(costs, 4),
        )
        await self._notify(
            f"TapeScalper CLOSE {position.symbol} {reason} "
            f"pnl={pnl_usd:+.3f}$ ({pnl_percent:+.2f}%)",
        )
        await self._save_state()

    # ============================== Предохранители ==============================

    def _roll_day(self, now: float) -> None:
        """Новый день UTC — сбросить дневные счётчики."""
        today = _utc_day(now)
        if self._state.day == today:
            return
        self._state.day = today
        self._state.trades_today = 0
        self._state.daily_pnl = 0.0
        self._state.halted = False
        self._state.halt_reason = ""
        self._state.cooldown_until = {}
        self._log("DAY_RESET", day=today)

    def _halt(self, reason: str) -> None:
        """Остановить торговлю до конца дня."""
        if self._state.halted:
            return
        self._state.halted = True
        self._state.halt_reason = reason
        self._log("HALT", reason=reason, daily_pnl=round(self._state.daily_pnl, 4))
        logger.warning("TapeScalper остановлен: %s", reason)

    async def _refresh_equity(self, now: float) -> None:
        """Обновить equity и пик для контроля просадки."""
        if self._equity > 0 and now - self._equity_at < EQUITY_REFRESH_SEC:
            return
        if self.cfg.dry_run or self.client is None:
            self._equity = await self.equity()
            self._equity_at = now
        else:
            try:
                self._equity = await self.client.get_balance()
                self._equity_at = now
            except Exception as exc:  # noqa: BLE001
                logger.warning("equity: %s", exc)
                return
        self._state.equity_peak = max(self._state.equity_peak, self._equity)

    def _guards_block(self, now: float) -> bool:
        """Проверить дневные лимиты. True — торговать нельзя."""
        if self.cfg.kill_switch_file and Path(self.cfg.kill_switch_file).exists():
            self._halt("kill_switch")
            return True
        if self._state.trades_today >= self.cfg.max_trades_per_day:
            self._halt("max_trades")
            return True
        if (
            self.cfg.daily_loss_limit > 0
            and self._state.daily_pnl <= -self.cfg.daily_loss_limit
        ):
            self._halt("daily_loss_limit")
            return True
        peak = self._state.equity_peak
        if peak > 0 and self._equity > 0:
            drawdown = (peak - self._equity) / peak
            if drawdown >= self.cfg.max_drawdown_pct:
                self._halt("drawdown")
                return True
        return self._state.halted

    # ============================== Калибровка ==============================

    def _maybe_log_calibration(self, now: float) -> None:
        """Логировать среднюю скорость за 60с: пользователь видит пороги."""
        if self._started_at <= 0:
            return
        window = self.cfg.tape_avg_window_sec
        for symbol in self.cfg.symbol_list:
            if symbol in self._calibrated:
                continue
            next_at = self._calib_next.get(
                symbol,
                self._started_at + CALIBRATION_STEP_SEC,
            )
            if now < next_at:
                continue
            final = now >= self._started_at + window
            avg = self.calc_avg_speed(symbol, now)
            tps = self.calc_tape_speed(symbol, now)
            self._log(
                "CALIBRATION",
                symbol=symbol,
                trades_per_sec=round(tps, 3),
                avg_trades_per_sec=round(avg, 3),
                window_sec=window,
                spike_threshold=self.cfg.spike_threshold,
                quiet_threshold=self.cfg.quiet_threshold,
                dead_threshold=self.cfg.dead_threshold,
                final=final,
            )
            if final:
                self._calibrated.add(symbol)
            else:
                step_target = next_at + CALIBRATION_STEP_SEC
                limit = self._started_at + window
                self._calib_next[symbol] = min(
                    step_target if step_target > next_at else next_at + 1.0,
                    limit if limit > next_at else next_at + 1.0,
                )
        _ = now

    # ============================== Цикл ==============================

    async def run(self) -> None:
        """Главный цикл: WS trades + проверка сигналов раз в POLL_SEC."""
        self._stop_event.clear()
        self._load_state()
        if not self.cfg.dry_run:
            await self.recover()
        self._log(
            "START",
            symbols=self.cfg.symbol_list,
            dry_run=self.cfg.dry_run,
            testnet=self.cfg.testnet,
            note="пороги калибруются по средней скорости за TAPE_AVG_WINDOW_SEC",
        )
        if self.feed is None:
            self.feed = TradesFeed(self.cfg, self.cfg.symbol_list, self.on_trade)
        self.feed.start()
        self._started_at = self._clock()
        self._calib_next = {
            symbol: self._started_at + CALIBRATION_STEP_SEC
            for symbol in self.cfg.symbol_list
        }
        logger.info(
            "TapeScalper запущен: %s dry_run=%s",
            ", ".join(self.cfg.symbol_list),
            self.cfg.dry_run,
        )
        try:
            while not self._stop_event.is_set():
                try:
                    await self._tick()
                except Exception as exc:
                    self._log("ERROR", message=f"цикл: {exc}")
                    logger.exception("цикл TapeScalper упал")
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self.cfg.poll_sec,
                    )
                except TimeoutError:
                    pass
        finally:
            if self.feed is not None:
                self.feed.stop()
            await self._save_state()
            logger.info("TapeScalper остановлен")

    async def _tick(self) -> None:
        """Один проход главного цикла."""
        now = self._clock()
        self._roll_day(now)
        await self._refresh_equity(now)
        self._maybe_log_calibration(now)
        blocked = self._guards_block(now)
        if self._position is not None:
            if blocked:
                price = self.last_price(self._position.symbol)
                if price > 0:
                    await self.close_position(
                        self._position,
                        "guard",
                        price,
                        now=now,
                    )
                return
            await self.manage_position(self._position, now=now)
            return
        if blocked:
            return
        for symbol in self.cfg.symbol_list:
            if self._stop_event.is_set():
                return
            if await self._try_symbol(symbol, now):
                return

    async def _try_symbol(self, symbol: str, now: float) -> bool:
        """Полный цикл проверки символа. True — позиция открыта."""
        name = symbol.upper()
        await self._refresh_metrics(name, now)
        signal = self.check_spike(name, now=now)
        if signal is None:
            return False
        position = await self.open_position(
            name,
            signal.side,
            price=signal.price,
            opened_at=now,
        )
        return position is not None

    # ============================ Восстановление ============================

    async def recover(self) -> None:
        """Сверить состояние с биржей (live): поднять/сбросить позицию."""
        self._load_state()
        if self.cfg.dry_run or self.client is None:
            return
        try:
            open_now = {
                pos.symbol: pos
                for pos in await self.client.get_all_positions()
                if pos.symbol in self.cfg.symbol_list
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("recover: биржа недоступна (%s)", exc)
            return
        if self._position is not None:
            live = open_now.get(self._position.symbol)
            if live is None:
                self._log(
                    "RECOVER",
                    action="drop",
                    symbol=self._position.symbol,
                )
                self._position = None
            elif (getattr(live, "side", "Buy") == "Buy") != (
                self._position.side == st.LONG
            ):
                self._log(
                    "RECOVER",
                    action="resync",
                    symbol=self._position.symbol,
                )
                self._position.side = (
                    st.LONG if getattr(live, "side", "Buy") == "Buy" else st.SHORT
                )
            return
        for symbol, live in open_now.items():
            side = st.LONG if getattr(live, "side", "Buy") == "Buy" else st.SHORT
            self._position = st.make_position(
                self.cfg,
                symbol,
                side,
                float(getattr(live, "avg_price", 0.0)),
                float(getattr(live, "size", 0.0)),
                self._clock(),
            )
            self._log("RECOVER", action="adopt", symbol=symbol, side=side)

    # ============================== State ==============================

    def _state_path(self) -> Path:
        """Путь к файлу состояния (относительный — от корня проекта)."""
        path = Path(self.cfg.state_file)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    async def _save_state(self) -> None:
        """Сохранить счётчики и открытую позицию (атомарно)."""
        path = self._state_path()
        tmp = path.with_suffix(".tmp")
        payload = {
            "state": asdict(self._state),
            "position": asdict(self._position) if self._position else None,
        }
        try:
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(path)
        except OSError as exc:
            logger.warning("state не сохранён: %s", exc)

    def _load_state(self) -> None:
        """Прочитать состояние после перезапуска (битые файлы игнорируем)."""
        path = self._state_path()
        if not path.exists():
            return
        try:
            payload = read_json_file(path)
            state = payload.get("state") or {}
            self._state = BotState(
                day=str(state.get("day", "")),
                trades_today=int(state.get("trades_today", 0)),
                daily_pnl=float(state.get("daily_pnl", 0.0)),
                equity_peak=float(state.get("equity_peak", 0.0)),
                halted=bool(state.get("halted", False)),
                halt_reason=str(state.get("halt_reason", "")),
                cooldown_until={
                    str(k): float(v)
                    for k, v in (state.get("cooldown_until") or {}).items()
                },
            )
            saved = payload.get("position")
            if saved:
                known = {item.name for item in fields(st.Position)}
                self._position = st.Position(
                    **{key: value for key, value in saved.items() if key in known},
                )
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("state не прочитан: %s", exc)
