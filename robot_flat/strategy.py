"""Стратегия robot_flat v3: сетка вокруг POC внутри VA-диапазона (M5).

| # | Правило | Параметры (.env) |
|---|---------|------------------|
| 1 | Профиль: POC + VAH/VAL (value area 70%) из последних 30 мин | POC_WINDOW_MIN, POC_REFRESH_MIN, VALUE_AREA_PCT |
| 2 | Пересчёт профиля каждый час (rolling) + форс по халту | POC_REFRESH_MIN |
| 3 | Тренд-гейт: ADX >= порога → новые входы запрещены | ADX_PERIOD, ADX_THRESHOLD |
| 4 | Сетка: от VAL (лонги) и от VAH (шорты) с шагом GRID_OFFSET_PCT | GRID_LEVELS, GRID_OFFSET_PCT |
| 5 | Вход: касание уровня сетки (лимит-эмуляция) | — |
| 6 | SL = 5% от самого крайнего ордера сета | BREAKOUT_PCT |
| 7 | TP1 (50%) = POC; TP2 (50%) = ближайший уровень обратной сетки − 1% к POC | TP_SPLIT, TP_OFFSET_PCT |
| 8 | BE: +3% от входа → стоп = вход (считают backtest/risk) | BE_TRIGGER_PCT |
| 9 | Гвард: вне диапазона > 10 мин → халт входов + форс-пересчёт POC | BREAKOUT_RETURN_MIN |

Сетка: GRID_LEVELS уровней от VAL для лонгов и GRID_LEVELS уровней от VAH
для шортов, со смещением ±GRID_OFFSET_PCT через уровень. Сторона занята,
пока позиции не закрыты полностью (on_position_closed) — максимум
GRID_LEVELS одновременно.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from core.bybit_client import Candle
from core.indicators import adx_di
from core.strategies import BaseStrategy, Signal
from core.volume_profile import compute_poc_va
from robot_flat.state import OpenPosition

MS_MIN = 60_000


@dataclass(frozen=True)
class Instruction:
    """Решение стратегии. Исполняет технический слой (order_flow)."""

    action: str  # "enter" | "exit"
    side: str = ""  # "long" | "short" (для enter)
    price: float | None = None  # уровень входа — цена лимитки (для enter)
    stop: float | None = None  # уровень SL (для enter)
    take: float | None = None  # уровень TP (для enter)
    reason: str = ""


@dataclass(frozen=True)
class FlatParams:
    """Параметры стратегии (из ``.env``, дефолты из таблицы в docstring)."""

    # --- профиль ---
    poc_window_min: int = 30
    poc_refresh_min: int = 60
    value_area_pct: float = 0.7
    profile_bins: int = 100
    # --- тренд-гейт ---
    adx_period: int = 14
    adx_threshold: float = 30.0
    # --- сетка ---
    grid_levels: int = 3
    grid_offset_pct: float = 0.02  # смещение уровней от VAL / VAH, доля цены
    # --- стоп/тейк ---
    breakout_pct: float = 0.05  # SL = 5% от самого крайнего ордера сета
    breakout_return_min: int = 10  # гвард: возврат в диапазон за 10 мин
    tp_offset_pct: float = 0.01  # TP2: на 1% ближе к POC
    tp_split: float = 0.5  # доля позиции на TP1 (POC)
    # --- риск-слой (читают backtest.py / risk.on_price) ---
    sl_pct: float = 0.0  # стоп считает стратегия (граница ±5%)
    be_trigger_pct: float = 0.03  # BE через 3% от входа
    be_offset_pct: float = 0.0  # стоп BE = вход
    trail_pct: float = 0.0

    @classmethod
    def from_env(cls) -> FlatParams:
        """Собрать параметры из окружения процесса."""
        return cls.from_values(os.environ)

    @classmethod
    def from_values(cls, values: Mapping[str, str]) -> FlatParams:
        """Собрать параметры из готового набора строковых значений.

        Нужен дашборду: скринер читает ``robot_flat/.env`` в обход
        ``os.environ``, но должен использовать ровно те же параметры, что и
        сам робот.

        Args:
            values: Отображение «имя параметра -> строковое значение».
        """

        def raw(name: str) -> str | None:
            value = values.get(name)
            if value is None or not str(value).strip():
                return None
            return str(value).strip()

        def num(name: str, default: float) -> float:
            value = raw(name)
            return default if value is None else float(value)

        def integer(name: str, default: int) -> int:
            value = raw(name)
            return default if value is None else int(float(value))

        return cls(
            poc_window_min=integer("POC_WINDOW_MIN", 30),
            poc_refresh_min=integer("POC_REFRESH_MIN", 60),
            value_area_pct=num("VALUE_AREA_PCT", 0.7),
            profile_bins=integer("PROFILE_BINS", 100),
            adx_period=integer("ADX_PERIOD", 14),
            adx_threshold=num("ADX_THRESHOLD", 30.0),
            grid_levels=integer("GRID_LEVELS", 3),
            grid_offset_pct=num("GRID_OFFSET_PCT", 0.02),
            breakout_pct=num("BREAKOUT_PCT", 0.05),
            breakout_return_min=integer("BREAKOUT_RETURN_MIN", 10),
            tp_offset_pct=num("TP_OFFSET_PCT", 0.01),
            tp_split=num("TP_SPLIT", 0.5),
            be_trigger_pct=num("BE_TRIGGER_PCT", 0.03),
        )

    def __post_init__(self) -> None:
        ints = {
            "POC_WINDOW_MIN": self.poc_window_min,
            "POC_REFRESH_MIN": self.poc_refresh_min,
            "PROFILE_BINS": self.profile_bins,
            "ADX_PERIOD": self.adx_period,
            "GRID_LEVELS": self.grid_levels,
            "BREAKOUT_RETURN_MIN": self.breakout_return_min,
        }
        for name, value in ints.items():
            if value < 1:
                raise ValueError(f"{name} должен быть >= 1")
        if not 0 < self.value_area_pct <= 1:
            raise ValueError("VALUE_AREA_PCT должен быть в (0, 1]")
        if self.adx_threshold < 0:
            raise ValueError("ADX_THRESHOLD не может быть < 0")
        if not 0 < self.grid_offset_pct < 1:
            raise ValueError("GRID_OFFSET_PCT должен быть в (0, 1)")
        if self.breakout_pct <= 0:
            raise ValueError("BREAKOUT_PCT должен быть > 0")
        if not 0 <= self.tp_offset_pct < 1:
            raise ValueError("TP_OFFSET_PCT должен быть в [0, 1)")
        if not 0 < self.tp_split < 1:
            raise ValueError("TP_SPLIT должен быть в (0, 1)")
        if not 0 <= self.sl_pct < 1:
            raise ValueError("SL_PCT должен быть в [0, 1)")
        if min(self.be_trigger_pct, self.be_offset_pct, self.trail_pct) < 0:
            raise ValueError("BE_TRIGGER / BE_OFFSET / TRAIL_PCT не могут быть < 0")


@dataclass(frozen=True)
class _Profile:
    """POC/VA на момент пересчёта (ts = open_time свечи)."""

    ts: int
    poc: float
    val: float
    vah: float


@dataclass(frozen=True)
class _Decision:
    """Внутреннее решение _eval (hold либо вход по уровню)."""

    kind: str  # "hold" | "enter"
    side: str = ""
    level: float = 0.0
    stop: float = 0.0
    tp1: float = 0.0
    tp2: float = 0.0
    reason: str = ""


class FlatStrategy(BaseStrategy):
    """Сетка вокруг POC в VA-диапазоне; ADX-гейт, гвард 5%/10 мин."""

    name = "flat"
    #: сколько закрытых свечей нужно бэктесту до первого решения
    _min_warmup = 60
    #: окно индикаторов (ADX) в бэктесте
    _max_lookback = 120

    def __init__(self, params: FlatParams | None = None) -> None:
        self.params = params if params is not None else FlatParams.from_env()
        self._profile: _Profile | None = None
        self._breakout_since: int | None = None
        # занятые уровни по сторонам (сбрасываются при опустошении стороны)
        self._book: dict[str, set[float]] = {"long": set(), "short": set()}

    @property
    def profile(self) -> _Profile | None:
        """Последний профиль POC/VA (для скринера дашборда)."""
        return self._profile

    # ==================== профиль и сетка ====================

    def _refresh(self, candles: list[Candle], t: int) -> bool:
        """Пересчитать профиль из последних POC_WINDOW_MIN минут.

        Returns:
            True — профиль есть (или старый остался); False — данных нет.
        """
        window_ms = self.params.poc_window_min * MS_MIN
        recent = [c for c in candles if c.open_time > t - window_ms]
        levels = compute_poc_va(
            recent,
            num_bins=self.params.profile_bins,
            pct=self.params.value_area_pct,
        )
        if levels is None:
            return self._profile is not None
        poc, val, vah = levels
        self._profile = _Profile(ts=t, poc=poc, val=val, vah=vah)
        self._breakout_since = None
        return True

    def _grid(self, p: _Profile) -> tuple[list[float], list[float]]:
        """Уровни сетки: (longs, shorts) по возрастанию цены.

        Лонги от VAL: VAL, VAL±offset, VAL±offset, ...
        Шорты от VAH: VAH, VAH±offset, VAH±offset, ...
        Первый уровень — на самой границе (VAL / VAH), остальные чередуются
        +offset / -offset от границы.
        """
        n = self.params.grid_levels
        offset = self.params.grid_offset_pct
        if p.vah <= p.val:
            return [], []

        longs = [p.val]
        for k in range(1, n):
            sign = 1.0 if k % 2 == 1 else -1.0
            longs.append(p.val * (1.0 + offset * sign))

        shorts = [p.vah]
        for k in range(1, n):
            sign = 1.0 if k % 2 == 1 else -1.0
            shorts.append(p.vah * (1.0 + offset * sign))

        return sorted(longs), sorted(shorts)

    # ==================== ядро решений ====================

    def _eval(self, candles: list[Candle]) -> _Decision:
        """Общая логика для check_signal (бэктест) и decide (живой цикл).

        Сайд-эффект: при входе уровень добавляется в книгу стороны.
        """
        p = self.params
        if len(candles) < max(p.adx_period * 2, 12):
            return _Decision("hold", reason="мало свечей")
        bar = candles[-1]
        t = bar.open_time
        highs = [c.high for c in candles]
        lows = [c.low for c in candles]
        closes = [c.close for c in candles]
        adx_s, _, _ = adx_di(highs, lows, closes, p.adx_period)
        if len(adx_s) < 2:
            return _Decision("hold", reason="ADX не посчитался")
        adx = adx_s[-1]

        # 1) часовой rolling-пересчёт профиля
        need_refresh = self._profile is None or (
            t - self._profile.ts >= p.poc_refresh_min * MS_MIN
        )
        if need_refresh and not self._refresh(candles, t):
            return _Decision("hold", reason="профиль не построился")
        prof = self._profile
        if prof is None:
            return _Decision("hold", reason="нет профиля")

        # 2) гвард: вне диапазона дольше лимита → халт + форс-пересчёт
        outside = bar.close < prof.val or bar.close > prof.vah
        if outside:
            if self._breakout_since is None:
                self._breakout_since = t
            elif t - self._breakout_since >= p.breakout_return_min * MS_MIN:
                self._refresh(candles, t)
                return _Decision(
                    "hold",
                    reason="халт: вне диапазона > 10м, POC пересчитан",
                )
            # входов вне VA нет — ждём возврата или халта
            return _Decision("hold", reason=f"вне диапазона, ADX {adx:.1f}")
        self._breakout_since = None

        # 3) тренд-гейт: во флейте не торгуемся
        if adx >= p.adx_threshold:
            return _Decision(
                "hold",
                reason=f"тренд: ADX {adx:.1f} >= {p.adx_threshold}",
            )

        # 4) сетка: касание свободного уровня (ближайший к POC)
        longs, shorts = self._grid(prof)
        side = ""
        level = 0.0
        long_cands = [
            lv
            for lv in longs
            if lv not in self._book["long"] and bar.low <= lv <= bar.high
        ]
        if long_cands and len(self._book["long"]) < p.grid_levels:
            side, level = "long", max(long_cands)  # ближе к POC = выше
        else:
            short_cands = [
                lv
                for lv in shorts
                if lv not in self._book["short"] and bar.low <= lv <= bar.high
            ]
            if short_cands and len(self._book["short"]) < p.grid_levels:
                side, level = "short", min(short_cands)  # ближе к POC = ниже
        if not side:
            if (
                len(self._book["long"]) >= p.grid_levels
                or len(self._book["short"]) >= p.grid_levels
            ):
                return _Decision("hold", reason="сетка стороны заполнена")
            return _Decision("hold", reason=f"уровней не коснулись, ADX {adx:.1f}")

        # 5) стоп/тейки: SL за самым крайним ордером сетки ±5%, TP1 = POC,
        #    TP2 = ближайший уровень ОБРАТНОЙ сетки, сдвинутый к POC
        if side == "long":
            stop = min(longs) * (1.0 - p.breakout_pct)
            tp1 = prof.poc
            tp2 = tp1
            if shorts:
                tp2 = max(min(shorts) * (1.0 - p.tp_offset_pct), tp1)
        else:
            stop = max(shorts) * (1.0 + p.breakout_pct)
            tp1 = prof.poc
            tp2 = tp1
            if longs:
                tp2 = min(max(longs) * (1.0 + p.tp_offset_pct), tp1)
        self._book[side].add(level)
        return _Decision(
            "enter",
            side=side,
            level=level,
            stop=stop,
            tp1=tp1,
            tp2=tp2,
            reason=(
                f"grid {side} @ {level:.6g}, ADX {adx:.1f}, "
                f"POC {prof.poc:.6g} [{prof.val:.6g}..{prof.vah:.6g}]"
            ),
        )

    # ==================== живой цикл ====================

    def decide(
        self,
        candles: list[Candle],
        position: OpenPosition | None,
    ) -> Instruction | None:
        """Решение живого цикла order_flow (одна позиция за раз).

        Args:
            candles: свечи рабочего ТФ (старые → новые, последняя закрытая).
            position: открытая позиция или None.

        Returns:
            Instruction("enter") либо None = hold (SL/TP делает биржа).
        """
        if position is not None:
            return None  # позиция под SL/TP/гвардом — не мешаем
        # позиций нет → книги сторон чисты (в live закрытия приходят сюда)
        self._book["long"].clear()
        self._book["short"].clear()
        d = self._eval(candles)
        if d.kind != "enter":
            return None
        return Instruction(
            action="enter",
            side=d.side,
            price=d.level,
            stop=d.stop,
            take=d.tp1,
            reason=d.reason,
        )

    # ==================== бэктест ====================

    def check_signal(self, candles: list[Candle]) -> Signal:
        """Хук ``backtest.py --strategy flat``.

        Args:
            candles: свечи рабочего ТФ от старых к новым.

        Returns:
            Signal(buy/sell/hold): entry_price = уровень сетки,
            SL = граница VA ±5%, TP1 = POC (tp_split), TP2 = обратная
            сетка −1% (остаток позиции).
        """
        if not candles:
            return Signal(action="hold", reason="нет свечей")
        d = self._eval(candles)
        if d.kind != "enter":
            return Signal(action="hold", reason=d.reason)
        return Signal(
            action="buy" if d.side == "long" else "sell",
            reason=d.reason,
            stop_loss=d.stop,
            take_profit=d.tp1,
            entry_price=d.level,
            take_profit2=d.tp2,
            tp_split=self.params.tp_split,
        )

    def on_position_closed(self, direction: str) -> None:
        """Сторона опустела (SL/TP) — освободить её книгу уровней."""
        self._book[direction].clear()
