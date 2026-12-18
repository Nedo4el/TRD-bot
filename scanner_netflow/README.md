# scanner_netflow — NetflowScanner

Сканер экстремальных потоков монет на биржи/с бирж (exchange netflow) по
Bybit-совместимому списку символов. Сигнал `NETFLOW_EXTREME` пишется в JSONL
и в лог:

```json
{"ts":"2026-12-18T12:00:00Z","symbol":"SOL","type":"NETFLOW_EXTREME",
 "netflow_usd":-15000000,"z_score":-2.3,"window":"4h",
 "direction":"bullish","confidence":0.7}
```

Логика: `netflow = приток на биржи − отток с бирж` в USD за окно `1h/4h/24h`.
Z-score считается к истории за 30 дней. При `netflow < 0` и `|z| > 2` —
`bullish` (монеты уходят с бирж), при `netflow > 0` и `|z| > 2` — `bearish`
(готовятся продавать). Выбирается окно с максимальным `|z|`.

## Запуск

```bash
cp scanner_netflow/.env.example scanner_netflow/.env
# впишите SYMBOL_LIST=SOL,AVAX,LINK и при необходимости ключи
uv run python scanner_netflow/main.py --once   # один проход и выход
uv run python scanner_netflow/main.py          # цикл раз в UPDATE_INTERVAL_SEC
```

Без ключей `NETFLOW_SOURCE=auto` сам выбирает `mock`: сигналы синтетические,
удобно проверять формат и логи. Логи: `logs/netflow_scanner.jsonl` (события
`NETFLOW_SIGNAL`, `ERROR`).

## Подключение источников

- **Mock** — `NETFLOW_SOURCE=mock` (или `auto` без ключей): детерминированные
  данные, текущее значение меняется раз в 5 минут.
- **CryptoQuant** — `NETFLOW_SOURCE=cryptoquant` (или `auto` при заданном
  `CRYPTOQUANT_API_KEY`). Платный ключ; запрос
  `/v1/{asset}/exchange-flows/netflow`. Окно `4h` собирается из четырёх
  часовых значений, история — из последних `HISTORY_DAYS` точек.
- **Etherscan on-chain fallback** — `NETFLOW_SOURCE=etherscan` (или `auto`,
  если ключа CryptoQuant нет, но заданы `ETHERSCAN_API_KEY` и
  `TOKEN_CONTRACTS`). Нужны:
  - `TOKEN_CONTRACTS=SOL:0x...,AVAX:0x...` — контракты ERC-20;
  - `EXCHANGE_ADDRESSES=0xбиржа1,0xбиржа2` — кошельки бирж;
  - `TOKEN_PRICES=SOL:150,AVAX:35` — цены токенов в USD;
  - бесплатный `ETHERSCAN_API_KEY`.
  Провайдер считает `tokentx` переводы на/с адресов бирж. У бесплатного
  Etherscan лимит 1000 переводов на адрес, поэтому история приблизительная.

## Настройки (scanner_netflow/.env)

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `SYMBOL_LIST` | — (обязательно) | тикеры через запятую |
| `NETFLOW_WINDOWS` | `1h,4h,24h` | окна расчёта |
| `Z_SCORE_THRESHOLD` | `2.0` | порог `|z|` (строго больше) |
| `MIN_NETFLOW_USD` | `5000000` | минимальный поток в USD |
| `HISTORY_DAYS` | `30` | глубина истории для Z-score |
| `UPDATE_INTERVAL_SEC` | `300` | период цикла |
| `NETFLOW_SOURCE` | `auto` | `auto/mock/cryptoquant/etherscan` |

## Тесты на mock-данных

```bash
uv run pytest -q tests/test_scanner_netflow.py
```

Тесты подменяют `get_json` и `provider`, не обращаются к сети: проверяют
Z-score, бычий/медвежий сигнал, пороги, выбор сильнейшего окна, устойчивость
цикла к ошибке источника, парсинг CryptoQuant/Etherscan и валидацию конфига.
