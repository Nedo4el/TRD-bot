"""OrderbookScanner: детектор спуфинга по стакану Bybit v5 WebSocket.

Логика:
1. Ведём локальный стакан (snapshot + delta) и считаем нотционал.
2. Крупный ордер — его нотционал > LARGE_ORDER_PCT от всего стакана.
3. Следим за временем жизни и подходом цены (PROXIMITY_PCT).
4. Если крупный ордер исчез, простояв >= MIN_LIFETIME_SEC, и цена подошла
   к нему в пределах PROXIMITY_PCT не раньше чем CANCEL_WINDOW_SEC назад →
   SPOOFING_DETECTED: «стена была ложной».
5. Действие: bid-стена (поддержка) исчезла → bearish_continuation,
   ask-стена (сопротивление) исчезла → bullish_continuation.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from core.jsonl_log import JsonlLogger
from core.utils import exponential_backoff
from scanner_orderbook.config import OrderbookConfig

logger = logging.getLogger(__name__)

SIGNAL_TYPE = "SPOOFING_DETECTED"
SIDE_BID = "bid"
SIDE_ASK = "ask"
ACTION_BEARISH = "bearish_continuation"
ACTION_BULLISH = "bullish_continuation"


def _iso_utc(ts: float) -> str:
    """Timestamp → ISO-8601 UTC с секундами и Z."""
    return (
        datetime.fromtimestamp(ts, tz=UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


@dataclass
class LargeOrder:
    """Отслеживаемый крупный лимитный ордер."""

    symbol: str
    side: str  # "bid" | "ask"
    price: float
    qty: float
    first_seen: float
    last_seen: float
    near_since: float | None = None
    peak_qty: float = 0.0


@dataclass
class SpoofingSignal:
    """Сигнал SPOOFING_DETECTED (формат из ТЗ)."""

    ts: str
    symbol: str
    side: str
    price: float
    qty: float
    lifetime_sec: float
    distance_to_price_pct: float
    action: str
    type: str = SIGNAL_TYPE

    def to_dict(self) -> dict[str, Any]:
        """Словарь в порядке полей ТЗ (готов для JSON)."""
        return {
            "ts": self.ts,
            "symbol": self.symbol,
            "type": self.type,
            "side": self.side,
            "price": self.price,
            "qty": self.qty,
            "lifetime_sec": self.lifetime_sec,
            "distance_to_price_pct": self.distance_to_price_pct,
            "action": self.action,
        }


class _SymbolBook:
    """Локальный стакан одного символа и трекер крупных ордеров."""

    def __init__(self) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.tracked: dict[tuple[str, float], LargeOrder] = {}
        self.mid: float = 0.0
        self.last_update: float = 0.0

    def _best_bid(self) -> float:
        return max(self.bids) if self.bids else 0.0

    def _best_ask(self) -> float:
        return min(self.asks) if self.asks else 0.0

    def calc_mid(self) -> float:
        """Середина между лучшим bid и лучшим ask (или одна сторона)."""
        best_bid = self._best_bid()
        best_ask = self._best_ask()
        if best_bid > 0 and best_ask > 0:
            return (best_bid + best_ask) / 2.0
        return best_bid or best_ask

    def total_notional(self) -> float:
        """Суммарный видимый нотционал обеих сторон стакана."""
        total = sum(price * qty for price, qty in self.bids.items())
        total += sum(price * qty for price, qty in self.asks.items())
        return total

    def large_levels(self, threshold: float) -> dict[tuple[str, float], float]:
        """Уровни, чей нотционал > threshold от всего стакана."""
        total = self.total_notional()
        if total <= 0:
            return {}
        result: dict[tuple[str, float], float] = {}
        for side, levels in ((SIDE_BID, self.bids), (SIDE_ASK, self.asks)):
            for price, qty in levels.items():
                if price * qty / total > threshold:
                    result[(side, price)] = qty
        return result


def _default_ws_factory(cfg: OrderbookConfig) -> Any:
    """Собрать pybit WebSocket (вынесено для подмены в тестах)."""
    from pybit.unified_trading import WebSocket

    return WebSocket(channel_type=cfg.category, testnet=cfg.testnet)


class OrderbookScanner:
    """Сканер спуфинга стакана (Bybit v5 WS orderbook)."""

    def __init__(
        self,
        cfg: OrderbookConfig,
        *,
        clock: Callable[[], float] = time.time,
        jsonl: JsonlLogger | None = None,
        ws_factory: Callable[[OrderbookConfig], Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self.jsonl = jsonl or JsonlLogger(cfg.log_file, clock=clock)
        self._books: dict[str, _SymbolBook] = {}
        self._subscribed: list[str] = []
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws: Any = None
        self._ws_factory = ws_factory or _default_ws_factory

    # ============================== Подписка ==============================

    def subscribe_orderbook(self, symbol: str) -> None:
        """Подписать символ: завести стакан и добавить в список WS."""
        name = symbol.strip().upper()
        with self._lock:
            if name not in self._subscribed:
                self._subscribed.append(name)
            self._books.setdefault(name, _SymbolBook())

    # ============================== Обработка ==============================

    def _book(self, symbol: str) -> _SymbolBook:
        name = symbol.strip().upper()
        book = self._books.get(name)
        if book is None:
            book = _SymbolBook()
            self._books[name] = book
        return book

    @staticmethod
    def _symbol_from_message(data: dict[str, Any], symbol: str | None) -> str:
        """Определить символ: аргумент → data.s → topic (orderbook.50.SOLUSDT)."""
        if symbol:
            return symbol.strip().upper()
        row = data.get("data")
        if isinstance(row, dict) and row.get("s"):
            return str(row["s"]).strip().upper()
        topic = str(data.get("topic") or "")
        if topic:
            return topic.split(".")[-1].strip().upper()
        return ""

    def on_orderbook_update(
        self,
        data: dict[str, Any],
        symbol: str | None = None,
    ) -> list[SpoofingSignal]:
        """Обработать snapshot/delta стакана и вернуть найденные сигналы."""
        name = self._symbol_from_message(data, symbol)
        if not name:
            return []
        row = data.get("data")
        if not isinstance(row, dict):
            row = data
        msg_type = str(data.get("type") or "snapshot").lower()
        now = self._clock()
        signals: list[SpoofingSignal] = []
        with self._lock:
            book = self._book(name)
            book.last_update = now
            if msg_type == "snapshot":
                book.bids = {
                    float(price): float(qty)
                    for price, qty in row.get("b") or []
                    if float(qty) > 0
                }
                book.asks = {
                    float(price): float(qty)
                    for price, qty in row.get("a") or []
                    if float(qty) > 0
                }
                # Полный снапшот — синхронизация без трактовки пропажи как спуфинга
                book.tracked = {}
            else:
                for price, qty in row.get("b") or []:
                    value = float(qty)
                    if value <= 0:
                        book.bids.pop(float(price), None)
                    else:
                        book.bids[float(price)] = value
                for price, qty in row.get("a") or []:
                    value = float(qty)
                    if value <= 0:
                        book.asks.pop(float(price), None)
                    else:
                        book.asks[float(price)] = value
            book.mid = book.calc_mid()
            if book.mid > 0:
                self._update_proximity(book, now)
                signals = self._reconcile(book, name, now)
        self._emit_signals(signals)
        return signals

    def _update_proximity(self, book: _SymbolBook, now: float) -> None:
        """Обновить near_since: цена вошла в близость к крупному ордеру."""
        proximity = self.cfg.proximity_pct
        for order in book.tracked.values():
            distance = abs(book.mid - order.price) / book.mid
            if distance <= proximity:
                if order.near_since is None:
                    order.near_since = now
            else:
                order.near_since = None

    def _reconcile(
        self,
        book: _SymbolBook,
        symbol: str,
        now: float,
    ) -> list[SpoofingSignal]:
        """Сверить крупные ордера стакана с трекером и поймать пропажи."""
        current = book.large_levels(self.cfg.large_order_pct)
        signals: list[SpoofingSignal] = []

        for key in list(book.tracked):
            if key in current:
                continue
            order = book.tracked.pop(key)
            side, price = key
            levels = book.bids if side == SIDE_BID else book.asks
            if levels.get(price, 0.0) > 0:
                # Уровень уменьшился, но не исчез — это не отмена стены
                continue
            signal = self.detect_spoofing(order, book.mid, now=now)
            if signal is not None:
                signals.append(signal)

        for (side, price), qty in current.items():
            key = (side, price)
            order = book.tracked.get(key)
            if order is None:
                distance = (
                    abs(book.mid - price) / book.mid if book.mid > 0 else 1.0
                )
                order = LargeOrder(
                    symbol=symbol,
                    side=side,
                    price=price,
                    qty=qty,
                    first_seen=now,
                    last_seen=now,
                    near_since=now if distance <= self.cfg.proximity_pct else None,
                    peak_qty=qty,
                )
                book.tracked[key] = order
            else:
                order.qty = qty
                order.last_seen = now
                order.peak_qty = max(order.peak_qty, qty)
        return signals

    def track_large_orders(self, symbol: str) -> list[LargeOrder]:
        """Пересчитать крупные ордера символа (и вернуть текущий трекер)."""
        name = symbol.strip().upper()
        now = self._clock()
        with self._lock:
            book = self._book(name)
            book.mid = book.calc_mid()
            if book.mid > 0:
                self._update_proximity(book, now)
                signals = self._reconcile(book, name, now)
            else:
                signals = []
            tracked = list(book.tracked.values())
        self._emit_signals(signals)
        return tracked

    def _emit_signals(self, signals: list[SpoofingSignal]) -> None:
        """Записать сигналы в JSONL и лог."""
        for signal in signals:
            fields = signal.to_dict()
            fields.pop("ts", None)
            self.jsonl.log("SPOOFING_DETECTED", **fields)
            logger.info(
                "SPOOFING_DETECTED %s %s @ %.8g qty=%.8g life=%.1fс dist=%.3f%% %s",
                signal.symbol,
                signal.side,
                signal.price,
                signal.qty,
                signal.lifetime_sec,
                signal.distance_to_price_pct,
                signal.action,
            )

    # ============================== Сигнал ==============================

    def detect_spoofing(
        self,
        order: LargeOrder,
        current_price: float,
        *,
        now: float | None = None,
    ) -> SpoofingSignal | None:
        """Проверить, был ли исчезнувший крупный ордер спуфом.

        Args:
            order: исчезнувший крупный ордер.
            current_price: текущая цена (середина стакана).
            now: время проверки (по умолчанию clock()).
        """
        if current_price <= 0 or order.price <= 0:
            return None
        moment = self._clock() if now is None else now
        lifetime = moment - order.first_seen
        if lifetime < self.cfg.min_lifetime_sec:
            return None
        distance = abs(current_price - order.price) / current_price
        if distance > self.cfg.proximity_pct:
            return None
        if order.near_since is None:
            return None
        if moment - order.near_since > self.cfg.cancel_window_sec:
            return None
        # Если цена уже дошла до ордера и прошла его — это исполнение,
        # а не отмена (реальная поддержка/сопротивление).
        if order.side == SIDE_BID and current_price <= order.price:
            return None
        if order.side == SIDE_ASK and current_price >= order.price:
            return None
        action = (
            ACTION_BEARISH if order.side == SIDE_BID else ACTION_BULLISH
        )
        return SpoofingSignal(
            ts=_iso_utc(moment),
            symbol=order.symbol,
            side=order.side,
            price=order.price,
            qty=round(order.qty, 12),
            lifetime_sec=round(lifetime, 3),
            distance_to_price_pct=round(distance * 100.0, 4),
            action=action,
        )

    # ============================== Websocket ==============================

    def stop(self) -> None:
        """Остановить WS и цикл."""
        self._stop.set()

    def _ws_loop(self) -> None:
        """Подключение к Bybit WS с переподключением и backoff."""
        attempt = 0
        while not self._stop.is_set():
            ws: Any = None
            try:
                ws = self._ws_factory(self.cfg)
                self._ws = ws
                with self._lock:
                    symbols = list(self._subscribed)
                for symbol in symbols:
                    ws.orderbook_stream(
                        depth=self.cfg.depth,
                        symbol=symbol,
                        callback=self.on_orderbook_update,
                    )
                attempt = 0
                while not self._stop.is_set():
                    if not ws.is_connected():
                        raise ConnectionError("orderbook ws down")
                    time.sleep(0.5)
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                delay = exponential_backoff(attempt, base=1.0, cap=60.0)
                attempt += 1
                self.jsonl.log("ERROR", source="ws", message=str(exc))
                logger.warning("orderbook WS: %s, retry %.1fс", exc, delay)
                time.sleep(delay)
            finally:
                self._ws = None
                if ws is not None:
                    try:
                        ws.exit()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("orderbook ws close: %s", exc)

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Запустить WS-поток и периодическую проверку стаканов."""
        self._stop.clear()
        for symbol in self.cfg.symbol_list:
            self.subscribe_orderbook(symbol)
        self._thread = threading.Thread(
            target=self._ws_loop,
            name="orderbook-scanner-ws",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "OrderbookScanner запущен: %s depth=%d",
            ", ".join(self.cfg.symbol_list),
            self.cfg.depth,
        )
        try:
            while not self._stop.is_set():
                if stop_event is not None and stop_event.is_set():
                    break
                for symbol in self.cfg.symbol_list:
                    self.track_large_orders(symbol)
                if stop_event is None:
                    await asyncio.sleep(self.cfg.update_interval_sec)
                else:
                    try:
                        await asyncio.wait_for(
                            stop_event.wait(),
                            timeout=self.cfg.update_interval_sec,
                        )
                    except TimeoutError:
                        pass
        finally:
            self.stop()
            if self._thread is not None:
                self._thread.join(timeout=5)
        logger.info("OrderbookScanner остановлен")
