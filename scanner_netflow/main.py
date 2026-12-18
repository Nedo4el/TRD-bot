"""Точка входа NetflowScanner.

Запуск:
    uv run python scanner_netflow/main.py            # бесконечный цикл
    uv run python scanner_netflow/main.py --once     # один проход и выход
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# запуск `python scanner_netflow/main.py` из корня проекта
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.logger import setup_logging
from scanner_netflow.config import load_config
from scanner_netflow.scanner import NetflowScanner


async def _run(once: bool) -> None:
    cfg = load_config()
    setup_logging(cfg.log_file, cfg.log_level)
    scanner = NetflowScanner(cfg)
    if once:
        for signal in scanner.run_once():
            sys.stdout.write(json.dumps(signal.to_dict(), ensure_ascii=False) + "\n")
        return
    await scanner.run()


def main() -> None:
    parser = argparse.ArgumentParser(description="NetflowScanner (Bybit/CryptoQuant)")
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.once))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
