"""NewsScanner: бесплатные новостные источники → сигналы по SYMBOL_LIST.

Источники (все без платных ключей):
1. OpenNews Free API (https://ai.6551.io) — основной, с AI-оценкой score/grade.
2. CryptoPanic Public API (auth_token=free) — votes + panic_score.
3. RSS-агрегация (feedparser) — fallback, эвристика важности по тиру.

Пайплайн: fetch → normalize → filter_by_symbol → filter_by_importance →
deduplicate (URL + title, окно DEDUP_WINDOW_SEC) → send_signal.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from core.config import PROJECT_ROOT
from core.jsonl_log import JsonlLogger
from scanner_news.config import NewsConfig

logger = logging.getLogger(__name__)

SIGNAL_TYPE = "NEWS_ALERT"
BULLISH = "bullish"
BEARISH = "bearish"
NEUTRAL = "neutral"
VALID_SIGNALS = (BULLISH, BEARISH, NEUTRAL)

# Приоритет источников при дедупликации: меньше = главнее
SOURCE_PRIORITY = {"opennews": 0, "cryptopanic": 1}

# Домены Tier 1 для эвристики RSS
TIER1_DOMAINS = (
    "coindesk.com",
    "cointelegraph.com",
    "theblock.co",
    "decrypt.co",
    "bloomberg.com",
    "reuters.com",
    "cnbc.com",
    "yahoo.com",
    "theguardian.com",
    "bitcoinmagazine.com",
    "blockworks.co",
    "dlnews.com",
)
TIER1_TITLE_HINTS = (
    "coindesk",
    "cointelegraph",
    "the block",
    "decrypt",
    "bloomberg",
    "reuters",
    "cnbc",
    "yahoo finance",
    "guardian",
    "bitcoin magazine",
    "blockworks",
    "dl news",
)

# Человеческие названия монет для поиска упоминаний в тексте новости
COIN_ALIASES: dict[str, tuple[str, ...]] = {
    "SOL": ("solana",),
    "AVAX": ("avalanche",),
    "LINK": ("chainlink",),
    "BTC": ("bitcoin",),
    "ETH": ("ethereum", "ether"),
    "BNB": ("binance coin",),
    "XRP": ("ripple",),
    "DOGE": ("dogecoin",),
    "ADA": ("cardano",),
    "DOT": ("polkadot",),
    "MATIC": ("polygon",),
    "POL": ("polygon",),
    "TON": ("toncoin",),
    "ARB": ("arbitrum",),
    "OP": ("optimism",),
    "ATOM": ("cosmos",),
    "LTC": ("litecoin",),
    "BCH": ("bitcoin cash",),
    "TRX": ("tron",),
    "XLM": ("stellar",),
    "UNI": ("uniswap",),
    "AAVE": ("aave",),
    "APT": ("aptos",),
    "FIL": ("filecoin",),
    "NEAR": ("near protocol",),
    "SUI": ("sui",),
    "INJ": ("injective",),
    "SEI": ("sei",),
}

RSS_BULLISH_WORDS = (
    "surge",
    "surges",
    "rally",
    "rallies",
    "soar",
    "soars",
    "gain",
    "gains",
    "bullish",
    "all-time high",
    "ath",
    "jumps",
    "jump",
    "breakout",
    "adoption",
    "partnership",
    "upgrade",
    "approval",
)
RSS_BEARISH_WORDS = (
    "plunge",
    "plunges",
    "crash",
    "crashes",
    "drop",
    "drops",
    "falls",
    "fall",
    "bearish",
    "hack",
    "exploit",
    "lawsuit",
    "ban",
    "bans",
    "outflow",
    "outflows",
    "liquidation",
    "delist",
    "delisting",
)


class _ServiceUnavailable(Exception):
    """Источник временно недоступен (HTTP 503)."""


class _RateLimited(Exception):
    """Превышен лимит запросов (HTTP 429)."""


def _iso_utc(ts: float) -> str:
    """Timestamp → ISO-8601 UTC с секундами и Z."""
    return (
        datetime.fromtimestamp(ts, tz=UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def normalize_url(url: str) -> str:
    """Нормализовать URL: без utm/fbclid/ref, без якоря, без www и хвоста /."""
    text = (url or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if not parts.scheme:
        return text.lower()
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
        and key.lower() not in ("fbclid", "gclid", "ref", "source")
    ]
    host = parts.netloc.lower()
    host = host.removeprefix("www.")
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(
        (
            parts.scheme.lower(),
            host,
            path,
            urlencode(sorted(query)),
            "",
        ),
    )


def normalize_title(title: str) -> str:
    """Нормализовать заголовок: lowercase, без пунктуации, один пробел."""
    text = (title or "").lower()
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def source_priority(source: str) -> int:
    """Приоритет источника при дедупликации (меньше = главнее)."""
    if source in SOURCE_PRIORITY:
        return SOURCE_PRIORITY[source]
    if source.startswith("rss"):
        return 2
    return 3


def _base_symbol(symbol: str) -> str:
    """SOLUSDT → SOL; SOL → SOL."""
    upper = symbol.strip().upper()
    for suffix in ("USDT", "USDC", "USD"):
        if upper.endswith(suffix) and len(upper) > len(suffix):
            return upper[: -len(suffix)]
    return upper


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_signal(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in VALID_SIGNALS else NEUTRAL


def _grade_for(importance: float) -> str:
    if importance >= 70:
        return "A"
    if importance >= 50:
        return "B"
    return "C"


def _published_iso(value: Any) -> str:
    """Привести дату публикации к ISO-8601 UTC (или вернуть как есть)."""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return _iso_utc(ts)
    text = str(value).strip()
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return (
            parsed.astimezone(UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
    except (TypeError, ValueError):
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return (
            parsed.astimezone(UTC)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
    except ValueError:
        return text


def _rss_domain(feed_url: str) -> str:
    """Домен ленты без www: https://www.coindesk.com/rss → coindesk.com."""
    host = (urlsplit(feed_url).netloc or "").lower()
    return host.removeprefix("www.")


def _rss_source(feed_url: str) -> str:
    """Источник вида rss:coindesk."""
    domain = _rss_domain(feed_url)
    label = domain.split(".")[0] if domain else "feed"
    return f"rss:{label}"


def _is_tier1(feed_url: str, feed_title: str) -> bool:
    domain = _rss_domain(feed_url)
    if any(domain == item or domain.endswith("." + item) for item in TIER1_DOMAINS):
        return True
    title = feed_title.lower()
    return any(hint in title for hint in TIER1_TITLE_HINTS)


def _matches_word(word: str, text: str) -> bool:
    pattern = re.compile(
        r"(?<![A-Za-z0-9])" + re.escape(word) + r"(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    return pattern.search(text) is not None


def _rss_signal(title: str, summary: str) -> str:
    """Простая эвристика направления для RSS по ключевым словам."""
    text = f"{title} {summary}"
    bull = sum(1 for word in RSS_BULLISH_WORDS if _matches_word(word, text))
    bear = sum(1 for word in RSS_BEARISH_WORDS if _matches_word(word, text))
    if bull > bear:
        return BULLISH
    if bear > bull:
        return BEARISH
    return NEUTRAL


class NewsScanner:
    """Новостной сканер: 3 бесплатных источника → сигналы NEWS_ALERT."""

    def __init__(
        self,
        cfg: NewsConfig,
        *,
        clock: Callable[[], float] = time.time,
        jsonl: JsonlLogger | None = None,
        http_get: Callable[..., Any] | None = None,
        http_post: Callable[..., Any] | None = None,
        feedparser_module: Any = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleep
        self.jsonl = jsonl or JsonlLogger(cfg.log_file, clock=clock)
        self._http_get = http_get
        self._http_post = http_post
        self._feedparser_module = feedparser_module
        self._opennews_block_until = 0.0
        self._cryptopanic_block_until = 0.0
        self._seen: dict[str, float] = {}
        self._regex_cache: dict[str, re.Pattern[str]] = {}
        self._load_state()

    # ============================== Состояние ==============================

    def _state_path(self) -> Path:
        path = Path(self.cfg.state_file)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _load_state(self) -> None:
        path = self._state_path()
        if not path.exists():
            return
        try:
            import json

            payload = json.loads(path.read_text(encoding="utf-8"))
            seen = payload.get("seen") or {}
            self._seen = {str(k): float(v) for k, v in seen.items()}
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("news state не прочитан: %s", exc)
            self._seen = {}

    def _save_state(self) -> None:
        import json

        now = self._clock()
        active = {
            key: ts
            for key, ts in self._seen.items()
            if now - ts < self.cfg.dedup_window_sec
        }
        self._seen = active
        path = self._state_path()
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(
                json.dumps({"seen": active}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(path)
        except OSError as exc:
            logger.warning("news state не сохранён: %s", exc)

    # ============================== HTTP ==============================

    def _get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """GET с повтором 2 раза и экспоненциальной паузой (кроме 429/503)."""
        getter = self._http_get
        if getter is None:
            import requests

            getter = requests.get
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                response = getter(
                    url,
                    params=params,
                    timeout=self.cfg.request_timeout_sec,
                )
                status = int(getattr(response, "status_code", 200))
                if status == 503:
                    raise _ServiceUnavailable(f"HTTP 503: {url}")
                if status == 429:
                    raise _RateLimited(f"HTTP 429: {url}")
                if status >= 400:
                    raise RuntimeError(f"HTTP {status}: {url}")
                return response.json()
            except (_ServiceUnavailable, _RateLimited):
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt >= 2:
                    break
                self._sleep(0.5 * (2**attempt))
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("пустой ответ HTTP")

    def _post(self, url: str, payload: dict[str, Any]) -> Any:
        poster = self._http_post
        if poster is None:
            import requests

            poster = requests.post
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                response = poster(
                    url,
                    json=payload,
                    timeout=self.cfg.request_timeout_sec,
                )
                status = int(getattr(response, "status_code", 200))
                if status >= 400:
                    raise RuntimeError(f"HTTP {status}: {url}")
                return response
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt >= 2:
                    break
                self._sleep(0.5 * (2**attempt))
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("пустой ответ HTTP POST")

    # ============================== Источники ==============================

    def fetch_opennews(self) -> list[dict[str, Any]]:
        """OpenNews Free API: news[] + tweets[] (кэшированные данные)."""
        if not self.cfg.opennews_enabled:
            return []
        now = self._clock()
        if now < self._opennews_block_until:
            return []
        started = now
        url = (
            self.cfg.opennews_base_url.rstrip("/")
            + "/"
            + self.cfg.opennews_endpoint.lstrip("/")
        )
        params: dict[str, Any] = {"category": self.cfg.opennews_category}
        if self.cfg.opennews_subcategory:
            params["subcategory"] = self.cfg.opennews_subcategory
        try:
            payload = self._get(url, params)
        except _ServiceUnavailable as exc:
            self._opennews_block_until = now + self.cfg.opennews_retry_sec
            self.jsonl.log("ERROR", source="opennews", message=str(exc))
            logger.warning("OpenNews 503 — повтор через %.0fс", self.cfg.opennews_retry_sec)
            return []
        except Exception as exc:  # noqa: BLE001
            self.jsonl.log("ERROR", source="opennews", message=str(exc))
            return []
        news, tweets = self._extract_opennews(payload)
        items: list[dict[str, Any]] = []
        for row in news:
            raw = dict(row)
            raw["_source"] = "opennews"
            raw["_kind"] = "news"
            items.append(raw)
        for row in tweets:
            raw = dict(row)
            raw["_source"] = "opennews"
            raw["_kind"] = "tweet"
            items.append(raw)
        self.jsonl.log(
            "NEWS_FETCHED",
            source="opennews",
            count=len(items),
            duration_ms=int((self._clock() - started) * 1000),
        )
        return items

    @staticmethod
    def _extract_opennews(payload: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        news: list[dict[str, Any]] = []
        tweets: list[dict[str, Any]] = []

        def take(obj: Any) -> None:
            if isinstance(obj, list):
                news.extend(x for x in obj if isinstance(x, dict))
                return
            if not isinstance(obj, dict):
                return
            if isinstance(obj.get("news"), list):
                news.extend(x for x in obj["news"] if isinstance(x, dict))
            if isinstance(obj.get("tweets"), list):
                tweets.extend(x for x in obj["tweets"] if isinstance(x, dict))
            data = obj.get("data")
            if isinstance(data, (dict, list)):
                take(data)
            elif "title" in obj and "news" not in obj:
                news.append(obj)

        take(payload)
        return news, tweets

    def fetch_cryptopanic(self) -> list[dict[str, Any]]:
        """CryptoPanic Public API: /posts/?auth_token=free..."""
        if not self.cfg.cryptopanic_enabled:
            return []
        now = self._clock()
        if now < self._cryptopanic_block_until:
            return []
        started = now
        url = self.cfg.cryptopanic_base_url.rstrip("/") + "/posts/"
        params: dict[str, Any] = {
            "auth_token": "free",
            "public": "true",
            "kind": "news",
            "filter": self.cfg.cryptopanic_filter,
        }
        currencies = ",".join(
            dict.fromkeys(_base_symbol(s) for s in self.cfg.symbol_list),
        )
        if currencies:
            params["currencies"] = currencies
        try:
            payload = self._get(url, params)
        except _RateLimited as exc:
            self._cryptopanic_block_until = now + self.cfg.cryptopanic_backoff_sec
            self.jsonl.log("ERROR", source="cryptopanic", message=str(exc))
            logger.warning(
                "CryptoPanic rate limit — пауза %.0fс",
                self.cfg.cryptopanic_backoff_sec,
            )
            return []
        except Exception as exc:  # noqa: BLE001
            self.jsonl.log("ERROR", source="cryptopanic", message=str(exc))
            return []
        rows: Any = payload
        if isinstance(payload, dict):
            rows = payload.get("results")
        items: list[dict[str, Any]] = []
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    raw = dict(row)
                    raw["_source"] = "cryptopanic"
                    items.append(raw)
        self.jsonl.log(
            "NEWS_FETCHED",
            source="cryptopanic",
            count=len(items),
            duration_ms=int((self._clock() - started) * 1000),
        )
        return items

    def _feedparser(self) -> Any:
        if self._feedparser_module is not None:
            return self._feedparser_module
        import feedparser

        return feedparser

    def fetch_rss(self) -> list[dict[str, Any]]:
        """RSS-агрегация через feedparser; битые ленты пропускаются."""
        if not self.cfg.rss_enabled:
            return []
        parser = self._feedparser()
        items: list[dict[str, Any]] = []
        for feed_url in self.cfg.rss_feeds:
            started = self._clock()
            source = _rss_source(feed_url)
            try:
                parsed = parser.parse(feed_url)
                entries = self._obj_get(parsed, "entries") or []
                bozo = self._obj_get(parsed, "bozo", 0)
                feed_info = self._obj_get(parsed, "feed") or {}
            except Exception as exc:  # noqa: BLE001
                self.jsonl.log("ERROR", source=source, message=str(exc))
                continue
            if bozo and not entries:
                self.jsonl.log(
                    "ERROR",
                    source=source,
                    message="RSS-лента недоступна",
                )
                continue
            feed_title = ""
            if isinstance(feed_info, dict):
                feed_title = str(feed_info.get("title") or "")
            tier1 = _is_tier1(feed_url, feed_title)
            count = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                title = str(entry.get("title") or "").strip()
                link = str(entry.get("link") or "").strip()
                if not title and not link:
                    continue
                summary = entry.get("summary") or entry.get("description") or ""
                published = (
                    entry.get("published")
                    or entry.get("updated")
                    or entry.get("created")
                    or ""
                )
                items.append(
                    {
                        "_source": source,
                        "_tier1": tier1,
                        "_feed_title": feed_title,
                        "title": title,
                        "link": link,
                        "summary": str(summary),
                        "published": str(published),
                    },
                )
                count += 1
            self.jsonl.log(
                "NEWS_FETCHED",
                source=source,
                count=count,
                duration_ms=int((self._clock() - started) * 1000),
            )
        return items

    @staticmethod
    def _obj_get(obj: Any, key: str, default: Any = None) -> Any:
        """Достать поле из dict или объекта (feedparser / тестовые заглушки)."""
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    # ============================== Нормализация ==============================

    def normalize(self, raw: dict[str, Any], source: str = "") -> dict[str, Any]:
        """Привести сырую новость любого источника к единому формату."""
        effective = str(raw.get("_source") or source or "unknown")
        if effective == "opennews":
            return self._normalize_opennews(raw)
        if effective == "cryptopanic":
            return self._normalize_cryptopanic(raw)
        if effective.startswith("rss:"):
            return self._normalize_rss(raw, effective)
        return self._make_normalized(
            source=effective,
            title=str(raw.get("title") or ""),
            url=str(raw.get("url") or raw.get("link") or ""),
            published_at=raw.get("published_at") or "",
            importance=_to_float(raw.get("importance") or raw.get("score")) or 0.0,
            signal=_normalize_signal(raw.get("signal")),
            coins=self._coins_from_raw(raw),
            raw=raw,
            grade=str(raw.get("grade") or ""),
        )

    def _make_normalized(
        self,
        *,
        source: str,
        title: str,
        url: str,
        published_at: Any,
        importance: float,
        signal: str,
        coins: list[str],
        raw: dict[str, Any],
        grade: str,
    ) -> dict[str, Any]:
        grade_value = grade or _grade_for(importance)
        return {
            "ts": _iso_utc(self._clock()),
            "symbol": "",
            "source": source,
            "title": title.strip(),
            "url": url.strip(),
            "published_at": _published_iso(published_at),
            "importance": round(float(importance), 2),
            "signal": signal,
            "coins": coins,
            "grade": grade_value,
            "raw": {k: v for k, v in raw.items() if not str(k).startswith("_")},
        }

    def _normalize_opennews(self, raw: dict[str, Any]) -> dict[str, Any]:
        kind = raw.get("_kind") or "news"
        if kind == "tweet":
            title = str(
                raw.get("content") or raw.get("text") or raw.get("title") or "",
            )[:500]
            url = str(raw.get("url") or raw.get("link") or "")
            if not url and raw.get("id"):
                url = f"https://x.com/i/status/{raw['id']}"
            published = raw.get("published_at") or raw.get("created_at") or ""
        else:
            title = str(raw.get("title") or "")
            url = str(raw.get("url") or raw.get("link") or "")
            published = (
                raw.get("published_at")
                or raw.get("created_at")
                or raw.get("date")
                or ""
            )
        importance = _to_float(raw.get("score"))
        if importance is None:
            relevance = _to_float(raw.get("relevance"))
            if relevance is not None:
                importance = relevance * 100.0 if relevance <= 1 else relevance
        return self._make_normalized(
            source="opennews",
            title=title,
            url=url,
            published_at=published,
            importance=importance or 0.0,
            signal=_normalize_signal(raw.get("signal")),
            coins=self._coins_from_raw(raw),
            raw=raw,
            grade=str(raw.get("grade") or ""),
        )

    def _normalize_cryptopanic(self, raw: dict[str, Any]) -> dict[str, Any]:
        delta = self._votes_delta_from_raw(raw)
        if delta > 5:
            signal = BULLISH
        elif delta < -5:
            signal = BEARISH
        else:
            signal = NEUTRAL
        published = (
            raw.get("published_at")
            or raw.get("published")
            or raw.get("created_at")
            or ""
        )
        return self._make_normalized(
            source="cryptopanic",
            title=str(raw.get("title") or ""),
            url=str(raw.get("url") or ""),
            published_at=published,
            importance=_to_float(raw.get("panic_score")) or 0.0,
            signal=signal,
            coins=self._coins_from_raw(raw),
            raw=raw,
            grade=str(raw.get("grade") or ""),
        )

    def _normalize_rss(
        self,
        raw: dict[str, Any],
        source: str,
    ) -> dict[str, Any]:
        title = str(raw.get("title") or "")
        summary = str(raw.get("summary") or "")
        tier1 = bool(raw.get("_tier1"))
        if self._matching_symbols(title):
            importance = 60.0 if tier1 else 40.0
        else:
            importance = 20.0
        return self._make_normalized(
            source=source,
            title=title,
            url=str(raw.get("link") or raw.get("url") or ""),
            published_at=raw.get("published") or raw.get("published_at") or "",
            importance=importance,
            signal=_rss_signal(title, summary),
            coins=[],
            raw=raw,
            grade="",
        )

    def _coins_from_raw(self, raw: dict[str, Any]) -> list[str]:
        """Собрать тикеры из coins[] / currencies[].code / symbols[]."""
        coins: list[str] = []
        for item in raw.get("coins") or []:
            if isinstance(item, str) and item.strip():
                coins.append(item.strip().upper())
            elif isinstance(item, dict) and item.get("code"):
                coins.append(str(item["code"]).strip().upper())
        for item in raw.get("symbols") or []:
            if isinstance(item, str) and item.strip():
                coins.append(item.strip().upper())
        for item in raw.get("currencies") or []:
            if isinstance(item, str) and item.strip():
                coins.append(item.strip().upper())
            elif isinstance(item, dict) and item.get("code"):
                coins.append(str(item["code"]).strip().upper())
        return list(dict.fromkeys(coins))

    @staticmethod
    def _votes_delta_from_raw(raw: dict[str, Any]) -> float:
        votes = raw.get("votes")
        if not isinstance(votes, dict):
            return 0.0
        positive = _to_float(votes.get("positive")) or 0.0
        negative = _to_float(votes.get("negative")) or 0.0
        return positive - negative

    @staticmethod
    def _votes_delta(item: dict[str, Any]) -> float:
        raw = item.get("raw")
        if not isinstance(raw, dict):
            return 0.0
        return NewsScanner._votes_delta_from_raw(raw)

    # ============================== Символы ==============================

    def _symbol_regex(self, symbol: str) -> re.Pattern[str]:
        cached = self._regex_cache.get(symbol)
        if cached is not None:
            return cached
        base = _base_symbol(symbol)
        tokens = {symbol.upper(), base}
        tokens.update(alias.upper() for alias in COIN_ALIASES.get(symbol.upper(), ()))
        tokens.update(alias.upper() for alias in COIN_ALIASES.get(base, ()))
        ordered = sorted(tokens, key=len, reverse=True)
        body = "|".join(re.escape(token) for token in ordered)
        pattern = re.compile(
            r"(?<![A-Za-z0-9])(?:" + body + r")(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        self._regex_cache[symbol] = pattern
        return pattern

    def _text_matches(self, symbol: str, text: str) -> bool:
        return self._symbol_regex(symbol.upper()).search(text) is not None

    def _matching_symbols(self, text: str) -> list[str]:
        if not text:
            return []
        return [
            symbol.upper()
            for symbol in self.cfg.symbol_list
            if self._text_matches(symbol, text)
        ]

    # ============================== Фильтры ==============================

    def filter_by_symbol(self, news: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Оставить только новости про SYMBOL_LIST и размножить по символам."""
        result: list[dict[str, Any]] = []
        for item in news:
            raw = item.get("raw")
            raw_info = raw if isinstance(raw, dict) else {}
            summary = str(
                raw_info.get("summary")
                or raw_info.get("content")
                or raw_info.get("description")
                or raw_info.get("text")
                or "",
            )
            text = f"{item.get('title', '')} {summary}"
            coins = {str(code).upper() for code in item.get("coins") or []}
            matched: list[str] = []
            for symbol in self.cfg.symbol_list:
                upper = symbol.upper()
                base = _base_symbol(upper)
                if upper in coins or base in coins or self._text_matches(upper, text):
                    matched.append(upper)
            if not matched:
                self.jsonl.log(
                    "NEWS_SKIPPED",
                    source=item.get("source", ""),
                    title=item.get("title", ""),
                    reason="no_symbol",
                )
                continue
            for symbol in matched:
                copy = dict(item)
                copy["symbol"] = symbol
                result.append(copy)
        return result

    def filter_by_importance(
        self,
        news: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Порог важности с учётом специфики каждого источника."""
        result: list[dict[str, Any]] = []
        for item in news:
            source = str(item.get("source") or "")
            importance = float(item.get("importance") or 0.0)
            if source == "opennews":
                ok = (
                    importance >= self.cfg.importance_threshold
                    or item.get("signal") != NEUTRAL
                )
            elif source == "cryptopanic":
                ok = (
                    importance >= self.cfg.panic_threshold
                    or abs(self._votes_delta(item)) > 5
                )
            else:
                ok = importance >= self.cfg.importance_threshold
            if not ok:
                self.jsonl.log(
                    "NEWS_SKIPPED",
                    source=source,
                    title=item.get("title", ""),
                    reason="low_importance",
                )
                continue
            result.append(item)
        return result

    def deduplicate(self, news: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Дедупликация по URL и title в окне DEDUP_WINDOW_SEC.

        Ключи привязаны к символу: одна новость про SOL и AVAX даст два
        сигнала, а дубль той же новости для того же символа из другого
        источника (OpenNews > CryptoPanic > RSS) будет отброшен.
        """
        now = self._clock()
        window = self.cfg.dedup_window_sec
        self._seen = {
            key: ts for key, ts in self._seen.items() if now - ts < window
        }
        ordered = sorted(
            enumerate(news),
            key=lambda pair: (source_priority(str(pair[1].get("source") or "")),
                              pair[0]),
        )
        result: list[dict[str, Any]] = []
        for _, item in ordered:
            symbol = str(item.get("symbol") or "")
            keys: list[str] = []
            url_key = normalize_url(str(item.get("url") or ""))
            title_key = normalize_title(str(item.get("title") or ""))
            if url_key:
                keys.append(f"{symbol}:url:{url_key}")
            if title_key:
                keys.append(f"{symbol}:title:{title_key}")
            if not keys:
                source = str(item.get("source") or "")
                keys.append(f"{symbol}:empty:{source}")
            if any(key in self._seen for key in keys):
                self.jsonl.log(
                    "NEWS_SKIPPED",
                    source=item.get("source", ""),
                    title=item.get("title", ""),
                    reason="duplicate",
                )
                continue
            for key in keys:
                self._seen[key] = now
            result.append(item)
        self._save_state()
        return result

    # ============================== Отправка ==============================

    def _build_alert(self, item: dict[str, Any]) -> dict[str, Any]:
        importance = round(float(item.get("importance") or 0.0), 2)
        coins = [str(code) for code in item.get("coins") or []]
        if not coins:
            coins = [str(item.get("symbol") or "")]
        return {
            "ts": str(item.get("ts") or _iso_utc(self._clock())),
            "symbol": str(item.get("symbol") or ""),
            "type": SIGNAL_TYPE,
            "source": str(item.get("source") or ""),
            "title": str(item.get("title") or ""),
            "url": str(item.get("url") or ""),
            "importance": importance,
            "grade": str(item.get("grade") or _grade_for(importance)),
            "signal": str(item.get("signal") or NEUTRAL),
            "coins": coins,
            "published_at": str(item.get("published_at") or ""),
            "confidence": round(min(1.0, max(0.0, importance / 100.0)), 2),
        }

    def send_signal(self, signal: dict[str, Any]) -> bool:
        """Отправить сигнал в робота (или только залогировать при DRY_RUN)."""
        log_fields = {
            "symbol": signal.get("symbol", ""),
            "source": signal.get("source", ""),
            "title": signal.get("title", ""),
            "importance": signal.get("importance", 0),
            "grade": signal.get("grade", ""),
            "signal": signal.get("signal", NEUTRAL),
            "url": signal.get("url", ""),
            "dry_run": self.cfg.dry_run,
        }
        if self.cfg.dry_run:
            self.jsonl.log("NEWS_SIGNAL", **log_fields)
            return False
        posted = False
        last_exc: Exception | None = None
        try:
            self._post(self.cfg.signal_url, signal)
            posted = True
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
        self.jsonl.log("NEWS_SIGNAL", **log_fields, posted=posted)
        if not posted:
            self.jsonl.log(
                "ERROR",
                source="signal",
                message=str(last_exc),
            )
        return posted

    # ============================== Цикл ==============================

    def _fetch_all(self) -> dict[str, list[dict[str, Any]]]:
        """Параллельно опросить включённые источники."""
        fetchers: list[tuple[str, Callable[[], list[dict[str, Any]]]]] = []
        if self.cfg.opennews_enabled:
            fetchers.append(("opennews", self.fetch_opennews))
        if self.cfg.cryptopanic_enabled:
            fetchers.append(("cryptopanic", self.fetch_cryptopanic))
        if self.cfg.rss_enabled:
            fetchers.append(("rss", self.fetch_rss))
        result: dict[str, list[dict[str, Any]]] = {}
        if not fetchers:
            return result
        with ThreadPoolExecutor(max_workers=min(3, len(fetchers))) as pool:
            futures = {
                pool.submit(fetcher): name for name, fetcher in fetchers
            }
            for future in as_completed(futures):
                name = futures[future]
                try:
                    result[name] = future.result()
                except Exception as exc:  # noqa: BLE001
                    self.jsonl.log("ERROR", source=name, message=str(exc))
                    result[name] = []
        return result

    def run_once(self) -> list[dict[str, Any]]:
        """Один цикл: fetch → normalize → фильтры → dedup → отправка."""
        fetched = self._fetch_all()
        normalized: list[dict[str, Any]] = []
        for name in ("opennews", "cryptopanic", "rss"):
            for raw in fetched.get(name, []):
                try:
                    normalized.append(self.normalize(raw, name))
                except Exception as exc:  # noqa: BLE001
                    self.jsonl.log(
                        "ERROR",
                        source=name,
                        message=f"normalize: {exc}",
                    )
        by_symbol = self.filter_by_symbol(normalized)
        important = self.filter_by_importance(by_symbol)
        fresh = self.deduplicate(important)
        alerts: list[dict[str, Any]] = []
        for item in fresh:
            alert = self._build_alert(item)
            alerts.append(alert)
            self.send_signal(alert)
        return alerts

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        """Бесконечный цикл с интервалом NEWS_POLL_SEC."""
        logger.info(
            "NewsScanner запущен: %s, %d RSS-лент, dry_run=%s, интервал=%.0fс",
            ", ".join(self.cfg.symbol_list),
            len(self.cfg.rss_feeds),
            self.cfg.dry_run,
            self.cfg.news_poll_sec,
        )
        while stop_event is None or not stop_event.is_set():
            try:
                await asyncio.to_thread(self.run_once)
            except Exception as exc:
                self.jsonl.log("ERROR", source="loop", message=str(exc))
                logger.exception("цикл NewsScanner упал")
            try:
                if stop_event is None:
                    await asyncio.sleep(self.cfg.news_poll_sec)
                else:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self.cfg.news_poll_sec,
                    )
            except TimeoutError:
                continue
