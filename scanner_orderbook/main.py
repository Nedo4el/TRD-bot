"""Точка входа OrderbookScanner.

Запуск:
    uv run python scanner_orderbook/main.py            # бесконечный цикл
    uv run python scanner_orderbook/main.py --once     # смок: снапшот из REST
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# запуск `python scanner_orderbook/main.py` из корня проекта
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.logger import setup_logging
from scanner_orderbook.config import load_config
from scanner_orderbook.scanner import OrderbookScanner


async def _run(once: bool) -> None:
    cfg = load_config()
    setup_logging(cfg.log_file, cfg.log_level)
    scanner = OrderbookScanner(cfg)
    if once:
        # --once без сети: проверка конфига/подписки (сигналы идут с WS)
        for symbol in cfg.symbol_list:
            scanner.subscribe_orderbook(symbol)
        sys.stdout.write(
            f"подписка: {', '.join(cfg.symbol_list)} depth={cfg.depth}\n",
        )
        return
    await scanner.run()


def main() -> None:
    parser = argparse.ArgumentParser(description="OrderbookScanner (Bybit WS)")
    parser.add_argument("--once", action="store_true", help="только проверка")
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.once))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
