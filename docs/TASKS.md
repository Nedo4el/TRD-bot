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

## Заметки по проекту

- Стек: Python 3.10+ (в проекте 3.11+), `uv`, Ruff, mypy, pytest, aiogram 3.27+.
- Скринеры и робот — новые модули, не трогают существующих ботов.
- Для всех четырёх задач общий принцип: `SYMBOL_LIST` из конфига (без
  хардкода тикеров), mock-режим для тестов, сигналы в JSON.
- Робот TapeScalper — по образцу `robot_fast01/` (конфиг, стратегия, JSONL-лог,
  DRY_RUN по умолчанию), отдельный процесс-на-символ или один на список —
  решить при реализации.
