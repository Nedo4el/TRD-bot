# robot_tape — TapeScalper

Скальпер по скорости ленты (Tape Speed / Trade Speed) на Bybit v5 linear
perpetual. Смотрит на публичный WebSocket `trades` и входит по рынку при
резком ускорении потока сделок в направлении движения цены.

## Как это работает

- **Скорость ленты** = число сделок за `TAPE_WINDOW_SEC` (1 с), делённое на
  окно. Средняя — за `TAPE_AVG_WINDOW_SEC` (60 с).
- **Всплеск**: `trades/sec >= SPIKE_THRESHOLD` (500) **и**
  `trades/sec >= SPIKE_MULTIPLIER * avg` (3x).
- **Направление**: изменение цены за `CONFIRM_WINDOW_SEC` (2 с) по модулю
  `>= MIN_PRICE_MOVE_PCT` (0.1%). Цена растёт и `delta > 0` (buy_volume −
  sell_volume) → `LONG`; падает и `delta < 0` → `SHORT`. Цена стоит или
  дельта противоречит движению → `FILTER_SKIP reason=no_direction`.
- **Фильтры**: ATR(14) на 1m в `[MIN_ATR_PCT, MAX_ATR_PCT]`, спред
  `(ask-bid)/mid <= MAX_SPREAD_PCT`, 24h оборот `>= MIN_24H_VOLUME_USD`,
  нет открытой позиции (`MAX_CONCURRENT=1`), прошёл `COOLDOWN_SEC` (30 с).
- **Вход**: market-ордер; в live дополнительно ставятся reduce-only стоп
  (stop-market) и тейк (limit).
- **Выход**: жёсткий стоп `STOP_PCT` (0.3%), тейк `TAKE_PCT` (1%), трейлинг
  `TRAIL_PCT` (0.3%) после активации на `TRAIL_ACTIVATE_PCT` (+0.5%).
  Разворот позиции запрещён.
- **Зоны вероятного ускорения ленты** (галочки в ⚙ дашборда):
  `POC_ZONE_ENABLED` — POC объёмного профиля (свечи `POC_TF`,
  `POC_LOOKBACK_BARS`, `POC_BINS`), `ROUND_ZONE_ENABLED` — круглые числа.
  Приоритеты: **3** — POC и круглое одновременно, **2** — только POC,
  **1** — только круглое, **0** — вне зон. В журнале `TAPE_SPIKE`,
  `FILTER_SKIP` и `SIGNAL` пишутся `zone_priority`, `zone_kind`, `zone_poc`,
  `zone_round`. `ZONE_FILTER_ENABLED=true` разрешает вход только в зоне с
  приоритетом >= `MIN_ZONE_PRIORITY` (иначе `FILTER_SKIP reason=zone`);
  по умолчанию зоны только видны в журнале и не фильтруют вход.
- **Риск**: `qty = equity * RISK_PER_TRADE / STOP_PCT`, но не больше
  `equity * LEVERAGE`. Дневные предохранители: `MAX_TRADES_PER_DAY=50`,
  `DAILY_LOSS_LIMIT=3` USD, `MAX_DRAWDOWN_PCT=5%`.

## Запуск в DRY_RUN

```bash
cp robot_tape/.env.example robot_tape/.env
# SYMBOL_LIST=SOLUSDT; DRY_RUN=true и TESTNET=true уже стоят
uv run python robot_tape/main.py
```

В dry-run ордера на биржу не отправляются, но публичные данные (свечи,
тикер, лента сделок) читаются; сделки и срабатывания фильтров пишутся в
`logs/tape_scalper.jsonl` и `logs/tape_scalper.log`. Состояние дня и
позиция сохраняются в `data/tape_scalper_state.json`.

Для live-режима: `DRY_RUN=false`, `TESTNET=true` (сначала на testnet),
заполнить `BYBIT_API_KEY`/`BYBIT_API_SECRET`, затем при необходимости
`TESTNET=false`.

## Калибровка порогов под символ

Пороги 500/200/50 trades/sec — эмпирические. При старте робот пишет события
`CALIBRATION`: каждые 10 с и итоговое через `TAPE_AVG_WINDOW_SEC` (60 с)
логируются `trades_per_sec`, `avg_trades_per_sec` и текущие пороги. Запустите
dry-run на 2–3 минуты на нужном символе в разное время суток и посмотрите
`avg_trades_per_sec` в JSONL:

```bash
uv run python tools/...  # или просто откройте logs/tape_scalper.jsonl
```

Ориентир: `DEAD_THRESHOLD` — ниже средней скорости в спокойное время,
`QUIET_THRESHOLD` — около обычной активности, `SPIKE_THRESHOLD` — примерно
3–5x от средней, `SPIKE_MULTIPLIER` — 2.5–3x. Для неликвидных альтов пороги
могут быть 200–300 trades/sec. После правки `robot_tape/.env` перезапустите
робота.

## Проверка на одном символе

```env
SYMBOL_LIST=SOLUSDT
DRY_RUN=true
TESTNET=true
TAPE_WINDOW_SEC=1
TAPE_AVG_WINDOW_SEC=60
```

`SYMBOL_LIST` можно оставить с одной парой — робот подписывается на её
`trades` stream и ведёт одну позицию. Для нескольких пар общий лимит
`MAX_CONCURRENT=1`: пока позиция открыта, новые сигналы игнорируются.

## События JSONL

`START`, `CALIBRATION`, `TAPE_SPIKE`, `SIGNAL`, `FILTER_SKIP` (`quiet`,
`dead`, `no_direction`, `atr_low`, `atr_high`, `spread`, `volume`, `zone`,
`cooldown`), `POSITION_OPENED`, `TRAIL_ACTIVATED`, `POSITION_CLOSED`
(`take`/`trail`/`stop`/`guard`), `HALT`, `RECOVER`, `DAY_RESET`, `ERROR`.

## Важно про экономику

Комиссия taker + проскальзывание на входе и выходе указаны в
`TAKER_FEE_PCT=0.00055` и `SLIPPAGE_PCT=0.0002`; они вычитаются из `pnl_usd`
при закрытии. При стопе 0.3% издержки составляют около 0.15% нотционала,
поэтому реальная положительная сделка должна покрывать их с запасом.
Трейлинг-стоп на бирже переносится только при наличии позиции; в dry-run
только логируется.

## Тесты

```bash
uv run pytest -q tests/test_robot_tape.py
```

12 базовых сценариев (и дополнительные проверки): всплеск 4x → LONG, 400
trades/sec ниже 3x → нет сигнала, quiet/dead, направление по цене и дельте,
спред, занятая позиция, тейк +1%, трейлинг после +0.5% и откат, стоп −0.3%,
шорт, расчёт объёма, калибровка, парсинг WS-сообщения и лимиты дня.
