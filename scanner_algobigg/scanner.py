"""ActivityScanner: детектор WHALE_ACTIVITY и BOT_ACTIVITY по Bybit v5.

WHALE_ACTIVITY (крупный игрок) — по 1m-свечам REST + открытому интересу
и спот-объёму (если спот-рынок есть):
    Volume Spike >= WHALE_VOLUME_MULT от SMA(volume, 20)
    И (ΔOI + ΔPrice + Volume синхронно ИЛИ Absorption «длинная тень»)
    И (при наличии спота — подтверждение спот-объёмом).
BOT_ACTIVITY (алгоритмы/манипуляции) — по публичным WS-потокам сделок и
стакана: скорость ленты, QTR, кластеры одинаковых сделок, спуфинг, churn.
Сигналы разных типов не смешиваются: отдельные dataclass-ы, события
JSONL (WHALE_SIGNAL / BOT_SIGNAL) и отдельные эндпоинты дашборда.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.request
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from core.config import PROJECT_ROOT
from core.jsonl_log import JsonlLogger
from core.utils import exponential_backoff
from scanner_algobigg.bybit_rest import build_rest
from scanner_algobigg.config import ActivityConfig

logger = logging.getLogger(__name__)

WHALE_TYPE = "WHALE_ACTIVITY"
BOT_TYPE = "BOT_ACTIVITY"
BASIS_TYPE = "BASIS_DIVERGENCE"

VOLUME_SMA_PERIOD = 20
OI_WINDOW_SEC = 180.0  # 3 свечи M1
TRADE_HISTORY_SEC = 60.0

_KLINE_COLUMNS = ("ts", "open", "high", "low", "close", "volume", "turnover")


def _iso_utc(ts: float) -> str:
    """Timestamp → ISO-8601 UTC с секундами и Z."""
    return (
        datetime.fromtimestamp(ts, tz=UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _to_seconds(raw: Any, default: float) -> float:
    """Время из сообщения (мс/сек) → секунды."""
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value > 1e14:  # наносекунды
        return value / 1e9
    if value > 1e11:  # миллисекунды
        return value / 1000.0
    return value


def _safe_float(raw: Any, default: float = 0.0) -> float:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


@dataclass
class WhaleSignal:
    """Сигнал WHALE_ACTIVITY."""

    ts: str
    symbol: str
    spot_available: bool
    volume_ratio: float
    oi_change_pct: float
    price_change_pct: float
    spot_volume_ratio: float | None
    absorption: str | None
    direction_hint: str
    confidence: float
    type: str = WHALE_TYPE

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "symbol": self.symbol,
            "type": self.type,
            "spot_available": self.spot_available,
            "volume_ratio": self.volume_ratio,
            "oi_change_pct": self.oi_change_pct,
            "price_change_pct": self.price_change_pct,
            "spot_volume_ratio": self.spot_volume_ratio,
            "absorption": self.absorption,
            "direction_hint": self.direction_hint,
            "confidence": self.confidence,
        }


@dataclass
class BotSignal:
    """Сигнал BOT_ACTIVITY (direction_hint всегда None)."""

    ts: str
    symbol: str
    spot_available: bool
    tape_speed: float
    qtr: float
    identical_clusters: int
    spoofing_detected: bool
    spoofing_side: str | None
    spoofing_price: float | None
    churn_events: int
    confidence: float
    direction_hint: str | None = None
    type: str = BOT_TYPE

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "symbol": self.symbol,
            "type": self.type,
            "spot_available": self.spot_available,
            "tape_speed": self.tape_speed,
            "qtr": self.qtr,
            "identical_clusters": self.identical_clusters,
            "spoofing_detected": self.spoofing_detected,
            "spoofing_side": self.spoofing_side,
            "spoofing_price": self.spoofing_price,
            "churn_events": self.churn_events,
            "direction_hint": self.direction_hint,
            "confidence": self.confidence,
        }


@dataclass
class BasisSignal:
    """Сигнал BASIS_DIVERGENCE (расхождение perp/spot сверх порога)."""

    ts: str
    symbol: str
    spot_available: bool
    basis_pct: float
    perp_price: float
    spot_price: float
    direction_hint: str
    confidence: float
    type: str = BASIS_TYPE

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "symbol": self.symbol,
            "type": self.type,
            "spot_available": self.spot_available,
            "basis_pct": self.basis_pct,
            "perp_price": self.perp_price,
            "spot_price": self.spot_price,
            "direction_hint": self.direction_hint,
            "confidence": self.confidence,
        }


@dataclass
class _TrackedOrder:
    """Крупный уровень стакана для отслеживания спуфинга."""

    side: str
    price: float
    qty: float
    first_seen: float
    near_since: float | None = None
    peak_qty: float = 0.0


@dataclass
class _BotState:
    """WS-состояние одного символа (сделки, стакан, метрики)."""

    trades: deque[tuple[float, float]] = field(default_factory=deque)
    quote_ts: deque[float] = field(default_factory=deque)
    churn_ts: deque[float] = field(default_factory=deque)
    bids: dict[float, float] = field(default_factory=dict)
    asks: dict[float, float] = field(default_factory=dict)
    tracked: dict[tuple[str, float], _TrackedOrder] = field(default_factory=dict)
    mid: float = 0.0
    last_spoof: dict[str, Any] | None = None


def _calc_mid(bids: dict[float, float], asks: dict[float, float]) -> float:
    best_bid = max(bids) if bids else 0.0
    best_ask = min(asks) if asks else 0.0
    if best_bid > 0 and best_ask > 0:
        return (best_bid + best_ask) / 2.0
    return best_bid or best_ask


def _total_notional(bids: dict[float, float], asks: dict[float, float]) -> float:
    total = sum(price * qty for price, qty in bids.items())
    total += sum(price * qty for price, qty in asks.items())
    return total


def _large_levels(
    bids: dict[float, float],
    asks: dict[float, float],
    threshold: float,
) -> dict[tuple[str, float], float]:
    """Уровни, чей нотционал >= threshold от всего видимого стакана."""
    total = _total_notional(bids, asks)
    if total <= 0:
        return {}
    result: dict[tuple[str, float], float] = {}
    for side, levels in (("bid", bids), ("ask", asks)):
        for price, qty in levels.items():
            if price * qty / total >= threshold:
                result[(side, price)] = qty
    return result


def _volume_ratio(volumes: pd.Series) -> float:
    """Объём последней свечи / SMA(20) предыдущих свечей."""
    if len(volumes) < 2:
        return 0.0
    history = volumes.iloc[:-1].tail(VOLUME_SMA_PERIOD)
    sma = float(history.mean())
    if sma <= 0:
        return 0.0
    return float(volumes.iloc[-1]) / sma


def _pct_change_3(closes: pd.Series) -> float:
    """Изменение цены за 3 свечи (close[-1] vs close[-4]), доля."""
    if len(closes) < 2:
        return 0.0
    base_index = -4 if len(closes) >= 4 else 0
    base = float(closes.iloc[base_index])
    if base <= 0:
        return 0.0
    return float(closes.iloc[-1]) / base - 1.0


def _default_ws_factory(cfg: ActivityConfig) -> Any:
    """Собрать pybit WebSocket (вынесено для подмены в тестах)."""
    from pybit.unified_trading import WebSocket

    return WebSocket(channel_type=cfg.category, testnet=cfg.testnet)


class ActivityScanner:
    """Сканер активности: WHALE_ACTIVITY и BOT_ACTIVITY раздельно."""

    def __init__(
        self,
        cfg: ActivityConfig,
        *,
        rest: Any | None = None,
        clock: Callable[[], float] = time.time,
        jsonl: JsonlLogger | None = None,
        ws_factory: Callable[[ActivityConfig], Any] | None = None,
        sender: Callable[[str, dict[str, Any]], None] | None = None,
        coinbase_fetch: Callable[[str], float] | None = None,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self.rest = rest or build_rest(cfg)
        self.jsonl = jsonl or JsonlLogger(cfg.log_file, clock=clock)
        self._ws_factory = ws_factory or _default_ws_factory
        self._sender = sender
        self._coinbase_fetch = coinbase_fetch

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws: Any = None
        self._time_offset_sec = 0.0

        self._has_spot: dict[str, bool] = {}
        self._basis_pct: dict[str, float] = {}
        self._states: dict[str, _BotState] = {}
        self._oi_history: dict[str, deque[tuple[float, float]]] = {}
        self._trade_symbols: list[str] = []
        self._orderbook_symbols: list[str] = []

    # ============================== Время ==============================

    def _now(self) -> float:
        return self._clock() + self._time_offset_sec

    def _sync_time(self) -> None:
        """Сверить часы с биржей (если доступно у REST-клиента)."""
        if not self.cfg.time_sync:
            return
        sync = getattr(self.rest, "sync_time", None)
        if sync is None:
            return
        try:
            offset = float(sync())
        except Exception as exc:  # noqa: BLE001
            logger.warning("time sync: %s", exc)
            return
        self._time_offset_sec = offset
        if abs(offset) > 1.0:
            logger.warning("time sync: сдвиг часов %.1fс", offset)

    # ============================== Логи ==============================

    def _log_error(self, symbol: str | None, exc: BaseException | str) -> None:
        self.jsonl.log("ERROR", symbol=symbol, message=str(exc))
        logger.warning("ActivityScanner %s: %s", symbol or "-", exc)

    def _filter_skip(self, symbol: str, kind: str, reason: str) -> None:
        if not self.cfg.log_filter_skips:
            return
        self.jsonl.log("FILTER_SKIP", symbol=symbol, type=kind, reason=reason)

    def _emit(self, signal: Any, event: str) -> None:
        """Записать сигнал в JSONL и (при DRY_RUN=false) отправить наружу."""
        fields = signal.to_dict()
        log_fields = dict(fields)
        log_fields.pop("ts", None)
        self.jsonl.log(event, **log_fields)
        logger.info(
            "%s %s %s conf=%.2f",
            event,
            signal.symbol,
            fields.get("direction_hint") or fields.get("side") or "",
            signal.confidence,
        )
        if not self.cfg.dry_run and self._sender is not None:
            try:
                self._sender(event, fields)
            except Exception as exc:  # noqa: BLE001
                self._log_error(signal.symbol, exc)

    # ============================== Спот ==============================

    def check_spot_availability(self, symbol: str) -> bool:
        """Есть ли спот-рынок по символу (кэшируется на старте)."""
        name = symbol.strip().upper()
        if name in self._has_spot:
            return self._has_spot[name]
        try:
            result = self.rest.instruments_info("spot", name)
            rows = result.get("list") or [] if isinstance(result, dict) else []
            found = any(
                str(row.get("symbol", "")).upper() == name
                for row in rows
                if isinstance(row, dict)
            )
        except Exception as exc:  # noqa: BLE001 — нет спота/ошибка API → false
            self._log_error(name, exc)
            found = False
        self._has_spot[name] = found
        return found

    # ============================== REST данные ==============================

    def fetch_klines(self, symbol: str, category: str) -> pd.DataFrame:
        """1m-свечи категории (linear/spot) как DataFrame (старые → новые)."""
        name = symbol.strip().upper()
        rows = self.rest.klines(
            category=category,
            symbol=name,
            interval="1",
            limit=self.cfg.kline_limit,
        )
        if not rows:
            return pd.DataFrame(columns=list(_KLINE_COLUMNS))
        frame = pd.DataFrame(rows)
        for column in _KLINE_COLUMNS:
            if column in frame.columns:
                frame[column] = pd.to_numeric(frame[column], errors="coerce")
        return frame.dropna(subset=["close", "volume"]).reset_index(drop=True)

    def fetch_oi(self, symbol: str) -> float:
        """Текущий открытый интерес (контракты)."""
        return float(self.rest.open_interest(symbol.strip().upper()))

    def record_oi(
        self,
        symbol: str,
        oi: float,
        ts: float | None = None,
    ) -> float:
        """Записать OI в историю и вернуть ΔOI за ~3 минуты (доля)."""
        name = symbol.strip().upper()
        now = self._now() if ts is None else ts
        history = self._oi_history.setdefault(name, deque())
        history.append((now, float(oi)))
        cutoff = now - 3600.0
        while history and history[0][0] < cutoff:
            history.popleft()
        target = now - OI_WINDOW_SEC
        baseline: float | None = None
        for sample_ts, sample_oi in history:
            if sample_ts <= target and sample_oi > 0:
                baseline = sample_oi
        if baseline is None or baseline <= 0:
            return 0.0
        return (float(oi) - baseline) / baseline

    # ============================== WHALE ==============================

    def _fetch_coinbase_price(self, symbol: str) -> float | None:
        """Цена Coinbase (USD) для base-актива; None при недоступности."""
        if self._coinbase_fetch is not None:
            try:
                return float(self._coinbase_fetch(symbol))
            except Exception as exc:  # noqa: BLE001
                logger.warning("coinbase %s: %s", symbol, exc)
                return None
        base = symbol.upper()
        for suffix in ("USDT", "USDC", "USD"):
            if base.endswith(suffix) and len(base) > len(suffix):
                base = base[: -len(suffix)]
                break
        url = self.cfg.coinbase_api_url.format(symbol=f"{base}-USD")
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "algobigg-scanner/1.0"},
            )
            with urllib.request.urlopen(
                request,
                timeout=self.cfg.request_timeout_sec,
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))
            return float(payload["price"])
        except Exception as exc:  # noqa: BLE001 — внешний API опционален
            logger.warning("coinbase %s: %s", symbol, exc)
            return None

    def calc_whale_signals(self, symbol: str) -> WhaleSignal | None:
        """Проверить WHALE_ACTIVITY по 1m-свечам, OI и спот-объёму."""
        if not self.cfg.whale_enabled:
            return None
        name = symbol.strip().upper()
        try:
            frame = self.fetch_klines(name, self.cfg.category)
        except Exception as exc:  # noqa: BLE001
            self._log_error(name, exc)
            return None
        if frame.empty or len(frame) < 2:
            self._filter_skip(name, "whale", "нет свечей")
            return None

        volume_ratio = _volume_ratio(frame["volume"])
        if volume_ratio < self.cfg.whale_volume_mult:
            self._filter_skip(
                name,
                "whale",
                f"volume_ratio {volume_ratio:.2f} < {self.cfg.whale_volume_mult}",
            )
            return None

        now = self._now()
        oi_change = 0.0
        try:
            oi_now = self.fetch_oi(name)
            oi_change = self.record_oi(name, oi_now, now)
        except Exception as exc:  # noqa: BLE001
            self._log_error(name, exc)

        price_change = _pct_change_3(frame["close"])
        has_spot = self.check_spot_availability(name)
        spot_ratio: float | None = None
        if has_spot:
            try:
                spot_frame = self.fetch_klines(name, "spot")
                if not spot_frame.empty:
                    spot_ratio = _volume_ratio(spot_frame["volume"])
            except Exception as exc:  # noqa: BLE001
                self._log_error(name, exc)

        spot_ok = not has_spot or (
            spot_ratio is not None
            and spot_ratio >= self.cfg.whale_spot_volume_mult
        )
        if has_spot and not spot_ok:
            self._filter_skip(
                name,
                "whale",
                f"spot_volume {spot_ratio or 0.0:.2f} < "
                f"{self.cfg.whale_spot_volume_mult}",
            )
            return None

        same_sign = (oi_change > 0 and price_change > 0) or (
            oi_change < 0 and price_change < 0
        )
        sync = abs(oi_change) >= self.cfg.whale_oi_change_pct and same_sign
        if sync and has_spot:
            sync = spot_ratio is not None and (
                spot_ratio >= self.cfg.whale_spot_volume_mult
            )

        last = frame.iloc[-1]
        open_ = _safe_float(last.get("open"))
        high = _safe_float(last.get("high"))
        low = _safe_float(last.get("low"))
        close = _safe_float(last.get("close"))
        span = high - low
        body_low = min(open_, close)
        body_high = max(open_, close)
        absorption: str | None = None
        absorption_dir: str | None = None
        if span > 0:
            lower_ratio = (body_low - low) / span
            upper_ratio = (high - body_high) / span
            if lower_ratio >= self.cfg.whale_wick_ratio:
                absorption = "long_lower_wick"
                absorption_dir = "long"
            elif upper_ratio >= self.cfg.whale_wick_ratio:
                absorption = "short_upper_wick"
                absorption_dir = "short"

        if not sync and absorption is None:
            self._filter_skip(name, "whale", "нет синхронизации OI/цены и тени")
            return None

        sync_dir = "long" if price_change > 0 else "short"
        if sync and absorption_dir:
            direction = sync_dir if sync_dir == absorption_dir else "neutral"
        elif sync:
            direction = sync_dir
        else:
            direction = absorption_dir or "neutral"

        premium: float | None = None
        if self.cfg.coinbase_enabled:
            coinbase_price = self._fetch_coinbase_price(name)
            if coinbase_price is not None:
                try:
                    bybit_price = float(self.rest.ticker_price(name, self.cfg.category))
                except Exception as exc:  # noqa: BLE001
                    self._log_error(name, exc)
                    bybit_price = close
                if bybit_price > 0:
                    premium = (coinbase_price - bybit_price) / bybit_price

        confidence = 0.5
        confidence += min(
            0.2,
            0.1 * (volume_ratio / self.cfg.whale_volume_mult - 1.0),
        )
        if sync:
            confidence += 0.15
        if absorption is not None:
            confidence += 0.1
        if has_spot and spot_ok:
            confidence += 0.1
        if premium is not None and premium >= self.cfg.whale_premium_pct:
            confidence += 0.05
        confidence = round(min(0.99, max(0.5, confidence)), 2)

        return WhaleSignal(
            ts=_iso_utc(now),
            symbol=name,
            spot_available=has_spot,
            volume_ratio=round(volume_ratio, 3),
            oi_change_pct=round(oi_change * 100.0, 3),
            price_change_pct=round(price_change * 100.0, 3),
            spot_volume_ratio=(
                round(spot_ratio, 3) if spot_ratio is not None else None
            ),
            absorption=absorption,
            direction_hint=direction,
            confidence=confidence,
        )

    # ============================== BASIS ==============================

    def _basis_fraction(self, symbol: str) -> tuple[float, float, float] | None:
        """(basis, perp_price, spot_price) без порога; None если спота нет."""
        name = symbol.strip().upper()
        if not self.check_spot_availability(name):
            return None
        try:
            perp_price = float(self.rest.ticker_price(name, self.cfg.category))
            spot_price = float(self.rest.ticker_price(name, "spot"))
        except Exception as exc:  # noqa: BLE001
            self._log_error(name, exc)
            return None
        if perp_price <= 0 or spot_price <= 0:
            return None
        basis = (perp_price - spot_price) / spot_price
        self._basis_pct[name] = basis
        return basis, perp_price, spot_price

    def calc_basis_signal(self, symbol: str) -> BasisSignal | None:
        """Сигнал BASIS_DIVERGENCE при расхождении perp/spot сверх порога."""
        name = symbol.strip().upper()
        data = self._basis_fraction(name)
        if data is None:
            return None
        basis, perp_price, spot_price = data
        if abs(basis) < self.cfg.basis_threshold:
            return None
        threshold = self.cfg.basis_threshold or 0.001
        confidence = round(
            min(0.99, 0.5 + abs(basis) / (2.0 * threshold) * 0.4),
            2,
        )
        return BasisSignal(
            ts=_iso_utc(self._now()),
            symbol=name,
            spot_available=True,
            basis_pct=round(basis * 100.0, 4),
            perp_price=perp_price,
            spot_price=spot_price,
            direction_hint="short" if basis > 0 else "long",
            confidence=confidence,
        )

    # ============================== BOT: WS ==============================

    def _state(self, symbol: str) -> _BotState:
        name = symbol.strip().upper()
        with self._lock:
            state = self._states.get(name)
            if state is None:
                state = _BotState()
                self._states[name] = state
            return state

    def subscribe_trades(self, symbol: str) -> None:
        """Подписать символ на WS-поток сделок."""
        name = symbol.strip().upper()
        with self._lock:
            if name not in self._trade_symbols:
                self._trade_symbols.append(name)
            self._states.setdefault(name, _BotState())

    def subscribe_orderbook(self, symbol: str) -> None:
        """Подписать символ на WS-поток стакана."""
        name = symbol.strip().upper()
        with self._lock:
            if name not in self._orderbook_symbols:
                self._orderbook_symbols.append(name)
            self._states.setdefault(name, _BotState())

    def on_trade(self, trade: dict[str, Any]) -> None:
        """Обработать сообщение WS сделок (одна сделка или список data)."""
        if not isinstance(trade, dict):
            return
        payload = trade.get("data", trade)
        rows = payload if isinstance(payload, list) else [payload]
        topic = str(trade.get("topic") or "")
        topic_symbol = topic.split(".")[-1].upper() if topic else ""
        now = self._now()
        with self._lock:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("s") or row.get("symbol") or topic_symbol)
                name = name.strip().upper()
                if not name:
                    continue
                ts_raw = row.get("T")
                if ts_raw is None:
                    ts_raw = row.get("ts", row.get("timestamp"))
                ts = _to_seconds(ts_raw, now)
                qty = _safe_float(
                    row.get("v", row.get("qty", row.get("size", 0.0))),
                )
                if qty <= 0:
                    continue
                state = self._states.setdefault(name, _BotState())
                state.trades.append((ts, qty))

    def on_orderbook_update(
        self,
        data: dict[str, Any],
        symbol: str | None = None,
    ) -> None:
        """Обработать snapshot/delta стакана: QTR, churn, спуфинг."""
        if not isinstance(data, dict):
            return
        name = symbol.strip().upper() if symbol else ""
        if not name:
            row = data.get("data")
            if isinstance(row, dict) and row.get("s"):
                name = str(row["s"]).strip().upper()
            else:
                topic = str(data.get("topic") or "")
                if topic:
                    name = topic.split(".")[-1].strip().upper()
        if not name:
            return
        row = data.get("data")
        if not isinstance(row, dict):
            row = data
        msg_type = str(data.get("type") or "snapshot").lower()
        now = self._now()
        with self._lock:
            state = self._states.setdefault(name, _BotState())
            state.quote_ts.append(now)
            if msg_type == "snapshot":
                state.bids = {
                    _safe_float(price): _safe_float(qty, -1.0)
                    for price, qty in row.get("b") or []
                }
                state.asks = {
                    _safe_float(price): _safe_float(qty, -1.0)
                    for price, qty in row.get("a") or []
                }
                state.bids = {p: q for p, q in state.bids.items() if q > 0}
                state.asks = {p: q for p, q in state.asks.items() if q > 0}
                state.tracked = {}
                state.mid = _calc_mid(state.bids, state.asks)
                if state.mid > 0:
                    self._sync_tracked(state, now)
                return

            state.churn_ts.append(now)
            for price, qty in row.get("b") or []:
                level_price = _safe_float(price)
                value = _safe_float(qty)
                if level_price <= 0:
                    continue
                if value <= 0:
                    state.bids.pop(level_price, None)
                else:
                    state.bids[level_price] = value
            for price, qty in row.get("a") or []:
                level_price = _safe_float(price)
                value = _safe_float(qty)
                if level_price <= 0:
                    continue
                if value <= 0:
                    state.asks.pop(level_price, None)
                else:
                    state.asks[level_price] = value
            state.mid = _calc_mid(state.bids, state.asks)
            if state.mid > 0:
                self._detect_spoofing(state, now)

    def _update_near(self, state: _BotState, now: float) -> None:
        for order in state.tracked.values():
            distance = abs(state.mid - order.price) / state.mid
            if distance <= self.cfg.bot_proximity_pct:
                if order.near_since is None:
                    order.near_since = now
            else:
                order.near_since = None

    def _sync_tracked(self, state: _BotState, now: float) -> None:
        """Завести/обновить крупные уровни без проверки спуфинга (snapshot)."""
        self._update_near(state, now)
        current = _large_levels(
            state.bids,
            state.asks,
            self.cfg.bot_large_order_pct,
        )
        for (side, price), qty in current.items():
            key = (side, price)
            order = state.tracked.get(key)
            if order is None:
                distance = abs(state.mid - price) / state.mid
                state.tracked[key] = _TrackedOrder(
                    side=side,
                    price=price,
                    qty=qty,
                    first_seen=now,
                    near_since=now if distance <= self.cfg.bot_proximity_pct else None,
                    peak_qty=qty,
                )
            else:
                order.qty = qty
                order.peak_qty = max(order.peak_qty, qty)

    def _detect_spoofing(self, state: _BotState, now: float) -> None:
        """Сверить крупные уровни и поймать исчезновение стены у цены."""
        self._update_near(state, now)
        current = _large_levels(
            state.bids,
            state.asks,
            self.cfg.bot_large_order_pct,
        )
        for key in list(state.tracked):
            if key in current:
                continue
            order = state.tracked.pop(key)
            levels = state.bids if order.side == "bid" else state.asks
            if levels.get(order.price, 0.0) > 0:
                continue  # уровень уменьшился, но не исчез
            distance = abs(state.mid - order.price) / state.mid
            if distance > self.cfg.bot_proximity_pct:
                continue
            if order.near_since is None:
                continue
            if now - order.near_since > self.cfg.bot_cancel_window_sec:
                continue
            # Цена уже прошла уровень — это исполнение, а не отмена
            if order.side == "bid" and state.mid <= order.price:
                continue
            if order.side == "ask" and state.mid >= order.price:
                continue
            state.last_spoof = {
                "ts": now,
                "side": order.side,
                "price": order.price,
            }
        for (side, price), qty in current.items():
            key = (side, price)
            order = state.tracked.get(key)
            if order is None:
                distance = abs(state.mid - price) / state.mid
                state.tracked[key] = _TrackedOrder(
                    side=side,
                    price=price,
                    qty=qty,
                    first_seen=now,
                    near_since=(
                        now if distance <= self.cfg.bot_proximity_pct else None
                    ),
                    peak_qty=qty,
                )
            else:
                order.qty = qty
                order.peak_qty = max(order.peak_qty, qty)

    # ============================== BOT: сигнал ==============================

    def calc_bot_signals(self, symbol: str) -> BotSignal | None:
        """Проверить BOT_ACTIVITY по WS-состоянию символа."""
        if not self.cfg.bot_enabled:
            return None
        name = symbol.strip().upper()
        now = self._now()
        with self._lock:
            state = self._states.setdefault(name, _BotState())
            cutoff60 = now - TRADE_HISTORY_SEC
            while state.trades and state.trades[0][0] < cutoff60:
                state.trades.popleft()
            while state.quote_ts and state.quote_ts[0] < cutoff60:
                state.quote_ts.popleft()
            churn_cutoff = now - self.cfg.bot_churn_window_sec
            while state.churn_ts and state.churn_ts[0] < churn_cutoff:
                state.churn_ts.popleft()

            tape_speed = float(
                sum(1 for ts, _ in state.trades if ts >= now - 1.0),
            )
            trades60 = len(state.trades)
            qtr = len(state.quote_ts) / trades60 if trades60 else 0.0
            cluster_cutoff = now - self.cfg.bot_cluster_window_sec
            recent_qty = [
                round(qty, 8)
                for ts, qty in state.trades
                if ts >= cluster_cutoff
            ]
            clusters = max(Counter(recent_qty).values(), default=0)
            churn_events = len(state.churn_ts)
            trades_in_churn = sum(
                1 for ts, _ in state.trades if ts >= churn_cutoff
            )
            spoof = state.last_spoof
            if spoof is not None:
                state.last_spoof = None

        spoofing = spoof is not None
        via_tape = tape_speed >= self.cfg.bot_tape_speed and (
            qtr >= self.cfg.bot_qtr_min or clusters >= self.cfg.bot_cluster_size
        )
        clusters_signal = clusters >= self.cfg.bot_cluster_size
        churn_signal = (
            churn_events >= self.cfg.bot_churn_min and trades_in_churn == 0
        )
        triggered = via_tape or clusters_signal or spoofing or churn_signal
        if not triggered:
            self._filter_skip(
                name,
                "bot",
                f"tape={tape_speed:.0f} qtr={qtr:.1f} clusters={clusters} "
                f"churn={churn_events}",
            )
            return None

        confidence = 0.5
        if tape_speed >= self.cfg.bot_tape_speed:
            confidence += 0.1
        if qtr >= self.cfg.bot_qtr_min:
            confidence += 0.15
        if clusters_signal:
            confidence += 0.1
        if spoofing:
            confidence += 0.2
        if churn_signal:
            confidence += 0.15
        confidence = round(min(0.99, confidence), 2)

        return BotSignal(
            ts=_iso_utc(now),
            symbol=name,
            spot_available=self.check_spot_availability(name),
            tape_speed=round(tape_speed, 1),
            qtr=round(qtr, 2),
            identical_clusters=clusters,
            spoofing_detected=spoofing,
            spoofing_side=spoof["side"] if spoofing and spoof else None,
            spoofing_price=(
                float(spoof["price"]) if spoofing and spoof else None
            ),
            churn_events=churn_events,
            confidence=confidence,
        )

    # ============================== Цикл ==============================

    def _prepare_symbols(self) -> None:
        """Проверить спот и залогировать SPOT_CHECK по каждому символу."""
        for symbol in self.cfg.symbol_list:
            has_spot = self.check_spot_availability(symbol)
            basis_pct: float | None = None
            if has_spot:
                data = self._basis_fraction(symbol)
                if data is not None:
                    basis_pct = round(data[0] * 100.0, 4)
            self.jsonl.log(
                "SPOT_CHECK",
                symbol=symbol,
                has_spot=has_spot,
                basis_pct=basis_pct,
            )

    def scan_symbol(self, symbol: str) -> list[dict[str, Any]]:
        """Один проход по символу: whale + basis + bot (раздельно)."""
        name = symbol.strip().upper()
        emitted: list[dict[str, Any]] = []
        whale = self.calc_whale_signals(name)
        if whale is not None:
            self._emit(whale, "WHALE_SIGNAL")
            emitted.append(whale.to_dict())
        basis = self.calc_basis_signal(name)
        if basis is not None:
            self._emit(basis, "BASIS_DIVERGENCE")
            emitted.append(basis.to_dict())
        bot = self.calc_bot_signals(name)
        if bot is not None:
            self._emit(bot, "BOT_SIGNAL")
            emitted.append(bot.to_dict())
        return emitted

    def _scan_cycle(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for symbol in self.cfg.symbol_list:
            try:
                results.extend(self.scan_symbol(symbol))
            except Exception as exc:  # noqa: BLE001
                self._log_error(symbol, exc)
        self._save_state()
        return results

    def run_once(self) -> list[dict[str, Any]]:
        """Один проход по всем символам (REST-снапшот, без WS)."""
        self._sync_time()
        self._prepare_symbols()
        results = self._scan_cycle()
        self._save_state()
        return results

    def _save_state(self) -> None:
        """Сохранить состояние спот-проверок и базиса в STATE_FILE."""
        path = Path(self.cfg.state_file)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        payload = {
            "updated_at": _iso_utc(self._now()),
            "symbols": list(self.cfg.symbol_list),
            "has_spot": dict(self._has_spot),
            "basis_pct": {
                symbol: round(value * 100.0, 4)
                for symbol, value in self._basis_pct.items()
            },
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(path)
        except OSError as exc:
            logger.warning("state не сохранён: %s", exc)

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
                    trade_symbols = list(self._trade_symbols)
                    book_symbols = list(self._orderbook_symbols)
                for symbol in trade_symbols:
                    ws.trade_stream(symbol=symbol, callback=self.on_trade)
                for symbol in book_symbols:
                    ws.orderbook_stream(
                        depth=self.cfg.orderbook_depth,
                        symbol=symbol,
                        callback=self.on_orderbook_update,
                    )
                attempt = 0
                while not self._stop.is_set():
                    if not ws.is_connected():
                        raise ConnectionError("algobigg ws down")
                    time.sleep(0.5)
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    break
                delay = exponential_backoff(attempt, base=1.0, cap=60.0)
                attempt += 1
                self.jsonl.log("ERROR", source="ws", message=str(exc))
                logger.warning("algobigg WS: %s, retry %.1fс", exc, delay)
                time.sleep(delay)
            finally:
                self._ws = None
                if ws is not None:
                    try:
                        ws.exit()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("algobigg ws close: %s", exc)

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Запустить WS-поток и周期性 проверку сигналов."""
        self._stop.clear()
        self._sync_time()
        await asyncio.to_thread(self._prepare_symbols)
        for symbol in self.cfg.symbol_list:
            self.subscribe_trades(symbol)
            self.subscribe_orderbook(symbol)
        self._thread = threading.Thread(
            target=self._ws_loop,
            name="algobigg-scanner-ws",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "ActivityScanner запущен: %s, интервал=%.0fс, DRY_RUN=%s",
            ", ".join(self.cfg.symbol_list) or "(список пуст)",
            self.cfg.update_interval_sec,
            self.cfg.dry_run,
        )
        try:
            while not self._stop.is_set():
                if stop_event is not None and stop_event.is_set():
                    break
                try:
                    await asyncio.to_thread(self._scan_cycle)
                except Exception as exc:  # noqa: BLE001
                    self._log_error(None, exc)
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
        logger.info("ActivityScanner остановлен")
