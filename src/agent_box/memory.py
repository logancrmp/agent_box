"""Per-golden shared memory, wired up with a symlink (§3.12).

Every box made from a golden should accumulate one body of knowledge; a box is
disposable precisely so nothing valuable lives only inside it. Only ``memory/`` is
shared — transcripts stay per box, so what crosses between boxes is distilled
knowledge, not raw history.

The store lives under ~/.claude rather than $AB_ROOT because the bwrap namespace
mounts a tmpfs over $AB_ROOT: a store kept there would be invisible from inside the
box. ~/.claude is on the host bind and stays reachable.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from agent_box import config


def ensure_golden_store(golden: str) -> Path:
    store = config.golden_memory_dir(golden)
    store.mkdir(parents=True, exist_ok=True)
    return store


def link_box(box_name: str, golden: str) -> Path:
    """Point a box's Claude Code memory at its golden's shared store.

    Must run before the first session, because Claude Code would otherwise create a
    real directory at that path and the symlink would have nowhere to go.
    """
    store = ensure_golden_store(golden)
    project = config.claude_project_dir(config.box_path(box_name))
    project.mkdir(parents=True, exist_ok=True)
    link = project / "memory"

    if link.is_symlink():
        if Path(os.readlink(link)) == store:
            return link
        link.unlink()
    elif link.is_dir():
        # A session got there first. Keep what it wrote rather than discarding it.
        _merge_into(link, store)
        shutil.rmtree(link, ignore_errors=True)
    elif link.exists():
        link.unlink()

    link.symlink_to(store, target_is_directory=True)
    return link


def _merge_into(source: Path, store: Path) -> None:
    for item in source.iterdir():
        target = store / item.name
        if target.exists():
            target = store / f"{item.stem}-recovered{item.suffix}"
        try:
            shutil.move(str(item), str(target))
        except OSError:
            pass


def unlink_box(box_name: str) -> None:
    """Remove the symlink only — never recurse through it into the shared store."""
    link = config.claude_project_dir(config.box_path(box_name)) / "memory"
    if link.is_symlink():
        link.unlink()


def transcript_dir(box_name: str) -> Path:
    return config.claude_project_dir(config.box_path(box_name))


def store_size(golden: str) -> int:
    store = config.golden_memory_dir(golden)
    if not store.is_dir():
        return 0
    return sum(1 for p in store.iterdir() if p.suffix == ".md" and p.name != "MEMORY.md")
