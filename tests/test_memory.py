"""Per-golden shared memory."""
from pathlib import Path

from agent_box import boxes, config, goldens, memory


def test_boxes_of_one_golden_share_a_store(golden):
    boxes.create("one", "src")
    boxes.create("two", "src")
    a = config.claude_project_dir(config.box_path("one")) / "memory"
    b = config.claude_project_dir(config.box_path("two")) / "memory"
    assert a.is_symlink() and b.is_symlink()
    assert a.resolve() == b.resolve() == config.golden_memory_dir("src").resolve()


def test_different_goldens_do_not_share(store):
    goldens.create("alpha")
    goldens.create("beta")
    boxes.create("a1", "alpha")
    boxes.create("b1", "beta")
    a = (config.claude_project_dir(config.box_path("a1")) / "memory").resolve()
    b = (config.claude_project_dir(config.box_path("b1")) / "memory").resolve()
    assert a != b


def test_memory_outlives_the_box(golden):
    boxes.create("one", "src")
    store = config.golden_memory_dir("src")
    (store / "fact.md").write_text("remembered\n")
    boxes.delete("one")
    assert (store / "fact.md").read_text() == "remembered\n"


def test_delete_removes_the_link_not_the_store(golden):
    boxes.create("one", "src")
    link = config.claude_project_dir(config.box_path("one")) / "memory"
    store = config.golden_memory_dir("src")
    (store / "fact.md").write_text("x\n")
    boxes.delete("one")
    assert not link.exists() and not link.is_symlink()
    assert store.is_dir() and (store / "fact.md").exists()


def test_a_real_memory_dir_is_absorbed_not_discarded(golden):
    """If a session got there first, keep what it wrote."""
    boxes.create("one", "src")
    link = config.claude_project_dir(config.box_path("one")) / "memory"
    link.unlink()
    link.mkdir()
    (link / "written-by-session.md").write_text("keep me\n")

    memory.link_box("one", "src")
    assert link.is_symlink()
    assert (config.golden_memory_dir("src") / "written-by-session.md").read_text() == "keep me\n"
