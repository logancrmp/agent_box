"""The agent_box command line.

Two output rules hold everywhere, because the `ab` shell function depends on them:
every human-facing byte goes to **stderr**, and stdout carries only the one machine
value a command promises (a name, a path, or JSON).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import click

from agent_box import (
    btrfs, config, gitinfo, interactive, memory, meta, reaper, registry,
    sandbox, ui,
)
from agent_box import boxes as boxes_mod
from agent_box import goldens as goldens_mod
from agent_box import setup as setup_mod
from agent_box import version_line
from agent_box.errors import AgentBoxError


def _fail(exc: AgentBoxError) -> None:
    ui.error(str(exc), exc.hint)
    raise SystemExit(1)


class Group(click.Group):
    """Keep subcommands in the order they are defined, not alphabetically."""

    def list_commands(self, ctx):
        return list(self.commands)


@click.group(cls=Group, invoke_without_command=True, no_args_is_help=False,
             context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version_line(), prog_name="agent_box")
@click.pass_context
def main(ctx: click.Context) -> None:
    """Parallel, isolated agentic workspaces backed by btrfs snapshots."""
    # A bare `ab` is a glance at the store, not a request for documentation: what
    # exists is the thing you want to see, and `-h` is right there when it isn't.
    if ctx.invoked_subcommand is None:
        ctx.invoke(ls_cmd)


# ---------------------------------------------------------------- boxes

@main.command()
@click.argument("name", required=False)
@click.option("--golden", "-g", help="Golden to snapshot from.")
@click.option("--no-sync", is_flag=True, help="Skip syncing the golden first.")
@click.option("--no-launch", is_flag=True, help="Create the box but do not start a session.")
@click.option("--print-name", is_flag=True, help="Print the created box name on stdout.")
def new(name, golden, no_sync, no_launch, print_name):
    """Create a box from a golden."""
    try:
        available = goldens_mod.all_goldens()
        if not available:
            raise AgentBoxError("no goldens yet", hint="`ab gold new` to make one")

        if not golden:
            if len(available) == 1:
                golden = available[0].name
            else:
                import questionary
                choices = [
                    questionary.Choice(
                        title=f"{g.name:<18} {len(g.repos)} repo(s), synced {ui.ago(g.meta.get('last_synced'))}",
                        value=g.name)
                    for g in available
                ]
                golden = interactive.select("Golden", choices)
                if not golden:
                    return
        golden_obj = goldens_mod.load(golden)

        if not name:
            # Validated as it is typed: an empty, malformed or taken name is
            # rejected in the prompt rather than after the user has committed to it.
            name = interactive.text(
                "Box name",
                validate=lambda value: registry.name_error(value) or True,
            )
            if not name:
                return
            name = name.strip()
        registry.assert_available(name)

        if not no_sync and golden_obj.repos:
            if interactive.confirm(f"Sync {golden} first? ({len(golden_obj.repos)} repos)",
                                   default=True):
                _do_sync(golden_obj)

        ui.step(f"snapshotting {golden} → {name}")
        started = time.time()
        box = boxes_mod.create(name, golden)
        ui.ok(f"box {name} created ({(time.time() - started) * 1000:.0f}ms)")
        ui.info(f"memory shared with all {golden} boxes")

        if print_name:
            click.echo(name)
        if no_launch:
            ui.info(f"not launching; `ab resume {name}` when ready")
    except AgentBoxError as exc:
        _fail(exc)


@main.command()
@click.argument("name", required=False)
def resume(name):
    """Enter a box and reattach its session."""
    try:
        if not name:
            open_boxes = [b for b in boxes_mod.all_boxes(states=("open",))]
            if not open_boxes:
                raise AgentBoxError("no open boxes", hint="`ab new` to make one")
            import questionary
            choices = [
                questionary.Choice(
                    title=f"{b.name:<24} {b.golden:<12} {'live' if b.live else ui.ago(b.meta.get('last_accessed_at'))}",
                    value=b.name)
                for b in open_boxes
            ]
            name = interactive.select("Resume which box", choices)
            if not name:
                return

        # Refusing here rather than in the shell wrapper keeps the rule in one place.
        for entity in registry.scan():
            if entity.name == name and entity.state == "archived":
                raise AgentBoxError(
                    f"box {name!r} is archived and cannot be resumed",
                    hint=f"`ab restore {name}` first",
                )

        continuing = boxes_mod.session_started(name)
        argv, env, path = boxes_mod.resume_argv(name)
        handle = boxes_mod.take_session_lock(name)   # released by the kernel on exit
        boxes_mod.mark_resumed(name)
        ui.step(f"{'reattaching to' if continuing else 'starting'} session {name}")

        if Path.cwd() != path:
            ui.info(f"session runs in {path}")
            ui.info("your shell stays put — use `ab resume` (not `agent_box`) to move it")

        os.chdir(path)
        ui.set_terminal_title(name)                  # the tab reads as the box
        sys.stderr.flush()
        os.execvpe(argv[0], argv, env)               # we become claude; the lock rides along
    except AgentBoxError as exc:
        _fail(exc)


@main.command()
@click.argument("name", required=True)
def path(name):
    """Print a box's directory. Nothing else."""
    try:
        entity = registry.find(name, kind="box", states=("open", "archived"))
        click.echo(str(entity.path))
    except AgentBoxError as exc:
        _fail(exc)


@main.command(name="cd")
@click.argument("name", required=False)
def cd_cmd(name):
    """Move your shell to a box's directory.

    Only the `ab` function can move a shell, so the work here is to print the path
    and let it do the `cd`. Running `agent_box cd` directly can only tell you where
    the box is.
    """
    try:
        name = name or _pick_box(("open", "archived"), "Enter which box")
        if not name:
            return
        entity = registry.find(name, kind="box", states=("open", "archived"))
        # A tty on stdout means no `$(...)` is reading this, so no shell is going to
        # move — say so rather than looking like it worked.
        if sys.stdout.isatty():
            ui.warn("your shell stays put — use `ab cd` (not `agent_box cd`) to move it")
        elif entity.state == "archived":
            ui.info(f"{name} is archived and read-only")
        click.echo(str(entity.path))
    except AgentBoxError as exc:
        _fail(exc)


@main.command(name="edit")
@click.argument("name", required=False)
def edit_cmd(name):
    """Open a box in your editor.

    Runs your own script at ~/.config/agent_box/editor with the box directory as its
    only argument. The first run writes a default that opens Sublime Text; edit it
    for any other editor.
    """
    try:
        name = name or _pick_box(("open", "archived"), "Edit which box")
        if not name:
            return
        entity = registry.find(name, kind="box", states=("open", "archived"))
        script, created = setup_mod.ensure_editor_script()
        if created:
            ui.info(f"wrote a default editor script at {script}")
            ui.info("edit it to use something other than Sublime Text")
        if entity.state == "archived":
            ui.warn(f"{name} is archived and read-only — `ab restore {name}` to edit it")
        proc = subprocess.run([str(script), str(entity.path)])
        if proc.returncode != 0:
            raise AgentBoxError(f"{script} exited {proc.returncode}")
        ui.ok(f"opened {name}")
    except PermissionError as exc:
        _fail(AgentBoxError(f"{config.editor_script()} is not executable",
                          hint=f"chmod +x {config.editor_script()}"))
    except FileNotFoundError as exc:
        _fail(AgentBoxError(f"editor script failed: {exc}",
                          hint=f"check the command inside {config.editor_script()}"))
    except AgentBoxError as exc:
        _fail(exc)


@main.command()
@click.argument("name", required=False)
@click.option("--yes", "-y", is_flag=True, help="Skip the unpushed-work confirmation.")
def close(name, yes):
    """Archive a box, making it read-only."""
    try:
        name = name or _pick_box(("open",), "Close which box")
        if not name:
            return
        box = boxes_mod.load(name, states=("open",))

        statuses = boxes_mod.repo_statuses(box)
        risky = [s for s in statuses if not s.clean]
        if risky:
            ui.warn(f"{name} has work that exists nowhere else:")
            for st in risky:
                ui.out.print(f"    [yellow]{st.path.name}[/yellow]  {st.summary()}"
                             f"  [dim]({st.branch})[/dim]")
            ui.info("loose files outside a git repo cannot be checked")
            if not yes and not interactive.confirm("Archive anyway?", default=False):
                ui.info("cancelled")
                return

        boxes_mod.close(name)
        ui.ok(f"{name} archived and made read-only")
        ui.info(f"`ab restore {name}` to bring it back")
    except AgentBoxError as exc:
        _fail(exc)


@main.command()
@click.argument("name", required=False)
def restore(name):
    """Bring an archived box back to open and writable."""
    try:
        name = name or _pick_box(("archived",), "Restore which box")
        if not name:
            return
        boxes_mod.restore(name)
        ui.ok(f"{name} restored")
        ui.info(f"`ab resume {name}` to enter it")
    except AgentBoxError as exc:
        _fail(exc)


@main.command()
@click.argument("names", nargs=-1)
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation.")
def delete(names, yes):
    """Delete boxes permanently. Returns immediately; a reaper frees the bytes."""
    try:
        if not names:
            picked = _pick_box(("open", "archived"), "Delete which box")
            if not picked:
                return
            names = (picked,)
        for name in names:
            box = boxes_mod.load(name)
            if not yes and not interactive.confirm(
                    f"Delete {name} ({box.state}) permanently?", default=False):
                ui.info(f"{name} kept")
                continue
            boxes_mod.delete(name)
            ui.ok(f"{name} deleted — reaper is freeing the space")
    except AgentBoxError as exc:
        _fail(exc)


def _pick_box(states, prompt):
    candidates = boxes_mod.all_boxes(states=states)
    if not candidates:
        raise AgentBoxError(f"no {'/'.join(states)} boxes")
    import questionary
    choices = [
        questionary.Choice(title=f"{b.name:<24} {b.golden:<12} {b.state}", value=b.name)
        for b in candidates
    ]
    return interactive.select(prompt, choices)


# ---------------------------------------------------------------- listing

@main.command(name="ls")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output on stdout.")
@click.option("--long", "-l", "long_", is_flag=True, help="Refresh sizes now instead of using the cache.")
def ls_cmd(as_json, long_):
    """List goldens and boxes."""
    try:
        golden_rows, box_rows = _collect(long_)
        if as_json:
            click.echo(json.dumps({"goldens": golden_rows, "boxes": box_rows}, indent=2))
            return
        ui.render_listing(golden_rows, box_rows, len(reaper.pending()),
                          reaper.is_running(), config.STALE_AFTER_DAYS)
        _maybe_housekeeping()
    except AgentBoxError as exc:
        _fail(exc)


def _collect(refresh: bool):
    now = int(time.time())
    stale_cutoff = config.STALE_AFTER_DAYS * 86400
    box_list = boxes_mod.all_boxes()

    golden_rows = []
    for g in goldens_mod.all_goldens():
        last_synced = int(g.meta.get("last_synced") or 0)
        golden_rows.append({
            "name": g.name,
            "last_synced": last_synced,
            # What the golden actually holds is the useful thing to see at a glance;
            # its size and box count were numbers nobody acted on.
            "items": [p.name for p in g.items],
            "stale": bool(g.repos) and (not last_synced or now - last_synced > 7 * 86400),
        })

    box_rows = []
    for b in box_list:
        state_dir = config.box_state_dir(b.name)
        size = _cached_size(state_dir / "cache.toml", b.path, refresh)
        last = int(b.meta.get("last_accessed_at") or 0)
        reference = last or int(b.meta.get("created_at") or 0)
        box_rows.append({
            "name": b.name,
            "state": b.state,
            "golden": b.golden or "[dim]?[/dim]",
            "created": int(b.meta.get("created_at") or 0),
            "last_accessed": last,
            "closed": int(b.meta.get("closed_at") or 0),
            "live": b.live,
            "size": size,
            "stale": bool(reference) and (now - reference > stale_cutoff) and not b.live,
        })
    return golden_rows, box_rows


def _cached_size(cache_path: Path, target: Path, refresh: bool) -> int | None:
    data = meta.read(cache_path, meta.CACHE_DEFAULTS)
    taken = int(data.get("size_at") or 0)
    if refresh or taken == 0 or time.time() - taken > config.SIZE_CACHE_TTL_SECONDS:
        value = btrfs.exclusive_bytes(target)
        meta.update(cache_path, meta.CACHE_DEFAULTS,
                    size_excl=value if value is not None else -1, size_at=int(time.time()))
        return value
    stored = int(data.get("size_excl", -1))
    return None if stored < 0 else stored




def _maybe_housekeeping() -> None:
    """Offer to tidy idle boxes — never act, never nag (§3.11)."""
    if not interactive.interactive_possible():
        return
    stamp = config.state_dir() / "housekeeping.stamp"
    if stamp.exists():
        age = time.time() - stamp.stat().st_mtime
        if age < config.HOUSEKEEPING_COOLDOWN_HOURS * 3600:
            return
    stale = boxes_mod.stale_boxes()
    if not stale:
        return
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()

    ui.out.print()
    ui.warn(f"{len(stale)} box(es) idle for over {config.STALE_AFTER_DAYS} days")
    for box in stale:
        action = "archive" if box.state == "open" else "delete"
        if not interactive.confirm(f"  {action} {box.name}?", default=False):
            continue
        if box.state == "open":
            boxes_mod.close(box.name)
            ui.ok(f"{box.name} archived")
        else:
            boxes_mod.delete(box.name)
            ui.ok(f"{box.name} deleted")


# ---------------------------------------------------------------- goldens

@main.group(cls=Group, name="gold")
def gold():
    """Manage golden boxes — the curated sources boxes are snapshotted from."""


@gold.command(name="new")
@click.argument("name", required=False)
@click.option("--add", "-a", "specs", multiple=True, metavar="PATH|URL",
              help="Folder or file to copy, or a git URL to clone. Repeatable.")
def gold_new(name, specs):
    """Create a golden and add items to it.

    With --add this is a one-shot; without it, an interactive loop.
    """
    try:
        if not name:
            name = interactive.text("Golden name")
            if not name:
                return
            name = name.strip()
        registry.assert_available(name)
        obj = goldens_mod.create(name)
        ui.ok(f"golden {name} created at {obj.path}")
        ui.info(f"shared memory: {config.golden_memory_dir(name)}")
        if specs:
            _apply_specs(obj, specs)
        else:
            _add_item_loop(obj)
    except AgentBoxError as exc:
        _fail(exc)


def _apply_specs(obj, specs, removals=()) -> None:
    """Non-interactive add/remove, for scripting and headless sessions."""
    for item in removals:
        ok, detail = goldens_mod.remove_item(obj, item)
        (ui.ok if ok else ui.warn)(detail)
    for spec in specs:
        if goldens_mod.looks_like_url(spec):
            ui.step(f"cloning {spec}")
        ok, detail = goldens_mod.add_spec(obj, spec)
        (ui.ok if ok else ui.warn)(detail)
    goldens_mod.refresh_repos(goldens_mod.load(obj.name))
    _summarise(goldens_mod.load(obj.name))


@gold.command(name="modify")
@click.argument("name", required=False)
@click.option("--add", "-a", "specs", multiple=True, metavar="PATH|URL",
              help="Folder or file to copy, or a git URL to clone. Repeatable.")
@click.option("--rm", "-r", "removals", multiple=True, metavar="ITEM",
              help="Top-level item to delete from the golden. Repeatable.")
def gold_modify(name, specs, removals):
    """Add or remove folders, repos and files in an existing golden.

    With --add/--rm this is a one-shot; without them, an interactive loop.
    Removal deletes in place and can take a few seconds for a large tree.
    """
    try:
        name = name or _pick_golden("Modify which golden")
        if not name:
            return
        obj = goldens_mod.load(name)
        if specs or removals:
            _apply_specs(obj, specs, removals)
        else:
            _modify_loop(obj)
    except AgentBoxError as exc:
        _fail(exc)


def _pick_golden(prompt: str):
    available = goldens_mod.all_goldens()
    if not available:
        raise AgentBoxError("no goldens yet", hint="`ab gold new` to make one")
    import questionary
    choices = [
        questionary.Choice(title=f"{g.name:<18} {len(g.items)} items, {len(g.repos)} repos",
                           value=g.name)
        for g in available
    ]
    return interactive.select(prompt, choices)


def _summarise(obj) -> None:
    ui.info(f"golden {obj.name} — {len(obj.items)} top-level items, {len(obj.repos)} git repos")


def _add_item_loop(obj) -> None:
    """The add-item loop: browse, clone, type a path, or stop.

    The picker is offered only when a display is present and the binary exists;
    otherwise the loop silently drops to the text options rather than hanging on a
    dialog that will never appear.
    """
    import questionary

    if not interactive.interactive_possible():
        ui.info(f"not a terminal — add items later with `ab gold modify {obj.name}`")
        return

    while True:
        _summarise(obj)
        choices = []
        if interactive.picker_available():
            choices.append(questionary.Choice("Browse for a folder…", value="browse-dir"))
            choices.append(questionary.Choice("Browse for file(s)…", value="browse-file"))
        choices += [
            questionary.Choice("Clone a git repository", value="clone"),
            questionary.Choice("Type a path", value="path"),
            questionary.Choice("Done", value="done"),
        ]
        action = interactive.select("Add item", choices)
        if action in (None, "done"):
            break

        if action in ("browse-dir", "browse-file"):
            picked = interactive.pick_paths(directory=action == "browse-dir")
            if not picked:
                ui.info("nothing selected")
                continue
            for source in picked:
                _add_one(obj, source)
        elif action == "clone":
            url = interactive.text("Repository URL")
            if not url:
                continue
            ui.step(f"cloning {url}")
            ok, detail = goldens_mod.add_clone(obj, url.strip())
            (ui.ok if ok else ui.warn)(detail)
        elif action == "path":
            raw = interactive.text("Path to a file or folder")
            if not raw:
                continue
            spec = raw.strip()
            if goldens_mod.looks_like_url(spec):
                ok, detail = goldens_mod.add_clone(obj, spec)
                (ui.ok if ok else ui.warn)(detail)
            else:
                _add_one(obj, Path(spec))

    goldens_mod.refresh_repos(obj)
    _summarise(obj)


def _add_one(obj, source: Path) -> None:
    ok, detail = goldens_mod.add_path(obj, source)
    if ok:
        ui.ok(detail)
        return
    if "already present" in detail:
        choice = interactive.select(
            f"{source.name} already exists in {obj.name}",
            ["overwrite", "skip"],
        )
        if choice == "overwrite":
            ok, detail = goldens_mod.add_path(obj, source, on_collision="overwrite")
            (ui.ok if ok else ui.warn)(detail)
            return
    ui.warn(detail)


def _modify_loop(obj) -> None:
    import questionary

    interactive.require_interactive("an action")
    while True:
        _summarise(obj)
        action = interactive.select("Action", [
            questionary.Choice("Add an item…", value="add"),
            questionary.Choice("Remove an item…", value="remove"),
            questionary.Choice("Done", value="done"),
        ])
        if action in (None, "done"):
            break
        if action == "add":
            _add_item_loop(obj)
            continue

        items = obj.items
        if not items:
            ui.info("nothing to remove")
            continue
        choices = []
        for item in items:
            repo = gitinfo.is_repo(item)
            label = f"{item.name:<24} {'git repo' if repo else ('folder' if item.is_dir() else 'file')}"
            choices.append(questionary.Choice(title=label, value=item.name))
        target = interactive.select("Remove", choices)
        if not target:
            continue
        _remove_one(obj, target)


def _remove_one(obj, item_name: str) -> None:
    """Removal destroys the only copy, so it is checked and confirmed by name."""
    target = obj.path / item_name
    if gitinfo.is_repo(target):
        st = gitinfo.status(target)
        if not st.clean:
            ui.warn(f"{item_name} has {st.summary()} on {st.branch}")

    derived = goldens_mod.boxes_from(obj.name)
    if derived:
        ui.info(f"{len(derived)} box(es) came from this golden — they keep their own "
                "copies and are unaffected")

    if not interactive.confirm_typed(f"Remove {item_name} from {obj.name}?", item_name):
        ui.info("cancelled")
        return
    ui.step(f"removing {item_name} — this deletes in place and may take a few seconds")
    ok, detail = goldens_mod.remove_item(obj, item_name)
    (ui.ok if ok else ui.warn)(detail)


@gold.command(name="ls")
def gold_ls():
    """List goldens."""
    try:
        rows, _ = _collect(False)
        for row in rows:
            ui.out.print(f"  [bold]{row['name']}[/bold]  [dim]{row['repos']} repos, "
                         f"synced {ui.ago(row['last_synced'])}, {row['boxes']} boxes[/dim]")
    except AgentBoxError as exc:
        _fail(exc)


@gold.command(name="path")
@click.argument("name", required=True)
def gold_path_cmd(name):
    """Print a golden's directory, for editing it directly."""
    try:
        click.echo(str(registry.find(name, kind="golden", states=("golden",)).path))
    except AgentBoxError as exc:
        _fail(exc)


@gold.command(name="rm")
@click.argument("name", required=False)
@click.option("--yes", "-y", is_flag=True)
def gold_rm(name, yes):
    """Delete a golden. Returns immediately; the reaper frees the bytes."""
    try:
        name = name or _pick_golden("Delete which golden")
        if not name:
            return
        goldens_mod.load(name)

        derived = goldens_mod.boxes_from(name)
        if derived:
            ui.warn(f"{len(derived)} box(es) came from {name}: {', '.join(derived[:5])}")
            ui.info("they keep working — they are independent snapshots — but their "
                    f"provenance will read '{name} (deleted)'")
        count = memory.store_size(name)
        drop_memory = False
        if count:
            ui.warn(f"{name} has {count} shared memories from every box ever made from it")
            drop_memory = interactive.confirm("Delete the shared memory too?", default=False)

        if not yes and not interactive.confirm(f"Delete golden {name}?", default=False):
            ui.info("cancelled")
            return
        goldens_mod.delete(name, drop_memory=drop_memory)
        ui.ok(f"golden {name} deleted — reaper is freeing the space")
        if count and not drop_memory:
            ui.info(f"shared memory kept at {config.golden_memory_dir(name)}")
    except AgentBoxError as exc:
        _fail(exc)


@gold.command(name="rename")
@click.argument("old", required=True)
@click.argument("new", required=True)
def gold_rename(old, new):
    """Rename a golden."""
    try:
        goldens_mod.rename(old, new)
        ui.ok(f"golden {old} → {new}")
    except AgentBoxError as exc:
        _fail(exc)


@main.command(name="sync")
@click.argument("name", required=False)
def sync_cmd(name):
    """Fetch and fast-forward a golden's git repos. All goldens if none named."""
    try:
        targets = [goldens_mod.load(name)] if name else goldens_mod.all_goldens()
        if not targets:
            raise AgentBoxError("no goldens to sync")
        for obj in targets:
            _do_sync(obj)
    except AgentBoxError as exc:
        _fail(exc)


def _do_sync(obj) -> None:
    if not obj.repos:
        ui.info(f"{obj.name}: no git repos")
        return
    ui.step(f"syncing {obj.name} ({len(obj.repos)} repos)")
    for repo_name, ok, detail in goldens_mod.sync(obj):
        (ui.ok if ok else ui.warn)(f"  {repo_name}: {detail}")


# ---------------------------------------------------------------- housekeeping

@main.group(cls=Group)
def reaper_group():
    """Inspect or drain the background delete queue."""


main.add_command(reaper_group, name="reaper")


@reaper_group.command(name="status")
def reaper_status():
    """Show what is waiting to be deleted."""
    try:
        waiting = reaper.pending()
        running = reaper.is_running()
        if not waiting:
            ui.info("nothing pending" + (" (reaper still finishing)" if running else ""))
            return
        ui.info(f"{len(waiting)} pending, reaper {'running' if running else 'idle'}")
        for path in waiting:
            ui.out.print(f"    [dim]{path.name}[/dim]")
    except AgentBoxError as exc:
        _fail(exc)


@reaper_group.command(name="drain")
def reaper_drain():
    """Reap everything in trash/ now, in the foreground."""
    try:
        count = reaper.run()
        ui.ok(f"reaped {count} entries" if count else "nothing to do")
    except AgentBoxError as exc:
        _fail(exc)


# ---------------------------------------------------------------- setup

@main.command(name="setup")
@click.option("--root", "root_opt", type=click.Path(path_type=Path),
              help="Where to create the store.")
@click.option("--no-shell", is_flag=True, help="Do not touch ~/.zshrc.")
def setup_cmd(root_opt, no_shell):
    """Create the store and install shell integration."""
    try:
        ui.out.print()
        ui.out.print("[bold]agent_box setup[/bold]")

        blockers = [c for c in setup_mod.run_checks() if c.fatal and not c.ok
                    and c.name != "store"]
        if blockers:
            for check in blockers:
                ui.error(f"{check.name}: {check.detail}")
            raise AgentBoxError(
                "missing prerequisites",
                hint="agent_box will not run sessions without bwrap — install it rather "
                     "than falling back to weaker isolation",
            )

        target = root_opt
        if not target:
            if config.is_configured():
                existing = config.root(required=False)
                if existing and existing.is_dir():
                    ui.info(f"store already at {existing}")
                    target = existing
            if not target:
                options = setup_mod.candidate_roots()
                if not options:
                    raise AgentBoxError("no writable btrfs location found",
                                      hint="agent_box needs btrfs for snapshots")
                import questionary
                choices = [questionary.Choice(title=str(p), value=str(p)) for p in options]
                picked = interactive.select("Where should the store live?", choices)
                if not picked:
                    return
                target = Path(picked)

        if not target.exists():
            ui.step(f"creating {target}")
            setup_mod.create_store(target)
            ui.ok(f"store created (mode 0700)")
        config.set_root(target)
        ui.ok(f"store configured: {target}")

        if not no_shell:
            changed, detail = setup_mod.install_zshrc()
            (ui.ok if changed else ui.info)(f"~/.zshrc: {detail}")
            ui.ok("completions: inlined by the shell hook")
            ui.info("open a new shell (or `exec zsh`) to pick up `ab`")

        if not goldens_mod.all_goldens() and interactive.interactive_possible():
            if interactive.confirm("Create your first golden now?", default=True):
                name = interactive.text("Golden name")
                if name:
                    obj = goldens_mod.create(name.strip())
                    ui.ok(f"golden {obj.name} created")
                    _add_item_loop(obj)

        ui.out.print()
        ui.info("`ab doctor` to verify, `ab new` to make a box")
    except AgentBoxError as exc:
        _fail(exc)


@main.command(name="doctor")
@click.option("--fix", "do_fix", is_flag=True, help="Repair what can be repaired.")
def doctor_cmd(do_fix):
    """Check the installation and the store."""
    try:
        ui.out.print()
        problems = 0
        for check in setup_mod.run_checks():
            if check.ok:
                ui.out.print(f"  [green]✓[/green] {check.name:<32} [dim]{check.detail}[/dim]")
            else:
                problems += 1
                colour = "red" if check.fatal else "yellow"
                ui.out.print(f"  [{colour}]✕[/{colour}] {check.name:<32} {check.detail}")
        if do_fix:
            ui.out.print()
            for action in setup_mod.fix():
                ui.ok(action)
        ui.out.print()
        if problems and not do_fix:
            ui.info("`ab doctor --fix` repairs metadata, memory links and deny policies")
        raise SystemExit(1 if problems else 0)
    except AgentBoxError as exc:
        _fail(exc)


@main.command(name="update")
def update_cmd():
    """Upgrade agent_box to the latest published version."""
    try:
        if reaper.pending():
            raise AgentBoxError("a reap is still in progress",
                              hint="`ab reaper status`, then try again")
        before, before_date = setup_mod.installed_version()
        ui.update_current(before, before_date)

        # How it is fetched is agent_box's business, not the reader's — an update is an
        # update, whatever pipx has to do underneath to make one happen.
        with ui.working("Checking for a newer version…"):
            ok, detail = setup_mod.upgrade()

        if not ok:
            ui.update_failed(detail, before)
            raise SystemExit(1)

        after, after_date = setup_mod.installed_version()
        if after == before:
            ui.update_unchanged()
        else:
            ui.update_changed(before, before_date, after, after_date)
    except AgentBoxError as exc:
        _fail(exc)


@main.command(name="shell-init")
@click.argument("shell", default="zsh")
def shell_init_cmd(shell):
    """Print the shell function to eval from your rc file."""
    try:
        click.echo(setup_mod.shell_hook(shell), nl=False)
    except AgentBoxError as exc:
        _fail(exc)


@main.command(name="completions")
@click.argument("shell", default="zsh")
def completions_cmd(shell):
    """Print the zsh completion function."""
    try:
        click.echo(setup_mod.completion_file(shell), nl=False)
    except AgentBoxError as exc:
        _fail(exc)


if __name__ == "__main__":
    main()
