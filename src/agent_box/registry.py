"""The filesystem is the name registry (§3.5).

Every name is already a directory, so four scandirs answer "is this taken?" from the
same thing that holds the bytes. There is no names table to disagree with reality,
and a name is freed exactly when the reaper's final rmdir completes.

What the filesystem does *not* give is atomicity — btrfs snapshot onto an existing
path nests rather than failing — so claim-and-create is serialised by names.lock.
"""
from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from agent_box import config, locks
from agent_box.errors import NameTaken, NoSuchEntity

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

#: Where a name can live, and what state that implies.
_SOURCES = (
    ("goldens", config.GOLDEN_PREFIX, "golden"),
    ("boxes", config.BOX_PREFIX, "open"),
    ("archive", config.BOX_PREFIX, "archived"),
    ("trash", config.BOX_PREFIX, "deleting"),
    ("trash", config.GOLDEN_PREFIX, "deleting-golden"),
)


@dataclass(frozen=True)
class Entity:
    name: str
    kind: str          # "box" | "golden"
    state: str         # open | archived | deleting | golden | deleting-golden
    path: Path

    @property
    def is_box(self) -> bool:
        return self.kind == "box"


def scan() -> list[Entity]:
    """Every name currently claimed, from the directories themselves."""
    root = config.root()
    found: list[Entity] = []
    for subdir, prefix, state in _SOURCES:
        base = root / subdir
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            if not entry.name.startswith(prefix) or not entry.is_dir():
                continue
            kind = "golden" if prefix == config.GOLDEN_PREFIX else "box"
            found.append(Entity(entry.name[len(prefix):], kind, state, entry))
    return sorted(found, key=lambda e: (e.kind, e.name))


def boxes(states: tuple[str, ...] = ("open", "archived")) -> list[Entity]:
    return [e for e in scan() if e.is_box and e.state in states]


def goldens() -> list[Entity]:
    return [e for e in scan() if e.kind == "golden" and e.state == "golden"]


def find(name: str, kind: str | None = None, states: tuple[str, ...] | None = None) -> Entity:
    for entity in scan():
        if entity.name != name:
            continue
        if kind and entity.kind != kind:
            continue
        if states and entity.state not in states:
            continue
        return entity
    what = kind or "box or golden"
    raise NoSuchEntity(f"no {what} named {name!r}", hint="`ab ls` shows what exists")


def validate_name(name: str) -> None:
    if not NAME_RE.match(name):
        raise NameTaken(
            f"{name!r} is not a valid name",
            hint="lowercase letters, digits, hyphen and underscore; must start alphanumeric; max 64",
        )


def claimed_slugs() -> dict[str, Entity]:
    """Existing names keyed by their Claude Code slug.

    Uniqueness is checked on the slug, not the literal name: '/' and '_' both
    collapse to '-', so `my_box` and `my-box` would otherwise share a transcript
    directory and a memory symlink (§3.13).
    """
    return {config.project_slug(Path(e.path)): e for e in scan()}


def assert_available(name: str) -> None:
    """Refuse a name that is taken, or whose slug collides with one that is."""
    validate_name(name)
    for entity in scan():
        if entity.name == name:
            raise NameTaken(_taken_message(name, entity))
    candidate = config.project_slug(config.boxes_dir() / (config.BOX_PREFIX + name))
    for slug, entity in claimed_slugs().items():
        if _slug_body(slug) == _slug_body(candidate):
            raise NameTaken(
                f"{name!r} collides with existing {entity.kind} {entity.name!r}",
                hint="'-' and '_' are equivalent in Claude Code's project paths, so these would share memory",
            )


def name_error(name: str) -> str | None:
    """Why this name cannot be used, or None if it can.

    Written for inline prompt validation, so the message is the whole explanation:
    the user sees it while typing rather than after committing to it.
    """
    if not name or not name.strip():
        return "a name is required"
    if name != name.strip():
        return "no leading or trailing whitespace"
    try:
        assert_available(name)
    except NameTaken as exc:
        return str(exc)
    return None


def _slug_body(slug: str) -> str:
    """Strip the location prefix so box_a in boxes/ and archive/ compare equal."""
    for marker in ("-boxes-box-", "-archive-box-", "-trash-box-", "-goldens-golden-", "-trash-golden-"):
        if marker in slug:
            return slug.split(marker, 1)[1]
    return slug


def _taken_message(name: str, entity: Entity) -> str:
    if entity.state == "deleting":
        return (
            f"the name {name!r} is still held by a box being deleted; "
            "it is freed when the reaper finishes"
        )
    if entity.state == "deleting-golden":
        return (
            f"the name {name!r} is still held by a golden being deleted; "
            "it is freed when the reaper finishes"
        )
    if entity.kind == "golden":
        return f"the name {name!r} is already used by a golden"
    return f"the name {name!r} is already used by the {entity.state} box"


@contextlib.contextmanager
def claim() -> Iterator[None]:
    """Serialise claim-and-create across all registry directories.

    No single filesystem operation spans goldens/ and boxes/, and snapshot creation
    is not a test-and-set, so this lock is what makes the check meaningful.
    """
    with locks.exclusive(config.state_dir() / "names.lock"):
        yield


def session_lock_path(name: str) -> Path:
    return config.box_state_dir(name) / "session.lock"


def golden_lock_path(name: str) -> Path:
    return config.golden_state_dir(name) / "golden.lock"


def is_live(name: str) -> bool:
    """Whether a box has a session attached right now."""
    return locks.is_held(session_lock_path(name))
