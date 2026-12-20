"""Which process holds a run.

``crewdesk run`` and ``crewdesk resume`` hold the run while they drive it
(also while they wait at a prompt); ``crewdesk undo`` and removing a run's
snapshots hold it while they work. A second process that wants the run is
refused instead of writing into the same log at the same time.

The hold is an operating-system lock on ``locks/<run id>.lock`` next to
the runs folder (``fcntl.flock`` on POSIX, ``msvcrt.locking`` on Windows;
not inside the runs folder, which holds only run logs). The system
releases it when the process ends, however it ends, so a crash leaves no
stale lock; the file itself stays and only holds the pid for messages.
On a file system without such locks the hold cannot be checked: ``acquire``
then says so (``RunLock.unsupported``) and the caller decides.
"""

from __future__ import annotations

import errno
import os
from typing import Optional

LOCK_SUFFIX = ".lock"
LOCKS_DIR = "locks"


class RunLock:
    def __init__(self, runs_dir: str, run_id: str) -> None:
        folder = os.path.join(os.path.dirname(os.path.abspath(runs_dir)), LOCKS_DIR)
        self.path = os.path.join(folder, run_id + LOCK_SUFFIX)
        self._fd: Optional[int] = None
        self.unsupported: Optional[str] = None  # why the lock could not be used

    def acquire(self) -> bool:
        """True when this process now holds the run (or locks are not
        supported here, see ``unsupported``); False when another process
        holds it."""
        if self._fd is not None:
            return True
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            held = exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK,
                                 getattr(errno, "EDEADLOCK", errno.EDEADLK), errno.EDEADLK)
            if held:
                os.close(fd)
                return False
            self.unsupported = exc.strerror or str(exc)
            os.close(fd)
            return True
        self._fd = fd
        try:
            os.lseek(fd, 1, os.SEEK_SET)  # byte 0 is the locked one on Windows
            os.ftruncate(fd, 1)
            os.write(fd, f"{os.getpid()}\n".encode())
        except OSError:
            pass
        return True

    def holder(self) -> str:
        """The pid written by the holder, for messages ("" when unknown)."""
        try:
            with open(self.path, "rb") as f:
                f.seek(1)  # byte 0 is the locked one on Windows
                return f.read(64).decode("ascii", errors="replace").strip()
        except OSError:
            return ""

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(self._fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "RunLock":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


__all__ = ["LOCKS_DIR", "LOCK_SUFFIX", "RunLock"]
