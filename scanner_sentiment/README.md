# scanner_sentiment — SentimentScanner

Сканер расхождения между настроением толпы (Fear & Greed Index) и движением
цены монеты. Сигнал `SENTIMENT_DIVERGENCE` пишется в JSONL и лог:

```json
{"ts":"2026-12-18T12:00:00Z","symbol":"SOL","type":"SENTIMENT_DIVERGENCE",
 "sentiment":78,"momentum_24h_pct":-1.2,"divergence":"bearish",
 "confidence":0.65}
```

Правила:

- `Fear & Greed > 75` и цена за окно **падает** (`momentum < 0` на величину
  `>= DIVERGENCE_MIN_PCT`) → `bearish`: толпа в эйфории, деньги не идут;
- `Fear & Greed < 25` и цена **растёт** (`momentum > 0`) → `bullish`: толпа в
  страхе, но поддержка есть;
- иначе сигнала нет. Confidence растёт от 0.5 до 1.0 с силой расхождения.

## Запуск

```bash
cp scanner_sentiment/.env.example scanner_sentiment/.env
# впишите SYMBOL_LIST=SOL,AVAX,LINK
uv run python scanner_sentiment/main.py --once   # один проход и выход
uv run python scanner_sentiment/main.py          # цикл раз в UPDATE_INTERVAL_SEC
```

Логи: `logs/sentiment_scanner.jsonl` (`SENTIMENT_SIGNAL`, `ERROR`).

## Источники данных

- **Fear & Greed** — бесплатный `https://api.alternative.me/fng/`, без ключа.
  Это общерыночный индекс: для всех символов из `SYMBOL_LIST` значение одно и
  то же. Чтобы добавить собственный индекс по соцсетям (Twitter/Reddit),
  реализуйте провайдер с методом `fetch_sentiment(symbol) -> float` (0..100) и
  передайте его в `SentimentScanner(..., sentiment_provider=...)`.
- **Momentum** — публичные klines Bybit v5
  (`/v5/market/kline`), цена считается от закрытия самой старой свечи окна к
  последней. Поддерживаются окна `1h`, `4h`, `24h`, `7d`; `SYMBOL` без
  суффикса преобразуется в `SYMBOLUSDT`.
- **`MOCK_DATA=true`** — синтетические провайдеры без сети: удобно проверить
  логику и формат сигналов.

## Настройки (scanner_sentiment/.env)

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `SYMBOL_LIST` | — (обязательно) | тикеры монет через запятую |
| `SENTIMENT_EXTREME_HIGH` | `75` | верхний экстремум (строго `>`) |
| `SENTIMENT_EXTREME_LOW` | `25` | нижний экстремум (строго `<`) |
| `MOMENTUM_WINDOW` | `24h` | `1h/4h/24h/7d` |
| `DIVERGENCE_MIN_PCT` | `0.5` | минимальное движение цены, % |
| `UPDATE_INTERVAL_SEC` | `600` | период цикла |
| `MOCK_DATA` | `false` | синтетика без сети |
| `FNG_API_URL`, `BYBIT_BASE_URL`, `CATEGORY` | — | адреса/категория |

## Тесты

```bash
uv run pytest -q tests/test_scanner_sentiment.py
```

Покрыты: бычье/медвежье расхождение, строгие границы 75/25 и
`DIVERGENCE_MIN_PCT`, рост confidence, парсинг и кэш Fear & Greed, расчёт
моментума и маппинг интервалов Bybit, обработка ошибок провайдера, валидация
конфига.
