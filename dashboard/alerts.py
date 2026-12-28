"""Алерты приближения цены к POC и уровням с отправкой в Telegram.

Правила и тонкие настройки хранятся в ``data/dashboard/alerts.json``,
состояние обхода зон и последние события — в ``alerts_state.json``.
Фоновый цикл планировщика проверяет правила раз в ``poll_sec``; каждое
срабатывание пишется в ``logs/alerts.jsonl`` и уходит в Telegram через
общий :class:`core.notifier.Notifier`.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from core.config import Config
from core.indicators import atr as atr_ind
from core.logger import get_logger
from core.notifier import Notifier
from dashboard.config import DATA_DIR, PROJECT_ROOT
from dashboard.fetcher import DashboardFetcher
from dashboard.watchlist import normalize_symbol

logger = get_logger(__name__)

ALERTS_FILE = DATA_DIR / "alerts.json"
STATE_FILE = DATA_DIR / "alerts_state.json"
EVENTS_LOG = PROJECT_ROOT / "logs" / "alerts.jsonl"
MSK = timezone(timedelta(hours=3))

LEVEL_TYPES: tuple[str, ...] = ("poc", "manual", "round")
LEVEL_TITLES = {
    "poc": "POC",
    "manual": "Ручной уровень",
    "round": "Круглое число",
}
DIRECTIONS: tuple[str, ...] = ("any", "above", "below")
DIRECTION_TITLES = {
    "any": "Любой подход",
    "above": "Сверху (цена выше)",
    "below": "Снизу (цена ниже)",
}
THRESHOLD_MODES: tuple[str, ...] = ("pct", "atr")
THRESHOLD_TITLES = {"pct": "% от уровня", "atr": "ATR ×"}
MAX_EVENTS = 100
_NOTE_MAX = 200
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "да"):
        return True
    if text in ("0", "false", "no", "off", "нет"):
        return False
    return default


def _as_float(value: Any) -> float:
    try:
        result = float(str(value).replace(",", "."))
    except (TypeError, ValueError) as exc:
        raise ValueError("ожидается число") from exc
    if not math.isfinite(result):
        raise ValueError("ожидается конечное число")
    return result


def _as_int(value: Any) -> int:
    try:
        result = int(float(str(value).replace(",", ".")))
    except (TypeError, ValueError) as exc:
        raise ValueError("ожидается целое число") from exc
    return result


def _msk_day(moment: datetime) -> str:
    return moment.astimezone(MSK).date().isoformat()


def _in_quiet_hours(settings: AlertSettings, moment: datetime) -> bool:
    if not settings.quiet_hours_enabled:
        return False
    local = moment.astimezone(MSK)
    current = local.hour * 60 + local.minute
    start = _minutes(settings.quiet_from)
    end = _minutes(settings.quiet_to)
    if start == end:
        return False
    if start < end:
        return start <= current < end
    return current >= start or current < end


def _minutes(hhmm: str) -> int:
    hour, minute = hhmm.split(":")
    return int(hour) * 60 + int(minute)


@dataclass(slots=True)
class AlertSettings:
    """Общие тонкие настройки наблюдения за уровнями."""

    enabled: bool = True
    poll_sec: int = 30
    default_threshold_pct: float = 1.0
    default_cooldown_min: int = 60
    quiet_hours_enabled: bool = False
    quiet_from: str = "23:00"
    quiet_to: str = "07:00"
    send_telegram: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class AlertRule:
    """Одно правило приближения цены к уровню."""

    id: str
    symbol: str
    level_type: str = "poc"
    price: float | None = None
    direction: str = "any"
    threshold_mode: str = "pct"
    threshold_value: float = 1.0
    cooldown_min: int = 60
    once_per_day: bool = False
    enabled: bool = True
    note: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_settings(raw: dict[str, Any], base: AlertSettings) -> AlertSettings:
    poll_sec = _as_int(raw.get("poll_sec", base.poll_sec))
    if not 10 <= poll_sec <= 600:
        raise ValueError("Интервал проверки: 10–600 сек")
    threshold = _as_float(
        raw.get("default_threshold_pct", base.default_threshold_pct)
    )
    if not 0 < threshold <= 50:
        raise ValueError("Порог по умолчанию: от 0 до 50%")
    cooldown = _as_int(
        raw.get("default_cooldown_min", base.default_cooldown_min)
    )
    if not 0 <= cooldown <= 10080:
        raise ValueError("Cooldown по умолчанию: 0–10080 мин")
    quiet_from = str(raw.get("quiet_from", base.quiet_from)).strip()
    quiet_to = str(raw.get("quiet_to", base.quiet_to)).strip()
    if not _TIME_RE.match(quiet_from) or not _TIME_RE.match(quiet_to):
        raise ValueError("Тихие часы: формат ЧЧ:ММ")
    return AlertSettings(
        enabled=_as_bool(raw.get("enabled", base.enabled), base.enabled),
        poll_sec=poll_sec,
        default_threshold_pct=round(threshold, 4),
        default_cooldown_min=cooldown,
        quiet_hours_enabled=_as_bool(
            raw.get("quiet_hours_enabled", base.quiet_hours_enabled),
            base.quiet_hours_enabled,
        ),
        quiet_from=quiet_from,
        quiet_to=quiet_to,
        send_telegram=_as_bool(
            raw.get("send_telegram", base.send_telegram), base.send_telegram
        ),
    )


def _validate_rule(
    raw: dict[str, Any],
    *,
    rule_id: str,
    created_at: str,
) -> AlertRule:
    symbol = normalize_symbol(str(raw.get("symbol", "")))
    if symbol is None:
        raise ValueError("Неверный тикер")
    level_type = str(raw.get("level_type", "poc")).strip().lower()
    if level_type not in LEVEL_TYPES:
        raise ValueError("Неизвестный тип уровня")
    price: float | None = None
    if level_type == "manual":
        if raw.get("price") in (None, ""):
            raise ValueError("Для ручного уровня укажите цену")
        price = _as_float(raw.get("price"))
        if price <= 0:
            raise ValueError("Цена уровня должна быть > 0")
    direction = str(raw.get("direction", "any")).strip().lower()
    if direction not in DIRECTIONS:
        raise ValueError("Неизвестное направление подхода")
    threshold_mode = str(raw.get("threshold_mode", "pct")).strip().lower()
    if threshold_mode not in THRESHOLD_MODES:
        raise ValueError("Порог: pct или atr")
    default_threshold = 1.0
    threshold_value = _as_float(raw.get("threshold_value", default_threshold))
    if not 0 < threshold_value <= 100:
        raise ValueError("Порог должен быть больше 0 и не больше 100")
    cooldown_min = _as_int(raw.get("cooldown_min", 60))
    if not 0 <= cooldown_min <= 10080:
        raise ValueError("Cooldown: 0–10080 минут")
    note = str(raw.get("note") or "").strip()[:_NOTE_MAX]
    return AlertRule(
        id=rule_id,
        symbol=symbol,
        level_type=level_type,
        price=price,
        direction=direction,
        threshold_mode=threshold_mode,
        threshold_value=round(threshold_value, 4),
        cooldown_min=cooldown_min,
        once_per_day=_as_bool(raw.get("once_per_day", False)),
        enabled=_as_bool(raw.get("enabled", True), True),
        note=note,
        created_at=created_at,
    )


class AlertStore:
    """JSON-хранилище правил, настроек, состояния и последних событий."""

    def __init__(
        self,
        path: Path | None = None,
        state_path: Path | None = None,
    ) -> None:
        self._path = path or ALERTS_FILE
        self._state_path = state_path or STATE_FILE
        self.settings = AlertSettings()
        self.rules: list[AlertRule] = []
        self.state: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.updated_at: str | None = None
        self._load()
        self._load_state()

    def snapshot(self) -> dict[str, Any]:
        """Правила с последним известным состоянием для UI."""
        rules: list[dict[str, Any]] = []
        for rule in self.rules:
            item = rule.to_dict()
            item["state"] = self.state.get(rule.id, {})
            rules.append(item)
        return {
            "settings": self.settings.to_dict(),
            "rules": rules,
            "events": self.events[:MAX_EVENTS],
            "updated_at": self.updated_at,
        }

    def add_rule(self, raw: dict[str, Any]) -> AlertRule:
        data = dict(raw)
        if data.get("threshold_value") in (None, "") and (
            data.get("threshold_mode", "pct") == "pct"
        ):
            data["threshold_value"] = self.settings.default_threshold_pct
        if data.get("cooldown_min") in (None, ""):
            data["cooldown_min"] = self.settings.default_cooldown_min
        now = _iso(_utc_now())
        rule = _validate_rule(
            data,
            rule_id=uuid.uuid4().hex[:10],
            created_at=now,
        )
        self.rules.append(rule)
        self._save()
        return rule

    def update_rule(self, rule_id: str, raw: dict[str, Any]) -> AlertRule | None:
        existing = self.get_rule(rule_id)
        if existing is None:
            return None
        merged = existing.to_dict()
        merged.update(raw)
        rule = _validate_rule(
            merged,
            rule_id=existing.id,
            created_at=existing.created_at,
        )
        index = self.rules.index(existing)
        self.rules[index] = rule
        self._save()
        return rule

    def remove_rule(self, rule_id: str) -> bool:
        rule = self.get_rule(rule_id)
        if rule is None:
            return False
        self.rules = [item for item in self.rules if item.id != rule_id]
        self.state.pop(rule_id, None)
        self._save()
        self._save_state()
        return True

    def get_rule(self, rule_id: str) -> AlertRule | None:
        key = str(rule_id or "").strip()
        for rule in self.rules:
            if rule.id == key:
                return rule
        return None

    def update_settings(self, raw: dict[str, Any]) -> AlertSettings:
        self.settings = _validate_settings(raw, self.settings)
        self._save()
        return self.settings

    def add_events(self, events: list[dict[str, Any]]) -> None:
        """Добавить события (новые сверху) и сохранить состояние."""
        if not events:
            return
        self.events = [*reversed(events), *self.events][:MAX_EVENTS]
        self.updated_at = _iso(_utc_now())
        self._save_state()

    def save_state(self) -> None:
        self.updated_at = _iso(_utc_now())
        self._save_state()

    def append_log(self, event: dict[str, Any], path: Path) -> None:
        """Дописать событие в JSONL-журнал (ошибки не роняют проверку)."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("Не удалось записать журнал алертов: %s", exc)

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            logger.warning("Не удалось прочитать правила алертов: %s", exc)
            return
        if not isinstance(raw, dict):
            return
        raw_settings = raw.get("settings")
        if isinstance(raw_settings, dict):
            try:
                self.settings = _validate_settings(raw_settings, self.settings)
            except ValueError as exc:
                logger.warning("Настройки алертов проигнорированы: %s", exc)
        for entry in raw.get("rules", []):
            if not isinstance(entry, dict):
                continue
            try:
                rule = _validate_rule(
                    entry,
                    rule_id=str(entry.get("id") or uuid.uuid4().hex[:10]),
                    created_at=str(entry.get("created_at") or _iso(_utc_now())),
                )
            except ValueError as exc:
                logger.warning("Правило алерта пропущено: %s", exc)
                continue
            self.rules.append(rule)

    def _load_state(self) -> None:
        if not self._state_path.exists():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            logger.warning("Не удалось прочитать состояние алертов: %s", exc)
            return
        if not isinstance(raw, dict):
            return
        states = raw.get("rules")
        if isinstance(states, dict):
            self.state = {
                str(key): value
                for key, value in states.items()
                if isinstance(value, dict)
            }
        events = raw.get("events")
        if isinstance(events, list):
            self.events = [item for item in events if isinstance(item, dict)]
        updated = raw.get("updated_at")
        self.updated_at = str(updated) if updated else None

    def _save(self) -> None:
        self._write_json(
            self._path,
            {
                "settings": self.settings.to_dict(),
                "rules": [rule.to_dict() for rule in self.rules],
            },
        )

    def _save_state(self) -> None:
        self._write_json(
            self._state_path,
            {
                "rules": self.state,
                "events": self.events,
                "updated_at": self.updated_at,
            },
        )

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        try:
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(path)
        except OSError as exc:
            logger.warning("Не удалось сохранить %s: %s", path.name, exc)


def _telegram_credentials() -> tuple[str, str]:
    """Токен и чат из окружения или корневого .env."""
    values: dict[str, Any] = {}
    try:
        values = dotenv_values(PROJECT_ROOT / ".env")
    except OSError:
        values = {}
    token = os.getenv("TELEGRAM_BOT_TOKEN") or str(
        values.get("TELEGRAM_BOT_TOKEN") or ""
    )
    chat = os.getenv("TELEGRAM_CHAT_ID") or str(
        values.get("TELEGRAM_CHAT_ID") or ""
    )
    return token.strip(), chat.strip()


def telegram_configured() -> bool:
    """Заполнены ли TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID."""
    token, chat = _telegram_credentials()
    return bool(token and chat)


def build_notifier() -> Notifier:
    """Создать Notifier с токеном из корневого .env."""
    token, chat = _telegram_credentials()
    return Notifier(Config(telegram_bot_token=token, telegram_chat_id=chat))


def _nearest_round_level(price: float) -> float | None:
    if price <= 0:
        return None
    step = 10 ** (math.floor(math.log10(price)) - 1)
    level = round(price / step) * step
    return level if level > 0 else None


def _distance_pct(price: float, level: float) -> float:
    return abs(price - level) / level * 100.0


def _direction_ok(price: float, level: float, direction: str) -> bool:
    if direction == "above":
        return price >= level
    if direction == "below":
        return price <= level
    return True


async def _symbol_atr_pct(client: Any, symbol: str) -> float | None:
    try:
        candles = await client.get_klines(symbol, "5", 20)
    except Exception as exc:  # noqa: BLE001 — ATR не должен ронять алерт
        logger.warning("ATR для %s недоступен: %s", symbol, exc)
        return None
    if len(candles) < 15:
        return None
    candles = sorted(candles, key=lambda candle: candle["open_time"])
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    closes = [float(c["close"]) for c in candles]
    values = atr_ind(highs, lows, closes, 14)
    if not values or closes[-1] <= 0:
        return None
    return values[-1] / closes[-1] * 100.0


def _poc_level(
    store: Any,
    config: Any,
    symbol: str,
    price: float,
) -> float | None:
    from bot_screener_yrovni.poc_scanner.clusters import (
        build_clusters,
        nearest_cluster,
    )

    levels = [
        level
        for level in store.levels(symbol)
        if level.confirmed
        and config.min_poc_age_days <= level.poc_age_days <= config.max_poc_age_days
    ]
    target = nearest_cluster(
        build_clusters(levels, config.cluster_merge_pct),
        price,
    )
    return target.level if target is not None else None


def format_event_message(event: dict[str, Any]) -> str:
    """Текст Telegram-уведомления по событию алерта."""
    title = LEVEL_TITLES.get(str(event.get("level_type")), "уровень")
    lines = [
        (
            f"🔔 {event.get('symbol')} приблизилась к {title} "
            f"{float(event.get('level', 0)):.8g}"
        ),
        (
            f"Цена: {float(event.get('price', 0)):.8g} · "
            f"отклонение {float(event.get('distance_pct', 0)):.2f}% "
            f"(порог {float(event.get('threshold_pct', 0)):.2f}%)"
        ),
    ]
    if event.get("note"):
        lines.append(f"Заметка: {event['note']}")
    stamp = _parse_dt(event.get("ts")) or _utc_now()
    lines.append(
        f"Время: {stamp.astimezone(MSK).strftime('%d.%m.%Y %H:%M:%S')} МСК"
    )
    return "\n".join(lines)


class AlertManager:
    """Проверка правил и отправка срабатываний."""

    def __init__(
        self,
        store: AlertStore | None = None,
        *,
        events_log: Path | None = None,
        fetcher_factory: Any | None = None,
        notifier_factory: Any | None = None,
    ) -> None:
        self.store = store or AlertStore()
        self._events_log = events_log or EVENTS_LOG
        self._fetcher_factory = fetcher_factory or (
            lambda: DashboardFetcher(api_key="", api_secret="")
        )
        self._notifier_factory = notifier_factory or build_notifier
        self._lock = asyncio.Lock()

    def payload(self) -> dict[str, Any]:
        """Данные для ``GET /api/alerts``."""
        data = self.store.snapshot()
        data.update(
            {
                "ok": True,
                "telegram_ready": telegram_configured(),
                "level_types": list(LEVEL_TYPES),
                "level_titles": LEVEL_TITLES,
                "directions": list(DIRECTIONS),
                "direction_titles": DIRECTION_TITLES,
                "threshold_modes": list(THRESHOLD_MODES),
                "threshold_titles": THRESHOLD_TITLES,
            }
        )
        return data

    async def check(
        self,
        *,
        now: datetime | None = None,
        fetcher: Any | None = None,
        notifier: Any | None = None,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        """Проверить все включённые правила и вернуть новые события."""
        async with self._lock:
            settings = self.store.settings
            if not settings.enabled and not force:
                return []
            moment = now or _utc_now()
            if (
                not force
                and settings.quiet_hours_enabled
                and _in_quiet_hours(settings, moment)
            ):
                return []
            rules = [rule for rule in self.store.rules if rule.enabled]
            if not rules:
                return []
            client = fetcher or self._fetcher_factory()
            try:
                tickers = await client.get_tickers()
            except Exception as exc:  # noqa: BLE001 — сеть не роняет цикл
                logger.warning("Алерты: тикеры недоступны: %s", exc)
                return []
            prices: dict[str, float] = {}
            for ticker in tickers:
                symbol = str(ticker.get("symbol", "")).upper()
                try:
                    last_price = float(ticker.get("lastPrice") or 0)
                except (TypeError, ValueError):
                    continue
                if symbol and last_price > 0:
                    prices[symbol] = last_price

            levels = await self._resolve_levels(rules, prices, client)
            atrs: dict[str, float | None] = {}
            for rule in rules:
                if rule.threshold_mode == "atr":
                    atrs = await self._ensure_atr(
                        client, rules, prices, atrs
                    )
                    break

            events: list[dict[str, Any]] = []
            for rule in rules:
                price = prices.get(rule.symbol)
                previous = self.store.state.get(rule.id, {})
                checked_at = _iso(moment)
                if price is None:
                    self.store.state[rule.id] = {
                        **previous,
                        "last_in_zone": False,
                        "last_checked_at": checked_at,
                    }
                    continue
                level = levels.get(rule.id)
                if level is None:
                    self.store.state[rule.id] = {
                        **previous,
                        "last_in_zone": False,
                        "last_level": None,
                        "last_price": price,
                        "last_distance_pct": None,
                        "last_checked_at": checked_at,
                    }
                    continue
                distance = _distance_pct(price, level)
                if rule.threshold_mode == "atr":
                    atr_pct = atrs.get(rule.symbol)
                    if not atr_pct:
                        self.store.state[rule.id] = {
                            **previous,
                            "last_in_zone": False,
                            "last_level": level,
                            "last_price": price,
                            "last_distance_pct": round(distance, 4),
                            "last_checked_at": checked_at,
                        }
                        continue
                    threshold_pct = atr_pct * rule.threshold_value
                else:
                    threshold_pct = rule.threshold_value
                in_zone = (
                    distance <= threshold_pct
                    and _direction_ok(price, level, rule.direction)
                )
                prev_level = previous.get("last_level")
                same_level = (
                    prev_level is not None
                    and abs(float(prev_level) - level)
                    <= max(1e-12, abs(level) * 1e-9)
                )
                was_in_zone = bool(previous.get("last_in_zone")) and same_level
                state = {
                    **previous,
                    "last_in_zone": in_zone,
                    "last_level": level,
                    "last_price": price,
                    "last_distance_pct": round(distance, 4),
                    "last_checked_at": checked_at,
                }
                if in_zone and not was_in_zone:
                    last_fired = _parse_dt(previous.get("last_fired_at"))
                    cooldown_ok = (
                        last_fired is None
                        or (moment - last_fired).total_seconds()
                        >= rule.cooldown_min * 60
                    )
                    day_ok = (
                        not rule.once_per_day
                        or previous.get("last_fired_day") != _msk_day(moment)
                    )
                    if cooldown_ok and day_ok:
                        event = {
                            "id": uuid.uuid4().hex[:10],
                            "ts": checked_at,
                            "rule_id": rule.id,
                            "symbol": rule.symbol,
                            "level_type": rule.level_type,
                            "level": round(level, 8),
                            "price": round(price, 8),
                            "distance_pct": round(distance, 3),
                            "threshold_pct": round(threshold_pct, 3),
                            "direction": rule.direction,
                            "note": rule.note,
                            "telegram": False,
                        }
                        event["message"] = format_event_message(event)
                        events.append(event)
                        state["last_fired_at"] = checked_at
                        state["last_fired_day"] = _msk_day(moment)
                self.store.state[rule.id] = state

            if events:
                await self._send(events, settings, notifier)
                self.store.add_events(events)
                for event in events:
                    self.store.append_log(event, self._events_log)
            else:
                self.store.save_state()
            return events

    async def _resolve_levels(
        self,
        rules: list[AlertRule],
        prices: dict[str, float],
        client: Any,
    ) -> dict[str, float]:
        del client
        levels: dict[str, float] = {}
        poc_rules = [rule for rule in rules if rule.level_type == "poc"]
        poc_store = None
        poc_config = None
        if poc_rules:
            try:
                from bot_screener_yrovni.poc_scanner.config import POCConfig
                from bot_screener_yrovni.poc_scanner.store import POCStore

                env_file = PROJECT_ROOT / "bot_screener_yrovni" / ".env"
                poc_config = POCConfig.from_env("", env_file)
                db_path = (
                    poc_config.db_path
                    if poc_config.db_path.is_absolute()
                    else PROJECT_ROOT / poc_config.db_path
                )
                if db_path.exists():
                    poc_store = POCStore(db_path)
            except Exception as exc:  # noqa: BLE001 — БД не должна ронять UI
                logger.warning("Алерты: POC-хранилище недоступно: %s", exc)
        try:
            for rule in rules:
                price = prices.get(rule.symbol)
                if rule.level_type == "manual":
                    levels[rule.id] = float(rule.price or 0.0)
                elif rule.level_type == "round" and price is not None:
                    level = _nearest_round_level(price)
                    if level is not None:
                        levels[rule.id] = level
                elif (
                    rule.level_type == "poc"
                    and price is not None
                    and poc_store is not None
                    and poc_config is not None
                ):
                    try:
                        level = _poc_level(
                            poc_store, poc_config, rule.symbol, price
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Алерты: POC для %s не рассчитан: %s",
                            rule.symbol,
                            exc,
                        )
                        level = None
                    if level is not None:
                        levels[rule.id] = level
        finally:
            if poc_store is not None:
                poc_store.close()
        return levels

    async def _ensure_atr(
        self,
        client: Any,
        rules: list[AlertRule],
        prices: dict[str, float],
        atrs: dict[str, float | None],
    ) -> dict[str, float | None]:
        symbols = {
            rule.symbol
            for rule in rules
            if rule.threshold_mode == "atr" and rule.symbol in prices
        }
        missing = [symbol for symbol in symbols if symbol not in atrs]
        if not missing:
            return atrs
        results = await asyncio.gather(
            *(_symbol_atr_pct(client, symbol) for symbol in missing),
            return_exceptions=True,
        )
        for symbol, result in zip(missing, results, strict=False):
            atrs[symbol] = (
                None if isinstance(result, BaseException) else result
            )
        return atrs

    async def _send(
        self,
        events: list[dict[str, Any]],
        settings: AlertSettings,
        notifier: Any | None,
    ) -> None:
        if not settings.send_telegram:
            return
        sender = notifier or self._notifier_factory()
        if not getattr(sender, "enabled", True):
            return
        for event in events:
            try:
                await sender.notify(format_event_message(event))
                event["telegram"] = True
            except Exception as exc:  # noqa: BLE001 — Telegram не блокирует
                logger.warning("Алерты: Telegram не отправлен: %s", exc)

    async def test_telegram(self) -> tuple[bool, str]:
        """Отправить тестовое сообщение."""
        sender = self._notifier_factory()
        if not getattr(sender, "enabled", False):
            return (
                False,
                (
                    "Telegram не настроен: нужны TELEGRAM_BOT_TOKEN и "
                    "TELEGRAM_CHAT_ID"
                ),
            )
        try:
            await sender.notify(
                "✅ Тест алертов дашборда: Telegram-уведомления работают."
            )
        except Exception as exc:  # noqa: BLE001
            return False, f"Ошибка отправки: {exc}"
        return True, "Тестовое сообщение отправлено"
