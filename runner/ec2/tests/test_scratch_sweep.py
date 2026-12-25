"""A cloud runner clears the scratch its turns leave behind, on its own.

A full root disk stops a CLI writing its session file under /tmp, so a vault
refresh fails and a turn crashes. The caches bootstrap prunes are not the only
cause: /tmp fills with week-old scratch clones agents make themselves
(/tmp/tmp.*, /tmp/ada-*, /tmp/sweep, ...), and WORK_DIR/sessions with chat
worktrees; nothing else removes either.

So the runner sweeps, when idle, every few hours and whenever the disk check
reads warn: old scratch in /tmp, old chat-session worktrees, then the caches if
the disk is still full. It NEVER deletes work that exists nowhere else — a git
clone with uncommitted changes or commits on no remote is kept, and named in a
`scratch` health check.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time
from collections import namedtuple

import pytest

DAY = 86400.0
OLD = time.time() - 30 * DAY


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo, msg):
    _git("-c", "user.email=t@t", "-c", "user.name=t", "add", "-A", cwd=repo)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg, cwd=repo)


def _age(path: pathlib.Path, when: float = OLD) -> None:
    """Make everything under `path` look untouched since `when`."""
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(root, name), (when, when), follow_symlinks=False)
    os.utime(path, (when, when), follow_symlinks=False)


@pytest.fixture
def box(cloud_runner, monkeypatch, tmp_path):
    """A /tmp, a WORK_DIR, an origin repo and an agent clone, all under tmp_path."""
    # No background gc / maintenance: a commit can start one, detached, and its
    # write into .git/objects lands after _age() — so the sweep reads the clone as
    # touched just now and skips it. Seen in CI only:
    # "touched=True newest=…/ada-cw-inv7/.git/objects 0s ago".
    for i, (key, value) in enumerate((("gc.auto", "0"), ("maintenance.auto", "false"))):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", value)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    work = tmp_path / "work"
    (work / "sessions").mkdir(parents=True)
    origin = tmp_path / "origin"
    origin.mkdir()
    _git("init", "-q", "-b", "main", cwd=origin)
    (origin / "README").write_text("x\n")
    _commit(origin, "v1")
    _git("config", "receive.denyCurrentBranch", "ignore", cwd=origin)
    agents = tmp_path / "agents"
    agents.mkdir()
    _git("clone", "-q", str(origin), str(agents / "hal"), cwd=tmp_path)
    monkeypatch.setattr(cloud_runner, "SCRATCH_ROOT", str(scratch))
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(work))
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(agents))
    monkeypatch.setattr(cloud_runner, "CLAUDE_PROJECTS_HOME", tmp_path / "projects")
    # Its own in-flight set: a sweep stops at the first turn it sees, and under
    # xdist a turn another test on this worker left running (or never popped) would
    # stop it before the first candidate — every "kept" assertion then reads [].
    monkeypatch.setattr(cloud_runner, "_IN_FLIGHT", {})
    return cloud_runner, scratch, work, origin, agents


def _clone(origin, dest):
    subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, capture_output=True)
    return dest


def _health(cr):
    return {c["name"]: c for c in cr.health_report()["checks"]}


def _seen(cr, path: pathlib.Path) -> str:
    """What a sweep would see at `path`, taken BEFORE it runs (its own `git status`
    rewrites files under .git). For the failure message: the clone-with-commits case
    can fail intermittently in CI only, with an empty `kept` and nothing logged, which leaves three silent
    skips — not a candidate, touched recently, or no unsaved work found."""
    now = time.time()
    newest = max(((os.lstat(os.path.join(r, n)).st_mtime, os.path.join(r, n))
                  for r, ds, fs in os.walk(path) for n in ds + fs), default=(0, ""))
    return (f"candidate={any(c == path for c, _ in cr._scratch_candidates(now))} "
            f"touched={cr._touched_since(path, now - cr.SCRATCH_MAX_AGE_SECONDS)} "
            f"newest={newest[1]} {now - newest[0]:.0f}s ago")


# ── /tmp scratch ────────────────────────────────────────────────────────────────

def test_old_scratch_is_removed(box):
    cr, scratch, *_ = box
    junk = scratch / "tmp.JUjoVAZa7U"
    (junk / "deep").mkdir(parents=True)
    (junk / "deep" / "big.bin").write_bytes(b"x" * 4096)
    note = scratch / "ada-dry.json"
    note.write_text("{}")
    _age(junk)
    _age(note)
    report = cr.sweep_scratch()
    assert not junk.exists() and not note.exists()
    assert report["freed"] >= 4096


def test_scratch_touched_recently_anywhere_inside_is_kept(box):
    """A directory's own mtime only moves when an entry is added or removed; a
    clone being worked in changes files deep inside it. The newest mtime anywhere
    in the tree is what says it is in use."""
    cr, scratch, *_ = box
    live = scratch / "canopy-fix"
    (live / "src").mkdir(parents=True)
    (live / "src" / "a.py").write_text("x")
    _age(live)
    os.utime(live / "src" / "a.py")  # edited just now
    cr.sweep_scratch()
    assert live.exists()


def test_a_clone_with_commits_on_no_remote_is_kept_and_named(box):
    cr, scratch, _work, origin, _ = box
    clone = _clone(origin, scratch / "ada-cw-inv7")
    _git("checkout", "-qb", "ada/inv7-needrestart", cwd=clone)
    (clone / "fix.sh").write_text("x")
    _commit(clone, "fix(runner/ec2): keep needrestart from restarting the runner mid-turn")
    _age(clone)
    seen = _seen(cr, clone)
    report = cr.sweep_scratch()
    assert clone.exists()
    assert [str(clone)] == [k["path"] for k in report["kept"]], (
        f"{seen} unsaved={cr._unsaved_git_work(clone)!r}")
    check = _health(cr)["scratch"]
    assert check["status"] == "warn"
    assert str(clone) in check["detail"] and "needrestart" in check["detail"]


def test_looking_at_a_kept_clone_does_not_make_it_look_used(box):
    """Once its work is pushed, it goes on the next sweep, not a week after the last one."""
    cr, scratch, _, origin, _ = box
    clone = _clone(origin, scratch / "ada-kept")
    _git("switch", "-qc", "work", cwd=clone)
    (clone / "new.py").write_text("x\n")
    _commit(clone, "only here")
    _age(clone)

    assert cr.sweep_scratch()["kept"]
    assert not cr._touched_since(clone, time.time() - DAY), _seen(cr, clone)


def test_a_branch_not_checked_out_still_counts(box):
    """`git log --branches --not --remotes`: an unpushed branch the clone has
    switched away from is as unrecoverable as the checked-out one."""
    cr, scratch, _work, origin, _ = box
    clone = _clone(origin, scratch / "work")
    _git("checkout", "-qb", "feat/membership-audit", cwd=clone)
    (clone / "f").write_text("x")
    _commit(clone, "feat(workspaces): audit membership changes")
    _git("checkout", "-q", "main", cwd=clone)
    _age(clone)
    cr.sweep_scratch()
    assert clone.exists()


def _squash_into_origin(origin, clone, branch, msg):
    """What GitHub's "Squash and merge" does: the branch's whole change lands on main
    as ONE new commit, so the branch's own commits never reach the remote."""
    diff = subprocess.run(["git", "diff", "main", branch], cwd=clone, check=True,
                          capture_output=True, text=True).stdout
    subprocess.run(["git", "apply"], input=diff, cwd=origin, check=True, text=True,
                   capture_output=True)
    _commit(origin, msg)
    _git("fetch", "-q", "origin", cwd=clone)


def test_a_branch_squash_merged_upstream_is_not_unsaved_work(box):
    """A squash merge puts the branch's change on main under a new sha, so the
    branch's own commits stay on no remote. The work is saved; the dir can go."""
    cr, scratch, _work, origin, _ = box
    clone = _clone(origin, scratch / "squashed")
    _git("checkout", "-qb", "feat/keep-awake", cwd=clone)
    (clone / "a.py").write_text("one\n")
    _commit(clone, "keep awake, part 1")
    (clone / "b.py").write_text("two\n")
    _commit(clone, "keep awake, part 2")
    _squash_into_origin(origin, clone, "feat/keep-awake", "Laptop runner: stay awake (squashed)")
    (origin / "later.txt").write_text("main moved on\n")
    _commit(origin, "an unrelated later commit")
    _git("fetch", "-q", "origin", cwd=clone)
    assert cr._unsaved_git_work(clone) == ""
    _age(clone)  # after the check: its `git status` rewrites files under .git
    cr.sweep_scratch()
    assert not clone.exists()


def test_a_branch_rebase_merged_upstream_is_not_unsaved_work(box):
    cr, scratch, _work, origin, _ = box
    clone = _clone(origin, scratch / "rebased")
    _git("checkout", "-qb", "fix/one", cwd=clone)
    (clone / "f").write_text("x\n")
    _commit(clone, "fix one")
    sha = _git("rev-parse", "HEAD", cwd=clone)
    (origin / "other.txt").write_text("main moved first\n")
    _commit(origin, "main moved first")  # so the pick gets a new sha, as a rebase-merge does
    _git("fetch", "-q", str(clone), sha, cwd=origin)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "cherry-pick", sha, cwd=origin)
    _git("fetch", "-q", "origin", cwd=clone)
    assert cr._unsaved_git_work(clone) == ""


def test_a_squash_that_differs_from_the_branch_keeps_it(box):
    """Main got a DIFFERENT version of the change (edited in review, or a partial
    merge): the branch's diff is not on main, so its work exists nowhere else."""
    cr, scratch, _work, origin, _ = box
    clone = _clone(origin, scratch / "diverged")
    _git("checkout", "-qb", "feat/x", cwd=clone)
    (clone / "a.py").write_text("mine\n")
    _commit(clone, "my version")
    (origin / "a.py").write_text("theirs\n")
    _commit(origin, "their version")
    _git("fetch", "-q", "origin", cwd=clone)
    assert "commits on no remote" in cr._unsaved_git_work(clone)
    _age(clone)
    cr.sweep_scratch()
    assert clone.exists()


def test_an_unmerged_branch_beside_a_squash_merged_one_still_keeps_the_clone(box):
    cr, scratch, _work, origin, _ = box
    clone = _clone(origin, scratch / "mixed")
    _git("checkout", "-qb", "feat/done", cwd=clone)
    (clone / "done.py").write_text("d\n")
    _commit(clone, "done")
    _squash_into_origin(origin, clone, "feat/done", "done (#1)")
    _git("checkout", "-q", "main", cwd=clone)
    _git("checkout", "-qb", "feat/open", cwd=clone)
    (clone / "open.py").write_text("o\n")
    _commit(clone, "still open")
    _git("checkout", "-q", "main", cwd=clone)
    assert "still open" in cr._unsaved_git_work(clone)


def test_a_clone_nested_in_a_scratch_dir_protects_the_whole_dir(box):
    cr, scratch, _work, origin, _ = box
    parent = scratch / "ada-43e84a56"
    parent.mkdir()
    _clone(origin, parent / "canopy-web")
    dirty = _clone(origin, parent / "canopy")
    (dirty / "README").write_text("changed\n")
    _age(parent)
    cr.sweep_scratch()
    assert dirty.exists()


def test_a_clean_pushed_clone_is_removed(box):
    cr, scratch, _work, origin, _ = box
    clone = _clone(origin, scratch / "sweep")
    _age(clone)
    cr.sweep_scratch()
    assert not clone.exists()


def test_the_runners_own_dirs_and_system_entries_are_never_touched(box, monkeypatch):
    cr, scratch, *_ = box
    work = scratch / "canopy-runner-work"
    work.mkdir()
    monkeypatch.setattr(cr, "WORK_DIR", str(work))
    hidden = scratch / ".X11-unix"
    private = scratch / "systemd-private-abc"
    for d in (hidden, private):
        d.mkdir()
    for d in (work, hidden, private):
        _age(d)
    cr.sweep_scratch()
    assert work.exists() and hidden.exists() and private.exists()


def test_another_users_scratch_is_left_alone(box, monkeypatch):
    cr, scratch, *_ = box
    theirs = scratch / "aws"
    theirs.mkdir()
    _age(theirs)
    real_lstat = os.lstat

    def lstat(path, *a, **kw):
        st = real_lstat(path, *a, **kw)
        if pathlib.Path(path) == theirs:
            fields = list(st)
            fields[4] = st.st_uid + 1  # st_uid
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(cr.os, "lstat", lstat)
    cr.sweep_scratch()
    assert theirs.exists()


def test_nothing_is_swept_while_a_turn_runs(box, monkeypatch):
    cr, scratch, *_ = box
    monkeypatch.setattr(cr, "_disk_pct", lambda: 50.0)
    junk = scratch / "tmp.old"
    junk.mkdir()
    _age(junk)
    cr._IN_FLIGHT["turn-1"] = None
    try:
        cr.sweep_scratch()
    finally:
        cr._IN_FLIGHT.pop("turn-1", None)
    assert junk.exists()


def _busy_and_full(cr, monkeypatch, *dirs, pct=96):
    """A turn is running, the disk is at `pct`, and these are the dirs processes stand in."""
    monkeypatch.setattr(cr, "_in_flight_ids", lambda: ["t1"])
    monkeypatch.setattr(cr, "_disk_pct", lambda: pct)
    monkeypatch.setattr(cr, "_process_dirs", lambda: {d.resolve() for d in dirs} or None)


def test_at_a_full_disk_old_scratch_goes_while_a_turn_runs_but_nothing_it_stands_in(box, monkeypatch):
    cr, scratch, *_ = box
    junk, used = scratch / "tmp.old", scratch / "tmp.used"
    for d in (junk, used / "inner"):
        d.mkdir(parents=True)
    _age(junk)
    _age(used)
    _busy_and_full(cr, monkeypatch, used / "inner")
    cr.sweep_scratch()
    assert not junk.exists() and used.exists()


def test_at_warn_a_busy_box_is_swept_too_but_nothing_idle_under_a_day_goes(box, monkeypatch):
    """A machine that always has a turn running sat at 81% and was never swept."""
    cr, scratch, work, origin, _ = box
    old = _clone(origin, work / "scratch" / "old")
    recent = work / "scratch" / "recent"     # not a clone: two of one origin share inodes
    recent.mkdir()
    _age(old, time.time() - 2 * DAY)
    _age(recent, time.time() - 20 * 3600)
    _busy_and_full(cr, monkeypatch, scratch, pct=85)
    cr.sweep_scratch()
    assert not old.exists() and recent.exists()


def test_a_turn_run_as_its_agents_own_user_keeps_its_folder(box, monkeypatch):
    """Its processes' folders cannot be read, so the turn's own state names it."""
    cr, scratch, work, origin, _ = box
    theirs = _clone(origin, work / "sessions" / "theirs")
    _age(theirs, time.time() - 30 * DAY)
    _busy_and_full(cr, monkeypatch, scratch)
    state = cr.TURN_STATE_ROOT / "t1"
    state.mkdir(parents=True)
    (state / "turn.json").write_text(json.dumps({"cwd": str(theirs)}))
    cr.sweep_scratch()
    assert theirs.exists()
    (state / "turn.json").unlink()
    cr.sweep_scratch()
    assert not theirs.exists()


def test_a_busy_full_box_that_cannot_see_its_processes_removes_nothing(box, monkeypatch):
    cr, scratch, *_ = box
    junk = scratch / "tmp.old"
    junk.mkdir()
    _age(junk)
    _busy_and_full(cr, monkeypatch)
    cr.sweep_scratch()
    assert junk.exists()


def test_a_directory_handed_to_a_turn_mid_sweep_is_kept(box, monkeypatch):
    """The turn's process has not started yet, so nothing stands in it: the mark keeps it."""
    cr, scratch, work, origin, _ = box
    old = _clone(origin, work / "sessions" / "old-chat")
    _age(old)
    _busy_and_full(cr, monkeypatch, scratch)
    real = cr._entry_bytes
    monkeypatch.setattr(cr, "_entry_bytes", lambda p: (cr._ensure_session_worktree(origin, p), real(p))[1])
    cr.sweep_scratch()
    assert old.exists()


def test_a_sweep_interrupted_mid_delete_is_finished_next_time(box):
    """The sweep renames before it deletes, so a turn can never be handed a
    half-deleted directory; a crash between the two leaves a tombstone, which
    the next sweep removes whatever its age."""
    cr, scratch, *_ = box
    tomb = scratch / ".canopy-reaped-tmp.x-123"
    tomb.mkdir()
    (tomb / "f").write_text("x")
    cr.sweep_scratch()
    assert not tomb.exists()


# ── chat-session worktrees ──────────────────────────────────────────────────────

def _session(cr, sid="06986abd-497e-4460-8eca-5fe782617cfc"):
    turn = {"agent_slug": "hal", "origin_ref": {"chat_session_id": sid}}
    return cr._turn_cwd(turn, "turn-abc-123"), turn


def test_an_idle_clean_session_worktree_is_removed_and_comes_back_on_its_next_turn(box):
    cr, _scratch, work, *_ = box
    path, turn = _session(cr)
    assert (path / ".git").exists()
    _age(path)
    cr.sweep_scratch()
    assert not path.exists()
    # The conversation is not lost: its transcript lives under ~/.claude/projects,
    # keyed by this same path, and the next turn re-makes the worktree there.
    again = cr._turn_cwd(turn, "turn-abc-456")
    assert again == path and (path / ".git").exists()


def test_a_session_whose_transcript_moved_recently_is_kept(box):
    """A long chat's worktree can sit unchanged for weeks while the conversation
    goes on; its transcript is what moves every turn."""
    cr, _scratch, work, *_ = box
    path, _turn = _session(cr)
    _age(path)
    tdir = cr.CLAUDE_PROJECTS_HOME / cr._encode_project_dir(path)
    tdir.mkdir(parents=True)
    (tdir / "s.jsonl").write_text("{}\n")
    cr.sweep_scratch()
    assert path.exists()


def test_a_session_with_uncommitted_work_is_kept(box):
    cr, _scratch, work, *_ = box
    path, _turn = _session(cr)
    (path / "notes.md").write_text("half done\n")
    _age(path)
    report = cr.sweep_scratch()
    assert path.exists()
    assert str(path) in [k["path"] for k in report["kept"]]


def test_a_session_worktree_does_not_inherit_the_clones_other_branches(box):
    """A worktree shares refs with its clone. Judging it by `--branches` would
    keep every session forever once any branch of the agent's clone is unpushed."""
    cr, _scratch, work, _origin, agents = box
    clone = agents / "hal"
    _git("checkout", "-qb", "local-only", cwd=clone)
    (clone / "x").write_text("x")
    _commit(clone, "only here")
    _git("checkout", "-q", "main", cwd=clone)
    path, _turn = _session(cr)
    _age(path)
    cr.sweep_scratch()
    assert not path.exists()


# ── when it runs ────────────────────────────────────────────────────────────────

_Usage = namedtuple("_Usage", "total used free")


@pytest.fixture
def hygiene(cloud_runner, monkeypatch):
    """maybe_sweep_disk with the sweep and the cache prune recorded, run inline."""
    cr = cloud_runner
    monkeypatch.setenv("DISK_SWEEP", "1")
    calls = []
    monkeypatch.setattr(cr, "sweep_scratch", lambda: calls.append("sweep") or {"freed": 0, "kept": []})
    monkeypatch.setattr(cr, "_prune_caches",
                        lambda idle=True: calls.append("prune" if idle else "prune-busy"))
    monkeypatch.setattr(cr, "_start_hygiene", lambda target: target())
    pct = {"v": 50}
    monkeypatch.setattr(cr.shutil, "disk_usage",
                        lambda p: _Usage(100 * 2**30, pct["v"] * 2**30, (100 - pct["v"]) * 2**30))
    return cr, calls, pct


def test_an_idle_box_sweeps_every_few_hours(hygiene):
    cr, calls, _ = hygiene
    assert cr.maybe_sweep_disk(now=1000.0) is True
    assert calls == ["sweep"]
    assert cr.maybe_sweep_disk(now=1000.0 + 60) is False
    assert cr.maybe_sweep_disk(now=1000.0 + cr.SWEEP_INTERVAL_SECONDS) is True


def test_a_full_disk_sweeps_sooner_and_prunes_the_caches_too(hygiene):
    cr, calls, pct = hygiene
    cr.maybe_sweep_disk(now=1000.0)
    calls.clear()
    pct["v"] = 85
    assert cr.maybe_sweep_disk(now=1000.0 + cr.SWEEP_PRESSURE_SECONDS) is True
    assert calls == ["sweep", "prune"]


def test_a_box_with_room_does_not_prune_the_caches(hygiene):
    cr, calls, _ = hygiene
    cr.maybe_sweep_disk(now=1000.0)
    assert "prune" not in calls


def test_off_switch(hygiene, monkeypatch):
    cr, calls, _ = hygiene
    monkeypatch.setenv("DISK_SWEEP", "0")
    assert cr.maybe_sweep_disk(now=1000.0) is False and calls == []


def test_a_full_disk_is_swept_while_turns_run_and_its_caches_pruned_as_bootstrap_does(
        hygiene, monkeypatch):
    """A box that always has a turn running never reached its caches (3.7 GB of uv on
    cloud-ec2-live at 100%): at warn it prunes them, without --idle — only what
    nothing references, as bootstrap does beside running turns."""
    cr, calls, pct = hygiene
    pct["v"] = 85
    monkeypatch.setattr(cr, "_in_flight_ids", lambda: ["t"])
    assert cr.maybe_sweep_disk(now=1000.0) is True
    assert calls == ["sweep", "prune-busy"]


def test_never_while_a_turn_runs_below_warn(hygiene):
    cr, calls, pct = hygiene
    pct["v"] = 75
    cr._IN_FLIGHT["t"] = None
    try:
        assert cr.maybe_sweep_disk(now=1000.0) is False
    finally:
        cr._IN_FLIGHT.pop("t", None)
    assert calls == []


def test_the_disk_check_no_longer_asks_a_person_to_refresh(cloud_runner, monkeypatch):
    cr = cloud_runner
    monkeypatch.setattr(cr.shutil, "disk_usage", lambda p: _Usage(100, 85, 15))
    by = _health(cr)
    assert by["disk"]["status"] == "warn"
    assert "refresh this runner" not in by["disk"]["detail"]


# ── WORK_DIR checkouts, nested clones, dependency dirs ──────────────────────────
# Agents leave checkouts in WORK_DIR itself (WORK_DIR/<name>, WORK_DIR/scratch/<name>,
# WORK_DIR/repos/<repo>/<key>), each with its own ~1 GB of node_modules/.venv. On
# one box that was 53 GB of 145, none of it swept.

def _with_deps(checkout: pathlib.Path) -> pathlib.Path:
    (checkout / "package.json").write_text("{}")
    nm = checkout / "node_modules" / "left-pad"
    nm.mkdir(parents=True)
    (nm / "index.js").write_bytes(b"x" * 4096)
    return checkout / "node_modules"


@pytest.mark.parametrize("where", ["labs-wt", "scratch/webconnect", "repos/pidchat-build/l4"])
def test_an_idle_clean_checkout_in_work_dir_is_removed(box, where):
    cr, _scratch, work, origin, _ = box
    dest = work / where
    dest.parent.mkdir(parents=True, exist_ok=True)
    clone = _clone(origin, dest)
    _age(clone)
    cr.sweep_scratch()
    assert not clone.exists()


@pytest.mark.parametrize("own", ["sessions", "repos", "agents", "attachments", "retired-clones", "scratch"])
def test_the_runners_own_work_dir_layout_is_not_a_candidate(box, own):
    cr, _scratch, work, *_ = box
    d = work / own
    d.mkdir(exist_ok=True)
    _age(d)
    cr.sweep_scratch()
    assert d.exists()


def test_the_shared_repo_clones_are_never_candidates(box):
    cr, _scratch, work, origin, _ = box
    clones = work / "repos" / ".clones"
    clones.mkdir(parents=True)
    bare = clones / "canopy-web.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(origin), str(bare)], check=True)
    _age(clones)
    cr.sweep_scratch()
    assert bare.exists()


def test_a_work_dir_checkout_with_commits_on_no_remote_is_kept(box):
    cr, _scratch, work, origin, _ = box
    clone = _clone(origin, work / "labs-supply")
    (clone / "new.txt").write_text("mine\n")
    _commit(clone, "unpushed work")
    _age(clone)
    report = cr.sweep_scratch()
    assert clone.exists()
    assert any("labs-supply" in k["path"] for k in report["kept"])


def test_a_clean_pushed_clone_nested_in_a_worktree_is_not_uncommitted_work(box):
    """An agent cloned `hub/` inside its session worktree: the outer repo sees
    `?? hub/`, but that clone is clean and pushed, so nothing would be lost."""
    cr, _scratch, work, origin, _ = box
    outer = _clone(origin, work / "sessions" / "5525c3f3")
    _clone(origin, outer / "hub")
    _age(outer)
    report = cr.sweep_scratch()
    assert not outer.exists(), report


def test_a_dirty_clone_nested_in_a_worktree_keeps_it(box):
    cr, _scratch, work, origin, _ = box
    outer = _clone(origin, work / "sessions" / "983a6aab")
    hub = _clone(origin, outer / "hub")
    (hub / "README").write_text("changed\n")
    _age(outer)
    report = cr.sweep_scratch()
    assert hub.exists()
    assert any("hub" in k["reason"] for k in report["kept"])


def test_other_untracked_files_beside_a_nested_clone_still_keep_it(box):
    cr, _scratch, work, origin, _ = box
    outer = _clone(origin, work / "sessions" / "dcdc7f61")
    _clone(origin, outer / "hub")
    (outer / "draft-reply.txt").write_text("only copy\n")
    _age(outer)
    cr.sweep_scratch()
    assert (outer / "draft-reply.txt").exists()


def test_a_kept_checkouts_idle_dependency_dirs_are_removed(box):
    """The checkout holds unsaved work, so it stays — but its node_modules is an
    install's output, and goes once the checkout has been idle DEPS_MAX_AGE."""
    cr, _scratch, work, origin, _ = box
    clone = _clone(origin, work / "sessions" / "82207379")
    (clone / "README").write_text("uncommitted\n")
    nm = _with_deps(clone)
    _age(clone)
    report = cr.sweep_scratch()
    assert clone.exists() and (clone / "README").read_text() == "uncommitted\n"
    assert not nm.exists()
    assert report["deps_freed"] >= 4096
    # …without restarting the checkout's own idle clock.
    assert os.lstat(clone).st_mtime < time.time() - 7 * DAY


def test_a_recent_checkouts_dependency_dirs_stay(box):
    cr, _scratch, work, origin, _ = box
    clone = _clone(origin, work / "hub-pro-prep")
    nm = _with_deps(clone)
    _age(clone, time.time() - 3 * 3600)  # touched three hours ago
    cr.sweep_scratch()
    assert nm.exists()


def test_a_checkout_idle_for_days_but_not_a_week_loses_only_its_deps(box):
    cr, _scratch, work, origin, _ = box
    clone = _clone(origin, work / "labs-commcare")
    nm = _with_deps(clone)
    _age(clone, time.time() - 3 * DAY)
    cr.sweep_scratch()
    assert clone.exists() and (clone / "README").exists()
    assert not nm.exists()


def test_a_dependency_dir_with_no_manifest_beside_it_is_left(box):
    cr, _scratch, work, origin, _ = box
    clone = _clone(origin, work / "vendored")
    (clone / "README").write_text("dirty\n")
    nm = clone / "node_modules" / "x"
    nm.mkdir(parents=True)
    (nm / "a.js").write_text("1")
    _age(clone)
    cr.sweep_scratch()
    assert nm.exists()


def test_a_venv_is_a_dependency_dir_too(box):
    cr, _scratch, work, origin, _ = box
    clone = _clone(origin, work / "sessions" / "c285f400")
    (clone / "README").write_text("dirty\n")
    (clone / "pyproject.toml").write_text("[project]\nname='x'\n")
    venv = clone / ".venv" / "lib"
    venv.mkdir(parents=True)
    _age(clone)
    cr.sweep_scratch()
    assert not (clone / ".venv").exists()


def test_a_session_whose_transcript_moved_keeps_its_deps(box):
    cr, _scratch, work, origin, tmp_agents = box
    clone = _clone(origin, work / "sessions" / "live-chat")
    (clone / "README").write_text("dirty\n")
    nm = _with_deps(clone)
    _age(clone)
    tdir = cr.CLAUDE_PROJECTS_HOME / cr._encode_project_dir(clone)
    tdir.mkdir(parents=True)
    (tdir / "t.jsonl").write_text("{}\n")
    cr.sweep_scratch()
    assert nm.exists()


def test_no_dependency_dir_is_removed_while_a_turn_runs(box, monkeypatch):
    cr, _scratch, work, origin, _ = box
    clone = _clone(origin, work / "sessions" / "busy")
    (clone / "README").write_text("dirty\n")
    nm = _with_deps(clone)
    _age(clone)
    monkeypatch.setattr(cr, "_disk_pct", lambda: 50.0)
    monkeypatch.setattr(cr, "_in_flight_ids", lambda: {"t1"})
    cr.sweep_scratch()
    assert nm.exists()


def test_a_checkout_cloned_straight_into_repos_is_not_gutted(box):
    """repos/<repo> is normally a dir of keyed worktrees; when it is itself a
    checkout, its tracked files are not candidates — only the nested worktrees are.
    Judged one by one, src/ and pyproject.toml hold no repo, so each was reaped."""
    cr, _scratch, work, origin, _ = box
    (work / "repos").mkdir(exist_ok=True)
    checkout = _clone(origin, work / "repos" / "canopy")
    (checkout / "src").mkdir()
    (checkout / "src" / "mod.py").write_text("x = 1\n")
    _commit(checkout, "src")
    _git("push", "-q", "origin", "HEAD:main", cwd=checkout)
    keyed = _clone(origin, checkout / "a3c5ba2a")
    _age(checkout)
    cr.sweep_scratch()
    assert (checkout / "README").exists() and (checkout / "src" / "mod.py").exists()
    assert not keyed.exists()


def _subagent_worktree(clone: pathlib.Path, name: str) -> pathlib.Path:
    wt = clone / ".claude" / "worktrees" / name
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git("worktree", "add", "-q", "--detach", str(wt), "HEAD", cwd=clone)
    return wt


def test_an_idle_clean_subagent_worktree_in_a_shared_clone_is_removed(box):
    cr, _scratch, work, origin, _ = box
    clones = work / "repos" / ".clones"
    clones.mkdir(parents=True)
    bare = clones / "canopy-web.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(origin), str(bare)], check=True)
    # As the runner sets its shared clones up: remote-tracking refs, so a worktree
    # at origin's tip is pushed work.
    _git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=bare)
    _git("fetch", "-q", "origin", cwd=bare)
    wt = _subagent_worktree(bare, "agent-ae0e382192a16dd40")
    _age(wt)
    cr.sweep_scratch()
    assert not wt.exists() and bare.exists()
    assert "agent-ae0e" not in _git("worktree", "list", cwd=bare)


def test_a_subagent_worktree_in_an_agent_clone_with_changes_keeps_but_loses_deps(box):
    cr, _scratch, _work, _origin, agents = box
    wt = _subagent_worktree(agents / "hal", "agent-a87a15d033e7c1295")
    (wt / "README").write_text("uncommitted\n")
    nm = _with_deps(wt)
    _age(wt)
    report = cr.sweep_scratch()
    assert wt.exists() and (wt / "README").read_text() == "uncommitted\n"
    assert not nm.exists()
    assert any("agent-a87a" in k["path"] for k in report["kept"])


def test_a_recent_subagent_worktree_is_kept(box):
    cr, _scratch, _work, _origin, agents = box
    wt = _subagent_worktree(agents / "hal", "agent-busy")
    cr.sweep_scratch()
    assert wt.exists()


def test_each_checkout_in_a_scratch_dir_is_judged_idle_on_its_own(box):
    """scratch/webconnect held six checkouts; one in use kept all six .venvs."""
    cr, _scratch, work, origin, _ = box
    parent = work / "scratch" / "webconnect"
    parent.mkdir(parents=True)
    idle = _clone(origin, parent / "labs-fp")
    busy = _clone(origin, parent / "wsOps")
    (idle / "README").write_text("dirty\n")  # keeps the whole dir as a candidate
    idle_nm, busy_nm = _with_deps(idle), _with_deps(busy)
    _age(parent)
    (busy / "README").write_text("edited just now\n")
    cr.sweep_scratch()
    assert parent.exists() and (idle / "README").exists()
    assert not idle_nm.exists()
    assert busy_nm.exists()


# ── pressure: the ages step down until the disk has room ───────────────────────

HOUR = 3600.0


def _pressure(cr, monkeypatch, readings):
    """The disk reads each of `readings` in turn, then the last one for ever."""
    seq = list(readings)
    monkeypatch.setattr(cr, "_disk_pct", lambda: seq.pop(0) if len(seq) > 1 else seq[0])


def test_with_room_a_two_day_old_checkout_stays(box, monkeypatch):
    cr, scratch, work, origin, _ = box
    co = _clone(origin, work / "scratch" / "webconnect")
    _age(co, time.time() - 2 * DAY)
    monkeypatch.setattr(cr, "_disk_pct", lambda: 50.0)
    cr.sweep_scratch()
    assert co.exists()


def test_under_pressure_a_saved_checkout_idle_past_a_rung_goes(box, monkeypatch):
    """A week is too long on a busy box: nearly every checkout is touched within one,
    so at warn the sweep steps its ages down and removes what can be re-cloned."""
    cr, scratch, work, origin, _ = box
    co = _clone(origin, work / "scratch" / "webconnect")
    _age(co, time.time() - 2 * DAY)
    monkeypatch.setattr(cr, "_disk_pct", lambda: 95.0)
    cr.sweep_scratch()
    assert not co.exists()


def test_under_pressure_unsaved_work_still_stays(box, monkeypatch):
    cr, scratch, work, origin, _ = box
    co = _clone(origin, work / "scratch" / "mine")
    (co / "new.txt").write_text("only here\n")
    _commit(co, "unpushed")
    _age(co, time.time() - 2 * DAY)
    monkeypatch.setattr(cr, "_disk_pct", lambda: 95.0)
    report = cr.sweep_scratch()
    assert co.exists()
    assert any("commits on no remote" in k["reason"] for k in report["kept"])


def test_under_pressure_nothing_younger_than_the_floor_goes(box, monkeypatch):
    cr, scratch, work, origin, _ = box
    co = _clone(origin, work / "scratch" / "fresh")
    _age(co, time.time() - min(cr.SWEEP_PRESSURE_RUNGS_SECONDS) / 2)
    monkeypatch.setattr(cr, "_disk_pct", lambda: 99.0)
    cr.sweep_scratch()
    assert co.exists()


def test_the_rungs_stop_once_the_disk_has_room(box, monkeypatch):
    """Oldest first: the 3-day-idle checkout goes, the disk drops under warn, and the
    20-hour-idle one is left for another day."""
    cr, scratch, work, origin, _ = box
    older = _clone(origin, work / "scratch" / "a-older")
    newer = _clone(origin, work / "scratch" / "b-newer")
    _age(older, time.time() - 3.5 * DAY)
    _age(newer, time.time() - 20 * HOUR)
    state = {"pct": 95.0}
    monkeypatch.setattr(cr, "_disk_pct", lambda: state["pct"])
    real = cr._reap
    monkeypatch.setattr(cr, "_reap", lambda p: (real(p), state.update(pct=70.0))[0])
    cr.sweep_scratch()
    assert not older.exists() and newer.exists()


def test_under_pressure_a_chat_whose_transcript_moved_today_stays(box, monkeypatch):
    cr, _scratch, work, *_ = box
    path, _turn = _session(cr)
    _age(path, time.time() - 2 * DAY)
    tdir = cr.CLAUDE_PROJECTS_HOME / cr._encode_project_dir(path)
    tdir.mkdir(parents=True)
    (tdir / "s.jsonl").write_text("{}\n")
    monkeypatch.setattr(cr, "_disk_pct", lambda: 95.0)
    cr.sweep_scratch()
    assert path.exists()


def test_under_pressure_dependency_dirs_go_after_the_floor(box, monkeypatch):
    cr, scratch, work, origin, _ = box
    co = _clone(origin, work / "scratch" / "app")
    (co / "new.txt").write_text("only here\n")
    _commit(co, "unpushed")                    # kept for its work ...
    (co / "package.json").write_text("{}")
    (co / "node_modules" / "x").mkdir(parents=True)
    _age(co, time.time() - 20 * HOUR)
    monkeypatch.setattr(cr, "_disk_pct", lambda: 95.0)
    cr.sweep_scratch()
    assert co.exists() and not (co / "node_modules").exists()  # ... but not its install


# ── an agent's own home (`--sweep-home`) ─────────────────────────────────────

@pytest.fixture
def agent_home(box, cloud_runner, monkeypatch, tmp_path):
    """The sweep as an agent's own user, in its home, with nothing else of that user's running."""
    monkeypatch.setattr(cloud_runner, "_HOME_SWEEP", {"on": False})
    monkeypatch.setattr(cloud_runner, "_another_process_of_mine", lambda: False)
    work = tmp_path / "work"
    for name in ("old", "fresh", "unsaved", "sessions/chat"):
        (work / name).mkdir(parents=True)
        (work / name / "f").write_text("x")
    _git("init", "-q", cwd=work / "unsaved")
    for name in ("old", "unsaved", "sessions/chat"):
        _age(work / name)
    return work


def test_an_agents_own_old_folders_go_and_its_unsaved_work_and_chats_stay(agent_home, cloud_runner, capsys):
    assert cloud_runner.sweep_home_main() == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["sessions"] == ["chat"] and len(out["kept"]) == 1 and "uncommitted" in out["kept"][0]
    assert sorted(p.name for p in agent_home.iterdir()) == ["fresh", "sessions", "unsaved"]
    assert (agent_home / "sessions" / "chat" / "f").exists()          # named for the turn broker, which removes it


def test_an_agents_sweep_stops_while_that_user_runs_anything(agent_home, cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_another_process_of_mine", lambda: True)
    monkeypatch.setattr(cloud_runner, "_disk_pct", lambda: 95.0)      # not even on a full disk
    cloud_runner.sweep_home_main()
    assert (agent_home / "old").exists()


def test_another_process_of_mine(cloud_runner, tmp_path):
    ask = cloud_runner._another_process_of_mine
    assert ask(tmp_path / "none") and ask(tmp_path)                   # cannot tell: busy
    (tmp_path / str(os.getpid())).mkdir()
    assert not ask(tmp_path)
    (tmp_path / "1").mkdir()                                          # owned by this test's user
    assert ask(tmp_path)
