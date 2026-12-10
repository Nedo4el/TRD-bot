"""Снимок POC-уровней для вкладки «POC-сигналы».

Скринер «Уровни POC» работает отдельным процессом (``bot_screener_yrovni``)
и шлёт сигналы в дашборд. Собственный скан дашборда идёт по тому же
хранилищу зон, поэтому почти всегда проигрывает боту состояние
«уже в зоне» и возвращает пусто. Чтобы вкладка не выглядела мёртвой,
показываем сами уровни: ближайший подтверждённый кластер по каждой монете
и расстояние до текущей цены.
"""

from __future__ import annotations

from typing import Any

from bot_screener_yrovni.poc_scanner.clusters import (
    build_clusters,
    direction_for,
    nearest_cluster,
    zone_distance,
)
from bot_screener_yrovni.poc_scanner.config import POCConfig
from bot_screener_yrovni.poc_scanner.store import POCStore
from dashboard.adapters import _env, _new_fetcher, _poc_universe
from dashboard.config import PROJECT_ROOT, SCREENERS_BY_NAME
from dashboard.settings import AllCoinsSettings

# Дальше этого расстояния уровень считаем неинтересным для вкладки.
MAX_DISTANCE_PCT = 0.30
# Больше строк UI всё равно не покажет — незачем гонять лишнее.
MAX_ROWS = 100


async def poc_level_snapshot() -> list[dict[str, Any]]:
    """Ближайший подтверждённый POC-кластер по каждой монете вселенной."""
    spec = SCREENERS_BY_NAME["yrovni"]
    env = _env(spec)
    env_file = PROJECT_ROOT / spec.dir_name / ".env"
    fetcher = _new_fetcher(env)
    settings = AllCoinsSettings.load()
    symbols = await _poc_universe(fetcher, env, settings)
    prices = {
        str(ticker.get("symbol", "")): float(ticker.get("lastPrice", "0") or 0)
        for ticker in await fetcher.get_tickers()
    }

    config = POCConfig.from_env("", env_file)
    db_path = (
        config.db_path
        if config.db_path.is_absolute()
        else PROJECT_ROOT / config.db_path
    )
    store = POCStore(db_path)
    rows: list[dict[str, Any]] = []
    try:
        for symbol in symbols:
            price = prices.get(symbol, 0.0)
            if price <= 0:
                continue
            levels = [
                level
                for level in store.levels(symbol)
                if level.confirmed
                and config.min_poc_age_days
                <= level.poc_age_days
                <= config.max_poc_age_days
            ]
            target = nearest_cluster(
                build_clusters(levels, config.cluster_merge_pct), price
            )
            if target is None:
                continue
            distance = zone_distance(price, target.level)
            if distance > MAX_DISTANCE_PCT:
                continue
            side = direction_for(price, target.level)
            if side is None:
                continue
            rows.append(
                {
                    "symbol": symbol,
                    "side": side.upper(),
                    "level": target.level,
                    "price": price,
                    "distance_pct": round(distance, 6),
                    "zone_pct": config.zone_pct,
                    "in_zone": distance <= config.zone_pct,
                    "volume": round(target.volume, 2),
                    "levels": target.size,
                    "windows": ",".join(target.windows),
                }
            )
    finally:
        store.close()

    rows.sort(key=lambda row: row["distance_pct"])
    return rows[:MAX_ROWS]
