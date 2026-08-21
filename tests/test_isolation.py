"""The two isolation layers, and the filesystem facts they rest on."""
import os
import subprocess
from pathlib import Path

import pytest

from agent_box import boxes, btrfs, config, goldens, memory, sandbox
from agent_box.errors import AgentBoxError


def test_deny_policy_enumerates_siblings_but_not_self(golden):
    """A glob covering the box's own path would block it from reading itself."""
    boxes.create("mine", "src")
    boxes.create("other", "src")
    rules = sandbox.deny_rules_for("mine")
    assert any("box_other" in r for r in rules)
    assert not any("box_mine" in r for r in rules)


def test_deny_policy_uses_edit_not_write(golden):
    """Claude Code ignores Write() for file permission checks; Edit() covers them."""
    boxes.create("mine", "src")
    rules = sandbox.deny_rules_for("mine")
    assert any(r.startswith("Edit(") for r in rules)
    assert not any(r.startswith("Write(") for r in rules)


def test_policy_regenerated_when_the_set_of_boxes_changes(golden):
    """Settings bind at launch, so every box's file must be correct for its next one."""
    import json
    boxes.create("first", "src")
    boxes.create("second", "src")
    policy = json.loads((config.box_state_dir("first") / "settings.json").read_text())
    assert any("box_second" in r for r in policy["permissions"]["deny"])

    boxes.delete("second")
    policy = json.loads((config.box_state_dir("first") / "settings.json").read_text())
    assert not any("box_second" in r for r in policy["permissions"]["deny"])


def test_every_path_given_to_claude_survives_the_tmpfs(golden):
    """A tmpfs replaces $AB_ROOT, so anything under state/ would vanish inside."""
    boxes.create("mine", "src")
    argv, _, _ = boxes.resume_argv("mine")
    bound = {argv[i + 2] for i, a in enumerate(argv) if a == "--ro-bind"}
    for flag in ("--settings", "--append-system-prompt-file"):
        value = argv[argv.index(flag) + 1]
        assert value in bound, f"{flag} points at {value}, which nothing binds in"


def test_bwrap_hides_goldens_and_siblings(golden):
    """The measured property the whole design leans on."""
    if not sandbox.have_bwrap():
        pytest.skip("bwrap not installed")
    boxes.create("mine", "src")
    boxes.create("other", "src")
    argv = sandbox.bwrap_argv("mine", ["/bin/sh", "-c", "ls /; ls " + str(config.root())])
    out = subprocess.run(argv, capture_output=True, text=True).stdout
    assert "boxes" in out          # our own box's parent is present
    assert "goldens" not in out    # absent, not merely denied
    assert "box_other" not in out


def test_git_stops_at_the_box_boundary(golden):
    """The ceiling is a property of the subvolume, not something we configure."""
    box = boxes.create("mine", "src")
    proc = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                          cwd=box.path, capture_output=True, text=True)
    assert proc.returncode != 0
    assert "filesystem boundary" in proc.stderr

    proc = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                          cwd=box.path / "repo", capture_output=True, text=True)
    assert proc.stdout.strip() == str(box.path / "repo")


def test_content_cannot_leave_a_golden(golden):
    """EXDEV: why golden item removal cannot be queued to the reaper."""
    with pytest.raises(AgentBoxError) as excinfo:
        btrfs.move(golden.path / "repo", config.trash_dir() / "repo")
    assert "different subvolumes" in str(excinfo.value)


def test_a_whole_golden_can_be_moved_to_trash(golden):
    """A golden's *name* lives in the root subvolume, exactly like a box's."""
    goldens.delete("src")
    assert (config.trash_dir() / "golden_src").is_dir()
