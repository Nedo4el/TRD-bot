"""GRID1: сеточный робот на 10 уровней, Bybit v5 linear.

Одна позиция one-way, лимитные ордера PostOnly, парные сделки
(BUY → SELL выше, SELL → BUY ниже). Режим: long / short / neutral.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.bybit_client import BybitClient
from core.config import PROJECT_ROOT
from robot_grid1.config import DIRECTION_MODES, GridConfig
from robot_grid1.jsonl_log import JsonlLogger
from robot_grid1.scan import find_volatile_symbol
from robot_grid1.strategy import (
    BUY,
    SELL,
    Ledger,
    auto_range,
    calc_grid_levels,
    counter_order,
    initial_orders,
    stop_triggered,
)

logger = logging.getLogger(__name__)


@dataclass
class GridOrder:
    """Ордер сетки, который бот держит на бирже (или в dry-run)."""

    side: str
    level_idx: int
    price: float
    qty: float
    order_id: str = ""
    link_id: str = ""


class GridBot:
    """Сеточный робот: уровни, лимитные ордера, парные сделки, защита."""

    def __init__(
        self,
        cfg: GridConfig,
        client: BybitClient,
        jsonl: JsonlLogger,
        notifier: Any = None,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self.jsonl = jsonl
        self.notifier = notifier
        self._symbol = cfg.symbol.upper()
        self._mode = cfg.direction_mode
        self._levels: list[float] = []
        self._orders: dict[tuple[str, int], GridOrder] = {}
        self._ledger = Ledger()
        self._lower = 0.0
        self._upper = 0.0
        self._price = 0.0
        self._stop = False
        self._halted = False
        self._round_trips = 0
        self._outside_since: float | None = None
        self._regrid_notified = False
        self._position_since: float | None = None
        self._seq = 0
        self._filters: Any = None
        self._day = self._utc_day(time.time())
        self._day_pnl = 0.0
        self._daily_halted = False

    # ---------------------------- Свойства ----------------------------

    @property
    def symbol(self) -> str:
        return self._symbol

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def levels(self) -> list[float]:
        return list(self._levels)

    @property
    def pending(self) -> list[GridOrder]:
        return list(self._orders.values())

    @property
    def ledger(self) -> Ledger:
        return self._ledger

    @property
    def bounds(self) -> tuple[float, float]:
        return self._lower, self._upper

    @property
    def halted(self) -> bool:
        return self._halted

    def stop(self) -> None:
        """Мягкая остановка цикла."""
        self._stop = True

    @staticmethod
    def _utc_day(ts: float) -> str:
        """Дата UTC в формате YYYY-MM-DD (сброс дневного лимита)."""
        return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")

    def _kill_switch_active(self) -> bool:
        """Есть ли файл ручной остановки."""
        return (
            bool(self.cfg.kill_switch_file)
            and Path(
                self.cfg.kill_switch_file,
            ).exists()
        )

    async def _notify(self, text: str) -> None:
        """Телеграм-уведомление (если настроено); ошибки не роняют бота."""
        if self.notifier is None:
            return
        try:
            await self.notifier.notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("GRID1: уведомление не отправлено: %s", exc)

    def _load_daily(self) -> None:
        """Восстановить дневной PnL из state-файла (если тот же день UTC)."""
        try:
            raw = json.loads(self._state_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict) or str(raw.get("day") or "") != self._day:
            return
        try:
            self._day_pnl = float(raw.get("daily_pnl") or 0.0)
        except (TypeError, ValueError):
            self._day_pnl = 0.0
        self._daily_halted = bool(raw.get("daily_halted") or False)

    def _roll_day(self) -> bool:
        """Смена суток UTC: сбросить дневной PnL и флаг стопа."""
        today = self._utc_day(time.time())
        if today == self._day:
            return False
        self._day = today
        self._day_pnl = 0.0
        self._daily_halted = False
        self._log("DAY_RESET", day=today)
        return True

    async def _check_daily_loss(self) -> bool:
        """Дневной лимит убытка достигнут? True — новые входы запрещены."""
        limit = self.cfg.daily_loss_limit
        if limit <= 0 or self._day_pnl > -limit:
            return False
        if not self._daily_halted:
            self._daily_halted = True
            self._log(
                "DAILY_LOSS_LIMIT",
                daily_pnl=round(self._day_pnl, 6),
                limit=limit,
            )
            logger.warning(
                "GRID1 %s дневной стоп: %.4f <= -%.4f",
                self._symbol,
                self._day_pnl,
                limit,
            )
            await self._notify(
                f"GRID1 {self._symbol}: дневной стоп "
                f"{self._day_pnl:+.3f}$ (лимит -{limit:g}$)",
            )
        return True

    # ---------------------------- Журнал ----------------------------

    def _log(self, event: str, **fields: Any) -> dict[str, Any]:
        """Записать событие с монетой и режимом."""
        payload = {"symbol": self._symbol, "mode": self._mode, **fields}
        record = self.jsonl.log(event, **payload)
        logger.debug("%s %s", event, fields)
        return record

    # ---------------------------- Подготовка ----------------------------

    async def prepare(self) -> None:
        """Символ, границы, уровни, стартовые ордера."""
        if self.cfg.time_sync:
            try:
                await self.client.sync_time()
            except Exception as exc:  # noqa: BLE001 - время не критично
                logger.warning("sync_time: %s", exc)

        self._symbol = await self._resolve_symbol()
        self._filters = await self.client.get_instrument_filters(self._symbol)
        self._price = await self._last_price()
        self._lower, self._upper = self._range(self._price)
        self._levels = calc_grid_levels(
            self._lower,
            self._upper,
            self.cfg.grid_levels,
        )

        if not self.cfg.dry_run:
            await self._prepare_live()

        self._log(
            "GRID_STARTED",
            price=round(self._price, 8),
            upper=round(self._upper, 8),
            lower=round(self._lower, 8),
            levels=len(self._levels),
            step_pct=self.cfg.grid_step_pct,
            total_investment=self.cfg.total_investment_usd,
            order_size_usd=round(self.cfg.order_size(self._mode), 4),
            dry_run=self.cfg.dry_run,
        )
        if self._spacing() < self.cfg.take_profit_pct:
            self._log(
                "WARNING",
                message="шаг сетки меньше TAKE_PROFIT_PCT — прибыль уровня ниже цели",
            )
        self._load_daily()
        if self._kill_switch_active():
            self._log("KILL_SWITCH", file=self.cfg.kill_switch_file)
        elif await self._check_daily_loss():
            # Дневной лимит уже исчерпан до старта — сетку не выставляем.
            pass
        else:
            await self.place_initial_orders()

    async def _resolve_symbol(self) -> str:
        """Символ из конфига или выбор сканом волатильности."""
        if self._symbol not in ("", "AUTO"):
            return self._symbol
        pick, picks = await find_volatile_symbol(self.client, self.cfg)
        self._log(
            "SYMBOL_SCAN",
            chosen=pick,
            checked=len(picks),
            min_atr_pct=self.cfg.min_atr_pct,
            max_atr_pct=self.cfg.max_atr_pct,
        )
        if pick is None:
            raise ValueError(
                "скан не нашёл монету в окне волатильности "
                f"{self.cfg.min_atr_pct}..{self.cfg.max_atr_pct}",
            )
        return pick

    def _range(self, price: float) -> tuple[float, float]:
        """Границы диапазона: из конфига или автоматически от цены."""
        if self.cfg.lower_price > 0 and self.cfg.upper_price > 0:
            return self.cfg.lower_price, self.cfg.upper_price
        return auto_range(
            price,
            self.cfg.grid_step_pct,
            self.cfg.grid_levels,
            self._mode,
        )

    def _spacing(self) -> float:
        """Шаг между уровнями в долях цены."""
        if len(self._levels) < 2 or not self._levels[0]:
            return 0.0
        return (self._levels[-1] - self._levels[0]) / self._levels[0]

    async def _prepare_live(self) -> None:
        """Живой режим: снять чужие ордера, выставить плечо и маржу."""
        try:
            await self.client.cancel_all_orders(self._symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cancel_all на старте: %s", exc)
        try:
            await self.client.switch_margin_mode(
                self._symbol,
                self.cfg.margin_mode,
                self.cfg.leverage,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("маржа не переключена: %s", exc)
        try:
            await self.client.set_leverage(self._symbol, self.cfg.leverage)
        except Exception as exc:  # noqa: BLE001
            logger.warning("плечо не выставлено: %s", exc)

    async def _last_price(self) -> float:
        return float(await self.client.get_price(self._symbol))

    # ---------------------------- Ордера ----------------------------

    async def _qty_for(self, price: float) -> float:
        """Объём ордера из ORDER_SIZE_USD с учётом шагов и минимумов биржи."""
        step = float(getattr(self._filters, "qty_step", 0.001) or 0.001)
        min_qty = float(getattr(self._filters, "min_qty", 0.0) or 0.0)
        min_notional = float(getattr(self._filters, "min_notional", 0.0) or 0.0)
        if price <= 0:
            return 0.0
        raw = self.cfg.order_size(self._mode) / price
        qty = math.floor(raw / step) * step
        qty = max(qty, min_qty)
        if min_notional > 0 and qty * price < min_notional:
            qty = math.ceil(min_notional / price / step) * step
        return round(qty, 12)

    async def _place(self, side: str, level_idx: int, price: float) -> None:
        """Выставить ордер уровня (повтор по тому же уровню игнорируется)."""
        key = (side, level_idx)
        if self._halted or key in self._orders:
            return
        if self._kill_switch_active():
            return
        if await self._check_daily_loss():
            await self._cancel_all()
            return
        qty = await self._qty_for(price)
        if qty <= 0:
            self._log("ERROR", message=f"нулевой объём {side} {price:.6g}")
            return
        self._seq += 1
        link = (
            f"grid-{self._symbol}-{self._mode}-{level_idx}-{side.lower()}-{self._seq}"
        )
        order_id = ""
        if not self.cfg.dry_run:
            try:
                resp = await self.client.place_order(
                    self._symbol,
                    side,
                    qty,
                    "Limit",
                    price,
                    post_only=self.cfg.post_only,
                    order_link_id=link,
                )
                order_id = str((resp.get("result") or {}).get("orderId") or "")
            except Exception as exc:  # noqa: BLE001
                self._log(
                    "ERROR",
                    message=f"ордер {side} {price:.6g} не выставлен: {exc}",
                )
                return
        self._orders[key] = GridOrder(side, level_idx, price, qty, order_id, link)
        self._log(
            "ORDER_PLACED",
            side=side,
            price=round(price, 8),
            qty=qty,
            level_idx=level_idx,
            order_id=order_id,
        )

    async def place_initial_orders(self) -> None:
        """Стартовая расстановка по текущему режиму."""
        for side, level_idx in initial_orders(
            self._mode,
            self._levels,
            self._price,
        ):
            await self._place(side, level_idx, self._levels[level_idx])

    async def _cancel(self, key: tuple[str, int]) -> None:
        """Снять ордер уровня (если он ещё висит)."""
        order = self._orders.pop(key, None)
        if order is None:
            return
        if order.order_id and not self.cfg.dry_run:
            try:
                await self.client.cancel_order(self._symbol, order.order_id)
            except Exception as exc:  # noqa: BLE001
                self._log(
                    "ERROR",
                    message=f"отмена {order.order_id} не удалась: {exc}",
                )

    async def _cancel_all(self) -> None:
        for key in list(self._orders):
            await self._cancel(key)

    async def _on_fill(
        self,
        key: tuple[str, int],
        price: float,
        qty: float | None = None,
        simulated: bool = False,
    ) -> None:
        """Исполнение ордера: учёт PnL и парный ордер."""
        order = self._orders.pop(key, None)
        if order is None:
            return
        filled_qty = order.qty if qty is None else qty
        avg_before = self._ledger.avg_price
        realized_before = self._ledger.realized_usd
        result = self._ledger.apply_fill(
            order.side,
            filled_qty,
            price,
            self.cfg.fee_pct,
        )
        self._day_pnl += self._ledger.realized_usd - realized_before
        fields: dict[str, Any] = {
            "side": order.side,
            "price": round(price, 8),
            "qty": filled_qty,
            "level_idx": order.level_idx,
            "order_id": order.order_id,
        }
        if simulated:
            fields["simulated"] = True
        self._log("ORDER_FILLED", **fields)

        if result.closed_qty > 0:
            self._round_trips += 1
            base = avg_before * result.closed_qty
            profit_pct = result.realized_usd / base if base else 0.0
            if result.closed_side == "long":
                buy_price, sell_price = avg_before, price
            else:
                buy_price, sell_price = price, avg_before
            self._log(
                "ROUND_TRIP_COMPLETED",
                buy_price=round(buy_price, 8),
                sell_price=round(sell_price, 8),
                qty=result.closed_qty,
                profit_pct=round(profit_pct, 6),
                profit_usd=round(result.realized_usd, 6),
            )

        if self._ledger.qty == 0:
            self._position_since = None
        elif self._position_since is None:
            self._position_since = time.time()

        counter = counter_order(
            order.side,
            order.level_idx,
            len(self._levels),
        )
        if counter is not None:
            await self._place(counter[0], counter[1], self._levels[counter[1]])

    # ---------------------------- Защита ----------------------------

    async def _check_stop(self, price: float) -> bool:
        """Пробой диапазона: закрыть всё и остановиться."""
        if not stop_triggered(
            self._mode,
            price,
            self._lower,
            self._upper,
            self.cfg.stop_loss_pct,
        ):
            return False
        boundary = self._lower if price <= self._lower else self._upper
        loss_pct = (price - boundary) / boundary * 100 if boundary else 0.0
        self._log(
            "STOP_LOSS_TRIGGERED",
            current_price=round(price, 8),
            boundary_price=round(boundary, 8),
            loss_pct=round(loss_pct, 2),
        )
        await self.close_all("stop_loss", halt=True, price=price)
        return True

    async def close_all(
        self,
        reason: str,
        halt: bool = False,
        price: float | None = None,
    ) -> float:
        """Снять ордера и закрыть нетто-позицию по рынку. Вернуть PnL."""
        await self._cancel_all()
        qty = abs(self._ledger.qty)
        realized = 0.0
        if qty > 0:
            current = price if price is not None else await self._last_price()
            side = SELL if self._ledger.qty > 0 else BUY
            if not self.cfg.dry_run:
                try:
                    await self.client.place_order(
                        self._symbol,
                        side,
                        qty,
                        "Market",
                        reduce_only=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._log(
                        "ERROR",
                        message=f"закрытие по рынку не удалось: {exc}",
                    )
                    return 0.0
            realized_before = self._ledger.realized_usd
            result = self._ledger.apply_fill(
                side,
                qty,
                current,
                self.cfg.fee_pct,
            )
            realized = result.realized_usd
            self._day_pnl += self._ledger.realized_usd - realized_before
            self._position_since = None
            self._log(
                "POSITION_CLOSED",
                side=side,
                price=round(current, 8),
                qty=qty,
                reason=reason,
                pnl_usd=round(realized, 6),
            )
        if halt:
            self._halted = True
        await self._save_state()
        return realized

    async def _check_max_hold(self, price: float, now: float) -> None:
        """Слишком долго висит позиция — закрыть и пересобрать сетку."""
        if self._ledger.qty == 0:
            self._position_since = None
            return
        if self._position_since is None:
            self._position_since = now
            return
        limit = self.cfg.max_hold_hours * 3600
        if limit > 0 and now - self._position_since >= limit:
            await self.close_all("max_hold", price=price)
            await self.place_initial_orders()

    async def _check_regrid(self, price: float, now: float) -> bool:
        """Пересчёт сетки, если цена надолго ушла за диапазон."""
        cfg = self.cfg
        outside = price > self._upper * (
            1 + cfg.regrid_out_pct
        ) or price < self._lower * (1 - cfg.regrid_out_pct)
        if not outside:
            self._outside_since = None
            self._regrid_notified = False
            return False
        if self._outside_since is None:
            self._outside_since = now
        if now - self._outside_since < cfg.regrid_after_hours * 3600:
            return False
        if self._ledger.qty != 0:
            if not self._regrid_notified:
                self._regrid_notified = True
                self._log(
                    "REGRID_SKIPPED",
                    message="цена вне диапазона, но позиция открыта",
                )
            return False

        old_upper, old_lower = self._upper, self._lower
        await self._cancel_all()
        self._lower, self._upper = auto_range(
            price,
            cfg.grid_step_pct,
            cfg.grid_levels,
            self._mode,
        )
        self._levels = calc_grid_levels(
            self._lower,
            self._upper,
            cfg.grid_levels,
        )
        self._outside_since = None
        self._regrid_notified = False
        await self.place_initial_orders()
        self._log(
            "REGRID",
            old_upper=round(old_upper, 8),
            old_lower=round(old_lower, 8),
            new_upper=round(self._upper, 8),
            new_lower=round(self._lower, 8),
            reason="price_outside",
        )
        await self._save_state()
        return True

    # ---------------------------- Режим ----------------------------

    async def switch_mode(
        self,
        mode: str,
        close_positions: bool | None = None,
    ) -> None:
        """Сменить направление на лету: отменить ордера, пересобрать сетку."""
        if mode not in DIRECTION_MODES:
            raise ValueError(f"режим должен быть одним из {DIRECTION_MODES}")
        if mode == self._mode:
            return
        old_mode = self._mode
        close = self.cfg.close_on_switch if close_positions is None else close_positions
        await self._cancel_all()
        closed = 0.0
        if close and self._ledger.qty != 0:
            closed = await self.close_all("mode_switch")

        self._mode = mode
        self._price = await self._last_price()
        self._lower, self._upper = self._range(self._price)
        self._levels = calc_grid_levels(
            self._lower,
            self._upper,
            self.cfg.grid_levels,
        )
        await self.place_initial_orders()
        self._log(
            "MODE_SWITCHED",
            old_mode=old_mode,
            new_mode=mode,
            positions_closed=round(closed, 6),
        )
        await self._save_state()

    async def _check_control(self) -> None:
        """Команда из дашборда: {"mode": "long", "close": true}."""
        path = self._control_path()
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        path.unlink(missing_ok=True)
        if not isinstance(payload, dict):
            return
        mode = str(payload.get("mode") or "").lower()
        if mode in DIRECTION_MODES and mode != self._mode:
            await self.switch_mode(
                mode,
                bool(payload.get("close", self.cfg.close_on_switch)),
            )

    # ---------------------------- Цикл ----------------------------

    async def run(self) -> None:
        """Главный цикл: подготовка и тики раз в POLL_SEC."""
        await self.prepare()
        while not self._stop and not self._halted:
            try:
                await self._tick()
            except Exception as exc:
                self._log("ERROR", message=f"тик: {exc}")
                logger.exception("тик GRID1")
            await asyncio.sleep(self.cfg.poll_sec)
        logger.info("GRID1 остановлен (halted=%s)", self._halted)

    async def _tick(self) -> None:
        price = await self._last_price()
        self._price = price
        now = time.time()
        day_reset = self._roll_day()

        if self._kill_switch_active():
            self._log("KILL_SWITCH", file=self.cfg.kill_switch_file)
            await self.close_all("kill_switch", halt=True, price=price)
            return
        if await self._check_stop(price):
            return
        await self._check_control()
        daily_blocked = await self._check_daily_loss()
        if daily_blocked:
            await self._cancel_all()
        elif day_reset and self._ledger.qty == 0 and not self._orders:
            await self.place_initial_orders()
        if not daily_blocked:
            if self.cfg.dry_run:
                await self._simulate(price)
            else:
                await self._reconcile()
        await self._check_max_hold(price, now)
        if not daily_blocked:
            await self._check_regrid(price, now)
        await self._save_state()

    async def _simulate(self, price: float) -> None:
        """DRY_RUN: лимитка исполняется, когда цена дошла до её цены."""
        for key, order in list(self._orders.items()):
            hit = price <= order.price if order.side == BUY else price >= order.price
            if hit:
                await self._on_fill(key, order.price, simulated=True)

    async def _reconcile(self) -> None:
        """Живой режим: сверить локальные ордера с биржей."""
        try:
            open_orders = await self.client.get_open_orders(self._symbol)
        except Exception as exc:  # noqa: BLE001
            self._log("ERROR", message=f"открытые ордера: {exc}")
            return
        alive = {str(row.get("orderId") or "") for row in open_orders}
        for key, order in list(self._orders.items()):
            if not order.order_id or order.order_id in alive:
                continue
            row = await self.client.get_order(self._symbol, order.order_id)
            if row is None:
                continue
            status = str(row.get("orderStatus") or "")
            if status in ("Filled", "PartiallyFilled", "PartiallyFilledCanceled"):
                price = float(row.get("avgPrice") or 0) or order.price
                qty = float(row.get("cumExecQty") or 0) or order.qty
                await self._on_fill(key, price, qty=qty)
            elif status in ("Cancelled", "Rejected", "Deactivated"):
                self._orders.pop(key, None)

    # ---------------------------- Состояние ----------------------------

    def _state_path(self) -> Path:
        path = Path(self.cfg.state_file)
        return path if path.is_absolute() else PROJECT_ROOT / path

    def _control_path(self) -> Path:
        path = Path(self.cfg.control_file)
        return path if path.is_absolute() else PROJECT_ROOT / path

    def state_dict(self) -> dict[str, Any]:
        """Снимок для state-файла и дашборда."""
        pending = [
            {
                "side": order.side,
                "level_idx": order.level_idx,
                "price": round(order.price, 10),
                "qty": order.qty,
                "order_id": order.order_id,
            }
            for order in sorted(
                self._orders.values(),
                key=lambda item: item.price,
                reverse=True,
            )
        ]
        return {
            "symbol": self._symbol,
            "mode": self._mode,
            "lower": round(self._lower, 10),
            "upper": round(self._upper, 10),
            "levels": [round(level, 10) for level in self._levels],
            "price": self._price,
            "order_size_usd": round(self.cfg.order_size(self._mode), 4),
            "total_investment_usd": self.cfg.total_investment_usd,
            "stop_loss_pct": self.cfg.stop_loss_pct,
            "close_on_switch": self.cfg.close_on_switch,
            "dry_run": self.cfg.dry_run,
            "halted": self._halted,
            "day": self._day,
            "daily_pnl": round(self._day_pnl, 6),
            "daily_halted": self._daily_halted,
            "daily_loss_limit": self.cfg.daily_loss_limit,
            "pending": pending,
            "ledger": asdict(self._ledger),
            "stats": {"round_trips": self._round_trips},
            "updated_at": datetime.now(UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
        }

    async def _save_state(self) -> None:
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            tmp.write_text(
                json.dumps(self.state_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(path)
        except OSError as exc:
            logger.warning("state не сохранён: %s", exc)
