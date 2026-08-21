"""The name registry — the rules that keep boxes from colliding."""
import pytest

from agent_box import boxes, config, goldens, registry
from agent_box.errors import NameTaken


def test_name_grammar():
    registry.validate_name("my_box_name")
    registry.validate_name("endjinn-gpu-fix")
    registry.validate_name("a")
    for bad in ("Uppercase", "-leading", "has space", "dot.ted", "x" * 65, ""):
        with pytest.raises(NameTaken):
            registry.validate_name(bad)


def test_filesystem_is_the_registry(golden):
    """No table: names come from the directories that hold the bytes."""
    boxes.create("one", "src")
    names = {e.name for e in registry.scan()}
    assert names == {"src", "one"}
    assert registry.find("one", kind="box").state == "open"


def test_flat_namespace_spans_kinds(golden):
    """A box cannot take a golden's name, or vice versa."""
    with pytest.raises(NameTaken):
        registry.assert_available("src")


def test_slug_collision_refused(golden):
    """`my_box` and `my-box` share a Claude Code project dir, so only one may exist."""
    boxes.create("my_box", "src")
    with pytest.raises(NameTaken) as excinfo:
        registry.assert_available("my-box")
    assert "collides" in str(excinfo.value)


def test_name_held_until_reaped(golden):
    """A deleted box keeps its name until the reaper removes the bytes."""
    boxes.create("gone", "src")
    boxes.delete("gone")
    assert (config.trash_dir() / "box_gone").exists()
    with pytest.raises(NameTaken) as excinfo:
        registry.assert_available("gone")
    assert "reaper" in str(excinfo.value)

    from agent_box import reaper
    reaper.run()
    registry.assert_available("gone")   # freed by the final rmdir


def test_name_error_explains_every_rejection(golden):
    from agent_box import boxes

    boxes.create("taken", "src")
    assert registry.name_error("") == "a name is required"
    assert registry.name_error("   ") == "a name is required"
    assert registry.name_error(" pad ") == "no leading or trailing whitespace"
    assert "not a valid name" in registry.name_error("Bad Name")
    assert "already used" in registry.name_error("taken")
    assert "already used" in registry.name_error("src")        # the golden
    assert registry.name_error("fresh-name") is None
