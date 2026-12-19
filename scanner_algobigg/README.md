# scanner_algobigg — AlgoBiggScanner

Скринер активности на Bybit v5 (публичные REST + WebSocket). Ищет два
независимых типа сигналов и пишет их раздельно в JSONL-журнал.

## Сигналы

### WHALE_ACTIVITY (крупный игрок, `WHALE_SIGNAL`)

По 1m-свечам REST (`/v5/market/kline`), открытому интересу
(`/v5/market/open-interest`) и спот-рынку (`/v5/market/instruments-info`):

- **Volume Spike**: `volume / SMA(volume, 20) >= WHALE_VOLUME_MULT`.
- **Синхронизация OI + Цена + Объём**: `|ΔOI| >= WHALE_OI_CHANGE_PCT` за
  ~3 свечи, направление цены совпадает со знаком ΔOI; при наличии спота
  объём спота `>= WHALE_SPOT_VOLUME_MULT`.
- **Поглощение (absorption)**: тень свечи `>= WHALE_WICK_RATIO` диапазона
  (`long_lower_wick` / `short_upper_wick`).
- Сигнал выдаётся при `Volume Spike AND (sync OR absorption)`; при наличии
  спота требуется подтверждение спот-объёмом.
- **BASIS_DIVERGENCE** (только при наличии спота): `|perp − spot| / spot >=
  BASIS_THRESHOLD`; отдельное событие `BASIS_DIVERGENCE`.
- **Coinbase premium** (опционально, `COINBASE_ENABLED=true`): повышает
  confidence, если премия `>= WHALE_PREMIUM_PCT`.

### BOT_ACTIVITY (роботы/манипуляции, `BOT_SIGNAL`)

По публичному WS (сделки + стакан depth из `ORDERBOOK_DEPTH`):

- **Скорость ленты**: сделок/сек `>= BOT_TAPE_SPEED` (окно 1с) и
  (`QTR >= BOT_QTR_MIN` за 60с или кластер одинаковых сделок).
- **Кластеры одинаковых сделок**: `>= BOT_CLUSTER_SIZE` одинаковых объёмов
  за `BOT_CLUSTER_WINDOW_SEC`.
- **Спуфинг**: крупный ордер `>= BOT_LARGE_ORDER_PCT` от нотционала стакана
  исчезает в пределах `BOT_CANCEL_WINDOW_SEC` не дальше `BOT_PROXIMITY_PCT`
  от цены и не исполнен.
- **Churn стакана**: `>= BOT_CHURN_MIN` обновлений за `BOT_CHURN_WINDOW_SEC`
  без сделок.
- `direction_hint` у BOT_ACTIVITY всегда `null`.

## Журнал

`logs/activity_scanner.jsonl` — одна строка = одно событие:

- `WHALE_SIGNAL`, `BOT_SIGNAL`, `BASIS_DIVERGENCE`;
- `SPOT_CHECK`, `FILTER_SKIP`, `ERROR`.

Путь задаётся `LOG_FILE`; состояние (`has_spot`, `basis_pct`) —
`STATE_FILE` (`data/activity_state.json`).

## Запуск

```bash
uv run python scanner_algobigg/main.py            # WS + REST цикл
uv run python scanner_algobigg/main.py --once     # один REST-проход
```

Настройки — в `scanner_algobigg/.env` (см. `.env.example`) или через кнопку
«⚙ Настройки» на вкладке **AlgoBigg** дашборда. Монеты добавляются кнопкой
«＋ Монеты» (`.env`, формат пар `SOLUSDT`).

## API

- `GET /api/scanners/algobigg` — все сигналы из журнала;
- `GET /api/signals/whale` — WHALE_SIGNAL + BASIS_DIVERGENCE;
- `GET /api/signals/bot` — BOT_SIGNAL.

## Тесты

```bash
uv run pytest tests/test_scanner_algobigg.py
```
