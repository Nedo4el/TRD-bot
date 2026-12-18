# scanner_news — NewsScanner

Новостной сканер по трём бесплатным источникам (без платных ключей):

1. **OpenNews Free API** (`https://ai.6551.io`, `/open/free_hot`) — основной
   источник с AI-оценкой `score`/`grade` и направлением `signal`.
2. **CryptoPanic Public API** (`auth_token=free`, `/posts/`) — голоса
   (`positive − negative`) и `panic_score`.
3. **RSS** через `feedparser` — встроенный список из 15 лент
   (CoinDesk, Cointelegraph, Decrypt, The Block и др.) или свой `RSS_FEEDS`.

Пайплайн: `fetch → normalize → filter_by_symbol → filter_by_importance →
deduplicate → send_signal`. Сигнал `NEWS_ALERT`:

```json
{"ts":"2026-12-18T12:00:00Z","symbol":"SOL","type":"NEWS_ALERT",
 "source":"opennews","title":"...","url":"https://...","importance":85,
 "grade":"A","signal":"bullish","coins":["SOL"],
 "published_at":"2025-01-01T00:00:00Z","confidence":0.85}
```

## Запуск

```bash
cp scanner_news/.env.example scanner_news/.env
# впишите SYMBOL_LIST=SOL,AVAX,LINK
uv run python scanner_news/main.py --once   # один проход и выход (JSON в stdout)
uv run python scanner_news/main.py          # цикл раз в NEWS_POLL_SEC
```

При `DRY_RUN=true` (по умолчанию) сигналы только пишутся в JSONL и лог, POST
не выполняется. Для реальной отправки:

```env
DRY_RUN=false
SIGNAL_URL=http://127.0.0.1:8000/api/signal
```

`send_signal` делает `POST` JSON-сигнала на `SIGNAL_URL` (3 попытки с паузой
0.5/1 с). Логи: `logs/news_scanner.jsonl` (события `NEWS_FETCHED`,
`NEWS_SIGNAL`, `NEWS_SKIPPED`, `ERROR`).

## Правила фильтрации и дедупликации

- **Символы**: новость проходит, если в заголовке/тексте встречается тикер
  или название монеты (`SOL`/`Solana`, `AVAX`/`Avalanche`, ...), либо монета
  указана в `coins`/`currencies` источника. Одна новость про несколько
  символов даёт сигнал по каждому. Новости без символа отбрасываются
  (`NEWS_SKIPPED`, `reason=no_symbol`).
- **Важность**:
  - OpenNews: `importance >= IMPORTANCE_THRESHOLD` (70) **или** ненулевой
    `signal` (`bullish`/`bearish`);
  - CryptoPanic: `panic_score >= PANIC_THRESHOLD` (50) **или**
    `|votes.positive − votes.negative| > 5`;
  - RSS: эвристика `60` — Tier-1 лента + монета в заголовке, `40` — монета в
    заголовке без Tier-1, `20` — без монеты. При пороге 70 RSS почти всегда
    отсеивается: чтобы получать RSS-сигналы, снизьте `IMPORTANCE_THRESHOLD`
    до `60`. Направление RSS определяется по ключевым словам
    (`rally/surge/...` → bullish, `plunge/hack/...` → bearish).
- **Дедупликация**: по нормализованному URL (`utm_*`, `fbclid`, `www.`,
  хвостовой `/`, якорь убираются) и нормализованному заголовку в окне
  `DEDUP_WINDOW_SEC` (3600 с = 1 час; можно увеличить, например до 7200 с).
  При дубле остаётся источник с более высоким приоритетом:
  `OpenNews > CryptoPanic > RSS`. Ключи привязаны к символу, поэтому одна
  новость про SOL и AVAX даст два сигнала. Состояние хранится в
  `STATE_FILE` и переживает перезапуск.
- **Ретраи**: HTTP 503 OpenNews → пауза `OPENNEWS_RETRY_SEC` (30 с) без
  повторных запросов; HTTP 429 CryptoPanic → пауза `CRYPTOPANIC_BACKOFF_SEC`
  (60 с). Прочие ошибки GET повторяются 3 раза с паузой 0.5/1 с. Падение
  одного источника не ломает остальные.

## Настройки (scanner_news/.env)

Основные: `SYMBOL_LIST`, `OPENNEWS_ENABLED`, `CRYPTOPANIC_ENABLED`,
`RSS_ENABLED`, `RSS_FEEDS`, `IMPORTANCE_THRESHOLD=70`, `PANIC_THRESHOLD=50`,
`DEDUP_WINDOW_SEC=3600`, `NEWS_POLL_SEC=60`, `DRY_RUN=true`, `SIGNAL_URL`,
`LOG_FILE`, `STATE_FILE`.

## Тесты

```bash
uv run pytest -q tests/test_scanner_news.py
```

Тесты не ходят в сеть: подменяются HTTP-функции, `feedparser`, часы и сон.
Покрыты нормализация URL/заголовка, OpenNews/CryptoPanic/RSS, приоритет и
окно дедупликации с сохранением состояния, 503→30 с, 429→60 с, `DRY_RUN`
без POST, реальный POST на `/api/signal`, ошибка POST, сборка всех источников
и валидация конфига.
