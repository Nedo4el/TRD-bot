# scanner_orderbook — OrderbookScanner (спуфинг)

Сканер микроструктуры стакана Bybit v5 (WebSocket orderbook) ищет спуфинг:
крупный лимитный ордер, который стоит достаточно долго, а затем исчезает,
когда цена подходит к нему вплотную. Сигнал `SPOOFING_DETECTED`:

```json
{"ts":"2026-12-18T12:00:00Z","symbol":"SOLUSDT","type":"SPOOFING_DETECTED",
 "side":"bid","price":90.0,"qty":10000,"lifetime_sec":7,
 "distance_to_price_pct":0.111,"action":"bearish_continuation"}
```

Логика:

1. Ведём локальный стакан (snapshot + delta), считаем суммарный нотционал.
2. Крупный ордер — его нотционал `> LARGE_ORDER_PCT` от всего стакана.
3. Запоминаем `first_seen`, следим за дистанцией до mid; `near_since`
   ставится, когда цена входит в `PROXIMITY_PCT`.
4. Если ордер исчез, простояв `>= MIN_LIFETIME_SEC`, а цена подошла к нему
   не раньше чем `CANCEL_WINDOW_SEC` назад → `SPOOFING_DETECTED`.
5. `bid`-стена (поддержка) → `bearish_continuation`, `ask`-стена
   (сопротивление) → `bullish_continuation`.

Защита от ложных срабатываний: если уровень просто уменьшился, но не исчез,
он не считается отменой; если цена уже прошла уровень (для bid — ниже/равно,
для ask — выше/равно), это исполнение реальной стены, а не спуф. Новый
snapshot сбрасывает трекер.

## Запуск

```bash
cp scanner_orderbook/.env.example scanner_orderbook/.env
# впишите SYMBOL_LIST=SOLUSDT,AVAXUSDT
uv run python scanner_orderbook/main.py --once   # проверка конфига/подписки
uv run python scanner_orderbook/main.py          # WS + цикл проверок
```

Логи: `logs/orderbook_scanner.jsonl` (`SPOOFING_DETECTED`, `ERROR`).
Публичный WS не требует API-ключей. `ORDERBOOK_DEPTH` — `1/50/200/500`.
Переподключение WS идёт с экспоненциальным backoff (1→60 c).

## Mock-тестирование

`on_orderbook_update(data, symbol=None)` принимает как унифицированное
сообщение pybit `{"topic": ..., "type": "snapshot|delta", "data": {"b": [...],
"a": [...]}}`, так и плоский словарь `{"type": ..., "b": ..., "a": ...}`.
Часы и лог можно подменить:

```python
scanner = OrderbookScanner(cfg, clock=fake_clock)
scanner.on_orderbook_update(snapshot)
scanner.on_orderbook_update(delta)  # вернёт list[SpoofingSignal]
```

## Настройки (scanner_orderbook/.env)

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `SYMBOL_LIST` | — (обязательно) | пары Bybit linear |
| `LARGE_ORDER_PCT` | `0.05` | доля нотционала стакана (0..1) |
| `PROXIMITY_PCT` | `0.002` | близость к цене (0.2%) |
| `CANCEL_WINDOW_SEC` | `2` | окно отмены после подхода, с |
| `MIN_LIFETIME_SEC` | `5` | минимальное время жизни ордера, с |
| `UPDATE_INTERVAL_SEC` | `1` | период контрольной проверки стаканов |
| `CATEGORY`, `TESTNET`, `ORDERBOOK_DEPTH` | `linear`, `false`, `50` | WS |

## Тесты

```bash
uv run pytest -q tests/test_scanner_orderbook.py
```

Проверяются bid/ask спуфинг и направление, минимальное время жизни, окно
отмены, дистанция, исполнение стены, уменьшение уровня без исчезновения,
малый ордер, сброс по snapshot, flat-формат сообщения и валидация конфига.
