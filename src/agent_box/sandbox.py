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

import contextlib
import json
import os
import re
import shutil
import subprocess
import time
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

#: How long to wait for Claude Code's config lock before giving up on the trust seed.
#: Short on purpose — this runs on the path to `execvpe`, and a config write is
#: sub-millisecond, so anything still holding after a second of retries is not a
#: queue we should be standing in front of a session launch for.
TRUST_LOCK_TIMEOUT = 1.0

#: Age at which that lock is treated as abandoned. proper-lockfile, which is what
#: Claude Code holds it with, refreshes the directory's mtime every few seconds while
#: it lives; one that has stopped being touched has no owner left to wait for.
TRUST_LOCK_STALE = 30.0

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
    """Only the command denies.

    The path rules from deny_rules_for() are not emitted: bwrap already makes every
    path they name absent, and a Read() deny rule makes Claude Code prompt on any
    `cd && grep` under bypass mode, which defeated the point of bypass.
    """
    return {"permissions": {"deny": list(DENY_COMMANDS)}}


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
    # Ours, so ssh will read it; the host's is root-owned, which inside the namespace
    # means owned by nobody, which ssh refuses (§2.4). Bound at its real path rather
    # than passed with -F, because the *system* config is read unconditionally and no
    # flag skips it.
    ssh_config = config.ssh_config_file()
    if ssh_config.exists():
        argv += ["--ro-bind", str(ssh_config), str(SYSTEM_SSH_CONFIG)]
    argv += ["--chdir", str(box_dir), "--"]
    return argv + inner


# --- ssh inside a box ----------------------------------------------------------

#: The host's ssh configuration, and the directory relative includes resolve against.
SYSTEM_SSH_DIR = Path("/etc/ssh")
SYSTEM_SSH_CONFIG = SYSTEM_SSH_DIR / "ssh_config"

#: How deep an Include chain is followed. OpenSSH's own limit is 16.
SSH_INCLUDE_MAX_DEPTH = 16

#: `Include <glob>` / `Include=<glob>`. Keywords are case-insensitive and may be
#: separated from their argument by whitespace or '='.
_SSH_INCLUDE = re.compile(r"^\s*include(?:\s*=\s*|\s+)(\S.*)$", re.IGNORECASE)


def _ssh_include_targets(patterns: str) -> list[Path]:
    """The files one Include directive names, in the order ssh would read them."""
    import glob as globlib
    import shlex

    found: list[Path] = []
    try:
        words = shlex.split(patterns)
    except ValueError:
        return []                       # unbalanced quoting; ssh would reject it too
    for word in words:
        target = Path(word).expanduser()
        # "Files without absolute paths are assumed to be in /etc/ssh if included
        # from the system configuration file."
        if not target.is_absolute():
            target = SYSTEM_SSH_DIR / target
        # A glob that matches nothing is not an error to ssh, and is not one here.
        found += [Path(hit) for hit in sorted(globlib.glob(str(target)))]
    return found


def _flatten_ssh_config(path: Path, depth: int = 0) -> list[str]:
    """`path`'s lines with every Include replaced by the text it pulls in.

    Inlined at the directive's own position rather than mirrored as separate files,
    because an Include may sit inside a `Match` block and inherit its context —
    Fedora's `50-redhat.conf` pulls the system crypto policy into `Match final all`,
    and content spliced anywhere else would apply unconditionally instead.
    Indentation is not re-flowed: ssh_config has no significant whitespace, and
    leaving the lines byte-identical keeps the generated file diffable against the
    originals.
    """
    if depth > SSH_INCLUDE_MAX_DEPTH:
        return []
    try:
        raw = path.read_text(errors="replace")
    except OSError:
        return []                       # ssh skips an unreadable include; so do we

    lines: list[str] = []
    for line in raw.splitlines():
        match = _SSH_INCLUDE.match(line)
        if not match:
            lines.append(line)
            continue
        lines.append(f"# agent_box inlined: {line.strip()}")
        for target in _ssh_include_targets(match.group(1)):
            lines += _flatten_ssh_config(target, depth + 1)
    return lines


def write_ssh_config() -> Path | None:
    """Rebuild the flattened ssh_config, or None if the host has none to flatten.

    Regenerated on every launch rather than cached against mtimes: it is two small
    reads, and a package update that rewrites the host's ssh config must not leave a
    box on a stale copy. The write is skipped when the bytes are unchanged, so the
    common case does not touch the filesystem at all.
    """
    if not SYSTEM_SSH_CONFIG.exists():
        return None
    body = "\n".join([
        "# Generated by agent_box. Do not edit — rewritten on every session launch.",
        "#",
        "# This is the host's /etc/ssh/ssh_config with every Include flattened into",
        "# it, owned by you rather than by root. See DESIGN.md §2.4 for why.",
        "",
        *_flatten_ssh_config(SYSTEM_SSH_CONFIG),
    ]) + "\n"

    path = config.ssh_config_file()
    try:
        if path.read_text() == body:
            return path
    except OSError:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(body)
        tmp.replace(path)
    except OSError:
        return None                     # a box without it is a box as it was before
    return path


# --- the trust dialog ----------------------------------------------------------

@contextlib.contextmanager
def _claude_config_lock(path: Path):
    """Take the same lock Claude Code takes on its own config.

    proper-lockfile, which Claude Code uses, makes the lock *be* a directory named
    `<file>.lock` — so `mkdir` is the whole mutex, and holding it the same way is
    what stops a concurrent session's write from landing on top of ours.
    """
    lock = Path(str(path) + ".lock")
    deadline = time.monotonic() + TRUST_LOCK_TIMEOUT
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            try:
                stale = time.time() - lock.stat().st_mtime > TRUST_LOCK_STALE
            except OSError:
                continue                    # it went away underneath us; try again
            if stale:
                with contextlib.suppress(OSError):
                    lock.rmdir()
                continue
            if time.monotonic() > deadline:
                raise TimeoutError(str(lock))
            time.sleep(0.05)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            lock.rmdir()


def trust_box(box_name: str) -> bool:
    """Answer Claude Code's trust dialog for a box before it can be asked.

    Every box is a directory Claude Code has never seen, so the first session in one
    opens on "do you trust the files in this folder?" — a question already answered
    by the golden it was snapshotted from, and asked again for every box made since.
    Claude Code names the way to pre-answer it in its own error text: set
    `projects[<dir>].hasTrustDialogAccepted` in the global config.

    Best effort, and deliberately so. The file is Claude Code's, holds its
    credentials, and other sessions write it while we are here: we rewrite it under
    its lock through a temp file at the same 0600, and any failure just leaves the
    dialog to be answered by hand once, which is where it was before.
    """
    path = config.claude_config_file()
    key = str(config.box_path(box_name))
    try:
        with _claude_config_lock(path):
            try:
                data = json.loads(path.read_text())
            except FileNotFoundError:
                data = {}
            except (OSError, ValueError):
                return False        # a config we cannot parse is not ours to repair
            if not isinstance(data, dict):
                return False
            projects = data.setdefault("projects", {})
            if not isinstance(projects, dict):
                return False
            entry = projects.setdefault(key, {})
            if not isinstance(entry, dict):
                return False
            if entry.get("hasTrustDialogAccepted") is True:
                return True
            entry["hasTrustDialogAccepted"] = True

            # 0600 at creation, not after: the config carries Claude Code's
            # credentials, and a chmod that follows the write leaves a window where
            # the umask decides who could read them.
            tmp = path.with_name(path.name + ".ab-tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(json.dumps(data, indent=2) + "\n")
            tmp.replace(path)
            return True
    except (OSError, TimeoutError):
        return False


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
