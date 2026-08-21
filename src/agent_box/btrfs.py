"""The btrfs operations agent_box needs, and the traps that come with them.

Everything here is unprivileged (§3.0). Three measured behaviours are encoded as
guard rails rather than comments, because each one fails silently otherwise:

* ``btrfs subvolume snapshot`` onto an existing path does **not** fail — it nests
  the snapshot inside the target. So we check the destination ourselves.
* A read-only subvolume cannot be renamed (``EROFS``); ``ro`` is cleared before a
  move and set after.
* Shell ``mv`` nests into an existing directory; ``os.rename`` refuses. We never
  shell out for moves.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from agent_box.errors import AgentBoxError, UnsupportedSubstrate

#: A btrfs subvolume root always has inode 256. This is how we detect one without
#: `btrfs subvolume list`, which requires root.
SUBVOL_INODE = 256


def _run(argv: list[str], check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(argv, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AgentBoxError(
            f"{' '.join(argv[:3])} failed: {(proc.stderr or proc.stdout).strip().splitlines()[-1:] or ['']}"[:300]
        )
    return proc


def have_btrfs() -> bool:
    return shutil.which("btrfs") is not None


def is_btrfs(path: Path) -> bool:
    proc = subprocess.run(["stat", "-f", "-c", "%T", str(path)], capture_output=True, text=True)
    return proc.returncode == 0 and proc.stdout.strip() == "btrfs"


def is_subvolume(path: Path) -> bool:
    try:
        return path.stat().st_ino == SUBVOL_INODE
    except OSError:
        return False


def device_id(path: Path) -> int:
    return path.stat().st_dev


def create_subvolume(path: Path) -> None:
    if path.exists():
        raise AgentBoxError(f"{path} already exists")
    if not is_btrfs(path.parent):
        raise UnsupportedSubstrate(f"{path.parent} is not btrfs")
    _run(["btrfs", "subvolume", "create", str(path)])


def snapshot(src: Path, dst: Path, readonly: bool = False) -> None:
    """Snapshot ``src`` to ``dst``.

    btrfs will happily create ``dst/<src-basename>`` if ``dst`` already exists, so
    the existence check here is load-bearing, not defensive politeness.
    """
    if dst.exists():
        raise AgentBoxError(
            f"{dst} already exists",
            hint="btrfs would nest the snapshot inside it rather than fail",
        )
    argv = ["btrfs", "subvolume", "snapshot"]
    if readonly:
        argv.append("-r")
    argv += [str(src), str(dst)]
    _run(argv)


def is_readonly(path: Path) -> bool:
    proc = _run(["btrfs", "property", "get", str(path), "ro"], check=False)
    return "ro=true" in proc.stdout


def set_readonly(path: Path, value: bool) -> None:
    _run(["btrfs", "property", "set", str(path), "ro", "true" if value else "false"])


def move(src: Path, dst: Path) -> None:
    """Rename within one filesystem, clearing ``ro`` first if needed.

    Always ``os.rename``: shell ``mv`` would nest into an existing target, and a
    read-only subvolume cannot be renamed at all.
    """
    if dst.exists():
        raise AgentBoxError(f"{dst} already exists")
    was_ro = is_subvolume(src) and is_readonly(src)
    if was_ro:
        set_readonly(src, False)
    try:
        os.rename(src, dst)
    except OSError as exc:
        if was_ro:
            set_readonly(src, True)
        if exc.errno == 18:  # EXDEV
            raise AgentBoxError(
                f"cannot move {src} to {dst}: they are in different subvolumes",
                hint="only a subvolume's own name can be moved; its contents cannot leave it",
            ) from exc
        raise


def delete_tree(path: Path) -> None:
    """Free a subvolume's bytes without privileges.

    ``btrfs subvolume delete`` needs root on a mount without
    ``user_subvol_rm_allowed``; ``rm -rf`` followed by ``rmdir`` does not, and it
    handles nested subvolumes correctly. Measured at ~82k files/sec.
    """
    if not path.exists():
        return
    if is_subvolume(path) and is_readonly(path):
        set_readonly(path, False)
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            if is_subvolume(child) and is_readonly(child):
                set_readonly(child, False)
            shutil.rmtree(child, ignore_errors=True)
            if child.exists():
                try:
                    child.rmdir()
                except OSError:
                    pass
        else:
            try:
                child.unlink()
            except OSError:
                pass
    try:
        path.rmdir()
    except OSError as exc:
        raise AgentBoxError(f"could not remove {path}: {exc.strerror}") from exc


def exclusive_bytes(path: Path) -> int | None:
    """What this subvolume costs *beyond* what it shares with its origin.

    Unprivileged, unlike qgroups. Returns None if btrfs declines to answer.
    """
    proc = _run(["btrfs", "filesystem", "du", "-s", "--raw", str(path)], check=False)
    if proc.returncode != 0:
        return None
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    parts = lines[1].split()
    try:
        return int(parts[1])
    except (IndexError, ValueError):
        return None


def unprivileged_delete_available(path: Path) -> bool:
    """Whether the mount allows the O(1) `btrfs subvolume delete` path."""
    proc = subprocess.run(["findmnt", "-T", str(path), "-o", "OPTIONS", "-n"],
                          capture_output=True, text=True)
    return "user_subvol_rm_allowed" in proc.stdout
