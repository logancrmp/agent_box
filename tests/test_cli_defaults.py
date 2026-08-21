"""What the CLI does when you give it the least to go on.

A bare `ab` lists rather than prints help, and `ab cd` hands the shell function one
path and nothing else — the same stdout contract `new` and `path` live under.
"""
from __future__ import annotations

from click.testing import CliRunner

from agent_box import boxes, cli


def test_bare_invocation_lists_instead_of_printing_help(store, golden):
    boxes.create("alpha", golden.name)
    result = CliRunner().invoke(cli.main, [])

    assert result.exit_code == 0, result.output
    assert "alpha" in result.output
    assert "Usage:" not in result.output


def test_help_is_still_reachable(store):
    result = CliRunner().invoke(cli.main, ["-h"])
    assert result.exit_code == 0
    assert "Usage:" in result.output
    assert " cd " in result.output


def test_cd_puts_only_the_path_on_stdout(store, golden):
    box = boxes.create("alpha", golden.name)
    runner = CliRunner()
    result = runner.invoke(cli.main, ["cd", "alpha"], standalone_mode=False)

    assert result.exit_code == 0, result.output
    assert result.output.strip() == str(box.path)


def test_cd_reaches_an_archived_box(store, golden):
    boxes.create("alpha", golden.name)
    boxes.close("alpha")
    result = CliRunner().invoke(cli.main, ["cd", "alpha"])

    assert result.exit_code == 0, result.output
    assert result.output.strip().endswith("box_alpha")


def test_cd_on_an_unknown_name_fails_cleanly(store):
    result = CliRunner().invoke(cli.main, ["cd", "ghost"])
    assert result.exit_code == 1
    assert "Traceback" not in result.output
