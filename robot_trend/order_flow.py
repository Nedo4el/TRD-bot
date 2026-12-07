"""Технический торговый цикл robot_trend.

Разделение ответственности:
- **стратегия** (``strategy.decide``) — решает, что делать (enter/exit);
- **этот модуль** — как: исполнение ордеров, серверный SL/TP, гейты входа
  (kill → день UTC → cooldown → фандинг → слippаж), kill-switch,
  дневные счётчики, recover (state ↔ биржа).

Логика входа/выхода живёт в ``strategy.decide()`` (мульти-ТФ: режим по 30м,
вход/выход по 5м), этот модуль только исполняет её решения и грузит оба ТФ.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.bybit_client import BybitClient, Candle, Position
from core.notifier import Notifier
from dashboard.trade_store import TradeStore
from robot_trend.config import TrendConfig
from robot_trend.data_feed import DataFeed
from robot_trend.guard import (
    GuardAction,
    GuardParams,
    GuardVerdict,
    PositionGuard,
    partial_qty,
)
from robot_trend.guard_feed import GuardFeed
from robot_trend.risk import (
    arm_stop,
    cooldown_remaining,
    daily_stop_reason,
    entry_qty,
    pivot_high,
    pivot_low,
    position_pnl,
    should_kill,
    slippage_ok,
    soft_stop_step,
)
from robot_trend.state import (
    PHASE_IDLE,
    PHASE_IN_POSITION,
    PHASE_STOPPED,
    OpenOrder,
    OpenPosition,
    StateStore,
)
from robot_trend.strategy import Instruction, TrendStrategy

logger = logging.getLogger(__name__)

# сколько раз ждать появления позиции после Market-ордера
FILL_RETRIES = 5
FILL_DELAY = 0.2

# имя робота для записи сделок дашборда (data/dashboard/trades/<robot>.json)
ROBOT_NAME = Path(__file__).resolve().parent.name


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class OrderFlow:
    """Исполнительный цикл: свечи → решение стратегии → ордера → состояние."""

    def __init__(
        self,
        cfg: TrendConfig,
        client: BybitClient,
        feed: DataFeed,
        store: StateStore,
        notifier: Notifier | None,
        strategy: TrendStrategy,
        filters: BybitClient.InstrumentFilters,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self.feed = feed
        self.store = store
        self.notifier = notifier
        self.strategy = strategy
        self.filters = filters
        self._stop = asyncio.Event()
        self._last_decided: float = 0.0
        self._last_stop_bar: float = 0.0
        self._wake_jitter_ms = (
            random.randint(0, cfg.wake_jitter_ms) if cfg.wake_jitter_ms > 0 else 0
        )
        self._htf_cache: list[Candle] | None = None
        self._htf_cache_until_ms: int = 0
        # Разводим одновременные запросы HTF у всех копий робота: на закрытии
        # часовой свечи 10+ процессов бьют kline в одну секунду (retCode 10006).
        self._htf_jitter_ms = random.randint(0, 20_000)
        self._ws_position_flat = False
        self._last_pos_check = 0.0
        self._gate_logged: str | None = None
        self._trades = TradeStore()
        self._guard = PositionGuard(GuardParams.from_env())
        self._guard_feed: GuardFeed | None = None
        g = self._guard.params
        if g.partial_fallback_pct >= self.strategy.params.take_pct > 0:
            logger.warning(
                "guard: PARTIAL_FALLBACK_PCT >= TAKE_PCT — уровень среза не сработает"
            )

    # ==================== жизненный цикл ====================

    def request_stop(self) -> None:
        """Попросить цикл остановиться (после текущей итерации)."""
        self._stop.set()

    async def run(self) -> None:
        """Главный цикл: ждём свечу → решаем → исполняем."""
        try:
            await self._tick()  # старт: свечи + первое решение
            while not self._stop.is_set():
                if not await self._wait_wake():
                    break
                await self._tick()
        except Exception as exc:
            logger.exception("run упал")
            self._notify(f"trend: исключение в цикле — {exc}")
            raise
        finally:
            await self._on_shutdown()

    async def _wait_wake(self) -> bool:
        """Ждать закрытия свечи по WS, но не дольше POLL_SEC.

        Returns:
            False — запрошена остановка.
        """
        deadline = time.monotonic() + self.cfg.poll_sec
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return False
            if not self.feed.candles.empty():
                # события — лишь триггер; решение всегда по свежему REST
                while not self.feed.candles.empty():
                    try:
                        self.feed.candles.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                return not self._stop.is_set()
            await asyncio.sleep(0.2)
        return not self._stop.is_set()

    async def _wake_jitter(self) -> None:
        """Развести REST-запросы роботов, стартовавших в одну секунду.

        Свеча 5m закрывается у всех символов одновременно, а таймаутный тик
        POLL_SEC у процессов, поднятых пачкой, попадает в ту же секунду:
        7 запросов kline подряд упираются в лимит Bybit (10006). Сдвиг
        случайный на процесс — фиксированные офсеты по символу могут лечь
        в один интервал (crc32 семи тикеров это подтвердил).
        """
        if self._wake_jitter_ms <= 0:
            return
        deadline = time.monotonic() + self._wake_jitter_ms / 1000.0
        while time.monotonic() < deadline and not self._stop.is_set():
            await asyncio.sleep(0.05)

    async def _tick(self) -> None:
        """Одна итерация: гейты/ресинк/свечи → решение стратегии."""
        await self._roll_day()
        if await self._kill_hit():
            self._stop.set()
            return
        if self.feed.resync_needed:
            self.feed.resync_needed = False
            logger.warning("ресинк: сверяем state с биржей")
            if not await self.recover():
                self.feed.resync_needed = True
        self._drain_queues()
        st = self.store.state
        if st.pending is not None:
            await self._sync_pending()
            st = self.store.state
        if st.position is not None:
            if self._ws_position_flat or self._pos_check_due():
                self._ws_position_flat = False
                self._last_pos_check = time.monotonic()
                if await self._position_gone():
                    return
            await self._update_risk()
        await self._wake_jitter()
        candles = await self._fetch_candles()
        closed = candles[:-1] if len(candles) > 1 else []
        if not closed:
            logger.warning("свечи недоступны — тик пропущен")
            return
        if st.position is not None:
            await self._guard_poll(closed)
            if await self._update_stop(closed):
                return
        if closed[-1].open_time == self._last_decided:
            return  # новой закрытой свечи нет
        htf = await self._fetch_htf()
        if htf is None:
            # решение откладывается: _last_decided не трогаем, повторим тик
            return
        self._last_decided = closed[-1].open_time
        if st.position is not None:
            await self._guard_step(closed)
        await self._on_candles(closed, htf)

    async def _on_candles(self, closed: list[Candle], htf: list[Candle]) -> None:
        """Отдать закрытые свечи (5м + 30м) стратегии и исполнить решение."""
        st = self.store.state
        instruction = self.strategy.decide(closed, htf, st.position)

        # причина ожидания входа — сохраняем в state, чтобы дашборд показывал
        st.hold_reason = self.strategy.hold_reason()
        if instruction is None:
            await self.store.save()
            return
            if (
                instruction is None
                or instruction.action != "enter"
                or instruction.side != st.pending.side
            ):
                await self._cancel_pending("signal")
                return
            target = instruction.limit_price or instruction.ref_price
            if (
                target > 0
                and abs(target - st.pending.limit_price) > self.filters.tick_size / 2
            ):
                await self._cancel_pending("requote")
                await self._enter(instruction)
            return

        if instruction is None:
            return
        if instruction.action == "exit":
            if st.position is None:
                logger.debug("exit без позиции — игнор")
                return
            await self._exit(instruction.reason or "strategy")
        elif instruction.action == "enter":
            if st.position is not None:
                logger.debug("enter при открытой позиции — игнор")
                return
            await self._enter(instruction)
        else:
            logger.warning("неизвестный action стратегии: %r", instruction.action)

    # ==================== вход ====================

    async def _enter(self, instruction: Instruction) -> None:
        """Вход: зона EMA23..EMA50 → Market или Limit с серверным SL/TP."""
        blocked = await self._entry_blocked(instruction.side)
        if blocked is not None:
            self._log_gate(blocked)
            return
        self._gate_logged = None
        if instruction.stop is None:
            logger.error("вход отклонён: стратегия не дала уровень SL")
            return
        if instruction.side not in ("long", "short"):
            logger.error("вход отклонён: неизвестная сторона %r", instruction.side)
            return

        try:
            rest_price = await self.client.get_price(self.cfg.symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("цена недоступна — вход пропущен: %s", exc)
            return
        feed_price = self.feed.last_price or rest_price
        if not slippage_ok(feed_price, rest_price, self.cfg.slippage_pct):
            self._log_gate("slippage")
            return

        if instruction.ref_price > 0 and self.cfg.max_entry_deviation_pct > 0:
            dev = abs(rest_price / instruction.ref_price - 1.0)
            if dev > self.cfg.max_entry_deviation_pct:
                self._log_gate(
                    f"signal_deviation {dev * 100:.2f}% "
                    f"(signal={instruction.ref_price:.6g})"
                )
                return

        limit_price = instruction.limit_price or 0.0
        zone_low = instruction.zone_low
        zone_high = instruction.zone_high
        use_market = True
        if instruction.order_type == "limit" and limit_price > 0 and zone_low > 0:
            if instruction.side == "long":
                if rest_price < zone_low:
                    self._log_gate(f"below_zone {rest_price:.6g} < {zone_low:.6g}")
                    return
                use_market = rest_price <= zone_high
            else:
                if rest_price > zone_high:
                    self._log_gate(f"above_zone {rest_price:.6g} > {zone_high:.6g}")
                    return
                use_market = rest_price >= zone_low

        entry_ref = rest_price if use_market else limit_price
        qty = entry_qty(
            self.cfg.fixed_qty,
            self.cfg.deposit_usd,
            self.cfg.position_pct,
            entry_ref,
        )
        qty = math.floor(qty / self.filters.qty_step) * self.filters.qty_step
        if qty <= 0 or qty < self.filters.min_qty:
            logger.error(
                "вход отклонён: qty=%s < min_qty=%s",
                qty,
                self.filters.min_qty,
            )
            return
        if qty * entry_ref < self.filters.min_notional:
            logger.error(
                "вход отклонён: notional=%.2f < min=%s",
                qty * entry_ref,
                self.filters.min_notional,
            )
            return

        if instruction.sl_pct > 0:
            sl_pct = instruction.sl_pct
            stop, _ = self._levels(entry_ref, instruction.side, sl_pct, 0.0)
        else:
            sl_pct = 0.0
            stop = instruction.stop
        if instruction.take_pct > 0:
            take_pct = instruction.take_pct
            _, take = self._levels(entry_ref, instruction.side, 0.0, take_pct)
        else:
            take_pct = 0.0
            take = instruction.take or 0.0
        if use_market:
            await self._market_entry(
                instruction, qty, rest_price, stop, take, sl_pct, take_pct
            )
        else:
            await self._limit_entry(
                instruction, qty, limit_price, stop, take, sl_pct, take_pct
            )

    @staticmethod
    def _levels(
        price: float, side: str, sl_pct: float, take_pct: float
    ) -> tuple[float, float]:
        """SL/TP от цены исполнения; TAKE_PCT=0 отключает TP."""
        if side == "long":
            stop = price * (1.0 - sl_pct)
            take = price * (1.0 + take_pct) if take_pct > 0 else 0.0
        else:
            stop = price * (1.0 + sl_pct)
            take = price * (1.0 - take_pct) if take_pct > 0 else 0.0
        return stop, take

    def _new_position(
        self,
        entry: float,
        qty: float,
        side: str,
        sl_pct: float,
        take_pct: float,
        stop: float | None = None,
        take: float | None = None,
    ) -> OpenPosition:
        """Позиция state с мягким стопом и жёстким стопом биржи."""
        p = self.strategy.params
        calc_stop, calc_take = self._levels(entry, side, sl_pct, take_pct)
        stop = calc_stop if stop is None else stop
        take = calc_take if take is None else take
        soft = (
            entry * (1.0 - p.stop_soft_pct)
            if side == "long"
            else entry * (1.0 + p.stop_soft_pct)
        )
        return OpenPosition(
            entry_price=entry,
            qty=qty,
            side=side,
            stop_loss=stop,
            take_profit=take,
            opened_at=time.time(),
            peak_price=entry,
            soft_stop=soft,
        )

    async def _market_entry(
        self,
        instruction: Instruction,
        qty: float,
        rest_price: float,
        stop: float,
        take: float,
        sl_pct: float,
        take_pct: float,
    ) -> None:
        side = "Buy" if instruction.side == "long" else "Sell"
        link = self._order_link_id()
        logger.info(
            "вход %s qty=%s ref=%.4f SL=%s%% TP=%s%%",
            instruction.side,
            qty,
            rest_price,
            sl_pct * 100,
            take_pct * 100,
        )
        try:
            await self.client.place_order(
                self.cfg.symbol,
                side,
                qty,
                "Market",
                order_link_id=link,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("ордер не выставлен: %s", exc)
            self.feed.resync_needed = True
            self._notify(f"trend: ошибка входа — {exc}")
            return

        pos = await self._wait_position()
        if pos is None:
            logger.error(
                "позиция не подтвердилась после Market-ордера — ждём recover",
            )
            self.feed.resync_needed = True
            return
        entry = pos.avg_price or rest_price
        if not slippage_ok(rest_price, entry, self.cfg.slippage_pct):
            logger.warning("проскальзывание: ref=%.4f fill=%.4f", rest_price, entry)
        if sl_pct > 0:
            stop, take = self._levels(entry, instruction.side, sl_pct, take_pct)

        st = self.store.state
        st.position = self._new_position(
            entry,
            pos.size,
            instruction.side,
            sl_pct,
            take_pct,
            stop=stop,
            take=take,
        )
        st.pending = None
        st.phase = PHASE_IN_POSITION
        await self.store.save()

        if not await self._set_server_stop(
            st.position.stop_loss or 0.0, st.position.take_profit or 0.0
        ):
            logger.error("SL/TP не встали — закрываем позицию")
            self._notify("trend: SL/TP не установлены — позиция закрыта")
            await self._safe_close(pos.size, side)
            return

        logger.info(
            "позиция открыта: %s qty=%s entry=%.4f",
            instruction.side,
            pos.size,
            entry,
        )
        self._notify(
            f"trend: открыт {instruction.side} qty={pos.size:g} "
            f"entry={entry:g} ({instruction.reason})",
        )

    async def _limit_entry(
        self,
        instruction: Instruction,
        qty: float,
        limit_price: float,
        stop: float,
        take: float,
        sl_pct: float,
        take_pct: float,
    ) -> None:
        """Лимитка в зоне; SL/TP крепим к заявке, состояние — pending."""
        side = "Buy" if instruction.side == "long" else "Sell"
        link = self._order_link_id()
        p = self.strategy.params
        ttl = p.limit_ttl_bars * p.timeframe_min * 60
        expires_at = time.time() + ttl if ttl > 0 else 0.0
        logger.info(
            "лимитка %s qty=%s price=%.6g SL=%.6g TP=%.6g ttl=%s bars",
            instruction.side,
            qty,
            limit_price,
            stop,
            take,
            p.limit_ttl_bars,
        )
        try:
            resp = await self.client.place_order(
                self.cfg.symbol,
                side,
                qty,
                "Limit",
                price=limit_price,
                order_link_id=link,
                stop_loss=stop,
                take_profit=take or None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("лимитка не выставлена: %s", exc)
            self.feed.resync_needed = True
            self._notify(f"trend: ошибка лимитки — {exc}")
            return

        order_id = ""
        result = resp.get("result") if isinstance(resp, dict) else None
        if isinstance(result, dict):
            order_id = str(result.get("orderId") or "")
        if not order_id:
            order_id = link

        st = self.store.state
        st.pending = OpenOrder(
            order_id=order_id,
            side=instruction.side,
            qty=qty,
            limit_price=limit_price,
            stop_loss=stop,
            take_profit=take,
            sl_pct=sl_pct,
            take_pct=take_pct,
            created_at=time.time(),
            expires_at=expires_at,
            link_id=link,
        )
        st.phase = PHASE_IDLE
        await self.store.save()
        self._notify(
            f"trend: лимитка {instruction.side} qty={qty:g} "
            f"price={limit_price:g} ({instruction.reason})",
        )

    @staticmethod
    def _matches_order(row: dict, pending: OpenOrder) -> bool:
        """Заявка из REST — наша pending (по orderId или orderLinkId)."""
        oid = str(row.get("orderId") or "")
        link = str(row.get("orderLinkId") or "")
        return oid == pending.order_id or (
            bool(pending.link_id) and link == pending.link_id
        )

    async def _sync_pending(self) -> None:
        """Сверить лимитку с биржей: живёт / исполнена / истекла."""
        st = self.store.state
        pending = st.pending
        if pending is None:
            return
        if st.position is not None:
            st.pending = None
            await self.store.save()
            return
        try:
            orders = await self.client.get_open_orders(self.cfg.symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("pending: список заявок недоступен (%s)", exc)
            return
        if not any(self._matches_order(row, pending) for row in orders):
            try:
                ex = await self.client.get_position(self.cfg.symbol)
            except Exception as exc:  # noqa: BLE001
                logger.warning("pending: позиция недоступна (%s)", exc)
                return
            if ex is not None:
                await self._adopt_pending(ex, pending)
            else:
                st.pending = None
                await self.store.save()
                logger.info("pending: заявка снята/исполнена без позиции")
                self.feed.resync_needed = True
            return
        if pending.expires_at > 0 and time.time() >= pending.expires_at:
            await self._cancel_pending("ttl")

    async def _adopt_pending(self, ex: object, pending: OpenOrder) -> None:
        """Лимитка исполнилась — принять фактическую позицию и поставить SL."""
        size = float(getattr(ex, "size", 0.0) or 0.0)
        avg = float(getattr(ex, "avg_price", 0.0) or 0.0)
        if size <= 0:
            return
        entry = avg or pending.limit_price
        st = self.store.state
        st.position = self._new_position(
            entry, size, pending.side, pending.sl_pct, pending.take_pct
        )
        st.pending = None
        st.phase = PHASE_IN_POSITION
        await self.store.save()
        if not await self._set_server_stop(
            st.position.stop_loss or 0.0, st.position.take_profit or 0.0
        ):
            logger.error("лимитка исполнена, но SL/TP не встали — закрываем")
            self._notify("trend: SL/TP не установлены — позиция закрыта")
            await self._safe_close(size, "Buy" if pending.side == "long" else "Sell")
            return
        logger.info(
            "лимитка исполнена: %s qty=%s entry=%.6g", pending.side, size, entry
        )
        self._notify(
            f"trend: лимитка исполнена {pending.side} qty={size:g} entry={entry:g}",
        )

    async def _cancel_pending(self, reason: str) -> None:
        """Снять лимитку и очистить pending (если биржа подтвердила)."""
        st = self.store.state
        pending = st.pending
        if pending is None:
            return
        try:
            await self.client.cancel_order(self.cfg.symbol, pending.order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("pending: отмена не удалась (%s)", exc)
            return
        st.pending = None
        await self.store.save()
        logger.info("pending: снята (%s)", reason)

    async def _set_server_stop(self, stop: float, take: float) -> bool:
        """Поставить/обновить серверный SL/TP; False — не удалось."""
        try:
            await self.client.set_stop_loss_take_profit(
                self.cfg.symbol,
                stop,
                take or None,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("серверный SL/TP не обновился (%s)", exc)
            return False

    async def _entry_blocked(self, side: str) -> str | None:
        """Причина блокировки входа (None — вход разрешён).

        Порядок: kill → день UTC → cooldown → лок серии стопов → фандинг → слippаж.
        """
        st = self.store.state
        if st.kill or self._kill_file_hit():
            return "kill"
        reason = daily_stop_reason(
            st.day_pnl,
            st.day_trades,
            self.cfg.daily_loss_limit,
            self.cfg.max_trades_per_day,
        )
        if reason is not None:
            return reason
        if (
            cooldown_remaining(
                st.last_close_at,
                time.time(),
                self.cfg.cooldown_sec,
            )
            > 0
        ):
            return "cooldown"
        if st.lock_until > time.time() and st.stop_streak_side == side:
            return "reentry_lock"
        try:
            if self.cfg.funding_aware:
                nxt = await self.client.get_next_funding_time(self.cfg.symbol)
                now = time.time()
                if nxt is not None and 0 <= nxt - now <= self.cfg.funding_window_sec:
                    return "funding"
            feed_price = self.feed.last_price
            if feed_price > 0:
                rest_price = await self.client.get_price(self.cfg.symbol)
                if not slippage_ok(feed_price, rest_price, self.cfg.slippage_pct):
                    return "slippage"
        except Exception as exc:  # noqa: BLE001
            # рынок недоступен — не входим, когда не можем проверить
            logger.warning("гейты не проверены (%s) — вход пропущен", exc)
            return "market_unavailable"
        return None

    def _log_gate(self, reason: str) -> None:
        """Логировать блокировку один раз при смене причины."""
        if reason != self._gate_logged:
            self._gate_logged = reason
            logger.info("вход заблокирован: %s", reason)

    # ==================== выход ====================

    async def _exit(self, reason: str) -> None:
        """Закрыть позицию по решению стратегии и зафиксировать итог."""
        st = self.store.state
        pos = st.position
        if pos is None:
            return
        logger.info("выход (%s)", reason)
        side = "Buy" if pos.side == "long" else "Sell"
        try:
            await self.client.close_position(self.cfg.symbol, pos.qty, side)
        except Exception as exc:  # noqa: BLE001
            logger.error("закрытие не вышло: %s", exc)
            self._notify(f"trend: ошибка выхода — {exc}")
            return
        if not await self._wait_no_position():
            # не подтверждено — позиция остаётся в state, дождётся
            # _position_gone/recover
            logger.warning("позиция не подтвердилась закрытой — ждём recover")
            return
        pnl = await self._closed_pnl(pos)
        await self._finalize_close(pnl, reason)

    async def _safe_close(self, qty: float, side: str) -> None:
        """Аварийное закрытие (SL/TP не встали): Market-ордер в закрытие."""
        try:
            await self.client.close_position(self.cfg.symbol, qty, side)
        except Exception as exc:  # noqa: BLE001
            logger.error("аварийное закрытие не вышло: %s", exc)
            self._notify(f"trend: КРИТИЧНО — аварийное закрытие не вышло: {exc}")
            return
        if not await self._wait_no_position():
            logger.error("аварийное закрытие не подтверждено — ждём recover")
            return
        if self.store.state.position is not None:
            await self._finalize_close(0.0, "sl_setup_failed")

    def _pos_check_due(self) -> bool:
        """Пора ли сверить позицию с биржей по REST (WS-событие — вне очереди)."""
        return time.monotonic() - self._last_pos_check >= self.cfg.pos_check_sec

    def _track_position_events(self) -> None:
        """Отметить закрытие позиции по WS-событию (size=0), без REST."""
        while not self.feed.position_events.empty():
            try:
                message = self.feed.position_events.get_nowait()
            except asyncio.QueueEmpty:
                break
            payload = message.get("data") if isinstance(message, dict) else None
            rows = payload if isinstance(payload, list) else [payload]
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if str(row.get("symbol") or "") != self.cfg.symbol:
                    continue
                try:
                    size = float(row.get("size") or 0.0)
                except (TypeError, ValueError):
                    continue
                if size <= 0:
                    self._ws_position_flat = True

    async def _position_gone(self) -> bool:
        """Позицию закрыла биржа (SL/TP) — зафиксировать итог."""
        try:
            ex = await self.client.get_position(self.cfg.symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("проверка позиции не удалась: %s", exc)
            return False
        if ex is not None:
            return False
        st = self.store.state
        pos = st.position
        pnl = 0.0
        exit_price = 0.0
        if pos is not None:
            pnl, exit_price = await self._closed_pnl_info(pos)
        reason = self._close_reason(pos, exit_price)
        logger.info("позиция закрыта биржей (SL/TP): причина %s", reason)
        await self._finalize_close(pnl, reason)
        return True

    async def _update_risk(self) -> None:
        """Пик цены (partial) — стопы двигает _update_stop по закрытым свечам."""
        st = self.store.state
        pos = st.position
        if pos is None:
            return
        price = self.feed.last_price
        if price <= 0:
            try:
                price = await self.client.get_price(self.cfg.symbol)
            except Exception as exc:  # noqa: BLE001
                logger.warning("risk: цена недоступна (%s)", exc)
                return
        if pos.peak_price <= 0:
            pos.peak_price = pos.entry_price
        peak = (
            max(pos.peak_price, price)
            if pos.side == "long"
            else min(pos.peak_price, price)
        )
        if peak != pos.peak_price:
            pos.peak_price = peak
            await self.store.save()
        await self._partial_at_level(pos, price)

    async def _update_stop(self, closed: list[Candle]) -> bool:
        """Мягкий стоп по барам; после +PIVOT_TRIGGER — пивот и безубыток.

        Возвращает True, если позиция закрыта (нужно прервать тик).
        """
        st = self.store.state
        pos = st.position
        if pos is None:
            return False
        bar = closed[-1]
        if bar.open_time <= self._last_stop_bar:
            return False
        self._last_stop_bar = bar.open_time

        p = self.strategy.params
        price = self.feed.last_price or bar.close
        soft = pos.soft_stop
        if soft <= 0:
            soft = (
                pos.entry_price * (1.0 - p.stop_soft_pct)
                if pos.side == "long"
                else pos.entry_price * (1.0 + p.stop_soft_pct)
            )
            pos.soft_stop = soft

        profit = (
            price / pos.entry_price - 1.0
            if pos.side == "long"
            else pos.entry_price / price - 1.0
        )
        if not pos.trail_armed:
            if profit < p.pivot_trigger_pct:
                new_stop, hit = soft_stop_step(
                    pos.entry_price,
                    soft,
                    bar.close,
                    pos.side,
                    p.stop_soft_pct,
                    p.stop_step_pct,
                    p.stop_floor_pct,
                )
                if new_stop != pos.soft_stop:
                    pos.soft_stop = new_stop
                    await self.store.save()
                if hit:
                    logger.info("мягкий стоп: %s price=%.6g", pos.side, bar.close)
                    await self._exit("soft_stop")
                    return True
                return False

            pivot = (
                pivot_low(closed, p.pivot_left, p.pivot_right)
                if pos.side == "long"
                else pivot_high(closed, p.pivot_left, p.pivot_right)
            )
            stop = arm_stop(
                pos.entry_price,
                soft,
                pivot,
                pos.side,
                price,
                p.pivot_buffer_pct,
            )
            pos.soft_stop = stop
            pos.stop_loss = stop
            pos.trail_armed = True
            await self.store.save()
            if await self._set_server_stop(stop, pos.take_profit or 0.0):
                logger.info(
                    "стоп переведён в пивот: %s stop=%.6g pivot=%s",
                    pos.side,
                    stop,
                    pivot,
                )
            return False

        pivot = (
            pivot_low(closed, p.pivot_left, p.pivot_right)
            if pos.side == "long"
            else pivot_high(closed, p.pivot_left, p.pivot_right)
        )
        stop = arm_stop(
            pos.entry_price,
            soft,
            pivot,
            pos.side,
            price,
            p.pivot_buffer_pct,
        )
        if stop != pos.soft_stop or stop != pos.stop_loss:
            pos.soft_stop = stop
            pos.stop_loss = stop
            await self.store.save()
            if await self._set_server_stop(stop, pos.take_profit or 0.0):
                logger.info(
                    "стоп подтянут по пивоту: %s stop=%.6g pivot=%s",
                    pos.side,
                    stop,
                    pivot,
                )
        return False

    async def _partial_at_level(self, pos: OpenPosition, price: float) -> None:
        """Снять долю позиции на уровне-предохранителе (PARTIAL_FALLBACK_PCT)."""
        g = self._guard.params
        if not g.enabled or g.partial_mode == "signal" or g.partial_fallback_pct <= 0:
            return
        if pos.partial_done:
            return
        level = (
            pos.entry_price * (1.0 + g.partial_fallback_pct)
            if pos.side == "long"
            else pos.entry_price * (1.0 - g.partial_fallback_pct)
        )
        reached = price >= level if pos.side == "long" else price <= level
        if not reached:
            return
        await self._guard_partial(pos, "fallback_level")

    # ==================== защита позиции (guard) ====================

    async def _guard_poll(self, closed: list[Candle]) -> None:
        """Подтянуть дельты/OI/фандинг, пока позиция открыта."""
        if not self._guard.params.enabled:
            return
        try:
            if self._guard_feed is None:
                self._guard_feed = GuardFeed(
                    self.client, self.cfg.symbol, self._guard.params
                )
            await self._guard_feed.poll(closed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("guard: данные недоступны (%s)", exc)

    async def _guard_step(self, closed: list[Candle]) -> None:
        """Проверить защиту на закрытии свечи: WARN — лог, EXIT — действие."""
        pos = self.store.state.position
        feed = self._guard_feed
        if pos is None or not self._guard.params.enabled or feed is None:
            return
        try:
            verdict = self._guard.evaluate(
                closed,
                feed.cvd_series(closed),
                feed.oi_points(),
                feed.funding(),
                pos.side,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("guard: проверка не удалась (%s)", exc)
            return
        if verdict.action is GuardAction.HOLD:
            return
        self._log_guard(verdict, pos)
        if self._guard.params.dry_run:
            logger.info(
                "guard (dry-run): %s %s — %s",
                verdict.module,
                verdict.action.name,
                verdict.reason,
            )
            return
        if verdict.action is GuardAction.EXIT_FULL:
            await self._exit(f"guard:{verdict.module}:{verdict.reason}")
            return
        if not self._signal_partial_ok(verdict, pos):
            return
        await self._guard_partial(pos, f"{verdict.module}:{verdict.reason}")

    def _signal_partial_ok(self, verdict: GuardVerdict, pos: OpenPosition) -> bool:
        """Можно ли резать по сигналу: режим, модуль, профит и однократность."""
        g = self._guard.params
        allowed = {
            "cvd+oi": ("cvd", "oi"),
            "cvd": ("cvd",),
            "oi": ("oi",),
            "any": ("cvd", "oi", "absorption"),
        }[g.partial_signal]
        if g.partial_mode == "level" or pos.partial_done:
            return False
        if verdict.module not in allowed:
            return False
        price = self.feed.last_price or pos.entry_price
        profit = (price - pos.entry_price) / pos.entry_price
        if pos.side != "long":
            profit = -profit
        return profit >= g.partial_min_profit

    async def _guard_partial(self, pos: OpenPosition, reason: str) -> None:
        """Сократить позицию на ``CVD_PARTIAL_PCT`` (reduce-only Market)."""
        step = self.filters.qty_step
        pct = self._guard.params.partial_pct
        qty = partial_qty(pos.qty, pct, step)
        rest = pos.qty - qty
        price = self.feed.last_price or pos.entry_price
        if qty <= 0 or rest < step or rest * price < self.filters.min_notional:
            logger.info("guard: остаток меньше минимума — закрываем целиком")
            await self._exit(f"guard:{reason}")
            return
        close_side = "Sell" if pos.side == "long" else "Buy"
        try:
            await self.client.place_order(
                self.cfg.symbol,
                side=close_side,
                qty=qty,
                reduce_only=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("guard: частичное закрытие не вышло (%s)", exc)
            return
        pos.qty = rest
        pos.partial_done = True
        await self.store.save()
        logger.info(
            "guard: закрыто %.6g (%.0f%%), остаток %.6g (%s)",
            qty,
            pct * 100,
            rest,
            reason,
        )
        if not await self._wait_qty(rest, step):
            logger.warning("guard: объём на бирже не сошёлся с %.6g", rest)

    def _log_guard(self, verdict: GuardVerdict, pos: OpenPosition) -> None:
        """JSON-строка о срабатывании — для последующего анализа."""
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "symbol": self.cfg.symbol,
            "side": pos.side,
            "price": self.feed.last_price or pos.entry_price,
            "action": verdict.action.name,
            "module": verdict.module,
            "reason": verdict.reason,
            "details": verdict.details,
            "dry_run": self._guard.params.dry_run,
        }
        path = Path(self.cfg.log_file).parent / "guard_log.jsonl"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:
            logger.warning("guard: лог не записался (%s)", exc)

    async def _wait_qty(self, expected: float, step: float) -> bool:
        """Дождаться, что объём позиции на бирже не больше ожидаемого."""
        for _ in range(FILL_RETRIES):
            pos = await self.client.get_position(self.cfg.symbol)
            if pos is None or pos.size <= expected + step / 2:
                return True
            await asyncio.sleep(FILL_DELAY)
        return False

    async def _closed_pnl(self, pos: OpenPosition) -> float:
        """PnL закрытия: с биржи, иначе расчёт по последней цене."""
        pnl, _ = await self._closed_pnl_info(pos)
        return pnl

    async def _closed_pnl_info(self, pos: OpenPosition) -> tuple[float, float]:
        """PnL и цена выхода: с биржи, иначе расчёт по последней цене."""
        info = None
        try:
            get_info = getattr(self.client, "get_last_closed_pnl_info", None)
            if get_info is not None:
                info = await get_info(self.cfg.symbol)
            else:
                pnl = await self.client.get_last_closed_pnl(self.cfg.symbol)
                if pnl is not None:
                    return pnl, 0.0
        except Exception as exc:  # noqa: BLE001
            logger.warning("результат закрытия с биржи: %s", exc)
        if info is not None:
            return info["pnl"], info["exit_price"]
        price = self.feed.last_price or pos.entry_price
        pnl = position_pnl(pos.entry_price, price, pos.qty, pos.side)
        return pnl, price

    def _close_reason(self, pos: OpenPosition | None, exit_price: float) -> str:
        """Причина закрытия биржей: стоп или тейк (иначе ``server``).

        Раньше здесь всегда писалось ``server`` — в статистике это выглядело
        отдельной причиной, хотя фактически срабатывал SL или TP.
        """
        if pos is None or exit_price <= 0:
            return "server"
        long = pos.side == "long"
        if pos.stop_loss and (
            exit_price <= pos.stop_loss if long else exit_price >= pos.stop_loss
        ):
            return "stop"
        if pos.take_profit and (
            exit_price >= pos.take_profit if long else exit_price <= pos.take_profit
        ):
            return "take"
        return "server"

    async def _finalize_close(self, pnl: float, reason: str) -> None:
        """Сбросить позицию в state и обновить счётчики (день/сессия)."""
        st = self.store.state
        pos = st.position
        st.position = None
        st.pending = None
        st.phase = PHASE_IDLE
        st.last_close_at = time.time()
        st.day_pnl += pnl
        st.day_trades += 1
        st.session_pnl += pnl
        st.peak_session_pnl = max(st.peak_session_pnl, st.session_pnl)
        if pos is not None:
            self._update_stop_streak(pos.side, pnl)
        await self.store.save()
        if pos is not None:
            self._record_trade(pos, pnl, reason)
        logger.info(
            "позиция закрыта (%s): pnl=%+.2f день=%+.2f/%d",
            reason,
            pnl,
            st.day_pnl,
            st.day_trades,
        )
        self._notify(f"trend: закрыта ({reason}), PnL {pnl:+.2f} USDT")

    def _update_stop_streak(self, side: str, pnl: float) -> None:
        """Серия убытков в одну сторону: N стопов → блокировка входа в эту сторону."""
        st = self.store.state
        if pnl < 0:
            if st.stop_streak_side == side:
                st.stop_streak += 1
            else:
                st.stop_streak_side = side
                st.stop_streak = 1
            if (
                self.cfg.reentry_lock_stops > 0
                and self.cfg.reentry_lock_sec > 0
                and st.stop_streak >= self.cfg.reentry_lock_stops
            ):
                st.lock_until = time.time() + self.cfg.reentry_lock_sec
                until = datetime.fromtimestamp(st.lock_until, timezone.utc)
                logger.warning(
                    "серия стопов %s: %d — вход в эту сторону до %s UTC",
                    side,
                    st.stop_streak,
                    until.strftime("%H:%M"),
                )
        elif pnl > 0 and st.stop_streak_side == side:
            st.stop_streak = 0

    def _record_trade(self, pos: OpenPosition, pnl: float, reason: str) -> None:
        """Записать закрытую сделку в хранилище дашборда (статистика)."""
        try:
            self._trades.add_closed(
                robot=ROBOT_NAME,
                symbol=self.cfg.symbol,
                side=pos.side,
                entry_price=pos.entry_price,
                qty=pos.qty,
                pnl=pnl,
                exit_reason=reason,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("trade record: %s", exc)

    # ==================== kill-switch / день ====================

    def _kill_file_hit(self) -> bool:
        path = self.cfg.kill_switch_file
        if not path:
            return False
        return Path(path).exists()

    async def _kill_hit(self) -> bool:
        """Файл-флаг или просадка сессии → kill (стойкий, через state)."""
        st = self.store.state
        if st.kill:
            return True
        reason = ""
        if self._kill_file_hit():
            reason = f"файл {self.cfg.kill_switch_file}"
        elif should_kill(
            st.session_pnl,
            st.peak_session_pnl,
            self.cfg.deposit_usd,
            self.cfg.max_loss_usd,
            self.cfg.max_drawdown_pct,
        ):
            reason = (
                f"просадка сессии pnl={st.session_pnl:.2f} "
                f"peak={st.peak_session_pnl:.2f}"
            )
        if not reason:
            return False
        logger.error("kill-switch сработал: %s", reason)
        st.kill = True
        st.phase = PHASE_STOPPED
        await self.store.save()
        self._notify(f"trend: kill-switch — {reason}")
        return True

    async def _roll_day(self) -> None:
        """Смена суток UTC — обнулить дневные счётчики."""
        st = self.store.state
        today = _utc_day()
        if st.day == today:
            return
        st.day = today
        st.day_pnl = 0.0
        st.day_trades = 0
        st.stop_streak_side = ""
        st.stop_streak = 0
        st.lock_until = 0.0
        await self.store.save()

    # ==================== recover ====================

    async def recover(self) -> bool:
        """Сверить state с биржей (старт / WS-ресинк).

        Returns:
            True — сверка выполнена; False — биржа недоступна.
        """
        st = self.store.state
        try:
            ex = await self.client.get_position(self.cfg.symbol)
        except Exception as exc:  # noqa: BLE001
            logger.error("recover: позиция недоступна — %s", exc)
            return False

        if st.position is not None:
            if ex is None:
                pos = st.position
                pnl, exit_price = await self._closed_pnl_info(pos)
                reason = self._close_reason(pos, exit_price)
                logger.info("recover: позиция закрыта биржей (SL/TP): %s", reason)
                await self._finalize_close(pnl, reason)
                return True
            # сверить объём/цену (страховка) и вернуть серверный SL/TP
            st.position.qty = ex.size
            if ex.avg_price > 0:
                st.position.entry_price = ex.avg_price
            # сторона — по бирже: закрытие считается от неё (_exit)
            if ex.side in ("Buy", "Sell"):
                st.position.side = "long" if ex.side == "Buy" else "short"
            if st.position.soft_stop <= 0:
                p = self.strategy.params
                st.position.soft_stop = (
                    st.position.entry_price * (1.0 - p.stop_soft_pct)
                    if st.position.side == "long"
                    else st.position.entry_price * (1.0 + p.stop_soft_pct)
                )
            st.pending = None
            st.phase = PHASE_IN_POSITION
            await self.store.save()
            logger.info(
                "recover: позиция подтверждена %s qty=%s entry=%.4f",
                st.position.side,
                st.position.qty,
                st.position.entry_price,
            )
            if st.position.stop_loss is not None:
                try:
                    await self.client.set_stop_loss_take_profit(
                        self.cfg.symbol,
                        st.position.stop_loss,
                        st.position.take_profit or None,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error("recover: SL/TP не подтверждены: %s", exc)
                    self._notify(f"trend: recover — SL/TP не подтверждены: {exc}")
            return True

        if ex is not None:
            # позиция есть на бирже, в state нет — принимаем с её SL/TP
            side = "long" if ex.side == "Buy" else "short"
            p = self.strategy.params
            pos = self._new_position(
                ex.avg_price or ex.stop_loss or 0.0,
                ex.size,
                side,
                p.stop_floor_pct,
                p.take_pct,
            )
            if ex.stop_loss:
                pos.stop_loss = ex.stop_loss
            if ex.take_profit:
                pos.take_profit = ex.take_profit
            st.position = pos
            st.pending = None
            st.phase = PHASE_IN_POSITION
            await self.store.save()
            logger.warning(
                "recover: принята позиция без state %s qty=%s", side, ex.size
            )
            self._notify(f"trend: recover — принята позиция без state ({side})")
            await self._set_server_stop(pos.stop_loss or 0.0, pos.take_profit or 0.0)
            return True

        if st.pending is not None:
            try:
                orders = await self.client.get_open_orders(self.cfg.symbol)
            except Exception as exc:  # noqa: BLE001
                logger.error("recover: список заявок недоступен — %s", exc)
                return False
            if any(self._matches_order(row, st.pending) for row in orders):
                logger.info("recover: pending-лимитка жива")
                return True
            st.pending = None
            await self.store.save()
            logger.info("recover: pending-лимитка исчезла")

        try:
            await self.client.cancel_all_orders(self.cfg.symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("recover: cancel_all_orders: %s", exc)
        return True

    # ==================== служебное ====================

    async def _fetch_candles(self) -> list[Candle]:
        return await self.client.get_klines(
            self.cfg.symbol,
            interval=self.cfg.timeframe,
            limit=self.cfg.candles_warmup + 1,  # +1 — формирующаяся свеча
        )

    async def _fetch_htf(self) -> list[Candle] | None:
        """Закрытые свечи старшего ТФ (None — входное решение откладываем).

        Внутри часа набор закрытых HTF-свечей не меняется, поэтому кэш живёт
        до закрытия следующего бара: 1 запрос kline в час вместо 12.
        """
        if (
            self._htf_cache is not None
            and int(time.time() * 1000) < self._htf_cache_until_ms
        ):
            return list(self._htf_cache)
        try:
            candles = await self.client.get_klines(
                self.cfg.symbol,
                interval=self.cfg.htf_timeframe,
                limit=self.cfg.htf_candle_warmup + 1,  # +1 — формирующаяся
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("свечи %sм недоступны: %s", self.cfg.htf_timeframe, exc)
            return None
        closed = candles[:-1] if len(candles) > 1 else []
        if not closed:
            logger.warning("свечи %sм пусты — решение отложено", self.cfg.htf_timeframe)
            return None
        htf_ms = int(self.cfg.htf_timeframe) * 60_000
        self._htf_cache = closed
        # новый закрытый бар появится, когда закроется текущая формирующаяся
        self._htf_cache_until_ms = candles[-1].open_time + htf_ms + self._htf_jitter_ms
        return list(closed)

    async def _wait_position(self) -> Position | None:
        for _ in range(FILL_RETRIES):
            pos = await self.client.get_position(self.cfg.symbol)
            if pos is not None and pos.size > 0:
                return pos
            await asyncio.sleep(FILL_DELAY)
        return None

    async def _wait_no_position(self) -> bool:
        for _ in range(FILL_RETRIES):
            pos = await self.client.get_position(self.cfg.symbol)
            if pos is None or pos.size <= 0:
                return True
            await asyncio.sleep(FILL_DELAY)
        return False

    def _order_link_id(self) -> str:
        """Идемпотентный id: префикс + 16 hex (<= 36 символов Bybit)."""
        return f"{self.cfg.order_link_prefix}{secrets.token_hex(8)}"

    def _drain_queues(self) -> None:
        """Сбросить WS-очереди: проверки идём через REST (проще и надёжнее).

        Исключение — позиции: их события не выбрасываем, а читаем как
        мгновенный сигнал «позиция закрылась» (см. ``_track_position_events``).
        """
        self._track_position_events()
        queues: tuple[Any, ...] = (
            self.feed.prices,
            self.feed.order_events,
            self.feed.exec_events,
            self.feed.wallet_events,
        )
        for queue in queues:
            while not queue.empty():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

    def _notify(self, text: str) -> None:
        """Отправить сообщение фоном, не блокируя цикл."""
        if self.notifier is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("notify вне event loop: %s", text)
            return
        loop.create_task(self._safe_notify(text))

    async def _safe_notify(self, text: str) -> None:
        if self.notifier is None:
            return
        try:
            await self.notifier.notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.debug("notify: %s", exc)

    async def _on_shutdown(self) -> None:
        """Остановка: закрыть позицию по рынку и снять все заявки.

        Вызывается при любом выходе из run(): kill-switch, SIGTERM,
        исключение в цикле. Если позицию закрыть не удалось — SL/TP
        на бирже остаются, заявки НЕ снимаем (иначе снимем защиту).
        """
        st = self.store.state
        if st.position is not None:
            await self._exit("stop")
        if st.position is None:
            try:
                await self.client.cancel_all_orders(self.cfg.symbol)
                st.pending = None
            except Exception as exc:  # noqa: BLE001
                logger.warning("shutdown cancel_all: %s", exc)
        if st.kill:
            st.phase = PHASE_STOPPED
        elif st.position is None and st.phase == PHASE_IN_POSITION:
            st.phase = PHASE_IDLE
        await self.store.save()
        logger.info("order_flow остановлен (phase=%s)", st.phase)
