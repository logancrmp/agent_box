"""stdout carries one machine value; everything a human reads goes to stderr.

The `ab` shell function runs `agent_box new` and `agent_box path` inside `$(...)`, so
anything written to stdout becomes the value the shell acts on. A prompt drawn there
is both invisible to the user and swallowed into that value — which is exactly how a
picker once became a box name.
"""
from __future__ import annotations

import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _run_with_stdout_captured(script: str, keys: list[bytes],
                              timeout: float = 15) -> tuple[str, str]:
    """Run a script on a real terminal with only stdout piped away.

    Returns (captured stdout, what the terminal displayed).
    """
    master, slave = pty.openpty()
    read_fd, write_fd = os.pipe()
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave, stdout=write_fd, stderr=slave,
        close_fds=True, cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO / "src")},
    )
    os.close(slave)
    os.close(write_fd)

    terminal = bytearray()

    def pump(seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            ready, _, _ = select.select([master], [], [], 0.1)
            if not ready:
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                return
            if not chunk:
                return
            terminal.extend(chunk)

    pump(2.0)
    for key in keys:
        os.write(master, key)
        pump(0.4)
    try:
        proc.wait(timeout=timeout)
    finally:
        pump(0.5)
    captured = os.read(read_fd, 65536).decode(errors="replace")
    os.close(read_fd)
    os.close(master)
    return captured, bytes(terminal).decode(errors="replace")


def test_picker_draws_on_the_terminal_not_into_captured_stdout():
    script = (
        "from agent_box import interactive\n"
        "answer = interactive.select('Golden', ['endjinn', 'tools'])\n"
        "print(answer)\n"
    )
    captured, terminal = _run_with_stdout_captured(script, [b"\x1b[B", b"\r"])

    assert "Golden" in terminal, "the prompt never reached the terminal"
    assert "Golden" not in captured, (
        "the prompt leaked into captured stdout — the shell function would treat it "
        f"as a box name: {captured[:120]!r}"
    )
    assert captured.strip() == "tools", captured


def test_confirm_also_stays_off_stdout():
    script = (
        "from agent_box import interactive\n"
        "print('YES' if interactive.confirm('Sync first?', default=True) else 'NO')\n"
    )
    captured, terminal = _run_with_stdout_captured(script, [b"\r"])
    assert "Sync first?" in terminal
    assert "Sync first?" not in captured
    assert captured.strip() == "YES", captured


def test_ui_output_never_reaches_stdout():
    script = (
        "from agent_box import ui\n"
        "ui.ok('created'); ui.warn('careful'); ui.info('note'); ui.step('working')\n"
        "print('THE-ONLY-STDOUT-LINE')\n"
    )
    captured, _ = _run_with_stdout_captured(script, [])
    assert captured.strip() == "THE-ONLY-STDOUT-LINE", captured


def test_new_rejects_bad_names_in_the_prompt_and_never_returns_one():
    """The prompt must not let an empty or taken name through to stdout."""
    script = (
        "from agent_box import config, registry, interactive\n"
        "from pathlib import Path\n"
        "import sys\n"
        "taken = {'nope'}\n"
        "def err(v):\n"
        "    if not v.strip(): return 'a name is required'\n"
        "    if v in taken: return 'already used'\n"
        "    return None\n"
        "name = interactive.text('Box name', validate=lambda v: err(v) or True)\n"
        "print(name)\n"
    )
    # empty submit, then a taken name, then a good one — only the last should escape
    captured, terminal = _run_with_stdout_captured(
        script, [b"\r", b"nope\r", b"\x7f" * 4 + b"good-name\r"])
    assert captured.strip() == "good-name", captured
    assert "a name is required" in terminal or "already used" in terminal
