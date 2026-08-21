"""Metadata, locks and the shell contract."""
import fcntl
import os
import subprocess
import sys
from pathlib import Path

from agent_box import config, locks, meta, setup


def test_meta_round_trip(tmp_path):
    path = tmp_path / "meta.toml"
    data = {"session_id": "abc", "count": 3, "flag": True,
            "notes": 'has "quotes" and \\ backslash',
            "repos": {"one": {"branch": "main", "head": "deadbeef"}}}
    meta.write(path, data)
    assert meta.read(path) == data


def test_meta_missing_file_yields_defaults(tmp_path):
    assert meta.read(tmp_path / "nope.toml", meta.BOX_DEFAULTS) == meta.BOX_DEFAULTS


def test_meta_corrupt_file_yields_defaults(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text("this is not = valid = toml [[[")
    assert meta.read(path, meta.BOX_DEFAULTS) == meta.BOX_DEFAULTS


def test_new_keys_read_as_defaults(tmp_path):
    """There are no schema migrations; older files simply lack newer keys."""
    path = tmp_path / "old.toml"
    meta.write(path, {"session_id": "x"})
    loaded = meta.read(path, meta.BOX_DEFAULTS)
    assert loaded["session_id"] == "x"
    assert loaded["resume_count"] == 0


def test_lock_detects_a_live_holder(tmp_path):
    path = tmp_path / "a.lock"
    assert not locks.is_held(path)
    handle = locks.try_acquire(path)
    assert locks.is_held(path)
    handle.close()
    assert not locks.is_held(path)


def test_lock_survives_exec_and_dies_with_the_process(tmp_path):
    """The single-session mechanism: the lock rides through execvp into claude."""
    path = tmp_path / "s.lock"
    script = (
        "import fcntl, os, sys;"
        f"f=open({str(path)!r},'a+');"
        "fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB);"
        "os.set_inheritable(f.fileno(), True);"
        "os.execvp('sleep',['sleep','2'])"
    )
    proc = subprocess.Popen([sys.executable, "-c", script])
    import time
    time.sleep(0.7)
    assert locks.is_held(path), "lock was dropped by exec"
    proc.wait()
    assert not locks.is_held(path), "kernel did not release it on exit"


def test_zshrc_block_is_idempotent(tmp_path):
    rc = tmp_path / ".zshrc"
    rc.write_text("# existing config\nalias x=y\n")
    changed, _ = setup.install_zshrc(rc)
    assert changed
    first = rc.read_text()
    changed, detail = setup.install_zshrc(rc)
    assert not changed and detail == "already installed"
    assert rc.read_text() == first
    assert "alias x=y" in first          # never clobbers what was there


def test_shell_hook_is_valid_zsh():
    hook = setup.shell_hook("zsh")
    proc = subprocess.run(["zsh", "-n"], input=hook, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_completion_is_valid_zsh():
    source = (setup.SHELL_DIR / "_agent_box").read_text()
    proc = subprocess.run(["zsh", "-n"], input=source, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_project_slug_matches_claude_code():
    assert config.project_slug(Path("/home/logan/ai/agent_box")) == "-home-logan-ai-agent-box"
    assert config.project_slug(Path("/a/b_c")) == "-a-b-c"


def test_shell_hook_carries_its_own_completion(store):
    """site-functions is not on every system's fpath, so nothing may depend on it."""
    hook = setup.shell_hook("zsh")
    assert "ab ()" in hook or "ab()" in hook
    assert "_agent_box" in hook and "compdef _agent_box ab agent_box" in hook
    proc = subprocess.run(["zsh", "-n"], input=hook, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_doctor_removes_a_stale_installed_completion(store, monkeypatch, tmp_path):
    """An older version copied a file there; if fpath ever picks it up it would
    shadow the inlined one with an out-of-date version."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    legacy = setup.legacy_completion_file()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("# an older version\n")

    check = [c for c in setup.run_checks() if c.name == "completions"][0]
    assert not check.ok and "stale" in check.detail

    setup.fix()
    assert not legacy.exists()
    assert [c for c in setup.run_checks() if c.name == "completions"][0].ok


def test_ls_size_cache_expires(store):
    """A box's root mtime does not change when a nested file does, so the cache
    needs a TTL or a wrong value persists forever."""
    import time as _time

    from agent_box import cli, goldens, boxes as boxes_mod

    goldens.create("g")
    box = boxes_mod.create("b", "g")
    cache = config.box_state_dir("b") / "cache.toml"

    meta.update(cache, meta.CACHE_DEFAULTS, size_excl=999_999,
                size_at=int(_time.time()))
    assert cli._cached_size(cache, box.path, refresh=False) == 999_999  # inside TTL

    meta.update(cache, meta.CACHE_DEFAULTS, size_excl=999_999,
                size_at=int(_time.time()) - config.SIZE_CACHE_TTL_SECONDS - 5)
    assert cli._cached_size(cache, box.path, refresh=False) != 999_999  # expired


def test_update_upgrades_rather_than_deleting_its_own_venv(monkeypatch):
    """`reinstall` removes the venv this process is running out of, which kills any
    lazy import made during the rebuild — that is what froze the update spinner.
    `install --force` fails outright under pipx's uv backend."""
    calls = []

    class Result:
        returncode = 0
        stdout = "done"
        stderr = ""

    monkeypatch.setattr(setup.shutil, "which", lambda name: "/usr/bin/pipx")
    monkeypatch.setattr(setup.subprocess, "run",
                        lambda argv, **kw: calls.append(argv) or Result())
    ok, _ = setup.upgrade()
    assert ok
    assert calls == [["pipx", "upgrade", "agent-box"]], calls


def test_update_spinner_degrades_off_a_terminal(capsys):
    """Piped output must not fill with animation frames."""
    from agent_box import ui

    assert not ui.out.is_terminal
    ran = False
    with ui.working("Checking for a newer version…"):
        ran = True
    captured = capsys.readouterr()
    assert ran, "the body must still run when there is no terminal to draw on"
    assert "Checking for a newer version" in captured.err
    assert "⠋" not in captured.err and "⠙" not in captured.err
    assert "0s" not in captured.err, "the elapsed counter is a terminal-only thing"


def test_update_output_names_no_implementation_detail(capsys):
    """An update is an update; how pipx fetches it is not the reader's business."""
    from agent_box import ui

    ui.update_current("0.1.0+gaaaaaaaa", "2026-01-01")
    ui.update_changed("0.1.0+gaaaaaaaa", "2026-01-01", "0.1.0+gbbbbbbbb", "2026-01-02")
    ui.update_unchanged()
    text = capsys.readouterr().err.lower()
    for leak in ("reinstall", "pipx", "git+", "http", "venv"):
        assert leak not in text, f"{leak!r} leaked into update output"
    assert "0.1.0+gaaaaaaaa" in text and "0.1.0+gbbbbbbbb" in text


def test_hook_never_registers_a_completion_that_does_not_exist(tmp_path):
    """Registering a name zsh cannot resolve makes every Tab print
    "command not found: _agent_box" — worse than having no completion at all."""
    hook = setup.shell_hook("zsh")
    assert "$+functions[_agent_box]" in hook, "compdef must be guarded on the function"

    # Sabotage the definition; the guard must then decline to register.
    broken = hook.replace("_agent_box() {", "_agent_box_DISABLED() {", 1)
    script = broken + '\nprint "registered=${+functions[_agent_box]}"\n'
    proc = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "registered=0" in proc.stdout
    assert "command not found" not in proc.stderr


def test_hook_defers_when_compinit_has_not_run(tmp_path):
    """An rc file may source us before compinit; that must not lose completion."""
    hook = setup.shell_hook("zsh")
    script = hook + '\nprint "deferred=${+functions[_agent_box_register]}"\n'
    # -f means no compinit, so compdef is undefined at eval time.
    proc = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "deferred=1" in proc.stdout, "should have queued registration for first prompt"


def test_hook_registers_immediately_when_compinit_has_run():
    hook = setup.shell_hook("zsh")
    script = (
        "autoload -Uz compinit && compinit -u -d /tmp/_ab_zcd_test\n"
        + hook
        + '\nprint "bound=$(( ${+_comps[ab]} ))"\n'
    )
    proc = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True)
    assert "bound=1" in proc.stdout, proc.stdout + proc.stderr


def test_gold_contents_trims_a_crowded_golden():
    """One golden with many entries must not push the other columns off screen."""
    from agent_box import ui

    assert ui._contents([]).plain == "empty"
    assert ui._contents(["a", "b"]).plain == "a, b"
    many = ui._contents([f"item{i}" for i in range(10)]).plain
    assert many.startswith("item0, item1")
    assert "+4 more" in many
