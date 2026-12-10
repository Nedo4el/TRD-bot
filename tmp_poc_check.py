"""Диагностика скринера «Уровни POC»: что видит универсум и что возвращает refresh."""

from __future__ import annotations

import asyncio

from dashboard.adapters import _env, _new_fetcher, _poc_universe, _refresh_poc
from dashboard.config import PROJECT_ROOT, SCREENERS_BY_NAME
from dashboard.settings import AllCoinsSettings


async def main() -> None:
    spec = SCREENERS_BY_NAME["yrovni"]
    env = _env(spec)
    env_file = PROJECT_ROOT / "bot_screener_yrovni" / ".env"
    settings = AllCoinsSettings.load()
    symbols = await _poc_universe(_new_fetcher(env), env, settings)
    print("symbols:", len(symbols), symbols[:10])
    found = 0
    failed = 0
    for symbol in symbols:
        try:
            result = await asyncio.to_thread(_refresh_poc, symbol, env_file)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(symbol, "ERR", type(exc).__name__, exc)
            continue
        if result is not None:
            found += 1
            print(
                symbol,
                result.direction,
                "entry=", result.entry_price,
                "price=", result.price,
                "dist=", round(result.distance_pct * 100, 2), "%",
                "zone=", result.zone_pct,
            )
    print("TOTAL symbols", len(symbols), "found", found, "failed", failed)


asyncio.run(main())
