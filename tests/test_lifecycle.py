"""Box lifecycle, and the btrfs ordering constraints it has to respect."""
import os
import time

import pytest

from agent_box import boxes, btrfs, config, goldens, registry
from agent_box.errors import AgentBoxError


def test_new_is_a_snapshot(golden):
    box = boxes.create("work", "src")
    assert btrfs.is_subvolume(box.path)
    assert (box.path / "notes.md").read_text() == "hello\n"
    # A distinct st_dev is what gives git its ceiling.
    assert btrfs.device_id(box.path) != btrfs.device_id(config.boxes_dir())


def test_box_is_independent_of_its_golden(golden):
    box = boxes.create("work", "src")
    (box.path / "notes.md").write_text("changed\n")
    assert (golden.path / "notes.md").read_text() == "hello\n"


def test_close_renames_then_sets_readonly(golden):
    """The reverse order fails: a read-only subvolume cannot be renamed."""
    boxes.create("work", "src")
    box = boxes.close("work")
    assert box.state == "archived"
    assert btrfs.is_readonly(box.path)
    with pytest.raises(OSError):
        (box.path / "nope").write_text("x")


def test_restore_returns_to_the_original_path(golden):
    """Claude Code keys sessions on the path, so it must be the *same* path."""
    original = boxes.create("work", "src").path
    boxes.close("work")
    restored = boxes.restore("work")
    assert restored.path == original
    (restored.path / "writable").write_text("yes")


def test_close_resets_the_idle_clock(golden):
    boxes.create("work", "src")
    from agent_box import meta
    path = config.box_state_dir("work") / "meta.toml"
    meta.update(path, meta.BOX_DEFAULTS, last_accessed_at=1)
    boxes.close("work")
    assert meta.read(path, meta.BOX_DEFAULTS)["last_accessed_at"] > 1


def test_delete_is_a_rename_not_a_wait(golden):
    boxes.create("work", "src")
    started = time.time()
    boxes.delete("work")
    assert time.time() - started < 1.0
    assert (config.trash_dir() / "box_work").is_dir()


def test_delete_of_archived_box_clears_readonly_first(golden):
    boxes.create("work", "src")
    boxes.close("work")
    boxes.delete("work")            # would raise EROFS if ro were not cleared
    assert (config.trash_dir() / "box_work").is_dir()


def test_stale_detection_ignores_created_only_boxes(golden):
    from agent_box import meta
    boxes.create("old", "src")
    path = config.box_state_dir("old") / "meta.toml"
    meta.update(path, meta.BOX_DEFAULTS,
                created_at=int(time.time()) - 60 * 86400,
                last_accessed_at=int(time.time()) - 60 * 86400)
    assert [b.name for b in boxes.stale_boxes()] == ["old"]


def test_first_launch_creates_the_session_and_later_ones_resume_it(golden):
    """`--session-id` creates and refuses a duplicate; `--resume` reattaches."""
    from agent_box import sandbox

    box = boxes.create("work", "src")
    session_id = box.meta["session_id"]

    argv, _, _ = boxes.resume_argv("work")
    assert "--session-id" in argv and "--resume" not in argv
    assert not boxes.session_started("work")

    # Claude Code writes the transcript once the session has actually run.
    transcript = sandbox.transcript_path("work", session_id)
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text('{"type":"user"}\n')

    argv, _, _ = boxes.resume_argv("work")
    assert "--resume" in argv and "--session-id" not in argv
    assert boxes.session_started("work")


def test_every_launch_turns_bypass_mode_on(golden):
    """Both the first launch and every resume, and *on* rather than merely offered.

    `claude` is commonly an rc-file alias carrying this flag; `execvpe` runs the
    binary, so the alias never fires and the flag has to be in the argv.
    """
    from agent_box import sandbox

    box = boxes.create("work", "src")
    argv, _, _ = boxes.resume_argv("work")
    assert "--dangerously-skip-permissions" in argv
    assert "--allow-dangerously-skip-permissions" not in argv

    transcript = sandbox.transcript_path("work", box.meta["session_id"])
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text('{"type":"user"}\n')

    argv, _, _ = boxes.resume_argv("work")
    assert "--resume" in argv
    assert "--dangerously-skip-permissions" in argv


def test_an_empty_transcript_is_treated_as_no_session(golden):
    """A zero-byte file would make --resume fail; start fresh instead."""
    from agent_box import sandbox

    box = boxes.create("work", "src")
    transcript = sandbox.transcript_path("work", box.meta["session_id"])
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.touch()

    argv, _, _ = boxes.resume_argv("work")
    assert "--session-id" in argv


def test_the_session_survives_an_archive_round_trip(golden):
    """close/restore must return the box to the same path, or the slug changes and
    Claude Code cannot find the conversation."""
    from agent_box import sandbox

    box = boxes.create("work", "src")
    before = sandbox.transcript_path("work", box.meta["session_id"])
    boxes.close("work")
    boxes.restore("work")
    after = sandbox.transcript_path("work", box.meta["session_id"])
    assert before == after
