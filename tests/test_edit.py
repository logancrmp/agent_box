"""`ab edit` hands the box directory to the user's own editor script."""
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from agent_box import boxes, config, setup


def test_default_script_is_created_once_and_is_executable(store, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "editor_script", lambda: tmp_path / "cfg" / "editor")

    path, created = setup.ensure_editor_script()
    assert created and path.exists()
    assert path.stat().st_mode & stat.S_IXUSR
    assert "subl" in path.read_text()

    path.write_text("#!/bin/sh\nexec code -n \"$1\"\n")
    again, created_again = setup.ensure_editor_script()
    assert not created_again
    assert "code" in again.read_text(), "an existing script must never be overwritten"


def test_script_receives_the_box_directory(golden, monkeypatch, tmp_path):
    """The contract is one argument: the box root."""
    box = boxes.create("work", "src")
    script = tmp_path / "editor"
    record = tmp_path / "argv.txt"
    script.write_text(f'#!/bin/sh\nprintf "%s" "$1" > {record}\n')
    script.chmod(0o755)
    monkeypatch.setattr(config, "editor_script", lambda: script)

    path, created = setup.ensure_editor_script()
    assert not created
    subprocess.run([str(path), str(box.path)], check=True)
    assert record.read_text() == str(box.path)


def test_editor_script_is_not_shipped_in_the_package():
    """Which editor to use is personal; it must not be committed or packaged."""
    shipped = list((Path(setup.__file__).parent / "shell").iterdir())
    assert not any(p.name == "editor" for p in shipped)
    gitignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text()
    assert "/editor" in gitignore
