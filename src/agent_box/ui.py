"""Terminal output: the `ls` view, prompts, and consistent status lines.

Human-facing output goes to **stderr** throughout, so stdout stays clean for the one
line the shell function consumes (§9.1).
"""
from __future__ import annotations

import time

import contextlib
import threading

from rich.console import Console
from rich.table import Table
from rich.text import Text

out = Console(stderr=True, highlight=False)

GLYPH_LIVE = "●"
GLYPH_IDLE = "▷"
GLYPH_NEW = "○"
GLYPH_ARCHIVED = "⛁"
GLYPH_GOLDEN = "●"
GLYPH_WARN = "⚠"

#: Metadata columns — everything that is context rather than identity. An explicit
#: grey rather than `dim`, which every terminal renders at its own idea of faint and
#: which came out barely distinguishable from the names it sits beside.
META = "grey42"

#: Section titles. Bold on the terminal's own foreground, so they take whatever the
#: user's theme calls text — on a blue-tinted scheme they read blue, which is the
#: point: the titles belong to the terminal, the rows belong to agent_box.
HEADING = "bold"

#: Names — the values you came to read. A 256-colour neutral rather than `white`,
#: which resolves through the theme's own ANSI slot and on a blue-tinted scheme lands
#: back beside HEADING, the collision this exists to avoid. Not a hue either: green,
#: cyan, magenta and yellow each already mean a state in this view. Unbold: weight is
#: what the chrome uses, so the data reads as data.
NAME = "grey93"

#: An archived box is still a box; its name recedes rather than changing character.
#: Grey62 keeps it clear of META below and NAME above.
NAME_ARCHIVED = "grey62"


def ok(message: str) -> None:
    out.print(f"[green]✓[/green] {message}")


def info(message: str) -> None:
    out.print(f"[dim]·[/dim] {message}")


def warn(message: str) -> None:
    out.print(f"[yellow]{GLYPH_WARN}[/yellow] {message}")


def error(message: str, hint: str | None = None) -> None:
    out.print(f"[red]✕[/red] {message}")
    if hint:
        out.print(f"  [dim]{hint}[/dim]")


def step(message: str) -> None:
    out.print(f"[cyan]→[/cyan] {message}")


def set_terminal_title(text: str) -> None:
    """Name the terminal tab after the box.

    Written straight to the terminal, not through rich, and only when stderr really
    is one — under `$(...)` stdout is a pipe but stderr is still the tty, and a
    stray escape sequence in a captured value is exactly the class of bug that made
    a picker become a box name.

    Claude Code sets a title from --name as well; ours runs first and says the same
    thing, so whichever wins, the tab reads as the box.
    """
    import sys

    if not sys.stderr.isatty():
        return
    sys.stderr.write(f"\033]0;{text}\007")
    sys.stderr.flush()


def human_bytes(value: int | None) -> str:
    if value is None or value < 0:
        return "–"
    size = float(value)
    for unit in ("B", "K", "M", "G", "T"):
        if size < 1024 or unit == "T":
            return f"{size:.0f}{unit}" if unit in ("B", "K") else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}T"


def ago(stamp: int | None) -> str:
    if not stamp:
        return "never"
    delta = max(0, int(time.time()) - int(stamp))
    if delta < 60:
        return "just now"
    for span, unit in ((86400 * 365, "y"), (86400 * 30, "mo"), (86400 * 7, "w"),
                       (86400, "d"), (3600, "h"), (60, "m")):
        if delta >= span:
            return f"{delta // span}{unit} ago"
    return "just now"


def update_current(version: str, date: str) -> None:
    """What you are on, before anything happens."""
    out.print()
    line = Text.assemble(
        ("  agent_box  ", "bold"),
        (version, "cyan"),
        (f"   {date}", "dim") if date else ("", ""),
    )
    out.print(line)
    out.print()


@contextlib.contextmanager
def working(message: str):
    """A spinner for the one command that waits on the network, and it counts.

    A spinner beside a fixed message stops carrying information once the wait runs
    past a few seconds — it is moving, but so is a hung process with a repaint. This
    wait is a download, so its length is the user's connection rather than anything
    agent_box decides, and the elapsed seconds are what actually answer the question
    being asked: is this alive, and how long has it had.

    Degrades to a plain line when stderr is not a terminal, so piped output stays
    readable instead of filling with animation frames.
    """
    if not out.is_terminal:
        out.print(f"  [dim]{message}[/dim]")     # same indent as the result line
        yield
        return

    started = time.monotonic()
    status = out.status(f"[dim]{message}[/dim]", spinner="dots")
    done = threading.Event()

    def tick() -> None:
        # Waits before the first update, so a fast path never flashes "0s" going past.
        while not done.wait(1.0):
            seconds = int(time.monotonic() - started)
            status.update(f"[dim]{message}[/dim] [{META}]{seconds}s[/{META}]")

    with status:
        ticker = threading.Thread(target=tick, daemon=True)
        ticker.start()
        try:
            yield
        finally:
            done.set()
            ticker.join(timeout=1)


def update_unchanged() -> None:
    out.print("  [green]✓[/green] Already up to date")
    out.print()


def update_changed(before: str, before_date: str, after: str, after_date: str) -> None:
    out.print("  [green]✓[/green] [bold]Updated[/bold]")
    out.print()
    # Every column left-aligned so each version and its date share a left edge; a
    # right-aligned column put the dates under the tail of the version instead.
    table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 3, 0, 0))
    for _ in range(3):
        table.add_column("", justify="left")
    table.add_row(Text("    " + before, style="dim"),
                  Text("→", style="green"),
                  Text(after, style="bold cyan"))
    if before_date or after_date:
        table.add_row(Text("    " + before_date, style="dim"), Text(" "),
                      Text(after_date, style="dim"))
    out.print(table)
    out.print()
    out.print("  [dim]Open a new shell to pick up changes to `ab` and its completion[/dim]")
    out.print()


def update_failed(reason: str, still_on: str) -> None:
    out.print(f"  [red]✕[/red] Update failed")
    out.print(f"    [dim]{reason}[/dim]")
    out.print()
    out.print(f"    still on [cyan]{still_on}[/cyan]")
    out.print()


def render_listing(goldens, boxes, pending: int, reaper_running: bool,
                   stale_days: int) -> None:
    """Gold images, then every box — open and archived together, state in a column."""
    _render_goldens(goldens)
    _render_boxes(boxes)
    _render_footer(boxes, pending, reaper_running)


def _table(headers: list[str], justify: list[str] | None = None) -> Table:
    # Bold, matching HEADING: the section title and the column labels are the same
    # kind of thing — chrome naming what follows. Everything below them is data, and
    # carries colour instead of weight.
    table = Table(box=None, pad_edge=False, show_header=True, expand=False,
                  header_style=HEADING, padding=(0, 2, 0, 0))
    table.add_column("", no_wrap=True)                      # state glyph
    for index, name in enumerate(headers):
        table.add_column(name, no_wrap=True,
                         justify=(justify[index] if justify else "left"))
    return table


def _render_goldens(goldens: list[dict]) -> None:
    out.print()
    out.print(Text("GOLD IMAGES", style=HEADING))
    if not goldens:
        out.print("  [dim]none yet — `ab gold new` to make one[/dim]")
        return
    table = _table(["NAME", "SYNCED", "CONTENTS"])
    for g in goldens:
        stale = g["stale"]
        table.add_row(
            Text(" " + GLYPH_GOLDEN, style="yellow" if stale else "green"),
            Text(g["name"], style=NAME),
            Text((GLYPH_WARN + " " if stale else "") + ago(g["last_synced"]),
                 style="yellow" if stale else META),
            _contents(g["items"]),
        )
    out.print(table)


def _contents(items: list[str], limit: int = 6) -> Text:
    """The golden's top-level entries, trimmed so one crowded golden cannot
    push every other column off the screen."""
    if not items:
        return Text("empty", style=f"{META} italic")
    shown = ", ".join(items[:limit])
    text = Text(shown, style=META)
    if len(items) > limit:
        text.append(f"  +{len(items) - limit} more", style=f"{META} italic")
    return text


def _render_boxes(boxes: list[dict]) -> None:
    out.print()
    out.print(Text("BOXES", style=HEADING))
    if not boxes:
        out.print("  [dim]none — `ab new` to make one[/dim]")
        return

    table = _table(["NAME", "STATE", "GOLD", "CREATED", "LAST USED", "SIZE"],
                   ["left", "left", "left", "left", "left", "right"])
    for b in _ordered(boxes):
        glyph, state_text, state_style = _state(b)
        table.add_row(
            Text(" " + glyph, style=state_style),
            Text(b["name"], style=NAME if b["state"] == "open" else NAME_ARCHIVED),
            Text(state_text, style=state_style),
            Text(b["golden"], style=META),
            Text(ago(b["created"]), style=META),
            Text(_last_used(b), style="yellow" if b["stale"] else META),
            Text(human_bytes(b["size"]), style=META),
        )
    out.print(table)


def _ordered(boxes: list[dict]) -> list[dict]:
    """Live first, then open, then archived — most actionable at the top."""
    def key(b):
        rank = 0 if b["live"] else (1 if b["state"] == "open" else 2)
        return (rank, -(b["last_accessed"] or b["created"] or 0), b["name"])
    return sorted(boxes, key=key)


def _state(b: dict) -> tuple[str, str, str]:
    if b["state"] == "archived":
        return GLYPH_ARCHIVED, "archived", "magenta"
    if b["live"]:
        return GLYPH_LIVE, "live", "green"
    if b["last_accessed"]:
        return GLYPH_IDLE, "active", "cyan"
    return GLYPH_NEW, "new", "dim"


def _last_used(b: dict) -> str:
    if b["live"]:
        return "now"
    if b["state"] == "archived" and b["closed"]:
        return "closed " + ago(b["closed"])
    text = ago(b["last_accessed"])
    return text + (f" {GLYPH_WARN}" if b["stale"] else "")


def _render_footer(boxes: list[dict], pending: int, reaper_running: bool) -> None:
    bits = []
    if pending:
        bits.append(f"{pending} delete{'s' if pending != 1 else ''} pending")
        bits.append("reaper running" if reaper_running else "reaper idle")
    stale = [b for b in boxes if b["stale"]]
    if stale:
        bits.append(f"{len(stale)} idle over 2 weeks")
    out.print()
    if bits:
        out.print("  [dim]" + " · ".join(bits) + "[/dim]")
