# Fast01 — состояние сессии

## Готово (2026-12-13, МСК)

- Робот `robot_fast01/`: config, strategy, jsonl_log, bot, main, README, .env / .env.example.
- `core/bybit_client.py`: добавлены `get_ticker`, `set_leverage`, `switch_margin_mode`.
- Тесты `tests/test_robot_fast01.py` — 11 шт.; полный прогон 679 passed,
  ruff и mypy по `robot_fast01` чисто.
- Живой прогон в DRY_RUN на Bybit прошёл: старт → SOLUSDT → `FILTER_SKIP atr_low`
  (ночь, ATR 0.069%) → graceful stop, state сохранён.

## Принятые решения

- API — pybit v5 через общий `BybitClient` (rate limit, общий файловый гейт 4 rps,
  retry, TIME_SYNC), не ccxt.
- Сигнал по **закрытой** свече 1m + правило «одна свеча — одна сделка»;
  кэш свечей до закрытия бара (REST экономим).
- Размер: `equity × RISK_PER_TRADE / STOP_PCT`, не больше `equity × LEVERAGE`
  (при $100 и 3x → $300 notional, риск на стопе ≈ $0.9).
- Выходы: локальные reduce-only market; тейк — лимит на уровне +1% с
  market-фолбэком через 1 с; серверный страховочный stop-market подтягивается
  при трейлинге.
- Причина `volume_24h` — отдельная от `volume` (1m).

## Известные ограничения / TODO (по приоритету)

1. `DAILY_LOSS_LIMIT=3` при текущем сайзинге = ~3 стопа. Для 50 сделок/день
   поднять до 5–8% депо или сделать лимит в % от equity.
2. Учитывать комиссии taker (≈0.055% × 2 = 11% от тейка 1%) в PnL и
   в дневных счётчиках.
3. `MATICUSDT` делистнут на Bybit (→ `POLUSDT`): проверять список символов
   на старте и предупреждать одним сообщением, а не ERROR на каждый цикл.
4. Фандинг (`funding_aware`) — не входить в окно перед выплатой.
5. Частичное закрытие 50% на +0.5%, остаток — трейлингом.
6. Проверка «пилы»: ≥2 стопа по символу за N минут → пауза по символу.
7. WS-цена вместо REST-тикера каждые 5 с (точнее трейлинг, меньше запросов).
8. Динамический `SYMBOL_LIST` из скринера (топ по ATR/обороту).
9. Дашборд-вкладка по `logs/scalper.jsonl` (сделки, winrate, серии).
10. Адаптивный стоп от ATR вместо фиксированных 0.3%.

## Как продолжить

```powershell
uv run pytest tests/test_robot_fast01.py -q
uv run python robot_fast01/main.py   # DRY_RUN=true по умолчанию
Get-Content logs/scalper.jsonl -Tail 20
```
