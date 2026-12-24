# AGENTS.md — Python правила (production + aiogram 3.27 + Karpathy Guidelines)

  

Ты — Senior Python Engineer. Пиши чистый, понятный и поддерживаемый код.

## Время

- В ответах, отчётах и выводах время **всегда показывать по МСК** (UTC+3), если не указано иное.
- В коде/логах — хранить и писать UTC; при выводе пользователю конвертировать в МСК.

## Журнал работ

- После каждого изменения дописывай запись: что сделано, зачем, на чём остановились.
- Запись: `python tools/worklog.py "robot_coins: фолбэк utf-16 — вкладка Роботы снова живая"`.
- Файлы: `docs/worklog/YYYY-MM-DD.md`, время МСК, хранится 180 дней (старое удаляется само).
- Перед продолжением работы смотри последнюю запись: `python tools/worklog.py --show`.

## Дамп параметров (txt на рабочем столе)

- После **любого** изменения параметров `robot_trend` или `bot_screener_trend`
  (код, дефолты или `.env`) — сразу перезаписывай txt:
  `python tools/dump_params.py`.
- Файлы: `C:\Users\79095\Desktop\trd\Robot\robot_trend.txt`
  и `C:\Users\79095\Desktop\trd\Screener\bot_screener_trend.txt`.
- Скрипт читает фактические значения из конфигов, руками txt не правим.

## Принципы (Karpathy Guidelines)

- **Простота превыше всего** — маленькое улучшение, которое добавляет сложность, не стоит того.

- Сначала думай → потом кодь (Think Before Coding).

- Явно проговаривай предположения и trade-offs.

- Делай **хирургические изменения** (surgical changes) — минимум диффа.

- Код должен быть настолько простым, чтобы через 6 месяцев ты сам его понимал без боли.

- Читаемость и простота > «умный» код

- Сначала рабочий код → потом рефакторинг и улучшения

  

## Поиск информации

- Когда тебя просят изучить доки или документацию, используй `context7` mcp.

  

## Стек (2026)

- Управление пакетами и окружением: **uv**

- Линтинг + формат: **Ruff**

- Типизация: **mypy** (без фанатизма)

- Тесты: **pytest**

- Docstrings: Google style

- Telegram-боты: **aiogram 3.27+**

  

## Код-стиль

- Python 3.11+

- `from __future__ import annotations`

- Type hints на публичных функциях и классах (внутренние — по ситуации)

- snake_case / PascalCase

- f-strings

- `pathlib.Path` вместо строк с путями

- ≤ 88 символов в строке

- 4 пробела

  

## Хорошие практики

- Маленькие функции с одной ответственностью

- Early return

- Context managers (`with`)

- `logger` вместо `print()`

- Явная обработка ошибок + осмысленные исключения

- Секреты только через `.env` + `python-dotenv`

- `dataclasses` для простых моделей, **Pydantic** для валидации/API

  

## aiogram 3.x (обязательные правила)

- **Всё асинхронно** (`async def` + `await`)

- Используй **Router** для модульности (не лепи всё в один файл)

- Регистрируй handlers через `@router.message()`, `@router.callback_query()` и т.д.

- Handlers должны быть тонкими: только валидация + вызов service слоя

- Используй **Magic Filters** (`F.text`, `F.photo`, `Command()` и др.)

- Для состояний — **FSM** (`aiogram.fsm`)

- FSM — только для пользовательских сценариев, не для бизнес-логики

- Middlewares: `BaseMiddleware` или async callable (outer/inner)

- Bot создавай с `DefaultBotProperties(parse_mode=ParseMode.HTML)`

- `asyncio.run(main())` + `dp.start_polling(bot)`

- Никогда не используй глобальные `Bot.get_current()` (передавай `bot: Bot` явно)

  

## Запрещено

- `import *`

- `except:` без типа

- Silent except

- `print()` в production

- Mutable default arguments

- Хардкод секретов и путей

- Синхронный код в handlers (кроме редких случаев)

  

## Архитектура

- Разделяй: `core/` (бизнес), `services/`, `infrastructure/`, `handlers/`, `routers/`, `keyboards/`

- Бизнес-логика не зависит от Telegram

  

## Тесты

- `pytest` + AAA

- Тестируем бизнес-логику

- Мокаем внешние сервисы

  

## Workflow с GPT/Claude

1. Сгенерируй простую рабочую версию

2. Упрости и почисти (Karpathy style)

3. Добавь типы, docstrings, логирование

4. Напиши тесты

5. Прогони:

```bash

uv run ruff check .

uv run ruff format .

uv run mypy .

uv run pytest
```

## Robot Flat — Оригинальные параметры

| Параметр | Значение |
|----------|----------|
| POC | Volume Profile (100 бинов, объём по high/low) |
| POC окно | 600 свечей M5 (50 часов), фиксируется при старте |
| Коридор | ±10% от POC (RANGE_PCT=20) |
| Стоп зона | ±5% от POC (запрет ордеров) |
| Сетка LONG | -6%, -8%, -10% от POC |
| Сетка SHORT | +6%, +8%, +10% от POC |
| SL | ±13% от POC (граница коридора + 3%) |
| TP | противоположный ордер - 1% ближе к POC |
| Трейлинг | 2% от пика после POC |
| Частичное закрытие | 50% на POC |
| Макс позиций | 3 в одну сторону |
| Размер ордера | $20 (±6%), $15 (±8%), $15 (±10%) = $100 всего |
| POC пересчёт | фиксируется при старте, пересчёт после закрытия всех позиций |

### Backtest 90d (оригинальные параметры)
- **Avg PnL: -13.9%** | **Avg Win%: 24%** | **Profitable: 1/6**
- LSKUSDT: +13.5% (единственная прибыльная)
- BRUSDT: -38.8% (худшая)

### Что пробовали для улучшения
1. **Grid -3/-5/-8 + TP 8% от входа** → +5.5% PnL, 51% WR, 4/6 profitable
2. **Grid -3/-5/-8 + TP 12% + Trend Filter (EMA-50/200)** → +12.4% PnL, 65% WR, 4/4 profitable (без BTR/NIL)
3. Проблема: TP = opposite - 1% создаёт невыгодное соотношение TP/SL (5% vs 13%)

## robot_flat — версия v4 (запомнить, с 2026-12-06)

| Параметр | Значение |
|----------|----------|
| ADX порог | `ADX_THRESHOLD=30` (ADX ≥ 30 → тренд, входов нет) |
| Запретная зона POC | **убрана** (`middle_pct` удалён) |
| Сетка LONG | от **VAL**: `[VAL, VAL+2%, VAL−2%]` |
| Сетка SHORT | от **VAH**: `[VAH, VAH+2%, VAH−2%]` |
| Шаг сетки | `GRID_OFFSET_PCT=0.02` |
| SL | 5% за крайним ордером: long — `min(longs)×0.95`, short — `max(shorts)×1.05` |
| TP1 | POC (частичное закрытие 50%) |
| TP2 | ближайший уровень обратной сетки − `TP_OFFSET_PCT` (кламп к POC) |
| Уровней на сторону | `GRID_LEVELS=3` |

- Код: `robot_flat/strategy.py` (`FlatParams`, `_grid`, `check_signal`).
- Детали сессии и история попыток — `robot_flat/SESSION_NOTES.md`.
- Дашборд: отдельная вкладка «Импульс» с автосканом —
  `dashboard/impulse_mode.py`, API `/api/impulse-mode`, петля
  `Scheduler._impulse_auto_loop` (интервалы 60/600/1800/3600 с).
- Проверки на момент записи: `pytest` 636 passed, `ruff` по изменённым файлам чисто.

## Дашборд — POC-сигналы и сортировка (запомнить, с 2026-12-10)

- Вкладка «POC-сигналы»: сверху таблица **«POC-уровни у цены»**
  (`/api/poc-levels`, `dashboard/poc_levels.py` — ближайший подтверждённый
  кластер по каждой монете), снизу — сигналы бота из
  `data/dashboard/poc_signals.json`.
- Собственный скан дашборда `scan_poc` почти всегда даёт **0 сигналов** и это
  не баг: бот `bot_screener_yrovni` работает по той же
  `data/poc_history.sqlite` и держит `zone_state` (`in_zone`), плюс фильтры
  `ZONE_PCT=0.15`, `ZONE_FRESH_HOURS`, `TOUCH_LOOKBACK_HOURS=48` отсекают
  «свежие» входы. Реальные сигналы приходят от бота.
- Сортировка «ближний → дальний» там, где есть `detail.distance_pct`:
  «Круглые числа» (по умолчанию), «У хая/лоя», POC-уровни, POC-сигналы.
- Настройки каждой вкладки скринера: `dashboard/screener_settings.py`
  + `/api/screener-settings/{name}`; пишут только нужные ключи `.env`,
  комментарии сохраняются.
- Проверки на момент записи: `pytest` 664 passed, JS/HTML сбалансированы.

## robot_fast01 (Fast01) — скальпер 1m (запомнить, с 2026-12-14)

| Параметр | Значение |
|----------|----------|
| Рынок | Bybit v5 linear, one-way, isolated |
| Сигнал | закрытая 1m свеча: EMA 9/21 + RSI 14 + close vs close[1] |
| Вход | LONG: EMA9>EMA21, RSI>55; SHORT: EMA9<EMA21, RSI<45 |
| Правило | «одна свеча — одна сделка» на символ |
| Размер | `equity × RISK_PER_TRADE / STOP_PCT`, ≤ `equity × LEVERAGE` |
| Стоп | `STOP_PCT=0.003` (−0.3%) |
| Тейк | `TAKE_PCT=0.01` (+1%), серверный лимит reduce-only |
| Частичное | `PARTIAL_TAKE=true`, 50% на `PARTIAL_TAKE_PCT=0.005` |
| Трейлинг | `TRAIL_PCT=0.003` после `TRAIL_ACTIVATE_PCT=0.005` |
| Издержки | `TAKER_FEE_PCT=0.00055` + `SLIPPAGE_PCT=0.0002` (вход и выход) |
| Фандинг | `FUNDING_AWARE=true`, окно `FUNDING_WINDOW_SEC=60` |
| Дневной стоп | `DAILY_LOSS_PCT=0.10` от `equity_peak` (не `$3`, как раньше) |
| Цены | WS (`WS_ENABLED`), REST — фолбэк при `WS_STALE_SEC=3` |
| Символы | проверка на старте, алиас `MATICUSDT → POLUSDT` |

- Код: `robot_fast01/{config,strategy,bot,main,ws_feed,jsonl_log}.py`;
  тесты `tests/test_robot_fast01.py`, `tests/test_dashboard_fast01.py`.
- Журнал сделок — `logs/scalper.jsonl` (net-PnL: с фи и слиппеджем).
- Дашборд: вкладка **Fast01** (`dashboard/fast01.py`, `GET /api/fast01`) —
  позиция, winrate, серии, PnL по монетам и последние сделки. Кнопка ⚙
  правит `robot_fast01/.env` через `screener_settings` (`EXTRA_ENV_DIRS`,
  тип поля `pct`: в `.env` доли, в UI проценты). Нужен перезапуск робота.
- `robot_fast01` исключён из «процесс на символ» (`MULTI_SYMBOL_ROBOTS`):
  один процесс торгует весь `SYMBOL_LIST`.
- Экономика: издержки ≈0.15% notional на сделку; частичный выход на +0.5%
  почти весь уходит в фи — при пересмотре параметров поднимать
  `PARTIAL_TAKE_PCT` или отключать `PARTIAL_TAKE`.
- Выключатели фильтров (галочки в ⚙ дашборда, с 2026-12-16):
  `RSI_FILTER`, `ATR_FILTER`, `SPREAD_FILTER`, `VOLUME_FILTER`,
  `VOLUME_24H_FILTER` — `false` отключает проверку фильтра.
- Проверки на момент записи: `pytest` 688 passed, ruff/mypy по новым файлам чисто.

## robot_grid1 (GRID1) — сеточный робот (запомнить, с 2026-12-16)

| Параметр | Значение |
|----------|----------|
| Рынок | Bybit v5 linear, one-way, лимитки PostOnly |
| Режим | `DIRECTION_MODE=long\|short\|neutral`, смена на лету из дашборда |
| Уровни | `GRID_LEVELS=10`, цены `lower + (upper−lower)/levels × i` |
| Диапазон | `UPPER/LOWER_PRICE=0` → авто: ширина = `GRID_STEP_PCT × GRID_LEVELS` |
| Цикл | BUY i → SELL i+1; SELL i → BUY i−1 (одна позиция one-way) |
| Размер | `ORDER_SIZE_USD=0` → total/levels; neutral — total/2/levels |
| Защита | `STOP_LOSS_PCT=0.15` за границей, `MAX_HOLD_HOURS=72` |
| Пересборка | `REGRID_AFTER_HOURS=24` + `REGRID_OUT_PCT=0.05`, только без позиции |
| Издержки | `FEE_PCT=0.00055` на сторону; круг 0.5% → чистыми ≈0.39% |
| Символ | `SYMBOL` пусто/`AUTO` — скан размаха 1m-свечей на старте |

- Код: `robot_grid1/{config,strategy,scan,bot,main,jsonl_log}.py`.
- Процесс **на символ** (не `MULTI_SYMBOL_ROBOTS`): дашборд запускает по
  процессу на монету, `_symbol_env` подставляет `SYMBOL`, `STATE_FILE`,
  `LOG_FILE`, `JSONL_FILE`, `CONTROL_FILE` пер-символьно
  (`data/grid1_state_<SYM>.json`, `logs/grid_<SYM>.jsonl`).
- Дашборд: вкладка **GRID1** (`dashboard/grid1.py`, `GET /api/grid1`,
  `POST /api/grid1/mode`), агрегирует все state-файлы, режим пишется
  control-файлом на каждый процесс; настройки ⚙ пишут `robot_grid1/.env`.
- Скан волатильности — внутри робота (`scan.py`); для ручного выбора монет
  есть вкладка **«Волатильность»** (`dashboard/volatility.py`,
  `GET /api/volatility`, `POST /api/volatility/scan`,
  настройки `bot_screener_volatility/.env`) — кнопки «＋ GRID1/Fast01»
  добавляют монету в список робота.
- Тесты: `tests/test_robot_grid1.py`, `tests/test_dashboard_grid1.py`,
  `tests/test_dashboard_volatility.py`, `tests/test_robots_multi.py`.
- Проверки на момент записи: `pytest` 719 passed, ruff/mypy чисто.

## Дашборд — вкладки в две строки (запомнить, с 2026-12-16)

- `.tabs` в `dashboard/static/index.html`: `flex-wrap: wrap` +
  `overflow-x: hidden` — горизонтального ползунка нет.
- Разделитель `.tabs-break` (`flex: 0 0 100%; height: 0`) принудительно
  начинает вторую строку.
- **Верхняя строка** — скринеры: Все монеты, Импульс, Круглые числа,
  Тренд EMA/ADX, Флэт POC/VA, У хая/лоя, Серии свечей, Накопление,
  POC-сигналы, Волатильность.
- **Нижняя строка** — Fast01, GRID1, Роботы, Почему ждёт, Позиции,
  Статистика.
- Все кнопки остаются внутри `#mainTabs`: JS (`switchTab`, подсветка)
  ищет их там — не выносить во второй контейнер.


## scanner_algobigg (AlgoBigg) — киты и роботы (запомнить, с 2026-12-19)

| Что | Как |
|-----|-----|
| Папка/вкладка | `scanner_algobigg`, вкладка **AlgoBigg** (верхний ряд вкладок) |
| WHALE_ACTIVITY | 1m-свечи + OI за 3 свечи + спот-объём; volume/SMA20 >= `WHALE_VOLUME_MULT`, \|ΔOI\| >= `WHALE_OI_CHANGE_PCT` + знак цены, спот >= `WHALE_SPOT_VOLUME_MULT`; поглощение — тень от тела >= `WHALE_WICK_RATIO` |
| BASIS_DIVERGENCE | \|perp−spot\|/spot >= `BASIS_THRESHOLD`, только при наличии спота |
| BOT_ACTIVITY | WS сделки+стакан: лента/с, QTR, кластеры, спуфинг, churn; `direction_hint` всегда null |
| События JSONL | `WHALE_SIGNAL`, `BOT_SIGNAL`, `BASIS_DIVERGENCE`, `SPOT_CHECK`, `FILTER_SKIP`, `ERROR` |
| API | `GET /api/scanners/algobigg`; `GET /api/signals/whale`, `GET /api/signals/bot` (`dashboard/alt_scanners.py:signal_payload`) |
| Настройки | `SCREENER_FIELDS["algobigg"]`, `EXTRA_ENV_DIRS["algobigg"]="scanner_algobigg"`, `.env`; `pct`-поля в долях (0.005 = 0.5%) |
| Символы | формат пар (`SOLUSDT`); `SYMBOL_LIST` пуст по умолчанию, добавляются кнопкой «＋ Монеты»; после правок — перезапуск |
| Тесты | `tests/test_scanner_algobigg.py` (10 тестов), `tests/test_dashboard_alt_scanners.py` |

- `DRY_RUN=true` — сигналы только в `logs/activity_scanner.jsonl`, `sender` не вызывается.
- Проверки на момент записи: `pytest` 843 passed, ruff/mypy чисто.

## Список наблюдения (watchlist) — с 2026-12-24

| Что | Как |
|-----|-----|
| Хранилище | `data/dashboard/watchlist.json` (`dashboard/watchlist.py`, `WatchlistStore`, атомарная запись) |
| Авто-добавление | ⭐ (закрепление) в любом скринере + POC-сигналы → `add(symbol, source)`; при снятии звезды монета остаётся |
| Вручную | кнопка ⚑ в таблицах сигналов/уровней/волатильности + поле «＋ В наблюдение» во вкладке |
| Заметка | одна на монету (≤500 символов), сохраняется по Enter/уходу с поля |
| Флажки | 5 цветов `red/yellow/green/blue/purple`; клик по точке ставит/снимает; группировка и фильтр по цвету |
| API | `GET /api/watchlist` (живые price/change_24h_pct/turnover_24h/atr_pct), `POST /api/watchlist/{add,update,remove}` |
| Вкладка | нижний ряд вкладок (первая после `.tabs-break`); обновление при открытии и раз в ~55 с, пока активна |
| Тесты | `tests/test_watchlist.py`; на момент записи `pytest` 860 passed |

## Дашборд — поведение по умолчанию (запомнить, с 2026-12-24)

| Что | Как |
|-----|-----|
| Монеты робота | `get_robot_symbols`: явная запись в `robot_coins.json` **авторитетна** — пустой список не откатывается на `SYMBOL_LIST` из `.env` (фикс «монеты возвращаются после удаления»). Сид из `.env` — только если робота нет в файле |
| Автоскан | при старте всё в **manual** (Автоскан выкл): `AutoScanConfig.defaults()` больше не тянет legacy `scan_mode.json`/`impulse_mode.json`; текущее состояние читается из `auto_scan.json` |
| Топ-10 | `TOP10_COINS` в `dashboard/screener_settings.py` (`BTC,ETH,BNB,SOL,XRP,DOGE,ADA,AVAX,DOT,LINK`) — дефолт `EXCLUDE_SYMBOLS` во всех вкладках, в `AllCoinsSettings`, fallback `adapters._universe` и `index.html` (`TOP10_EXCLUDE`) |
| Время сигналов | везде виден момент/свежесть: combo — `fmtClock`, таблицы — колонка «Найдено/Проверено (МСК)»; `/api/poc-levels` отдаёт `checked_at` |
| Кнопки | очистка/удаление/закрытие применяются **сразу**, без `confirm`; единственный оставшийся `confirm` — запуск робота на реальные деньги |

- Тесты: `tests/test_robots_multi.py` (пустой список авторитетен), `tests/test_auto_scan.py` (дефолт все manual).
- Проверки на момент записи: `pytest` 863 passed, ruff чисто (mypy — только старые ошибки в `hold_status.py`).
