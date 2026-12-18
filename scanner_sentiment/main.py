"""Точка входа SentimentScanner.

Запуск:
    uv run python scanner_sentiment/main.py            # бесконечный цикл
    uv run python scanner_sentiment/main.py --once     # один проход и выход
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# запуск `python scanner_sentiment/main.py` из корня проекта
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.logger import setup_logging
from scanner_sentiment.config import load_config
from scanner_sentiment.scanner import SentimentScanner


async def _run(once: bool) -> None:
    cfg = load_config()
    setup_logging(cfg.log_file, cfg.log_level)
    scanner = SentimentScanner(cfg)
    if once:
        for signal in scanner.run_once():
            sys.stdout.write(json.dumps(signal.to_dict(), ensure_ascii=False) + "\n")
        return
    await scanner.run()


def main() -> None:
    parser = argparse.ArgumentParser(description="SentimentScanner (Fear & Greed)")
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.once))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
