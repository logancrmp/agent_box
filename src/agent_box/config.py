"""Where the store lives, and how we find it.

$AB_ROOT is recorded in a file rather than an environment variable: a file cannot
be inherited stale by a long-lived shell, cannot be clobbered by one caller for
another, and can be read by the zsh completion function without spawning Python.
"""
from __future__ import annotations

import os
from pathlib import Path

from agent_box.errors import NotSetUp

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "agent_box"
ROOT_FILE = CONFIG_DIR / "root"

#: Sub-directories of $AB_ROOT that hold subvolumes. Plain directories themselves.
STATE_DIRS = ("goldens", "boxes", "archive", "trash", "overlay", "state")

BOX_PREFIX = "box_"
GOLDEN_PREFIX = "golden_"

#: Idle time after which `ls` marks a box stale and housekeeping offers to act (§3.11).
STALE_AFTER_DAYS = 14

#: How long between housekeeping prompts, regardless of how often ab runs.
HOUSEKEEPING_COOLDOWN_HOURS = 24

_override: Path | None = None


def set_root_override(path: Path | None) -> None:
    """Point this process at a specific store.

    Used by the detached reaper, which is handed its root explicitly rather than
    re-reading config that may have changed since it was spawned, and by the tests.
    """
    global _override
    _override = Path(path) if path is not None else None


def root(required: bool = True) -> Path:
    """The configured $AB_ROOT."""
    if _override is not None:
        return _override
    try:
        raw = ROOT_FILE.read_text().strip()
    except FileNotFoundError:
        if required:
            raise NotSetUp("agent_box has no store configured")
        return None  # type: ignore[return-value]
    path = Path(raw)
    if required and not path.is_dir():
        raise NotSetUp(f"configured store {path} does not exist")
    return path


def set_root(path: Path) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    ROOT_FILE.write_text(str(path) + "\n")


def is_configured() -> bool:
    return ROOT_FILE.exists()


def goldens_dir() -> Path:
    return root() / "goldens"


def boxes_dir() -> Path:
    return root() / "boxes"


def archive_dir() -> Path:
    return root() / "archive"


def trash_dir() -> Path:
    return root() / "trash"


def overlay_dir() -> Path:
    return root() / "overlay"


def state_dir() -> Path:
    return root() / "state"


def box_path(name: str, state: str = "open") -> Path:
    parent = {"open": boxes_dir(), "archived": archive_dir(), "deleting": trash_dir()}[state]
    return parent / (BOX_PREFIX + name)


def golden_path(name: str) -> Path:
    return goldens_dir() / (GOLDEN_PREFIX + name)


def box_state_dir(name: str) -> Path:
    return state_dir() / "boxes" / name


def golden_state_dir(name: str) -> Path:
    return state_dir() / "goldens" / name


def editor_script() -> Path:
    """The user's own editor script, kept out of the repo.

    Which editor to open is a personal, per-machine choice, so it is not shipped and
    not committed. It lives beside the root file, where a pipx install can find it.
    """
    return CONFIG_DIR / "editor"


def title_script() -> Path:
    """The user's own terminal-title script, kept out of the repo.

    Which escape sequence names a tab is a property of the terminal emulator, not of
    agent_box — and no single one works everywhere (§3.15). So the sequence is the
    user's to write, beside the editor script and for the same reason.
    """
    return CONFIG_DIR / "title"


def ssh_config_file() -> Path:
    """The flattened ssh_config bound over /etc/ssh/ssh_config inside a box (§2.4).

    One per store, not per box: it is a property of the host's ssh installation, and
    every box would generate the same bytes.
    """
    return state_dir() / "ssh_config"


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))


def claude_config_file() -> Path:
    """Claude Code's global config file — where per-directory trust is recorded.

    Resolved exactly the way Claude Code resolves it, because a guess here writes
    a real key into the wrong file: a `.config.json` inside the config directory
    wins if it exists, otherwise `.claude.json` under $CLAUDE_CONFIG_DIR, or under
    $HOME when that is unset. Note the fallback is $HOME and not `~/.claude` —
    the config file sits *beside* the config directory, not inside it.
    """
    packaged = claude_home() / ".config.json"
    if packaged.exists():
        return packaged
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home()) / ".claude.json"


def golden_memory_dir(name: str) -> Path:
    """The real memory store shared by every box made from this golden (§3.12)."""
    return claude_home() / "agent_box" / "goldens" / name / "memory"


def claude_project_dir(box_dir: Path) -> Path:
    """Where Claude Code keeps transcripts and memory for a working directory."""
    return claude_home() / "projects" / project_slug(box_dir)


def project_slug(path: Path) -> str:
    """Claude Code's slug for a working directory.

    Both '/' and '_' collapse to '-', so the transform is lossy — which is why name
    uniqueness is checked on the slug rather than the literal name (§3.13).
    """
    return str(path).replace("/", "-").replace("_", "-")
