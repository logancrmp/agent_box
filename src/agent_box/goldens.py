"""Goldens: create, populate, modify, sync, delete.

A golden changes by exactly four routes — `gold new` creates one, `gold modify`
adds or removes items, the user edits the directory by hand, and `sync` fast-forwards
its git repos. There is no `gold shell`: a golden is an ordinary directory the user
owns, and the isolation exists to keep *boxes* out of it, not the user (§3.9).
"""
from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent_box import btrfs, config, gitinfo, locks, memory, meta, reaper, registry, sandbox
from agent_box.errors import AgentBoxError


@dataclass
class Golden:
    name: str
    path: Path
    meta: dict = field(default_factory=dict)

    @property
    def items(self) -> list[Path]:
        if not self.path.is_dir():
            return []
        return sorted(p for p in self.path.iterdir() if not p.name.startswith("."))

    @property
    def repos(self) -> list[Path]:
        return gitinfo.top_level_repos(self.path)


def load(name: str) -> Golden:
    entity = registry.find(name, kind="golden", states=("golden",))
    data = meta.read(config.golden_state_dir(name) / "meta.toml", meta.GOLDEN_DEFAULTS)
    return Golden(name=entity.name, path=entity.path, meta=data)


def all_goldens() -> list[Golden]:
    out = []
    for entity in registry.goldens():
        data = meta.read(config.golden_state_dir(entity.name) / "meta.toml", meta.GOLDEN_DEFAULTS)
        out.append(Golden(entity.name, entity.path, data))
    return out


def create(name: str, origin: str = "") -> Golden:
    with registry.claim():
        registry.assert_available(name)
        path = config.golden_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        btrfs.create_subvolume(path)

    meta.write(config.golden_state_dir(name) / "meta.toml", {
        **meta.GOLDEN_DEFAULTS,
        "created_at": int(time.time()),
        "origin": origin,
    })
    memory.ensure_golden_store(name)
    return load(name)


def looks_like_url(spec: str) -> bool:
    """Whether a spec should be cloned rather than copied.

    Deliberately narrow: anything that is not clearly a remote is treated as a path,
    so a local directory called `git@thing` is copied rather than mysteriously
    failing to clone.
    """
    return (
        "://" in spec
        or spec.startswith(("git@", "ssh://", "git://"))
        or (spec.endswith(".git") and not Path(spec).expanduser().exists())
    )


def add_spec(golden: Golden, spec: str, on_collision: str = "ask") -> tuple[bool, str]:
    """Add one item, cloning or copying according to what the spec looks like."""
    if looks_like_url(spec):
        return add_clone(golden, spec)
    return add_path(golden, Path(spec), on_collision=on_collision)


def add_path(golden: Golden, source: Path, on_collision: str = "ask") -> tuple[bool, str]:
    """Copy a file or directory into the golden's root.

    Always a copy, never a move: the user's tree stays exactly where it was, and the
    golden owns its copy from then on. `--reflink=auto` makes it free when the source
    is already on the same filesystem and a real copy when it is not.
    """
    source = source.expanduser().resolve()
    if not source.exists():
        return False, f"{source} does not exist"

    dest = golden.path / source.name
    if dest.exists():
        if on_collision == "skip":
            return False, f"{source.name} already present — skipped"
        if on_collision == "overwrite":
            if dest.is_dir():
                shutil.rmtree(dest, ignore_errors=True)
            else:
                dest.unlink()
        else:
            return False, f"{source.name} already present"

    proc = subprocess.run(
        ["cp", "-a", "--reflink=auto", str(source), str(dest)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return False, (proc.stderr.strip().splitlines() or ["copy failed"])[-1][:160]
    kind = "git repo" if gitinfo.is_repo(dest) else ("folder" if dest.is_dir() else "file")
    return True, f"copied {source.name} ({kind})"


def add_clone(golden: Golden, url: str) -> tuple[bool, str]:
    """Clone straight into the golden root, where `sync` will find it."""
    name = url.rstrip("/").split("/")[-1]
    if name.endswith(".git"):
        name = name[:-4]
    dest = golden.path / name
    if dest.exists():
        return False, f"{name} already present"
    ok, detail = gitinfo.clone(url, dest)
    if ok:
        refresh_repos(golden)
    return ok, (f"cloned {name}" if ok else detail)


def remove_item(golden: Golden, item_name: str) -> tuple[bool, str]:
    """Delete a top-level item, synchronously and in place.

    This cannot be queued to the reaper: a golden is its own subvolume, so moving an
    item out of it into trash/ fails with EXDEV (§2.0). It is the one operation in
    agent_box that can take seconds, and blocking is the correct behaviour — when the
    command returns, the golden really is what it claims to be.
    """
    target = golden.path / item_name
    if not target.exists():
        return False, f"{item_name} is not in this golden"
    if target.parent != golden.path:
        return False, "only top-level items can be removed"

    started = time.time()
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target, ignore_errors=True)
        if target.exists():
            try:
                target.rmdir()
            except OSError as exc:
                return False, f"could not remove: {exc.strerror}"
    else:
        target.unlink()
    refresh_repos(golden)
    return True, f"removed {item_name} ({time.time() - started:.1f}s)"


def refresh_repos(golden: Golden) -> dict:
    """Record the golden's top-level repos — the table `sync` iterates."""
    repos = {}
    for repo in golden.repos:
        st = gitinfo.status(repo)
        repos[repo.name] = {
            "branch": st.branch,
            "head": gitinfo.head_sha(repo),
            "upstream": st.upstream,
        }
    path = config.golden_state_dir(golden.name) / "meta.toml"
    data = meta.read(path, meta.GOLDEN_DEFAULTS)
    data["repos"] = repos
    meta.write(path, data)
    return repos


def sync(golden: Golden) -> list[tuple[str, bool, str]]:
    """Fetch and fast-forward every top-level repo. Report and skip everything odd."""
    results: list[tuple[str, bool, str]] = []
    with locks.exclusive(registry.golden_lock_path(golden.name)):
        for repo in golden.repos:
            ok, detail = gitinfo.fetch_and_ff(repo)
            results.append((repo.name, ok, detail))
        refresh_repos(golden)
        meta.update(
            config.golden_state_dir(golden.name) / "meta.toml", meta.GOLDEN_DEFAULTS,
            last_synced=int(time.time()),
            last_sync_status="ok" if all(r[1] for r in results) else "partial",
        )
    return results


def boxes_from(golden_name: str) -> list[str]:
    from agent_box import boxes as boxes_mod

    return [b.name for b in boxes_mod.all_boxes() if b.golden == golden_name]


def delete(name: str, drop_memory: bool = False) -> None:
    """Rename the golden into trash/ and hand off to the reaper.

    Exactly the same mechanism as deleting a box: a golden's name lives in goldens/,
    which shares the root subvolume's st_dev with trash/ (§2.0).
    """
    golden = load(name)
    dest = config.trash_dir() / (config.GOLDEN_PREFIX + name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    btrfs.move(golden.path, dest)

    state = config.golden_state_dir(name)
    if state.is_dir():
        shutil.rmtree(state, ignore_errors=True)
    if drop_memory:
        store = config.golden_memory_dir(name)
        if store.is_dir():
            shutil.rmtree(store.parent, ignore_errors=True)

    reaper.enqueue(dest.name)
    reaper.spawn()


def rename(old: str, new: str) -> None:
    golden = load(old)
    with registry.claim():
        registry.assert_available(new)
        btrfs.move(golden.path, config.golden_path(new))
    old_state = config.golden_state_dir(old)
    if old_state.is_dir():
        old_state.rename(config.golden_state_dir(new))
    old_store = config.golden_memory_dir(old).parent
    if old_store.is_dir():
        new_store = config.golden_memory_dir(new).parent
        new_store.parent.mkdir(parents=True, exist_ok=True)
        old_store.rename(new_store)
    sandbox.regenerate_all()
