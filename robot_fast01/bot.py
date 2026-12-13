"""Fast01: скальпер 1m на альтах — главный цикл и исполнение ордеров.

Один экземпляр = один аккаунт, одна позиция в моменте (MAX_CONCURRENT=1).
Вход — market, выход — reduce-only (тейк — лимит, стоп/трейлинг — market).
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from core.bybit_client import BybitClient
from core.config import PROJECT_ROOT
from core.logger import get_logger
from core.notifier import Notifier
from core.utils import read_json_file
from robot_fast01 import strategy as st
from robot_fast01.config import Fast01Config
from robot_fast01.jsonl_log import JsonlLogger

logger = get_logger(__name__)

# Сколько ждать филла лимитного тейка перед фолбэком в market
TAKE_FILL_WAIT_SEC = 1.0
# Как часто обновлять equity с биржи (сек)
EQUITY_REFRESH_SEC = 60.0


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


def _utc_day(ts: float) -> str:
    """Дата UTC в формате YYYY-MM-DD (сброс дневных счётчиков)."""
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")


class ScalperBot:
    """Скальпер 1m: EMA + RSI + импульс, тейк 1%, трейлинг 0.3%."""

    def __init__(
        self,
        cfg: Fast01Config,
        client: BybitClient,
        jsonl: JsonlLogger | None = None,
        notifier: Notifier | None = None,
        clock: Any = time.time,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self.jsonl = jsonl or JsonlLogger(cfg.jsonl_file)
        self.notifier = notifier
        self._clock = clock
        self._position: st.Position | None = None
        self._state = BotState()
        self._stop_event = asyncio.Event()
        self._equity = 0.0
        self._equity_at = 0.0
        self._exchange_stop = 0.0  # уровень страховочного стопа на бирже
        self._klines: dict[str, tuple[int, pd.DataFrame]] = {}
        self._last_entry_candle: dict[str, int] = {}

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
        self.jsonl.log(event, **fields)
        if event in ("SIGNAL", "POSITION_OPENED", "POSITION_CLOSED", "ERROR"):
            logger.info("%s %s", event, fields)

    async def _notify(self, text: str) -> None:
        """Телеграм-уведомление (если настроено); ошибки не роняют бота."""
        if self.notifier is None:
            return
        try:
            await self.notifier.notify(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("уведомление не отправлено: %s", exc)

    def _tf_ms(self) -> int:
        """Длительность таймфрейма сигнала в миллисекундах."""
        tf = self.cfg.signal_tf.strip().upper()
        if tf.isdigit():
            return int(tf) * 60_000
        raise ValueError(f"неподдерживаемый SIGNAL_TF: {self.cfg.signal_tf}")

    # ============================== Данные ==============================

    async def fetch_klines(
        self,
        symbol: str,
        tf: str | None = None,
        limit: int | None = None,
    ) -> pd.DataFrame:
        """Загрузить свечи и вернуть DataFrame от старых к новым."""
        candles = await self.client.get_klines(
            symbol,
            interval=tf or self.cfg.signal_tf,
            limit=limit or self.cfg.kline_limit,
        )
        rows = [
            {
                "open_time": c.open_time,
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
            }
            for c in candles
        ]
        if not rows:
            return pd.DataFrame(
                columns=["open_time", "open", "high", "low", "close", "volume"],
            )
        df = pd.DataFrame(rows)
        return (
            df.drop_duplicates("open_time")
            .sort_values("open_time")
            .reset_index(drop=True)
        )

    def calc_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        """Добавить EMA/RSI/ATR к свечам."""
        return st.calc_indicators(df, self.cfg)

    def _closed_candles(self, df: pd.DataFrame, now: float) -> pd.DataFrame:
        """Убрать ещё не закрытую свечу — сигналы не перерисовываются."""
        if df.empty:
            return df
        last_open = int(df["open_time"].iloc[-1])
        if last_open + self._tf_ms() > int(now * 1000):
            return df.iloc[:-1].reset_index(drop=True)
        return df

    async def _klines_for(self, symbol: str, now: float) -> pd.DataFrame:
        """Свечи символа с кэшем на один закрытый бар (экономия REST)."""
        bucket = int(now // (self._tf_ms() / 1000)) * self._tf_ms() - self._tf_ms()
        cached = self._klines.get(symbol)
        if cached is not None and cached[0] == bucket:
            return cached[1]
        df = await self.fetch_klines(symbol)
        df = self._closed_candles(df, now)
        key = int(df["open_time"].iloc[-1]) if not df.empty else bucket
        self._klines[symbol] = (key, df)
        return df

    # ============================== Фильтры ==============================

    @staticmethod
    def _spread_pct(ticker: dict[str, Any]) -> float:
        """(ask - bid) / mid; NaN, если стакан пустой."""
        bid = float(ticker.get("bid1Price") or 0)
        ask = float(ticker.get("ask1Price") or 0)
        mid = (bid + ask) / 2
        if mid <= 0:
            return math.nan
        return (ask - bid) / mid

    async def check_filters(
        self,
        symbol: str,
        df: pd.DataFrame,
        ticker: dict[str, Any],
    ) -> str | None:
        """Проверить фильтры монеты. None — можно входить, иначе причина."""
        close = float(df["close"].iloc[-1])
        volume_usd = float(df["volume"].iloc[-1]) * close
        reason = st.filter_reason(
            self.cfg,
            df,
            spread_pct=self._spread_pct(ticker),
            volume_usd=volume_usd,
            turnover_24h=float(ticker.get("turnover24h") or 0),
            symbol=symbol,
        )
        if reason is not None:
            self._log(
                "FILTER_SKIP",
                symbol=symbol,
                reason=reason,
                atr_pct=round(float(df["atr_pct"].iloc[-1]), 6),
                spread_pct=round(self._spread_pct(ticker), 6),
                volume_usd=round(volume_usd, 2),
            )
        return reason

    def generate_signal(self, symbol: str, df: pd.DataFrame) -> str | None:
        """Сигнал по последней закрытой свече (с записью в JSONL)."""
        side = st.generate_signal(self.cfg, df)
        if side is None:
            return None
        row = df.iloc[-1]
        self._log(
            "SIGNAL",
            symbol=symbol,
            side=side,
            ema_fast=round(float(row["ema_fast"]), 8),
            ema_slow=round(float(row["ema_slow"]), 8),
            rsi=round(float(row["rsi"]), 2),
            atr_pct=round(float(row["atr_pct"]), 6),
            reason="ema_rsi_momentum",
        )
        return side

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
            if self.cfg.dry_run:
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
        return f"f01-{tag}-{uuid.uuid4().hex[:16]}"

    async def open_position(
        self,
        symbol: str,
        side: str,
        price: float,
        opened_at: float | None = None,
    ) -> st.Position | None:
        """Открыть позицию market-ордером и поставить страховочный стоп."""
        if not self.can_open() or price <= 0:
            return None
        try:
            filters = await self.client.get_instrument_filters(symbol)
        except Exception as exc:  # noqa: BLE001
            self._log("ERROR", symbol=symbol, message=f"фильтры: {exc}")
            return None
        qty = st.calc_qty(
            self.cfg,
            price,
            await self.equity(),
            qty_step=filters.qty_step,
            min_qty=filters.min_qty,
            min_notional=filters.min_notional,
        )
        if qty <= 0:
            self._log(
                "FILTER_SKIP",
                symbol=symbol,
                reason=st.SIZE,
                price=price,
                min_notional=filters.min_notional,
            )
            return None

        order_side = "Buy" if side == st.LONG else "Sell"
        if not self.cfg.dry_run:
            try:
                await self.client.place_order(
                    symbol,
                    order_side,
                    qty,
                    "Market",
                    order_link_id=self._order_link_id("ent"),
                )
            except Exception as exc:  # noqa: BLE001
                self._log("ERROR", symbol=symbol, message=f"вход: {exc}")
                return None

        position = st.make_position(
            self.cfg,
            symbol,
            side,
            price,
            qty,
            opened_at if opened_at is not None else self._clock(),
        )
        if not self.cfg.dry_run:
            await self._place_safety_stop(position)
        self._position = position
        self._log(
            "POSITION_OPENED",
            symbol=symbol,
            side=side,
            entry=price,
            qty=qty,
            stop=round(position.stop_price, 8),
            take=round(position.take_price, 8),
            dry_run=self.cfg.dry_run,
        )
        await self._notify(
            f"📈 Fast01 OPEN {symbol} {side} qty={qty:g} @ {price:g}",
        )
        await self._save_state()
        return position

    async def _place_safety_stop(self, position: st.Position) -> None:
        """Серверный stop-market reduce-only — защита, если процесс упал."""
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

    async def _move_safety_stop(self, position: st.Position) -> None:
        """Переставить страховочный стоп на уровень трейлинга."""
        target = position.trail_stop
        if target <= 0 or self.cfg.dry_run:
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

    async def manage_position(self, position: st.Position, price: float) -> str | None:
        """Проверить стоп/тейк/трейлинг и закрыть позицию при срабатывании."""
        was_trailing = position.trail_active
        action = st.update_position(position, price, self.cfg)
        if position.trail_active and not was_trailing:
            self._log(
                "TRAIL_ACTIVATED",
                symbol=position.symbol,
                trail_stop=round(position.trail_stop, 8),
                max_price=round(position.peak, 8),
            )
        if position.trail_active:
            await self._move_safety_stop(position)
        if action is not None:
            await self.close_position(position, action, price)
        return action

    async def close_position(
        self,
        position: st.Position,
        reason: str,
        price: float,
    ) -> None:
        """Закрыть позицию reduce-only и обновить счётчики/состояние."""
        if self._position is not position:
            return
        exit_price = price
        if not self.cfg.dry_run:
            order_side = "Sell" if position.side == st.LONG else "Buy"
            try:
                if reason == "take":
                    await self.client.place_order(
                        position.symbol,
                        order_side,
                        position.qty,
                        "Limit",
                        price=position.take_price,
                        reduce_only=True,
                        order_link_id=self._order_link_id("tp"),
                    )
                    await asyncio.sleep(TAKE_FILL_WAIT_SEC)
                    left = await self.client.get_position(position.symbol)
                    if left is not None and left.size > 0:
                        # лимит не исполнился (цена откатила) — market
                        await self.client.place_order(
                            position.symbol,
                            order_side,
                            position.qty,
                            "Market",
                            reduce_only=True,
                            order_link_id=self._order_link_id("mk"),
                        )
                else:
                    await self.client.place_order(
                        position.symbol,
                        order_side,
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
                return
            await self._cancel_safety_stop(position)

        pnl_usd = st.pnl_usd(position, exit_price)
        pnl_percent = st.pnl_pct(position, exit_price) * 100
        now = self._clock()
        self._state.trades_today += 1
        self._state.daily_pnl += pnl_usd
        self._state.cooldown_until[position.symbol] = now + self.cfg.cooldown_sec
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
        )
        await self._notify(
            f"📉 Fast01 CLOSE {position.symbol} {reason} "
            f"pnl={pnl_usd:+.3f}$ ({pnl_percent:+.2f}%)",
        )
        await self._save_state()

    async def _cancel_safety_stop(self, position: st.Position) -> None:
        """Снять страховочный стоп после закрытия позиции."""
        if not position.stop_order_id:
            return
        try:
            await self.client.cancel_order(position.symbol, position.stop_order_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("стоп %s не отменён: %s", position.symbol, exc)
        position.stop_order_id = ""

    # ============================ Предохранители ============================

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
        logger.warning("Fast01 остановлен: %s", reason)

    async def _refresh_equity(self, now: float) -> None:
        """Обновить equity и пик просадки (не чаще EQUITY_REFRESH_SEC)."""
        if self.cfg.dry_run:
            return
        if now - self._equity_at < EQUITY_REFRESH_SEC and self._equity > 0:
            return
        try:
            self._equity = await self.client.get_balance()
            self._equity_at = now
        except Exception as exc:  # noqa: BLE001
            logger.warning("equity: %s", exc)
            return
        self._state.equity_peak = max(self._state.equity_peak, self._equity)

    def _guards_block(self, now: float) -> bool:
        """Проверить дневные лимиты. True — торговать нельзя."""
        if self._state.daily_pnl <= -self.cfg.daily_loss_limit:
            self._halt("daily_loss")
            return True
        if self._state.trades_today >= self.cfg.max_trades_per_day:
            self._halt("max_trades")
            return True
        peak = self._state.equity_peak
        if peak > 0 and self._equity > 0:
            drawdown = (peak - self._equity) / peak
            if drawdown >= self.cfg.max_drawdown_pct:
                self._halt("drawdown")
                return True
        return self._state.halted

    def _cooldown_left(self, symbol: str, now: float) -> float:
        """Сколько секунд ещё нельзя входить по символу."""
        until = self._state.cooldown_until.get(symbol, 0.0)
        return max(0.0, until - now)

    # ============================== Цикл ==============================

    async def run(self) -> None:
        """Главный цикл: раз в POLL_SEC проверять позицию и сигналы."""
        await self.recover()
        self._log(
            "START",
            symbols=self.cfg.symbol_list,
            dry_run=self.cfg.dry_run,
            testnet=self.cfg.testnet,
        )
        logger.info(
            "Fast01 запущен: %s dry_run=%s",
            ", ".join(self.cfg.symbol_list),
            self.cfg.dry_run,
        )
        while not self._stop_event.is_set():
            try:
                await self._tick()
            except Exception as exc:
                self._log("ERROR", message=f"цикл: {exc}")
                logger.exception("цикл Fast01 упал")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.cfg.poll_sec,
                )
            except TimeoutError:
                pass
        await self._save_state()
        logger.info("Fast01 остановлен")

    async def _tick(self) -> None:
        """Один проход главного цикла."""
        now = self._clock()
        self._roll_day(now)
        await self._refresh_equity(now)
        blocked = self._guards_block(now)

        if self._position is not None:
            if blocked:
                price = await self._last_price(self._position.symbol)
                if price > 0:
                    await self.close_position(self._position, "guard", price)
                return
            await self._manage_open()
            return

        if blocked:
            return
        for symbol in self.cfg.symbol_list:
            if self._stop_event.is_set():
                return
            if await self._try_symbol(symbol, now):
                return

    async def _last_price(self, symbol: str) -> float:
        """Последняя цена по тикеру (0.0 — не удалось)."""
        try:
            ticker = await self.client.get_ticker(symbol)
        except Exception as exc:  # noqa: BLE001
            self._log("ERROR", symbol=symbol, message=f"тикер: {exc}")
            return 0.0
        return float(ticker.get("lastPrice") or 0)

    async def _manage_open(self) -> None:
        """Вести открытую позицию по текущей цене."""
        position = self._position
        if position is None:
            return
        price = await self._last_price(position.symbol)
        if price <= 0:
            return
        await self.manage_position(position, price)

    async def _try_symbol(self, symbol: str, now: float) -> bool:
        """Полный цикл проверки символа. True — позиция открыта."""
        left = self._cooldown_left(symbol, now)
        if left > 0:
            self._log(
                "FILTER_SKIP",
                symbol=symbol,
                reason="cooldown",
                left_sec=round(left, 1),
            )
            return False
        try:
            ticker = await self.client.get_ticker(symbol)
            df = await self._klines_for(symbol, now)
        except Exception as exc:  # noqa: BLE001
            self._log("ERROR", symbol=symbol, message=str(exc))
            return False
        if (
            len(df)
            < max(self.cfg.ema_slow, self.cfg.rsi_period, self.cfg.atr_period) + 2
        ):
            return False
        price = float(ticker.get("lastPrice") or 0)
        if price <= 0:
            return False
        df = self.calc_indicators(df)
        if await self.check_filters(symbol, df, ticker) is not None:
            return False
        candle = int(df["open_time"].iloc[-1])
        if self._last_entry_candle.get(symbol) == candle:
            return False  # на этой свече уже входили
        side = self.generate_signal(symbol, df)
        if side is None:
            return False
        position = await self.open_position(symbol, side, price, now)
        if position is None:
            return False
        self._last_entry_candle[symbol] = candle
        return True

    # ============================ Восстановление ============================

    async def recover(self) -> None:
        """Сверить состояние с биржей и поднять сохранённую позицию.

        Live: позиция на бирже без записи в state подхватывается (вход =
        avgPrice), запись без позиции на бирже удаляется. Dry-run: только
        локальный state.
        """
        self._load_state()
        if self.cfg.dry_run:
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
            elif (live.side == "Buy") != (self._position.side == st.LONG):
                self._log("RECOVER", action="resync", symbol=self._position.symbol)
                self._position.side = st.LONG if live.side == "Buy" else st.SHORT
            return
        for symbol, live in open_now.items():
            side = st.LONG if live.side == "Buy" else st.SHORT
            self._position = st.make_position(
                self.cfg,
                symbol,
                side,
                live.avg_price,
                live.size,
                self._clock(),
            )
            self._log("RECOVER", action="adopt", symbol=symbol, side=side)

    # ============================== State ==============================

    def _state_path(self) -> Any:
        """Путь к файлу состояния."""
        path = PROJECT_ROOT / self.cfg.state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    async def _save_state(self) -> None:
        """Сохранить счётчики и открытую позицию (атомарно)."""
        data = asdict(self._state)
        payload = {
            "state": data,
            "position": asdict(self._position) if self._position else None,
        }
        path = self._state_path()
        tmp = path.with_suffix(".tmp")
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
                self._position = st.Position(**saved)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("state не прочитан: %s", exc)
