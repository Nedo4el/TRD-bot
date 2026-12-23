"""Приёмник POC-сигналов и тумблер AUTO_TRADE для дашборда.

Скринер отправляет сигнал на ``POST /api/signal``. Дашборд хранит последние
сигналы в JSON и показывает их двумя списками: «ожидает подтверждения»
(``AUTO_TRADE=false``) и «в работе» (подтверждён пользователем или
``AUTO_TRADE=true``). Флаг AUTO_TRADE читается на каждый запрос, поэтому
переключается без перезапуска сервера.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from core.logger import get_logger
from dashboard.config import DATA_DIR
from dashboard.robots import get_robot_symbols
from dashboard.store import now_iso

logger = get_logger(__name__)

POC_SIGNALS_FILE = DATA_DIR / "poc_signals.json"
AUTO_TRADE_FILE = DATA_DIR / "auto_trade.json"
MAX_RECORDS = 200
STATE_PENDING = "pending"
STATE_ACTIVE = "active"
STATE_EXPIRED = "expired"
DEFAULT_TTL_MIN = 120
# Порог «сигнал устарел» для active: 12 ч — как ENTRY_TTL_SEC робота POC.
DEFAULT_ACTIVE_STALE_MIN = 720


def _ttl_minutes() -> int:
    """Срок жизни неподтверждённого сигнала в минутах (POC_SIGNAL_TTL_MIN)."""
    raw = os.getenv("POC_SIGNAL_TTL_MIN", "").strip()
    try:
        return max(1, int(raw)) if raw else DEFAULT_TTL_MIN
    except ValueError:
        return DEFAULT_TTL_MIN


def _active_stale_minutes() -> int:
    """Порог «active устарел» в минутах (POC_ACTIVE_STALE_MIN)."""
    raw = os.getenv("POC_ACTIVE_STALE_MIN", "").strip()
    try:
        return max(1, int(raw)) if raw else DEFAULT_ACTIVE_STALE_MIN
    except ValueError:
        return DEFAULT_ACTIVE_STALE_MIN


def _received_at(record: PocSignalRecord) -> datetime | None:
    """Время приёма сигнала (UTC); None — метка битая."""
    try:
        stamp = datetime.fromisoformat(record.received_at)
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _is_stale(record: PocSignalRecord, limit: datetime) -> bool:
    """Active-сигнал старше порога: сетка по нему уже не гарантирована."""
    if record.state != STATE_ACTIVE:
        return False
    received = _received_at(record)
    return received is None or received < limit


@dataclass(slots=True)
class AutoTradeFlag:
    """Режим торговли: false — ждать подтверждения, true — торговать сразу."""

    auto_trade: bool = False

    @classmethod
    def load(cls) -> AutoTradeFlag:
        """Прочитать флаг с диска; ошибка чтения — безопасный false."""
        try:
            raw = json.loads(AUTO_TRADE_FILE.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return cls()
        return cls(auto_trade=bool(raw.get("auto_trade", False)))

    def save(self) -> None:
        """Атомарно записать флаг."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        temp = AUTO_TRADE_FILE.with_suffix(".tmp")
        temp.write_text(
            json.dumps({"auto_trade": self.auto_trade}, ensure_ascii=False),
            encoding="utf-8",
        )
        temp.replace(AUTO_TRADE_FILE)


def _managed_symbols() -> frozenset[str]:
    """Монеты robot_yrovni_D: их POC-сигналы торгуются без подтверждения."""
    return frozenset(get_robot_symbols("robot_yrovni_D"))


@dataclass(slots=True)
class PocSignalRecord:
    """Принятый сигнал скринера и его состояние в дашборде."""

    signal_id: str
    symbol: str
    direction: str
    entry_price: float
    price: float
    distance_pct: float
    zone_pct: float
    ts: str
    received_at: str
    state: str
    members: list[float] = field(default_factory=list)
    windows: list[str] = field(default_factory=list)
    volume: float = 0.0
    confirmed_at: str | None = None
    pinned: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Сериализовать запись для JSON-API."""
        return asdict(self)


class PocSignalStore:
    """Последние POC-сигналы: дедуп по ``signal_id``, состояния pending/active."""

    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._records: list[PocSignalRecord] = []
        self._load()

    def add(self, payload: dict[str, Any]) -> tuple[PocSignalRecord, bool]:
        """Принять сигнал; вернуть запись и признак «создан новый».

        На одну монету оставляем только один актуальный сигнал: если для
        tego samego символа уже есть pending/active, старый помечается
        expired, чтобы в дашборде не висело два сигнала рядом.
        """
        signal_id = str(payload.get("signal_id") or "")
        existing = self._find(signal_id)
        if existing is not None:
            return existing, False
        symbol = str(payload["symbol"]).upper()
        # старые сигналы по тому же символу — в архив
        for record in self._records:
            if record.symbol == symbol and record.state in (
                STATE_PENDING,
                STATE_ACTIVE,
            ):
                record.state = STATE_EXPIRED
        auto = AutoTradeFlag.load().auto_trade
        managed = symbol in _managed_symbols()
        record = PocSignalRecord(
            signal_id=signal_id,
            symbol=symbol,
            direction=str(payload["direction"]).lower(),
            entry_price=float(payload["entry_price"]),
            price=float(payload.get("price", 0.0)),
            distance_pct=float(payload.get("distance_pct", 0.0)),
            zone_pct=float(payload.get("zone_pct", 0.10)),
            ts=str(payload.get("ts", "")),
            received_at=now_iso(),
            state=STATE_ACTIVE if auto or managed else STATE_PENDING,
            members=[float(price) for price in payload.get("members", [])],
            windows=[str(name) for name in payload.get("windows", [])],
            volume=float(payload.get("volume", 0.0)),
        )
        self._records.insert(0, record)
        self._records = self._records[:MAX_RECORDS]
        self._persist()
        logger.info(
            "POC-сигнал %s: %s %s @ %.10g (%s)",
            record.signal_id,
            record.symbol,
            record.direction,
            record.entry_price,
            record.state,
        )
        return record, True

    def confirm(self, signal_id: str) -> PocSignalRecord | None:
        """Подтвердить сигнал: pending -> active (идемпотентно)."""
        record = self._find(signal_id)
        if record is None:
            return None
        if record.state == STATE_PENDING:
            record.state = STATE_ACTIVE
            record.confirmed_at = now_iso()
            self._persist()
            logger.info("POC-сигнал %s подтверждён", signal_id)
        return record

    def clear(self, keep_pinned: bool = False) -> int:
        """Убрать все сигналы из списка; вернуть, сколько было.

        Args:
            keep_pinned: если True — закрепленные сигналы не удаляются.
        """
        cleared = len(self._records)
        if keep_pinned:
            kept = [r for r in self._records if r.pinned]
            cleared = len(self._records) - len(kept)
            self._records = kept
        else:
            self._records = []
        self._persist()
        logger.info("POC-сигналы очищены: %s (keep_pinned=%s)", cleared, keep_pinned)
        return cleared

    def pin_signal(self, signal_id: str, pinned: bool) -> bool:
        """Закрепить/открепить POC-сигнал по signal_id."""
        record = self._find(signal_id)
        if record is None:
            return False
        record.pinned = pinned
        self._persist()
        return True

    def get_symbol(self, signal_id: str) -> str | None:
        """Тикер сигнала по signal_id (для списка наблюдения)."""
        record = self._find(signal_id)
        return record.symbol if record is not None else None

    def delete_signal(self, signal_id: str) -> bool:
        """Удалить один POC-сигнал по signal_id."""
        for i, record in enumerate(self._records):
            if record.signal_id == signal_id:
                self._records.pop(i)
                self._persist()
                return True
        return False

    def snapshot(self) -> dict[str, Any]:
        """Снимок для дашборда: флаг режима, счётчики и список сигналов."""
        changed = self._activate_managed()
        changed = self._expire_pending() or changed
        if changed:
            self._persist()
        stale_min = _active_stale_minutes()
        limit = datetime.now(timezone.utc) - timedelta(minutes=stale_min)
        pending = 0
        active = 0
        active_stale = 0
        signals: list[dict[str, Any]] = []
        for item in self._records:
            stale = _is_stale(item, limit)
            if item.state == STATE_PENDING:
                pending += 1
            elif item.state == STATE_ACTIVE:
                active += 1
                if stale:
                    active_stale += 1
            data = item.to_dict()
            data["stale"] = stale
            signals.append(data)
        return {
            "generated_at": now_iso(),
            "auto_trade": AutoTradeFlag.load().auto_trade,
            "pending": pending,
            "active": active,
            "active_stale": active_stale,
            "active_stale_min": stale_min,
            "signals": signals,
        }

    def latest_by_symbol(self) -> dict[str, dict[str, Any]]:
        """Последний сигнал по каждой монете (для вкладки «Роботы»).

        Записи хранятся новыми первыми, поэтому первая встреченная — свежайшая.
        """
        changed = self._activate_managed()
        changed = self._expire_pending() or changed
        if changed:
            self._persist()
        stale_min = _active_stale_minutes()
        limit = datetime.now(timezone.utc) - timedelta(minutes=stale_min)
        latest: dict[str, dict[str, Any]] = {}
        for item in self._records:
            if item.symbol in latest:
                continue
            latest[item.symbol] = {
                "state": item.state,
                "stale": _is_stale(item, limit),
                "ts": item.ts,
                "received_at": item.received_at,
                "direction": item.direction,
            }
        return latest

    def _activate_managed(self) -> bool:
        """Pending-сигналы монет робота уровней перевести в active.

        Правило: монета, добавленная в робота, торгуется сразу — ручное
        подтверждение нужно только для монет вне его списка.
        """
        managed = _managed_symbols()
        if not managed:
            return False
        changed = False
        for record in self._records:
            if record.state != STATE_PENDING or record.symbol not in managed:
                continue
            record.state = STATE_ACTIVE
            record.confirmed_at = record.confirmed_at or now_iso()
            changed = True
            logger.info(
                "POC-сигнал %s авто-подтверждён: %s в robot_yrovni_D",
                record.signal_id,
                record.symbol,
            )
        return changed

    def _expire_pending(self) -> bool:
        """Пометить устаревшие pending как expired; вернуть, были ли изменения."""
        ttl = _ttl_minutes()
        limit = datetime.now(timezone.utc) - timedelta(minutes=ttl)
        changed = False
        for record in self._records:
            if record.state != STATE_PENDING:
                continue
            received = _received_at(record)
            if received is None or received < limit:
                record.state = STATE_EXPIRED
                changed = True
                logger.info("POC-сигнал %s истёк (TTL %s мин)", record.signal_id, ttl)
        return changed

    def _find(self, signal_id: str) -> PocSignalRecord | None:
        return next(
            (item for item in self._records if item.signal_id == signal_id),
            None,
        )

    def _persist(self) -> None:
        """Атомарно записать список сигналов на диск."""
        temp = POC_SIGNALS_FILE.with_suffix(".tmp")
        try:
            temp.write_text(
                json.dumps(
                    {"signals": [item.to_dict() for item in self._records]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            temp.replace(POC_SIGNALS_FILE)
        except OSError as exc:
            logger.warning("Не удалось сохранить POC-сигналы: %s", exc)

    def _load(self) -> None:
        """Восстановить сигналы после рестарта дашборда."""
        if not POC_SIGNALS_FILE.exists():
            return
        try:
            payload = json.loads(POC_SIGNALS_FILE.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Не удалось прочитать POC-сигналы: %s", exc)
            return
        restored: list[PocSignalRecord] = []
        for item in payload.get("signals", []):
            if not isinstance(item, dict):
                continue
            try:
                restored.append(PocSignalRecord(**item))
            except TypeError:
                continue
        self._records = restored[:MAX_RECORDS]
