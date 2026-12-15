# GRID1 — состояние сессии

## Готово (2026-12-16, МСК)

- Робот `robot_grid1/`: config, strategy, scan, bot, main, jsonl, README,
  `.env` / `.env.example`. DRY_RUN=true по умолчанию.
- Три режима (`DIRECTION_MODE`): long / short / neutral, авто-диапазон
  под режим (long — вниз от цены, short — вверх, neutral — симметрично).
- Парные сделки: BUY i → SELL i+1, SELL i → BUY i-1; учёт one-way через
  `Ledger` (средний вход, realized, комиссии).
- Защита: `STOP_LOSS_PCT` (закрыть всё + стоп бота), `MAX_HOLD_HOURS`,
  `REGRID_AFTER_HOURS`/`REGRID_OUT_PCT` (только без позиции).
- Переключение режима на лету через `data/grid1_control.json`
  (кнопки на вкладке GRID1, POST /api/grid1/mode) + `switch_mode`.
- Скан волатильности: `SYMBOL=AUTO` — топ по обороту, средний размах
  1m-свечей в окне `MIN_ATR_PCT..MAX_ATR_PCT`, самая волатильная.
- Дашборд: вкладка **GRID1** (`dashboard/grid1.py`, `GET /api/grid1`),
  настройки `.env` через ⚙ (как у Fast01), таблица уровней и событий.
- `robot_grid1` работает процессом **на символ** (не `MULTI_SYMBOL_ROBOTS`):
  дашборд подставляет `SYMBOL`, `STATE_FILE`, `LOG_FILE`, `JSONL_FILE`,
  `CONTROL_FILE` пер-символьно; вкладка GRID1 агрегирует все state-файлы.
- Тесты: `tests/test_robot_grid1.py`, `tests/test_dashboard_grid1.py`,
  `tests/test_robots_multi.py`, `tests/test_dashboard_volatility.py`.
- Живой DRY_RUN: сетка 5%, 10 ордеров, state пишется.

## Принятые решения

- Уровни: `lower + (upper-lower)/levels × i`, i=1..levels (40–50 →
  41..50, как в ТЗ); `UPPER/LOWER=0` → авто-диапазон от цены.
- Прибыль = шаг сетки минус комиссии; `TAKE_PROFIT_PCT` — ориентир,
  а не отдельная цена выхода (иначе сетка «плывёт»).
- `ORDER_SIZE_USD=0` → авто: total/levels, для neutral total/2/levels.
- Regrid и switch_mode восстанавливают сетку заново от текущей цены.
- Стейблы (`USDCUSDT` и т.п.) в скане исключены.

## TODO

1. Частичные филлы: брать фактический `cumExecQty` (сейчас есть).
2. Переподключение WebSocket цен (сейчас REST `get_price` раз в POLL_SEC).
3. Проверка `minNotional` для мелких депозитов — сейчас объём поднимается
   до минимума биржи, но суммарный риск не пересчитывается.
4. Показ PnL по уровням на дашборде (сейчас только круги и итог).
