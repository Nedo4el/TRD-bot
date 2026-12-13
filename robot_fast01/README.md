# Fast01 — скальпер 1m на альтах (Bybit v5 linear)

Частые сделки в обе стороны по рынку на 1-минутном ТФ:
EMA(9/21) + RSI(14) + импульс, тейк +1%, трейлинг 0.3% после +0.5%,
жёсткий стоп 0.3%. По умолчанию работает в **DRY_RUN** (ордера не отправляются).

## Структура

```
robot_fast01/
├── __init__.py
├── config.py      # Fast01Config (pydantic) + load_config из .env
├── strategy.py    # чистая логика: индикаторы, фильтры, сигнал, трейлинг
├── jsonl_log.py   # JsonlLogger — события в logs/scalper.jsonl
├── bot.py         # ScalperBot: главный цикл, ордера, предохранители
├── main.py        # точка входа: сигналы, sync_time, плечо, запуск
├── .env.example   # все параметры
└── README.md
```

Тесты: `tests/test_robot_fast01.py` (10 шт: сигнал, фильтры, тейк,
трейлинг, стоп, MAX_CONCURRENT, шорт-зеркало).

## Как работает

1. Каждые `POLL_SEC` (5 с) бот берёт тикер (цена, bid/ask, оборот 24ч).
2. Свечи 1m скачиваются один раз на закрытый бар (кэш по `open_time`),
   незакрытая свеча отбрасывается — сигналы не перерисовываются.
3. Фильтры: ATR% в `[MIN_ATR_PCT; MAX_ATR_PCT]`, спред ≤ `MAX_SPREAD_PCT`,
   оборот последней 1m-свечи ≥ `MIN_VOLUME_USD`, оборот 24ч ≥ `MIN_24H_VOLUME_USD`.
4. Сигнал:
   - LONG — `EMA9 > EMA21`, `RSI > 55`, `close > close[1]`;
   - SHORT — `EMA9 < EMA21`, `RSI < 45`, `close < close[1]`.
5. Вход market, объём = риск 1% депо / стоп 0.3%, но не больше `DEPOSIT × LEVERAGE`.
6. Ведение: стоп −0.3% → выход; +1% → лимитный тейк (фолбэк в market);
   +0.5% → включается трейлинг 0.3% от пика.
7. Дополнительно на бирже стоит страховочный stop-market (reduce-only):
   подтягивается при трейлинге, снимается при закрытии.

Предохранители: `MAX_CONCURRENT=1`, `COOLDOWN_SEC` после выхода,
`MAX_TRADES_PER_DAY`, `DAILY_LOSS_LIMIT`, `MAX_DRAWDOWN_PCT` — на день UTC.
Состояние и счётчики переживают перезапуск (`STATE_FILE`).

## Запуск в DRY_RUN (по умолчанию)

```powershell
# 1. Параметры
copy robot_fast01\.env.example robot_fast01\.env

# 2. Проверка на одном символе — оставьте в .env:
#    SYMBOL_LIST=BTCUSDT   (или SOLUSDT)
#    DRY_RUN=true
#    TESTNET=true
uv run python robot_fast01/main.py
```

Ключи API для DRY_RUN не нужны: свечи и тикеры — публичные.
Всё, что бот «сделал», видно в `logs/fast01.log` и `logs/scalper.jsonl`.

Проверка событий:

```powershell
Get-Content logs/scalper.jsonl -Tail 20
# SIGNAL / FILTER_SKIP / POSITION_OPENED / TRAIL_ACTIVATED / POSITION_CLOSED
```

## Live

1. В `.env`: `DRY_RUN=false`, ключи `BYBIT_API_KEY` / `BYBIT_API_SECRET`.
2. Для теста сначала `TESTNET=true` (ключи тестнета Bybit).
3. ⚠️ Bybit уже убрал `MATICUSDT` (переименован в `POLUSDT`): бот залогирует
   `ERROR ... тикер` и просто пропустит символ. Проверьте `SYMBOL_LIST`.
4. Аккаунт должен быть в **one-way** режиме (`positionIdx=0`).
   Плечо и маржа выставляются при старте (best-effort), вручную тоже можно.
5. Для неликвидов поднимите порог: `SYMBOL_MIN_VOLUME_USD=DOGEUSDT:50000`.

## Ограничения и что можно добавить

- Тейк исполняется market-фолбэком, если лимит не налился за 1 с —
  на тонких альтах это плюс 1–2 тика проскальзывания.
- Сигнал считается по закрытой свече: максимум один вход в минуту на символ
  (плюс защита «одна свеча — одна сделка»).
- Стоп/трейлинг считаются локально по `lastPrice`, страховочный стоп на бирже
  стоит параллельно; при обрыве сети позицию защищает только биржевой стоп.
- Нет учёта funding, комиссий и частичных филлов в расчёте PnL.
