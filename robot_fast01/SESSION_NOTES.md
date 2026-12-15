# Fast01 — состояние сессии

## Выключатели фильтров (2026-12-16, МСК)

- `RSI_FILTER`, `ATR_FILTER`, `SPREAD_FILTER`, `VOLUME_FILTER`,
  `VOLUME_24H_FILTER` (все по умолчанию `true`) — галочки в ⚙ дашборда
  Fast01 и ключи в `robot_fast01/.env`. `false` — фильтр не проверяется.
- `RSI_FILTER=false`: сигнал только по EMA + направлению свечи.
- `NO_DATA` (нет ATR из-за короткой истории) остаётся всегда.

## Готово (2026-12-14, МСК)

- Пункты 1, 2, 3, 7, 8, 9, 10 из списка улучшений:
  - фандинг-окно перед выплатой (`FUNDING_AWARE`, `FUNDING_WINDOW_SEC`);
  - net-PnL с taker-фи и проскальзыванием (`TAKER_FEE_PCT`, `SLIPPAGE_PCT`);
  - серверный тейк-лимит + частичное закрытие 50% на +0.5% (`PARTIAL_*`);
  - проверка символов на старте и алиасы `MATICUSDT → POLUSDT`;
  - цены по WebSocket (`robot_fast01/ws_feed.py`, REST — фолбэк);
  - дневной стоп-кран в долях equity (`DAILY_LOSS_PCT=0.10`);
  - вкладка **Fast01** в дашборде + панель настроек `.env`.
- Тесты: `tests/test_robot_fast01.py` (16) + `tests/test_dashboard_fast01.py` (4).
- `ruff` и `mypy` по новым файлам чисто.

## Готово ранее (2026-12-13, МСК)

- Робот `robot_fast01/`: config, strategy, jsonl_log, bot, main, README, .env / .env.example.
- `core/bybit_client.py`: добавлены `get_ticker`, `set_leverage`, `switch_margin_mode`.
- Живой прогон в DRY_RUN на Bybit прошёл: старт → SOLUSDT → `FILTER_SKIP atr_low`
  (ночь, ATR 0.069%) → graceful stop, state сохранён.

## Принятые решения

- API — pybit v5 через общий `BybitClient` (rate limit, общий файловый гейт 4 rps,
  retry, TIME_SYNC), не ccxt.
- Сигнал по **закрытой** свече 1m + правило «одна свеча — одна сделка»;
  кэш свечей до закрытия бара (REST экономим).
- Размер: `equity × RISK_PER_TRADE / STOP_PCT`, не больше `equity × LEVERAGE`.
- Выходы: локальные reduce-only market; тейк — серверный лимит reduce-only,
  частичное закрытие 50% на +0.5%, остаток — трейлингом; страховочный
  stop-market подтягивается при трейлинге.
- Причина `volume_24h` — отдельная от `volume` (1m).
- `DAILY_LOSS_PCT` считается от `equity_peak` (фолбэк — `DEPOSIT_USD`).
- Панель Fast01 читает `logs/scalper.jsonl` только на чтение, настройки
  пишет в `robot_fast01/.env` (применяются после перезапуска).

## Известные ограничения / TODO (по приоритету)

1. Проверка «пилы»: ≥2 стопа по символу за N минут → пауза по символу.
2. Динамический `SYMBOL_LIST` из скринера (топ по ATR/обороту).
3. Адаптивный стоп от ATR вместо фиксированных 0.3%.
4. Учитывать фактические издержки из execution-отчёта, а не оценку.
5. Частичные филлы входа: объём брать из фактического размера позиции.
6. Автоперезапуск робота после смены настроек из дашборда.

## Как продолжить

```powershell
uv run pytest tests/test_robot_fast01.py tests/test_dashboard_fast01.py -q
uv run python robot_fast01/main.py   # DRY_RUN=true по умолчанию
Get-Content logs/scalper.jsonl -Tail 20
```
