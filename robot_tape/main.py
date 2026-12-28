"""Точка входа TapeScalper (robot_tape): graceful shutdown и запуск цикла."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Any

# запуск `python robot_tape/main.py` из корня проекта
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.bybit_client import BybitClient
from core.config import Config
from core.lock import LockError, SingleInstanceLock
from core.logger import setup_logging
from core.notifier import Notifier
from robot_tape.bot import TapeScalper
from robot_tape.config import TapeConfig, load_config

logger = logging.getLogger(__name__)

# сколько секунд ждать корректной остановки цикла после сигнала
SHUTDOWN_TIMEOUT = 15.0


def _core_config(tape: TapeConfig) -> Config:
    """Собрать общий Config для клиента и уведомлений."""
    return Config(
        api_key=tape.api_key,
        api_secret=tape.api_secret,
        testnet=tape.testnet,
        simulation_mode=tape.dry_run,
        category=tape.category,
        symbol=tape.symbol_list[0],
        timeframe=tape.atr_tf,
        poll_interval=max(1, int(tape.poll_sec)),
        kline_limit=tape.kline_limit,
        requests_per_second=2.0,
        ws_enabled=False,
        log_level=tape.log_level,
        log_file=tape.log_file,
        state_file=tape.state_file,
        stop_loss_pct=0.0,
        take_profit_pct=0.0,
        recv_window=tape.recv_window,
        time_sync=tape.time_sync,
    )


async def _prepare_exchange(client: BybitClient, tape: TapeConfig) -> None:
    """Сверка часов, плечо и режим маржи (best-effort, не фатально)."""
    if tape.time_sync:
        await client.sync_time()
    if tape.dry_run:
        return
    for symbol in tape.symbol_list:
        try:
            await client.switch_margin_mode(
                symbol,
                tape.margin_mode,
                tape.leverage,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("маржа %s не переключена (%s)", symbol, exc)
        try:
            await client.set_leverage(symbol, tape.leverage)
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
    tape = load_config()
    setup_logging(tape.text_log_file, tape.log_level)
    tape.validate_for_live()
    core_cfg = _core_config(tape)
    client = BybitClient(core_cfg)
    bot = TapeScalper(tape, client, notifier=Notifier(core_cfg))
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
    lock = SingleInstanceLock(tape.lock_file)
    try:
        try:
            lock.acquire()
        except LockError as exc:
            logger.error("%s", exc)
            return
        await _prepare_exchange(client, tape)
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
        logger.info("TapeScalper stopped")


def main() -> None:
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        logger.info("keyboard interrupt")


if __name__ == "__main__":
    main()
