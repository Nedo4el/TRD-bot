"""Хранилище последних сигналов и статусов скринеров."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from core.logger import get_logger
from dashboard.config import DATA_DIR, STATE_FILE, ScreenerSpec
from dashboard.models import Signal
from dashboard.progress import snapshot as progress_snapshot

logger = get_logger(__name__)

SIGNAL_TTL_SEC = 24 * 3600


def now_iso() -> str:
    """Текущее время в UTC (ISO-8601)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_fresh(found_at: str) -> bool:
    """Сигнал не старше TTL — иначе после рестарта показывать его нельзя."""
    try:
        stamp = datetime.fromisoformat(found_at)
    except (TypeError, ValueError):
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    return age <= SIGNAL_TTL_SEC


@dataclass(slots=True)
class ScreenerStatus:
    """Состояние одного скринера."""

    name: str
    title: str
    interval_sec: int
    running: bool = False
    last_run_at: str | None = None
    duration_sec: float | None = None
    next_run_at: str | None = None
    count: int = 0
    scanned: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Сериализовать статус в dict."""
        return asdict(self)


class SignalStore:
    """Потокобезопасное (в рамках event loop) хранилище."""

    def __init__(self, specs: list[ScreenerSpec]) -> None:
        self._specs = {spec.name: spec for spec in specs}
        self._signals: dict[str, list[Signal]] = {spec.name: [] for spec in specs}
        self._status = {
            spec.name: ScreenerStatus(
                name=spec.name,
                title=spec.title,
                interval_sec=spec.interval_sec,
            )
            for spec in specs
        }
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._load()

    def mark_running(self, name: str) -> None:
        """Пометить скринер как «сканирует»."""
        status = self._status.get(name)
        if status is not None:
            status.running = True

    def set_result(
        self,
        name: str,
        signals: list[Signal],
        duration_sec: float,
        next_run_at: str,
    ) -> None:
        """Сохранить результаты успешного прогона.

        Пустой результат (биржа временно не отдала данные) не стирает
        кэш старых сигналов — иначе после сбоя Bybit на дашборде пропадут
        все сигналы.
        """
        status = self._status.get(name)
        if status is not None:
            status.running = False
            status.last_run_at = now_iso()
            status.duration_sec = round(duration_sec, 1)
            status.next_run_at = next_run_at
            status.error = None
        if not signals:
            # У «доски» сигналов пустой ответ — это сбой биржи, кэш не
            # стираем. У «живых» сигналов (POC: цена в зоне) пустой список —
            # факт «сигналов сейчас нет», поэтому список очищаем.
            if self._specs[name].live_signals:
                self._signals[name] = []
                if status is not None:
                    status.count = 0
            self._persist()
            return
        unique: dict[str, Signal] = {}
        for signal in signals:
            previous = unique.get(signal.symbol)
            if previous is None or (signal.score or 0) > (previous.score or 0):
                unique[signal.symbol] = signal
        # Закреплённые сигналы остаются избранными и после нового скана.
        pinned_symbols = {
            signal.symbol
            for signal in self._signals.get(name, [])
            if signal.pinned
        }
        if pinned_symbols:
            for symbol, signal in unique.items():
                if symbol in pinned_symbols:
                    signal.pinned = True
        ordered = sorted(
            unique.values(),
            key=lambda signal: signal.score or 0,
            reverse=True,
        )
        self._signals[name] = ordered
        if status is not None:
            status.count = len(ordered)
        self._persist()

    def set_error(
        self,
        name: str,
        error: str,
        duration_sec: float,
        next_run_at: str,
    ) -> None:
        """Зафиксировать ошибку прогона."""
        status = self._status.get(name)
        if status is not None:
            status.running = False
            status.last_run_at = now_iso()
            status.duration_sec = round(duration_sec, 1)
            status.next_run_at = next_run_at
            status.error = error[:500]
        self._persist()

    def set_scanned(self, name: str, scanned: int) -> None:
        """Запомнить, сколько монет проверено в последнем прогоне."""
        status = self._status.get(name)
        if status is not None:
            status.scanned = max(0, scanned)

    def set_cancelled(self, name: str, duration_sec: float) -> None:
        """Зафиксировать остановленный вручную прогон (сигналы не трогаем)."""
        status = self._status.get(name)
        if status is not None:
            status.running = False
            status.last_run_at = now_iso()
            status.duration_sec = round(duration_sec, 1)
            status.next_run_at = ""
            status.error = None
        self._persist()

    def clear_signals(self, keep_pinned: bool = False) -> int:
        """Убрать сигналы со всех скринеров; вернуть, сколько было.

        Args:
            keep_pinned: если True — закрепленные сигналы не удаляются.
        """
        cleared = 0
        for name in self._signals:
            items = self._signals[name]
            if keep_pinned:
                kept = [s for s in items if s.pinned]
                cleared += len(items) - len(kept)
                self._signals[name] = kept
            else:
                cleared += len(items)
                self._signals[name] = []
            if status := self._status.get(name):
                status.count = len(self._signals[name])
        self._persist()
        logger.info("Сигналы очищены: %s (keep_pinned=%s)", cleared, keep_pinned)
        return cleared

    def clear_screener(self, name: str, keep_pinned: bool = True) -> int:
        """Убрать сигналы одного скринера; вернуть, сколько удалено."""
        items = self._signals.get(name)
        if items is None:
            return 0
        if keep_pinned:
            kept = [s for s in items if s.pinned]
            cleared = len(items) - len(kept)
            self._signals[name] = kept
        else:
            cleared = len(items)
            self._signals[name] = []
        if status := self._status.get(name):
            status.count = len(self._signals[name])
        self._persist()
        logger.info("Сигналы %s очищены: %s (keep_pinned=%s)", name, cleared, keep_pinned)
        return cleared

    def pin_signal(self, screener: str, symbol: str, pinned: bool) -> bool:
        """Закрепить/открепить сигнал по скринеру и символу."""
        for signal in self._signals.get(screener, []):
            if signal.symbol == symbol:
                signal.pinned = pinned
                self._persist()
                return True
        return False

    def delete_signal(self, screener: str, symbol: str) -> bool:
        """Удалить один сигнал по скринеру и символу."""
        items = self._signals.get(screener, [])
        for i, signal in enumerate(items):
            if signal.symbol == symbol:
                items.pop(i)
                if status := self._status.get(screener):
                    status.count = len(items)
                self._persist()
                return True
        return False

    def snapshot(self) -> dict[str, Any]:
        """Собрать снимок для API."""
        signals = [
            signal.to_dict()
            for name in self._specs
            for signal in self._signals.get(name, [])
        ]
        statuses = []
        for status in self._status.values():
            item = status.to_dict()
            item["progress"] = progress_snapshot(status.name)
            statuses.append(item)
        errors = sum(1 for status in self._status.values() if status.error)
        return {
            "generated_at": now_iso(),
            "total_signals": len(signals),
            "screeners_total": len(statuses),
            "screeners_with_errors": errors,
            "signals": signals,
            "screeners": statuses,
        }

    def _payload(self) -> dict[str, Any]:
        return {
            "updated_at": now_iso(),
            "signals": {
                name: [signal.to_dict() for signal in signals]
                for name, signals in self._signals.items()
            },
            "screeners": {
                name: status.to_dict() for name, status in self._status.items()
            },
        }

    def _persist(self) -> None:
        """Атомарно записать снимок на диск."""
        temp = STATE_FILE.with_suffix(".tmp")
        try:
            temp.write_text(
                json.dumps(self._payload(), ensure_ascii=False),
                encoding="utf-8",
            )
            temp.replace(STATE_FILE)
        except OSError as exc:
            logger.warning("Не удалось сохранить снимок дашборда: %s", exc)

    def _load(self) -> None:
        """Восстановить последний снимок после рестарта."""
        if not STATE_FILE.exists():
            return
        try:
            payload = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Не удалось прочитать снимок дашборда: %s", exc)
            return
        for name, items in payload.get("signals", {}).items():
            if name not in self._signals:
                continue
            restored: list[Signal] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                try:
                    signal = Signal(**item)
                except TypeError:
                    continue
                if _is_fresh(signal.found_at):
                    restored.append(signal)
            self._signals[name] = restored
        for name, item in payload.get("screeners", {}).items():
            status = self._status.get(name)
            if status is None or not isinstance(item, dict):
                continue
            status.last_run_at = item.get("last_run_at")
            status.duration_sec = item.get("duration_sec")
            status.next_run_at = None  # сканы только вручную — расписания нет
            status.count = len(self._signals.get(name, []))
            status.error = item.get("error")
            status.running = False
