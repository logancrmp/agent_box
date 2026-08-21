"""setup, doctor and update.

agent_box never invokes sudo and never asks for it (§3.0). Anything that would need
privilege is either designed around or mentioned once, as information.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from agent_box import btrfs, config, registry, sandbox
from agent_box.errors import AgentBoxError

ZSHRC_BEGIN = "# >>> agent_box >>>"
ZSHRC_END = "# <<< agent_box <<<"

SHELL_DIR = Path(__file__).parent / "shell"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fatal: bool = False


def candidate_roots() -> list[Path]:
    """Btrfs locations worth suggesting, best first.

    A separate physical device is preferred: it keeps a runaway box from filling the
    disk the system runs on, which is the one thing a loop image would have bought.
    """
    seen: list[Path] = []
    for base in (Path("/mnt/storage"), Path.home(), Path("/var/lib")):
        if base.is_dir() and btrfs.is_btrfs(base) and os.access(base, os.W_OK):
            seen.append(base / "agent_box")
    return seen


def create_store(path: Path) -> None:
    if path.exists():
        raise AgentBoxError(f"{path} already exists")
    if not btrfs.is_btrfs(path.parent):
        raise AgentBoxError(f"{path.parent} is not btrfs",
                          hint="agent_box needs btrfs for snapshots")
    btrfs.create_subvolume(path)
    # The parent may be world-writable; the store holds working copies of everything
    # the user is developing and should not inherit that.
    path.chmod(0o700)
    for sub in config.STATE_DIRS:
        (path / sub).mkdir(exist_ok=True)
    (path / "state" / "boxes").mkdir(parents=True, exist_ok=True)
    (path / "state" / "goldens").mkdir(parents=True, exist_ok=True)
    (path / "state" / "queue").mkdir(parents=True, exist_ok=True)
    overlay = path / "overlay" / "CLAUDE.md"
    if not overlay.exists():
        overlay.write_text(OVERLAY_TEMPLATE)


OVERLAY_TEMPLATE = """# agent_box

You are working inside a agent_box *box*: a disposable btrfs snapshot of a curated
`golden` directory tree.

- Your working directory is the whole of your world. Other boxes, the goldens, and
  agent_box's own state are not present in your filesystem namespace.
- Do not try to reach outside it. There is nothing there to find, and the attempt
  only costs you a turn.
- The box is disposable; anything worth keeping belongs in a commit, a push, or in
  memory — which is shared with every other box made from the same golden.
"""


EDITOR_TEMPLATE = """#!/bin/sh
# agent_box editor script — yours to change, never committed.
#
# `ab edit <box>` runs this with the box's directory as $1. Swap the command below
# for whatever you use; anything that takes a directory works.
#
#   code -n "$1"          # VS Code, new window
#   nvim "$1"             # terminal editor
#   xdg-open "$1"         # file manager

exec subl -n "$1"
"""


def ensure_editor_script() -> tuple[Path, bool]:
    """Return the editor script, creating a default one the first time."""
    path = config.editor_script()
    if path.exists():
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EDITOR_TEMPLATE)
    path.chmod(0o755)
    return path, True


TITLE_TEMPLATE = """#!/bin/sh
# agent_box title script — yours to change, never committed.
#
# Run with the box name as $1 and the box directory as $2 just before a session
# starts, and again with no arguments once it exits, to put the title back. Write to
# stderr: that is the terminal even when agent_box's stdout is being captured, and
# stdout here goes to /dev/null for exactly that reason.
#
# Konsole never shows the OSC 0 title an application sets. Its tab is drawn from the
# profile's own *tab title format* — "%d : %n", directory and program — and an
# application's own title is only the %w token, which that format does not use. So
# the format itself is what has to be replaced. %d is no use inside a box: bwrap's
# working directory, read from outside the namespace, comes back as the box's parent,
# which is why every tab read "boxes : bwrap". The name goes in literally instead.

if [ -n "$KONSOLE_VERSION" ]; then
    # konsoleprofile's escape. Its argument is a *format*, so the reset is whatever
    # your profile's own format is; "%d : %n" is Konsole's default.
    if [ -n "$1" ]; then title="boxes : $1"; else title='%d : %n'; fi
    printf '\\033]50;tabtitle=%s\\007' "$title" >&2
else
    # OSC 0 — window and icon title, understood by most other terminals.
    printf '\\033]0;%s\\007' "${1:-${PWD##*/}}" >&2
fi
"""


def ensure_title_script() -> tuple[Path, bool]:
    """Return the title script, creating a default one the first time."""
    path = config.title_script()
    if path.exists():
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TITLE_TEMPLATE)
    path.chmod(0o755)
    return path, True


def shell_hook(shell: str = "zsh") -> str:
    """Everything the rc file needs: the `ab` function and its completion.

    The completion is emitted inline rather than installed as a file in
    site-functions. That directory is not on the default `fpath` on every system —
    it is not on Fedora's — so `compdef` would register a function zsh could never
    autoload, and the first Tab press failed with "function definition file not
    found". Inlining removes the fpath question, and with it the possibility of a
    stale copy disagreeing with the installed version.
    """
    source = SHELL_DIR / f"ab.{shell}"
    if not source.exists():
        raise AgentBoxError(f"no shell integration for {shell!r}")
    completion = (SHELL_DIR / "_agent_box").read_text()
    return f"{source.read_text()}\n{completion}\n{COMPDEF_SNIPPET}"


#: Registering a completion name that does not resolve is worse than having no
#: completion: zsh answers every Tab with "command not found: _agent_box" and the user
#: has no idea why. So only register what is actually defined, and if the rc file
#: runs this before compinit, wait for the first prompt rather than giving up.
COMPDEF_SNIPPET = """
if (( $+functions[_agent_box] )); then
  if (( $+functions[compdef] )); then
    compdef _agent_box ab agent_box
  else
    _agent_box_register() {
      (( $+functions[compdef] )) || return
      compdef _agent_box ab agent_box
      add-zsh-hook -d precmd _agent_box_register
      unfunction _agent_box_register
    }
    autoload -Uz add-zsh-hook && add-zsh-hook precmd _agent_box_register
  fi
fi
"""


def completion_file(shell: str = "zsh") -> str:
    """The completion as a standalone autoloadable file, for anyone who wants one."""
    if shell != "zsh":
        raise AgentBoxError(f"no completions for {shell!r}")
    return ("#compdef agent_box ab\n"
            + (SHELL_DIR / "_agent_box").read_text()
            + '\n_agent_box "$@"\n')


def install_zshrc(rc: Path | None = None) -> tuple[bool, str]:
    """Add (or refresh) the marker-delimited block in ~/.zshrc. Idempotent."""
    rc = rc or Path.home() / ".zshrc"
    # Parsed with aliases off: zsh expands aliases at function-definition time, so a
    # user's `alias cd=...` would otherwise be compiled into the function body.
    block = (
        f"{ZSHRC_BEGIN}\n"
        '() { emulate -L zsh -o no_aliases; eval "$(agent_box shell-init zsh)" }\n'
        f"{ZSHRC_END}\n"
    )
    existing = rc.read_text() if rc.exists() else ""
    if ZSHRC_BEGIN in existing:
        start = existing.index(ZSHRC_BEGIN)
        end = existing.index(ZSHRC_END) + len(ZSHRC_END) + 1
        if existing[start:end] == block:
            return False, "already installed"
        rc.write_text(existing[:start] + block + existing[end:])
        return True, "refreshed"
    prefix = existing if existing.endswith("\n") or not existing else existing + "\n"
    rc.write_text(prefix + "\n" + block)
    return True, "installed"


def legacy_completion_file() -> Path:
    """Where older versions copied the completion. Removed on sight (see shell_hook)."""
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    return base / "zsh/site-functions/_agent_box"


def claude_md_on_path(root: Path) -> list[Path]:
    """Every CLAUDE.md between / and $AB_ROOT — each one reaches into every box."""
    found = []
    current = root
    while True:
        candidate = current / "CLAUDE.md"
        if candidate.is_file():
            found.append(candidate)
        if current == current.parent:
            break
        current = current.parent
    home_md = config.claude_home() / "CLAUDE.md"
    if home_md.is_file():
        found.append(home_md)
    return found


def run_checks() -> list[Check]:
    from agent_box import version_line

    checks: list[Check] = [Check("version", True, version_line())]
    checks.append(Check("btrfs-progs", btrfs.have_btrfs(),
                        shutil.which("btrfs") or "not found", fatal=True))
    checks.append(Check("bubblewrap", sandbox.have_bwrap(),
                        shutil.which("bwrap") or "not found", fatal=True))
    checks.append(Check("user namespaces", sandbox.userns_available(),
                        "unprivileged bwrap works" if sandbox.userns_available()
                        else "bwrap cannot create a namespace", fatal=True))
    claude = shutil.which("claude")
    checks.append(Check("claude", bool(claude), claude or "not on $PATH", fatal=True))

    if not config.is_configured():
        checks.append(Check("store", False, "not configured — run `ab setup`", fatal=True))
        return checks

    root = config.root(required=False)
    exists = root is not None and root.is_dir()
    checks.append(Check("store", exists, str(root) if exists else f"{root} missing", fatal=True))
    if not exists:
        return checks

    checks.append(Check("store is a subvolume", btrfs.is_subvolume(root), str(root)))
    fast = btrfs.unprivileged_delete_available(root)
    checks.append(Check(
        "delete path",
        True,
        "btrfs subvolume delete (fast)" if fast else
        "rm -rf in the reaper — adding user_subvol_rm_allowed to this mount would "
        "make it O(1), but nothing depends on it",
    ))

    stray = claude_md_on_path(root)
    checks.append(Check(
        "CLAUDE.md reaching every box",
        True,
        ", ".join(str(p) for p in stray) if stray else "none besides the overlay",
    ))

    orphan_state, orphan_dirs = reconcile()
    checks.append(Check("metadata consistent", not (orphan_state or orphan_dirs),
                        f"{len(orphan_state)} stale, {len(orphan_dirs)} unannotated"
                        if (orphan_state or orphan_dirs) else "in sync"))

    rc = Path.home() / ".zshrc"
    installed = rc.exists() and ZSHRC_BEGIN in rc.read_text()
    checks.append(Check("zsh hook", installed,
                        "installed in ~/.zshrc" if installed else "not installed"))
    editor = config.editor_script()
    checks.append(Check(
        "editor script",
        True,
        str(editor) if editor.exists() else "not created yet — `ab edit` writes one",
    ))
    title = config.title_script()
    checks.append(Check(
        "title script",
        True,
        str(title) if title.exists() else "not created yet — `ab resume` writes one",
    ))

    stale = legacy_completion_file()
    checks.append(Check(
        "completions",
        not stale.exists(),
        "inlined by the shell hook" if not stale.exists()
        else f"a stale copy at {stale} may shadow it — `ab doctor --fix` removes it",
    ))
    return checks


def reconcile() -> tuple[list[str], list[str]]:
    """Compare state/ against the subvolumes that actually exist.

    A metadata directory with no subvolume is stale; a subvolume with no metadata is
    a real box whose annotations are missing. The filesystem always wins.
    """
    live_boxes = {e.name for e in registry.boxes()}
    live_goldens = {g.name for g in registry.goldens()}
    stale, unannotated = [], []

    for kind, live in (("boxes", live_boxes), ("goldens", live_goldens)):
        base = config.state_dir() / kind
        if base.is_dir():
            for entry in base.iterdir():
                if entry.is_dir() and entry.name not in live:
                    stale.append(f"{kind}/{entry.name}")
    for name in live_boxes:
        if not (config.box_state_dir(name) / "meta.toml").exists():
            unannotated.append(f"boxes/{name}")
    for name in live_goldens:
        if not (config.golden_state_dir(name) / "meta.toml").exists():
            unannotated.append(f"goldens/{name}")
    return stale, unannotated


def fix() -> list[str]:
    """Repair everything reconcile() can repair, without deleting real data."""
    import time

    from agent_box import memory, meta

    actions: list[str] = []
    stale, unannotated = reconcile()

    for item in stale:
        kind, name = item.split("/", 1)
        path = config.state_dir() / kind / name
        shutil.rmtree(path, ignore_errors=True)
        actions.append(f"removed stale metadata {item}")

    for item in unannotated:
        kind, name = item.split("/", 1)
        if kind == "boxes":
            meta.write(config.box_state_dir(name) / "meta.toml",
                       {**meta.BOX_DEFAULTS, "created_at": int(time.time())})
        else:
            meta.write(config.golden_state_dir(name) / "meta.toml",
                       {**meta.GOLDEN_DEFAULTS, "created_at": int(time.time())})
        actions.append(f"wrote default metadata for {item}")

    for golden in registry.goldens():
        memory.ensure_golden_store(golden.name)
    from agent_box import boxes as boxes_mod

    for box in boxes_mod.all_boxes(states=("open",)):
        if box.golden:
            memory.link_box(box.name, box.golden)
    actions.append("memory stores and symlinks verified")

    count = sandbox.regenerate_all()
    actions.append(f"regenerated {count} deny policies")

    stale = legacy_completion_file()
    if stale.exists():
        stale.unlink()
        actions.append(f"removed stale completion copy at {stale}")
    return actions


def upgrade() -> tuple[bool, str]:
    """Install over the venv from the source pipx recorded. No schema migrations exist.

    `pipx upgrade`, not `pipx reinstall` or `pipx install --force`:

    * `reinstall` **deletes the venv while this process is running out of it**. That
      is survivable for code already imported, but not for anything imported later:
      rich loads its unicode tables on the first render, so `ab update`'s spinner
      died on its opening tick with ModuleNotFoundError and left one frozen frame up
      for the whole download. Every lazy import in the process is a landmine for as
      long as the rebuild takes.
    * `install --force` fails outright when pipx uses the uv backend — uv refuses to
      reuse a virtualenv it did not create in this session, and pipx refuses to
      delete one it did not create either, so neither side gives way.

    `upgrade` installs over the existing venv, so nothing this process depends on
    goes missing mid-flight.

    It was previously avoided on the grounds that it compares version strings and
    would no-op on an unchanged one. Two things have since made that wrong: the
    version now carries the commit (`0.1.0+g<hash>`), so it changes with every
    commit; and pip refetches a direct URL requirement regardless — measured moving
    an install from `+ge16c86f6` to `+gd46ec71c`, where the *newer* commit's hash
    sorts lower, so not even adverse ordering makes it skip.
    """
    if not shutil.which("pipx"):
        return False, "pipx not found — reinstall however you installed it"
    proc = subprocess.run(["pipx", "upgrade", "agent-box"], capture_output=True, text=True)
    output = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0:
        tail = output.splitlines()[-1] if output else "upgrade failed"
        return False, tail
    return True, ""


def installed_version() -> tuple[str, str]:
    """(version, date) of the copy on `$PATH`, asked of the binary itself.

    Read by running the entry point rather than importing, because after an update
    this process still holds the old module in memory — the point is to report what
    is on disk now, not what we started as.
    """
    exe = shutil.which("agent_box")
    text = ""
    if exe:
        try:
            proc = subprocess.run([exe, "--version"], capture_output=True, text=True,
                                  timeout=60)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            text = proc.stdout.strip()
            text = text.split("version ", 1)[1] if "version " in text else text
    if not text:
        from agent_box import version_line

        text = version_line()
    version, _, date = text.partition(" (")
    return version.strip(), date.rstrip(")").strip()


