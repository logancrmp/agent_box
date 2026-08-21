"""Background deletion, so `delete` never blocks (§10).

The ordering is what makes this lossless: the job file is written *before* the lock
is attempted, and a running reaper re-scans the queue *while still holding the lock*,
exiting only if it is empty. A job enqueued before a failed lock attempt therefore
cannot be missed, and there is no window where the producer declines to start a
reaper and the reaper declines to see the job.

trash/ is scanned directly by `drain`, so the queue is a hint and never a source of
truth. A crash between the rename and the queue write loses nothing.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from agent_box import btrfs, config


def queue_dir() -> Path:
    path = config.state_dir() / "queue"
    path.mkdir(parents=True, exist_ok=True)
    return path


def lock_path() -> Path:
    return config.state_dir() / "reaper.lock"


def log_path() -> Path:
    return config.state_dir() / "reaper.log"


def enqueue(trash_name: str) -> Path:
    job = queue_dir() / f"{int(time.time())}-{trash_name}.job"
    job.write_text(trash_name + "\n")
    return job


def pending() -> list[Path]:
    """What is actually left to delete, from trash/ itself."""
    trash = config.trash_dir()
    if not trash.is_dir():
        return []
    return sorted(p for p in trash.iterdir() if p.is_dir())


def is_running() -> bool:
    from agent_box import locks

    return locks.is_held(lock_path())


def spawn() -> bool:
    """Start a detached reaper unless one is already alive.

    Returns True if we started one. Losing the race is not an error: whoever holds
    the lock will re-scan the queue before exiting and pick up our job.
    """
    from agent_box import locks

    probe = locks.try_acquire(lock_path())
    if probe is None:
        return False
    probe.close()  # release immediately; the child takes it for real

    log = log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = log.open("a")
    subprocess.Popen(
        [sys.executable, "-m", "agent_box.reaper", str(config.root())],
        stdin=subprocess.DEVNULL,
        stdout=handle,
        stderr=handle,
        start_new_session=True,     # setsid: survives the terminal closing
        close_fds=True,
    )
    handle.close()
    return True


def reap_one(path: Path) -> tuple[bool, str]:
    started = time.time()
    try:
        btrfs.delete_tree(path)
    except Exception as exc:  # noqa: BLE001 - a reaper must not die on one bad entry
        return False, f"{path.name}: {exc}"
    return True, f"{path.name}: {time.time() - started:.2f}s"


def run() -> int:
    """Drain the queue, then exit — holding the lock across the final check."""
    from agent_box import locks

    handle = locks.try_acquire(lock_path())
    if handle is None:
        _log("another reaper holds the lock; exiting")
        return 0

    reaped = 0
    try:
        while True:
            work = pending()
            if not work:
                # Re-checked while still holding the lock: nothing can be enqueued
                # and then missed, because a producer writes the job first and only
                # then tries the lock.
                break
            for entry in work:
                ok, detail = reap_one(entry)
                reaped += 1
                _log(("reaped " if ok else "FAILED ") + detail)
            _clear_queue()
    finally:
        handle.close()
    _log(f"done, {reaped} entries")
    return reaped


def _clear_queue() -> None:
    for job in queue_dir().iterdir():
        if job.suffix == ".job":
            try:
                job.unlink()
            except OSError:
                pass


def _log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        config.set_root_override(Path(argv[1]))
    run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
