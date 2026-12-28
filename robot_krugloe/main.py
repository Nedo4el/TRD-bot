"""Robot — Krugloe (круглое).

Запуск:  python robot_krugloe/main.py
Остановка: Ctrl+C
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from core.config import Config, load_bot_env
from core.engine import run_bot
from core.lock import LockError, SingleInstanceLock
from core.logger import setup_logging
from robot_krugloe.strategy import KrugloeStrategy

logger = logging.getLogger(__name__)


async def main() -> None:
    load_bot_env(Path(__file__).parent)
    config = Config()
    config.validate()
    config.kill_switch_file = config.kill_switch_file or "data/robot_krugloe.kill"
    config.lock_file = config.lock_file or "data/robot_krugloe.lock"
    if os.getenv("DAILY_LOSS_LIMIT") is None:
        config.daily_loss_limit = 20.0
    setup_logging(
        os.getenv("LOG_FILE") or "logs/robot_krugloe.log",
        config.log_level,
    )

    lock = SingleInstanceLock(config.lock_file)
    try:
        lock.acquire()
    except LockError as exc:
        logger.error("%s", exc)
        return
    try:
        await run_bot(config, KrugloeStrategy())
    finally:
        lock.release()


if __name__ == "__main__":
    asyncio.run(main())
