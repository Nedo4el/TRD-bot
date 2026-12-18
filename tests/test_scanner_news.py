"""Тесты NewsScanner: источники, нормализация, фильтры, дедупликация, POST."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from scanner_news.config import DEFAULT_RSS_FEEDS, NewsConfig
from scanner_news.scanner import (
    NewsScanner,
    normalize_title,
    normalize_url,
)

CLOCK = 1_700_000_000.0


class _Clock:
    def __init__(self, value: float = CLOCK) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def adv(self, seconds: float) -> float:
        self.value += seconds
        return self.value


class _Response:
    def __init__(self, status_code: int = 200, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = {} if payload is None else payload

    def json(self) -> Any:
        return self._payload


class _Feedparser:
    def __init__(self, mapping: dict[str, dict[str, Any]]) -> None:
        self.mapping = mapping
        self.calls: list[str] = []

    def parse(self, url: str) -> dict[str, Any]:
        self.calls.append(url)
        return self.mapping.get(url, {"entries": [], "bozo": 0, "feed": {}})


def _cfg(tmp_path: Path, **overrides: Any) -> NewsConfig:
    data: dict[str, Any] = {
        "symbol_list": ["SOL"],
        "opennews_enabled": True,
        "cryptopanic_enabled": True,
        "rss_enabled": True,
        "rss_feeds": ["https://www.coindesk.com/arc/outboundfeeds/rss/"],
        "importance_threshold": 70.0,
        "panic_threshold": 50.0,
        "dedup_window_sec": 3600.0,
        "news_poll_sec": 60.0,
        "dry_run": True,
        "signal_url": "http://127.0.0.1:8000/api/signal",
        "opennews_retry_sec": 30.0,
        "cryptopanic_backoff_sec": 60.0,
        "log_file": str(tmp_path / "news.jsonl"),
        "state_file": str(tmp_path / "news_state.json"),
    }
    data.update(overrides)
    return NewsConfig(**data)


def _scanner(
    tmp_path: Path,
    *,
    http_get: Any = None,
    http_post: Any = None,
    feedparser_module: Any = None,
    clock: _Clock | None = None,
    sleep: Any = None,
    **cfg_overrides: Any,
) -> NewsScanner:
    return NewsScanner(
        _cfg(tmp_path, **cfg_overrides),
        clock=clock or _Clock(),
        http_get=http_get,
        http_post=http_post,
        feedparser_module=feedparser_module,
        sleep=sleep or (lambda _: None),
    )


def _lines(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _opennews_item(
    *,
    title: str = "Solana ETF approved",
    url: str = "https://example.com/sol-etf?utm_source=x",
    score: float = 85.0,
    signal: str = "bullish",
    coins: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "title": title,
        "url": url,
        "score": score,
        "signal": signal,
        "coins": coins if coins is not None else ["SOL"],
        "published_at": "2025-01-01T00:00:00Z",
    }


def _cryptopanic_payload(
    *,
    title: str = "Solana ETF approved",
    url: str = "https://coindesk.com/sol-etf",
    panic_score: float = 80.0,
    positive: int = 20,
    negative: int = 2,
) -> dict[str, Any]:
    return {
        "results": [
            {
                "title": title,
                "url": url,
                "published_at": "2025-01-01T00:00:00Z",
                "panic_score": panic_score,
                "votes": {"positive": positive, "negative": negative},
                "currencies": [{"code": "SOL"}],
            },
        ],
    }


def _rss_entry(
    *,
    title: str = "Solana rallies 10% as adoption grows",
    link: str = "https://www.coindesk.com/markets/sol",
    summary: str = "Solana network upgrade drives gains.",
) -> dict[str, Any]:
    return {
        "title": title,
        "link": link,
        "summary": summary,
        "published": "Wed, 02 Oct 2002 13:00:00 GMT",
    }


# ============================== Нормализация ==============================


def test_normalize_url_and_title() -> None:
    assert (
        normalize_url(
            "https://www.CoinDesk.com/news/sol/?utm_source=x&b=2&a=1#frag",
        )
        == "https://coindesk.com/news/sol?a=1&b=2"
    )
    assert normalize_url("https://example.com/") == "https://example.com/"
    assert normalize_url("https://example.com/a/?fbclid=1&ref=t") == (
        "https://example.com/a"
    )
    assert normalize_url("  ") == ""
    assert normalize_title("  Solana: Surges 10%!  ") == "solana surges 10"
    assert normalize_title("A  B\nC") == "a b c"


def test_fetch_and_normalize_opennews(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    payload = {
        "news": [_opennews_item()],
        "tweets": [
            {
                "content": "Solana pumping hard",
                "url": "https://x.com/i/status/1",
                "score": 72,
                "signal": "bullish",
                "coins": ["SOL"],
            },
        ],
    }

    def fake_get(url: str, **kwargs: Any) -> _Response:
        calls.append({"url": url, **kwargs})
        return _Response(200, payload)

    scanner = _scanner(tmp_path, http_get=fake_get)
    items = scanner.fetch_opennews()
    assert len(items) == 2
    assert {item["_source"] for item in items} == {"opennews"}
    assert {item["_kind"] for item in items} == {"news", "tweet"}
    assert calls[0]["url"].endswith("/open/free_hot")
    assert calls[0]["params"]["category"] == "crypto"

    news = scanner.normalize(items[0], "opennews")
    assert news["source"] == "opennews"
    assert news["title"] == "Solana ETF approved"
    assert news["importance"] == 85.0
    assert news["signal"] == "bullish"
    assert news["grade"] == "A"
    assert news["coins"] == ["SOL"]
    assert news["url"] == "https://example.com/sol-etf?utm_source=x"
    assert "raw" in news and "_source" not in news["raw"]

    tweet = scanner.normalize(items[1], "opennews")
    assert tweet["title"] == "Solana pumping hard"
    assert tweet["importance"] == 72.0

    fetched = [
        r for r in _lines(tmp_path / "news.jsonl") if r["event"] == "NEWS_FETCHED"
    ]
    assert fetched and fetched[-1]["source"] == "opennews"
    assert fetched[-1]["count"] == 2


def test_normalize_cryptopanic_signal_and_importance(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path)
    raw = _cryptopanic_payload(positive=1, negative=10, panic_score=65.0)["results"][0]
    bearish = scanner.normalize(raw, "cryptopanic")
    assert bearish["source"] == "cryptopanic"
    assert bearish["signal"] == "bearish"
    assert bearish["importance"] == 65.0
    assert bearish["coins"] == ["SOL"]

    raw["votes"] = {"positive": 12, "negative": 1}
    assert scanner.normalize(raw, "cryptopanic")["signal"] == "bullish"
    raw["votes"] = {"positive": 5, "negative": 3}
    assert scanner.normalize(raw, "cryptopanic")["signal"] == "neutral"


def test_fetch_and_normalize_rss_tiers(tmp_path: Path) -> None:
    coindesk = "https://www.coindesk.com/arc/outboundfeeds/rss/"
    example = "https://example.com/feed"
    parser = _Feedparser(
        {
            coindesk: {
                "feed": {"title": "CoinDesk"},
                "entries": [_rss_entry()],
                "bozo": 0,
            },
            example: {
                "feed": {"title": "Example"},
                "entries": [
                    _rss_entry(
                        title="Solana falls after exploit",
                        link="https://example.com/sol-hack",
                        summary="A hack drains funds.",
                    ),
                ],
                "bozo": 0,
            },
        },
    )
    scanner = _scanner(
        tmp_path,
        feedparser_module=parser,
        rss_feeds=[coindesk, example],
    )
    items = scanner.fetch_rss()
    assert len(items) == 2
    by_source = {item["_source"]: item for item in items}
    assert "rss:coindesk" in by_source
    assert by_source["rss:coindesk"]["_tier1"] is True
    assert by_source["rss:example"]["_tier1"] is False

    tier1 = scanner.normalize(by_source["rss:coindesk"], "rss:coindesk")
    assert tier1["source"] == "rss:coindesk"
    assert tier1["importance"] == 60.0
    assert tier1["signal"] == "bullish"
    assert tier1["published_at"] == "2002-10-02T13:00:00Z"

    non_tier1 = scanner.normalize(by_source["rss:example"], "rss:example")
    assert non_tier1["importance"] == 40.0
    assert non_tier1["signal"] == "bearish"


def test_normalize_rss_without_symbol_has_low_importance(tmp_path: Path) -> None:
    coindesk = "https://www.coindesk.com/arc/outboundfeeds/rss/"
    parser = _Feedparser(
        {
            coindesk: {
                "feed": {"title": "CoinDesk"},
                "entries": [_rss_entry(title="Bitcoin ETF flows rise")],
                "bozo": 0,
            },
        },
    )
    scanner = _scanner(tmp_path, feedparser_module=parser)
    items = scanner.fetch_rss()
    item = scanner.normalize(items[0], "rss:coindesk")
    assert item["importance"] == 20.0


# ============================== Фильтры ==============================


def test_filter_by_symbol_matches_ticker_and_coin_name(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path, symbol_list=["SOL", "AVAX"])
    items = [
        {
            "symbol": "",
            "source": "opennews",
            "title": "Solana network upgrade",
            "raw": {"summary": "Solana validators update."},
            "coins": [],
        },
        {
            "symbol": "",
            "source": "cryptopanic",
            "title": "Weekly roundup",
            "raw": {},
            "coins": ["SOL"],
        },
        {
            "symbol": "",
            "source": "opennews",
            "title": "Solana and Avalanche partner",
            "raw": {},
            "coins": [],
        },
        {
            "symbol": "",
            "source": "opennews",
            "title": "Bitcoin ETF inflows",
            "raw": {},
            "coins": [],
        },
    ]
    result = scanner.filter_by_symbol(items)
    assert [(r["symbol"], r["title"]) for r in result] == [
        ("SOL", "Solana network upgrade"),
        ("SOL", "Weekly roundup"),
        ("SOL", "Solana and Avalanche partner"),
        ("AVAX", "Solana and Avalanche partner"),
    ]
    skipped = [
        r for r in _lines(tmp_path / "news.jsonl") if r["event"] == "NEWS_SKIPPED"
    ]
    assert skipped[-1]["reason"] == "no_symbol"
    assert skipped[-1]["title"] == "Bitcoin ETF inflows"


def test_filter_by_importance_source_rules(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path)
    items = [
        {
            "source": "opennews",
            "title": "low",
            "importance": 69.0,
            "signal": "neutral",
            "raw": {},
        },
        {
            "source": "opennews",
            "title": "threshold",
            "importance": 70.0,
            "signal": "neutral",
            "raw": {},
        },
        {
            "source": "opennews",
            "title": "directional",
            "importance": 10.0,
            "signal": "bullish",
            "raw": {},
        },
        {
            "source": "cryptopanic",
            "title": "panic",
            "importance": 50.0,
            "signal": "neutral",
            "raw": {"votes": {"positive": 1, "negative": 1}},
        },
        {
            "source": "cryptopanic",
            "title": "votes up",
            "importance": 10.0,
            "signal": "bullish",
            "raw": {"votes": {"positive": 10, "negative": 1}},
        },
        {
            "source": "cryptopanic",
            "title": "votes down",
            "importance": 10.0,
            "signal": "bearish",
            "raw": {"votes": {"positive": 1, "negative": 10}},
        },
        {
            "source": "cryptopanic",
            "title": "quiet",
            "importance": 10.0,
            "signal": "neutral",
            "raw": {"votes": {"positive": 1, "negative": 1}},
        },
        {
            "source": "rss:coindesk",
            "title": "rss 60",
            "importance": 60.0,
            "signal": "neutral",
            "raw": {},
        },
    ]
    result = scanner.filter_by_importance(items)
    assert [r["title"] for r in result] == [
        "threshold",
        "directional",
        "panic",
        "votes up",
        "votes down",
    ]
    skipped = [
        r for r in _lines(tmp_path / "news.jsonl") if r["event"] == "NEWS_SKIPPED"
    ]
    assert len(skipped) == 3
    assert all(r["reason"] == "low_importance" for r in skipped)

    # RSS с важностью 60 проходит только при сниженном пороге
    rss_scanner = _scanner(tmp_path, importance_threshold=60.0)
    rss_item = {
        "source": "rss:coindesk",
        "title": "rss 60",
        "importance": 60.0,
        "signal": "neutral",
        "raw": {},
    }
    assert rss_scanner.filter_by_importance([rss_item]) == [rss_item]


# ============================== Дедупликация ==============================


def test_deduplicate_keeps_highest_priority_source(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path, dedup_window_sec=3600.0)
    base = {
        "symbol": "SOL",
        "importance": 80.0,
        "signal": "bullish",
        "raw": {},
        "coins": ["SOL"],
    }
    items = [
        {
            **base,
            "source": "rss:coindesk",
            "title": "Solana ETF approved",
            "url": "https://coindesk.com/a?utm_source=x",
        },
        {
            **base,
            "source": "cryptopanic",
            "title": "Solana ETF approved",
            "url": "https://www.coindesk.com/a/",
        },
        {
            **base,
            "source": "opennews",
            "title": "Solana ETF approved (update)",
            "url": "https://coindesk.com/a",
        },
    ]
    result = scanner.deduplicate(items)
    assert len(result) == 1
    assert result[0]["source"] == "opennews"
    skipped = [
        r for r in _lines(tmp_path / "news.jsonl") if r["event"] == "NEWS_SKIPPED"
    ]
    assert len(skipped) == 2
    assert all(r["reason"] == "duplicate" for r in skipped)


def test_deduplicate_by_title_with_different_url(tmp_path: Path) -> None:
    scanner = _scanner(tmp_path)
    base = {
        "symbol": "SOL",
        "source": "opennews",
        "importance": 80.0,
        "signal": "bullish",
        "raw": {},
        "coins": ["SOL"],
    }
    first = {**base, "title": "Solana breaks $200", "url": "https://a.com/1"}
    second = {**base, "title": "Solana breaks $200!", "url": "https://b.com/2"}
    assert scanner.deduplicate([first, second]) == [first]


def test_deduplicate_window_and_state_persistence(tmp_path: Path) -> None:
    clock = _Clock(1000.0)
    cfg_kwargs = {"dedup_window_sec": 7200.0}
    scanner = _scanner(tmp_path, clock=clock, **cfg_kwargs)
    item = {
        "symbol": "SOL",
        "source": "opennews",
        "title": "Solana news",
        "url": "https://example.com/sol",
        "importance": 80.0,
        "signal": "bullish",
        "raw": {},
        "coins": ["SOL"],
    }
    assert scanner.deduplicate([item]) == [item]
    assert (tmp_path / "news_state.json").exists()

    # Новый экземпляр читает состояние с диска и видит дубль
    restarted = _scanner(tmp_path, clock=clock, **cfg_kwargs)
    assert restarted.deduplicate([item]) == []

    # Через 2 часа окно ещё не истекло
    clock.adv(3600.0)
    assert restarted.deduplicate([item]) == []
    # После 2 часов новость снова считается свежей
    clock.adv(3601.0)
    assert restarted.deduplicate([item]) == [item]


# ============================== Ретраи и backoff ==============================


def test_opennews_503_retries_after_30_seconds(tmp_path: Path) -> None:
    clock = _Clock(1000.0)
    calls: list[str] = []
    responses = [
        _Response(503, {}),
        _Response(200, {"news": [_opennews_item(score=80.0)]}),
    ]

    def fake_get(url: str, **kwargs: Any) -> _Response:
        calls.append(url)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    sleeps: list[float] = []
    scanner = _scanner(
        tmp_path,
        http_get=fake_get,
        clock=clock,
        sleep=sleeps.append,
        opennews_retry_sec=30.0,
        cryptopanic_enabled=False,
        rss_enabled=False,
    )
    assert scanner.fetch_opennews() == []
    assert len(calls) == 1
    assert sleeps == []

    clock.adv(29.0)
    assert scanner.fetch_opennews() == []
    assert len(calls) == 1  # ждём паузу, API не дёргаем

    clock.adv(1.0)
    items = scanner.fetch_opennews()
    assert len(items) == 1
    assert len(calls) == 2
    errors = [
        r
        for r in _lines(tmp_path / "news.jsonl")
        if r["event"] == "ERROR" and r["source"] == "opennews"
    ]
    assert len(errors) == 1


def test_cryptopanic_429_backoff_60_seconds(tmp_path: Path) -> None:
    clock = _Clock(2000.0)
    calls: list[dict[str, Any]] = []
    responses = [
        _Response(429, {}),
        _Response(200, _cryptopanic_payload()),
    ]

    def fake_get(url: str, **kwargs: Any) -> _Response:
        calls.append({"url": url, **kwargs})
        return responses[min(len(calls) - 1, len(responses) - 1)]

    scanner = _scanner(
        tmp_path,
        http_get=fake_get,
        clock=clock,
        opennews_enabled=False,
        rss_enabled=False,
        cryptopanic_backoff_sec=60.0,
    )
    assert scanner.fetch_cryptopanic() == []
    assert len(calls) == 1
    params = calls[0]["params"]
    assert params["auth_token"] == "free"
    assert params["public"] == "true"
    assert params["filter"] == "rising"
    assert params["currencies"] == "SOL"

    clock.adv(59.0)
    assert scanner.fetch_cryptopanic() == []
    assert len(calls) == 1

    clock.adv(1.0)
    items = scanner.fetch_cryptopanic()
    assert len(items) == 1
    assert len(calls) == 2
    errors = [
        r
        for r in _lines(tmp_path / "news.jsonl")
        if r["event"] == "ERROR" and r["source"] == "cryptopanic"
    ]
    assert len(errors) == 1


def test_transient_http_error_retried_with_sleep(tmp_path: Path) -> None:
    calls = 0
    sleeps: list[float] = []

    class _Boom:
        status_code = 500

    def fake_get(url: str, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls < 3:
            return _Boom()
        return _Response(200, {"news": [_opennews_item()]})

    scanner = _scanner(
        tmp_path,
        http_get=fake_get,
        sleep=sleeps.append,
        opennews_retry_sec=30.0,
    )
    items = scanner.fetch_opennews()
    assert len(items) == 1
    assert calls == 3
    assert sleeps == [0.5, 1.0]


# ============================== Отправка сигналов ==============================


def test_dry_run_logs_signal_without_post(tmp_path: Path) -> None:
    posted: list[dict[str, Any]] = []

    def fake_get(url: str, **kwargs: Any) -> _Response:
        return _Response(200, {"news": [_opennews_item()]})

    def fake_post(url: str, **kwargs: Any) -> _Response:
        posted.append({"url": url, **kwargs})
        return _Response(200)

    scanner = _scanner(
        tmp_path,
        http_get=fake_get,
        http_post=fake_post,
        dry_run=True,
        cryptopanic_enabled=False,
        rss_enabled=False,
    )
    alerts = scanner.run_once()
    assert len(alerts) == 1
    assert posted == []
    records = [
        r for r in _lines(tmp_path / "news.jsonl") if r["event"] == "NEWS_SIGNAL"
    ]
    assert len(records) == 1
    assert records[0]["dry_run"] is True
    assert records[0]["symbol"] == "SOL"
    assert records[0]["title"] == "Solana ETF approved"
    assert scanner.send_signal(alerts[0]) is False


def test_live_run_posts_signal_to_api(tmp_path: Path) -> None:
    posted: list[dict[str, Any]] = []

    def fake_get(url: str, **kwargs: Any) -> _Response:
        return _Response(200, {"news": [_opennews_item()]})

    def fake_post(url: str, **kwargs: Any) -> _Response:
        posted.append({"url": url, **kwargs})
        return _Response(200, {"ok": True})

    scanner = _scanner(
        tmp_path,
        http_get=fake_get,
        http_post=fake_post,
        dry_run=False,
        cryptopanic_enabled=False,
        rss_enabled=False,
        signal_url="http://127.0.0.1:8000/api/signal",
    )
    alerts = scanner.run_once()
    assert len(alerts) == 1
    assert len(posted) == 1
    assert posted[0]["url"] == "http://127.0.0.1:8000/api/signal"
    payload = posted[0]["json"]
    for key in (
        "ts",
        "symbol",
        "type",
        "source",
        "title",
        "url",
        "importance",
        "grade",
        "signal",
        "coins",
        "published_at",
        "confidence",
    ):
        assert key in payload
    assert payload["type"] == "NEWS_ALERT"
    assert payload["symbol"] == "SOL"
    assert payload["confidence"] == 0.85

    records = [
        r for r in _lines(tmp_path / "news.jsonl") if r["event"] == "NEWS_SIGNAL"
    ]
    assert len(records) == 1
    assert records[0]["posted"] is True
    assert records[0]["dry_run"] is False


def test_post_failure_logs_error_and_returns_false(tmp_path: Path) -> None:
    posted: list[str] = []

    def fake_post(url: str, **kwargs: Any) -> _Response:
        posted.append(url)
        return _Response(500)

    scanner = _scanner(tmp_path, http_post=fake_post, dry_run=False)
    alert = {
        "ts": "2025-01-01T00:00:00Z",
        "symbol": "SOL",
        "type": "NEWS_ALERT",
        "source": "opennews",
        "title": "Solana news",
        "url": "https://example.com/a",
        "importance": 80.0,
        "grade": "A",
        "signal": "bullish",
        "coins": ["SOL"],
        "published_at": "",
        "confidence": 0.8,
    }
    assert scanner.send_signal(alert) is False
    assert len(posted) == 3  # 3 попытки POST
    records = _lines(tmp_path / "news.jsonl")
    assert any(r["event"] == "ERROR" and r["source"] == "signal" for r in records)


# ============================== End-to-end ==============================


def test_run_once_merges_sources_and_deduplicates(tmp_path: Path) -> None:
    coindesk = "https://www.coindesk.com/arc/outboundfeeds/rss/"
    parser = _Feedparser(
        {
            coindesk: {
                "feed": {"title": "CoinDesk"},
                "entries": [
                    _rss_entry(
                        title="Solana ETF approved!",
                        link="https://coindesk.com/other-url",
                    ),
                ],
                "bozo": 0,
            },
        },
    )

    def fake_get(url: str, **kwargs: Any) -> _Response:
        return _Response(200, _cryptopanic_payload())

    scanner = _scanner(
        tmp_path,
        http_get=fake_get,
        feedparser_module=parser,
        opennews_enabled=False,
        importance_threshold=60.0,
        panic_threshold=50.0,
    )
    alerts = scanner.run_once()
    assert len(alerts) == 1
    assert alerts[0]["source"] == "cryptopanic"
    assert alerts[0]["signal"] == "bullish"
    assert alerts[0]["symbol"] == "SOL"
    skipped = [
        r for r in _lines(tmp_path / "news.jsonl") if r["event"] == "NEWS_SKIPPED"
    ]
    assert any(
        r["reason"] == "duplicate" and r["source"] == "rss:coindesk" for r in skipped
    )


def test_run_once_survives_broken_source(tmp_path: Path) -> None:
    parser = _Feedparser(
        {
            "https://www.coindesk.com/arc/outboundfeeds/rss/": {
                "feed": {"title": "CoinDesk"},
                "entries": [_rss_entry(title="Solana rallies")],
                "bozo": 0,
            },
        },
    )

    def fake_get(url: str, **kwargs: Any) -> _Response:
        return _Response(500)

    scanner = _scanner(
        tmp_path,
        http_get=fake_get,
        feedparser_module=parser,
        importance_threshold=60.0,
    )
    alerts = scanner.run_once()
    assert len(alerts) == 1
    assert alerts[0]["source"] == "rss:coindesk"


# ============================== Конфиг ==============================


def test_config_defaults_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DRY_RUN",
        "RSS_FEEDS",
        "OPENNEWS_ENABLED",
        "CRYPTOPANIC_ENABLED",
        "RSS_ENABLED",
        "IMPORTANCE_THRESHOLD",
        "NEWS_POLL_SEC",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = NewsConfig(symbol_list=["SOL"])
    assert cfg.dry_run is True
    assert cfg.opennews_enabled is True
    assert cfg.cryptopanic_enabled is True
    assert cfg.rss_enabled is True
    assert cfg.rss_feeds == DEFAULT_RSS_FEEDS
    assert cfg.importance_threshold == 70.0

    with pytest.raises(ValidationError):
        NewsConfig(symbol_list=[])
    with pytest.raises(ValidationError):
        NewsConfig(symbol_list=["SOL"], importance_threshold=101.0)
    with pytest.raises(ValidationError):
        NewsConfig(symbol_list=["SOL"], panic_threshold=-1.0)
    with pytest.raises(ValidationError):
        NewsConfig(symbol_list=["SOL"], dedup_window_sec=0)
    with pytest.raises(ValidationError):
        NewsConfig(symbol_list=["SOL"], news_poll_sec=0)
    with pytest.raises(ValidationError):
        NewsConfig(symbol_list=["SOL"], opennews_retry_sec=0)
    with pytest.raises(ValidationError):
        NewsConfig(symbol_list=["SOL"], cryptopanic_backoff_sec=0)
