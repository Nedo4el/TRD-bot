"""Обёртка над pybit: REST-запросы, WebSocket, rate limiting, переподключение.

Все публичные методы — асинхронные: синхронные вызовы pybit выполняются
в отдельных потоках (asyncio.to_thread), чтобы не блокировать главный цикл.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, cast

import aiohttp
from pybit.exceptions import FailedRequestError, InvalidRequestError
from pybit.unified_trading import HTTP, WebSocket

from core.config import PROJECT_ROOT, Config
from core.logger import get_logger
from core.utils import exponential_backoff, retry, run_in_thread

logger = get_logger(__name__)

# --- Общий темп REST для всех процессов машины ------------------------------
# Bybit: /v5/market/kline — ~10 запросов/с на IP, а локальный лимитер процесса
# соседей не видит: 7 роботов, поднятых пачкой, бьют kline в одну секунду.
# Слоты резервируем файлом, чтобы суммарный темп всех процессов был <= SHARED_RPS.
SHARED_RPS = 4.0
_GATE_LOCK = PROJECT_ROOT / "data" / "api_gate.lock"
_GATE_TS = PROJECT_ROOT / "data" / "api_gate.ts"
_GATE_STALE_SEC = 5.0


def _release_gate_lock() -> None:
    """Снять lock-файл; на Windows удаление может кратко блокироваться другим
    процессом, который как раз открывает файл. Повторяем, а не падаем.
    """
    for _ in range(50):
        try:
            _GATE_LOCK.unlink(missing_ok=True)
            return
        except PermissionError:
            time.sleep(0.002)
        except OSError:
            return


def _gate_delay(spacing: float) -> float:
    """Зарезервировать слот в общем темпе процессов; вернуть паузу до него."""
    _GATE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(400):
        try:
            fd = os.open(str(_GATE_LOCK), os.O_CREAT | os.O_EXCL | os.O_RDWR)
        except FileExistsError:
            try:
                if time.time() - _GATE_LOCK.stat().st_mtime > _GATE_STALE_SEC:
                    _release_gate_lock()
            except OSError:
                pass
            time.sleep(0.005)
            continue
        except OSError:
            # Файл занят чужим handle (Windows) — подождём и попробуем снова.
            time.sleep(0.005)
            continue
        try:
            try:
                next_at = float(_GATE_TS.read_text(encoding="ascii"))
            except (OSError, ValueError):
                next_at = 0.0
            now = time.time()
            slot = max(now, next_at)
            try:
                _GATE_TS.write_text(f"{slot + spacing:.6f}", encoding="ascii")
            except OSError:
                pass
        finally:
            os.close(fd)
            _release_gate_lock()
        return max(0.0, slot - now)
    return 0.0


def shared_gate_wait() -> float:
    """Забронировать слот в общем лимитере и вернуть паузу до него, сек."""
    return _gate_delay(1.0 / SHARED_RPS)


async def probe_api_limit(
    api_key: str,
    api_secret: str,
    testnet: bool = False,
) -> dict[str, str] | None:
    """Прочитать реальный лимит API из заголовков X-Bapi-Limit.

    Market-методы (kline, tickers) этих заголовков не отдают — проверено на
    живом API 20.11.2026. Их возвращают только приватные методы, поэтому
    замер идёт по /v5/account/info: он показывает лимит аккаунта на UID,
    то есть потолок для всех запросов бота (диагностика retCode 10006).

    Args:
        api_key: Ключ Bybit.
        api_secret: Секрет Bybit.
        testnet: Использовать тестовый хост.

    Returns:
        Параметры лимита либо None, если замер не удался.
    """
    if not api_key or not api_secret:
        return None
    host = "api-testnet.bybit.com" if testnet else "api.bybit.com"
    timestamp = str(int(time.time() * 1000))
    sign = hmac.new(
        api_secret.encode(),
        f"{timestamp}{api_key}5000".encode(),
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "X-BAPI-API-KEY": api_key,
        "X-BAPI-TIMESTAMP": timestamp,
        "X-BAPI-RECV-WINDOW": "5000",
        "X-BAPI-SIGN": sign,
    }
    timeout = aiohttp.ClientTimeout(total=5)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as session,
            session.get(f"https://{host}/v5/account/info", headers=headers) as resp,
        ):
            limit = resp.headers.get("X-Bapi-Limit", "")
            status = resp.headers.get("X-Bapi-Limit-Status", "")
            reset = resp.headers.get("X-Bapi-Limit-Reset-Timestamp", "")
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        logger.warning("лимит API: замер не удался (%s)", exc)
        return None
    if not limit:
        logger.info("лимит API: заголовков X-Bapi-Limit нет в ответе")
        return None
    logger.info(
        "лимит API: %s/с на UID (осталось %s, сброс %s)",
        limit,
        status or "?",
        reset or "?",
    )
    return {"limit": limit, "status": status, "reset": reset}


# --- Сдвиг локальных часов относительно сервера Bybit (TIME_SYNC) -----------
# pybit подписывает запросы через pybit._helpers.generate_timestamp(): часы,
# отстающие/опережающие биржу, дают retCode 10002 (окно подписи истекло).
# После сверки через /v5/market/time сдвиг один раз подменяет генератор.
_TIME_OFFSET_MS = 0
_TIME_OFFSET_INSTALLED = False


def _signed_timestamp() -> int:
    """Метка времени для подписи: локальное время + сдвиг до сервера, мс."""
    return int(time.time() * 1000) + _TIME_OFFSET_MS


def _install_time_offset() -> None:
    """Подменить генератор timestamp в pybit (идемпотентно)."""
    global _TIME_OFFSET_INSTALLED
    if _TIME_OFFSET_INSTALLED:
        return
    import pybit._helpers as pybit_helpers

    pybit_helpers.generate_timestamp = _signed_timestamp  # type: ignore[attr-defined]
    _TIME_OFFSET_INSTALLED = True


def _is_time_error(exc: BaseException) -> bool:
    """retCode 10002 (окно подписи) или ретраи pybit — лечим сверкой часов."""
    if isinstance(exc, InvalidRequestError):
        return bool(exc.status_code == 10002)
    # pybit не отдаёт код ретраев — копаем в тексте сообщения
    return (
        isinstance(exc, FailedRequestError) and "retries exceeded" in str(exc).lower()
    )


@dataclass
class Candle:
    """Одна свеча (свечной график)."""

    open_time: int  # время открытия свечи (unix, мс)
    open: float  # цена открытия
    high: float  # максимум
    low: float  # минимум
    close: float  # цена закрытия
    volume: float  # объём


@dataclass
class Position:
    """Открытая позиция по инструменту."""

    symbol: str
    side: str  # "Buy" (long) или "Sell" (short)
    size: float  # размер позиции в базовом активе
    avg_price: float  # средняя цена входа
    unrealised_pnl: float  # нереализованная прибыль/убыток
    stop_loss: float | None = None
    take_profit: float | None = None
    position_idx: int = 0  # 0 — one-way, 1 — long (хедж), 2 — short (хедж)
    mark_price: float = 0.0  # текущая цена маркировки (0.0 — биржа не вернула)


def _fmt_num(value: float) -> str:
    """Отформатировать число для API биржи: без scientific notation и хвостов."""
    text = f"{value:.12f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


class BybitClient:
    """Единая точка доступа к Bybit API v5.

    Отвечает за:
    - подключение HTTP-сессии pybit (testnet/mainnet),
    - rate limiting (защита от блокировки по лимитам API),
    - REST-методы: цена, свечи, баланс, ордера, стоп-лосс/тейк-профит,
    - WebSocket-поток цен с автопереподключением (exponential backoff).
    """

    def __init__(self, config: Config) -> None:
        self.config = config

        # Создаём синхронную HTTP-сессию pybit.
        # testnet=True — тестовая сеть (нужны testnet-ключи).
        self._http = HTTP(
            testnet=config.testnet,
            api_key=config.api_key,
            api_secret=config.api_secret,
            recv_window=config.recv_window,  # окно валидности подписи, мс
        )
        # защита от рекурсии: sync_time сам вызывается из обработчика 10002
        self._syncing_time = False

        # --- Rate limiting ---
        # Минимальный интервал между запросами, чтобы не превысить лимиты API.
        # Bybit ограничивает частоту запросов (вес запросов в секунду);
        # лимит 10 req/s — консервативное значение для личных ключей.
        self._min_call_interval = 1.0 / config.requests_per_second
        self._last_call_times: deque[float] = deque()

        # --- WebSocket ---
        self._ws: WebSocket | None = None
        self._ws_thread: threading.Thread | None = None
        self._ws_stop = threading.Event()  # сигнал остановки WS-потока
        self.last_ws_price: dict[str, float] = {}  # последние цены из WS
        self._ws_lock = threading.Lock()

        # Кэш фильтров инструментов по символам (qtyStep, tickSize, минимумы)
        self._instruments: dict[str, dict[str, Any]] = {}
        # Кэш шагов объёма по символам (для округления размеров ордеров)
        self._qty_steps: dict[str, float] = {}

    # ========================== Rate limiting ==========================

    async def _rate_limit(self) -> None:
        """Ограничить частоту REST-вызовов скользящим окном 5 секунд.

        Максимум за окно: requests_per_second * 5 (по умолчанию 10*5=50).
        Ждём через asyncio.sleep, чтобы не блокировать event loop.
        """
        window = 5.0
        max_in_window = max(int(self.config.requests_per_second * window), 1)
        now = time.monotonic()
        while self._last_call_times and now - self._last_call_times[0] > window:
            self._last_call_times.popleft()
        if len(self._last_call_times) >= max_in_window:
            sleep_for = self._last_call_times[0] + window - now
            if sleep_for > 0:
                logger.debug("Rate limit: пауза %.3fс", sleep_for)
                await asyncio.sleep(sleep_for)
        self._last_call_times.append(time.monotonic())
        gate_wait = _gate_delay(1.0 / SHARED_RPS)
        if gate_wait > 0:
            logger.debug("Общий лимит: пауза %.3fс", gate_wait)
            await asyncio.sleep(gate_wait)

    # ============================ REST API =============================

    async def _call(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        """Единая точка вызова REST-метода pybit.

        Добавляет rate limiting и повторные попытки при сбоях сети.

        Args:
            method_name: имя метода HTTP-сессии pybit (например, "get_kline").
            args, kwargs: аргументы метода.

        Returns:
            Ответ API в виде dict (сырой ответ pybit).
        """
        method = getattr(self._http, method_name)
        await self._rate_limit()

        @retry(max_retries=3, base_delay=1.0)
        def _sync_call() -> Any:
            # Синхронный вызов pybit — см. аннотации типов у pybit
            try:
                return method(*args, **kwargs)  # type: ignore[no-any-return]
            except InvalidRequestError as exc:
                if "34040" in str(exc):
                    # "not modified": стоп уже целевой — это успех, а не ошибка
                    return {"retCode": 0, "result": {}, "retMsg": "not modified"}
                raise

        try:
            result = await run_in_thread(_sync_call)
        except FailedRequestError as exc:
            msg = str(exc)
            is_rate_limit = ("403" in msg) or ("rate limit" in msg.lower())
            if is_rate_limit:
                # 403 rate limit от Bybit — ждём и повторяем, иначе каждый
                # запуск робота или обновление дашборда бьют в лимит и падают.
                for attempt in range(5):
                    delay = min(5.0 * (2**attempt), 60.0)
                    logger.warning(
                        "403 rate limit в %s, повтор через %.0fс (попытка %d/5): %s",
                        method_name,
                        delay,
                        attempt + 1,
                        exc,
                    )
                    await asyncio.sleep(delay)
                    try:
                        return await self._call(method_name, *args, **kwargs)
                    except FailedRequestError as exc2:
                        msg2 = str(exc2)
                        if ("403" not in msg2) and ("rate limit" not in msg2.lower()):
                            raise
                        exc = exc2
                logger.error(
                    "403 rate limit в %s исчерпал попытки: %s", method_name, exc
                )
                raise
            # Ошибки API (неверные параметры, нехватка средств и т.п.)
            # логируются на уровне error, но НЕ считаются временными.
            logger.error("Bybit API ошибка в %s: %s", method_name, exc)
            if self.config.time_sync and _is_time_error(exc):
                await self.sync_time()
            raise
        except InvalidRequestError as exc:
            # Ошибки API (неверные параметры, нехватка средств и т.п.)
            logger.error("Bybit API ошибка в %s: %s", method_name, exc)
            if self.config.time_sync and _is_time_error(exc):
                await self.sync_time()
            raise
        except Exception as exc:
            # Временные сбои (сеть, таймауты) — retry уже отработал внутри.
            logger.error("Сбой вызова %s: %s", method_name, exc)
            raise
        return result

    async def sync_time(self) -> int | None:
        """Сверить локальные часы с сервером Bybit и применить сдвиг подписи.

        Лечение retCode 10002: подпись считается от серверного времени,
        локальное смещение часов больше не ломает запросы.

        Returns:
            Сдвиг в мс (сервер − локальное время) или None при сбое сверки.
        """
        if self._syncing_time:
            return None  # уже внутри сверки — выходим, чтобы не рекурсировать
        self._syncing_time = True
        try:
            resp = await self._call("get_server_time")
            result = resp.get("result") or {}
            server_ms = int(result.get("timeNano") or 0) // 1_000_000
            if not server_ms:
                server_ms = int(result.get("timeSecond") or 0) * 1000
            if not server_ms:
                logger.warning("time sync: пустой ответ /v5/market/time")
                return None
            offset = server_ms - int(time.time() * 1000)
            global _TIME_OFFSET_MS
            _TIME_OFFSET_MS = offset
            _install_time_offset()
            if abs(offset) > 1000:
                logger.warning(
                    "time sync: часы отстают/опережают биржу на %d мс — "
                    "сдвиг применён, проверь NTP",
                    offset,
                )
            else:
                logger.info("time sync: сдвиг %+d мс", offset)
            return offset
        except Exception as exc:  # noqa: BLE001
            logger.warning("time sync failed: %s", exc)
            return None
        finally:
            self._syncing_time = False

    async def get_price(self, symbol: str) -> float:
        """Получить текущую цену инструмента (REST)."""
        resp = await self._call(
            "get_tickers", category=self.config.category, symbol=symbol
        )
        # result.list[0].lastPrice — последняя цена
        tickers = resp["result"]["list"]
        if not tickers:
            raise ValueError(f"Тикер {symbol} не найден")
        return float(tickers[0]["lastPrice"])

    async def get_ticker(self, symbol: str) -> dict[str, Any]:
        """Сырой тикер инструмента: lastPrice, bid1/ask1, volume24h, turnover24h.

        Нужен скальперу: спред из bid/ask и ликвидность из turnover24h
        одним REST-запросом (get_price отдаёт только цену).
        """
        resp = await self._call(
            "get_tickers", category=self.config.category, symbol=symbol
        )
        rows = resp["result"].get("list", [])
        if not rows:
            raise ValueError(f"Тикер {symbol} не найден")
        return cast(dict[str, Any], rows[0])

    async def get_all_tickers(self) -> list[dict[str, Any]]:
        """Тикеры всех инструментов категории (скан волатильности)."""
        resp = await self._call("get_tickers", category=self.config.category)
        return cast(list[dict[str, Any]], resp["result"].get("list", []))

    async def set_leverage(self, symbol: str, leverage: float) -> dict[str, Any]:
        """Выставить плечо по инструменту (one-way: buy = sell)."""
        value = _fmt_num(leverage)
        return cast(
            dict[str, Any],
            await self._call(
                "set_leverage",
                category=self.config.category,
                symbol=symbol,
                buyLeverage=value,
                sellLeverage=value,
            ),
        )

    async def switch_margin_mode(
        self,
        symbol: str,
        mode: str,
        leverage: float,
    ) -> dict[str, Any]:
        """Переключить маржу инструмента: ``isolated`` или ``cross``."""
        value = _fmt_num(leverage)
        return cast(
            dict[str, Any],
            await self._call(
                "switch_margin_mode",
                category=self.config.category,
                symbol=symbol,
                tradeMode=1 if mode == "isolated" else 0,
                buyLeverage=value,
                sellLeverage=value,
            ),
        )

    async def get_klines(
        self,
        symbol: str,
        interval: str | None = None,
        limit: int | None = None,
        start: int | None = None,
        end: int | None = None,
    ) -> list[Candle]:
        """Получить исторические свечи.

        Args:
            symbol: торговая пара (например, BTCUSDT).
            interval: таймфрейм ("1", "5", "15", "60", "240", "D").
            limit: сколько свечей запросить (макс. 1000).
            start: начальный timestamp в миллисекундах (включительно).
            end: конечный timestamp в миллисекундах (включительно).

        Returns:
            Список свечей от старых к новым.
        """
        params: dict[str, Any] = {
            "category": self.config.category,
            "symbol": symbol,
            "interval": interval or self.config.timeframe,
            "limit": limit or self.config.kline_limit,
        }
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end
        resp = await self._call("get_kline", **params)
        # Каждая строка: [start, open, high, low, close, volume, turnover]
        rows = resp["result"]["list"]
        candles: list[Candle] = []
        for row in reversed(rows):  # pybit отдаёт новые первыми — разворачиваем
            candles.append(
                Candle(
                    open_time=int(row[0]),
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5]),
                ),
            )
        return candles

    async def get_balance(self) -> float:
        """Получить доступный баланс (USDT) в объединённом аккаунте."""
        resp = await self._call(
            "get_wallet_balance",
            accountType="UNIFIED",
            coin="USDT",
        )
        accounts = resp["result"]["list"]
        if not accounts:
            return 0.0
        return float(accounts[0]["totalEquity"])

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
        """Выставить ордер (рыночный или лимитный).

        Args:
            symbol: торговая пара.
            side: "Buy" или "Sell".
            qty: количество в базовом активе (например, 0.001 BTC).
            order_type: тип ордера ("Market" или "Limit").
            price: цена лимитного ордера (округляется до tickSize биржи).
            post_only: True — PostOnly (отклоняется, если исполнится как taker).
            reduce_only: True — ордер только уменьшает позицию (фьючерсы).
            position_idx: 1/2 — хедж-режим (long/short); None — one-way.
            order_link_id: клиентский id (orderLinkId) для идемпотентности.
            stop_loss: серверный стоп-лосс, привязанный к заявке.
            take_profit: серверный тейк-профит, привязанный к заявке.

        Returns:
            Ответ API с данными созданного ордера.
        """
        params: dict[str, Any] = {
            "category": self.config.category,
            "symbol": symbol,
            "side": side,
            "orderType": order_type,
            "qty": _fmt_num(self._round_qty(qty, await self._get_qty_step(symbol))),
            "timeInForce": "IOC" if order_type == "Market" else "GTC",
        }
        if order_type == "Limit" and post_only:
            params["timeInForce"] = "PostOnly"
        if price is not None:
            tick = (await self.get_instrument_filters(symbol)).tick_size
            params["price"] = _fmt_num(round(price / tick) * tick)
        if reduce_only:
            params["reduceOnly"] = True
        if position_idx is not None:
            params["positionIdx"] = position_idx
        if order_link_id:
            params["orderLinkId"] = order_link_id
        if stop_loss is not None and stop_loss > 0:
            tick = (await self.get_instrument_filters(symbol)).tick_size
            params["stopLoss"] = _fmt_num(round(stop_loss / tick) * tick)
        if take_profit is not None and take_profit > 0:
            tick = (await self.get_instrument_filters(symbol)).tick_size
            params["takeProfit"] = _fmt_num(round(take_profit / tick) * tick)
        return cast(dict[str, Any], await self._call("place_order", **params))

    async def cancel_order(self, symbol: str, order_id: str) -> dict[str, Any]:
        """Отменить ордер по orderId (обычный или conditional)."""
        return cast(
            dict[str, Any],
            await self._call(
                "cancel_order",
                category=self.config.category,
                symbol=symbol,
                orderId=order_id,
            ),
        )

    async def cancel_all_orders(self, symbol: str) -> dict[str, Any]:
        """Отменить все открытые ордера символа (включая conditional)."""
        return cast(
            dict[str, Any],
            await self._call(
                "cancel_all_orders",
                category=self.config.category,
                symbol=symbol,
            ),
        )

    async def get_open_orders(self, symbol: str) -> list[dict[str, Any]]:
        """Все открытые ордера символа (с пагинацией по курсору).

        Returns:
            Список сырых ордеров API (orderId, orderStatus, cumExecQty, ...).
        """
        orders: list[dict[str, Any]] = []
        cursor = ""
        while True:
            params: dict[str, Any] = {
                "category": self.config.category,
                "symbol": symbol,
                "limit": 50,
            }
            if cursor:
                params["cursor"] = cursor
            resp = await self._call("get_open_orders", **params)
            orders.extend(resp["result"].get("list", []))
            cursor = resp["result"].get("nextPageCursor") or ""
            if not cursor:
                return orders

    async def get_order(self, symbol: str, order_id: str) -> dict[str, Any] | None:
        """Найти ордер в истории по orderId (None — не найден)."""
        resp = await self._call(
            "get_order_history",
            category=self.config.category,
            symbol=symbol,
            orderId=order_id,
            limit=1,
        )
        rows = resp["result"].get("list", [])
        return rows[0] if rows else None

    async def get_last_closed_pnl(self, symbol: str) -> float | None:
        """PnL последней закрытой сделки символа (None — данных нет).

        Нужен, когда позицию закрыла биржа (SL/TP): текущая цена уже другая,
        а фактический результат берётся из истории закрытий.
        """
        info = await self.get_last_closed_pnl_info(symbol)
        return None if info is None else info["pnl"]

    async def get_last_closed_pnl_info(self, symbol: str) -> dict[str, float] | None:
        """PnL и цена выхода последней закрытой сделки (None — данных нет).

        Цена выхода нужна, чтобы отличить стоп от тейка, когда сделку
        закрыла сама биржа, а локального правила закрытия не было.
        """
        resp = await self._call(
            "get_closed_pnl",
            category=self.config.category,
            symbol=symbol,
            limit=1,
        )
        rows = resp["result"].get("list", [])
        if not rows:
            return None
        row = rows[0]

        def num(name: str) -> float:
            try:
                return float(row.get(name) or 0.0)
            except (TypeError, ValueError):
                return 0.0

        return {"pnl": num("closedPnl"), "exit_price": num("avgExitPrice")}

    async def get_orderbook(self, symbol: str, limit: int = 50) -> dict[str, Any]:
        """Стакан уровня symbol: {"b": [[price, qty], ...], "a": [...]}."""
        resp = await self._call(
            "get_orderbook",
            category=self.config.category,
            symbol=symbol,
            limit=limit,
        )
        return cast(dict[str, Any], resp["result"])

    async def get_funding_rate(self, symbol: str) -> float | None:
        """Последний зафиксированный funding rate инструмента (None — нет данных).

        Returns:
            Ставка дробью (0.0001 = 0.01% за интервал финансирования).
        """
        resp = await self._call(
            "get_funding_rate_history",
            category=self.config.category,
            symbol=symbol,
            limit=1,
        )
        rows = resp["result"].get("list", [])
        if not rows:
            return None
        rate = rows[0].get("fundingRate")
        return float(rate) if rate is not None else None

    async def get_next_funding_time(self, symbol: str) -> float | None:
        """Время следующего фандинга инструмента (unix, с; None — нет данных).

        Нужно FUNDING_AWARE: не открывать позицию в окне перед финансированием.
        """
        resp = await self._call(
            "get_tickers",
            category=self.config.category,
            symbol=symbol,
        )
        rows = resp["result"].get("list", [])
        if not rows:
            return None
        raw = rows[0].get("nextFundingTime")
        if raw in (None, "", "0"):
            return None
        return int(raw) / 1000.0

    async def place_stop_market(
        self,
        symbol: str,
        side: str,
        qty: float,
        trigger_price: float,
        *,
        trigger_direction: int,
        reduce_only: bool = True,
        position_idx: int | None = None,
        order_link_id: str | None = None,
    ) -> dict[str, Any]:
        """Выставить conditional stop-market ордер (срабатывает по triggerPrice).

        Args:
            symbol: торговая пара.
            side: сторона ордера ("Buy"/"Sell") — для закрытия лонга Sell.
            qty: объём.
            trigger_price: цена срабатывания (MarkPrice).
            trigger_direction: 1 — срабатывание при росте цены (стоп шорта),
                2 — при падении (стоп лонга).
            reduce_only: только уменьшение позиции.
            position_idx: 1/2 — хедж-режим; None — one-way.
            order_link_id: клиентский id (orderLinkId) для идемпотентности.

        Returns:
            Ответ API с данными созданного ордера.
        """
        tick = (await self.get_instrument_filters(symbol)).tick_size
        trigger = _fmt_num(round(trigger_price / tick) * tick)
        params: dict[str, Any] = {
            "category": self.config.category,
            "symbol": symbol,
            "side": side,
            "orderType": "Market",
            "qty": _fmt_num(self._round_qty(qty, await self._get_qty_step(symbol))),
            "stopOrderType": "Stop",
            "triggerPrice": trigger,
            "triggerBy": "MarkPrice",
            "triggerDirection": trigger_direction,
        }
        if reduce_only:
            params["reduceOnly"] = True
        if position_idx is not None:
            params["positionIdx"] = position_idx
        if order_link_id:
            params["orderLinkId"] = order_link_id
        return cast(dict[str, Any], await self._call("place_order", **params))

    @dataclass(frozen=True)
    class InstrumentFilters:
        """Торговые фильтры инструмента (шаги и минимумы биржи)."""

        tick_size: float
        qty_step: float
        min_qty: float
        min_notional: float

    async def get_instrument_filters(
        self, symbol: str
    ) -> BybitClient.InstrumentFilters:
        """Получить фильтры инструмента (с кэшем): tickSize, qtyStep, минимумы."""
        row = await self._get_instrument(symbol)
        price_filter = row.get("priceFilter", {})
        lot = row.get("lotSizeFilter", {})
        return BybitClient.InstrumentFilters(
            tick_size=float(price_filter.get("tickSize", 0.0001)),
            qty_step=float(lot.get("qtyStep", 0.001)),
            min_qty=float(lot.get("minOrderQty", 0.0)),
            min_notional=float(lot.get("minNotionalValue", 0.0)),
        )

    async def _get_instrument(self, symbol: str) -> dict[str, Any]:
        """Сырая строка get_instruments_info по символу (с кэшем)."""
        if symbol not in self._instruments:
            resp = await self._call(
                "get_instruments_info",
                category=self.config.category,
                symbol=symbol,
            )
            rows = resp["result"]["list"]
            if not rows:
                raise ValueError(f"Инструмент {symbol} не найден")
            self._instruments[symbol] = rows[0]
        return self._instruments[symbol]

    async def _get_qty_step(self, symbol: str) -> float:
        """Получить шаг объёма инструмента (с кэшем).

        Args:
            symbol: торговая пара.

        Returns:
            Минимальный шаг объёма (lotSizeFilter.qtyStep).
        """
        row = await self._get_instrument(symbol)
        step = float(row["lotSizeFilter"]["qtyStep"])
        self._qty_steps[symbol] = step
        return step

    @staticmethod
    def _round_qty(qty: float, step: float) -> float:
        """Округлить объём вниз до кратного шагу биржи."""
        return math.floor(qty / step) * step

    async def set_stop_loss_take_profit(
        self,
        symbol: str,
        stop_loss: float,
        take_profit: float | None = None,
    ) -> dict[str, Any]:
        """Установить стоп-лосс (и опционально TP) для открытой позиции.

        ``take_profit=0`` — снять существующий TP на бирже.
        Если запрос со снятием TP отклонён, повторяем только со стопом
        (стоп критичнее тейка и не должен пострадать).
        Работает для производных инструментов (linear/inverse).
        Для спота Bybit не поддерживает серверные SL/TP — вернёт ошибку,
        которую вызывающий код обрабатывает отдельно.
        """
        params: dict[str, Any] = {
            "category": self.config.category,
            "symbol": symbol,
            "stopLoss": str(stop_loss),
            "positionIdx": 0,
        }
        if take_profit is not None:
            params["takeProfit"] = str(take_profit)
        try:
            return cast(
                dict[str, Any],
                await self._call("set_trading_stop", **params),
            )
        except Exception:
            if take_profit != 0:
                raise
            logger.warning("set_trading_stop со снятием TP не прошёл — только SL")
            params.pop("takeProfit", None)
            return cast(
                dict[str, Any],
                await self._call("set_trading_stop", **params),
            )

    async def get_position(self, symbol: str) -> Position | None:
        """Открытая позиция по инструменту (None если позиции нет)."""
        positions = await self.get_positions(symbol)
        return positions[0] if positions else None

    async def get_position_stops(self, symbol: str) -> tuple[float, float]:
        """Серверные стопы текущей позиции: ``(stop loss, take profit)``.

        Returns:
            Кортеж цен (0.0 — стоп/тейк не задан или позиции нет).
        """
        resp = await self._call(
            "get_positions",
            category=self.config.category,
            symbol=symbol,
        )
        rows = resp["result"].get("list", [])
        if not rows:
            return 0.0, 0.0
        row = rows[0]
        # stopLoss/takeProfit — уровень позиции; stopOrderPrice — запасное
        # поле (активный условный ордер), если уровень ещё не отобразился
        sl = row.get("stopLoss") or row.get("stopOrderPrice") or 0.0
        tp = row.get("takeProfit") or row.get("takeOrderPrice") or 0.0
        return float(sl), float(tp)

    async def get_positions(self, symbol: str) -> list[Position]:
        """Все открытые позиции символа (one-way — до 1, хедж — до 2)."""
        resp = await self._call(
            "get_positions",
            category=self.config.category,
            symbol=symbol,
        )
        return [
            self._position_from_row(row)
            for row in resp["result"]["list"]
            if float(row.get("size") or 0) != 0
        ]

    async def get_all_positions(self) -> list[Position]:
        """Все открытые позиции аккаунта (USDT-маржинальные контракты)."""
        resp = await self._call(
            "get_positions",
            category=self.config.category,
            settleCoin="USDT",
        )
        return [
            self._position_from_row(row)
            for row in resp["result"]["list"]
            if float(row.get("size") or 0) != 0
        ]

    @staticmethod
    def _position_from_row(row: dict[str, Any]) -> Position:
        """Собрать Position из строки ответа /v5/position/list."""
        stop_loss = float(row["stopLoss"]) if row.get("stopLoss") else None
        take_profit = float(row["takeProfit"]) if row.get("takeProfit") else None
        return Position(
            symbol=str(row.get("symbol") or ""),
            side=str(row.get("side") or ""),
            size=float(row.get("size") or 0.0),
            avg_price=float(row.get("avgPrice") or 0.0),
            unrealised_pnl=float(row.get("unrealisedPnl") or 0.0),
            stop_loss=stop_loss,
            take_profit=take_profit,
            position_idx=int(row.get("positionIdx") or 0),
            mark_price=float(row.get("markPrice") or 0.0),
        )

    async def get_position_mode(self, symbol: str) -> str:
        """Режим позиции: "one-way" | "hedge" | "unknown" (best-effort).

        Бот работает только в one-way (positionIdx=0). Если биржа вернёт
        строки с индексами 1/2 — режим hedge, запускаться нельзя.
        """
        try:
            resp = await self._call(
                "get_positions",
                category=self.config.category,
                symbol=symbol,
            )
            rows = resp["result"]["list"]
        except Exception as exc:  # noqa: BLE001
            logger.warning("get_positions (режим): %s", exc)
            return "unknown"
        idx = {int(row.get("positionIdx") or 0) for row in rows}
        return "one-way" if idx <= {0} else "hedge"

    async def close_position(
        self, symbol: str, qty: float, side: str
    ) -> dict[str, Any]:
        """Закрыть позицию рыночным ордером в противоположную сторону.

        Args:
            symbol: торговая пара.
            qty: объём для закрытия.
            side: сторона ОТКРЫТОЙ позиции (Buy => продаём для закрытия).
        """
        close_side = "Sell" if side == "Buy" else "Buy"
        return await self.place_order(symbol=symbol, side=close_side, qty=qty)

    # =========================== WebSocket =============================

    def _on_ws_message(self, message: dict[str, Any]) -> None:
        """Колбэк WS-потока: сохраняем последнюю цену по каждому символу."""
        try:
            data = message.get("data", {})
            symbol = data.get("symbol")
            price = data.get("lastPrice")
            if symbol and price:
                self.last_ws_price[symbol] = float(price)
        except (TypeError, ValueError) as exc:
            logger.warning("Некорректное WS-сообщение: %s (%s)", message, exc)

    def _ws_worker(self) -> None:
        """Фоновый поток WebSocket с автопереподключением.

        Схема:
        1. Создаём WebSocket-соединение и подписываемся на тикеры.
        2. Пока соединение живо — просто ждём.
        3. При обрыве — повторяем попытку с экспоненциальной задержкой.

        WebSocket из pybit сам работает в своём потоке; здесь мы лишь
        контролируем его жизненный цикл и пересоздаём при обрыве.
        """
        attempt = 0
        while not self._ws_stop.is_set():
            ws: WebSocket | None = None
            try:
                # channel_type зависит от категории: spot/linear/inverse
                ws = WebSocket(
                    testnet=self.config.testnet,
                    channel_type=self.config.category,
                )
                # Подписка на поток тикеров; колбэк вызывается при каждом обновлении
                ws.ticker_stream(
                    self.config.symbol,
                    self._on_ws_message,
                )
                with self._ws_lock:
                    self._ws = ws
                attempt = 0  # успешное подключение — сбрасываем backoff
                logger.info("WebSocket подключён: %s", self.config.symbol)

                # Ждём, пока соединение живо или не запрошена остановка
                while not self._ws_stop.is_set():
                    if not ws.is_connected():
                        raise ConnectionError("WebSocket разорван")
                    time.sleep(1)
            # Ловим всё: в цикле переподключения любая ошибка
            # должна привести к повторной попытке, а не к падению потока
            except Exception as exc:  # noqa: BLE001
                if self._ws_stop.is_set():
                    break
                delay = exponential_backoff(attempt, base=2.0, cap=60.0)
                attempt += 1
                logger.warning(
                    "WebSocket оборвался (%s). Переподключение через %.1fс (попытка %d)",
                    exc,
                    delay,
                    attempt,
                )
                time.sleep(delay)
            finally:
                if ws is not None:
                    try:
                        ws.exit()  # корректное закрытие соединения
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Ошибка при закрытии WS: %s", exc)
                with self._ws_lock:
                    self._ws = None

    def start_ws(self) -> None:
        """Запустить WebSocket-поток (неблокирующий)."""
        if self._ws_thread is not None and self._ws_thread.is_alive():
            return
        self._ws_stop.clear()
        self._ws_thread = threading.Thread(
            target=self._ws_worker,
            name="bybit-ws",
            daemon=True,  # демон: не мешает завершению процесса
        )
        self._ws_thread.start()
        logger.info("WebSocket-поток запущен")

    def stop_ws(self) -> None:
        """Остановить WebSocket-поток и закрыть соединение."""
        self._ws_stop.set()
        with self._ws_lock:
            if self._ws is not None:
                try:
                    self._ws.exit()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Ошибка при закрытии WS: %s", exc)
        if self._ws_thread is not None:
            self._ws_thread.join(timeout=5)
        logger.info("WebSocket-поток остановлен")

    def close(self) -> None:
        """Закрыть все соединения (вызывается при завершении бота)."""
        self.stop_ws()

    def reconnect(self) -> None:
        """Пересоздать HTTP-сессию после длительных сбоев связи.

        pybit-сессия содержит свои клиенты/таймауты; при нестабильной
        сети надёжнее создать её заново, чем пытаться «оживить».
        """
        try:
            self._http = HTTP(
                testnet=self.config.testnet,
                api_key=self.config.api_key,
                api_secret=self.config.api_secret,
                recv_window=self.config.recv_window,
            )
            logger.info("HTTP-сессия Bybit пересоздана")
        except Exception as exc:  # noqa: BLE001
            logger.error("Не удалось пересоздать HTTP-сессию: %s", exc)
