"""Just enough git to sync goldens and warn before destroying work."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class RepoStatus:
    path: Path
    branch: str = ""
    dirty: int = 0
    untracked: int = 0
    unpushed: int = 0
    upstream: str = ""
    detached: bool = False
    unborn: bool = False        # a real repo whose branch has no commits yet
    error: str = ""

    @property
    def clean(self) -> bool:
        return not (self.dirty or self.untracked or self.unpushed) and not self.error

    def summary(self) -> str:
        if self.error:
            return self.error
        if self.unborn and not (self.dirty or self.untracked):
            return "no commits"
        if self.clean:
            return "clean"
        bits = []
        if self.dirty:
            bits.append(f"~{self.dirty}")
        if self.untracked:
            bits.append(f"+{self.untracked}")
        if self.unpushed:
            bits.append(f"↑{self.unpushed}")
        return " ".join(bits)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True,
        env={"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
    )


def is_repo(path: Path) -> bool:
    return (path / ".git").exists()


def top_level_repos(root: Path) -> list[Path]:
    """Only top-level entries count, which is what makes `sync` predictable."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and is_repo(p))


def status(repo: Path) -> RepoStatus:
    result = RepoStatus(path=repo)

    # `rev-parse HEAD` fails on a repo with no commits, so it cannot be used to
    # decide whether something *is* a repo — a freshly `git init`-ed tree with work
    # in it would be reported as "not a repo", which is both wrong and alarming.
    inside = _git(repo, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        result.error = "not a repo"
        return result

    branch = _git(repo, "symbolic-ref", "--short", "HEAD")
    if branch.returncode == 0:
        result.branch = branch.stdout.strip()
        result.unborn = _git(repo, "rev-parse", "--verify", "-q", "HEAD").returncode != 0
    else:
        result.detached = True
        result.branch = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip() or "HEAD"

    porcelain = _git(repo, "status", "--porcelain")
    for line in porcelain.stdout.splitlines():
        if line.startswith("??"):
            result.untracked += 1
        elif line.strip():
            result.dirty += 1

    if result.unborn:
        return result                      # nothing to compare against yet

    upstream = _git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream.returncode == 0:
        result.upstream = upstream.stdout.strip()
        ahead = _git(repo, "rev-list", "--count", "@{u}..HEAD")
        if ahead.returncode == 0 and ahead.stdout.strip().isdigit():
            result.unpushed = int(ahead.stdout.strip())
    return result


def fetch_and_ff(repo: Path) -> tuple[bool, str]:
    """Fetch, then fast-forward the checked-out branch only.

    Every awkward case reports and skips rather than guessing: no upstream, detached
    HEAD, or a dirty tree. Submodules are never updated implicitly, because that can
    discard work the top-level status does not show.
    """
    st = status(repo)
    if st.error:
        return False, st.error
    if st.unborn:
        return False, "no commits yet — skipped"
    if st.detached:
        return False, "detached HEAD — skipped"
    if st.dirty:
        return False, f"dirty ({st.dirty} changes) — skipped"

    fetched = _git(repo, "fetch", "--all", "--prune")
    if fetched.returncode != 0:
        return False, "fetch failed: " + (fetched.stderr.strip().splitlines() or [""])[-1][:80]
    if not st.upstream:
        return False, "no upstream — fetched only"

    before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    merged = _git(repo, "merge", "--ff-only", "@{u}")
    if merged.returncode != 0:
        return False, "cannot fast-forward — skipped"
    after = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if before == after:
        return True, "already up to date"
    count = _git(repo, "rev-list", "--count", f"{before}..{after}").stdout.strip()
    return True, f"fast-forwarded {count} commits"


def head_sha(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()[:12]


def clone(url: str, dest: Path) -> tuple[bool, str]:
    proc = subprocess.run(["git", "clone", url, str(dest)], capture_output=True, text=True)
    if proc.returncode != 0:
        return False, (proc.stderr.strip().splitlines() or [""])[-1][:160]
    return True, "cloned"
