"""Populating a golden: copy a path, clone a URL, remove an item."""
import subprocess

import pytest

from agent_box import config, gitinfo, goldens


def test_url_detection():
    for spec in ("https://github.com/a/b.git", "git@github.com:a/b.git",
                 "ssh://host/repo", "git://host/repo"):
        assert goldens.looks_like_url(spec), spec
    for spec in ("/home/me/project", "~/project", "./relative", "plain-name"):
        assert not goldens.looks_like_url(spec), spec


def test_existing_local_path_wins_over_git_suffix(store, tmp_path):
    """A real directory called `something.git` is copied, not cloned."""
    odd = tmp_path / "thing.git"
    odd.mkdir()
    (odd / "f").write_text("x")
    assert not goldens.looks_like_url(str(odd))


def test_copy_leaves_the_source_alone(store, tmp_path):
    src = tmp_path / "tree"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f.txt").write_text("hello\n")
    g = goldens.create("g")
    ok, _ = goldens.add_spec(g, str(src))
    assert ok
    assert (g.path / "tree" / "sub" / "f.txt").read_text() == "hello\n"
    assert (src / "sub" / "f.txt").exists()          # never a move


def test_collision_is_reported_not_clobbered(store, tmp_path):
    src = tmp_path / "tree"
    src.mkdir()
    (src / "a").write_text("original\n")
    g = goldens.create("g")
    goldens.add_spec(g, str(src))
    (g.path / "tree" / "a").write_text("edited in the golden\n")

    ok, detail = goldens.add_spec(g, str(src))
    assert not ok and "already present" in detail
    assert (g.path / "tree" / "a").read_text() == "edited in the golden\n"

    ok, _ = goldens.add_path(g, src, on_collision="overwrite")
    assert ok
    assert (g.path / "tree" / "a").read_text() == "original\n"


def test_clone_becomes_a_sync_target(store, tmp_path):
    origin = tmp_path / "origin"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    (work / "f.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD"], check=True,
                   capture_output=True)

    g = goldens.create("g")
    ok, detail = goldens.add_clone(g, str(origin))
    assert ok, detail
    g = goldens.load("g")
    assert [p.name for p in g.repos] == ["origin"]

    results = goldens.sync(g)
    assert results and results[0][1], results


def test_remove_item_is_synchronous_and_in_place(golden):
    """No reaper: EXDEV means an item cannot leave the golden's subvolume."""
    g = goldens.load("src")
    assert (g.path / "repo").exists()
    ok, detail = goldens.remove_item(g, "repo")
    assert ok, detail
    assert not (g.path / "repo").exists()      # gone by the time the call returns


def test_remove_refuses_a_nested_path(golden):
    g = goldens.load("src")
    ok, detail = goldens.remove_item(g, "repo/a.txt")
    assert not ok
    assert (g.path / "repo" / "a.txt").exists()


def test_removing_from_a_golden_does_not_touch_existing_boxes(golden):
    from agent_box import boxes

    box = boxes.create("b", "src")
    goldens.remove_item(goldens.load("src"), "repo")
    assert (box.path / "repo" / "a.txt").exists()   # independent snapshot


def test_a_repo_with_no_commits_is_still_a_repo(store, tmp_path):
    """`rev-parse HEAD` fails on an unborn branch, which must not read as 'not a repo'."""
    repo = tmp_path / "fresh"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    st = gitinfo.status(repo)
    assert not st.error
    assert st.unborn and st.branch
    assert st.summary() == "no commits"

    (repo / "work.txt").write_text("real work that exists nowhere else\n")
    st = gitinfo.status(repo)
    assert st.untracked == 1
    assert not st.clean            # `gold rm` must warn about this

    ok, detail = gitinfo.fetch_and_ff(repo)
    assert not ok and "no commits" in detail


def test_detached_head_reports_the_sha_not_an_error(store, tmp_path):
    repo = tmp_path / "det"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a").write_text("a\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "one"], check=True, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", sha], check=True,
                   capture_output=True)

    st = gitinfo.status(repo)
    assert not st.error and st.detached
    ok, detail = gitinfo.fetch_and_ff(repo)
    assert not ok and "detached" in detail
