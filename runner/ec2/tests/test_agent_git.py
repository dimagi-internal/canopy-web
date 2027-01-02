"""`agent_git.py`: the git an agent's own user runs in that agent's folders (turn_broker.git)."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

EC2 = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(EC2))
import agent_git  # noqa: E402


def git(*args) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "protocol.file.allow=always", *map(str, args)],
                          check=True, capture_output=True, text=True).stdout.strip()


class Box:
    def __init__(self, tmp: pathlib.Path):
        self.origin, self.source, self.clone = tmp / "origin", tmp / "runners", tmp / "agents"
        self.folder = tmp / "work" / "s-1"
        git("init", "-q", "-b", "main", self.origin)
        self.commit("one")
        git("clone", "-q", "--depth", "1", f"file://{self.origin}", self.source)

    def commit(self, text: str) -> str:
        (self.origin / "f").write_text(text)
        (self.origin / ".gitignore").write_text("node_modules/\n.env\n")
        git("-C", self.origin, "add", "-A")
        git("-C", self.origin, "commit", "-q", "-m", text)
        return git("-C", self.origin, "rev-parse", "HEAD")

    def pull(self):
        git("-C", self.source, "pull", "-q", "--ff-only")

    def prepare(self, **kw) -> dict:
        return agent_git.prepare(self.source, self.clone, self.folder, **kw)


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def test_a_folder_is_made_then_follows_the_runners_clone(box):
    first = git("-C", box.origin, "rev-parse", "HEAD")
    assert box.prepare() == {"folder": "made", "commit": first}
    second = box.commit("two")
    assert box.prepare()["commit"] == first                 # only what the runner has pulled
    box.pull()
    assert box.prepare() == {"folder": "moved", "commit": second}
    assert (box.folder / "f").read_text() == "two" and (box.clone / "f").read_text() == "two"
    assert git("-C", box.clone, "remote", "get-url", "origin") == f"file://{box.origin}"


@pytest.mark.parametrize("work", ["dirty", "branch"])
def test_the_agents_own_work_is_left_alone(box, work):
    first = box.prepare()["commit"]
    if work == "dirty":
        (box.folder / "f").write_text("mine")
    else:
        git("-C", box.folder, "checkout", "-q", "-b", "wip")
    box.commit("two")
    box.pull()
    assert box.prepare() == {"folder": "kept", "commit": first}


def test_a_folder_with_files_and_no_repo_stays_as_it_is(box):
    box.folder.mkdir(parents=True)
    (box.folder / "note").write_text("x")
    assert box.prepare() == {"folder": "plain", "commit": ""}
    assert [p.name for p in box.folder.iterdir()] == ["note"]


def test_a_folder_the_runner_made_becomes_the_agents_with_its_files_as_they_are(box):
    git("-C", box.source, "worktree", "add", "-q", "--detach", box.folder)
    (box.folder / "f").write_text("mine")
    # Seen from the agent's side the record is not there: its clone is mounted at that path.
    (box.folder / ".git").write_text(f"gitdir: {box.clone}/.git/worktrees/{box.folder.name}\n")
    assert box.prepare()["folder"] == "kept"
    assert git("-C", box.folder, "status", "--porcelain") == "M f"
    assert git("-C", box.folder, "rev-parse", "--path-format=absolute", "--git-common-dir") == f"{box.clone}/.git"


def test_what_setup_put_in_the_clones_is_linked_and_never_shows_as_a_change(box):
    (box.source / "node_modules" / "x").mkdir(parents=True)
    box.prepare()
    (box.clone / ".env").write_text("A=1")
    shutil.rmtree(box.folder)
    assert box.prepare(state=True)["folder"] == "made"
    assert os.readlink(box.folder / "node_modules") == str(box.source / "node_modules")
    assert (box.folder / ".env").read_text() == "A=1"
    assert git("-C", box.folder, "status", "--porcelain") == ""


def test_a_finished_folder_goes_only_when_nothing_would_be_lost(box):
    box.prepare()
    (box.folder / "new").write_text("x")
    assert "uncommitted" in agent_git.release(box.folder)["kept"]
    git("-C", box.folder, "checkout", "-q", "-b", "wip")
    git("-C", box.folder, "add", "new")
    git("-C", box.folder, "commit", "-q", "-m", "new")
    assert "no remote" in agent_git.release(box.folder)["kept"]
    git("-C", box.folder, "checkout", "-q", "--detach", "origin/main")
    assert agent_git.release(box.folder) == {"kept": ""}
    assert (box.folder / "f").exists()                       # the broker removes the folder
    assert not list((box.clone / ".git" / "worktrees").glob("*"))


def test_it_answers_in_one_line_and_says_what_git_said(box):
    def run(*args):
        r = subprocess.run([sys.executable, str(EC2 / "agent_git.py"), *map(str, args)], capture_output=True, text=True)
        return r.returncode, r.stdout
    code, out = run("prepare", box.source, box.clone, box.folder)
    assert code == 0 and json.loads(out)["folder"] == "made"
    code, out = run("prepare", box.source / "nowhere", box.clone, box.folder)
    assert code == 1 and "nowhere" in json.loads(out)["error"]
    assert run("clone", "x")[0] == 2


def test_an_agents_clone_made_from_a_cut_off_one_gets_the_history_once_the_runners_has_it(box):
    first = git("-C", box.origin, "rev-parse", "HEAD")
    second = box.commit("two")
    git("-C", box.source, "fetch", "-q", "--depth", "1")
    git("-C", box.source, "reset", "-q", "--hard", "origin/main")
    box.prepare()
    assert git("-C", box.folder, "rev-list", "--count", "HEAD") == "1"
    git("-C", box.source, "fetch", "-q", "--unshallow")
    assert box.prepare() == {"folder": "moved", "commit": second}
    assert git("-C", box.folder, "rev-list", "HEAD").split() == [second, first]
    assert git("-C", box.folder, "show", f"{second}^:f") == "one"
    assert box.prepare()["commit"] == second


def test_another_conversations_prune_leaves_this_ones_record(box):
    """A turn sees no conversation's folder but its own, so git there takes every other for deleted."""
    box.prepare()
    (box.folder / "f").write_text("unsaved")
    hidden = box.folder.with_name("hidden")
    box.folder.rename(hidden)
    agent_git._git("-C", str(box.clone), "worktree", "prune")
    hidden.rename(box.folder)
    assert " M f" in agent_git._git("-C", str(box.folder), "status", "--porcelain")
    shutil.rmtree(box.folder)                       # and one that is really gone is made again
    assert box.prepare()["folder"] == "made"
    assert agent_git.release(box.folder) == {"kept": ""}
