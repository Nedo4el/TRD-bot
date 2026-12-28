"""Точка входа Fast01 (robot_fast01): graceful shutdown и запуск цикла."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Any

# запуск `python robot_fast01/main.py` из корня проекта
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.bybit_client import BybitClient
from core.config import Config
from core.lock import LockError, SingleInstanceLock
from core.logger import setup_logging
from core.notifier import Notifier
from robot_fast01.bot import ScalperBot
from robot_fast01.config import Fast01Config, load_config
from robot_fast01.ws_feed import TickerFeed

logger = logging.getLogger(__name__)

# сколько секунд ждать корректной остановки цикла после сигнала
SHUTDOWN_TIMEOUT = 15.0


def _core_config(fast: Fast01Config) -> Config:
    """Собрать общий Config для клиента и логирования."""
    return Config(
        api_key=fast.api_key,
        api_secret=fast.api_secret,
        testnet=fast.testnet,
        simulation_mode=fast.dry_run,
        category=fast.category,
        symbol=fast.symbol_list[0],
        timeframe=fast.signal_tf,
        poll_interval=int(fast.poll_sec),
        kline_limit=fast.kline_limit,
        requests_per_second=fast.requests_per_second,
        ws_enabled=False,
        log_level=fast.log_level,
        log_file=fast.log_file,
        state_file=fast.state_file,
        stop_loss_pct=0.0,
        take_profit_pct=0.0,
        recv_window=fast.recv_window,
        time_sync=fast.time_sync,
    )


async def _prepare_exchange(client: BybitClient, fast: Fast01Config) -> None:
    """Сверка часов, плечо и режим маржи (best-effort, не фатально)."""
    if fast.time_sync:
        await client.sync_time()
    if fast.dry_run:
        return
    for symbol in fast.symbol_list:
        try:
            await client.switch_margin_mode(
                symbol,
                fast.margin_mode,
                fast.leverage,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("маржа %s не переключена (%s)", symbol, exc)
        try:
            await client.set_leverage(symbol, fast.leverage)
        except Exception as exc:  # noqa: BLE001
            logger.warning("плечо %s не выставлено (%s)", symbol, exc)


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
    fast = load_config()
    setup_logging(fast.log_file, fast.log_level)
    fast.validate_for_live()
    client = BybitClient(_core_config(fast))
    bot = ScalperBot(fast, client, notifier=Notifier(_core_config(fast)))
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    feed: TickerFeed | None = None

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
    lock = SingleInstanceLock(fast.lock_file)
    try:
        try:
            lock.acquire()
        except LockError as exc:
            logger.error("%s", exc)
            return
        await bot.resolve_symbols()
        if fast.ws_enabled:
            feed = TickerFeed(_core_config(fast), fast.symbol_list)
            feed.start()
            bot.feed = feed
        await _prepare_exchange(client, fast)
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
        if feed is not None:
            feed.stop()
        client.close()
        lock.release()
        logger.info("Fast01 stopped")


def main() -> None:
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        logger.info("keyboard interrupt")


if __name__ == "__main__":
    main()
