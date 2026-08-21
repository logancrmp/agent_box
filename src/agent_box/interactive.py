"""Pickers and prompts. Every command with a required argument is interactive
when the argument is omitted.

Nothing here ever runs when stdout is not a TTY: scripts get a clean error instead
of a hung prompt.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import questionary
from prompt_toolkit.output.defaults import create_output

from agent_box import ui
from agent_box.errors import AgentBoxError

STYLE = questionary.Style([
    ("qmark", "fg:#0F6F63 bold"),
    ("question", "bold"),
    ("answer", "fg:#0F6F63 bold"),
    ("pointer", "fg:#0F6F63 bold"),
    ("highlighted", "fg:#0F6F63 bold"),
    ("selected", "fg:#0F6F63"),
])


def _output():
    """Render prompts to stderr, never stdout.

    `ab new` and `ab resume` are run inside `$(...)` by the shell function, which
    captures stdout. A prompt drawn there is invisible to the user and ends up
    *inside* the value the shell reads back — which is how a picker once became a
    box name. Everything a human looks at goes to stderr; stdout carries only the
    one machine value the command promises.
    """
    return create_output(stdout=sys.stderr)


def interactive_possible() -> bool:
    """stdout may legitimately be a pipe here; the terminal is stdin + stderr."""
    return sys.stdin.isatty() and sys.stderr.isatty()


def require_interactive(what: str) -> None:
    if not interactive_possible():
        raise AgentBoxError(f"{what} is required when not running interactively")


def select(message: str, choices: list[questionary.Choice] | list[str],
           default=None) -> str | None:
    require_interactive("a choice")
    return questionary.select(message, choices=choices, default=default,
                              style=STYLE, qmark="?", output=_output()).ask()


def text(message: str, default: str = "", validate=None) -> str | None:
    require_interactive("a value")
    return questionary.text(message, default=default, validate=validate,
                            style=STYLE, qmark="?", output=_output()).ask()


def confirm(message: str, default: bool = False) -> bool:
    if not interactive_possible():
        return default
    answer = questionary.confirm(message, default=default, style=STYLE, qmark="?",
                                 output=_output()).ask()
    return bool(answer)


def confirm_typed(message: str, expected: str) -> bool:
    """Confirmation that cannot be given by reflex — used where the only copy dies."""
    require_interactive("confirmation")
    answer = questionary.text(f"{message} (type {expected!r} to confirm)",
                              style=STYLE, qmark="?", output=_output()).ask()
    return answer == expected


# --- native file pickers -------------------------------------------------------
# Offered only when a display is present *and* the binary exists. Over SSH or
# headless the caller falls back to typing a path rather than hanging on a dialog
# that will never appear (§3.10).

def picker_available() -> bool:
    import os

    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    return bool(_picker_binary())


def _picker_binary() -> str | None:
    import os

    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "")
    order = ["kdialog", "zenity"] if "KDE" in desktop else ["zenity", "kdialog"]
    for name in order:
        if shutil.which(name):
            return name
    return None


def pick_paths(directory: bool = True) -> list[Path]:
    """Open the desktop's own file chooser. Returns [] if it fails or is cancelled."""
    binary = _picker_binary()
    if not binary:
        return []
    if binary == "kdialog":
        argv = ["kdialog", "--getexistingdirectory", str(Path.home())] if directory \
            else ["kdialog", "--getopenfilename", str(Path.home()), "--multiple", "--separate-output"]
    else:
        argv = ["zenity", "--file-selection"]
        if directory:
            argv.append("--directory")
        else:
            argv.append("--multiple")
            argv += ["--separator", "\n"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    return [Path(line.strip()) for line in proc.stdout.splitlines() if line.strip()]
