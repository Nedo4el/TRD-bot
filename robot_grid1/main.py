"""Точка входа GRID1: graceful shutdown и запуск сетки."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Any

# запуск `python robot_grid1/main.py` из корня проекта
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.bybit_client import BybitClient
from core.config import Config
from core.lock import LockError, SingleInstanceLock
from core.logger import setup_logging
from core.notifier import Notifier
from robot_grid1.bot import GridBot
from robot_grid1.config import GridConfig, load_config
from robot_grid1.jsonl_log import JsonlLogger

logger = logging.getLogger(__name__)

# сколько секунд ждать корректной остановки цикла после сигнала
SHUTDOWN_TIMEOUT = 15.0


def _core_config(grid: GridConfig) -> Config:
    """Собрать общий Config для клиента и логирования."""
    return Config(
        api_key=grid.api_key,
        api_secret=grid.api_secret,
        testnet=grid.testnet,
        simulation_mode=grid.dry_run,
        category=grid.category,
        symbol=grid.symbol,
        timeframe="1",
        poll_interval=int(grid.poll_sec),
        kline_limit=200,
        requests_per_second=grid.requests_per_second,
        ws_enabled=False,
        log_level=grid.log_level,
        log_file=grid.log_file,
        state_file=grid.state_file,
        stop_loss_pct=0.0,
        take_profit_pct=0.0,
        recv_window=grid.recv_window,
        time_sync=grid.time_sync,
    )


async def _drain(task: asyncio.Task[Any]) -> None:
    """Дождаться цикла после остановки, не скрывая его ошибки."""
    try:
        await asyncio.wait_for(task, SHUTDOWN_TIMEOUT)
    except TimeoutError:
        logger.warning("цикл не остановился за %.0fс — отмена", SHUTDOWN_TIMEOUT)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("цикл завершился с ошибкой: %s", exc)


async def _amain() -> None:
    grid = load_config()
    setup_logging(grid.log_file, grid.log_level)
    grid.validate_for_live()
    core = _core_config(grid)
    client = BybitClient(core)
    bot = GridBot(
        grid,
        client,
        JsonlLogger(grid.jsonl_file),
        notifier=Notifier(core),
    )
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _signal_handler() -> None:
        logger.info("signal: graceful shutdown")
        stop_event.set()
        bot.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except (NotImplementedError, RuntimeError):
            signal.signal(sig, lambda *_: _signal_handler())

    runner: asyncio.Task[Any] | None = None
    stopper: asyncio.Task[Any] | None = None
    lock = SingleInstanceLock(grid.lock_file)
    try:
        try:
            lock.acquire()
        except LockError as exc:
            logger.error("%s", exc)
            return
        runner = asyncio.create_task(bot.run())
        stopper = asyncio.create_task(stop_event.wait())
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
        bot.stop()
        if stopper is not None:
            stopper.cancel()
        await _drain(runner)
    finally:
        bot.stop()
        if stopper is not None and not stopper.done():
            stopper.cancel()
        if runner is not None and not runner.done():
            await _drain(runner)
        client.close()
        lock.release()
        logger.info("GRID1 stopped")


def main() -> None:
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        logger.info("keyboard interrupt")


if __name__ == "__main__":
    main()
