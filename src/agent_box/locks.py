"""File locks, all of them flock-based so the kernel cleans up after a crash.

The session lock is the interesting one: it is taken before ``execvp`` with
FD_CLOEXEC cleared, so the Claude process itself holds it for exactly as long as it
lives. There is no PID file and nothing to go stale (§3.6).
"""
from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path
from typing import IO, Iterator


@contextlib.contextmanager
def exclusive(path: Path, blocking: bool = True) -> Iterator[IO[str]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield handle
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


def try_acquire(path: Path) -> IO[str] | None:
    """Take a lock without blocking. Returns the open handle, or None if held.

    The caller keeps the handle alive for as long as the lock should be held.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def is_held(path: Path) -> bool:
    """Whether someone else holds this lock right now — the liveness probe for `ls`."""
    if not path.exists():
        return False
    handle = try_acquire(path)
    if handle is None:
        return True
    handle.close()
    return False


def hold_across_exec(path: Path) -> IO[str] | None:
    """Take a lock and keep it held through ``execvp``.

    Clearing FD_CLOEXEC is what makes the open file description survive the exec, so
    the replacing process inherits the lock and the kernel releases it when *that*
    process dies — including on SIGKILL or a reboot.
    """
    handle = try_acquire(path)
    if handle is None:
        return None
    os.set_inheritable(handle.fileno(), True)
    return handle
