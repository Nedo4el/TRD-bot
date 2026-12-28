"""Тесты защит роботов: блокировка экземпляра, kill-switch, дневной стоп."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.lock import LockError, SingleInstanceLock
from dashboard import screener_settings
from robot_fast01.bot import ScalperBot
from robot_fast01.config import Fast01Config
from robot_fast01.jsonl_log import JsonlLogger
from robot_tape.bot import TapeScalper
from robot_tape.config import TapeConfig

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_lock_acquire_release_and_pid(tmp_path: Path) -> None:
    """Блокировка пишет PID, не даёт второй экземпляр и отпускается."""
    path = tmp_path / "robot.lock"
    first = SingleInstanceLock(path)
    second = SingleInstanceLock(path)

    first.acquire()
    try:
        assert first.acquired is True
        with pytest.raises(LockError):
            second.acquire()
        assert second.acquired is False
    finally:
        first.release()

    assert first.acquired is False
    assert str(os.getpid()) in path.read_text(encoding="ascii")
    second.acquire()
    second.release()
    first.release()  # повторный release безопасен


def test_lock_blocks_other_process(tmp_path: Path) -> None:
    """ОС-блокировка не пускает второй процесс с тем же LOCK_FILE."""
    path = tmp_path / "robot.lock"
    holder = SingleInstanceLock(path)
    holder.acquire()
    code = (
        "import json\n"
        "from core.lock import LockError, SingleInstanceLock\n"
        f"lock = SingleInstanceLock({json.dumps(str(path))})\n"
        "try:\n"
        "    lock.acquire()\n"
        "except LockError:\n"
        "    raise SystemExit(3)\n"
        "lock.release()\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=PROJECT_ROOT,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 3
    finally:
        holder.release()


def test_grid1_and_yrovni_daily_limit_defaults() -> None:
    """У GRID1 и yrovni_D дневной лимит по умолчанию $20 и >= 0."""
    from robot_grid1.config import GridConfig
    from robot_yrovni_D.config import LevelConfig

    grid = GridConfig(symbol="SOLUSDT")
    assert grid.daily_loss_limit == 20.0
    assert grid.kill_switch_file == "data/grid1.kill"
    assert grid.lock_file == "data/robot_grid1.lock"
    with pytest.raises(ValueError):
        GridConfig(symbol="SOLUSDT", daily_loss_limit=-1)

    level = LevelConfig(api_key="k", api_secret="s")
    assert level.daily_loss_limit == 20.0
    assert level.lock_file == "data/robot_yrovni_D.lock"
    with pytest.raises(ValueError):
        LevelConfig(api_key="k", api_secret="s", daily_loss_limit=-1)


def test_fast01_and_tape_kill_switch_halts(tmp_path: Path) -> None:
    """Файл KILL_SWITCH останавливает Fast01 и TapeScalper."""
    kill_fast = tmp_path / "fast01.kill"
    kill_fast.write_text("1", encoding="utf-8")
    fast_cfg = Fast01Config(
        state_file=str(tmp_path / "fast_state.json"),
        jsonl_file=str(tmp_path / "fast.jsonl"),
        kill_switch_file=str(kill_fast),
    )
    fast = ScalperBot(
        fast_cfg,
        client=object(),  # type: ignore[arg-type]
        jsonl=JsonlLogger(fast_cfg.jsonl_file),
    )
    assert fast._guards_block(0.0) is True
    assert fast.state.halt_reason == "kill_switch"

    kill_tape = tmp_path / "tape.kill"
    kill_tape.write_text("1", encoding="utf-8")
    tape_cfg = TapeConfig(
        symbol_list=["SOLUSDT"],
        log_file=str(tmp_path / "tape.jsonl"),
        text_log_file=str(tmp_path / "tape.log"),
        state_file=str(tmp_path / "tape_state.json"),
        kill_switch_file=str(kill_tape),
    )
    tape = TapeScalper(tape_cfg, client=None)
    assert tape._guards_block(0.0) is True
    assert tape.state.halt_reason == "kill_switch"


def test_dashboard_protection_fields_and_env_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Поля защиты есть в UI-панелях, пишутся в .env нужного робота."""
    common = ("KILL_SWITCH", "LOCK_FILE")
    for name in ("fast01", "grid1", "tape", "flat"):
        keys = {field.key for field in screener_settings.fields_for(name) or ()}
        assert set(common) <= keys, name
    for name in (
        "robot_trend",
        "robot_zakol",
        "yrovni_robot",
        "robot_impulse",
        "robot_krugloe",
    ):
        keys = {field.key for field in screener_settings.fields_for(name) or ()}
        assert {"KILL_SWITCH", "DAILY_LOSS_LIMIT", "LOCK_FILE"} <= keys, name

    dirs = screener_settings.EXTRA_ENV_DIRS
    assert dirs["yrovni_robot"] == "robot_yrovni_D"
    assert dirs["robot_impulse"] == "robot_impulse"
    assert dirs["robot_krugloe"] == "robot_krugloe"
    assert dirs["robot_trend"] == "robot_trend"
    assert dirs["robot_zakol"] == "robot_zakol"

    fields = {field.key: field for field in screener_settings.fields_for("grid1") or ()}
    assert fields["DAILY_LOSS_LIMIT"].default == "20"

    monkeypatch.setattr(screener_settings, "PROJECT_ROOT", tmp_path)
    env_dir = tmp_path / "robot_yrovni_D"
    env_dir.mkdir()
    (env_dir / ".env").write_text(
        "KILL_SWITCH=data/robot_yrovni_D.kill\n# комментарий\n",
        encoding="utf-8",
    )
    saved = screener_settings.write_settings(
        "yrovni_robot",
        {
            "KILL_SWITCH": "data/custom.kill",
            "DAILY_LOSS_LIMIT": "35",
            "LOCK_FILE": "data/custom.lock",
        },
    )
    assert saved["DAILY_LOSS_LIMIT"] == "35"
    text = (env_dir / ".env").read_text(encoding="utf-8")
    assert "KILL_SWITCH=data/custom.kill" in text
    assert "DAILY_LOSS_LIMIT=35" in text
    assert "LOCK_FILE=data/custom.lock" in text
    assert "# комментарий" in text


def test_impulse_and_krugloe_mains_import() -> None:
    """main.py импульса и круглого импортируются (run_bot вместо Engine)."""
    from robot_impulse import main as impulse_main
    from robot_krugloe import main as krugloe_main

    assert asyncio.iscoroutinefunction(impulse_main.main)
    assert asyncio.iscoroutinefunction(krugloe_main.main)
