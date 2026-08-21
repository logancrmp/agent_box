"""Stamp the built package with the commit it came from.

The *version string* is computed in `__init__.py` (see `[tool.hatch.version]`), which
can ask git while building from a clone. But an installed wheel has no `.git` above
it, so this hook freezes the answer into a generated `_build_info.py` that ships
inside the package.

Without a commit in the version, the string never changes between commits — which is
more than cosmetic, since `pipx upgrade` compares versions and would report "already
at latest" while sitting several commits behind.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

GENERATED = Path("src/agent_box/_build_info.py")


def _git(root: str, *args: str) -> str:
    try:
        proc = subprocess.run(["git", "-C", root, *args],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def describe(root: str) -> tuple[str, str]:
    """(short hash, ISO date) for HEAD, with '.dirty' appended to a modified tree."""
    commit = _git(root, "rev-parse", "--short=8", "HEAD")
    if not commit:
        return "", ""
    # Tracked changes only, as `git describe --dirty` does; see __init__.py.
    if _git(root, "status", "--porcelain", "--untracked-files=no"):
        commit += ".dirty"
    return commit, _git(root, "log", "-1", "--format=%cs")


class CustomBuildHook(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict) -> None:
        commit, date = describe(self.root)
        target = Path(self.root) / GENERATED
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            '"""Generated at build time. Do not edit, do not commit."""\n\n'
            f'COMMIT = {commit!r}\n'
            f'COMMIT_DATE = {date!r}\n'
        )
        build_data.setdefault("force_include", {})[str(target)] = "agent_box/_build_info.py"

    def clean(self, versions: list[str]) -> None:
        target = Path(self.root) / GENERATED
        if target.exists():
            target.unlink()
