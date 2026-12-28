"""Защита от двойного запуска робота: файловая блокировка экземпляра.

ОС-блокировка (``msvcrt`` на Windows, ``fcntl.flock`` на POSIX) не даёт
запустить второй процесс с тем же ``LOCK_FILE``. PID пишется в файл после
захвата и читается при отказе — видно, кто держит блокировку.

Пример::

    lock = SingleInstanceLock("data/robot_trend.lock")
    try:
        lock.acquire()
    except LockError as exc:
        logger.error("%s", exc)
        return
    try:
        ...
    finally:
        lock.release()
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import IO, Self

# Повторный захват в том же процессе ОС может не заметить (Windows держит
# блокировку на процесс), поэтому дополнительно проверяем свои пути.
_HELD: set[str] = set()
_HELD_LOCK = threading.Lock()


class LockError(RuntimeError):
    """Блокировка уже занята другим экземпляром робота."""


class SingleInstanceLock:
    """Один экземпляр робота на файл блокировки."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fh: IO[bytes] | None = None
        self._key: str | None = None

    @property
    def acquired(self) -> bool:
        """Захвачена ли блокировка этим объектом."""
        return self._fh is not None

    def acquire(self) -> None:
        """Захватить блокировку; при занятости — :class:`LockError`."""
        if self._fh is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = str(self.path.resolve())
        with _HELD_LOCK:
            if key in _HELD:
                raise LockError(f"экземпляр уже запущен: {self.path}")
            fh = self._open_and_lock()
            _HELD.add(key)
        self._fh = fh
        self._key = key
        self._write_pid(fh)

    def _open_and_lock(self) -> IO[bytes]:
        fh = self.path.open("a+b")
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            try:
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                holder = self._read_pid(fh)
                suffix = f" (pid {holder})" if holder else ""
                raise LockError(f"экземпляр уже запущен{suffix}: {self.path}") from None
        except Exception:
            fh.close()
            raise
        return fh

    @staticmethod
    def _read_pid(fh: IO[bytes]) -> str:
        try:
            # На Windows первый байт заблокирован, PID начинается со второго.
            offset = 1 if sys.platform == "win32" else 0
            fh.seek(offset)
            raw = fh.read(64).decode("ascii", "ignore").strip()
        except OSError:
            return ""
        return raw

    def _write_pid(self, fh: IO[bytes]) -> None:
        pid = str(os.getpid()).encode("ascii")
        # Файл открыт в режиме "a+b": запись всегда идёт в конец,
        # поэтому сначала усекаем до нужного смещения, потом пишем PID.
        keep = 1 if sys.platform == "win32" else 0
        try:
            fh.seek(0)
            fh.truncate(keep)
            fh.write(pid)
            fh.flush()
        except OSError:
            pass

    def release(self) -> None:
        """Отпустить блокировку и закрыть файл (безопасно вызывать дважды)."""
        fh = self._fh
        key = self._key
        self._fh = None
        self._key = None
        if fh is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass
            if key is not None:
                with _HELD_LOCK:
                    _HELD.discard(key)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
