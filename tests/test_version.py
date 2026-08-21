"""The version string carries the commit it was built from."""
import re
import subprocess
import sys
from pathlib import Path

import agent_box

REPO = Path(__file__).resolve().parent.parent


def test_version_includes_a_short_commit():
    """Without this the string never changes between commits, and `pipx upgrade`
    reports "already at latest" while sitting commits behind."""
    assert agent_box.__version__.startswith(agent_box.BASE_VERSION)
    assert re.fullmatch(r"[0-9a-f]{8}(\.dirty)?", agent_box.COMMIT), agent_box.COMMIT
    assert agent_box.__version__ == f"{agent_box.BASE_VERSION}+g{agent_box.COMMIT}"


def test_version_matches_the_checkout_it_runs_from():
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short=8", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    assert agent_box.COMMIT.startswith(head)


def test_dirty_tree_is_marked():
    dirty = bool(subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"],
                                capture_output=True, text=True).stdout.strip())
    assert dirty == agent_box.COMMIT.endswith(".dirty")


def test_version_line_carries_the_date():
    line = agent_box.version_line()
    assert agent_box.__version__ in line
    if agent_box.COMMIT_DATE:
        assert re.search(r"\(\d{4}-\d{2}-\d{2}\)", line), line


def test_cli_reports_it():
    proc = subprocess.run([sys.executable, "-m", "agent_box", "--version"],
                          capture_output=True, text=True, cwd=REPO,
                          env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO / "src")})
    assert agent_box.COMMIT in proc.stdout, proc.stdout


def test_the_stamp_is_never_committed():
    """It is generated per build; a committed copy would go stale and win."""
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files", "src/agent_box/_build_info.py"],
                             capture_output=True, text=True).stdout.strip()
    assert tracked == "", "_build_info.py must stay generated, not tracked"
    ignored = subprocess.run(["git", "-C", str(REPO), "check-ignore",
                              "src/agent_box/_build_info.py"], capture_output=True)
    assert ignored.returncode == 0


def test_untracked_files_do_not_mark_a_build_dirty(tmp_path):
    """uv leaves a `.ok` marker in the tree it clones into, which made every
    install-from-git report .dirty."""
    repo = tmp_path / "r"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True)
    run("init", "-q")
    (repo / "f.txt").write_text("a\n")
    run("add", "-A")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one")

    sys.path.insert(0, str(REPO))
    from hatch_build import describe
    commit, _ = describe(str(repo))
    assert commit and not commit.endswith(".dirty")

    (repo / ".ok").write_text("")                 # exactly what uv leaves behind
    commit, _ = describe(str(repo))
    assert not commit.endswith(".dirty"), "an untracked stray must not read as dirty"

    (repo / "f.txt").write_text("modified\n")     # a tracked change, though, is dirt
    commit, _ = describe(str(repo))
    assert commit.endswith(".dirty")


def test_installed_version_asks_the_binary_not_this_process(monkeypatch):
    """After a reinstall this process still holds the old module, so importing
    would report the version we started as rather than what is now on disk."""
    from agent_box import setup

    class Result:
        returncode = 0
        stdout = "agent_box, version 9.9.9+gdeadbeef (2030-01-01)\n"
        stderr = ""

    monkeypatch.setattr(setup.shutil, "which", lambda name: "/usr/bin/agent_box")
    monkeypatch.setattr(setup.subprocess, "run", lambda argv, **kw: Result())
    assert setup.installed_version() == ("9.9.9+gdeadbeef", "2030-01-01")


def test_installed_version_falls_back_when_not_on_path(monkeypatch):
    from agent_box import setup

    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    version, date = setup.installed_version()
    assert version == agent_box.__version__
    assert date == agent_box.COMMIT_DATE
