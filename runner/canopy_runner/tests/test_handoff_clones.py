"""A move carries the git clones a session made beside its own folder (handoff.py, clones.py).

Real git: the session's worktree, and clones made where sessions make them (a scratch
folder, a path only a shell variable names, inside the worktree itself)."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time

import pytest

from canopy_runner import clones, handoff
from tests.test_handoff import clone, git, origin, target_worktree  # noqa: F401 — `origin` is a fixture

TOKEN = "ghs_NotARealTokenButLooksLikeOne123"


@pytest.fixture
def session(origin, tmp_path):  # noqa: F811
    """The session's own clean worktree and an empty transcript that says when it began."""
    wt = target_worktree(origin, tmp_path, "sess")
    log = tmp_path / "claude" / "s1.jsonl"
    log.parent.mkdir()
    say(log, "true", wt, at=time.time() - 5)
    return wt, log


REAL_RULE = handoff._only_here


@pytest.fixture(autouse=True)
def reachable(monkeypatch):
    """`origin` here is a folder that stands for GitHub; a test about one that is just a folder
    takes `just_a_folder`. Nor is every test's folder a temporary one (`in_temp`)."""
    monkeypatch.setattr(handoff, "_only_here", lambda url: not url)
    monkeypatch.setattr(handoff, "_temp_roots", lambda: [])


@pytest.fixture
def just_a_folder(reachable, monkeypatch):
    monkeypatch.setattr(handoff, "_only_here", REAL_RULE)


@pytest.fixture
def in_temp(just_a_folder, monkeypatch, tmp_path):
    monkeypatch.setattr(handoff, "_temp_roots", lambda: [tmp_path.resolve()])


def say(log, command, cwd, at=None):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at or time.time()))
    with open(log, "a") as fh:
        fh.write(json.dumps({"type": "assistant", "timestamp": stamp, "cwd": str(cwd), "message": {
            "content": [{"type": "tool_use", "name": "Bash", "input": {"command": command}}]}}) + "\n")


def beside(origin, tmp_path, log, wt, name="canopy", spelled=None):  # noqa: F811
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    c = clone(origin, scratch / name)
    say(log, spelled or f"S={scratch}; cd $S && git clone -q {origin} {name}", wt)
    return c


def move(wt, log, origin, tmp_path, name="target", **kw):  # noqa: F811
    archive, m = handoff.capture(wt, session_log=log, **kw)
    target = target_worktree(origin, tmp_path, name)
    return archive, m, target, handoff.restore(target, archive, clone_url=lambda repo: str(origin))


def test_unpushed_and_uncommitted_work_in_a_clone_beside_the_folder_travels(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    git(c, "checkout", "-q", "-b", "side")
    (c / "side.py").write_text("side\n")
    git(c, "add", ".")
    git(c, "commit", "-q", "-m", "on another branch")
    git(c, "checkout", "-q", "-b", "fix", "origin/main")
    (c / "app.py").write_text("print('fixed')\n")
    git(c, "commit", "-q", "-am", "never pushed")
    (c / "README.md").write_text("half done\n")
    (c / "new_test.py").write_text("assert True\n")
    (c / ".env.local").write_text(f"KEY={TOKEN}\n")

    archive, m, target, report = move(wt, log, origin, tmp_path)
    [row] = m["clones"]
    assert (row["path"], row["branch"], row["local_commits"]) == (str(c), "fix", 1)
    assert row["branches"] == ["side"] and [s["path"] for s in row["skipped"]] == [".env.local"]
    assert report["ok"] is True, report
    [got] = report["clones"]
    back = target / handoff.CLONES_DIR / "canopy"
    assert got["ok"] is True and got["to"] == str(back)
    assert git(back, "rev-parse", "HEAD") == git(c, "rev-parse", "HEAD")
    assert git(back, "rev-parse", "side") == git(c, "rev-parse", "side")
    assert (back / "README.md").read_text() == "half done\n" and (back / "new_test.py").exists()
    assert not (back / ".env.local").exists()
    assert handoff.status_entries(target) == []          # the session's own checkout stays clean
    assert "1 clone" in handoff.summary(report)


def side_branch_on_a_deleted_one(origin, tmp_path, log, wt):  # noqa: F811
    """A clone whose unpushed `side` was started on a branch origin then deleted (a squash
    merge); its `origin/feature` is still remembered here."""
    c = beside(origin, tmp_path, log, wt)
    git(c, "checkout", "-q", "-b", "feature")
    (c / "feature.py").write_text("feature\n" + os.urandom(40_000).hex())
    git(c, "add", ".")
    git(c, "commit", "-q", "-m", "merged by squash")
    git(c, "push", "-q", "origin", "feature")
    git(c, "checkout", "-q", "-b", "side")
    (c / "side.py").write_text("side\n")
    git(c, "add", ".")
    git(c, "commit", "-q", "-m", "never pushed")
    git(c, "checkout", "-q", "-b", "fix", "origin/main")
    git(origin, "update-ref", "-d", "refs/heads/feature")
    return c


def test_a_side_branch_started_on_a_branch_origin_deleted_travels(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = side_branch_on_a_deleted_one(origin, tmp_path, log, wt)
    _, m, target, report = move(wt, log, origin, tmp_path)
    assert m["clones"][0]["branches"] == ["side"] and report["ok"] is True, report
    assert git(target / handoff.CLONES_DIR / "canopy", "rev-parse", "side") == git(c, "rev-parse", "side")


def test_a_base_left_out_for_size_is_fetched_by_its_sha(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = side_branch_on_a_deleted_one(origin, tmp_path, log, wt)
    git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")     # as GitHub does
    _, m, target, report = move(wt, log, origin, tmp_path, max_bytes=20_000)
    assert m["clones"] and report["ok"] is True, report
    assert any("by its sha" in n for n in report["clones"][0]["notes"])
    assert git(target / handoff.CLONES_DIR / "canopy", "rev-parse", "side") == git(c, "rev-parse", "side")


def test_a_second_move_carries_the_clone_on(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    (c / "app.py").write_text("changed\n")
    _, _, target, report = move(wt, log, origin, tmp_path)
    assert report["ok"], report
    log2 = tmp_path / "claude" / "s2.jsonl"
    say(log2, "true", target)
    _, m, target2, report = move(target, log2, origin, tmp_path, "target2")
    assert report["ok"] is True and len(m["clones"]) == 1
    assert (target2 / handoff.CLONES_DIR / "canopy" / "app.py").read_text() == "changed\n"


def test_a_clone_left_here_by_an_earlier_move_is_kept_and_the_newer_one_goes_beside_it(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    git(c, "checkout", "-q", "-b", "side")
    (c / "side.py").write_text("side\n")
    git(c, "add", ".")
    git(c, "commit", "-q", "-m", "on another branch")
    git(c, "checkout", "-q", "-b", "fix", "origin/main")
    (c / "notes.txt").write_text("first\n")

    def come_back():
        archive, _ = handoff.capture(wt, session_log=log)
        return handoff.restore(target, archive, clone_url=lambda repo: str(origin))

    _, _, target, report = move(wt, log, origin, tmp_path)
    assert report["ok"] is True, report
    first = target / handoff.CLONES_DIR / "canopy"

    report = come_back()                                  # nothing changed: the one here is it
    assert report["ok"] is True and report["clones"][0]["to"] == str(first), report
    assert [p.name for p in first.parent.iterdir()] == ["canopy"]

    (c / "notes.txt").write_text("second\n")              # same `git status`, other content
    report = come_back()
    [got] = report["clones"]
    assert report["ok"] is True and got["to"] == str(first) + "-2", report
    assert any("left alone" in n for n in got["notes"])
    assert (first / "notes.txt").read_text() == "first\n"
    assert (first.parent / "canopy-2" / "notes.txt").read_text() == "second\n"

    git(c, "branch", "-q", "-f", "side", "side~1")        # only another branch moved
    git(c, "checkout", "-q", "side")
    (c / "side.py").write_text("other\n")
    git(c, "add", "side.py")
    git(c, "commit", "-q", "-m", "side again")
    git(c, "checkout", "-q", "fix")
    (c / "notes.txt").write_text("first\n")
    report = come_back()
    assert report["ok"] is True and report["clones"][0]["to"] == str(first) + "-3", report


def test_a_clone_that_cannot_be_carried_is_named_and_the_restore_is_not_ok(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    (c / "blob.bin").write_bytes(os.urandom(300_000))
    _, m, target, report = move(wt, log, origin, tmp_path, max_bytes=100_000)
    assert "clones" not in m or not m["clones"]
    [left] = m["clones_left"]
    assert left["path"] == str(c) and "cap" in left["why"]
    assert report["restored"] is True and report["ok"] is False
    assert any(str(c) in p for x in report["mismatch"] for p in x["paths"])


def test_a_clone_that_does_not_restore_makes_the_report_not_ok(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    (c / "app.py").write_text("changed\n")
    archive, _ = handoff.capture(wt, session_log=log)
    target = target_worktree(origin, tmp_path)
    report = handoff.restore(target, archive, clone_url=lambda repo: str(tmp_path / "gone"))
    assert report["restored"] is True and report["ok"] is False
    assert report["clones"][0]["ok"] is False and report["clones"][0]["error"]


def test_a_stash_is_named_and_not_ok(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    (c / "app.py").write_text("stashed\n")
    git(c, "stash", "-q")
    _, m, _, report = move(wt, log, origin, tmp_path)
    assert "stash" in m["clones_left"][0]["why"] and report["ok"] is False


def test_a_clean_clone_is_named_not_carried_and_the_move_is_ok(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    (c / ".env.local").write_text("KEY=x\n")               # named, as in the session's own folder
    _, m, _, report = move(wt, log, origin, tmp_path)
    assert not m["clones"] and not m["clones_left"]
    assert [x["path"] for x in m["clones_clean"][0]["skipped"]] == [".env.local"]
    assert [x["path"] for x in m["clones_clean"]] == [str(c)] and report["ok"] is True


def test_past_the_limit_only_clones_that_hold_work_are_named_as_left(session, origin, tmp_path, monkeypatch):  # noqa: F811
    wt, log = session
    made = {n: beside(origin, tmp_path, log, wt, name=n)
            for n in ("read", "commit", "branch", "changed", "new", "stashed")}
    (made["commit"] / "app.py").write_text("x\n")
    git(made["commit"], "commit", "-q", "-am", "never pushed")
    git(made["branch"], "checkout", "-q", "-b", "side")
    (made["branch"] / "app.py").write_text("x\n")
    git(made["branch"], "commit", "-q", "-am", "on a side branch")
    git(made["branch"], "checkout", "-q", "main")
    (made["changed"] / "app.py").write_text("x\n")
    (made["new"] / "new.py").write_text("x\n")
    (made["stashed"] / "app.py").write_text("x\n")
    git(made["stashed"], "stash", "-q")
    monkeypatch.setattr(handoff, "MAX_CLONES", 0)
    _, m = handoff.capture(wt, session_log=log)
    assert [x["path"] for x in m["clones_clean"]] == [str(made.pop("read"))]
    assert {x["path"] for x in m["clones_left"]} == {str(p) for p in made.values()}


def test_no_token_from_a_remote_url_is_carried_or_reported(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt, spelled=f"git clone https://x-access-token:{TOKEN}@github.com/o/canopy.git "
                                                  f"{tmp_path}/scratch/canopy")
    (c / "app.py").write_text("changed\n")
    git(c, "remote", "set-url", "origin", f"https://x-access-token:{TOKEN}@github.com/o/canopy.git")
    archive, m, _, report = move(wt, log, origin, tmp_path)
    assert m["clones"][0]["repo"] == "github.com/o/canopy"
    everything = [json.dumps(m), json.dumps(report)]
    for data in handoff._members(archive).values():
        everything.append(data.decode("latin-1"))
        if data[:2] == b"\x1f\x8b":
            everything += [d.decode("latin-1") for d in handoff._members(data).values()]
    assert not [t for t in everything if TOKEN in t]


@pytest.mark.parametrize("url", [f"https://u:p@{TOKEN}@github.com/o/r.git", f"https://github.com/o/r.git?token={TOKEN}",
                                 f"https://{TOKEN}@github.com/o/r"])
def test_normalize_remote_never_keeps_a_credential(url):
    assert handoff.normalize_remote(url) == "github.com/o/r"


def test_a_git_error_never_repeats_a_url_credential():
    said = handoff.redact(f"fatal: unable to access 'https://x-access-token:{TOKEN}@github.com/o/r/': 403")
    assert TOKEN not in said and "github.com/o/r" in said


# ---- whose clone is it ----------------------------------------------------

def test_a_clone_only_mentioned_or_older_than_the_session_is_not_its(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    other = clone(origin, tmp_path / "someone-elses")
    say(log, f"cat {other}/app.py; cd {other}; git status", wt)
    old = clone(origin, tmp_path / "shared")
    for name in ("description", "HEAD", "config"):
        os.utime(old / ".git" / name, (1, 1))
    say(log, f"cd {old} && git clone {origin} {tmp_path}/not-there", wt)
    assert clones.find(wt, log) == []


def test_clones_are_found_however_the_command_spelled_them(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    a = clone(origin, wt.parent / "beside")
    say(log, f"cd .. && git clone {origin} beside", wt)
    b = clone(origin, tmp_path / "gh")
    say(log, f"for r in gh x; do gh repo clone org/$r {tmp_path}/$r; done", wt)
    inside = clone(origin, wt / "vendor-src")
    tree = tmp_path / "made-worktree"
    git(a, "worktree", "add", "-q", "--detach", str(tree))
    say(log, f"git -C {a} worktree add --detach {tree}", wt)
    assert set(clones.find(wt, log)) == {a, b, inside, tree}


def test_windows_paths_are_read_in_every_spelling():
    for spelled in ("C:\\Users\\x\\repo", "C:/Users/x/repo", "/C/Users/x/repo"):
        token = clones._drive(clones._slashes(spelled, windows=True), windows=True)
        assert token == "C:/Users/x/repo" and clones._rooted(token, windows=True)
    assert clones._drive("/c/x", windows=False) == "/c/x" and not clones._rooted("C:/x", windows=False)


def test_clones_a_subagent_made_are_found(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    sub = log.parent / "s1" / "subagents" / "agent-1.jsonl"
    sub.parent.mkdir(parents=True)
    c = clone(origin, tmp_path / "by-sub")
    say(sub, f"git clone {origin} {c}", wt)
    assert clones.find(wt, log) == [c]


def test_a_plain_folder_session_carries_its_clones_too(origin, tmp_path):  # noqa: F811
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / "plan.md").write_text("plan\n")
    log = tmp_path / "log.jsonl"
    say(log, "true", folder, at=time.time() - 5)
    c = beside(origin, tmp_path, log, folder)
    (c / "app.py").write_text("changed\n")
    archive, m = handoff.capture(folder, session_log=log)
    assert m["kind"] == "folder" and len(m["clones"]) == 1
    target = tmp_path / "plain-target"
    report = handoff.restore(target, archive, clone_url=lambda repo: str(origin))
    assert report["ok"] is True, report
    assert (target / handoff.CLONES_DIR / "canopy" / "app.py").read_text() == "changed\n"


def _missed(session, origin, tmp_path):  # noqa: F811
    """A move whose clone could not be put in, and the chat's folder it carries on in, where an
    older `canopy` clone already is."""
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    git(c, "checkout", "-q", "-b", "fix")
    (c / "app.py").write_text("print('never pushed')\n")
    git(c, "commit", "-q", "-am", "never pushed")
    (c / "notes.txt").write_text("half done\n")
    archive, m = handoff.capture(wt, session_log=log)
    target = target_worktree(origin, tmp_path)
    (target / handoff.CLONES_DIR).mkdir()
    older = clone(origin, target / handoff.CLONES_DIR / "canopy")
    (older / "notes.txt").write_text("other work\n")
    (target / "app.py").write_text("the chat went on\n")
    return c, archive, m["clones"][0]["path"], target, older


def test_a_clone_put_in_late_goes_beside_what_is_there_and_touches_nothing_else(session, origin, tmp_path):  # noqa: F811
    c, archive, path, target, older = _missed(session, origin, tmp_path)
    before = git(target, "rev-parse", "HEAD"), handoff.status_entries(older)

    def late():
        return handoff.restore_late_clones(target, archive, [path], clone_url=lambda repo: str(origin))

    report = late()
    [got] = report["clones"]
    assert report["ok"] is True and got["to"] == str(older) + "-2", report
    back = older.with_name("canopy-2")
    assert git(back, "rev-parse", "HEAD") == git(c, "rev-parse", "HEAD")
    assert (back / "notes.txt").read_text() == "half done\n"
    assert (older / "notes.txt").read_text() == "other work\n"
    assert (target / "app.py").read_text() == "the chat went on\n"
    assert (git(target, "rev-parse", "HEAD"), handoff.status_entries(older)) == before
    assert not handoff.marker_path(target).exists(), "the move's own report is not rewritten"

    again = late()                                        # its report was lost: found, not copied again
    assert again["ok"] is True and again["clones"][0]["to"] == str(back)
    assert sorted(p.name for p in older.parent.iterdir()) == ["canopy", "canopy-2"]


def test_a_clone_that_fails_late_leaves_no_half_clone_and_is_not_ok(session, origin, tmp_path):  # noqa: F811
    _, archive, path, target, older = _missed(session, origin, tmp_path)
    report = handoff.restore_late_clones(target, archive, [path], clone_url=lambda repo: str(tmp_path / "gone"))
    assert report["ok"] is False and report["clones"][0]["ok"] is False
    assert [p.name for p in older.parent.iterdir()] == ["canopy"]
    assert (older / "notes.txt").read_text() == "other work\n"


def test_only_the_named_clones_go_in_late_and_an_unknown_one_is_not_ok(session, origin, tmp_path):  # noqa: F811
    _, archive, path, target, older = _missed(session, origin, tmp_path)
    report = handoff.restore_late_clones(target, archive, ["/not/in/it"], clone_url=lambda repo: str(origin))
    assert report["ok"] is False and report["clones"] == []
    assert [p.name for p in older.parent.iterdir()] == ["canopy"]


@pytest.mark.parametrize("key", ["312dec11", "d55e6251-24a6-4285-bb06-053c735a3ab5"], ids=["its folder's", "its chat's"])
def test_a_checkout_the_helper_handed_out_travels(origin, tmp_path, key):  # noqa: F811
    """`C="$(canopy-repo-worktree x)"` makes it with no `git clone` in the transcript. On 31 Dec 2026 a chat's
    unpushed commit in one stayed behind when its machine was replaced, and nothing said so."""
    work = tmp_path / "work"
    (work / "agents" / "hal").mkdir(parents=True)
    wt = target_worktree(origin, work / "agents" / "hal", "312dec11")
    log = tmp_path / "s1.jsonl"
    say(log, 'cd "$(canopy-repo-worktree widgets 2>/dev/null)" && git commit -qam done', wt)
    (work / "repos" / ".clones").mkdir(parents=True)
    for name in (key, "0ther5e5"):
        git(clone(origin, work / "repos" / ".clones" / name), "worktree", "add", "-q", "--detach",
            str(work / "repos" / "acme.widgets" / name), "origin/main")
        c = work / "repos" / "acme.widgets" / name
        (c / "app.py").write_text(f"print('{name}')\n")
        git(c, "commit", "-q", "-am", "never pushed")

    sid = "d55e6251-24a6-4285-bb06-053c735a3ab5"
    archive, m = handoff.capture(wt, session_log=log, session_id=sid)
    [row] = m["clones"]        # and not another session's
    assert row["path"] == str(work / "repos" / "acme.widgets" / key) and row["local_commits"] == 1
    assert handoff.clones_with_work(wt, log, sid) == [row["path"]]
    target = target_worktree(origin, tmp_path, "target")
    assert handoff.restore(target, archive, clone_url=lambda repo: str(origin))["ok"]
    assert (target / handoff.CLONES_DIR / "acme.widgets" / "app.py").read_text() == f"print('{key}')\n"


def test_a_test_repo_whose_origin_is_a_folder_here_travels_whole(session, origin, tmp_path, just_a_folder):  # noqa: F811
    """A helper's throwaway repo beside its own bare "origin". Only the commits past that origin
    were packed, no other machine could fetch the rest, and the old machine was kept for it."""
    wt, log = session
    bare = tmp_path / "scratch" / "repo.git"
    bare.parent.mkdir()
    git(tmp_path, "clone", "-q", "--bare", str(origin), str(bare))
    c = beside(bare, tmp_path, log, wt, name="repo")
    git(c, "checkout", "-q", "-b", "side")
    (c / "side.py").write_text("side\n")
    git(c, "add", ".")
    git(c, "commit", "-q", "-m", "on another branch")
    git(c, "checkout", "-q", "-b", "feat", "origin/main")
    (c / "app.py").write_text("print('feat')\n")
    git(c, "commit", "-q", "-am", "never pushed")
    (c / "README.md").write_text("half done\n")

    archive, m = handoff.capture(wt, session_log=log)
    [row] = m["clones"]
    assert (row["repo"], row["local_commits"], row["branches"]) == ("", 2, ["main", "side"])
    target = target_worktree(origin, tmp_path)
    report = handoff.restore(target, archive)          # nothing it could fetch from is offered
    assert report["ok"] is True, report
    back = target / handoff.CLONES_DIR / "repo"
    assert git(back, "rev-parse", "HEAD", "side") == git(c, "rev-parse", "HEAD", "side")
    assert git(back, "rev-list", "--count", "HEAD") == "2" and (back / "README.md").read_text() == "half done\n"


def test_a_big_project_copied_from_a_folder_here_never_costs_the_conversation(
        session, origin, tmp_path, just_a_folder, monkeypatch):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    (c / "app.py").write_text(os.urandom(40_000).hex())
    monkeypatch.setattr(handoff, "MAX_WHOLE_BYTES", 10_000)
    _, m = handoff.capture(wt, session_log=log, transcript=log)
    assert m["transcript"] and not m["clones"] and "cap" in m["clones_left"][0]["why"]


@pytest.mark.parametrize("url, here", [
    ("", True), ("/tmp/x/repo.git", True), ("../repo.git", True), (".", True), ("file:///tmp/x", True),
    (r"C:\work\repo", True), ("C:/work/repo", True),
    ("https://github.com/o/r.git", False), ("git@github.com:o/r.git", False), ("ssh://git@host/o/r", False),
    ("host:o/r.git", False)])
def test_which_origins_only_this_machine_can_reach(url, here):
    assert REAL_RULE(url) is here


@pytest.mark.parametrize("seconds, longest", [(None, 600), (40, 40), (0, 1)])
def test_another_try_for_late_clones_gets_only_the_time_that_is_left(tmp_path, monkeypatch, seconds, longest):
    asked = []

    def one(*a, **k):
        for timeout in (120, 600):
            with contextlib.suppress(subprocess.TimeoutExpired):
                handoff._git(tmp_path, "status", timeout=timeout)

    def run(argv, **k):
        asked.append(k["timeout"])
        raise subprocess.TimeoutExpired(argv, k["timeout"])

    monkeypatch.setattr(handoff, "_restore_clones", one)
    monkeypatch.setattr(handoff.subprocess, "run", run)
    handoff.restore_late_clones(tmp_path, b"", ["/a"], **({} if seconds is None else {"seconds": seconds}))
    assert max(asked) <= longest and max(asked) > longest - 5
    asked.clear()
    one()
    assert asked == [120, 600], "nothing after it is cut short"


@pytest.fixture
def github(origin, monkeypatch):  # noqa: F811
    """`origin` alone stands for GitHub; every other folder is just a folder."""
    monkeypatch.setattr(handoff, "_only_here", lambda url: str(origin) not in url and REAL_RULE(url))


def copied(origin, tmp_path, log, wt, name="copy"):  # noqa: F811
    """A clone of a local checkout of GitHub's repo that has a branch nobody pushed."""
    src = clone(origin, tmp_path / "elsewhere")
    git(src, "checkout", "-q", "-b", "work")
    (src / "app.py").write_text("print('work')\n")
    git(src, "commit", "-q", "-am", "never pushed")
    return src, beside(src, tmp_path, log, wt, name=name)


@pytest.mark.parametrize("repointed", [True, False])
@pytest.mark.parametrize("gone", [True, False])
def test_a_clone_of_a_local_checkout_never_takes_its_branches_for_pushed(
        session, origin, tmp_path, github, repointed, gone):  # noqa: F811
    """Its `origin/work` is only the folder's branch: the commit was left out, unsaid."""
    wt, log = session
    src, c = copied(origin, tmp_path, log, wt)
    if repointed:
        git(c, "remote", "set-url", "origin", str(origin))
    if gone:
        src.rename(tmp_path / "renamed")
    _, m, target, report = move(wt, log, origin, tmp_path)
    assert str(c) in [r["path"] for r in m["clones"]] and report["ok"] is True, report
    back = target / handoff.CLONES_DIR / "copy"
    assert git(back, "rev-parse", "HEAD") == git(c, "rev-parse", "HEAD")


@pytest.mark.parametrize("moved_on", [True, False])
def test_a_copy_of_a_local_checkout_carries_only_what_github_lacks(
        session, origin, tmp_path, github, monkeypatch, moved_on):  # noqa: F811
    """Whole, a big project went over the cap and kept the old machine waiting for a person."""
    wt, log = session
    monkeypatch.setattr(handoff, "MAX_WHOLE_BYTES", 1)
    src, c = copied(origin, tmp_path, log, wt)
    if moved_on:     # the folder fetched a newer main, which the copy does not have
        other = clone(origin, tmp_path / "other")
        (other / "later.py").write_text("later\n")
        git(other, "add", ".")
        git(other, "commit", "-q", "-m", "later")
        git(other, "push", "-q", "origin", "HEAD:main")
        git(src, "fetch", "-q", "origin")
    _, m, target, report = move(wt, log, origin, tmp_path)
    row = next(r for r in m["clones"] if r["path"] == str(c))
    assert row["local_commits"] == 1 and row["repo"] == handoff.normalize_remote(str(origin))
    assert report["ok"] is True, report


def test_a_clean_copy_of_a_local_checkout_has_nothing_to_carry(session, origin, tmp_path, github):  # noqa: F811
    wt, log = session
    c = beside(clone(origin, tmp_path / "elsewhere"), tmp_path, log, wt)
    _, m = handoff.capture(wt, session_log=log)
    assert not m["clones"] and not m["clones_left"] and str(c) in [r["path"] for r in m["clones_clean"]]


def test_work_pushed_only_to_a_folder_here_is_not_saved(session, origin, tmp_path, just_a_folder):  # noqa: F811
    wt, log = session
    bare = tmp_path / "hub.git"
    git(tmp_path, "clone", "-q", "--bare", str(origin), str(bare))
    c = beside(bare, tmp_path, log, wt)
    git(c, "checkout", "-q", "-b", "done")
    (c / "app.py").write_text("print('done')\n")
    git(c, "commit", "-q", "-am", "pushed to the folder")
    git(c, "push", "-q", "origin", "done")
    git(c, "checkout", "-q", "main")
    assert not handoff._nothing_of_its_own(c)
    archive, m = handoff.capture(wt, session_log=log)
    assert m["clones"][0]["branches"] == ["done"]
    target = target_worktree(origin, tmp_path)
    assert handoff.restore(target, archive)["ok"] is True
    assert git(target / handoff.CLONES_DIR / "canopy", "rev-parse", "done") == git(c, "rev-parse", "done")


def test_a_repointed_clone_whose_folder_is_gone_counts_what_it_fetched_since(session, origin, tmp_path, github):  # noqa: F811
    wt, log = session
    src, c = copied(origin, tmp_path, log, wt)
    git(c, "remote", "set-url", "origin", str(origin))
    git(c, "remote", "prune", "origin")
    git(c, "fetch", "-q", "origin")
    git(c, "commit", "-q", "--allow-empty", "-m", "more")
    git(c, "push", "-q", "origin", "HEAD:refs/heads/work")
    src.rename(tmp_path / "renamed")
    url, pushed, _ = handoff._pushed(c)
    assert url == str(origin) and git(c, "rev-parse", "HEAD") in pushed
    assert handoff._nothing_of_its_own(c)


@pytest.mark.parametrize("merged", ["whole", "changed on the way", "not yet"])
def test_a_branch_merged_by_squash_is_finished_work_and_stays(session, origin, tmp_path, merged):  # noqa: F811
    """Its own commits are on no remote, so it travelled with the chat for good."""
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    git(c, "checkout", "-q", "-b", "done")
    for n in (1, 2):
        (c / "app.py").write_text(f"print('v{n + 1}')\n")
        (c / f"new{n}.py").write_text("x\n")
        git(c, "add", ".")
        git(c, "commit", "-q", "-m", f"step {n}")
    if merged != "not yet":
        seed = tmp_path / "seed"
        (seed / "app.py").write_text("print('v3')\n" if merged == "whole" else "print('v4')\n")
        for n in (1, 2):
            (seed / f"new{n}.py").write_text("x\n")
        git(seed, "add", ".")
        git(seed, "commit", "-q", "-m", "squashed")
        git(seed, "push", "-q", "origin", "main")
        git(c, "fetch", "-q")
    for at in ("done", "main"):      # the branch it stands on, then one beside it
        git(c, "checkout", "-q", at)
        _, m = handoff.capture(wt, session_log=log)
        assert bool(m["clones"]) is (merged != "whole"), at
        assert handoff.own_work(m) is (merged != "whole")


@pytest.mark.parametrize("how", [("remove", "origin"), ("rename", "origin", "up")])
def test_a_shared_copy_whose_origin_is_gone_travels_from_the_real_one(session, origin, tmp_path, monkeypatch, how):  # noqa: F811
    """Its folder was cloned without the files of old commits, so its whole history cannot be read here."""
    monkeypatch.setattr(handoff, "_only_here", lambda url: origin.as_posix() not in url.replace("\\", "/") and REAL_RULE(url))
    wt, log = session
    seed = tmp_path / "seed"
    (seed / "app.py").write_text("print('second')\n")
    git(seed, "commit", "-q", "-am", "the first app.py is an old one now")
    git(seed, "push", "-q", "origin", "main")
    git(origin, "config", "uploadpack.allowFilter", "true")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    git(scratch, "clone", "-q", "--filter=blob:none", origin.as_uri(), "part")
    git(scratch / "part", "remote", "set-url", "origin", str(origin))    # as the target is told it, on Windows too
    git(scratch, "clone", "-q", "--shared", "part", "copy")
    say(log, f"cd {scratch} && git clone -q --filter=blob:none {origin.as_uri()} part && git clone --shared part copy", wt)
    git(scratch / "copy", "remote", *how)
    (scratch / "copy" / "app.py").write_text("print('fixed')\n")
    git(scratch / "copy", "commit", "-q", "-am", "local")

    _, m, target, report = move(wt, log, origin, tmp_path, prove=True)

    assert not m.get("clones_left") and m["proof"]["ok"], (m.get("clones_left"), m["proof"])
    assert [(c["local_commits"], c["repo"] != "") for c in m["clones"]] == [(1, True)]
    assert report["ok"], report
    assert (target / ".canopy-clones" / "copy" / "app.py").read_text() == "print('fixed')\n"


def test_a_test_copy_that_cannot_be_packed_is_named_and_keeps_no_machine(session, origin, tmp_path, in_temp, monkeypatch):  # noqa: F811
    """It is in the temporary folder and can push nowhere. One too big, and one past the limit, each kept a machine."""
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    (c / "app.py").write_text(os.urandom(40_000).hex())
    monkeypatch.setattr(handoff, "MAX_WHOLE_BYTES", 10_000)
    for most in (handoff.MAX_CLONES, 0):
        monkeypatch.setattr(handoff, "MAX_CLONES", most)
        _, m, _, report = move(wt, log, origin, tmp_path, name=f"target{most}")
        assert [x["path"] for x in m["clones_tests"]] == [str(c)] and not m["clones_left"]
        assert report["ok"], report
        assert not handoff.own_work(m) and not handoff.why_not_whole(m) and not handoff.clones_with_work(wt, log)


@pytest.mark.parametrize("linked", [True, False])
def test_repos_a_pytest_run_made_take_no_room_from_real_work(session, origin, tmp_path, in_temp, monkeypatch, linked):  # noqa: F811
    """One run of a suite left more of them than a move packs, each with a remote, and the machine was kept."""
    wt, log = session
    made = []
    for n in range(3):
        folder = tmp_path / "scratch" / "a-run" / f"test_it{n}"
        folder.mkdir(parents=True)
        made.append(clone(origin, folder / "repo"))
        git(made[-1], "remote", "add", "github", "https://github.com/acme/widgets.git")
        (made[-1] / "app.py").write_text("changed\n")
        say(log, f"cd {folder} && git clone -q {origin} repo", wt)
    if linked:      # as pytest leaves it: only the newest is linked to
        (tmp_path / "scratch" / "a-run" / "test_itcurrent").symlink_to(made[-1].parent)
    work = beside(origin, tmp_path, log, wt, name="work")
    (work / "app.py").write_text("real\n")
    monkeypatch.setattr(handoff, "MAX_CLONES", 1)
    _, m = handoff.capture(wt, session_log=log)
    tests, left = ([x["path"] for x in m[k]] for k in ("clones_tests", "clones_left"))
    if linked:
        assert tests == [str(c) for c in made] and not left and [c["path"] for c in m["clones"]] == [str(work)]
    else:
        assert left == [str(c) for c in made[1:]]


@pytest.mark.parametrize("how", ["another remote", "through its folder", "its folder is gone", "elsewhere"])
def test_a_copy_that_may_be_real_work_still_keeps_its_machine(
        session, origin, tmp_path, in_temp, monkeypatch, how):  # noqa: F811
    wt, log = session
    folder = clone(origin, tmp_path / "folder")
    c = beside(folder, tmp_path, log, wt)
    (c / "app.py").write_text(os.urandom(40_000).hex())
    if how == "another remote":
        git(c, "remote", "add", "github", "https://github.com/acme/widgets.git")
    elif how == "through its folder":
        git(folder, "remote", "set-url", "origin", "https://github.com/acme/widgets.git")
        (folder / ".git" / "logs" / "refs" / "remotes" / "origin" / "HEAD").unlink(missing_ok=True)
    elif how == "its folder is gone":
        folder.rename(tmp_path / "moved")
    else:
        monkeypatch.setattr(handoff, "_temp_roots", lambda: [tmp_path / "other"])
    monkeypatch.setattr(handoff, "MAX_CLONES", 0)
    _, m = handoff.capture(wt, session_log=log)
    assert str(c) in [x["path"] for x in m["clones_left"]] and str(c) not in [x["path"] for x in m["clones_tests"]]


def test_a_copy_that_lists_branches_of_a_remote_it_no_longer_has_travels_whole(session, origin, tmp_path, just_a_folder):  # noqa: F811
    """What its remote had was left out of the pack, and the target had nowhere to fetch it from."""
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    git(c, "config", "--remove-section", "remote.origin")
    (c / "app.py").write_text("x\n")
    git(c, "commit", "-q", "-am", "local")
    _, m, target, report = move(wt, log, origin, tmp_path)
    assert report["ok"], report
    assert git(target / handoff.CLONES_DIR / "canopy", "rev-parse", "HEAD") == git(c, "rev-parse", "HEAD")


def test_a_copy_with_its_history_cut_short_and_no_remote_says_so(session, origin, tmp_path, just_a_folder):  # noqa: F811
    wt, log = session
    seed = tmp_path / "seed"
    (seed / "app.py").write_text("two\n")
    git(seed, "commit", "-q", "-am", "two")
    git(seed, "push", "-q", "origin", "main")
    (tmp_path / "scratch").mkdir()
    git(tmp_path / "scratch", "clone", "-q", "--depth", "1", origin.as_uri(), "cut")
    say(log, f"cd {tmp_path / 'scratch'} && git clone --depth 1 {origin.as_uri()} cut", wt)
    git(tmp_path / "scratch" / "cut", "remote", "remove", "origin")
    _, m = handoff.capture(wt, session_log=log)
    assert "cut short" in m["clones_left"][0]["why"]
