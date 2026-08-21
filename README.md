# bot_box

Parallel, isolated agentic workspaces backed by btrfs snapshots.

Keep a curated directory tree — a **golden** — and snapshot it into a disposable
**box** whenever you start a piece of work. Each box gets its own Claude Code session,
its own filesystem namespace, and shares nothing with its siblings except the memory
it accumulates for the golden it came from.

```console
$ bb new
? Golden ............ endjinn
? Box name .......... endjinn-gpu-fix
  ✓ box endjinn-gpu-fix created (8ms)
  → entering box

$ bb ls

GOLD IMAGES
    NAME     SYNCED    CONTENTS
 ●  endjinn  2h ago    endjinn, endjinn-cuda, tools, notes.md
 ●  webapp   ⚠ 1w ago  webapp

BOXES   1 live · 4 total · 1 archived
    NAME            STATE     GOLD     CREATED  LAST USED        SIZE
 ●  endjinn-gpu-fix live      endjinn  2h ago   now            324.2M
 ▷  endjinn-parser  active    endjinn  1d ago   1d ago          59.1M
 ○  webapp-css      new       webapp   4d ago   never            1.9M
 ⛁  oom-hunt        archived  endjinn  1mo ago  closed 3d ago    1.0G
```

## Why

Running several agents at once means either giving them one working tree to fight
over, or hand-rolling worktrees and hoping nothing reaches sideways. A btrfs snapshot
makes a full, independent copy of a 4 GB tree in **8 milliseconds** and costs only
what actually diverges — so a box becomes cheap enough that you never hesitate to
make one, and disposable enough that you never mind throwing it away.

## Requirements

- Linux with **btrfs** — the store must live on a btrfs filesystem
- **bubblewrap** (`bwrap`) with unprivileged user namespaces
- **Claude Code** on `$PATH`
- Python 3.11+, and zsh for the shell integration

**No root, ever.** Not at install, not at setup, not at runtime. Every operation
bot_box performs is available to an unprivileged user.

## Install

```sh
pipx install git+https://github.com/logancrmp/bot_box
bot_box setup
```

`setup` finds a btrfs location, creates the store, and installs a marker-delimited
block in `~/.zshrc`. Open a new shell and `bb` is available.

## Commands

| | |
|---|---|
| `bb new [name]` | Snapshot a golden into a new box and enter it |
| `bb resume <name>` | Enter a box and reattach its session |
| `bb cd [name]` | Move your shell to a box's directory, without starting a session |
| `bb` / `bb ls` | Goldens, open boxes, archived boxes |
| `bb close [name]` | Archive a box, making it read-only |
| `bb restore [name]` | Bring an archived box back |
| `bb delete <name>…` | Delete permanently — returns instantly, a reaper frees the bytes |
| `bb sync [golden]` | Fetch and fast-forward a golden's git repos |
| `bb gold new\|modify\|ls\|rm\|rename\|path` | Manage goldens |
| `bb edit [name]` | Open a box in your editor |
| `bb path <name>` | Print a box's directory, for scripting |
| `bb doctor [--fix]` | Check the installation and repair metadata |
| `bb reaper status\|drain` | Inspect or force the delete queue |

Every command with a required argument becomes an interactive picker when you omit
it, and everything completes with tab — each command offering only the names that
are valid for it.

## Building a golden

A golden holds any number of top-level items: folders, loose files, and git repos.
Point it at a path and it is **copied** (your original is never moved or touched);
give it a git URL and it is **cloned**, and that clone becomes a `sync` target.

```console
$ bb gold new endjinn
? Add item ......... ❯ Browse for a folder…        # native file picker
                       Clone a git repository
                       Type a path
                       Done
```

Or in one shot, for scripts and headless sessions:

```sh
bb gold new endjinn --add ~/code/endjinn --add git@github.com:me/tools.git
bb gold modify endjinn --rm old-repo --add ~/code/replacement
```

`bb sync endjinn` then fetches and fast-forwards every top-level repo it contains,
skipping anything dirty, detached, or without an upstream rather than guessing.

## Editing a box

`bb edit <box>` runs **your own script** at `~/.config/bot_box/editor` with the box
directory as its only argument. The first run writes a default that opens Sublime
Text; change it to anything that takes a directory:

```sh
exec code -n "$1"     # VS Code
exec nvim "$1"        # terminal editor
exec xdg-open "$1"    # file manager
```

It is never committed and never shipped — which editor you use is not the repo's
business.

## How the isolation works

Two layers, because they fail in opposite directions.

**A mount namespace** (bubblewrap) replaces `$BB_ROOT` with a tmpfs containing only
this box. Sibling boxes and goldens are not denied, they are *absent* — which also
defeats a path constructed at runtime in a shell command, and means a box created
later is automatically invisible to a session already running.

**A generated deny policy** lists every other box, golden and state path explicitly.
That is what protects a session started by hand with plain `claude`, where there is
no namespace at all. It is rewritten for every box whenever the set of boxes changes,
because Claude Code reads a settings file once at launch and never re-reads it.

Underneath both, **each box is its own btrfs subvolume**, so it carries its own
device number and `git` refuses to walk out of it:

```console
$ cd ~/…/boxes/box_gpu-fix && git rev-parse --show-toplevel
fatal: not a git repository (or any parent up to mount point …/boxes)
Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).
```

An accidental `git commit` or `git clean` against the golden becomes impossible
rather than merely unlikely.

**What this does not do:** the agent still runs as you, with your network and your
credentials. bot_box isolates boxes from each other and from your pristine sources.
It does not isolate the agent from the world.

## Shared memory

Every box made from a golden shares one memory store, symlinked into place at
`~/.claude/bot_box/goldens/<golden>/memory`. A lesson learned in one box is available
in the next one tomorrow, and it outlives every box that contributed to it.
Transcripts stay per box — what crosses over is distilled knowledge, not raw history.

## Design

[`DESIGN.md`](DESIGN.md) is the full design document. Every claim it makes about
btrfs, git and Claude Code was measured on real hardware rather than assumed, and the
document records what was rejected and why alongside what was chosen.

## Development

```sh
pipx install --editable .   # changes to the source are live, no reinstall
uv venv && uv pip install -e . pytest
python -m pytest            # runs against a real btrfs store under /mnt/storage
python docs/build.py        # regenerate the published design page from DESIGN.md
```

`bot_box --version` reports the commit it was built from, so you always know what you
are running:

```console
$ bot_box --version
bot_box, version 0.1.0+g27e4b022 (2026-08-20)
```

A `.dirty` suffix means it is running from a working tree with uncommitted changes.

To pull a newer commit, use **`pipx upgrade bot-box`** (or `bb update`, which runs it
for you). Two nearby commands do not work here:

- `pipx reinstall` deletes the venv **while bot_box is running out of it**. Anything
  imported lazily during the rebuild then fails: this is what killed the update
  spinner's refresh thread, freezing it on one frame for the whole download.
- `pipx install --force` fails when pipx uses the **uv** backend: uv refuses to reuse
  a virtualenv it did not create in this session, and pipx refuses to delete one it
  did not create either. Check yours with `pipx environment | grep BACKEND`.

`upgrade` was avoided here once, on the grounds that it no-ops on an unchanged version
string. The version now carries the commit, and pip refetches a direct URL requirement
regardless — verified moving an install to a commit whose hash sorts *lower*.

For active development, `pipx install --editable .` sidesteps all of it — changes are
live and nothing needs reinstalling.

The zsh function is `eval`-ed from the package at every shell start, so it tracks the
source automatically. The completion file is a *copy*, so `bb doctor` compares it
against the packaged one and `bb doctor --fix` refreshes it.

Tests create and destroy actual subvolumes: the interesting behaviour here *is* the
filesystem behaviour, and a mocked one would test nothing worth testing. Override the
location with `BOT_BOX_TEST_BASE=/some/btrfs/path`.

## License

MIT
