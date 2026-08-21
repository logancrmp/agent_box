"""agent_box — parallel, isolated agentic workspaces backed by btrfs snapshots."""
from __future__ import annotations

import subprocess
from pathlib import Path

#: The release series. The commit is appended to it, never replaces it.
BASE_VERSION = "0.1.0"


def _live_commit() -> tuple[str, str]:
    """HEAD of the checkout this package is running from, if it is one.

    An editable install points at a working tree, where the build-time stamp goes
    stale the moment anything is committed. Asking git is the only answer that stays
    true — the same reason the name registry reads the filesystem rather than a
    cached copy of it.
    """
    root = Path(__file__).resolve().parent.parent.parent
    if not (root / ".git").exists():
        return "", ""

    def git(*args: str) -> str:
        try:
            proc = subprocess.run(["git", "-C", str(root), *args],
                                  capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return proc.stdout.strip() if proc.returncode == 0 else ""

    commit = git("rev-parse", "--short=8", "HEAD")
    if not commit:
        return "", ""
    # Tracked changes only, as `git describe --dirty` does. Build tooling drops
    # files into its checkout — uv leaves a `.ok` marker in the tree it clones into
    # — and an untracked stray must not make a released build look modified.
    if git("status", "--porcelain", "--untracked-files=no"):
        commit += ".dirty"
    return commit, git("log", "-1", "--format=%cs")


def _stamped_commit() -> tuple[str, str]:
    """What the wheel was built from, written by the build hook."""
    try:
        from agent_box import _build_info
    except ImportError:
        return "", ""
    return getattr(_build_info, "COMMIT", ""), getattr(_build_info, "COMMIT_DATE", "")


COMMIT, COMMIT_DATE = _live_commit() or ("", "")
if not COMMIT:
    COMMIT, COMMIT_DATE = _stamped_commit()

__version__ = f"{BASE_VERSION}+g{COMMIT}" if COMMIT else BASE_VERSION


def version_line() -> str:
    """Version as a human reads it, with the commit date when we know it."""
    if COMMIT and COMMIT_DATE:
        return f"{__version__} ({COMMIT_DATE})"
    return __version__
