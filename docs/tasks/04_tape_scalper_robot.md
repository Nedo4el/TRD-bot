# Задача 4 — TapeScalper (робот по скорости ленты)

- Статус: отложено
- Дата записи: 2026-12-18
- Источник: промт пользователя (текст ниже приведён дословно)

---

Напиши торгового робота для крипты на альтах (Python 3.10+, Bybit v5 WebSocket, ccxt или pybit). Стратегия — скальпинг по скорости ленты (Tape Speed / Trade Speed). Терминал-тигер: робот смотрит на интенсивность сделок и входит по рынку при резком ускорении.

ЦЕЛЬ:
Ловить резкие всплески активности (скорость ленты) и входить в направлении импульса. Частые сделки. Короткий тейк. Короткий стоп.

ОСНОВНОЙ СИГНАЛ — СКОРОСТЬ ЛЕНТЫ (TAPE SPEED):

Скорость ленты = количество сделок (trades) за секунду по символу.
Источник: Bybit v5 WebSocket trades stream (public).

ГРАДАЦИИ СКОРОСТИ (эмпирические, калибруются под альты):
- 0-50 trades/sec      → мёртвый рынок, не торговать
- 50-200 trades/sec    → тишина, низкая активность, не входить
- 200-400 trades/sec   → обычная активность, фон
- 400-500 trades/sec   → повышенная активность, наблюдать
- 500-5000 trades/sec  → РЕЗКОЕ УСКОРЕНИЕ, сигнал к входу
- >5000 trades/sec     → экстремальный всплеск, вход с осторожностью (риск отката)

ЛОГИКА ВХОДА:
1. Робот считает trades/sec в скользящем окне (например, 1 сек, 5 сек, 15 сек).
2. Если trades/sec за последние 1-2 сек > SPIKE_THRESHOLD (500) И это > 3x от среднего за 60 сек → SPIKE_DETECTED.
3. Направление входа:
   - Если в момент всплеска цена растёт (close > prev_close) И дельта положительная (buy_volume > sell_volume) → LONG
   - Если цена падает И дельта отрицательная → SHORT
   - Если цена стоит на месте при всплеске → НЕ ВХОДИТЬ (поглощение, неясное направление)
4. Вход по market order сразу при подтверждении.

ФИЛЬТРЫ ПЕРЕД ВХОДОМ:
- trades/sec >= SPIKE_THRESHOLD (500)
- trades/sec >= SPIKE_MULTIPLIER (3.0) * avg_trades_per_sec_60s
- Цена изменилась за последние 2 сек на >= MIN_PRICE_MOVE_PCT (0.1%)
- Дельта (buy - sell volume) за последние 2 сек имеет тот же знак, что и движение цены
- ATR(14) на 1m >= MIN_ATR_PCT (0.2%)
- ATR(14) на 1m <= MAX_ATR_PCT (1.5%)
- Спред (ask - bid) / mid <= MAX_SPREAD_PCT (0.1%)
- 24h volume >= MIN_24H_VOLUME_USD (5000000)
- Не входить, если позиция уже открыта (MAX_CONCURRENT=1)
- Не входить, если COOLDOWN_SEC после последнего выхода не прошёл

ТЕЙК, СТОП, ТРЕЙЛИНГ:
- TAKE_PCT = 0.01 (+1% от entry)
- STOP_PCT = 0.003 (0.3% от entry)
- TRAIL_PCT = 0.003 (0.3% откат от максимума/минимума)
- TRAIL_ACTIVATE_PCT = 0.005 (трейлинг после +0.5%)
- Что сработает первым (тейк или трейлинг) — то и закрывает
- Без переворота позиции (только закрытие по стопу)

ПАРАМЕТРЫ В КОНФИГ:

# Инструмент
SYMBOL_LIST = []              # заполняется пользователем
CATEGORY = "linear"
DEPOSIT_USD = 100
LEVERAGE = 3
MARGIN_MODE = "isolated"

# Скорость ленты
TAPE_WINDOW_SEC = 1           # окно для расчёта trades/sec (1 сек)
TAPE_AVG_WINDOW_SEC = 60      # окно для среднего trades/sec
SPIKE_THRESHOLD = 500         # trades/sec для сигнала
SPIKE_MULTIPLIER = 3.0        # всплеск > 3x от среднего
QUIET_THRESHOLD = 200         # trades/sec ниже = тишина, не торговать
DEAD_THRESHOLD = 50           # trades/sec ниже = мёртвый рынок

# Подтверждение направления
MIN_PRICE_MOVE_PCT = 0.001    # 0.1% изменение цены за 2 сек
DELTA_CONFIRM = true          # требовать совпадения знака дельты и цены

# Фильтры
MIN_ATR_PCT = 0.002
MAX_ATR_PCT = 0.015
MAX_SPREAD_PCT = 0.001
MIN_24H_VOLUME_USD = 5000000

# Риск
RISK_PER_TRADE = 0.01
STOP_PCT = 0.003
TAKE_PCT = 0.01
TRAIL_PCT = 0.003
TRAIL_ACTIVATE_PCT = 0.005

# Ограничения
MAX_CONCURRENT = 1
COOLDOWN_SEC = 30
MAX_TRADES_PER_DAY = 50
DAILY_LOSS_LIMIT = 3
MAX_DRAWDOWN_PCT = 0.05

# Инфраструктура
DRY_RUN = true
TESTNET = true
LOG_FILE = "logs/tape_scalper.jsonl"
STATE_FILE = "data/tape_scalper_state.json"

АРХИТЕКТУРА:

- class TapeScalper:
    - __init__(config)
    - subscribe_trades(symbol)           # Bybit WS trades stream
    - on_trade(trade)                    # обработка каждой сделки
    - calc_tape_speed(symbol) -> float   # trades/sec за окно
    - calc_avg_speed(symbol) -> float    # среднее за 60 сек
    - calc_delta(symbol, window) -> float # buy_vol - sell_vol
    - check_spike(symbol) -> Signal | None
    - check_filters(symbol) -> bool
    - open_position(symbol, side)
    - manage_position(position)          # трейлинг, тейк, стоп
    - close_position(reason)
    - run()

ЛОГИКА ГЛАВНОГО ЦИКЛА:
1. Подписка на trades stream для всех символов из SYMBOL_LIST
2. На каждую сделку:
   - Обновить счётчик trades/sec (rolling window 1 сек)
   - Обновить среднее за 60 сек
   - Обновить дельту (buy_volume - sell_volume) за 2 сек
3. Каждые 1-2 сек:
   - Проверить: trades/sec > SPIKE_THRESHOLD И > SPIKE_MULTIPLIER * avg?
   - Если да → проверить направление (цена + дельта)
   - Если направление подтверждено → проверить фильтры → open_position
4. Для открытой позиции:
   - Проверить стоп (0.3%) → close
   - Проверить +0.5% → активировать трейлинг
   - Проверить +1% → выставить тейк
   - Проверить трейлинг (откат 0.3%) → close
5. Логировать каждое действие

ЛОГИРОВАНИЕ (JSONL):
- TAPE_SPIKE {ts, symbol, trades_per_sec, avg_trades_per_sec, multiplier, price, delta}
- SIGNAL {ts, symbol, side, trades_per_sec, price_move_pct, delta, reason}
- FILTER_SKIP {ts, symbol, reason: "quiet"|"dead"|"atr_low"|"atr_high"|"spread"|"volume"|"cooldown"|"no_direction"}
- POSITION_OPENED {ts, symbol, side, entry, qty, stop, take}
- TRAIL_ACTIVATED {ts, symbol, trail_stop, max_price}
- POSITION_CLOSED {ts, symbol, reason: "take"|"trail"|"stop", entry, exit, pnl_pct, pnl_usd}
- ERROR {ts, symbol, message}

ТРЕБОВАНИЯ К КОДУ:
- Полный рабочий код, не псевдокод
- Bybit v5 WebSocket для trades (public stream)
- Market orders для входа, reduce-only для стопа
- DRY_RUN=true по умолчанию
- Обработка разрыва WS (reconnect с backoff)
- Тайм-синхронизация с биржей (RECV_WINDOW)
- Логгер — отдельный класс
- Калибровка порогов: при старте логировать среднюю скорость за 60 сек, чтобы пользователь видел реальные значения для своего символа

ЮНИТ-ТЕСТЫ:
1. trades/sec = 600, avg = 150 → SPIKE_DETECTED (4x > 3x)
2. trades/sec = 400, avg = 150 → нет сигнала (2.6x < 3x)
3. trades/sec = 100 → FILTER_SKIP reason="quiet"
4. trades/sec = 30 → FILTER_SKIP reason="dead"
5. Всплеск + цена растёт + дельта положительная → LONG
6. Всплеск + цена падает + дельта отрицательная → SHORT
7. Всплеск + цена стоит → FILTER_SKIP reason="no_direction"
8. Спред > 0.1% → FILTER_SKIP reason="spread"
9. Позиция открыта → новый сигнал игнорируется
10. +1% → тейк сработал
11. +0.5% → трейлинг, откат 0.3% → закрытие по трейлингу
12. -0.3% → стоп сработал

ОГРАНИЧЕНИЯ:
- Не переворачивать позицию
- Не входить без подтверждения направления (цена + дельта)
- MAX_CONCURRENT=1
- COOLDOWN 30 сек после выхода
- Пороги (SPIKE_THRESHOLD, QUIET_THRESHOLD, DEAD_THRESHOLD) — калибруются под каждый символ. При старте робот логирует среднюю скорость за 60 сек, чтобы пользователь видел реальные значения.
- Для альтов с низкой ликвидностью пороги могут быть ниже (200-300 trades/sec = всплеск)

ВЫВОД:
1. Структура проекта
2. Код TapeScalper + все методы
3. Конфиг
4. 12 юнит-тестов
5. README: запуск в DRY_RUN, как откалибровать пороги под символ, как проверить на одном символе
