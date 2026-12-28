"""Редактирование `.env`-параметров скринеров из дашборда.

Каждый скринер (кроме «Все монеты») читает фильтры монет и параметры
стратегии из своего `.env`. Модуль описывает, какие поля безопасно править
из UI, валидирует значения и обновляет только нужные строки, сохраняя
комментарии и порядок остальных настроек.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.logger import get_logger
from dashboard.config import PROJECT_ROOT, SCREENERS_BY_NAME, ScreenerEnv

logger = get_logger(__name__)

_ENV_LINE = re.compile(
    r"^\s*(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"(?P<value>.*?)(?P<comment>\s+#.*)?$"
)
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,24}$")
_MAX_TEXT = 300

# Топ-10 ликвидных монет по умолчанию исключаются из сканирования вкладок,
# чтобы не забивать результаты अत्यвно популярными парами.
TOP10_COINS = (
    "BTCUSDT",
    "ETHUSDT",
    "BNBUSDT",
    "SOLUSDT",
    "XRPUSDT",
    "DOGEUSDT",
    "ADAUSDT",
    "AVAXUSDT",
    "DOTUSDT",
    "LINKUSDT",
)
TOP10_COINS_STR = ",".join(TOP10_COINS)


@dataclass(frozen=True, slots=True)
class EnvField:
    """Описание одного редактируемого параметра `.env`."""

    key: str
    label: str
    kind: str = "text"
    default: str = ""
    minimum: float | None = None
    maximum: float | None = None
    help: str = ""
    choices: tuple[str, ...] = ()

    def to_dict(self, value: str) -> dict[str, Any]:
        """Сериализовать поле вместе с текущим значением для UI."""
        shown = value
        if self.kind == "pct":
            # в .env храним долю (0.003), в UI показываем проценты (0.3)
            try:
                shown = f"{float(value) * 100:g}"
            except (TypeError, ValueError):
                shown = value
        elif self.kind in ("int", "number"):
            # крупные суммы показываем с разделителями тысяч: 50,000,000
            try:
                number = float(value)
            except (TypeError, ValueError):
                pass
            else:
                if abs(number) >= 1000:
                    shown = f"{int(number):,}" if number.is_integer() else f"{number:,}"
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "value": shown,
            "default": self.default,
            "min": self.minimum,
            "max": self.maximum,
            "help": self.help,
            "choices": list(self.choices),
        }


_COMMON_COINS = (
    EnvField(
        "MIN_TURNOVER_24H",
        "Мин. оборот 24ч ($)",
        "number",
        "10000000",
        0,
        10_000_000_000,
    ),
    EnvField(
        "MAX_TURNOVER_24H",
        "Макс. оборот 24ч ($, 0 = без лимита)",
        "number",
        "0",
        0,
        10_000_000_000,
    ),
    EnvField(
        "MAX_PRICE",
        "Макс. цена монеты ($, 0 = без лимита)",
        "number",
        "0",
        0,
        1_000_000,
    ),
    EnvField(
        "EXCLUDE_SYMBOLS",
        "Исключить монеты (через запятую)",
        "names",
        TOP10_COINS_STR,
    ),
)

_TIMEFRAME_CHOICES = ("1", "3", "5", "15", "30", "60")


def _coins(
    turnover: str,
    max_price: str,
    exclude: str,
    max_turnover: str = "0",
) -> tuple[EnvField, ...]:
    """Общие фильтры монет с нужными значениями по умолчанию."""
    common, max_common, price, names = _COMMON_COINS
    return (
        EnvField(
            common.key,
            common.label,
            common.kind,
            turnover,
            common.minimum,
            common.maximum,
        ),
        EnvField(
            max_common.key,
            max_common.label,
            max_common.kind,
            max_turnover,
            max_common.minimum,
            max_common.maximum,
        ),
        EnvField(
            price.key,
            price.label,
            price.kind,
            max_price,
            price.minimum,
            price.maximum,
        ),
        EnvField(names.key, names.label, names.kind, exclude),
    )


# Поля в том порядке, в котором они показываются в панели.
SCREENER_FIELDS: dict[str, tuple[EnvField, ...]] = {
    "impulse": _coins("30000000", "0", TOP10_COINS_STR),
    "krugloe": (
        *_coins("3000000", "50", TOP10_COINS_STR),
        EnvField("PROXIMITY_PCT", "Близость к уровню (%)", "number", "5", 0.01, 50),
        EnvField(
            "TIMEFRAME",
            "Таймфрейм",
            "timeframe",
            "5",
            choices=_TIMEFRAME_CHOICES,
        ),
    ),
    "trend": (
        *_coins("30000000", "0", TOP10_COINS_STR),
        EnvField(
            "TIMEFRAME", "Таймфрейм", "timeframe", "5", choices=_TIMEFRAME_CHOICES
        ),
        EnvField(
            "HTF_TIMEFRAME",
            "Старший таймфрейм",
            "timeframe",
            "60",
            choices=_TIMEFRAME_CHOICES,
        ),
        EnvField("EMA_FAST", "EMA быстрая", "int", "23", 2, 500),
        EnvField("EMA_SLOW", "EMA средняя", "int", "50", 2, 500),
        EnvField("EMA_MACRO", "EMA макро", "int", "200", 2, 1000),
        EnvField("ADX_PERIOD", "Период ADX", "int", "14", 2, 200),
        EnvField("ADX_THRESHOLD", "Порог ADX", "number", "26", 0, 100),
        EnvField("LOOKBACK_BARS", "Свечей для анализа", "int", "300", 50, 2000),
    ),
    "flat": (
        *_coins("30000000", "0", TOP10_COINS_STR),
        EnvField("POC_WINDOW_MIN", "Окно POC (мин)", "number", "30", 5, 1440),
        EnvField("VALUE_AREA_PCT", "Value Area (0–1)", "number", "0.7", 0.1, 1),
        EnvField("ADX_PERIOD", "Период ADX", "int", "14", 2, 200),
        EnvField(
            "ADX_THRESHOLD", "Порог ADX (тренд = нет входа)", "number", "30", 0, 100
        ),
        EnvField("GRID_LEVELS", "Уровней сетки на сторону", "int", "3", 1, 10),
        EnvField("TP_OFFSET_PCT", "TP2 ближе к POC (0–1)", "number", "0.01", 0, 0.5),
        # --- Защита ---
        EnvField(
            "KILL_SWITCH",
            "Kill-switch (файл, пусто = выкл.)",
            "text",
            "data/flat.kill",
        ),
        EnvField(
            "DAILY_LOSS_LIMIT",
            "Дневной лимит убытка ($, 0 = выкл.)",
            "number",
            "0",
            0,
            1e9,
        ),
        EnvField(
            "LOCK_FILE",
            "Файл блокировки экземпляра",
            "text",
            "data/robot_flat.lock",
        ),
    ),
    "extremes": (
        *_coins("10000000", "0", TOP10_COINS_STR),
        EnvField(
            "TIMEFRAME",
            "Таймфрейм истории",
            "timeframe",
            "D",
            choices=("1", "5", "15", "60", "D"),
        ),
        EnvField("ZONE_PCT", "Зона от хая/лоя (%)", "number", "20", 1, 90),
        EnvField("HISTORY_DAYS", "Дней истории (0 = вся)", "int", "0", 0, 3650),
        EnvField("MAX_HISTORY_DAYS", "Макс. дней истории", "int", "3650", 30, 3650),
        EnvField("MIN_HISTORY_CANDLES", "Мин. свечей истории", "int", "30", 2, 5000),
    ),
    "streak": (
        *_coins("10000000", "0", TOP10_COINS_STR),
        EnvField("TIMEFRAMES", "Таймфреймы (через запятую)", "csv", "1,5"),
        EnvField("MIN_STREAK", "Мин. серия свечей", "int", "4", 2, 50),
        EnvField("MIX_WINDOW", "Окно «почти серии»", "int", "7", 3, 50),
        EnvField("MIX_SAME", "Свечей в одну сторону", "int", "6", 2, 50),
        EnvField("MIX_MOVE_PCT", "Ход «почти серии» (%)", "number", "3.0", 0, 100),
        EnvField("LOOKBACK_BARS", "Свечей для анализа", "int", "50", 10, 1000),
    ),
    "pump": (
        *_coins("1000000", "0.5", TOP10_COINS_STR),
        EnvField(
            "TIMEFRAME",
            "Таймфрейм",
            "timeframe",
            "D",
            choices=("1", "5", "15", "60", "D"),
        ),
        EnvField("LOOKBACK_BARS", "Свечей для анализа", "int", "100", 20, 1000),
        EnvField("MIN_PUMP_PROBABILITY", "Мин. вероятность (0–1)", "number", "0", 0, 1),
        EnvField(
            "MIN_TOTAL_VOLUME_USD",
            "Мин. суммарный объём ($)",
            "number",
            "50000000",
            0,
            10_000_000_000,
        ),
        EnvField("RANGE_MAX", "Макс. диапазон (%)", "number", "999", 0, 10_000),
        EnvField("RANGE_MIN", "Мин. диапазон (%)", "number", "0", 0, 10_000),
        EnvField("BB_DEV", "Отклонение Bollinger", "number", "2.0", 0.1, 10),
        EnvField("RSI_PERIOD", "Период RSI", "int", "14", 2, 200),
    ),
    # Оборот 24ч и параметры POC — из этого .env; остальной рынок (исключения,
    # макс. цена, Δ24ч, лимит монет) — из настроек панели «Все монеты».
    "yrovni": (
        EnvField(
            "MIN_TURNOVER_24H",
            "Мин. оборот 24ч ($)",
            "number",
            "10000000",
            0,
            10_000_000_000,
        ),
        EnvField(
            "MAX_TURNOVER_24H",
            "Макс. оборот 24ч ($, 0 = без лимита)",
            "number",
            "0",
            0,
            10_000_000_000,
        ),
        EnvField("POC_SYMBOLS", "Сканировать всегда (через запятую)", "names", ""),
        EnvField("ZONE_PCT", "Зона входа (0–1)", "number", "0.15", 0.01, 1),
        EnvField(
            "TOUCH_PROXIMITY_PCT",
            "Касание уровня (0–1)",
            "number",
            "0.005",
            0.0001,
            0.5,
        ),
        EnvField("MIN_DEPARTURE_PCT", "Мин. отход от уровня", "number", "0", 0, 10),
        EnvField(
            "TOUCH_LOOKBACK_HOURS", "Смотреть назад (часов)", "number", "48", 1, 720
        ),
        EnvField("ZONE_QUIET_HOURS", "Тихие часы зоны", "number", "24", 0, 168),
        EnvField("ZONE_FRESH_HOURS", "Свежесть зоны (часов)", "number", "2", 0, 168),
        EnvField(
            "PRICE_INTERVAL",
            "Интервал цены",
            "timeframe",
            "5",
            choices=("1", "5", "15"),
        ),
        EnvField("MIN_CONFIDENCE", "Мин. уверенность (0–1)", "number", "0.6", 0, 1),
    ),
}

SCREENER_NOTES: dict[str, str] = {
    "impulse": "Список монет — из этого .env. Порог и окно импульса — в блоке выше.",
    "krugloe": "Применится к следующему сканированию.",
    "trend": "Применится к следующему сканированию.",
    "flat": "Параметры читаются из robot_flat/.env; робот и скринер видят одни входы.",
    "extremes": "История тяжёлая: после смены таймфрейма/дней первый скан будет дольше.",
    "streak": "Применится к следующему сканированию.",
    "pump": "Применится к следующему сканированию.",
    "yrovni": (
        "Оборот 24ч (мин./макс.) и POC_SYMBOLS — из этого .env, остальные фильтры "
        "рынка — из настроек «Все монеты». Изменения POC применяются после "
        "перезапуска сервера."
    ),
    "fast01": (
        "Параметры пишутся в robot_fast01/.env. Проценты вводятся как 0.3 = 0.3%. "
        "Изменения подхватятся после перезапуска Fast01."
    ),
    "grid1": (
        "Параметры пишутся в robot_grid1/.env. Проценты вводятся как 0.5 = 0.5%. "
        "Изменения подхватятся после перезапуска GRID1; режим направления "
        "можно менять кнопками на вкладке без перезапуска."
    ),
    "volatility": (
        "Скан идёт по 1m-свечам: средний размах (high−low)/close. "
        "Проценты вводятся как 0.3 = 0.3%. Применится к следующему скану."
    ),
    "netflow": (
        "Пишет в scanner_netflow/.env. Кнопки ▶/⏹ и «＋ Монеты» — прямо на вкладке; "
        "изменения настроек применятся после перезапуска сканера."
    ),
    "sentiment": (
        "Пишет в scanner_sentiment/.env. Проценты вводятся как 0.5 = 0.5%. "
        "Кнопки ▶/⏹ и «＋ Монеты» — на вкладке; настройки — после перезапуска."
    ),
    "orderbook": (
        "Пишет в scanner_orderbook/.env. Доли вводятся в процентах "
        "(0.2 = 0.2%). Кнопки ▶/⏹ и «＋ Монеты» — на вкладке; настройки — "
        "после перезапуска."
    ),
    "news": (
        "Пишет в scanner_news/.env. RSS-ленты — через запятую. При DRY_RUN=true "
        "сигналы только пишутся в журнал, POST не отправляется."
    ),
    "tape": (
        "Параметры пишутся в robot_tape/.env. Проценты вводятся как 0.3 = 0.3%. "
        "Зоны: приоритет 3 — POC + круглое, 2 — POC, 1 — круглое. "
        "Изменения подхватятся после перезапуска TapeScalper."
    ),
    "algobigg": (
        "Пишет в scanner_algobigg/.env. Проценты вводятся как 0.5 = 0.5%. "
        "WHALE — 1m-свечи + OI + спот, BOT — WS сделок и стакана. "
        "Кнопки ▶/⏹ и «＋ Монеты» — на вкладке; настройки — после перезапуска."
    ),
}


# Каталоги .env для роботов, которые не являются скринерами панели.
EXTRA_ENV_DIRS: dict[str, str] = {
    "fast01": "robot_fast01",
    "grid1": "robot_grid1",
    "volatility": "bot_screener_volatility",
    "netflow": "scanner_netflow",
    "sentiment": "scanner_sentiment",
    "orderbook": "scanner_orderbook",
    "news": "scanner_news",
    "tape": "robot_tape",
    "algobigg": "scanner_algobigg",
    "robot_trend": "robot_trend",
    "robot_zakol": "robot_zakol",
    "yrovni_robot": "robot_yrovni_D",
    "robot_impulse": "robot_impulse",
    "robot_krugloe": "robot_krugloe",
}


def _pct(
    key: str,
    label: str,
    default: str,
    minimum: float,
    maximum: float,
    help: str = "",
) -> EnvField:
    """Поле-доля: в .env 0..1, в UI показываем проценты."""
    return EnvField(key, label, "pct", default, minimum, maximum, help)


SCREENER_FIELDS["fast01"] = (
    EnvField("SYMBOL_LIST", "Монеты (через запятую)", "names", "SOLUSDT,AVAXUSDT"),
    EnvField("DRY_RUN", "DRY_RUN (без реальных ордеров)", "bool", "true"),
    EnvField("TESTNET", "TESTNET", "bool", "true"),
    EnvField("WS_ENABLED", "WebSocket-цены", "bool", "true"),
    EnvField("DEPOSIT_USD", "Депозит ($)", "number", "100", 1, 1_000_000),
    EnvField("LEVERAGE", "Плечо", "number", "3", 1, 100),
    EnvField(
        "MARGIN_MODE",
        "Режим маржи",
        "timeframe",
        "isolated",
        choices=("isolated", "cross"),
    ),
    # --- Сигнал ---
    EnvField("EMA_FAST", "EMA быстрая", "int", "9", 2, 500),
    EnvField("EMA_SLOW", "EMA медленная", "int", "21", 2, 500),
    EnvField("RSI_PERIOD", "Период RSI", "int", "14", 2, 200),
    EnvField("ATR_PERIOD", "Период ATR", "int", "14", 2, 200),
    EnvField("RSI_LONG_MIN", "RSI вход LONG >", "number", "55", 50, 100),
    EnvField("RSI_SHORT_MAX", "RSI вход SHORT <", "number", "45", 0, 50),
    EnvField(
        "RSI_FILTER",
        "Фильтр RSI (пороги входа)",
        "bool",
        "true",
        help="Выкл. — сигнал только по EMA и направлению свечи",
    ),
    EnvField(
        "SIGNAL_TF",
        "Таймфрейм сигнала",
        "timeframe",
        "1",
        choices=("1", "3", "5", "15"),
    ),
    # --- Фильтры ---
    EnvField(
        "ATR_FILTER",
        "Фильтр волатильности (ATR)",
        "bool",
        "true",
        help="Выкл. — MIN/MAX_ATR_PCT не проверяются",
    ),
    _pct("MIN_ATR_PCT", "Мин. ATR (%), ниже — мёртвая монета", "0.2", 0, 10),
    _pct("MAX_ATR_PCT", "Макс. ATR (%), выше — слишком дёрганая", "1.5", 0, 20),
    EnvField("SPREAD_FILTER", "Фильтр спреда", "bool", "true"),
    _pct("MAX_SPREAD_PCT", "Макс. спред (%)", "0.1", 0, 5),
    EnvField("VOLUME_FILTER", "Фильтр объёма 1m", "bool", "true"),
    EnvField("MIN_VOLUME_USD", "Мин. объём 1m ($)", "number", "10000", 0, 1e9),
    EnvField("VOLUME_24H_FILTER", "Фильтр оборота 24ч", "bool", "true"),
    EnvField(
        "MIN_24H_VOLUME_USD",
        "Мин. оборот 24ч ($)",
        "number",
        "5000000",
        0,
        1e10,
    ),
    EnvField(
        "MAX_24H_VOLUME_USD",
        "Макс. оборот 24ч ($, 0 = без лимита)",
        "number",
        "0",
        0,
        1e10,
    ),
    EnvField(
        "SYMBOL_MIN_VOLUME_USD",
        "Свой порог объёма 1m: SYMBOL:USD (через запятую)",
        "text",
        "",
        0,
        None,
        "Например DOGEUSDT:50000",
    ),
    # --- Риск: главные ручки ---
    _pct("RISK_PER_TRADE", "Риск на сделку (% депо)", "1", 0.01, 100),
    _pct("STOP_PCT", "Стоп (%)", "0.3", 0.01, 20),
    _pct("TAKE_PCT", "Тейк (%)", "1", 0.01, 50),
    _pct("TRAIL_PCT", "Трейлинг-откат (%)", "0.3", 0.01, 20),
    _pct("TRAIL_ACTIVATE_PCT", "Трейлинг с прибыли (%)", "0.5", 0.01, 50),
    EnvField("PARTIAL_TAKE", "Частичное закрытие", "bool", "true"),
    _pct("PARTIAL_TAKE_PCT", "Частичное закрытие на (%)", "0.5", 0.01, 50),
    _pct("PARTIAL_CLOSE_FRAC", "Доля позиции на частичном (%)", "50", 1, 99),
    _pct("TAKER_FEE_PCT", "Комиссия taker (%)", "0.055", 0, 1),
    _pct("SLIPPAGE_PCT", "Проскальзывание (%)", "0.02", 0, 1),
    # --- Ограничения ---
    EnvField("MAX_TRADES_PER_DAY", "Макс. сделок в день", "int", "50", 0, 1000),
    EnvField("COOLDOWN_SEC", "Пауза после выхода (сек)", "number", "30", 1, 3600),
    _pct("DAILY_LOSS_PCT", "Дневной стоп (% депо)", "10", 0.1, 100),
    _pct("MAX_DRAWDOWN_PCT", "Макс. просадка (% equity)", "5", 0.1, 100),
    # --- Инфраструктура ---
    EnvField("FUNDING_AWARE", "Не входить перед фандингом", "bool", "true"),
    EnvField("FUNDING_WINDOW_SEC", "Окно фандинга (сек)", "number", "60", 1, 3600),
    EnvField("POLL_SEC", "Интервал опроса (сек)", "number", "5", 1, 60),
    # --- Защита ---
    EnvField(
        "KILL_SWITCH",
        "Kill-switch (файл, пусто = выкл.)",
        "text",
        "data/fast01.kill",
    ),
    EnvField(
        "LOCK_FILE",
        "Файл блокировки экземпляра",
        "text",
        "data/robot_fast01.lock",
    ),
)


SCREENER_FIELDS["grid1"] = (
    # --- Инструмент ---
    EnvField(
        "SYMBOL",
        "Монета (SOLUSDT) или AUTO",
        "text",
        "SOLUSDT",
        0,
        None,
        "AUTO — выбрать самую волатильную по скану на старте",
    ),
    EnvField("DEPOSIT_USD", "Депозит ($)", "number", "100", 1, 1_000_000),
    EnvField("LEVERAGE", "Плечо", "number", "2", 1, 100),
    EnvField(
        "MARGIN_MODE",
        "Режим маржи",
        "timeframe",
        "isolated",
        choices=("isolated", "cross"),
    ),
    # --- Направление ---
    EnvField(
        "DIRECTION_MODE",
        "Направление сетки",
        "timeframe",
        "neutral",
        choices=("long", "short", "neutral"),
    ),
    EnvField("CLOSE_ON_SWITCH", "Закрывать позиции при смене режима", "bool", "true"),
    # --- Сетка ---
    EnvField("GRID_LEVELS", "Уровней в сетке", "int", "10", 2, 100),
    EnvField(
        "GRID_STEP_PCT",
        "Шаг сетки (%)",
        "pct",
        "0.5",
        0.01,
        50,
        help="Ширина авто-диапазона = шаг × уровней",
    ),
    EnvField("UPPER_PRICE", "Верхняя граница (0 = авто)", "number", "0", 0, 1e9),
    EnvField("LOWER_PRICE", "Нижняя граница (0 = авто)", "number", "0", 0, 1e9),
    EnvField(
        "TOTAL_INVESTMENT_USD",
        "Всего в сетку ($)",
        "number",
        "100",
        1,
        10_000_000,
    ),
    EnvField(
        "ORDER_SIZE_USD",
        "Размер ордера ($, 0 = авто)",
        "number",
        "0",
        0,
        1_000_000,
        "Авто: total/уровни, для neutral — total/2/уровни",
    ),
    # --- Исполнение ---
    _pct("TAKE_PROFIT_PCT", "Цель прибыли на уровень (%)", "0.5", 0.01, 50),
    _pct("FEE_PCT", "Комиссия на сторону (%)", "0.055", 0, 1),
    EnvField("POST_ONLY", "Только maker-ордера (PostOnly)", "bool", "true"),
    # --- Защита ---
    _pct("STOP_LOSS_PCT", "Стоп за границей (%)", "15", 0.1, 90),
    EnvField("MAX_HOLD_HOURS", "Макс. держать позицию (ч)", "number", "72", 1, 720),
    EnvField(
        "REGRID_AFTER_HOURS", "Пересобрать сетку через (ч)", "number", "24", 1, 720
    ),
    _pct("REGRID_OUT_PCT", "Уход за диапазон для пересбора (%)", "5", 0.1, 50),
    EnvField(
        "DAILY_LOSS_LIMIT",
        "Дневной лимит убытка ($, 0 = выкл.)",
        "number",
        "20",
        0,
        1e9,
    ),
    EnvField(
        "KILL_SWITCH",
        "Kill-switch (файл, пусто = выкл.)",
        "text",
        "data/grid1.kill",
    ),
    EnvField(
        "LOCK_FILE",
        "Файл блокировки экземпляра",
        "text",
        "data/robot_grid1.lock",
    ),
    # --- Скан волатильности (SYMBOL=AUTO) ---
    _pct("MIN_ATR_PCT", "Мин. размах 1m свечи (%)", "0.3", 0, 10),
    _pct("MAX_ATR_PCT", "Макс. размах 1m свечи (%)", "3", 0, 20),
    EnvField("MIN_24H_VOLUME_USD", "Мин. оборот 24ч ($)", "number", "5000000", 0, 1e10),
    EnvField(
        "MAX_24H_VOLUME_USD",
        "Макс. оборот 24ч ($, 0 = без лимита)",
        "number",
        "0",
        0,
        1e10,
    ),
    _pct("MAX_SPREAD_PCT", "Макс. спред (%)", "0.1", 0, 5),
    EnvField("SCAN_TOP", "Проверять топ монет по обороту", "int", "30", 1, 200),
    EnvField("SCAN_RANGE_CANDLES", "Свечей в расчёте размаха", "int", "10", 3, 100),
    # --- Инфраструктура ---
    EnvField("DRY_RUN", "DRY_RUN (без реальных ордеров)", "bool", "true"),
    EnvField("TESTNET", "TESTNET", "bool", "true"),
    EnvField("POLL_SEC", "Интервал опроса (сек)", "number", "5", 1, 60),
)


SCREENER_FIELDS["volatility"] = (
    EnvField(
        "MIN_24H_VOLUME_USD",
        "Мин. оборот 24ч ($)",
        "number",
        "5000000",
        0,
        1e10,
    ),
    EnvField(
        "MAX_24H_VOLUME_USD",
        "Макс. оборот 24ч ($, 0 = без лимита)",
        "number",
        "0",
        0,
        1e10,
    ),
    _pct("MAX_SPREAD_PCT", "Макс. спред (%)", "0.15", 0, 5),
    _pct("MIN_RANGE_PCT", "Мин. размах 1m свечи (%)", "0.15", 0, 20),
    _pct("MAX_RANGE_PCT", "Макс. размах 1m свечи (%)", "5", 0, 50),
    EnvField("CANDLES", "Свечей для среднего", "int", "15", 1, 200),
    EnvField("TOP_N", "Проверять топ монет по обороту", "int", "40", 1, 200),
)


SCREENER_FIELDS["netflow"] = (
    EnvField("SYMBOL_LIST", "Монеты (через запятую)", "names", "SOL,AVAX,LINK"),
    EnvField("NETFLOW_WINDOWS", "Окна расчёта (через запятую)", "csv", "1h,4h,24h"),
    EnvField("Z_SCORE_THRESHOLD", "Порог |Z-score|", "number", "2.0", 0, 100),
    EnvField(
        "MIN_NETFLOW_USD",
        "Мин. netflow ($)",
        "number",
        "5000000",
        0,
        1e12,
    ),
    EnvField("HISTORY_DAYS", "Дней истории для Z-score", "int", "30", 2, 3650),
    EnvField("UPDATE_INTERVAL_SEC", "Интервал опроса (сек)", "number", "300", 1, 86400),
    EnvField(
        "NETFLOW_SOURCE",
        "Источник данных",
        "timeframe",
        "auto",
        choices=("auto", "mock", "cryptoquant", "etherscan"),
    ),
    EnvField(
        "CRYPTOQUANT_BASE_URL",
        "CryptoQuant base URL",
        "text",
        "https://api.cryptoquant.com/v1",
    ),
    EnvField(
        "ETHERSCAN_BASE_URL",
        "Etherscan base URL",
        "text",
        "https://api.etherscan.io/api",
    ),
    EnvField(
        "TOKEN_CONTRACTS",
        "TOKEN_CONTRACTS: SYMBOL:contract через запятую",
        "text",
        "",
        help="Для Etherscan-фолбэка, например SOL:0x...",
    ),
    EnvField(
        "EXCHANGE_ADDRESSES",
        "Кошельки бирж (через запятую)",
        "csv",
        "",
    ),
    EnvField(
        "TOKEN_PRICES",
        "Цены токенов: SYMBOL:USD через запятую",
        "text",
        "",
    ),
    EnvField("REQUEST_TIMEOUT_SEC", "Таймаут запроса (сек)", "number", "15", 1, 300),
)


SCREENER_FIELDS["sentiment"] = (
    EnvField("SYMBOL_LIST", "Монеты (через запятую)", "names", "SOL,AVAX,LINK"),
    EnvField(
        "SENTIMENT_EXTREME_HIGH", "Верхний экстремум (0–100)", "number", "75", 0, 100
    ),
    EnvField(
        "SENTIMENT_EXTREME_LOW", "Нижний экстремум (0–100)", "number", "25", 0, 100
    ),
    EnvField(
        "MOMENTUM_WINDOW",
        "Окно момента",
        "timeframe",
        "24h",
        choices=("1h", "4h", "24h", "7d"),
    ),
    EnvField("DIVERGENCE_MIN_PCT", "Мин. движение цены (%)", "number", "0.5", 0, 100),
    EnvField("UPDATE_INTERVAL_SEC", "Интервал опроса (сек)", "number", "600", 1, 86400),
    EnvField("MOCK_DATA", "MOCK_DATA (синтетика без сети)", "bool", "false"),
    EnvField(
        "FNG_API_URL",
        "Fear & Greed API",
        "text",
        "https://api.alternative.me/fng/",
    ),
    EnvField("BYBIT_BASE_URL", "Bybit base URL", "text", "https://api.bybit.com"),
    EnvField(
        "CATEGORY",
        "Категория Bybit",
        "timeframe",
        "linear",
        choices=("linear",),
    ),
    EnvField("REQUEST_TIMEOUT_SEC", "Таймаут запроса (сек)", "number", "15", 1, 300),
)


SCREENER_FIELDS["orderbook"] = (
    EnvField(
        "SYMBOL_LIST",
        "Пары (через запятую)",
        "names",
        "SOLUSDT,AVAXUSDT",
    ),
    _pct("LARGE_ORDER_PCT", "Крупный ордер (% стакана)", "5", 0.1, 100),
    _pct("PROXIMITY_PCT", "Близость цены к ордеру (%)", "0.2", 0.01, 10),
    EnvField("CANCEL_WINDOW_SEC", "Окно отмены (сек)", "number", "2", 0.1, 600),
    EnvField("MIN_LIFETIME_SEC", "Мин. время жизни (сек)", "number", "5", 0, 3600),
    EnvField("UPDATE_INTERVAL_SEC", "Интервал проверки (сек)", "number", "1", 0.1, 60),
    EnvField(
        "CATEGORY",
        "Категория Bybit",
        "timeframe",
        "linear",
        choices=("linear",),
    ),
    EnvField("TESTNET", "TESTNET", "bool", "false"),
    EnvField(
        "ORDERBOOK_DEPTH",
        "Глубина стакана",
        "timeframe",
        "50",
        choices=("1", "50", "200", "500"),
    ),
)


SCREENER_FIELDS["news"] = (
    EnvField("SYMBOL_LIST", "Монеты (через запятую)", "names", "SOL,AVAX,LINK"),
    EnvField("OPENNEWS_ENABLED", "OpenNews 6551", "bool", "true"),
    EnvField("OPENNEWS_CATEGORY", "OpenNews категория", "text", "crypto"),
    EnvField("OPENNEWS_SUBCATEGORY", "OpenNews подкатегория", "text", ""),
    EnvField("OPENNEWS_BASE_URL", "OpenNews base URL", "text", "https://ai.6551.io"),
    EnvField("OPENNEWS_ENDPOINT", "OpenNews endpoint", "text", "/open/free_hot"),
    EnvField("CRYPTOPANIC_ENABLED", "CryptoPanic", "bool", "true"),
    EnvField(
        "CRYPTOPANIC_BASE_URL",
        "CryptoPanic base URL",
        "text",
        "https://cryptopanic.com/api/v1",
    ),
    EnvField("CRYPTOPANIC_FILTER", "CryptoPanic фильтр", "text", "rising"),
    EnvField("RSS_ENABLED", "RSS-ленты", "bool", "true"),
    EnvField(
        "RSS_FEEDS",
        "Свои RSS-ленты (через запятую; пусто = встроенные)",
        "csv",
        "",
    ),
    EnvField("IMPORTANCE_THRESHOLD", "Порог важности (0–100)", "number", "70", 0, 100),
    EnvField("PANIC_THRESHOLD", "Порог паники (0–100)", "number", "50", 0, 100),
    EnvField(
        "DEDUP_WINDOW_SEC", "Окно дедупликации (сек)", "number", "3600", 1, 604800
    ),
    EnvField("NEWS_POLL_SEC", "Частота опроса (сек)", "number", "60", 1, 86400),
    EnvField("DRY_RUN", "DRY_RUN (только журнал, без POST)", "bool", "true"),
    EnvField(
        "SIGNAL_URL",
        "Куда POSTить сигнал (при DRY_RUN=false)",
        "text",
        "http://127.0.0.1:8000/api/signal",
    ),
    EnvField("REQUEST_TIMEOUT_SEC", "Таймаут запроса (сек)", "number", "15", 1, 300),
    EnvField("OPENNEWS_RETRY_SEC", "Повтор OpenNews (сек)", "number", "30", 1, 3600),
    EnvField(
        "CRYPTOPANIC_BACKOFF_SEC",
        "Backoff CryptoPanic (сек)",
        "number",
        "60",
        1,
        3600,
    ),
)


SCREENER_FIELDS["tape"] = (
    EnvField("SYMBOL_LIST", "Монеты (через запятую)", "names", "SOLUSDT"),
    EnvField(
        "CATEGORY",
        "Категория Bybit",
        "timeframe",
        "linear",
        choices=("linear",),
    ),
    EnvField("DEPOSIT_USD", "Депозит ($)", "number", "100", 1, 10_000_000),
    EnvField("LEVERAGE", "Плечо", "number", "3", 1, 100),
    EnvField(
        "MARGIN_MODE",
        "Режим маржи",
        "timeframe",
        "isolated",
        choices=("isolated", "cross"),
    ),
    # --- Скорость ленты ---
    EnvField("TAPE_WINDOW_SEC", "Окно скорости ленты (сек)", "number", "1", 0.1, 60),
    EnvField(
        "TAPE_AVG_WINDOW_SEC",
        "Окно среднего (сек)",
        "number",
        "60",
        1,
        3600,
    ),
    EnvField(
        "SPIKE_THRESHOLD", "Порог всплеска (сделок/сек)", "number", "500", 0.1, 1e9
    ),
    EnvField("SPIKE_MULTIPLIER", "Множитель к среднему", "number", "3.0", 0.1, 100),
    EnvField("QUIET_THRESHOLD", "Порог тишины (сделок/сек)", "number", "200", 0.1, 1e9),
    EnvField(
        "DEAD_THRESHOLD", "Порог мёртвой ленты (сделок/сек)", "number", "50", 0.1, 1e9
    ),
    # --- Подтверждение направления ---
    EnvField("CONFIRM_WINDOW_SEC", "Окно подтверждения (сек)", "number", "2", 0.1, 60),
    _pct("MIN_PRICE_MOVE_PCT", "Мин. движение цены (%)", "0.1", 0, 100),
    EnvField("DELTA_CONFIRM", "Подтверждение по дельте", "bool", "true"),
    # --- Фильтры ---
    EnvField("ATR_PERIOD", "Период ATR", "int", "14", 2, 200),
    EnvField(
        "ATR_TF",
        "Таймфрейм ATR",
        "timeframe",
        "1",
        choices=("1", "3", "5", "15", "30", "60"),
    ),
    EnvField("KLINE_LIMIT", "Свечей для ATR", "int", "50", 10, 1000),
    _pct("MIN_ATR_PCT", "Мин. ATR (%)", "0.2", 0, 10),
    _pct("MAX_ATR_PCT", "Макс. ATR (%)", "1.5", 0, 20),
    _pct("MAX_SPREAD_PCT", "Макс. спред (%)", "0.1", 0, 5),
    EnvField(
        "MIN_24H_VOLUME_USD",
        "Мин. оборот 24ч ($)",
        "number",
        "5000000",
        0,
        1e10,
    ),
    EnvField(
        "MAX_24H_VOLUME_USD",
        "Макс. оборот 24ч ($, 0 = без лимита)",
        "number",
        "0",
        0,
        1e10,
    ),
    # --- Зоны ускорения ленты ---
    EnvField(
        "POC_ZONE_ENABLED",
        "Зона POC (объёмный профиль)",
        "bool",
        "true",
        help="Уровень максимального объёма по свечам POC_TF",
    ),
    EnvField(
        "ROUND_ZONE_ENABLED",
        "Зона круглых чисел",
        "bool",
        "true",
    ),
    EnvField(
        "ZONE_FILTER_ENABLED",
        "Вход только в зонах",
        "bool",
        "false",
        help="Выкл. — зоны пишутся в журнал, но не блокируют вход",
    ),
    EnvField(
        "MIN_ZONE_PRIORITY",
        "Мин. приоритет зоны (0–3)",
        "int",
        "1",
        0,
        3,
        "1 — круглое, 2 — POC, 3 — POC + круглое",
    ),
    _pct("POC_ZONE_PCT", "Зона вокруг POC (%)", "0.5", 0.001, 50),
    _pct("ROUND_ZONE_PCT", "Зона вокруг круглого (%)", "0.5", 0.001, 50),
    EnvField(
        "POC_TF",
        "ТФ профиля POC",
        "timeframe",
        "5",
        choices=("1", "3", "5", "15", "30", "60", "240", "D"),
    ),
    EnvField("POC_LOOKBACK_BARS", "Свечей профиля POC", "int", "300", 20, 1000),
    EnvField("POC_BINS", "Бинов профиля POC", "int", "100", 10, 500),
    # --- Риск ---
    _pct("RISK_PER_TRADE", "Риск на сделку (% депо)", "1", 0.01, 100),
    _pct("STOP_PCT", "Стоп (%)", "0.3", 0.01, 20),
    _pct("TAKE_PCT", "Тейк (%)", "1", 0.01, 50),
    _pct("TRAIL_PCT", "Трейлинг-откат (%)", "0.3", 0.01, 20),
    _pct("TRAIL_ACTIVATE_PCT", "Трейлинг с прибыли (%)", "0.5", 0.01, 50),
    _pct("TAKER_FEE_PCT", "Комиссия taker (%)", "0.055", 0, 1),
    _pct("SLIPPAGE_PCT", "Проскальзывание (%)", "0.02", 0, 1),
    # --- Ограничения ---
    EnvField(
        "MAX_CONCURRENT",
        "Макс. позиций (только 1)",
        "int",
        "1",
        1,
        1,
    ),
    EnvField("COOLDOWN_SEC", "Пауза после выхода (сек)", "number", "30", 0.1, 3600),
    EnvField("MAX_TRADES_PER_DAY", "Макс. сделок в день", "int", "50", 1, 1000),
    EnvField("DAILY_LOSS_LIMIT", "Дневной лимит убытка ($)", "number", "3", 0, 1e9),
    _pct("MAX_DRAWDOWN_PCT", "Макс. просадка (% equity)", "5", 0.1, 100),
    # --- Инфраструктура ---
    EnvField("DRY_RUN", "DRY_RUN (без реальных ордеров)", "bool", "true"),
    EnvField("TESTNET", "TESTNET", "bool", "true"),
    EnvField("POLL_SEC", "Интервал опроса (сек)", "number", "1", 0.1, 60),
    EnvField(
        "MARKET_REFRESH_SEC",
        "Обновление метрик (сек)",
        "number",
        "2",
        0.1,
        60,
    ),
    EnvField("RECV_WINDOW", "RECV_WINDOW (мс)", "int", "10000", 1000, 60000),
    EnvField("TIME_SYNC", "Синхронизация времени", "bool", "true"),
    # --- Защита ---
    EnvField(
        "KILL_SWITCH",
        "Kill-switch (файл, пусто = выкл.)",
        "text",
        "data/tape.kill",
    ),
    EnvField(
        "LOCK_FILE",
        "Файл блокировки экземпляра",
        "text",
        "data/robot_tape.lock",
    ),
)


SCREENER_FIELDS["algobigg"] = (
    EnvField(
        "SYMBOL_LIST",
        "Пары (через запятую, формат SOLUSDT)",
        "names",
        "",
    ),
    # --- WHALE_ACTIVITY ---
    EnvField("WHALE_ENABLED", "WHALE_ACTIVITY включён", "bool", "true"),
    EnvField(
        "WHALE_VOLUME_MULT", "Всплеск объёма (× SMA20)", "number", "3.0", 0.1, 1000
    ),
    _pct(
        "WHALE_OI_CHANGE_PCT",
        "Мин. |ΔOI| за 3 свечи (%)",
        "0.5",
        0.001,
        100,
    ),
    EnvField(
        "WHALE_SPOT_VOLUME_MULT", "Спот-объём (× SMA20)", "number", "1.5", 0, 1000
    ),
    _pct(
        "WHALE_WICK_RATIO",
        "Поглощение: тень от диапазона (%)",
        "50",
        1,
        100,
    ),
    _pct("WHALE_PREMIUM_PCT", "Премия Coinbase (%)", "0.05", 0, 10),
    EnvField(
        "COINBASE_ENABLED",
        "Проверять Coinbase premium",
        "bool",
        "false",
        help="Внешний API; ошибки не ломают сигнал",
    ),
    EnvField(
        "COINBASE_API_URL",
        "Coinbase API URL",
        "text",
        "https://api.exchange.coinbase.com/products/{symbol}/ticker",
    ),
    # --- BOT_ACTIVITY ---
    EnvField("BOT_ENABLED", "BOT_ACTIVITY включён", "bool", "true"),
    EnvField(
        "BOT_TAPE_SPEED", "Скорость ленты (сделок/сек)", "number", "500", 0.1, 1e7
    ),
    EnvField("BOT_QTR_MIN", "QTR (котировок/сделок за 60с)", "number", "10", 0, 1e6),
    EnvField(
        "BOT_CLUSTER_SIZE", "Кластер одинаковых сделок (шт)", "int", "5", 1, 100000
    ),
    EnvField(
        "BOT_CLUSTER_WINDOW_SEC",
        "Окно кластеров (сек)",
        "number",
        "5",
        0.1,
        3600,
    ),
    _pct("BOT_LARGE_ORDER_PCT", "Крупный ордер (% стакана)", "5", 0.01, 100),
    EnvField(
        "BOT_CANCEL_WINDOW_SEC", "Окно отмены спуфа (сек)", "number", "2", 0.1, 600
    ),
    _pct("BOT_PROXIMITY_PCT", "Близость ордера к цене (%)", "0.2", 0.001, 50),
    EnvField("BOT_CHURN_MIN", "Churn: обновлений стакана", "int", "50", 1, 1000000),
    EnvField("BOT_CHURN_WINDOW_SEC", "Окно churn (сек)", "number", "10", 0.1, 3600),
    # --- Общие ---
    _pct("BASIS_THRESHOLD", "Порог basis perp/spot (%)", "0.1", 0.0001, 50),
    EnvField(
        "UPDATE_INTERVAL_SEC", "Интервал проверки (сек)", "number", "5", 0.1, 86400
    ),
    EnvField(
        "DRY_RUN",
        "DRY_RUN (только журнал, без отправки)",
        "bool",
        "true",
    ),
    EnvField("LOG_FILTER_SKIPS", "Писать FILTER_SKIP в журнал", "bool", "true"),
    # --- Инфраструктура ---
    EnvField(
        "CATEGORY",
        "Категория Bybit",
        "timeframe",
        "linear",
        choices=("linear", "spot"),
    ),
    EnvField("TESTNET", "TESTNET", "bool", "false"),
    EnvField(
        "ORDERBOOK_DEPTH",
        "Глубина стакана",
        "timeframe",
        "50",
        choices=("1", "50", "200", "500"),
    ),
    EnvField("RECV_WINDOW", "RECV_WINDOW (мс)", "int", "10000", 1000, 60000),
    EnvField("TIME_SYNC", "Синхронизация времени", "bool", "true"),
    EnvField("KLINE_LIMIT", "Свечей 1m для расчёта", "int", "30", 5, 1000),
    EnvField("REQUEST_TIMEOUT_SEC", "Таймаут запроса (сек)", "number", "5", 1, 120),
)


_PROTECTION_NOTE = (
    "Поля защиты пишутся в .env робота и применяются после перезапуска. "
    "Kill-switch — файл-флаг: есть файл — новые входы запрещены; "
    "дневной лимит в $ (0 = выкл.), лимит сбрасывается по UTC."
)

SCREENER_FIELDS["robot_trend"] = (
    EnvField(
        "KILL_SWITCH",
        "Kill-switch (файл, пусто = выкл.)",
        "text",
        "data/trend.kill",
    ),
    EnvField(
        "DAILY_LOSS_LIMIT",
        "Дневной лимит убытка ($, 0 = выкл.)",
        "number",
        "10",
        0,
        1e9,
    ),
    EnvField(
        "LOCK_FILE",
        "Файл блокировки экземпляра",
        "text",
        "data/robot_trend.lock",
    ),
)

SCREENER_FIELDS["robot_zakol"] = (
    EnvField(
        "KILL_SWITCH",
        "Kill-switch (файл, пусто = выкл.)",
        "text",
        "data/zakol.kill",
    ),
    EnvField(
        "DAILY_LOSS_LIMIT",
        "Дневной лимит убытка ($, 0 = выкл.)",
        "number",
        "0",
        0,
        1e9,
    ),
    EnvField(
        "LOCK_FILE",
        "Файл блокировки экземпляра",
        "text",
        "data/robot_zakol.lock",
    ),
)

SCREENER_FIELDS["yrovni_robot"] = (
    EnvField(
        "KILL_SWITCH",
        "Kill-switch (файл, пусто = выкл.)",
        "text",
        "data/robot_yrovni_D.kill",
    ),
    EnvField(
        "DAILY_LOSS_LIMIT",
        "Дневной лимит убытка ($, 0 = выкл.)",
        "number",
        "20",
        0,
        1e9,
    ),
    EnvField(
        "LOCK_FILE",
        "Файл блокировки экземпляра",
        "text",
        "data/robot_yrovni_D.lock",
    ),
)

SCREENER_FIELDS["robot_impulse"] = (
    EnvField(
        "KILL_SWITCH",
        "Kill-switch (файл, пусто = выкл.)",
        "text",
        "data/robot_impulse.kill",
    ),
    EnvField(
        "DAILY_LOSS_LIMIT",
        "Дневной лимит убытка ($, 0 = выкл.)",
        "number",
        "20",
        0,
        1e9,
    ),
    EnvField(
        "LOCK_FILE",
        "Файл блокировки экземпляра",
        "text",
        "data/robot_impulse.lock",
    ),
)

SCREENER_FIELDS["robot_krugloe"] = (
    EnvField(
        "KILL_SWITCH",
        "Kill-switch (файл, пусто = выкл.)",
        "text",
        "data/robot_krugloe.kill",
    ),
    EnvField(
        "DAILY_LOSS_LIMIT",
        "Дневной лимит убытка ($, 0 = выкл.)",
        "number",
        "20",
        0,
        1e9,
    ),
    EnvField(
        "LOCK_FILE",
        "Файл блокировки экземпляра",
        "text",
        "data/robot_krugloe.lock",
    ),
)

SCREENER_NOTES.update(
    {
        "robot_trend": _PROTECTION_NOTE,
        "robot_zakol": _PROTECTION_NOTE,
        "yrovni_robot": _PROTECTION_NOTE,
        "robot_impulse": _PROTECTION_NOTE,
        "robot_krugloe": _PROTECTION_NOTE,
    }
)


def fields_for(name: str) -> tuple[EnvField, ...] | None:
    """Поля скринера или None, если он не редактируется через .env."""
    return SCREENER_FIELDS.get(name)


def _clamp(value: float, field: EnvField) -> float:
    if field.minimum is not None:
        value = max(field.minimum, value)
    if field.maximum is not None:
        value = min(field.maximum, value)
    return value


def _format_number(value: float, integer: bool) -> str:
    value = float(value)
    if integer:
        return str(round(value))
    if value.is_integer():
        return str(int(value))
    return f"{value:.10f}".rstrip("0").rstrip(".")


def normalize(field: EnvField, raw: Any) -> str:
    """Проверить и привести значение поля к строке для `.env`."""
    if field.kind == "bool":
        truthy = raw is True or str(raw).strip().lower() in ("1", "true", "yes", "on")
        return "true" if truthy else "false"

    text = str(raw).strip()
    if "\n" in text or "\r" in text:
        raise ValueError(f"{field.label}: перенос строки запрещён")
    if len(text) > _MAX_TEXT:
        raise ValueError(f"{field.label}: слишком длинное значение")

    if field.kind in ("int", "number", "pct"):
        clean = text.replace("\u00a0", "").replace(" ", "")
        # 50,000,000 — разделители тысяч; 0,5 — десятичная запятая
        if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", clean):
            clean = clean.replace(",", "")
        else:
            clean = clean.replace(",", ".")
        try:
            number = float(clean)
        except ValueError as exc:
            raise ValueError(f"{field.label}: нужно число") from exc
        number = _clamp(number, field)
        if field.kind == "pct":
            return f"{number / 100:.6g}"
        return _format_number(number, field.kind == "int")

    if field.kind == "names":
        parts = [part.strip().upper() for part in text.split(",") if part.strip()]
        for part in parts:
            if not _SYMBOL_RE.match(part):
                raise ValueError(f"{field.label}: неверный символ {part!r}")
        return ",".join(parts)

    if field.kind == "csv":
        parts = [part.strip() for part in text.split(",") if part.strip()]
        return ",".join(parts)

    if field.kind == "timeframe":
        if field.choices and text not in field.choices:
            raise ValueError(f"{field.label}: допустимо {', '.join(field.choices)}")
        return text

    return text


def _env_dir(name: str) -> Path:
    """Папка с .env: скринер панели или робот из EXTRA_ENV_DIRS."""
    spec = SCREENERS_BY_NAME.get(name)
    if spec is not None:
        return PROJECT_ROOT / spec.dir_name
    if name in EXTRA_ENV_DIRS:
        return PROJECT_ROOT / EXTRA_ENV_DIRS[name]
    raise KeyError(name)


def _default_for(field: EnvField) -> str:
    """Дефолт в формате `.env`: проценты в полях ``pct`` — это доли."""
    if field.kind == "pct":
        try:
            return f"{float(field.default) / 100:.6g}"
        except ValueError:
            return field.default
    return field.default


def ensure_env_file(name: str) -> bool:
    """Создать ``.env`` из ``.env.example``, если файла ещё нет.

    Возвращает ``True``, если файл был создан. Секреты из примера остаются
    пустыми — заполнить их нужно вручную.
    """
    env_dir = _env_dir(name)
    path = env_dir / ".env"
    if path.exists():
        return False
    example = env_dir / ".env.example"
    if not example.exists():
        return False
    path.write_text(
        example.read_text(encoding="utf-8-sig"),
        encoding="utf-8",
    )
    logger.info("Создан %s из .env.example", path)
    return True


def read_settings(name: str) -> dict[str, str]:
    """Текущие значения полей скринера (из `.env`, иначе дефолт)."""
    fields = fields_for(name)
    if fields is None:
        raise KeyError(name)
    ensure_env_file(name)
    env = ScreenerEnv(_env_dir(name))
    return {field.key: env.string(field.key, _default_for(field)) for field in fields}


def write_settings(name: str, body: dict[str, Any]) -> dict[str, str]:
    """Проверить и записать переданные поля в `.env` скринера."""
    fields = fields_for(name)
    if fields is None:
        raise KeyError(name)
    ensure_env_file(name)
    allowed = {field.key: field for field in fields}
    updates: dict[str, str] = {}
    for key, value in body.items():
        field = allowed.get(key)
        if field is None:
            continue
        updates[key] = normalize(field, value)
    if not updates:
        raise ValueError("нет допустимых параметров")
    path = _env_dir(name) / ".env"
    _update_env(path, updates)
    logger.info("Настройки %s сохранены: %s", name, ", ".join(sorted(updates)))
    return updates


def _update_env(path: Path, updates: dict[str, str]) -> None:
    """Обновить только указанные ключи, сохранив остальные строки и комментарии."""
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8-sig").splitlines()

    result: list[str] = []
    seen: set[str] = set()
    for line in lines:
        match = _ENV_LINE.match(line)
        if match and match.group("key") in updates:
            key = match.group("key")
            comment = match.group("comment") or ""
            result.append(f"{key}={updates[key]}{comment}")
            seen.add(key)
        else:
            result.append(line)

    for key, value in updates.items():
        if key not in seen:
            result.append(f"{key}={value}")

    payload = "\n".join(result).rstrip("\n") + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(payload, encoding="utf-8")
    temp.replace(path)
