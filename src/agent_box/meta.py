"""Per-entity metadata as small TOML files. No database (§8).

Reading uses stdlib ``tomllib``. Writing is hand-rolled because the shapes are tiny
and fixed — scalars plus one nested table of repos — and a dependency for that would
cost more than it saves. Every write is atomic: temp file, then ``os.rename``.
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_fmt(v) for v in value) + "]"
    text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{text}"'


def dumps(data: dict[str, Any]) -> str:
    """Serialise a flat mapping, then any nested tables, in that order."""
    lines: list[str] = []
    for key, value in data.items():
        if isinstance(value, dict):
            continue
        lines.append(f"{key} = {_fmt(value)}")
    for key, value in data.items():
        if not isinstance(value, dict):
            continue
        for sub_key, sub_value in value.items():
            lines.append("")
            lines.append(f"[{key}.{_toml_key(sub_key)}]")
            if isinstance(sub_value, dict):
                for k2, v2 in sub_value.items():
                    lines.append(f"{k2} = {_fmt(v2)}")
            else:
                lines.append(f"value = {_fmt(sub_value)}")
    return "\n".join(lines) + "\n"


def _toml_key(key: str) -> str:
    safe = all(c.isalnum() or c in "-_" for c in key)
    return key if safe else f'"{key}"'


def read(path: Path, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read a metadata file, filling in defaults for keys added by later versions.

    A missing or corrupt file is not an error: the filesystem is the registry, so
    metadata is an annotation that can always be rebuilt (§8).
    """
    data: dict[str, Any] = dict(defaults or {})
    try:
        with path.open("rb") as handle:
            data.update(tomllib.load(handle))
    except (FileNotFoundError, tomllib.TOMLDecodeError):
        pass
    return data


def write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(dumps(data))
    os.rename(tmp, path)


def update(path: Path, defaults: dict[str, Any] | None = None, **changes: Any) -> dict[str, Any]:
    data = read(path, defaults)
    data.update(changes)
    write(path, data)
    return data


BOX_DEFAULTS: dict[str, Any] = {
    "session_id": "",
    "golden": "",
    "created_at": 0,
    "golden_synced_at": 0,
    "last_accessed_at": 0,
    "resume_count": 0,
    "closed_at": 0,
    "notes": "",
}

GOLDEN_DEFAULTS: dict[str, Any] = {
    "created_at": 0,
    "last_synced": 0,
    "last_sync_status": "",
    "origin": "",
}

CACHE_DEFAULTS: dict[str, Any] = {
    "size_excl": -1,
    "size_at": 0,
}
