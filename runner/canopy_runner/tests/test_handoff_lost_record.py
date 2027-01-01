"""A session's folder whose record in the agent's clone was pruned (another conversation's turn sees
only its own folder, and took this one for deleted) is still packed. Real git."""
from __future__ import annotations

import shutil

import pytest

from canopy_runner import handoff
from tests.test_handoff import git, origin, target_worktree  # noqa: F401 — fixtures


@pytest.fixture
def lost(origin, tmp_path):  # noqa: F811
    """A worktree one commit behind main, its record gone."""
    wt = target_worktree(origin, tmp_path, "session")
    seed = tmp_path / "seed"
    (seed / "app.py").write_text("print('v2')\n")
    git(seed, "commit", "-q", "-am", "main moves on")
    git(seed, "push", "-q", "origin", "main")
    was = git(wt, "rev-parse", "HEAD").strip()
    git(tmp_path / "session-clone", "fetch", "-q")
    return wt, was


def prune(wt):
    shutil.rmtree(handoff._record(wt))
    with pytest.raises(handoff.SnapshotError):
        handoff._out(wt, "rev-parse", "HEAD")


def test_an_unchanged_folder_has_nothing_to_lose(lost):
    wt, was = lost
    prune(wt)
    _, m = handoff.capture(wt, prove=True)
    assert m["head"] == was and not handoff.own_work(m) and m["proof"]["ok"]
    assert not m["status"] and not list(wt.glob(".canopy-*"))


def test_changed_files_are_packed_as_changes_and_restored(lost, origin, tmp_path):  # noqa: F811
    wt, was = lost
    (wt / "README.md").write_text("edited\n")
    (wt / "new.txt").write_text("new\n")
    prune(wt)
    archive, m = handoff.capture(wt, prove=True)
    assert (m["head"], m["unstaged_files"], m["untracked_files"]) == (was, ["README.md"], ["new.txt"])
    assert handoff.own_work(m) and m["proof"]["ok"], m["proof"]
    there = target_worktree(origin, tmp_path, "target")
    assert handoff.restore(there, archive)["ok"] and (there / "README.md").read_text() == "edited\n"


def test_a_branch_never_pushed_still_travels_with_its_commit(lost):
    wt, _ = lost
    git(wt, "checkout", "-q", "-b", "mine")
    (wt / "mine.py").write_text("x\n")
    git(wt, "add", ".")
    git(wt, "commit", "-q", "-m", "never pushed")
    prune(wt)
    _, m = handoff.capture(wt, prove=True)
    assert m["local_commits"] == 1 and not m["status"] and m["proof"]["ok"], m["proof"]


def test_with_its_clone_gone_too_its_files_are_packed(lost, tmp_path):
    wt, _ = lost
    (tmp_path / "session-clone").rename(tmp_path / "elsewhere")   # Windows does not delete git's read-only files
    _, m = handoff.capture(wt, prove=True)
    assert m["kind"] == "folder" and "README.md" in m["files"] and ".git" not in m["files"]
    assert handoff.own_work(m) and m["proof"]["ok"]
