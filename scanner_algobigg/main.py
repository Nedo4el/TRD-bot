"""Точка входа AlgoBiggScanner (ActivityScanner).

Запуск:
    uv run python scanner_algobigg/main.py            # WS + REST цикл
    uv run python scanner_algobigg/main.py --once     # один REST-проход
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from pathlib import Path

# запуск `python scanner_algobigg/main.py` из корня проекта
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.logger import setup_logging
from scanner_algobigg.config import load_config
from scanner_algobigg.scanner import ActivityScanner


async def _run(once: bool) -> None:
    cfg = load_config()
    setup_logging(cfg.log_file, cfg.log_level)
    scanner = ActivityScanner(cfg)
    if once:
        for row in scanner.run_once():
            sys.stdout.write(json.dumps(row, ensure_ascii=False) + "\n")
        return
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    try:
        await scanner.run(stop_event)
    except KeyboardInterrupt:
        scanner.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="AlgoBiggScanner (Bybit v5)")
    parser.add_argument(
        "--once",
        action="store_true",
        help="один REST-проход: whale + basis + spot-check",
    )
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.once))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
