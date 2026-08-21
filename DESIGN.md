# agent_box — Design Document

Parallel, isolated agentic workspaces backed by btrfs snapshots.

Draft 21. Every claim in §2 was measured on the target machine (Fedora, kernel 7.1.8,
btrfs, git 2.55, Claude Code 2.1.237, bubblewrap 0.11.0). Resolved decisions are recorded in §3
with their reasoning; the few genuinely undecided items are in §14.

---

## 1. Goals

- Spin up a disposable, isolated working copy of a curated environment in milliseconds.
- Run many Claude Code sessions in parallel with **real** containment — one box cannot
  read, write, or even see another box or the pristine source material.
- Make the lifecycle (`new` → work → `close` → `delete`) cheap enough that the user
  never hesitates to create a box.
- Zero-friction return: `ab resume foo` puts the shell *in* the box and reattaches the
  conversation, from anywhere.

### Non-goals

- Multi-user or multi-host operation.
- Filesystems other than btrfs.
- Protecting the *host* from a malicious agent. agent_box contains boxes from each other
  and from the goldens. An agent still runs as the user, with the user's network and
  the user's credentials.

---

## 2. Measured substrate facts

Every design choice below rests on these. They were tested, not assumed.

### 2.0 What btrfs gives us, and what a subvolume actually is

agent_box is a thin layer over four btrfs behaviours. Everything else in this document is
plumbing around them.

**btrfs is copy-on-write.** Modifying a file never overwrites the existing blocks: the
new data is written elsewhere and the tree of pointers is updated to reference it. Two
trees can therefore point at the same blocks and diverge only where they differ, which
is what makes the next three things possible.

**A subvolume is an independently-rooted tree inside one filesystem.** Not a partition
and not a directory:

- It has **no size** of its own. Every subvolume draws from the same free-space pool, so
  there is nothing to provision and nothing to resize. 200 boxes cost what their
  *differences* cost.
- It has its own root inode and its own inode namespace, so it can be snapshotted and
  mounted on its own.
- The kernel gives each one an **anonymous device number**. `stat` reports a different
  `st_dev` for `/`, `/home` and every subvolume — even ones on the same partition. Any
  tool that detects a "filesystem boundary" by comparing `st_dev` sees a boundary here.
  **This is the mechanism behind the git ceiling** (§2.2); it is not something agent_box
  arranges, it falls out of what a subvolume is.

**A snapshot is a new subvolume that begins as a CoW clone of another.** Creating one
writes a little metadata and no data at all, so the cost is independent of the tree's
size — measured at 7.7 ms for 20 000 files (§2.1). Afterwards the two are fully
independent: writing in one never affects the other, and only the changed blocks consume
new space. Ten boxes off a 4 GB golden cost roughly 4 GB, not 40 GB.

**A subvolume can be flipped read-only** with a property, and back again. That is the
whole of `close` and `restore`.

#### `st_dev`, and why some moves are instant and others are impossible

`st_dev` is the number every file carries saying which filesystem it belongs to.
Normally there is one per mounted disk. It matters because of one operation: **rename**.

A rename moves no data. It changes which name points at an existing object — re-filing a
folder into a different drawer of the same cabinet, instant regardless of size. It cannot
re-file into a *different* cabinet, so the kernel refuses any rename that would cross an
`st_dev` boundary, with `EXDEV`.

Since btrfs gives every subvolume its own `st_dev`, the layout has to be read carefully.
**Only three kinds of thing are subvolumes** — the root, each golden, each box:

```
$AB_ROOT/                 ◆ SUBVOLUME  st_dev=102     the root
├── goldens/                plain dir  st_dev=102
│   └── golden_endjinn/   ◆ SUBVOLUME  st_dev=103     a golden
├── boxes/                  plain dir  st_dev=102
│   └── box_gpu_fix/      ◆ SUBVOLUME  st_dev=107     a box
├── archive/                plain dir  st_dev=102
└── trash/                  plain dir  st_dev=102
```

`boxes/`, `archive/`, `trash/` and `goldens/` are ordinary directories sharing the root's
`st_dev`. They are organisational, like `Inbox/` and `Done/`.

The rule that follows is easy to get backwards, so state it directly:

> **A subvolume's *name* lives in its parent; its *contents* live in itself.**

Moving a box from `boxes/` to `archive/` or `trash/` moves *the name*, which sits in
`st_dev=102` and lands in `st_dev=102`. The subvolume never moves; a different directory
entry simply points at it. That is why `close`, `restore` and `delete` are 0.8 ms whether
the box holds one file or three hundred thousand.

Moving an item *out of* a golden moves a **content** entry living in `st_dev=103` into
`st_dev=102`. Different filesystem, `EXDEV`, refused — which is why golden item removal
cannot be queued to the reaper and must delete in place (§3.9).

Measured, and note that what is being moved is irrelevant — only where its name sits:

| Move | Entry goes | Result |
|---|---|---|
| plain dir `boxes/plaindir` → `trash/` | 102 → 102 | ✅ OK |
| **subvolume** `boxes/box_b` → `trash/` | 102 → 102 | ✅ OK |
| **subvolume** `goldens/golden_g` → `trash/` | 102 → 102 | ✅ OK |
| plain dir `golden_g/repo` → `trash/` | 103 → 102 | ❌ `EXDEV` |

A subvolume moves fine; a plain directory fails. Whether the thing is a subvolume has
nothing to do with it — only where its name currently sits.

That distinction runs straight through the two golden operations, which behave oppositely
for exactly this reason:

| Operation | What moves | From → to | Cost |
|---|---|---|---|
| `gold rm <name>` — delete a **whole golden** | the *name* in `goldens/` | 102 → 102 | rename, 0.8 ms, reaped in the background — identical to deleting a box |
| `gold modify` — remove an **item inside** a golden | a *content* entry | 103 → 102 | `EXDEV`; must `rm -rf` in place |

A whole golden is no different from a box. Its name lives in the root subvolume right
next to `trash/`, so deleting one is a rename and the reaper does the rest.

So the mapping is direct:

| btrfs behaviour | What agent_box does with it |
|---|---|
| Snapshot | `ab new` — a box *is* a snapshot of a golden |
| Distinct `st_dev` per subvolume | The git ceiling that stops a box seeing the golden's repos |
| `ro` property | `ab close` / `ab restore` |
| Shared extents | Why many boxes off one golden are nearly free |
| `btrfs filesystem du` exclusive bytes | The size column — what a box costs *beyond* its golden |

And what it deliberately does **not** use: qgroups and `btrfs subvolume delete` (both
need root, §3.0), `send`/`receive`, and nested subvolumes inside a golden (snapshots do
not recurse into them, §13).

### 2.1 btrfs

| Fact | Result |
|---|---|
| Each subvolume gets its own `st_dev` | ✅ `/`=37, `/home`=49, `/mnt/storage`=52, fresh subvols 102–105 — distinct even on the same partition |
| Unprivileged `subvolume create` | ✅ works |
| Unprivileged `subvolume snapshot` (rw and `-r`) | ✅ works |
| Read-only snapshots actually read-only | ✅ `EROFS` on write; `btrfs property set <sv> ro false` reverses it |
| Unprivileged `subvolume delete` | ❌ **EPERM** — needs `user_subvol_rm_allowed` on the mount, or root |
| Unprivileged `rm -rf <sv>/* && rmdir <sv>` | ✅ works (kernel ≥4.18 lets the owner rmdir an emptied subvolume) |
| `rm -rf` on a subvolume containing **nested** subvolumes | ✅ works, recursively, unprivileged |
| `btrfs subvolume snapshot src dst` where `dst` **already exists** | ⚠️ **does not fail.** It creates the snapshot *inside* `dst`, named after the source — `boxes/box_a/golden_endjinn`. Snapshot is **not** an atomic test-and-set, and getting this wrong would silently nest a subvolume inside a live box |
| Shell `mv dir trash/dir` where the target exists | ⚠️ **nests** — produces `trash/dir/dir`. Python's `os.rename` correctly refuses with `ENOTEMPTY` |
| `os.mkdir` on an existing path | ✅ `FileExistsError` — a genuine atomic claim |
| Renaming an item **out of a golden** into `$AB_ROOT/trash/` | ❌ **`EXDEV`, invalid cross-device link.** A golden is its own subvolume, so nothing can be moved out of it into the reaper's queue — item removal must delete in place (§3.9) |
| Renaming a subvolume between plain directories under the same parent subvolume | ✅ works, 0.8 ms |
| Renaming a **read-only** subvolume | ❌ **`EROFS`.** `ro` must be cleared before any move and set only after — this fixes the operation order in §7.4 and §10 |
| `btrfs property set <sv> ro true/false` unprivileged | ✅ works in both directions |
| An `flock` held across `execvp` with `FD_CLOEXEC` cleared | ✅ still held by the exec-ed process; released by the kernel on exit. This is the whole of §3.6 |
| Snapshotting `$AB_ROOT` to capture everything inside it | ❌ nested subvolumes are **not** captured — boxes and goldens come out as empty directories. A whole-store snapshot is not a backup |

Timings, 20 000 files / 79 MB subvolume:

```
btrfs subvolume snapshot     0.0077 s      (O(1) — independent of tree size)
mv (rename into trash/)      0.0008 s      (O(1))
rm -rf + rmdir              0.245   s      (~82 000 files/sec)
```

Extrapolated: a heavy box with 300 k files costs ~3.7 s to reap. In a background
process that is invisible.

### 2.2 git

git treats a subvolume boundary as a filesystem boundary. From inside a subvolume
nested in a git repo:

```
fatal: not a git repository (or any parent up to mount point .../_t_outer_repo)
Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).
```

> **The git-ceiling effect is a property of subvolumes**, not of separate partitions.
> No loop device is required to obtain it.

### 2.3 Claude Code

| Question | Answer |
|---|---|
| Is `CLAUDE.md` in a **parent directory across a subvolume boundary** inherited? | ✅ **Yes.** A `CLAUDE.md` one level above the subvolume was loaded and obeyed. |
| Does the default permission mode block reads outside cwd? | ✅ Yes — sibling and golden reads were refused with no rules configured. |
| Does `--dangerously-skip-permissions` remove that? | ✅ Yes — sibling read succeeded immediately. |
| Do `deny` rules still apply under `--dangerously-skip-permissions`? | ✅ **Yes.** Denied Read of a sibling under bypass mode. Deny beats bypass. |
| Does a deny glob covering the box's own path shadow the box's own files? | ✅ **Yes** — `Read(//$ROOT/**)` blocked the box reading its own `mine.txt`. **Deny lists must enumerate siblings; a blanket `boxes/**` is unusable.** |
| Are `Write(path)` rules honoured? | ❌ **No.** Claude Code warns: *"`Write(...)` is not matched by file permission checks — only `Edit(path)` rules are."* Use `Edit()` — it covers all file-editing tools. |
| Can a deny rule be evaded from Bash? | ❌ **Trivially.** `D=$(printf "%s" "/path"); cat "$D/file"` read a denied file. Deny rules are static analysis over the command string. |
| Memory lives at `~/.claude/projects/<slug>/memory/` | ✅ confirmed on this machine, alongside the `<uuid>.jsonl` transcripts |
| Slug rule for a working directory | `/` → `-`, `_` → `-`, leading `/` → `-`. `/home/logan/ai/agent_box` → `-home-logan-ai-agent-box`. **Lossy:** `a_b` and `a-b` produce the same slug |
| Does Claude Code follow a **symlinked** `memory/`? | ✅ **Yes, both directions.** Two working directories symlinked to one shared memory dir: one recalled a fact written before the session, the other *wrote* a new memory that landed in the shared dir and updated the shared `MEMORY.md`. Neither symlink was replaced by a real directory |
| Does `--session-id <uuid>` resume an existing session? | ❌ **No.** It *creates* one and fails with `Session ID … is already in use` if that id exists. `--resume <uuid>` reattaches. The `<uuid>.jsonl` transcript in the project directory is the marker for which flag to use |
| Is a `--settings` file **re-read mid-session**? | ❌ **No.** A live session was driven over `stream-json`; a deny rule added to its settings file between turns had no effect, and the same file blocked the read immediately in a fresh session. Settings bind at launch. |
| Is the workspace **trust dialog** per directory? | ✅ **Yes**, and that is once per box forever. It is recorded as `projects["<dir>"].hasTrustDialogAccepted` in the global config (`$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json`), keyed on the absolute working directory — so every snapshot is a directory Claude Code has never seen, and every box opens on the dialog. Claude Code names that key itself, in the message it prints for an untrusted workspace. |
| Is that config safe to write from outside Claude Code? | ⚠️ **Under its lock.** It is `proper-lockfile`, whose lock *is* a directory named `<file>.lock` — `mkdir` is the whole mutex. Claude Code re-reads the file under that lock before writing, so a key added there survives a concurrent session's save. |

> **The finding that shaped the architecture.** Claude Code permission rules are a
> guardrail, not a boundary. Under `--dangerously-skip-permissions` — how boxes will
> realistically be run — a runtime-constructed path defeats them. The OS has to provide
> the containment; the rules are the second layer, not the first.

### 2.4 bubblewrap

`bwrap` 0.11.0 is present and unprivileged user namespaces are enabled
(`user.max_user_namespaces` = 246731). This recipe was verified end to end, including
running a real Claude Code session inside it:

```sh
bwrap --dev-bind / /            \
      --tmpfs   $AB_ROOT        \
      --bind    $AB_ROOT/boxes/box_NAME $AB_ROOT/boxes/box_NAME \
      --chdir   $AB_ROOT/boxes/box_NAME \
      -- claude ...
```

Inside: the box's own files are present and writable; sibling boxes and goldens return
`No such file or directory` — including via runtime-constructed Bash paths; the rest of
the system (toolchains, `$HOME`, network) is untouched and normal.

The overlay bind was verified in the same way, since §5 depends on it:

```sh
--tmpfs   $AB_ROOT
--ro-bind $AB_ROOT/overlay/CLAUDE.md $AB_ROOT/CLAUDE.md
```

bwrap creates the mountpoint on the fresh tmpfs by itself. Inside the namespace the file
is present, a write to it fails with `EROFS`, `goldens/` does not exist — and a real
Claude Code session **discovered and obeyed it**, answering with the magic word planted
in the overlay. So the shared rules are inherited *and* physically unwritable from inside
the box, which is strictly better than protecting them with a deny rule.

> **Absent, not denied.** That is the whole difference, and absent is the one that
> holds.

#### The user namespace breaks ssh, and therefore git

Measured, and it cost a push before it was understood. `--dev-bind / /` builds a user
namespace that maps exactly one uid: yours. **Every other host uid, root included,
falls through to the overflow uid**, so root-owned files read as `nobody(65534)` from
inside a box:

```
$ stat -c '%n owner=%U(%u)' /etc/ssh/ssh_config.d/50-redhat.conf
/etc/ssh/ssh_config.d/50-redhat.conf owner=nobody(65534)
```

OpenSSH refuses a config file it cannot attribute to root or to the invoking user, and
this is not a warning:

```
$ ssh -G github.com ; echo $?
Bad owner or permissions on /etc/ssh/ssh_config.d/20-systemd-ssh-proxy.conf
255
```

No network is involved — ssh dies parsing its configuration, long before
authentication. Keys and the agent socket are present and irrelevant. So **`git fetch`
and `git push` over SSH failed in every box**, which for a tool whose whole purpose is
parallel development is not a rough edge.

Three facts decide the fix:

1. **The system config itself is not perm-checked, but its includes are.**
   `/etc/ssh/ssh_config` is read with no flags; `oInclude` then re-enters the reader
   with `SSHCONF_CHECKPERM` forced on. That is why the error always names a file under
   `ssh_config.d/` and never `ssh_config`.
2. **The system config is read unconditionally.** `-F` replaces the *user* config only,
   and there is no flag that skips the system one. Nothing can be fixed from the
   caller's side — not `GIT_SSH_COMMAND`, not `-o`.
3. **A bind mount preserves the source inode's uid**, so binding the host's files
   somewhere else changes nothing. The copy has to be ours.

Hence: agent_box generates `state/ssh_config` — the host's `/etc/ssh/ssh_config` with
every `Include` **flattened inline**, owned by the user — and binds it read-only over
`/etc/ssh/ssh_config` inside the namespace.

Flattened rather than mirrored file-by-file because an include inherits its position:
Fedora's `50-redhat.conf` pulls the system crypto policy in from *inside* a
`Match final all` block, and content bound anywhere else would apply unconditionally
instead. Verified inside a real box — `ssh -G github.com` exits 0 with the crypto
policy's `Ciphers` and `KexAlgorithms` intact and `GSSAPIAuthentication yes` still
scoped to its `Match`, and `git ls-remote git@github.com:…` returns refs.

It is regenerated on every launch, not cached against mtimes: it is two small reads, and
a package update that rewrites the host's ssh config must not leave a box on a stale
copy. The write is skipped when the bytes are unchanged. If the host has no
`/etc/ssh/ssh_config`, nothing is bound and nothing is broken — with no includes to
check, ssh was never going to fail.

---

## 3. Decisions

### 3.0 agent_box never requires root — not even once.

This is a hard constraint, not a preference, and it is load-bearing for several
choices below. Everything in the measured set works unprivileged: subvolume create,
snapshot (rw and ro), `rm -rf`-based deletion including nested subvolumes,
`btrfs filesystem du` for sizes, and `bwrap` via unprivileged user namespaces.

Consequences, each recorded where it bites:

- **No btrfs qgroups.** `btrfs quota enable` needs `CAP_SYS_ADMIN`. Sizes come from
  `btrfs filesystem du -s` instead (§8.1) — same exclusive-bytes answer, no privilege.
- **No `user_subvol_rm_allowed`.** The reaper uses `rm -rf` + `rmdir`, measured at
  245 ms per 20 000 files in a background process (§2.1). The mount-option upgrade is
  mentioned once, in `doctor`, as a thing the user may choose to do — never prompted
  for, never required, never part of `setup`.
- **No loop device**, which would need a privileged mount (§3.1).
- `setup` prints any optional privileged command for the user to read and run; agent_box
  itself never shells out to `sudo`.

### 3.1 No loop device. `$AB_ROOT` is a subvolume on the second NVMe.

**Recommended location: `/mnt/storage/agent_box`** (`/dev/nvme1n1p1`, 1.9 T, 3 G used,
already btrfs, already world-writable).

agent_box occupies **exactly one directory** on that disk and never writes anything beside
it. `/mnt/storage` today holds `projects/`; after `setup` it holds `projects/` and
`agent_box/`, and that is the entire footprint — every golden, box, archive, trash entry
and state file lives *inside* `agent_box/`. The disk root is not littered, and removing
agent_box entirely is one directory tree.

Because `/mnt/storage` is `drwxrwxrwx`, `setup` chmods `$AB_ROOT` to `0700` on creation:
the store holds working copies of everything the user is developing, and it should not
be world-readable just because its parent happens to be.

Exactly what a loop device would add over that, and what it costs:

| A loop device adds | Worth it? |
|---|---|
| `user_subvol_rm_allowed` mount option → O(1) `btrfs subvolume delete` instead of `rm -rf` | **No.** Measured saving is 245 ms per 20 k files, in a *background* reaper the user never waits on. And the same option can be added to `/mnt/storage`'s existing fstab line with one `sudo`, no image file required. |
| ENOSPC containment — a runaway box can't fill the rest of the disk | **Already had.** `/mnt/storage` is a separate physical device from `/` and `/home`. A box filling it cannot take down the system. |
| Independent mount options (`noatime`, `compress`) | **Already had** — `/mnt/storage` is separately mounted. |
| Independent btrfs quotas without enabling qgroups on `/home` | **Already had**, same reason. |
| Hard off-switch (`umount` makes everything vanish atomically) | Marginal. `bwrap` gives per-session invisibility, which is the property we actually wanted. |
| Portability if the target FS isn't btrfs | Real, but not this machine. Kept as a fallback mode. |

| A loop device costs | Severity |
|---|---|
| btrfs-on-loop-on-btrfs = **double CoW** → write amplification and fragmentation on every write in every box | High. Mitigable with `chattr +C` on the image *before* writing, which then disables checksums and compression for the whole store. |
| A privileged setup step (fstab or systemd mount unit) and a persistent "is it mounted?" failure mode on every command and every boot | Medium |
| Fixed capacity decided up front; sparse images reintroduce the classic host-full-guest-thinks-it-has-space corruption risk; growing is a manual two-step (`truncate` + `btrfs filesystem resize`) | Medium |
| Backups: one opaque multi-GB image instead of files — file-level incremental tools (restic, borg) degrade badly; forces `btrfs send`/`receive` | Medium |
| Loses reflink sharing with the rest of the filesystem | Low |

> **Verdict.** The loop device buys one thing this machine doesn't already have —
> O(1) deletes — at the price of double CoW on every write in every box. That is a bad
> trade. `setup` still implements a loop mode, but only as the fallback for a non-btrfs
> target, never as the default, and it says why.

Per §3.0 there is no privileged setup step. `doctor` notes, once, that adding
`user_subvol_rm_allowed` to the `/mnt/storage` fstab entry would let the reaper use
`btrfs subvolume delete -R` instead of `rm -rf`. It is a pure speed note about work
that already happens in the background, and it is never prompted for.

### 3.2 Isolation is bubblewrap **and** generated permission rules.

Both layers, not one instead of the other. They fail in different directions, which is
the whole reason to keep both.

**bubblewrap** builds a mount namespace at launch from three facts: `$AB_ROOT`, this
box's path, and the read-only overlay files (§2.4). Siblings and goldens are *absent*,
not denied. Because the namespace is constructed at launch and shows `$AB_ROOT` as a
tmpfs containing only this box, a box created later is automatically invisible to an
already-running session — the dynamic case needs no reconfiguration at all.

**Generated deny rules** are a full, enumerated per-box policy — every sibling box,
every archived box, every golden, and `state/` — regenerated on every `new`, `delete`,
`close` and `restore` (§3.4). They are what protects a session that was *not* launched
through `ab`: `cd`-ing into a box and running `claude` by hand gets no namespace, and
without the deny file that session can read everything.

Neither is redundant:

| | bwrap | deny rules |
|---|---|---|
| Blocks reads via a runtime-constructed Bash path | ✅ absent | ❌ evadable (§2.3) |
| Applies to a manually launched `claude` | ❌ no namespace | ✅ if `--settings` is passed |
| Covers boxes created *after* the session started | ✅ automatically | ❌ bind at launch (§2.3) |
| Survives `bwrap` being unavailable | — | ✅ |

The last two rows are the honest limits. **A `--settings` file is read once at launch
and never re-read** — measured. So "hot-loaded" is true in the sense that every launch
loads a freshly generated policy reflecting the world at that moment; it is *not* true
that a running session picks up a newly created sibling. bwrap is what covers that gap,
which is precisely why both layers are here.

The settings file lives on the host under `state/`, which the namespace hides. It is
bound read-only into the namespace at a path outside `$AB_ROOT` and passed to
`--settings`, so the policy is readable by Claude Code at startup and physically
unwritable from inside the box.

### 3.3 `resume` refuses archived boxes; `restore` brings them back.

An archived box is a read-only snapshot. `ab resume archived-thing` fails with a clear
message pointing at `ab restore`. `ab restore <name>` flips `ro=false`, moves
`archive/box_<name>` back to `boxes/box_<name>`, sets state `open`, and is then
resumable.

Restoring to the **exact original path** matters: Claude Code stores sessions under
`~/.claude/projects/<path-slug>/`, so a box that returns to its original path finds its
own conversation again. Archive and restore must therefore be a pure move-and-move-back,
never a rename.

### 3.4 The generated deny list, and what "hot-loaded" can actually mean

Three measured facts shape this (§2.3):

1. A deny glob that covers the box's own path **blocks the box from reading itself**, so
   a blanket `Read(//$AB_ROOT/boxes/**)` is unusable. Siblings must be enumerated.
2. `Write(path)` rules are silently ignored — only `Edit(path)` is matched by file
   permission checks, and it covers every file-editing tool.
3. A `--settings` file is **read once at launch and never re-read**.

So the policy is generated per box, listing every other entity by name, and **rewritten
for every box on every `new`, `delete`, `close` and `restore`** — that write is cheap
(a few hundred bytes each) and keeps the on-disk policy correct for the *next* launch of
every box.

```json
{ "permissions": { "deny": [
  "Read(//$AB_ROOT/goldens/**)",        "Edit(//$AB_ROOT/goldens/**)",
  "Read(//$AB_ROOT/archive/**)",        "Edit(//$AB_ROOT/archive/**)",
  "Read(//$AB_ROOT/state/**)",          "Edit(//$AB_ROOT/state/**)",
  "Read(//$AB_ROOT/overlay/**)",        "Edit(//$AB_ROOT/overlay/**)",
  "Read(//$AB_ROOT/boxes/box_other/**)","Edit(//$AB_ROOT/boxes/box_other/**)",
  "Read(//$AB_ROOT/boxes/box_third/**)","Edit(//$AB_ROOT/boxes/box_third/**)",
  "Bash(agent_box:*)", "Bash(ab:*)", "Bash(btrfs:*)", "Bash(sudo:*)"
] } }
```

Note what is **not** in the list: this box's own path. That omission is the whole reason
the list has to enumerate rather than glob.

> **"Hot-loaded" means loaded fresh at every launch, not reloaded into a live session.**

The distinction is measured, not assumed: a session driven over `stream-json` did not
notice a deny rule added to its settings file between turns, while a fresh session
launched against the very same file blocked the read immediately. Regeneration keeps
every box's policy correct from its next launch onward; the window where a running
session predates a newly created box is covered by bwrap, where that box does not exist
at all (§3.2).

### 3.5 Names and paths

A box created as `my_box_name` is referenced as `my_box_name` by every command
(`resume`, `close`, `restore`, `delete`, …). Its directory is `box_my_box_name`.
Goldens are symmetric: golden `endjinn` lives in `golden_endjinn`.

The prefix earns its keep: every absolute path that appears in a stack trace, a session
transcript, an agent's prompt, or a `find` result is self-describing; a stray directory
under `boxes/` is obviously not a box; and metadata directories can never collide with
a box name.

Name grammar: `[a-z0-9][a-z0-9_-]{0,63}`. The `box_`/`golden_` prefixes are an
implementation detail of the layout — the CLI never prints them and never accepts them.
Uniqueness is checked on the Claude Code *slug* of the name, not the literal string, for
the reason in §3.13.

**One flat namespace, and reuse is refused outright.** A name is unique across goldens,
open boxes, archived boxes, and boxes still pending deletion — all four at once, not
four separate namespaces. Taking a name that is held fails with a message naming the
holder. There is no `--force`, no auto-suffixing, and no `foo-2`: a tool that quietly
renames what you asked for produces boxes you cannot find again by the name you
remember.

A name becomes free again only when the thing holding it is **fully gone** — for a box,
when the reaper has finished removing the bytes, not when `delete` returns (§10).

> **The filesystem is the name registry.** There is no names table, because every name
> is already a directory.

The four places a name can live:

```
goldens/golden_<name>    boxes/box_<name>    archive/box_<name>
trash/box_<name>         trash/golden_<name>
```

Four `scandir` calls answer "is this name taken?", and they answer it from the same
thing that actually holds the bytes. A separate table would be a second record of a fact
the filesystem already states, and the interesting failure of any such pair is that they
disagree — a row saying `foo` is free while `boxes/box_foo` sits on disk is exactly the
bug that ends with a snapshot landing on top of a live box (§2.1).

Three properties come free with this, each of which the table version had to implement:

- **"Freed only when fully deleted" needs no code.** The name is held for exactly as
  long as `trash/box_<name>` exists. The reaper's final `rmdir` *is* the release — there
  is no `DELETE` to remember, and a reaper that dies mid-reap leaves the name correctly
  still held rather than incorrectly free.
- **Crash safety is automatic.** A crash between creating the subvolume and writing
  metadata leaves a directory, so the name stays taken and the orphan is visible to
  `doctor`. With a table, the same crash frees a name whose bytes still exist.
- **Trash needs no timestamp.** `trash/box_<name>` cannot collide, because the name is
  not reusable until that directory is gone. The queue file keeps a timestamp for
  ordering; the path does not need one.

What the filesystem does *not* give is atomicity, and the measured facts in §2.1 are
blunt about why: `btrfs subvolume snapshot` onto an existing path silently nests instead
of failing, so creation is not a test-and-set. Nor does any single operation span
`goldens/` and `boxes/` for the cross-kind case. So claim-and-create is serialized by
one `flock` on `state/names.lock`, held across: scan the four directories, verify the
name is free, create. It is a single-user CLI — the lock is uncontended in practice and
correct when it isn't.

Two implementation rules follow directly from §2.1 and are not optional:

- **Always check the destination path does not exist before snapshotting.** btrfs will
  not do it for you.
- **Always use `os.rename`, never shell `mv`**, for the move into `trash/` and the
  `close`/`restore` moves. `mv` nests into an existing target; `os.rename` refuses with
  `ENOTEMPTY`.

Only one thing generates a name automatically: the `<golden>-<adjective-noun>` default
offered by `ab new`. It draws from names not currently in the `name` table, so it never
*suggests* something taken — that is a property of the suggestion, not a fallback that
rescues a rejected one. Anything you type yourself is either accepted or refused.

### 3.6 One session per box. No override.

Boxes *are* the parallelism — a second session in the same box would fight over the
same working tree and the same conversation, which is precisely the thing a new box
costs 8 ms to avoid. So this is refused outright, with no `--force`.

The mechanism is a lock that cannot go stale. `agent_box resume <name>` opens
`state/boxes/<name>/session.lock`, takes `flock(LOCK_EX|LOCK_NB)`, clears `FD_CLOEXEC`,
and then `execvp`s `claude`. The open file description survives `exec`, so the lock is held
by the Claude process itself for exactly as long as it lives, and is released by the
kernel when it dies — including on `SIGKILL`, a crashed terminal, or a reboot. There is
no PID file to go stale and nothing to clean up.

The same lock gives `ls` a free liveness column: a non-blocking `flock` that fails means
that box's session is live right now.

### 3.7 No network isolation, and here is why not.

`bwrap --unshare-net` gives the namespace loopback and nothing else. That would cut off
`api.anthropic.com`, so **Claude Code could not run inside the box at all** — the
"isolated box" would be an empty room. Making it useful would mean a filtering proxy on
the host (allow the API, deny everything else), reached over a bind-mounted unix socket,
plus certificate handling for anything the agent legitimately fetches. That is a
substantial subsystem, and it protects against a threat agent_box has explicitly excluded
(§6) — the agent is trusted with the user's credentials the moment it is given them.

Decision: no network isolation. The mount-namespace layer stays; the network namespace
is left shared. Recorded here so it is a considered omission rather than an oversight.

### 3.8 No forking a box. Boxes only ever come from a golden.

`ab new` snapshots a golden, never another box. A box therefore always has exactly one
provenance — a golden name plus the golden's sync timestamp at snapshot time — which is
a single field, not a tree that has to be walked. Wanting to branch a line of work is a
signal that the work belongs in the golden, or in a git branch inside the box.

### 3.9 Goldens are edited directly; there is no `gold shell`.

An earlier draft proposed a `gold shell <name>` to drop the user into a golden for
hand-editing. Dropped: goldens are ordinary directories that the user owns, and the
isolation in §6 exists to keep *boxes* out of them, not the user. `cd "$(ab gold path
endjinn)"` and edit — no wrapper adds anything.

So a golden changes by exactly four routes:

| Route | What it is for |
|---|---|
| `ab gold new [name]` | **Create** a new golden, then run the add-item loop to populate it (§3.10) |
| `ab gold modify <name>` | **Add or remove** top-level folders, repos and files in an existing golden |
| The user, directly | Dropping a `CLAUDE.md` in the golden root, adding a scratch directory, any ordinary file work |
| `ab sync` | The only ongoing, automated route: fetch and fast-forward the golden's git repos |

`ab gold path <name>` exists purely so the third route is one keystroke away and
scriptable, the same way `ab path` works for boxes.

#### `gold modify` — the same loop, plus removal

```
$ ab gold modify endjinn
  golden endjinn — 5 top-level items, 2 git repos, 4.1G

? Action ......... ❯ Add an item…            (browse / git URL / path — §3.10)
                     Remove an item…
                     Done
? Remove ......... ❯ endjinn-cuda/   git repo   1.2G   tracked by sync
                     tools/                      88M
                     notes/                     412K
                     notes.md                    12K
  ⚠ endjinn-cuda has 3 unpushed commits on main
  ⚠ 2 open boxes came from this golden — they keep their own copies and are unaffected
? Type the item name to confirm ... endjinn-cuda
  ✓ removed endjinn-cuda/   (1.2G, 4.1s)
```

Three things this has to get right:

- **Removal is a synchronous, in-place `rm -rf`** — decided, not a placeholder. A golden
  is its own subvolume, so moving an item out of it into `trash/` fails with `EXDEV`
  (§2.0, §2.1), which rules out the reaper. It is the one operation in agent_box that can
  take seconds rather than milliseconds: roughly 4 s for a 300 k-file repo, with a
  progress indicator. The command blocks until the golden is genuinely in the state the
  user asked for.
- **A git repo is checked before it is removed**, with the same `git status --porcelain`
  and `git log @{u}..` pass that `close` uses (§7.4). Unpushed commits and dirty trees
  are reported, and removal takes a typed confirmation of the item name — not a bare
  `y`, because this destroys the only copy.
- **Existing boxes are unaffected and the prompt says so.** They are independent
  snapshots; removing a repo from the golden does not remove it from a box already made
  from it. The count is shown so the expectation is set in the direction reality goes.

Both `gold modify` and `sync` hold `state/goldens/<name>/golden.lock` for the duration,
and `new` takes it briefly before snapshotting. A box can therefore never be created from
a golden that is mid-mutation.

##### Why synchronous, when everything else defers

A background variant was designed and rejected. It would rename the item to a hidden
`.ab-trash/` **inside** the golden — legal, because that rename stays within the golden's
own `st_dev` — hold `golden.lock` while a detached worker deletes it, and return
immediately.

It was rejected for three reasons, in order of weight:

1. **It relocates the wait onto the wrong command.** Nothing is saved; a `ab new` during
   the window blocks instead. `gold modify` is rare, deliberate, and already sitting at
   a typed-name confirmation — the best possible place to spend four seconds. `ab new` is
   frequent, incidental, and would stall for reasons its user did not cause and cannot
   see.
2. **It puts tool state inside a directory the user browses.** Goldens are ordinary
   directories the user edits by hand (§3.9); a `.ab-trash` appearing in one invites
   exactly the confusion the rest of the design avoids.
3. **It adds a failure mode with teeth.** If the worker dies mid-delete, `.ab-trash`
   survives *and the lock is released*, so the next `new` snapshots the deleted item into
   a fresh box. Closing that hole means `new` must also check for and clean up
   `.ab-trash`, which is a new precondition on the hottest path in the tool.

The reaper exists because box deletion is frequent and incidental. Removing an item from
a golden is neither, so the same justification does not carry over. Synchronous is both
simpler and more honest here — when the command returns, the golden really is what it
claims to be.

Removing or adding a top-level git repo updates the `[repos]` table in
`state/goldens/<name>/meta.toml`, which is what `sync` iterates.

### 3.10 `gold new` copies, and is an interactive add-item loop.

Importing always **copies**. `/mnt/storage` and `/home` are different filesystems, so a
reflink or snapshot is not available across them anyway, and copying is the only option
that leaves the user's existing tree exactly where it was. The golden owns its copy from
that moment on.

`ab gold new` is therefore not a one-shot path argument but a loop that keeps
accepting items until told to stop. Every item lands as a **top-level entry in the
golden's root**, which is also what makes git repos automatically visible to `sync`
(§7.3).

```
$ ab gold new endjinn
  golden endjinn — /mnt/storage/agent_box/goldens/golden_endjinn
  3 items present: endjinn/  tools/  notes.md

? Add item ......... ❯ Browse for a folder or file…
                       Clone a git repository
                       Type a path
                       Done
? Repository ....... git@github.com:logancrmp/endjinn.git
  → cloning into golden root … 1.2G, branch main
  ✓ added endjinn-cuda/   (git repo — will be tracked by sync)

? Add item ......... ❯ Browse for a folder or file…
  → /home/logan/code/scratch-notes  (412 KB, 31 files)
  ✓ copied notes/
? Add item ......... Done
  golden endjinn now has 5 top-level items, 2 of them git repos
```

Both commands also take a one-shot form, so a golden can be built by a script or
over SSH without the loop:

```sh
ab gold new proj --add ~/code/thing --add git@github.com:me/repo.git
ab gold modify proj --rm old-repo --add ~/code/replacement
```

A spec is cloned when it looks like a remote (`://`, a `git@`/`ssh://`/`git://`
prefix, or a `.git` suffix that is not an existing local path) and copied otherwise.
The test is deliberately narrow in that direction: a real local directory named
`thing.git` is copied rather than mysteriously failing to clone.

Four input kinds in the loop, all equal citizens:

| Input | Behaviour |
|---|---|
| **Browse** | Native file/folder picker. `kdialog --getexistingdirectory` / `--getopenfilename --multiple` when `XDG_CURRENT_DESKTOP` contains KDE, `zenity --file-selection [--directory] [--multiple]` otherwise |
| **Git URL** | `git clone` straight into the golden root; the new repo becomes a `sync` target immediately |
| **Typed path** | Accepts a pasted absolute or `~`-relative path to a file or directory |
| **Done** | Ends the loop, prints the resulting top-level listing |

Details that matter:

- The picker is **never the only path.** It is offered when a display is present *and*
  the binary exists; over SSH or in a headless session the loop silently drops to the
  three text options rather than hanging on a dialog that will never appear. A picker
  that exits non-zero falls back the same way.
- Copies use `cp -a --reflink=auto` — a reflink when the source is already on
  `/mnt/storage`, a real copy when it comes from `/home`, and metadata preserved either
  way.
- A name collision in the golden root prompts: overwrite, rename, or skip. Never
  silently clobbers.
- **`origin` is recorded for provenance display only.** There is no drift tracking
  against the source path: the golden owns its copy, and the only ongoing update route
  is `sync` (§3.9). A folder copied in from `/home` is deliberately a snapshot in time.
- `ab setup` runs this exact loop for the first golden, so importing is learned once.

### 3.11 Age tracking, and prompts that never act on their own.

Two timestamps per box: `created_at`, and `last_accessed_at` — set when a session
attaches, and **reset by `close`**, so archiving gives a box a fresh clock.

At **14 days** idle, agent_box asks — and only asks:

| State | At 14 days idle | Never |
|---|---|---|
| open | Prompt to `close` (archive) it | Archives on its own |
| archived | Prompt to `delete` it | Deletes on its own |

Guard rails, because a tool that nags is a tool that gets aliased away:

- A box with a **live session is exempt**, however old its timestamp — liveness is the
  free `flock` probe from §3.6, so a long-running session is never mistaken for a stale
  box.
- The check runs on interactive invocations only. **Never** when stdout is not a TTY,
  never under `--json`, never in a script.
- It is rate-limited to once per 24 h via a stamp in `state/`, batched into one prompt
  covering every stale box rather than one prompt each, and always answerable with a
  single keystroke that means "not now".
- `--no-housekeeping` skips it for one invocation; a config key disables it for good.
- `ls` always *shows* the staleness marker even when the prompt is on cooldown, so the
  information is available without the interruption.

### 3.12 Memory is shared per golden, by symlink.

Every box made from the same golden should accumulate one body of knowledge. A lesson
learned in `endjinn-gpu-fix` is worth having in `endjinn-parser` tomorrow, and a box is
disposable precisely so that nothing of value should live only inside it.

Claude Code keeps per-project memory at `~/.claude/projects/<slug>/memory/`, where
`<slug>` is derived from the working directory. So:

- **`gold new` creates the shared store** at
  `~/.claude/agent_box/goldens/<golden>/memory/`.
- **`new` creates `~/.claude/projects/<box-slug>/` and symlinks `memory` at it** before
  the first launch, since Claude Code would otherwise create a real directory there.

```
~/.claude/
├── agent_box/goldens/endjinn/memory/          # the real store — one per golden
│   ├── MEMORY.md
│   └── build-command.md …
└── projects/
    ├── -mnt-storage-agent-box-boxes-box-endjinn-gpu-fix/
    │   ├── <session-uuid>.jsonl             # transcript: per box, never shared
    │   └── memory -> …/agent_box/goldens/endjinn/memory/
    └── -mnt-storage-agent-box-boxes-box-endjinn-parser/
        └── memory -> …/agent_box/goldens/endjinn/memory/
```

Verified end to end (§2.3): two directories symlinked to one store, one recalled a fact
written before the session, the other wrote a new memory that landed in the shared store
and updated the shared `MEMORY.md`. Neither symlink was replaced by a real directory.

**Only `memory/` is shared. Transcripts are not.** Each box keeps its own conversation;
what crosses between boxes is distilled knowledge, not raw history.

**`~/.claude`, not `$AB_ROOT` — and the reason only shows up under bwrap.** The
namespace mounts a tmpfs over `$AB_ROOT` (§3.2), so a store kept there would be
*invisible* from inside the box. `~/.claude` sits on the host bind and stays reachable,
which makes it the only workable location rather than merely a conventional one.

Consequences worth stating:

- **Memory outlives every box.** Delete all the `endjinn` boxes and the accumulated
  knowledge is still there for the next one. That, not the box, is where durable
  learning lives.
- **`delete` unlinks the symlink with `os.unlink` and never recurses through it.** The
  reaper only ever touches `trash/`, which contains no symlink, so the shared store is
  out of its reach by construction. The transcript directory is left behind — the
  conversation may still be worth reading — and `doctor` lists orphans for
  `doctor --fix` to remove.
- **`gold rm` prompts before removing the shared store**, because it holds the
  accumulated knowledge of every box ever made from that golden, not just the current
  ones.
- **`doctor --fix` repairs a missing store or symlink**, which is also how goldens and
  boxes created before this feature get adopted.

**Known limitation, honestly stated:** several live boxes from one golden write to one
`MEMORY.md`. Claude Code writes it directly, so agent_box cannot serialize those writes,
and a simultaneous index update can lose a line. Writes are rare and the index is
one line per memory, so in practice this is a small risk — but it is a real one, and it
is not something agent_box can fix from the outside.

### 3.13 Name uniqueness is enforced on the **slug**, not the literal name.

The slug transform is lossy: `/` and `_` both become `-`. So boxes named `my_box` and
`my-box` would map to the same `~/.claude/projects/<slug>/` — sharing a transcript
directory and a memory symlink, which is exactly the cross-contamination the whole design
exists to prevent.

The fix is one line in the check that §3.5 already performs: **a name is refused if its
slug collides with any existing entity's slug**, not merely if the literal name matches.
Slug-uniqueness implies name-uniqueness, so this replaces the earlier rule rather than
adding to it.

The grammar also drops `.`, which had no use in a box name and whose slug behaviour was
never established: **`[a-z0-9][a-z0-9_-]{0,63}`**.

### 3.14 Every y/n takes an Enter, and every new box is pre-trusted.

Two opposite adjustments to the same surface, and the difference between them is who
authored the answer.

**Confirmations do not auto-submit.** `questionary`'s default is that `y` or `n` *is*
the answer — the prompt closes on the keystroke. Every confirmation in agent_box guards
something (an archive, a delete, a sync that rewrites a golden), and each one is
preceded by output the user is still reading, so a keystroke aimed at the terminal a
moment earlier lands on a decision. `auto_enter=False` makes the letter a selection and
Enter the commit. The one prompt that already worked this way — `confirm_typed`, where
the only copy of something dies — is unchanged.

**The Claude Code trust dialog is answered before it is asked.** Every box is a fresh
absolute path, and trust is recorded per path (§2.3), so the first session in every box
opened on "do you trust the files in this folder?" — a question already answered by the
golden it was snapshotted from, re-asked for a directory agent_box created itself,
seconds earlier, and is about to hand to a sandboxed session. Nobody reads that dialog
by the third box; it only trains the reflex that the previous paragraph exists to
defeat. `resume` seeds `hasTrustDialogAccepted` for the box path before `execvpe`, under
Claude Code's own config lock, and treats every failure as a no-op — a box that misses
the seed shows the dialog once, exactly as before. Seeding on `resume` rather than
`create` means boxes made before this existed get it too, on their next entry.

### 3.15 The tab is named by a script of yours, because no one escape sequence works.

Every box gets its own terminal tab, and a tab that says `bwrap` is a tab you cannot
tell from the four beside it. Naming it looks like a one-liner — write OSC 0 and the
title changes — and for most terminals it is. Konsole is the one that matters here,
and Konsole does not work that way.

**Konsole never shows the title an application sets.** Its tab is rendered from the
profile's own *tab title format*, `%d : %n` by default — the working directory and the
foreground program. An application's own OSC 0 title is available to that format as
`%w`, and the default format does not use it. So the escape agent_box was writing was
landing correctly and being displayed nowhere; every box's tab read `boxes : bwrap`,
the same three words for all of them.

Neither half of that default is salvageable inside a box. `%n` is `bwrap`, because
bwrap *is* the process — `resume` `execvpe`s into it. And `%d` is not the box: read
from outside the namespace, bwrap's working directory resolves to the box's **parent**,
so `%d` is `boxes` for a box entered from the store and `~` for one entered from
home. The directory token cannot name the box even in principle.

What does work is `\033]50;tabtitle=…`, konsoleprofile's escape, which replaces the
*format* for that session. Its argument is a format string, so the box name goes in
literally and the tab reads `boxes : <box>` — the shape the default had, with the box
in place of the program.

**None of which belongs in agent_box.** That is one terminal's answer; the next one's
is OSC 0, and tmux and screen want their own. Which escape sequence to write is a
property of the terminal emulator you happen to use, exactly as personal and exactly as
per-machine as which editor to open (§7). So it goes where the editor script already
went: `~/.config/agent_box/title`, written with a working default on first launch,
never committed and never shipped. agent_box's part is the contract — the box name as
`$1`, its directory as `$2`, output on **stderr** (§9.1), stdout redirected to
`/dev/null` so a tab title can never become a machine value, and every failure
swallowed, because a mislabelled tab is not a reason to stop a session launching.

**Putting it back is the shell function's job.** The launch path ends in `execvpe` —
there is no agent_box left running when the session exits, so nothing on that side can
restore the tab, and a format override outlives the session that set it. The `ab`
function is the only thing still running, so it runs the same script again with no
arguments once `agent_box resume` returns. What "put it back" means is the script's
business too: Konsole's default format for the default script, whatever you set for
yours.

---

## 4. Storage layout

### 4.1 What is a subvolume and what is a plain directory

Only three kinds of thing are subvolumes, and each is created by exactly one operation:

| Path | Kind | Created by |
|---|---|---|
| `$AB_ROOT` | subvolume | `btrfs subvolume create`, once, by `setup` |
| `goldens/golden_<name>` | subvolume | `btrfs subvolume create`, by `gold new` |
| `boxes/box_<name>` | subvolume | `btrfs subvolume snapshot goldens/golden_<name> …`, by `new` |
| `goldens/` `boxes/` `archive/` `trash/` `state/` `overlay/` | **plain directories** | `mkdir`, by `setup` |
| anything inside a golden or a box | **plain files and directories** | the user, or the agent |

`archive/box_<name>` and `trash/box_<name>` are not new subvolumes — they are the *same*
subvolume the box has always been, renamed. A box is created once and never copied
again; `close`, `restore` and `delete` only move a directory entry, which is why each is
sub-millisecond regardless of how large the box is.

Because the state directories are plain directories inside the one `$AB_ROOT` subvolume,
moving a box between them is an ordinary same-subvolume rename — measured at 0.8 ms. If
they were themselves subvolumes those renames would fail, so they must not be.

Two btrfs semantics the implementation has to respect, both measured (§2.1):

- **A read-only subvolume cannot be renamed** (`EROFS`). `ro` is cleared *before* every
  move and set *after* — never the reverse.
- **Snapshotting `$AB_ROOT` does not capture the boxes and goldens inside it.** Nested
  subvolumes come out as empty directories, so a whole-store snapshot is not a backup;
  backing up a golden means snapshotting that golden.

```
$AB_ROOT/                              # /mnt/storage/agent_box — itself a subvolume
├── goldens/
│   └── golden_<name>/                 # subvolume
├── boxes/
│   └── box_<name>/                    # rw snapshot of a golden
├── archive/
│   └── box_<name>/                    # ro snapshot
├── trash/
│   ├── box_<name>/                    # renamed here on delete; the reaper's problem now
│   └── golden_<name>/                 # a deleted golden, awaiting the same reaper
├── overlay/
│   ├── CLAUDE.md                      # inherited by every box, read-only bind (§5)
│   └── settings.json                  # static deny rules, shared by all boxes
└── state/
    ├── ssh_config                     # host ssh config, flattened + user-owned (§2.4)
    ├── boxes/<name>/                  # per-box metadata, never inside the box (§8)
    │   ├── meta.toml                  #   authoritative scalars
    │   ├── settings.json              #   generated deny policy (§3.4)
    │   ├── BOX.md                     #   appended to the system prompt
    │   └── session.lock               #   flock held by claude (§3.6)
    ├── goldens/<name>/
    │   ├── meta.toml                  #   created_at, last_synced, origin, [repos]
    │   └── golden.lock                #   held by modify and sync; taken by new (§3.9)
    ├── names.lock                     # serializes claim-and-create (§3.5)
    ├── queue/<ts>-<name>.job
    ├── reaper.lock
    └── reaper.log
```

Everything is on one filesystem so `mv` into `trash/` is atomic (measured: 0.8 ms).

> **All per-box metadata lives outside the box subvolume.** Nothing agent_box needs is
> inside the snapshot: an agent cannot rewrite its own bookkeeping, goldens stay free of
> tool droppings, and the `state/` tree is not even present inside a box's namespace.

`$AB_ROOT` is recorded once in `~/.config/agent_box/root`. It is deliberately **not** an
environment variable — a file cannot be inherited stale by a long-lived shell, cannot be
clobbered by one caller for another, and is readable by the completion function without
spawning a process.

---

## 5. CLAUDE.md inheritance — verified, and its sharp edges

**Verified:** a `CLAUDE.md` in a parent directory *is* inherited across a subvolume
boundary. Discovery walks the directory tree and does not care about `st_dev`.

Left alone, that yields free inheritance: `$AB_ROOT/CLAUDE.md` would apply to every box
and could not be edited from inside one. But it comes with three problems:

1. **`bwrap` hides it.** The `--tmpfs $AB_ROOT` that makes siblings vanish also makes
   `$AB_ROOT/CLAUDE.md` vanish. (Confirmed: under bwrap the test session no longer knew
   the magic word.)
2. **Upward discovery does not stop at `$AB_ROOT`.** A `CLAUDE.md` in `/mnt/storage/`,
   or `$HOME/CLAUDE.md`, or anywhere above, leaks into every box. That is an invisible,
   action-at-a-distance influence on every agent.
3. **`~/.claude/CLAUDE.md` always loads** regardless of path — the user's global memory
   is in every box whether or not that is wanted.

Design:

- Ship the shared rules as `$AB_ROOT/overlay/CLAUDE.md` and bind it into the namespace
  **read-only** at `$AB_ROOT/CLAUDE.md` — verified end to end with a real session
  (§2.4):
  ```
  --ro-bind $AB_ROOT/overlay/CLAUDE.md $AB_ROOT/CLAUDE.md
  ```
  It is inherited *and* physically unwritable from inside the box — strictly better than
  relying on a deny rule, and confirmed rather than assumed: bwrap creates the mountpoint
  on the fresh tmpfs, the file reads normally, a write returns `EROFS`, and a live
  session found and obeyed it.
- Per-box instructions go through `--append-system-prompt-file $AB_ROOT/state/boxes/<name>.md`,
  which is explicit, ordered, and outside the box.
- `doctor` warns about any `CLAUDE.md` found on the path from `/` down to `$AB_ROOT`,
  since those leak into every box.
- `~/.claude/CLAUDE.md` **stays loaded** inside boxes. It carries genuinely useful
  global preferences, and suppressing it (`--bare`, or masking the path) would take
  those away to solve a problem nobody has. `doctor` lists it among the files that reach
  every box, so its influence is visible rather than surprising.

---

## 6. Isolation architecture, assembled

Four layers, in descending order of how much weight they carry.

**1. Mount namespace (bwrap) — the actual boundary.** Siblings and goldens are absent,
not denied. Verified against runtime-constructed Bash paths.

**2. Subvolume boundary — the git ceiling.** Each box is its own `st_dev`, so git
refuses to walk out of it: an agent in a non-repo subdirectory gets "not a git
repository", never the golden's repo. Accidental `git commit`/`git clean` against the
wrong tree becomes impossible rather than merely unlikely. This holds *inside* the
namespace too, where the box is additionally a bind mount.

**3. `GIT_CEILING_DIRECTORIES=$AB_ROOT`** — belt and braces for tools that set
`GIT_DISCOVERY_ACROSS_FILESYSTEM`, or that use libgit2/gitoxide, whose boundary
behaviour differs from git's. Set in the launched process's environment only; nothing
persistent.

**4. Claude Code deny rules** — static, tiny, non-path-based (§3.4). Honest status: a
speed bump, documented as such.

### What this deliberately does not do

The agent still runs as the user, with the user's network, SSH agent, and cloud
credentials. It can `curl` anywhere and push to any remote it has keys for. agent_box
contains boxes *from each other*; it does not contain the agent from the world. §3.7
records why network isolation is not the cheap add-on it first appears to be.

---

## 7. Command surface

Real binary is `agent_box`; `ab` is the shell function (§9).

```
ab new [name] [--golden G] [--no-sync] [--no-launch]
ab ls [--json]                  # and `ab` with no arguments at all
ab resume <name>
ab cd [name]                    # move the caller's shell into a box, no session
ab close [name]
ab restore [name]               # archived → open
ab delete <name>... [--yes]
ab sync [golden]
ab gold new [name] [--add PATH|URL]...     # create a golden and populate it
ab gold modify <name> [--add …] [--rm …]   # add or remove items
ab gold ls | rename <old> <new>
ab gold rm <name>               # rename to trash/ + reaper, like a box; warns about
                                # shared memory and any boxes derived from it
ab gold path <name>             # print a golden's directory, for direct editing
ab edit [name]                  # open a box in your own editor script
ab path <name>                  # print a box's directory, nothing else
ab setup | update | doctor
ab reaper status | drain
ab shell-init zsh | completions zsh
```

Every command with a required argument is **interactive when it is omitted**: a fuzzy
picker over the entities valid for *that* command (open boxes for `resume`/`close`,
archived for `restore`, goldens for `sync`), with prompts and defaults for new values.

### 7.1 `new`

```
$ ab new
? Box name .......... endjinn-gpu-fix          ← no default; validated as you type
? Golden ............ ❯ endjinn   (3 repos, synced 2h ago)
                        webapp    (1 repo,  synced 6d ago)  ⚠ stale
                        scratch   (no repos)
? Sync golden first?  Yes  (fetch + ff 3 repos)   ← y/n selects, Enter commits
  ✓ synced endjinn (2 repos updated)
  ✓ snapshot boxes/box_endjinn-gpu-fix         (8ms)
  ✓ session bound: endjinn-gpu-fix
  → entering box
```

**Name first.** The name is the only answer that is wholly the user's; asked after the
golden picker it read as a property of the golden, which is exactly backwards — the box
is the thing being made and the golden is where it comes from. Everything else follows
from the name: which golden, then whether to sync it.

Steps: name → resolve golden → optional sync → `btrfs subvolume snapshot goldens/golden_G
boxes/box_N` (under `state/names.lock`, §3.5) → write `state/boxes/N.md` → insert DB
row → print the box directory on **stdout** (everything above went to stderr) so the shell
function can `cd`.

### 7.2 `ls`

```
GOLD IMAGES
    NAME     SYNCED    CONTENTS
 ●  endjinn  2h ago    endjinn, endjinn-cuda, tools, notes.md
 ●  webapp   ⚠ 6d ago  webapp
 ●  scratch  never     notes/, snippets/

BOXES                                       1 live · 5 total · 2 archived
    NAME              STATE     GOLD     CREATED  LAST USED
 ●  endjinn-gpu-fix   live      endjinn  2h ago   now
 ▷  endjinn-parser    active    endjinn  1d ago   1d ago
 ○  webapp-css        new       webapp   4d ago   never
 ⛁  endjinn-oom-hunt  archived  endjinn  1mo ago  closed 3d ago
 ⛁  webapp-spike      archived  webapp   2mo ago  closed 2w ago

  1 delete pending · reaper running
```

A golden's row shows what it *holds* rather than statistics about it: repo count,
size and box count were numbers nobody acted on, and the contents are what you check
before snapshotting one. Long lists are trimmed with `+N more` so a single crowded
golden cannot push the other columns off screen.

Open and archived boxes share one table with a **state** column, because they are the
same objects at different points in one lifecycle and splitting them made the archived
ones easy to forget. `live` a session is attached right now, `active` open and resumed
before, `new` never opened, `archived` read-only. Rows sort live first, then open, then
archived — most actionable at the top.

`ls` must stay instant no matter how many boxes exist, so nothing in it is computed
synchronously. The live/idle state is the one live probe, and it is a non-blocking
`flock` per box — microseconds (§3.6).

Neither **size** nor **git status** is a column. Both were the same mistake in two
shapes: a number that had to be measured, cached, aged and refreshed, in a list whose
job is "which boxes exist and which am I using". Size in particular was answering a
question about the *filesystem* — `btrfs filesystem du` is still there to ask directly
when that is the actual question — in a view about *work*. Removing it took the cache,
its TTL, its `cache.toml`, and the `--long` flag that existed only to bypass them.

### 7.3 `sync`

For each **top-level** entry of a golden that is a git repo:
`git fetch --all --prune`, then fast-forward the checked-out branch only
(`git merge --ff-only @{u}`). Never merge, never rebase, never touch a dirty tree —
report and skip. Records `last_synced` and per-repo HEAD.

Edge cases are all "report and skip", never guess: a repo with **no upstream** for its
checked-out branch, a **detached HEAD**, and **submodules** — `git submodule update` is
never run implicitly, since it can discard work in a submodule that the top-level status
does not show. Each appears in the sync summary with the reason it was skipped.

Syncing is always safe with boxes open: snapshots are already independent, and existing
boxes simply stay at the older content.

### 7.4 `close` / `restore` / `delete`

- **close**: archives, and asks nothing. It once walked every top-level git repo for
  uncommitted, untracked and unpushed work and made you confirm past it — but `close`
  destroys nothing. The box is still there and `ab restore` brings it back writable, so
  the warning was about work that was never at risk, on the one command you reach for
  when you are *done* thinking about a box. It also could not be trusted: loose files
  outside a repo are not detectable, so the prompt had to disclaim its own coverage.
  The confirmation that guards work belongs on `delete`, and that is the only place it
  is now. So: **in this order**, `os.rename(boxes/box_N → archive/box_N)`, *then*
  `btrfs property set ro true`. The reverse fails — a read-only subvolume cannot be
  renamed (§2.1). Finally record `closed_at` and **reset `last_accessed_at`** (§3.11).
- **restore**: the exact inverse in mirrored order — `ro false` **first**, then
  `os.rename(archive/box_N → boxes/box_N)`, back to the original path (§3.3).
- **delete** (a box): never blocks — see §10.
- **`gold rm`**: also never blocks, by the same mechanism. A golden's name lives in
  `goldens/`, which shares the root subvolume's `st_dev`, so
  `os.rename(goldens/golden_N → trash/golden_N)` is the same 0.8 ms rename `delete` uses
  on a box, and the same reaper frees the bytes. First it warns about two things: the
  golden's **shared memory store** (§3.12), which holds the accumulated knowledge of
  every box ever made from it, and any **existing boxes** derived from it — which keep
  working, being independent snapshots, but whose recorded provenance now names a golden
  that is gone. `ls` shows those as `endjinn (deleted)`.

---

## 8. Metadata — plain files, no database

An earlier draft used SQLite. Once the filesystem became the registry (§3.5), the
database had almost nothing left to do, and what remained did not justify it: a schema
to migrate on every `update`, a WAL, transaction reasoning, and a whole class of
"row disagrees with directory" reconciliation. What actually needs storing is a handful
of scalars per box.

So each box gets a directory of small files beside it — never inside it:

```
state/boxes/<name>/
├── meta.toml            # authoritative, small, hand-editable
├── settings.json        # generated deny policy (§3.4)
├── BOX.md               # appended to the system prompt
└── session.lock         # flock held by the claude process (§3.6)
```

```toml
# meta.toml
session_id       = "8f14e45f-ea8f-4b3d-9c2a-1d7e6b0a5c33"
golden           = "endjinn"
created_at       = 1787248980          # snapshot time
golden_synced_at = 1787240000          # golden's last_synced when snapshotted
last_accessed_at = 1787301122          # set on resume; reset by close (§3.11)
resume_count     = 4
closed_at        = 0
notes            = ""
```

Goldens get the same treatment: `state/goldens/<name>/meta.toml` holds `created_at`,
`last_synced`, `origin`, and a `[repos]` table of per-repo branch and HEAD — the table
`sync` iterates, and the one `gold modify` updates when a repo is added or removed.

Why this is better here, not merely simpler:

- **It matches the registry model.** The directory is the fact; these files annotate it.
  A metadata directory with no matching subvolume is obviously stale; a subvolume with no
  metadata directory is a real box that `doctor --fix` re-annotates with defaults.
- **Nothing to migrate.** `update` adds a key with a default and reads old files
  unchanged. There is no schema version.
- **Repairable by hand.** When something is wrong at 2 a.m. the fix is `$EDITOR`, not a
  SQL client.
- **Concurrency is already solved.** Every write happens under a lock the design already
  has — `names.lock` for create/delete, the per-box lock for session state — and each
  file is written atomically (temp file, `os.rename` into place).

`created_at` is stored rather than derived: btrfs birth time is **inherited by
snapshots**, so a box's btime is its golden's, not its own — measured, and a trap worth
recording.

### 8.1 Sizes and caches, without privilege

`btrfs filesystem du -s <path>` reports **Total / Exclusive / Set shared** and runs
unprivileged — measured at 71 ms over 10 000 files, no qgroups and therefore no `sudo`
(§3.0). *Exclusive* is the interesting figure: what a box costs beyond the golden it
came from.

agent_box does not show it. 71 ms is cheap once and too slow ten times over, so it
never sat on the `ls` path directly — it went through a `cache.toml`, an mtime check,
a TTL, and a `--long` flag to force a refresh, which is a great deal of machinery for a
column nobody acted on (§7.2). All of it is gone, and `btrfs filesystem du` is one
command away for the rare moment the question is really about bytes.

Derived and never stored: session liveness (a non-blocking `flock`, §3.6), and session
last-activity (mtime of `~/.claude/projects/<slug>/<uuid>.jsonl`).

There is no index or mirror file to maintain: completion globs the registry directories
directly (§9.2), so there is nothing that can drift.

## 9. Shell integration

### 9.1 The `ab` function

`agent_box` is a normal binary and cannot change its caller's directory. The `mp` pattern
solves this cleanly — a shell-level wrapper that asks a real binary for a *fact* by
command substitution and does the `cd` itself. No environment variables, no eval of
generated code, no temp-file handoff.

One deviation from `mp`: **a shell function, not `alias ab='. ab'`.** A function also
runs in the current shell (so `cd` persists), but an aliased-to-`source` command breaks
`compdef` — zsh expands the alias and tries to complete `source` instead of `ab`, which
would cost us the tab completion in §9.2 or force `setopt COMPLETE_ALIASES` globally on
the user's shell. A function has neither problem and cannot be shadowed by a stray
`ab` on `$PATH`.

```zsh
ab() {
  case "$1" in
    new)
      local name
      name="$(command agent_box new "${@:2}" --print-name)" || return $?   # UI on stderr
      [[ -n $name ]] || return 0                                        # aborted / --no-launch
      ab resume "$name"
      ;;
    resume)
      [[ -n $2 ]] || { command agent_box resume; return $?; }              # picker, then re-enter
      local dir
      dir="$(command agent_box path "$2")" || return $?
      cd -- "$dir" || return $?
      command agent_box resume "$2"
      ;;
    *) command agent_box "$@" ;;
  esac
}
```

Three pieces, all of them ordinary user-facing commands — there is deliberately no
`attach`, and nothing infers a box from the current directory. **A resume always names
the box it is resuming.**

- `agent_box path <name>` — the pure query, the direct analogue of `mpMap --fetch`. Prints
  one line and nothing else, so it is equally usable inline: `ls "$(agent_box path
  gpu-fix)"`.
- `agent_box resume <name>` — does the real work: takes the single-session lock (§3.6),
  `chdir`s into the box itself, and `execvp`s `claude` inside the bwrap wrapper. It is
  correct on its own, without the shell function; run directly it simply leaves your
  shell where it was, and says so in one line.
- `agent_box new … --print-name` — creates the box, writes every human-facing byte to
  **stderr**, and prints the final name on stdout. The function then hands off to
  `ab resume <name>`, so creation and resumption share one code path instead of two.

The `cd` happens *before* the session starts, so the shell is left in the box even if
the launch fails or you interrupt it.

Installed by `agent_box setup` as a marker-delimited block in `~/.zshrc`:

```zsh
# >>> agent_box >>>
eval "$(agent_box shell-init zsh)"
# <<< agent_box <<<
```

### 9.2 Tab completion

Every command completes, and each completes **only the names valid for it**:

| Command | Completes |
|---|---|
| `ab resume`, `ab close` | open boxes |
| `ab restore` | archived boxes |
| `ab delete`, `ab path` | open + archived boxes |
| `ab sync`, `ab gold modify/rm/rename/path`, `ab new --golden` | goldens |
| `ab sync`, `ab gold modify/rm/rename/path`, `ab new --golden` | goldens |
| `ab gold new` | a new name (the add loop handles items itself) |
| `ab`, `ab gold`, `ab reaper` | subcommands, with descriptions |
| `--flags` | per-subcommand, with descriptions |

The `_agent_box` completion function is a **pure zsh glob over the directories that are
already the registry** (§3.5) — no Python process, no index file, and nothing that can
drift, because it reads the same thing that defines the answer:

```zsh
_ab_names() {           # $1 = boxes | archive | goldens
  local root; root="$(<~/.config/agent_box/root)"
  case $1 in
    goldens) print -l $root/goldens/golden_*(N:t) | sed 's/^golden_//' ;;
    *)       print -l $root/$1/box_*(N:t)         | sed 's/^box_//'    ;;
  esac
}
```

The `(N)` glob qualifier makes an empty directory produce nothing instead of an error —
verified. Instant no matter how many boxes exist.

`agent_box completions zsh` emits the function; `setup` writes it to
`~/.local/share/zsh/site-functions/_agent_box` (creating and adding to `$fpath` if
needed), and the shell-init block ends with `compdef _agent_box ab agent_box`.

---

## 10. The reaper

`delete` never blocks:

1. If the box is archived, `btrfs property set ro false` — a read-only subvolume cannot
   be renamed (§2.1), so this belongs here in `delete`, not later in the reaper.
2. `os.rename` into `trash/` — atomic, same filesystem, 0.8 ms. Never shell `mv`, which
   nests into an existing target instead of refusing (§2.1). Boxes move from `boxes/` or
   `archive/` to `trash/box_N`; **a whole golden moves from `goldens/` to
   `trash/golden_N` by exactly the same rename**, since both source directories share the
   root subvolume's `st_dev` (§2.0).
3. Write `state/queue/<ts>-N.job`.
4. Try `flock -n state/reaper.lock`.
   - **Acquired** → spawn a detached reaper (`setsid`, double-fork, stdio → `reaper.log`)
     and hand it the lock.
   - **Not acquired** → a reaper is alive and will pick the job up.
5. Return.

> **Why this cannot lose a job.** The job file is written *before* the lock is
> attempted, and a running reaper re-scans the queue *while still holding the lock*,
> exiting only if it is empty. A job enqueued before a failed lock attempt therefore
> cannot be missed, and there is no window where the producer declines to start a reaper
> and the reaper declines to see the job.

The reaper's final `rmdir` of `trash/box_N` **is** the release of the name (§3.5) —
there is no separate bookkeeping step, and a reaper that dies mid-reap leaves the name
correctly still held. Until that rmdir the box is gone from `ls` but its name is still
refused, and the message says why.

The reaper draws no distinction between a `trash/box_*` and a `trash/golden_*` entry:
both are subvolumes whose bytes need freeing, and both release their name when the final
`rmdir` completes.

Reaping is `rm -rf <dir>/* && rmdir <dir>`, which handles nested subvolumes correctly
(§2.1), upgrading to `btrfs subvolume delete -R` when the mount has
`user_subvol_rm_allowed`. Everything arriving in `trash/` is already writable, because
`delete` cleared `ro` before it could move it there.

`trash/` is scanned directly by `reaper drain`, so the queue is a hint and never a
source of truth — a crash between the rename and the queue write loses nothing. This is
the same principle as §3.5: the directory is the fact, everything else is an
accelerator.

Deleting a box with a live session warns and requires `--yes`. A box name is blocked for
reuse while its row is `deleting`, and freed by the reaper.

---

## 11. `setup`, `update`, `doctor`

`agent_box setup` — idempotent, re-runnable, and honest about what it cannot do without
privileges:

1. Detect btrfs candidates and recommend one (`/mnt/storage/agent_box` on this machine,
   with the reasoning from §3.1 shown).
2. Create `$AB_ROOT` subvolume and skeleton; write `~/.config/agent_box/root`.
3. Check `bwrap` and unprivileged user namespaces; **refuse to proceed without them**
   rather than silently degrading to permission-rule-only isolation.
4. Install the `~/.zshrc` block and the completion function.
5. Offer to import a first golden.
6. Never ask for privilege. Per §3.0 the whole tool runs unprivileged; `setup` has no
   root step to offer, and **agent_box never invokes `sudo`.**

`agent_box update` — `pipx upgrade agent_box`, then print the changelog delta. There are no
schema migrations to run: new metadata keys read as their defaults from older files
(§8). Refuses while a reap is still in progress.

`agent_box doctor` — btrfs present and version; unprivileged snapshot works; which delete
path is active, mentioning the optional `user_subvol_rm_allowed` speed-up exactly once
and never prompting for it; `bwrap` and userns; `claude` on `$PATH`; zsh hook and completions
installed; `state/` metadata reconciled against the subvolumes that actually exist (§8);
**and every `CLAUDE.md` on the path from
`/` down to `$AB_ROOT`**, since each of those leaks into every box (§5).

---

## 12. Packaging

- Python ≥3.11, `pipx install git+https://github.com/logancrmp/agent_box`.
- Entry point `agent_box`. Dependencies kept small: `click`, `rich`, `questionary`. No
  database driver — `tomllib` is in the standard library, and writing TOML back is a few
  dozen lines for the handful of scalar types used (§8).
- No btrfs bindings — shell out to `btrfs-progs`, preferring `--format json`.

---

## 13. Failure modes

| Failure | Behaviour |
|---|---|
| Snapshot fails midway | No DB row written; orphan subvolume swept by `reaper drain` |
| Crash between `mv` to trash and queue write | `drain` scans `trash/` directly; nothing lost |
| `gold rm` on a golden that still has boxes | Allowed after a warning — boxes are independent snapshots and keep working. Their provenance shows `<golden> (deleted)` |
| Golden contains a **nested subvolume** | btrfs snapshots do not recurse — nested subvols appear as empty dirs in the box. `gold new` detects and refuses |
| Box name reused after delete | `trash/box_<name>` still exists, so the name is still taken. The reaper's `rmdir` frees it (§3.5) |
| Two `ab new` calls racing on the same name | Serialized by `state/names.lock`; the loser gets a clear message. btrfs would **not** have caught it — snapshot onto an existing path nests rather than failing (§2.1) |
| Crash between snapshot and metadata write | The subvolume exists, so the name stays taken; `doctor --fix` writes the missing `meta.toml` with defaults |
| `state/boxes/<name>/` with no matching subvolume | Stale annotation, reported by `doctor` and removed by `doctor --fix` |
| `~/.claude/projects/<slug>/memory` is a real directory, not a symlink | A session ran before agent_box linked it. `doctor --fix` merges its contents into the golden's shared store and replaces it with the symlink |
| Golden's shared memory store missing | `doctor --fix` recreates it; boxes keep working, they just start empty |
| `new` racing a `gold modify` on the same golden | `new` waits on `state/goldens/<name>/golden.lock`, so no box is ever snapshotted from a half-mutated golden (§3.9) |
| `gold modify` interrupted mid-`rm -rf` | The golden is left short some files. `doctor` reports the mismatch against `[repos]`; re-running the removal finishes it |
| Two live boxes of one golden write `MEMORY.md` at once | A line can be lost. Unfixable from outside Claude Code; recorded in §3.12 rather than papered over |
| Host has no `/etc/ssh/ssh_config`, or it cannot be read | No bind; ssh runs on its built-in defaults. With no includes to perm-check there was nothing to fix (§2.4) |
| Claude Code's global config locked, unparseable, or absent when a box launches | The trust seed silently does nothing and the session opens on the dialog once, exactly as it did before the seed existed (§3.14) |
| Claude session transcript missing or empty | Treated as a session that has never run, so `resume` launches with `--session-id` and starts fresh rather than failing on `--resume` |
| Two `ab` invocations racing on one box | The per-box `session.lock`, plus `names.lock` for anything that creates or removes (§3.5, §3.6) |
| `bwrap` unavailable or userns disabled | Hard failure with instructions — never a silent downgrade |
| `resume` on a box that already has a session | Refused, naming the live session. No override (§3.6) |
| Terminal killed or machine rebooted mid-session | The session lock is an `flock` held by the Claude process itself, so the kernel releases it. Nothing to clean up (§3.6) |

---

## 14. Decisions index, and what is deferred

Every question raised across fourteen drafts of review, and where the answer lives.
**Nothing is undecided and nothing blocks implementation.**

| Question | Decision | Where |
|---|---|---|
| Loop device or plain subvolume | Subvolume on the second NVMe; a loop image buys only O(1) deletes and costs double CoW | §3.1 |
| Privilege model | Zero root, ever — not even a one-time setup step | §3.0 |
| bwrap or permission rules | **Both.** They fail in opposite directions and neither is redundant | §3.2 |
| Can deny rules hot-reload? | No — measured. Settings bind at launch; bwrap covers the running-session gap | §2.3, §3.4 |
| `~/.claude/CLAUDE.md` inside boxes | Keep it loaded; `doctor` makes its reach visible | §5 |
| qgroups for size reporting | No — needs root; unprivileged `btrfs filesystem du -s` instead | §3.0, §8.1 |
| Two sessions in one box | Never, and no override exists | §3.6 |
| Network isolation | No — `--unshare-net` would cut off the Claude API entirely | §3.7 |
| Forking a box | No — boxes only ever come from a golden | §3.8 |
| Name reuse | Refused outright; one flat namespace, checked on the *slug* | §3.5, §3.13 |
| A names table | No — the four registry directories already are the registry | §3.5 |
| A database at all | No — per-entity TOML; the filesystem holds existence | §8 |
| An `attach` command | No — `resume <name>` always names its box | §9.1 |
| `ab gold shell` | Dropped — goldens are ordinary directories the user edits | §3.9 |
| `gold new` semantics | Copy, via an interactive add-item loop | §3.10 |
| `gold modify` scope | Add or remove items in an existing golden | §3.9 |
| `gold rm` mechanics | Rename to `trash/` + reaper — identical to deleting a box | §2.0, §7.4 |
| Removing an item from a golden | Synchronous in-place `rm -rf`; `EXDEV` rules out the reaper | §3.9 |
| Closing with unpushed work | Nothing — `close` is reversible; the confirmation lives on `delete` | §7.4 |
| A size column in `ls` | Dropped, with its cache, TTL and `--long` flag | §7.2, §8.1 |
| y/n prompts | Letter selects, Enter commits — never auto-submit | §3.14 |
| Claude Code's trust dialog | Pre-answered per box, best effort, under Claude Code's lock | §3.14, §2.3 |
| Naming the terminal tab | A user script, not a built-in escape — Konsole shows only its own format | §3.15 |
| ssh broken by the user namespace | Flatten the host's `ssh_config` into a user-owned copy and bind it over the original | §2.4 |
| Archive retention | Never automatic; prompt at 14 days idle, clock reset by `close` | §3.11 |
| `sync` edge cases | Report and skip; never implicit `git submodule update` | §7.3 |
| Shared memory | Per golden, by symlink into `~/.claude` | §3.12 |

### Deferred, not undecided

Recorded so they are not rediscovered as surprises. Neither needs answering to start
building.

1. **Cross-golden memory.** Sharing is per golden, which is the right default. Whether
   there should *also* be a global store every box sees — genuinely universal
   preferences, as distinct from project knowledge — is unanswered.
   `~/.claude/CLAUDE.md` already covers some of that ground (§5), so this may need
   nothing at all.
2. **Per-golden settings.** `gold modify` is about *contents* (§3.9), which leaves
   nowhere to set per-golden behaviour — a golden wanting a different model, permission
   mode, or its own `BOX.md`. Nothing needs it yet; when something does, the natural home
   is a `[settings]` table in the golden's `meta.toml` rather than another subcommand.

### Known limitations, stated rather than hidden

- **Deny rules are evadable from Bash** by constructing a path at runtime (§2.3). bwrap
  is what actually contains a box; the rules are a second layer.
- **The agent is not contained from the world.** It runs as the user, with the user's
  network and credentials (§6).
- **Concurrent `MEMORY.md` writes can lose a line** when several boxes of one golden are
  live. Claude Code writes it directly, so agent_box cannot serialize it (§3.12).
- **A whole-store snapshot is not a backup** — nested subvolumes are not captured (§2.1).
