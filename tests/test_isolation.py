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


def test_trust_seed_answers_the_dialog_for_the_box_path(golden):
    """A box is a directory Claude Code has never seen, so without this every single
    one opens on the trust dialog."""
    import json

    boxes.create("mine", "src")
    assert sandbox.trust_box("mine")

    data = json.loads(config.claude_config_file().read_text())
    entry = data["projects"][str(config.box_path("mine"))]
    assert entry["hasTrustDialogAccepted"] is True


def test_trust_seed_keeps_everything_else_in_the_config(golden):
    """The file is Claude Code's and holds its credentials — we add one key to it,
    we do not rewrite it."""
    import json

    boxes.create("mine", "src")
    path = config.claude_config_file()
    path.write_text(json.dumps({
        "oauthAccount": {"accountUuid": "keep-me"},
        "projects": {"/somewhere/else": {"hasTrustDialogAccepted": True}},
    }))

    assert sandbox.trust_box("mine")
    data = json.loads(path.read_text())
    assert data["oauthAccount"]["accountUuid"] == "keep-me"
    assert "/somewhere/else" in data["projects"]
    assert path.stat().st_mode & 0o777 == 0o600


def test_trust_seed_gives_up_rather_than_fighting_the_config_lock(golden):
    """proper-lockfile makes the lock *be* a directory; a live one means a session is
    mid-write, and the dialog is a smaller price than a clobbered config."""
    boxes.create("mine", "src")
    lock = Path(str(config.claude_config_file()) + ".lock")
    lock.mkdir()
    try:
        assert not sandbox.trust_box("mine")
    finally:
        lock.rmdir()


def test_ssh_config_include_is_inlined_where_it_stood(tmp_path):
    """An Include can sit inside a `Match` block and inherit it — Fedora pulls the
    system crypto policy into `Match final all` that way. Content spliced anywhere
    else would apply unconditionally instead."""
    crypto = tmp_path / "crypto.conf"
    crypto.write_text("Ciphers aes256-ctr\n")
    redhat = tmp_path / "50-redhat.conf"
    redhat.write_text(f"Match final all\n\tInclude {crypto}\n\tGSSAPIAuthentication yes\n")
    top = tmp_path / "ssh_config"
    top.write_text(f"Host *\nInclude {redhat}\n")

    text = "\n".join(sandbox._flatten_ssh_config(top))
    assert (text.index("Match final all")
            < text.index("Ciphers aes256-ctr")
            < text.index("GSSAPIAuthentication yes"))


def test_flattened_ssh_config_has_no_live_include_left(tmp_path):
    """Every surviving Include would be perm-checked against a root-owned file, which
    is the whole failure being fixed."""
    inner = tmp_path / "inner.conf"
    inner.write_text("Include /etc/nonexistent/*.conf\nCompression yes\n")
    top = tmp_path / "ssh_config"
    top.write_text(f"Include {inner}\n")

    lines = sandbox._flatten_ssh_config(top)
    assert "Compression yes" in lines
    assert all(line.lstrip().startswith("#") for line in lines if "nclude" in line)


def test_ssh_include_tolerates_globs_that_match_nothing(tmp_path):
    """Not an error to ssh, and not one here."""
    top = tmp_path / "ssh_config"
    top.write_text(f"Include {tmp_path}/nothing/*.conf\nBatchMode yes\n")
    assert "BatchMode yes" in sandbox._flatten_ssh_config(top)


def test_ssh_include_recursion_terminates(tmp_path):
    """A config that includes itself must hit the depth limit, not the stack."""
    top = tmp_path / "ssh_config"
    top.write_text(f"Include {top}\n")
    assert sandbox._flatten_ssh_config(top) is not None


def test_bwrap_binds_our_own_ssh_config_over_the_hosts(golden):
    """Root-owned files read as `nobody` inside the user namespace, and ssh refuses a
    config it cannot attribute to root or to you — so git over SSH died in every box
    before it reached authentication."""
    if not sandbox.SYSTEM_SSH_CONFIG.exists():
        pytest.skip("host has no /etc/ssh/ssh_config to flatten")
    boxes.create("mine", "src")
    assert sandbox.write_ssh_config() == config.ssh_config_file()

    argv = sandbox.bwrap_argv("mine", ["true"])
    at = argv.index(str(sandbox.SYSTEM_SSH_CONFIG))
    assert argv[at - 2] == "--ro-bind"
    assert argv[at - 1] == str(config.ssh_config_file())


def test_ssh_config_is_rewritten_only_when_the_host_changes(golden):
    """It is regenerated on every launch, so the write itself must be a no-op when
    nothing moved."""
    if not sandbox.SYSTEM_SSH_CONFIG.exists():
        pytest.skip("host has no /etc/ssh/ssh_config to flatten")
    path = sandbox.write_ssh_config()
    first = path.stat().st_mtime_ns
    assert sandbox.write_ssh_config() == path
    assert path.stat().st_mtime_ns == first
