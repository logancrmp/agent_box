# agent_box

Parallel, isolated agentic workspaces backed by btrfs snapshots. A curated tree is a
**golden**; snapshotting one produces a disposable **box** with its own Claude Code
session and its own filesystem namespace.

`DESIGN.md` is the canonical design document — it records *why* each decision was made
and what was rejected. This file is the working map: what the code does, and the
invariants that are easy to break without noticing.

## Command surface

```
ab new [name] [--golden G] [--no-sync] [--no-launch]
ab resume <name>          ab cd [name]           ab edit [name]
ab path <name>            ab close [name]        ab restore [name]
ab delete <name>… [-y]
ab ls [--json]            ab sync [golden]        # bare `ab` is `ab ls`
ab gold new [name] [--add PATH|URL]…
ab gold modify <name> [--add …] [--rm …]
ab gold ls | path <name> | rm <name> | rename <old> <new>
ab reaper status|drain    ab setup    ab doctor [--fix]    ab update
ab shell-init zsh         ab completions zsh
```

`agent_box` is the binary; `ab` is a zsh function that wraps it so `cd` affects the
caller's shell. Any command with a required argument becomes an interactive picker when
omitted. With no arguments at all the group runs `ls` rather than printing help — the
store is what you want to see; `-h` is there when it isn't.

## Architecture

| Module | Responsibility |
|---|---|
| `config.py` | Paths, `$AB_ROOT` resolution, the Claude Code project slug |
| `registry.py` | Names, uniqueness, the claim lock, liveness |
| `btrfs.py` | Subvolume create/snapshot/move/delete, with the traps encoded as guards |
| `boxes.py` / `goldens.py` | The two lifecycles |
| `sandbox.py` | bwrap argv and the generated deny policy |
| `memory.py` | Per-golden shared memory symlinks |
| `reaper.py` | Detached background deletion |
| `meta.py` / `locks.py` | TOML metadata, flock helpers |
| `gitinfo.py` | Repo status and fast-forward sync |
| `ui.py` / `interactive.py` | Output (always stderr) and prompts |
| `cli.py` | Click commands; the only module that prints to stdout |
| `setup.py` | setup, doctor, shell/completion install |

Everything is unprivileged. **agent_box never invokes `sudo` and never asks for it.**

## Invariants

Breaking any of these is silent, not loud. Most have a test guarding them; add one if
you touch this list.

**The filesystem is the registry.** Names come from four directories
(`goldens/`, `boxes/`, `archive/`, `trash/`), never from a table. `state/*.toml` only
*annotates* what exists. A row with no directory is stale; a directory with no row is a
real box. There is no database — don't add one.

**stdout carries one machine value; everything a human reads goes to stderr.** `ab`
runs `agent_box new --print-name`, `agent_box path` and `agent_box cd` inside `$(...)`.
Anything on stdout becomes the value the shell acts on. `ui.*` writes to stderr, and
every `questionary` prompt passes an explicit stderr output — a picker once became a
box name this way.
`interactive_possible()` deliberately checks stdin+stderr, not stdout.

**btrfs will not stop you doing the wrong thing:**
- `snapshot src dst` where `dst` exists does **not** fail — it nests inside it. Always
  check the destination first (`btrfs.snapshot` does).
- A **read-only subvolume cannot be renamed** (`EROFS`). `close` renames *then* sets
  `ro`; `restore` and `delete` clear `ro` *then* rename.
- Shell `mv` nests into an existing target. Always `os.rename` (`btrfs.move`).
- Content cannot leave a golden — that's a cross-subvolume rename, `EXDEV`. Golden item
  removal is a synchronous in-place `rm -rf`, deliberately.
- A golden's *name* lives in `goldens/`, so a whole golden moves to `trash/` exactly
  like a box does. Only *contents* are stuck.

**Claude Code specifics, all measured:**
- `--session-id` **creates** a session and fails if the id exists; `--resume`
  reattaches. Which flag to use is decided by whether the `<uuid>.jsonl` transcript
  exists — ask the filesystem, don't track it.
- `--settings` is read once at launch and **never re-read**. Regenerating policies fixes
  the *next* launch; bwrap covers running sessions.
- A deny glob covering the box's own path blocks it from reading itself, so siblings are
  enumerated individually.
- `Write(path)` rules are silently ignored. Use `Edit(path)`.
- Deny rules are defeated by a runtime-constructed Bash path. bwrap is the real boundary.
- Every path passed to `claude` must survive the namespace: `--tmpfs $AB_ROOT` hides
  anything under `state/`, so per-box files are bound onto the tmpfs as dotfiles.
- The project slug is lossy (`/` and `_` both become `-`), so name uniqueness is checked
  on the **slug**, not the literal name.
- Shared memory lives under `~/.claude`, not `$AB_ROOT` — the tmpfs would hide it.
- Sessions launch with `--dangerously-skip-permissions` (bypass *on*), not
  `--allow-dangerously-skip-permissions` (bypass merely *available*). It lives in the
  argv because `execvpe` runs the binary and never sees a `claude` shell alias. Deny
  rules still apply under bypass, so the policy layer survives it.
- The **workspace trust dialog is keyed on the absolute directory**, so every box gets
  it once — which is every box, forever. `resume` pre-answers it by writing
  `projects[<dir>].hasTrustDialogAccepted` into Claude Code's global config
  (`$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json` — *beside* the config
  directory, not inside it). That file is Claude Code's and holds its credentials:
  write it only under its own lock, which is `proper-lockfile` — the lock **is** a
  directory named `<file>.lock`, so `mkdir` is the whole mutex — and let every failure
  be a no-op. Claude Code re-reads under that lock before saving, so the key survives a
  concurrent session.

**The user namespace maps only your uid, so root-owned files read as `nobody`.** That
breaks ssh outright: OpenSSH perm-checks every `Include` target (the system config
itself is *not* checked, which is why the error always names a file under
`ssh_config.d/`) and refuses one it cannot attribute to root or to you — fatally, exit
255, before authentication. `git push`/`fetch` over SSH died in every box until
`write_ssh_config()` started flattening the host's `/etc/ssh/ssh_config` — includes
inlined **at the position they stood**, since Fedora pulls the crypto policy in from
inside a `Match final all` — into a user-owned `state/ssh_config` that `bwrap_argv`
binds over the original. Nothing fixes this from the caller's side: `-F` replaces only
the *user* config, and a bind mount keeps the source inode's uid.

**zsh expands aliases when a function is parsed**, so the rc block evals `shell-init`
with `no_aliases` set, and the function prefixes `builtin cd` / `command agent_box`. A
user's `alias cd=...` silently ate the path before this.

**git:** `rev-parse HEAD` fails on a branch with no commits, so it cannot be used to
detect a repo — use `--is-inside-work-tree` and `symbolic-ref --short HEAD`.

**`ls` computes nothing synchronously except liveness.** Neither size nor git status is
a column, and there is no cache behind the view — the size cache, its TTL, its
`cache.toml` and the `--long` flag that bypassed them were all deleted with the column.
Adding a measured value back means bringing that whole apparatus with it; the reason it
went is that nobody acted on the number. Liveness is the one live probe and it is a
non-blocking `flock` per box.

**Prompts:** `interactive.confirm` passes `auto_enter=False` — a y/n selects, Enter
commits. Every confirmation here guards something and sits directly under output the
user is still reading.

**The terminal tab is named by `~/.config/agent_box/title`, never by an escape
agent_box writes itself.** Konsole renders its tab from the profile's own *tab title
format* (`%d : %n`) and ignores an application's OSC 0 title, which is only the unused
`%w` token — and inside a box `%n` is `bwrap` and `%d` is the box's *parent*, so
neither token can name it. One terminal's answer is not another's, so the sequence is
the user's script, like the editor script (§3.15). The contract: box name `$1`, box
directory `$2`, output on **stderr**, the script's stdout to `/dev/null` so a title can
never become a machine value, and every failure swallowed — a mislabelled tab must
never stop a launch. Nothing of agent_box survives `execvpe`, so the reset (the same
script, no arguments) is run by the `ab` zsh function after `resume` returns.

## Development

```sh
pipx install --editable .   # live; nothing to reinstall while iterating
uv venv && uv pip install -e . pytest
python -m pytest            # creates and destroys REAL subvolumes
python docs/build.py        # regenerate docs/design.html from DESIGN.md
```

**The version carries the commit.** `__init__.py` computes
`<base>+g<short-hash>[.dirty]` by asking git when it is running from a checkout;
`hatch_build.py` freezes the same answer into a generated `_build_info.py` at build
time, for installed copies with no `.git` above them. Never commit that file, and never
hardcode a version — bump `BASE_VERSION` in `__init__.py` only.

Upgrading a non-editable copy is `pipx upgrade agent-box` — *not* `pipx install --force`
(fails under pipx's uv backend, which refuses to reuse a venv it did not create) and
*not* `pipx reinstall`, which **deletes the venv the running process lives in**: every
lazy import made during the rebuild then raises, which is how the update spinner's
refresh thread died mid-download. `upgrade` installs over the venv instead. It refetches
a git URL even when the new commit's hash sorts lower than the old one — measured.

**Tests use real btrfs**, under `/mnt/storage` by default (`AGENT_BOX_TEST_BASE` to
override). Mocking the filesystem would test nothing worth testing here — the
interesting behaviour *is* the filesystem behaviour. Teardown clears `ro` before
`rmtree`, or archived boxes survive it.

Never point a test at a store someone is using: it will create and delete real boxes.

`docs/design.html` is **generated** from `DESIGN.md` — edit the markdown and rebuild,
never the HTML. Hand-mirroring the two drifted twice before the generator existed.

## Conventions

- Comments explain *why*, especially where a guard exists because the obvious approach
  fails silently. Don't restate what the line does.
- Errors are `AgentBoxError` with an optional `hint`; the CLI prints them as one clean
  line, never a traceback.
- Prefer deleting a feature over adding a flag to it. The design has repeatedly gotten
  smaller — no database, no names table, no index files, no `attach`, no loop device.
