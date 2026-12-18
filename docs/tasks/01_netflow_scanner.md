# Задача 1 — NetflowScanner

- Статус: отложено
- Дата записи: 2026-12-18
- Источник: промт пользователя (текст ниже приведён дословно)

---

Напиши скринер для крипто-трейдинга (Python 3.10+, Bybit v5). Задача — отслеживать потоки монет на биржи/с бирж (exchange netflow) и генерировать сигналы.

ИСТОЧНИК ДАННЫХ:
- CryptoQuant API (или Glassnode API) — если есть ключ
- Если ключа нет — парсинг публичных данных или fallback на on-chain RPC (Etherscan для ERC-20)
- Для начала: mock-данные для тестирования логики

СИМВОЛЫ:
- Задаются через конфиг: SYMBOL_LIST = ["...", "..."]
- Не хардкодить конкретные тикеры в коде

ЛОГИКА СИГНАЛА:
1. Netflow = (приток на биржи) - (отток с бирж) за период (1h, 4h, 24h)
2. Резкий отток (netflow < -threshold) → бычий сигнал (предложение уходит с рынка)
3. Резкий приток (netflow > +threshold) → медвежий сигнал (готовятся продавать)
4. Порог = Z-score от среднего за 30 дней (например, |z| > 2)

ФОРМАТ СИГНАЛА:
{
  "ts": "2026-12-18T12:00:00Z",
  "symbol": "<из SYMBOL_LIST>",
  "type": "NETFLOW_EXTREME",
  "netflow_usd": -15000000,
  "z_score": -2.3,
  "window": "4h",
  "direction": "bullish",
  "confidence": 0.7
}

ПАРАМЕТРЫ:
SYMBOL_LIST = []              # заполняется пользователем
NETFLOW_WINDOWS = ["1h", "4h", "24h"]
Z_SCORE_THRESHOLD = 2.0
MIN_NETFLOW_USD = 5000000
UPDATE_INTERVAL_SEC = 300

АРХИТЕКТУРА:
- class NetflowScanner:
    - fetch_netflow(symbol, window) -> float
    - calc_zscore(symbol, window) -> float
    - generate_signal(symbol) -> Signal | None
    - run()

ВЫВОД:
1. Код NetflowScanner
2. Конфиг
3. Пример main.py
4. README: как подключить API, как тестировать на mock-данных
