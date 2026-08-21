"""The reaper, and the ordering that makes it lossless."""
import os
import time

from agent_box import boxes, config, locks, reaper


def test_queue_written_before_lock_is_attempted(golden):
    """A job enqueued before a failed lock attempt cannot be missed.

    Simulated by holding the reaper lock while a delete happens: the spawn is
    declined, but the job and the trash entry are both already on disk, so the
    running reaper's final in-lock re-scan will find them.
    """
    boxes.create("doomed", "src")
    held = locks.try_acquire(reaper.lock_path())
    assert held is not None
    try:
        boxes.delete("doomed")
        assert (config.trash_dir() / "box_doomed").is_dir()
        assert reaper.spawn() is False        # declined, correctly
    finally:
        held.close()
    assert reaper.run() == 1                  # the work was still there


def test_trash_is_the_source_of_truth_not_the_queue(golden):
    """A crash between the rename and the queue write must lose nothing."""
    boxes.create("doomed", "src")
    boxes.delete("doomed")
    for job in reaper.queue_dir().iterdir():
        job.unlink()                          # pretend the queue write never happened
    assert reaper.run() == 1
    assert not (config.trash_dir() / "box_doomed").exists()


def test_reaper_handles_goldens_too(golden):
    from agent_box import goldens as g

    g.delete("src")
    assert (config.trash_dir() / "golden_src").is_dir()
    assert reaper.run() == 1
    assert not (config.trash_dir() / "golden_src").exists()


def test_reap_frees_the_name(golden):
    from agent_box import registry

    boxes.create("doomed", "src")
    boxes.delete("doomed")
    reaper.run()
    registry.assert_available("doomed")       # no separate bookkeeping step
