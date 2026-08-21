"""Both isolation layers: the bwrap namespace and the generated deny policy (§3.2).

They fail in opposite directions, so neither is redundant.

* bwrap makes siblings and goldens **absent**. That defeats a runtime-constructed
  Bash path, which a deny rule cannot, and it covers boxes created after a session
  started, because they simply do not exist in an already-built namespace.
* The deny policy protects a session launched by hand — ``cd`` into a box and run
  ``claude`` and there is no namespace at all. It is regenerated for every box on
  every create/delete/close/restore, because a settings file binds at launch and is
  never re-read (measured, §2.3).
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from agent_box import config, registry
from agent_box.errors import AgentBoxError

#: Where per-box files appear inside the namespace.
#:
#: They are bound onto the tmpfs that replaces $AB_ROOT rather than somewhere on the
#: host: bwrap has to create the mountpoint, and everything outside $AB_ROOT is the
#: real filesystem — /etc is not writable by the user, and a user-owned path like
#: $XDG_RUNTIME_DIR would leave an empty file behind on the host after every run.
#: On the tmpfs there is nothing to clean up and no permission to negotiate.
SETTINGS_BASENAME = ".ab-settings.json"
BOX_MD_BASENAME = ".ab-BOX.md"

#: Commands a box has no business running. Static — the namespace handles paths.
DENY_COMMANDS = [
    "Bash(agent_box:*)",
    "Bash(ab:*)",
    "Bash(btrfs:*)",
    "Bash(sudo:*)",
]


def have_bwrap() -> bool:
    return shutil.which("bwrap") is not None


def userns_available() -> bool:
    try:
        proc = subprocess.run(["bwrap", "--dev-bind", "/", "/", "--", "true"],
                              capture_output=True, timeout=10)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def deny_rules_for(box_name: str) -> list[str]:
    """Every path this box must not touch, enumerated.

    A glob covering the box's own path would block it from reading itself, so
    siblings are listed individually rather than matched by prefix (§3.4).
    """
    root = config.root()
    rules: list[str] = []

    def deny(path: Path) -> None:
        # '//' introduces an absolute path in Claude Code's rule syntax.
        rules.append(f"Read(//{path}/**)")
        rules.append(f"Edit(//{path}/**)")   # Write() is silently ignored; Edit covers all

    for directory in ("goldens", "archive", "state", "overlay", "trash"):
        deny(root / directory)

    own = config.box_path(box_name)
    for entity in registry.scan():
        if entity.is_box and entity.path == own:
            continue
        if entity.path.parent == config.boxes_dir():
            deny(entity.path)

    return rules + DENY_COMMANDS


def settings_for(box_name: str) -> dict:
    return {"permissions": {"deny": deny_rules_for(box_name)}}


def write_settings(box_name: str) -> Path:
    path = config.box_state_dir(box_name) / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(settings_for(box_name), indent=2) + "\n")
    tmp.replace(path)
    return path


def regenerate_all() -> int:
    """Rewrite every box's policy. Called whenever the set of boxes changes.

    Cheap — a few hundred bytes each — and it keeps every box correct from its next
    launch. It cannot affect a session already running; that is bwrap's job.
    """
    count = 0
    for entity in registry.boxes(states=("open",)):
        write_settings(entity.name)
        count += 1
    return count


def bwrap_argv(box_name: str, inner: list[str]) -> list[str]:
    """Wrap a command so it can see its own box and nothing else of ours.

    A tmpfs over $AB_ROOT hides every sibling, golden and state file; the box is
    bound back in writable, and the shared CLAUDE.md and this box's policy are bound
    back in read-only. Everything outside $AB_ROOT is untouched, so toolchains,
    $HOME and the network work normally.
    """
    root = config.root()
    box_dir = config.box_path(box_name)
    overlay_md = config.overlay_dir() / "CLAUDE.md"
    settings = config.box_state_dir(box_name) / "settings.json"

    argv = [
        "bwrap",
        "--dev-bind", "/", "/",
        "--tmpfs", str(root),
        "--bind", str(box_dir), str(box_dir),
    ]
    if overlay_md.exists():
        argv += ["--ro-bind", str(overlay_md), str(root / "CLAUDE.md")]
    if settings.exists():
        argv += ["--ro-bind", str(settings), str(root / SETTINGS_BASENAME)]
    box_md = config.box_state_dir(box_name) / "BOX.md"
    if box_md.exists():
        argv += ["--ro-bind", str(box_md), str(root / BOX_MD_BASENAME)]
    argv += ["--chdir", str(box_dir), "--"]
    return argv + inner


def transcript_path(box_name: str, session_id: str) -> Path:
    """Where Claude Code keeps this box's conversation."""
    return config.claude_project_dir(config.box_path(box_name)) / f"{session_id}.jsonl"


def session_exists(box_name: str, session_id: str) -> bool:
    """Whether the session has been started before.

    `--session-id` *creates* a session and fails with "already in use" if one has
    that id; `--resume` reattaches to it. So the flag depends on whether the
    conversation exists, and the transcript on disk is the honest answer — the same
    principle as the name registry: ask the filesystem, don't keep a second record.
    """
    path = transcript_path(box_name, session_id)
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def claude_argv(box_name: str, session_id: str, extra: list[str] | None = None) -> list[str]:
    """The argv for a box's session, bypass mode already on.

    Bypass is the point of a box: the namespace is the boundary, so prompting inside
    one only asks the user to re-approve what bwrap has already contained. It is
    passed here rather than left to the user's shell because we `execvpe` the binary
    directly — a `claude` alias in an rc file never gets a chance to run. Note
    `--dangerously-skip-permissions` (bypass *on*), not
    `--allow-dangerously-skip-permissions` (bypass merely *available*).

    The deny policy survives this: bypass does not defeat `deny` rules (§2.3), so the
    second layer stays in place under the first.
    """
    root = config.root()
    if session_exists(box_name, session_id):
        session_flag = ["--resume", session_id]
    else:
        session_flag = ["--session-id", session_id]
    argv = [
        "claude",
        *session_flag,
        "--dangerously-skip-permissions",
        "--name", box_name,
        "--settings", str(root / SETTINGS_BASENAME),
        "--append-system-prompt-file", str(root / BOX_MD_BASENAME),
    ]
    return argv + list(extra or [])


def box_env(box_name: str) -> dict[str, str]:
    """Environment for the launched session.

    GIT_CEILING_DIRECTORIES is belt and braces: the subvolume boundary already stops
    git, but libgit2 and gitoxide draw the line differently.
    """
    import os

    env = dict(os.environ)
    env["GIT_CEILING_DIRECTORIES"] = str(config.root())
    env["AGENT_BOX"] = box_name
    return env


def require_sandbox() -> None:
    if not have_bwrap():
        raise AgentBoxError(
            "bubblewrap (bwrap) is not installed",
            hint="agent_box will not run sessions without it — install bubblewrap",
        )
