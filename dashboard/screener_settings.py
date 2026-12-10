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
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "value": value,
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
        "BTCUSDT,ETHUSDT",
    ),
)

_TIMEFRAME_CHOICES = ("1", "3", "5", "15", "30", "60")


def _coins(
    turnover: str,
    max_price: str,
    exclude: str,
) -> tuple[EnvField, ...]:
    """Общие фильтры монет с нужными значениями по умолчанию."""
    common, price, names = _COMMON_COINS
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
    "impulse": _coins("30000000", "0", "BTCUSDT,ETHUSDT"),
    "krugloe": (
        *_coins("3000000", "50", "BTCUSDT,ETHUSDT"),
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
        *_coins("30000000", "0", "BTCUSDT,ETHUSDT"),
        EnvField("TIMEFRAME", "Таймфрейм", "timeframe", "5", choices=_TIMEFRAME_CHOICES),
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
        *_coins("30000000", "0", "BTCUSDT,ETHUSDT"),
        EnvField("POC_WINDOW_MIN", "Окно POC (мин)", "number", "30", 5, 1440),
        EnvField("VALUE_AREA_PCT", "Value Area (0–1)", "number", "0.7", 0.1, 1),
        EnvField("ADX_PERIOD", "Период ADX", "int", "14", 2, 200),
        EnvField("ADX_THRESHOLD", "Порог ADX (тренд = нет входа)", "number", "30", 0, 100),
        EnvField("GRID_LEVELS", "Уровней сетки на сторону", "int", "3", 1, 10),
        EnvField("TP_OFFSET_PCT", "TP2 ближе к POC (0–1)", "number", "0.01", 0, 0.5),
    ),
    "extremes": (
        *_coins("10000000", "0", "BTCUSDT,ETHUSDT"),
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
        *_coins("10000000", "0", "BTCUSDT,ETHUSDT"),
        EnvField("TIMEFRAMES", "Таймфреймы (через запятую)", "csv", "1,5"),
        EnvField("MIN_STREAK", "Мин. серия свечей", "int", "4", 2, 50),
        EnvField("MIX_WINDOW", "Окно «почти серии»", "int", "7", 3, 50),
        EnvField("MIX_SAME", "Свечей в одну сторону", "int", "6", 2, 50),
        EnvField("MIX_MOVE_PCT", "Ход «почти серии» (%)", "number", "3.0", 0, 100),
        EnvField("LOOKBACK_BARS", "Свечей для анализа", "int", "50", 10, 1000),
    ),
    "pump": (
        *_coins("1000000", "0.5", "BTCUSDT,ETHUSDT"),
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
    # POC-вселенная берётся из панели «Все монеты» + POC_SYMBOLS.
    "yrovni": (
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
        EnvField("TOUCH_LOOKBACK_HOURS", "Смотреть назад (часов)", "number", "48", 1, 720),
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
        "Рынок для POC берётся из настроек «Все монеты»; POC_SYMBOLS сканируются "
        "всегда. Изменения POC применяются после перезапуска сервера."
    ),
}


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
    return str(round(value)) if integer else f"{value:g}"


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

    if field.kind in ("int", "number"):
        try:
            number = float(text.replace(",", "."))
        except ValueError as exc:
            raise ValueError(f"{field.label}: нужно число") from exc
        number = _clamp(number, field)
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


def read_settings(name: str) -> dict[str, str]:
    """Текущие значения полей скринера (из `.env`, иначе дефолт)."""
    fields = fields_for(name)
    if fields is None:
        raise KeyError(name)
    spec = SCREENERS_BY_NAME[name]
    env = ScreenerEnv(PROJECT_ROOT / spec.dir_name)
    return {field.key: env.string(field.key, field.default) for field in fields}


def write_settings(name: str, body: dict[str, Any]) -> dict[str, str]:
    """Проверить и записать переданные поля в `.env` скринера."""
    fields = fields_for(name)
    if fields is None:
        raise KeyError(name)
    allowed = {field.key: field for field in fields}
    updates: dict[str, str] = {}
    for key, value in body.items():
        field = allowed.get(key)
        if field is None:
            continue
        updates[key] = normalize(field, value)
    if not updates:
        raise ValueError("нет допустимых параметров")
    spec = SCREENERS_BY_NAME[name]
    path = PROJECT_ROOT / spec.dir_name / ".env"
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
