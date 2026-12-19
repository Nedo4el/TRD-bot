# Отложенные задачи

Задачи, которые пользователь просил сделать позже. Исходные ТЗ хранятся
целиком в `docs/tasks/`, чтобы ничего не потерялось.

Статусы: `отложено` → `в работе` → `готово`

| # | Задача | Статус | Дата записи | ТЗ |
|---|--------|--------|-------------|----|
| 1 | NetflowScanner — сканер потоков на/с биржи (CryptoQuant/Glassnode/fallback/mock) | готово | 2026-12-18 | [01_netflow_scanner.md](tasks/01_netflow_scanner.md) |
| 2 | SentimentScanner — расхождение sentiment и цены (Fear & Greed + Bybit v5) | готово | 2026-12-18 | [02_sentiment_scanner.md](tasks/02_sentiment_scanner.md) |
| 3 | OrderbookScanner — спуфинг в стакане (Bybit v5 WS orderbook) | готово | 2026-12-18 | [03_orderbook_spoofing_scanner.md](tasks/03_orderbook_spoofing_scanner.md) |
| 4 | TapeScalper — робот-скальпер по скорости ленты (Bybit v5 WS trades) | готово | 2026-12-18 | [04_tape_scalper_robot.md](tasks/04_tape_scalper_robot.md) |
| 5 | NewsScanner — новостной сканер (OpenNews 6551 + CryptoPanic free + RSS) | готово | 2026-12-18 | — (ТЗ в чате) |

- Пакеты: `scanner_netflow/`, `scanner_sentiment/`, `scanner_orderbook/`,
  `scanner_news/`, `robot_tape/`; общий `core/jsonl_log.py`.
- Тесты: `tests/test_scanner_*.py`, `tests/test_robot_tape.py` (85 новых тестов;
  всего `pytest` 804 passed).
- Проверки на момент записи: `ruff check` и `mypy` по новым пакетам чисто.

## TapeScalper — что осталось после зон (записано 2026-12-18, 14:45 МСК)

1. Перезапустить сервер дашборда (новые поля ⚙) и TapeScalper (новые параметры).
2. Dry-run 2–3 часа на реальной ленте: собрать `TAPE_SPIKE`/`SIGNAL` с
   `zone_priority`/`zone_kind`, посмотреть, как часто цена реально в зонах.
3. Подобрать `POC_ZONE_PCT`, `ROUND_ZONE_PCT`, `POC_TF`, `POC_LOOKBACK_BARS`,
   `POC_BINS` под свои монеты (сейчас 0.5% / 5m / 300 / 100).
4. Решить по `ZONE_FILTER_ENABLED` (сейчас false — только журнал) и
   `MIN_ZONE_PRIORITY` (1 круглое, 2 POC, 3 POC+круглое).
5. Сохранить параметры из UI, чтобы ключи зон появились в `robot_tape/.env`
   (сейчас работают дефолты).
6. Проверить нагрузку: POC — доп. REST-запрос свечей на символ раз в
   `MARKET_REFRESH_SEC` (2 с); при необходимости увеличить интервал.
7. По накопленным сделкам сравнить PnL в зонах vs вне зон (расширить
   `dashboard/tape.py` группировкой по `zone_priority`).
8. Наглядность в UI: зона сейчас видна в detail событий; при желании вывести
   приоритет/зону отдельной колонкой в таблице сигналов.

## Заметки по проекту

- Стек: Python 3.10+ (в проекте 3.11+), `uv`, Ruff, mypy, pytest, aiogram 3.27+.
- Скринеры и робот — новые модули, не трогают существующих ботов.
- Для всех четырёх задач общий принцип: `SYMBOL_LIST` из конфига (без
  хардкода тикеров), mock-режим для тестов, сигналы в JSON.
- Робот TapeScalper — по образцу `robot_fast01/` (конфиг, стратегия, JSONL-лог,
  DRY_RUN по умолчанию), отдельный процесс-на-символ или один на список —
  решить при реализации.
