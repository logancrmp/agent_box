"""The terminal tab is named by the user's own title script (§3.15).

Konsole draws its tab from the profile's tab title format and ignores the OSC 0 title
an application sets, so there is no one escape sequence agent_box could write. The
sequence is the user's, in a script; what is tested here is the contract around it.
"""
from __future__ import annotations

import stat
import subprocess
import sys
from pathlib import Path

from agent_box import config, setup, ui


class _FakeStderr:
    """Enough of a stream for the isatty() check; ui writes escapes through the script."""

    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        pass


def test_default_script_is_created_once_and_is_executable(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "title_script", lambda: tmp_path / "cfg" / "title")

    path, created = setup.ensure_title_script()
    assert created and path.exists()
    assert path.stat().st_mode & stat.S_IXUSR

    path.write_text("#!/bin/sh\n: mine\n")
    again, created_again = setup.ensure_title_script()
    assert not created_again
    assert "mine" in again.read_text(), "an existing script must never be overwritten"


def _run(script: Path, args: list[str], konsole: bool) -> str:
    env = {"PATH": "/usr/bin:/bin", "PWD": "/somewhere/box_work"}
    if konsole:
        env["KONSOLE_VERSION"] = "260403"
    proc = subprocess.run([str(script), *args], capture_output=True, env=env, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "", "the title belongs on stderr; stdout is a machine value"
    return proc.stderr


def test_default_script_replaces_konsoles_format_and_puts_it_back(monkeypatch, tmp_path):
    """OSC 0 is invisible in Konsole — only the tab title format shows (§3.15)."""
    monkeypatch.setattr(config, "title_script", lambda: tmp_path / "title")
    script, _ = setup.ensure_title_script()

    named = _run(script, ["work", "/mnt/boxes/box_work"], konsole=True)
    assert named == "\033]50;tabtitle=boxes : work\007"

    reset = _run(script, [], konsole=True)
    assert reset == "\033]50;tabtitle=%d : %n\007", "no argument means put the tab back"


def test_default_script_falls_back_to_osc_0_elsewhere(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "title_script", lambda: tmp_path / "title")
    script, _ = setup.ensure_title_script()

    assert _run(script, ["work", "/mnt/boxes/box_work"], konsole=False) == \
        "\033]0;work\007"


def test_script_receives_the_name_then_the_directory(monkeypatch, tmp_path):
    """The contract is two arguments, in that order."""
    script = tmp_path / "title"
    record = tmp_path / "argv.txt"
    script.write_text(f'#!/bin/sh\nprintf "%s|%s" "$1" "$2" > {record}\n')
    script.chmod(0o755)
    monkeypatch.setattr(config, "title_script", lambda: script)
    monkeypatch.setattr(sys, "stderr", _FakeStderr(tty=True))

    ui.set_terminal_title("work", Path("/mnt/boxes/box_work"))
    assert record.read_text() == "work|/mnt/boxes/box_work"


def test_nothing_runs_when_stderr_is_not_a_terminal(monkeypatch, tmp_path):
    """A captured stderr means no tty to name, and an escape would land in a value."""
    script = tmp_path / "title"
    record = tmp_path / "ran"
    script.write_text(f'#!/bin/sh\ntouch {record}\n')
    script.chmod(0o755)
    monkeypatch.setattr(config, "title_script", lambda: script)
    monkeypatch.setattr(sys, "stderr", _FakeStderr(tty=False))

    ui.set_terminal_title("work", Path("/mnt/boxes/box_work"))
    assert not record.exists()


def test_a_broken_script_never_stops_a_launch(monkeypatch, tmp_path):
    """The tab name is cosmetic; nothing about it may raise on the path to execvpe."""
    script = tmp_path / "title"
    script.write_text("#!/bin/sh\nexit 3\n")
    script.chmod(0o644)                     # not executable, either
    monkeypatch.setattr(config, "title_script", lambda: script)
    monkeypatch.setattr(sys, "stderr", _FakeStderr(tty=True))

    ui.set_terminal_title("work", Path("/mnt/boxes/box_work"))


def test_title_script_is_not_shipped_in_the_package():
    """Which escape your terminal listens to is personal; never committed, never shipped."""
    shipped = list((Path(setup.__file__).parent / "shell").iterdir())
    assert not any(p.name == "title" for p in shipped)
    gitignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text()
    assert "/title" in gitignore
