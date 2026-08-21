"""Test fixtures.

Every test runs against a real btrfs store, because the interesting behaviour here
*is* the filesystem behaviour — a mocked one would test nothing worth testing.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from agent_box import btrfs, config

#: Somewhere on btrfs that is not the user's real store.
TEST_BASE = Path(os.environ.get("AGENT_BOX_TEST_BASE", "/mnt/storage"))


def _nuke(path: Path) -> None:
    """Remove a whole test store, read-only subvolumes included."""
    if not path.exists():
        return
    for current, dirs, _ in os.walk(path):
        for name in dirs:
            target = Path(current) / name
            if btrfs.is_subvolume(target) and btrfs.is_readonly(target):
                btrfs.set_readonly(target, False)
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():                       # a subvolume root needs rmdir, not rmtree
        try:
            path.rmdir()
        except OSError:
            pass


@pytest.fixture
def store(tmp_path_factory, monkeypatch):
    """A fresh $AB_ROOT on real btrfs, torn down afterwards."""
    if not btrfs.is_btrfs(TEST_BASE):
        pytest.skip(f"{TEST_BASE} is not btrfs")
    root = TEST_BASE / f"abtest-{os.getpid()}-{tmp_path_factory.mktemp('x').name}"
    _nuke(root)

    from agent_box import setup as setup_mod

    setup_mod.create_store(root)
    config.set_root_override(root)

    # Keep memory and transcripts out of the real ~/.claude.
    fake_claude = tmp_path_factory.mktemp("claude")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_claude))

    yield root

    config.set_root_override(None)  # type: ignore[arg-type]
    _nuke(root)


@pytest.fixture
def golden(store):
    from agent_box import goldens

    obj = goldens.create("src")
    (obj.path / "notes.md").write_text("hello\n")
    repo = obj.path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-qm", "init"], check=True, capture_output=True)
    return goldens.load("src")
