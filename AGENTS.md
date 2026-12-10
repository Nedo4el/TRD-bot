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
