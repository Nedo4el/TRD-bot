"""JSON-состояние robot_trend."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

from core.utils import read_json_file

logger = logging.getLogger(__name__)

PHASE_IDLE = "IDLE"
PHASE_IN_POSITION = "IN_POSITION"
PHASE_STOPPED = "STOPPED"
# версия схемы state.json: старше кода — не запускаемся, младше — мигрируем
SCHEMA_VERSION = 2


@dataclass
class OpenOrder:
    """Выставленная лимитная заявка до подтверждения филла."""

    order_id: str
    side: str
    qty: float
    limit_price: float
    stop_loss: float = 0.0
    take_profit: float = 0.0
    sl_pct: float = 0.0
    take_pct: float = 0.0
    created_at: float = 0.0
    expires_at: float = 0.0
    link_id: str = ""


@dataclass
class OpenPosition:
    """Открытая позиция (long или short)."""

    entry_price: float
    qty: float
    side: str = "long"
    stop_loss: float | None = None
    take_profit: float | None = None
    opened_at: float = 0.0
    # BE/trail: пик цены с момента входа и состояние безубытка
    peak_price: float = 0.0
    be_active: bool = False
    partial_done: bool = False
    # новый стоп: мягкий виртуальный уровень и флаг включения пивота
    soft_stop: float = 0.0
    trail_armed: bool = False


@dataclass
class TrendState:
    """Полное состояние бота для JSON."""

    phase: str = PHASE_IDLE
    position: OpenPosition | None = None
    pending: OpenOrder | None = None
    session_pnl: float = 0.0
    peak_session_pnl: float = 0.0
    kill: bool = False
    # COOLDOWN_SEC: время последнего закрытия позиции (unix, с; 0 = не было)
    last_close_at: float = 0.0
    # дневной стоп-кран: счётчики текущих суток (UTC)
    day: str = ""  # "YYYY-MM-DD" по UTC
    day_pnl: float = 0.0
    day_trades: int = 0
    # серия убытков в одну сторону: сторона, счётчик и окно блокировки (unix, с)
    stop_streak_side: str = ""
    stop_streak: int = 0
    lock_until: float = 0.0
    # причина ожидания входа (почему ордер не выставлен на текущем тике)
    hold_reason: str = ""
    symbol: str = ""  # инструмент, которому принадлежит state
    schema_version: int = SCHEMA_VERSION


class StateStore:
    """Атомарный JSON-стор для TrendState."""

    def __init__(self, path: Path, symbol: str = "") -> None:
        self.path = path
        self.symbol = symbol
        self._lock = asyncio.Lock()
        self.state = TrendState()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            logger.info("state %s не найден — чистый старт", self.path)
            return
        try:
            raw = read_json_file(self.path)
            position = raw.get("position")
            pending = raw.get("pending")
            self.state = TrendState(
                phase=raw.get("phase", PHASE_IDLE),
                position=OpenPosition(**position) if position else None,
                pending=OpenOrder(**pending) if pending else None,
                session_pnl=float(raw.get("session_pnl", 0.0)),
                peak_session_pnl=float(raw.get("peak_session_pnl", 0.0)),
                kill=bool(raw.get("kill", False)),
                last_close_at=float(raw.get("last_close_at", 0.0)),
                day=str(raw.get("day", "")),
                day_pnl=float(raw.get("day_pnl", 0.0)),
                day_trades=int(raw.get("day_trades", 0)),
                stop_streak_side=str(raw.get("stop_streak_side", "")),
                stop_streak=int(raw.get("stop_streak", 0)),
                lock_until=float(raw.get("lock_until", 0.0)),
                hold_reason=str(raw.get("hold_reason", "")),
                symbol=str(raw.get("symbol", "")),
                schema_version=int(raw.get("schema_version", SCHEMA_VERSION)),
            )
            logger.info("state восстановлен: phase=%s", self.state.phase)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("state повреждён (%s) — с нуля", exc)
            self.state = TrendState()
        self.check_symbol()

    def check_symbol(self) -> None:
        """Отказаться работать, если state принадлежит другому инструменту."""
        stored = self.state.symbol
        if stored and self.symbol and stored != self.symbol:
            raise ValueError(
                f"state от другого инструмента: stored={stored} "
                f"config={self.symbol} ({self.path})"
            )
        if self.state.schema_version > SCHEMA_VERSION:
            raise ValueError(
                f"state новее кода: schema={self.state.schema_version} "
                f"code={SCHEMA_VERSION} ({self.path})"
            )

    async def save(self) -> None:
        async with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.symbol:
                self.state.symbol = self.symbol
            self.state.schema_version = SCHEMA_VERSION
            tmp = self.path.with_suffix(".tmp")
            payload = asdict(self.state)
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)

    def snapshot(self) -> dict[str, object]:
        return asdict(self.state)
