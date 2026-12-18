# Задача 2 — SentimentScanner

- Статус: отложено
- Дата записи: 2026-12-18
- Источник: промт пользователя (текст ниже приведён дословно)

---

Напиши скринер для крипто-трейдинга (Python 3.10+). Задача — находить расхождение между социальным настроением (sentiment) и движением цены.

ИСТОЧНИК ДАННЫХ:
- Fear & Greed Index (alternative.me API — бесплатно)
- Twitter/Reddit sentiment (если есть доступ) — или mock
- Цена: Bybit v5 klines

СИМВОЛЫ:
- Задаются через конфиг: SYMBOL_LIST = ["...", "..."]
- Не хардкодить конкретные тикеры в коде

ЛОГИКА СИГНАЛА:
1. Sentiment = Fear & Greed Index (0-100) или собственный индекс из соцсетей
2. Momentum = изменение цены за 24h / 7d в %
3. Расхождение:
   - Sentiment экстремально высокий (>75) + цена НЕ растёт (momentum < 0) → медвежий сигнал (толпа бычья, деньги не идут)
   - Sentiment экстремально низкий (<25) + цена НЕ падает (momentum > 0) → бычий сигнал (толпа в страхе, но поддержка есть)
4. Confidence = сила расхождения (чем больше разрыв, тем выше)

ФОРМАТ СИГНАЛА:
{
  "ts": "2026-12-18T12:00:00Z",
  "symbol": "<из SYMBOL_LIST>",
  "type": "SENTIMENT_DIVERGENCE",
  "sentiment": 78,
  "momentum_24h_pct": -1.2,
  "divergence": "bearish",
  "confidence": 0.65
}

ПАРАМЕТРЫ:
SYMBOL_LIST = []              # заполняется пользователем
SENTIMENT_EXTREME_HIGH = 75
SENTIMENT_EXTREME_LOW = 25
MOMENTUM_WINDOW = "24h"
DIVERGENCE_MIN_PCT = 0.5
UPDATE_INTERVAL_SEC = 600

АРХИТЕКТУРА:
- class SentimentScanner:
    - fetch_sentiment(symbol) -> float
    - fetch_momentum(symbol, window) -> float
    - detect_divergence(sentiment, momentum) -> Signal | None
    - run()

ВЫВОД:
1. Код SentimentScanner
2. Конфиг
3. Пример main.py
4. README: как подключить Fear & Greed, как добавить Twitter/Reddit
