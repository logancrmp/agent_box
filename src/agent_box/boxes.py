"""The box lifecycle: new, resume, close, restore, delete.

Everything except `new` is a rename. A box is created once, as a snapshot, and from
then on `close`, `restore` and `delete` only move its directory entry between plain
directories in the root subvolume — which is why each is sub-millisecond however
large the box is (§2.0).
"""
from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from agent_box import btrfs, config, locks, memory, meta, reaper, registry, sandbox
from agent_box.errors import AgentBoxError, SessionLive

@dataclass
class Box:
    name: str
    state: str
    path: Path
    meta: dict

    @property
    def golden(self) -> str:
        return self.meta.get("golden", "")

    @property
    def live(self) -> bool:
        return registry.is_live(self.name)


def load(name: str, states: tuple[str, ...] = ("open", "archived")) -> Box:
    entity = registry.find(name, kind="box", states=states)
    data = meta.read(config.box_state_dir(name) / "meta.toml", meta.BOX_DEFAULTS)
    return Box(name=entity.name, state=entity.state, path=entity.path, meta=data)


def all_boxes(states: tuple[str, ...] = ("open", "archived")) -> list[Box]:
    result = []
    for entity in registry.boxes(states):
        data = meta.read(config.box_state_dir(entity.name) / "meta.toml", meta.BOX_DEFAULTS)
        result.append(Box(entity.name, entity.state, entity.path, data))
    return result


def create(name: str, golden: str) -> Box:
    """Snapshot a golden into a new box, and wire up everything around it."""
    golden_entity = registry.find(golden, kind="golden", states=("golden",))

    with registry.claim():
        registry.assert_available(name)
        dest = config.box_path(name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        # A golden must never be snapshotted mid-mutation.
        with locks.exclusive(registry.golden_lock_path(golden)):
            btrfs.snapshot(golden_entity.path, dest)

    golden_meta = meta.read(config.golden_state_dir(golden) / "meta.toml", meta.GOLDEN_DEFAULTS)
    data = dict(meta.BOX_DEFAULTS)
    data.update(
        session_id=str(uuid.uuid4()),
        golden=golden,
        created_at=int(time.time()),
        golden_synced_at=int(golden_meta.get("last_synced", 0)),
        last_accessed_at=0,
    )
    meta.write(config.box_state_dir(name) / "meta.toml", data)
    write_box_md(name, golden)
    memory.link_box(name, golden)
    sandbox.regenerate_all()

    return Box(name=name, state="open", path=dest, meta=data)


def write_box_md(name: str, golden: str) -> Path:
    path = config.box_state_dir(name) / "BOX.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""# You are working inside agent_box `{name}`

This directory is a disposable btrfs snapshot of the golden `{golden}`.

- Everything you need is inside this directory. Work here freely.
- Do not attempt to reach other boxes, the goldens, or agent_box's own state. They are
  not present in your filesystem namespace, and trying wastes your turn.
- The golden is the pristine source for future boxes. It is not yours to edit.
- This box is disposable; the memory you save is not. Durable knowledge belongs in
  memory, where every box made from `{golden}` will see it.
"""
    )
    return path


def resume_argv(name: str) -> tuple[list[str], dict[str, str], Path]:
    """Everything needed to launch: argv, environment, working directory."""
    box = load(name, states=("open",))
    sandbox.require_sandbox()
    session_id = box.meta.get("session_id") or str(uuid.uuid4())
    if session_id != box.meta.get("session_id"):
        meta.update(config.box_state_dir(name) / "meta.toml", meta.BOX_DEFAULTS,
                    session_id=session_id)

    # Before the session can ask. A box is a directory Claude Code has never seen, so
    # without this every single one opens on the trust dialog. Done here rather than in
    # create() so boxes that predate the seeding get it on their next resume too.
    sandbox.trust_box(name)

    # Likewise before launch, and for the same reason it is not done at create time:
    # the host's ssh config can change under a box that already exists (§2.4).
    sandbox.write_ssh_config()

    inner = sandbox.claude_argv(name, session_id)
    argv = sandbox.bwrap_argv(name, inner)
    return argv, sandbox.box_env(name), box.path


def session_started(name: str) -> bool:
    """Whether this box has a conversation to reattach to, rather than a new one."""
    box = load(name, states=("open",))
    return sandbox.session_exists(name, box.meta.get("session_id", ""))


def mark_resumed(name: str) -> None:
    path = config.box_state_dir(name) / "meta.toml"
    data = meta.read(path, meta.BOX_DEFAULTS)
    meta.update(path, meta.BOX_DEFAULTS,
                last_accessed_at=int(time.time()),
                resume_count=int(data.get("resume_count", 0)) + 1)


def take_session_lock(name: str):
    """Claim the box's single session, held by the process we are about to become."""
    handle = locks.hold_across_exec(registry.session_lock_path(name))
    if handle is None:
        raise SessionLive(
            f"box {name!r} already has a session",
            hint="boxes are the parallelism — make another box instead",
        )
    return handle


def close(name: str) -> Box:
    """Archive a box: rename first, *then* set read-only (§2.1)."""
    box = load(name, states=("open",))
    if box.live:
        raise SessionLive(f"box {name!r} has a live session", hint="exit it first")

    dest = config.box_path(name, "archived")
    dest.parent.mkdir(parents=True, exist_ok=True)
    btrfs.move(box.path, dest)          # a read-only subvolume cannot be renamed
    btrfs.set_readonly(dest, True)

    meta.update(config.box_state_dir(name) / "meta.toml", meta.BOX_DEFAULTS,
                closed_at=int(time.time()),
                last_accessed_at=int(time.time()))  # archiving grants a fresh clock
    sandbox.regenerate_all()
    return load(name, states=("archived",))


def restore(name: str) -> Box:
    """The exact inverse, in mirrored order: clear read-only, *then* rename."""
    box = load(name, states=("archived",))
    dest = config.box_path(name, "open")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if btrfs.is_readonly(box.path):
        btrfs.set_readonly(box.path, False)
    btrfs.move(box.path, dest)
    meta.update(config.box_state_dir(name) / "meta.toml", meta.BOX_DEFAULTS, closed_at=0)
    memory.link_box(name, box.golden)
    sandbox.regenerate_all()
    return load(name, states=("open",))


def delete(name: str) -> None:
    """Rename into trash/ and hand off to the reaper. Never blocks."""
    box = load(name, states=("open", "archived"))
    if box.live:
        raise SessionLive(f"box {name!r} has a live session", hint="exit it first")

    dest = config.trash_dir() / (config.BOX_PREFIX + name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    btrfs.move(box.path, dest)          # clears ro on the way if archived

    memory.unlink_box(name)             # the symlink only, never through it
    state = config.box_state_dir(name)
    if state.is_dir():
        import shutil

        shutil.rmtree(state, ignore_errors=True)

    reaper.enqueue(dest.name)           # job written before the lock is attempted
    reaper.spawn()
    sandbox.regenerate_all()


def stale_boxes(now: int | None = None) -> list[Box]:
    """Boxes idle past the threshold, excluding any with a live session."""
    now = now or int(time.time())
    cutoff = config.STALE_AFTER_DAYS * 86400
    result = []
    for box in all_boxes():
        if box.live:
            continue
        last = int(box.meta.get("last_accessed_at") or box.meta.get("created_at") or 0)
        if last and now - last > cutoff:
            result.append(box)
    return result
