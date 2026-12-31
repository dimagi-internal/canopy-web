"""Packing a session's work on one box and unpacking it on another (handoff.py).

Real git throughout: a bare `origin`, a source clone with work in every state a
session leaves it in, and a target worktree made the way a runner makes one (a
fresh worktree of its own clone at origin/main)."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from canopy_runner import handoff


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def origin(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(bare), str(seed))
    (seed / "app.py").write_text("print('v1')\n")
    (seed / "README.md").write_text("readme\n")
    (seed / ".gitignore").write_text(".env\nbuild/\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "init")
    git(seed, "push", "-q", "origin", "main")
    return bare


def clone(origin, path):
    git(path.parent, "clone", "-q", str(origin), str(path))
    return path


def target_worktree(origin, tmp_path, name="target"):
    """A runner's fresh worktree: its own clone, detached at origin/main."""
    c = clone(origin, tmp_path / f"{name}-clone")
    wt = tmp_path / name
    git(c, "worktree", "add", "-q", "--detach", str(wt), "origin/main")
    return wt


@pytest.fixture
def dirty_source(origin, tmp_path):
    """Every state at once: a never-pushed branch with two local commits, a
    staged change, an unstaged change on top of it, a deleted file, untracked
    files (one binary, one nested), an ignored .env and an unignored secret."""
    src = clone(origin, tmp_path / "source")
    git(src, "checkout", "-q", "-b", "feature/never-pushed")
    (src / "lib.py").write_text("x = 1\n")
    git(src, "add", "lib.py")
    git(src, "commit", "-q", "-m", "local one")
    (src / "lib.py").write_text("x = 2\n")
    git(src, "commit", "-q", "-am", "local two")
    (src / "app.py").write_text("print('staged')\n")
    git(src, "add", "app.py")
    (src / "app.py").write_text("print('staged')\nprint('unstaged on top')\n")
    git(src, "rm", "-q", "README.md")
    (src / "notes.txt").write_text("new, untracked\n")
    (src / "pkg").mkdir()
    (src / "pkg" / "blob.bin").write_bytes(bytes(range(256)) * 4)
    (src / ".env").write_text("SECRET=ignored\n")
    (src / ".env.local").write_text("SECRET=not-ignored-but-secret\n")
    return src


def test_capture_records_every_kind_of_work(dirty_source):
    archive, m = handoff.capture(dirty_source)
    assert m["branch"] == "feature/never-pushed"
    assert m["local_commits"] == 2
    assert m["staged_files"] == ["README.md", "app.py"] or sorted(m["staged_files"]) == ["README.md", "app.py"]
    assert m["unstaged_files"] == ["app.py"]
    assert sorted(m["untracked_files"]) == ["notes.txt", "pkg/blob.bin"]
    # The ignored .env is never even considered; the unignored one is skipped AND named.
    assert [s["path"] for s in m["skipped"]] == [".env.local"]
    assert m["repo"].endswith("origin")
    assert m["bytes"] == len(archive)
    members = handoff._members(archive)
    assert ".env" not in str(list(members)) or all(".env" not in k for k in members)
    assert "local.bundle" in members


def test_round_trip_matches_source_status_and_diff(origin, dirty_source, tmp_path):
    archive, m = handoff.capture(dirty_source)
    wt = target_worktree(origin, tmp_path)
    report = handoff.restore(wt, archive)
    assert report["ok"], report
    assert git(wt, "rev-parse", "HEAD") == git(dirty_source, "rev-parse", "HEAD")
    assert git(wt, "symbolic-ref", "--short", "HEAD") == "feature/never-pushed"
    expected = [e for e in handoff.status_entries(dirty_source) if e != "?? .env.local"]
    assert handoff.status_entries(wt) == expected
    assert git(wt, "diff", "--binary", "HEAD") == git(dirty_source, "diff", "--binary", "HEAD")
    assert git(wt, "diff", "--cached") == git(dirty_source, "diff", "--cached")
    assert (wt / "pkg" / "blob.bin").read_bytes() == (dirty_source / "pkg" / "blob.bin").read_bytes()
    assert not (wt / ".env").exists() and not (wt / ".env.local").exists()
    assert "git status matches" in handoff.summary(report)


def test_pushed_branch_still_carries_its_commits(origin, tmp_path):
    src = clone(origin, tmp_path / "source")
    git(src, "checkout", "-q", "-b", "pushed")
    (src / "a.txt").write_text("a\n")
    git(src, "add", "a.txt")
    git(src, "commit", "-q", "-m", "a")
    git(src, "push", "-q", "-u", "origin", "pushed")
    (src / "a.txt").write_text("a changed\n")
    archive, m = handoff.capture(src)
    assert m["local_commits"] == 0 and m["upstream"] == "origin/pushed"
    # Carried all the same: the branch could be deleted on origin before the restore.
    assert m["carried_commits"] == 1 and "local.bundle" in handoff._members(archive)
    wt = target_worktree(origin, tmp_path)
    report = handoff.restore(wt, archive)
    assert report["ok"], report
    assert git(wt, "rev-parse", "--abbrev-ref", "@{u}") == "origin/pushed"


def test_a_commit_whose_branch_was_deleted_on_origin_travels(origin, tmp_path):
    """Pushed, squash-merged, branch deleted on origin: the source still has a stale
    `origin/<branch>`, so the commit looks pushed. It must travel anyway."""
    src = clone(origin, tmp_path / "source")
    git(src, "checkout", "-q", "-b", "merged")
    (src / "m.txt").write_text("m\n")
    git(src, "add", "m.txt")
    git(src, "commit", "-q", "-m", "m")
    git(src, "push", "-q", "-u", "origin", "merged")
    git(origin, "branch", "-D", "merged")  # origin deletes it; the source keeps its ref
    git(src, "checkout", "-q", "--detach")
    archive, m = handoff.capture(src)
    assert m["local_commits"] == 0 and m["carried_commits"] == 1
    report = handoff.restore(target_worktree(origin, tmp_path), archive)
    assert report["ok"], report
    assert report["head"] == git(src, "rev-parse", "HEAD")


def test_a_shallow_target_fetches_a_commit_older_than_its_cut(origin, tmp_path):
    """A cloud box clones shallow; the source sits on an older commit of main. A plain
    fetch never reaches it — the restore asks origin for it."""
    src = clone(origin, tmp_path / "source")
    old_head = git(src, "rev-parse", "HEAD")
    seed = clone(origin, tmp_path / "seed2")
    for n in range(3):
        (seed / "app.py").write_text(f"print({n})\n")
        git(seed, "commit", "-q", "-am", f"later {n}")
    git(seed, "push", "-q", "origin", "main")
    git(src, "checkout", "-q", "--detach", old_head)
    archive, m = handoff.capture(src)
    assert m["carried_commits"] == 0
    shallow = tmp_path / "shallow-clone"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", str(shallow))
    wt = tmp_path / "shallow-wt"
    git(shallow, "worktree", "add", "-q", "--detach", str(wt), "origin/main")
    report = handoff.restore(wt, archive)
    assert report["ok"], report
    assert git(wt, "rev-parse", "HEAD") == old_head


@pytest.mark.parametrize("restored_by_an_old_runner", [False, True])
def test_a_second_move_off_a_shallow_box_carries_only_the_work(origin, tmp_path, monkeypatch,
                                                               restored_by_an_old_runner):
    """The restore fetches the commit with its history into a clone whose main is cut, so
    the next capture took the repo's whole history for unpushed work."""
    seed = clone(origin, tmp_path / "seed2")
    for n in range(6):
        (seed / "app.py").write_text(f"print({n})\n")
        git(seed, "commit", "-q", "-am", f"later {n}")
    git(seed, "push", "-q", "origin", "main")
    src = clone(origin, tmp_path / "source")
    git(src, "checkout", "-q", "--detach", "HEAD~3")
    archive, _ = handoff.capture(src)
    shallow = tmp_path / "shallow-clone"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", str(shallow))
    wt = tmp_path / "shallow-wt"
    git(shallow, "worktree", "add", "-q", "--detach", str(wt), "origin/main")
    with monkeypatch.context() as m:
        if restored_by_an_old_runner:
            m.setattr(handoff, "_whole_history", lambda *a, **k: False)
        assert handoff.restore(wt, archive)["ok"]
        assert handoff._is_shallow(wt) is restored_by_an_old_runner
    (wt / "new.txt").write_text("work\n")
    git(wt, "add", "new.txt")
    git(wt, "commit", "-q", "-m", "real work")
    archive, m = handoff.capture(wt)
    assert m["carried_commits"] == 1
    report = handoff.restore(target_worktree(origin, tmp_path), archive)
    assert report["ok"], report


def test_clean_tree_restores_just_the_branch(origin, tmp_path):
    src = clone(origin, tmp_path / "source")
    archive, m = handoff.capture(src)
    assert m["status"] == [] and m["local_commits"] == 0
    report = handoff.restore(target_worktree(origin, tmp_path), archive)
    # `main` is held by the target clone's own checkout, so it lands detached at
    # the same commit — and says so rather than failing.
    assert report["ok"] and report["head"] == m["head"]
    assert any("checked out elsewhere" in n for n in report["notes"])


def test_restore_never_moves_a_branch_another_checkout_is_using(origin, tmp_path):
    """git 2.43 lets `checkout -B` take a branch checked out in another worktree and move it,
    which leaves that checkout's files looking like someone's uncommitted work."""
    src = clone(origin, tmp_path / "source")
    archive, m = handoff.capture(src)
    wt = target_worktree(origin, tmp_path)
    other = tmp_path / "target-clone"
    (other / "app.py").write_text("print('v2')\n")
    git(other, "commit", "-q", "-am", "newer")
    newer = git(other, "rev-parse", "main")
    report = handoff.restore(wt, archive)
    assert report["ok"] and report["head"] == m["head"] and report["branch"] == ""
    assert git(other, "rev-parse", "main") == newer
    assert git(other, "status", "--porcelain") == ""


def test_restore_refuses_a_target_with_tracked_changes(origin, dirty_source, tmp_path):
    archive, _ = handoff.capture(dirty_source)
    wt = target_worktree(origin, tmp_path)
    (wt / "app.py").write_text("someone's work here\n")
    report = handoff.restore(wt, archive)
    assert not report["ok"] and "already has uncommitted changes" in report["error"]
    assert (wt / "app.py").read_text() == "someone's work here\n"


def test_runtime_files_already_in_the_target_are_left_alone(origin, dirty_source, tmp_path):
    """emdash / the desktop runtime write their own settings as they make the
    worktree; those are not work, and must neither block the restore nor fail
    its check."""
    archive, _ = handoff.capture(dirty_source)
    wt = target_worktree(origin, tmp_path)
    (wt / ".claude").mkdir()
    (wt / ".claude" / "settings.local.json").write_text("{}")
    report = handoff.restore(wt, archive)
    assert report["ok"], report
    assert (wt / ".claude" / "settings.local.json").read_text() == "{}"


def test_a_session_back_where_its_work_never_left_is_restored(dirty_source):
    """On 30 Dec 2026 a machine was kept after its chats had moved: each one's work counted as lost on its return."""
    archive, m = handoff.capture(dirty_source)
    before = handoff.status_entries(dirty_source)
    report = handoff.restore(dirty_source, archive)
    assert report["ok"] and report["restored"] and not report["mismatch"]
    assert report["counts"]["unstaged"] == len(m["unstaged_files"]) and handoff.status_entries(dirty_source) == before


def test_restore_never_overwrites_an_untracked_file(origin, dirty_source, tmp_path):
    archive, _ = handoff.capture(dirty_source)
    wt = target_worktree(origin, tmp_path)
    (wt / "notes.txt").write_text("mine\n")
    report = handoff.restore(wt, archive)
    assert not report["ok"] and "would be overwritten" in report["error"]
    assert (wt / "notes.txt").read_text() == "mine\n"


def test_restore_refuses_a_different_repo(dirty_source, tmp_path, origin):
    archive, _ = handoff.capture(dirty_source)
    other = tmp_path / "other.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(other))
    wt = target_worktree(origin, tmp_path)
    git(wt, "remote", "set-url", "origin", str(other))
    report = handoff.restore(wt, archive)
    assert not report["ok"] and "the snapshot is of" in report["error"]


def test_size_cap_drops_the_transcript_first_then_refuses(dirty_source, tmp_path):
    transcript = tmp_path / "1234-abcd.jsonl"
    transcript.write_text("".join(json.dumps({"n": i, "pad": os.urandom(150).hex()}) + "\n" for i in range(50)))
    archive, m = handoff.capture(dirty_source, transcript=transcript)
    assert m["transcript"] == {"session_id": "1234-abcd", "records": 50}
    assert handoff.read_transcript(archive) == transcript.read_bytes()
    small = len(handoff.capture(dirty_source)[0])
    _, m2 = handoff.capture(dirty_source, transcript=transcript, max_bytes=small + 512)
    assert m2["transcript"] is None and m2["transcript_dropped"]
    with pytest.raises(handoff.SnapshotError, match="over the"):
        handoff.capture(dirty_source, max_bytes=100)


def test_marker_lives_in_the_git_dir_not_the_tree(origin, tmp_path):
    wt = target_worktree(origin, tmp_path)
    path = handoff.write_marker(wt, {"ok": True})
    assert path is not None and json.loads(path.read_text()) == {"ok": True}
    assert handoff.status_entries(wt) == []


def test_normalize_remote_spellings():
    same = {handoff.normalize_remote(u) for u in (
        "https://github.com/dimagi-internal/canopy-web.git",
        "git@github.com:dimagi-internal/canopy-web.git",
        "https://x-access-token:abc@github.com/dimagi-internal/canopy-web",
    )}
    assert same == {"github.com/dimagi-internal/canopy-web"}


def test_unsafe_paths_are_never_written(origin, tmp_path):
    import io
    import tarfile

    src = clone(origin, tmp_path / "source")
    archive, _ = handoff.capture(src)
    members = handoff._members(archive)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in {**members, "untracked/../escape.txt": b"x",
                           "untracked/.git/hooks/post-checkout": b"x"}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    wt = target_worktree(origin, tmp_path)
    report = handoff.restore(wt, buf.getvalue())
    assert not (tmp_path / "escape.txt").exists()
    assert len([n for n in report["notes"] if "unsafe path" in n]) == 2


# ---- a session folder that is not a git checkout -------------------------

@pytest.fixture
def plain_folder(tmp_path):
    """An agent session's folder with no git: nested, hidden and executable files,
    plus what never travels (a secret, a dependency dir, a symlink, a huge file)."""
    d = tmp_path / "plain-src"
    (d / "notes").mkdir(parents=True)
    (d / "notes" / "plan.md").write_text("the plan\n")
    (d / ".hidden").write_text("dotfile\n")
    (d / ".claude").mkdir()
    (d / ".claude" / "settings.json").write_text("{}\n")
    (d / "run.sh").write_text("#!/bin/sh\necho hi\n")
    os.chmod(d / "run.sh", 0o750)
    (d / "data.bin").write_bytes(bytes(range(256)) * 8)
    (d / ".env").write_text("SECRET=1\n")
    (d / "node_modules" / "dep").mkdir(parents=True)
    (d / "node_modules" / "dep" / "index.js").write_text("x\n")
    os.symlink(d / "notes" / "plan.md", d / "link.md")
    return d


def test_a_plain_folder_round_trips_with_hidden_files_and_permissions(plain_folder, tmp_path):
    archive, m = handoff.capture(plain_folder)
    assert m["kind"] == "folder"
    assert sorted(m["files"]) == [".claude/settings.json", ".hidden", "data.bin",
                                  "notes/plan.md", "run.sh"]
    skipped = {s["path"] for s in m["skipped"]}
    assert {".env", "node_modules/", "link.md"} <= skipped

    target = tmp_path / "sessions" / "s1"  # missing: restore makes it
    report = handoff.restore(target, archive)
    assert report["ok"] is True and report["restored"] is True, report
    assert report["counts"]["files"] == 5
    for rel in m["files"]:
        assert (target / rel).read_bytes() == (plain_folder / rel).read_bytes()
    # Whatever mode this machine could give the source file (Windows has no 0o750).
    assert (target / "run.sh").stat().st_mode == (plain_folder / "run.sh").stat().st_mode
    assert not (target / ".env").exists() and not (target / "node_modules").exists()
    assert "plain folder" in handoff.summary(report) and "checksum" in handoff.summary(report)


def test_a_plain_folder_packed_on_posix_restores_clean_on_windows(plain_folder, tmp_path, monkeypatch):
    """Windows keeps only the owner's write bit, so 0o750 comes back as 0o666: not a mismatch."""
    os.chmod(plain_folder / "data.bin", 0o444)
    archive, _ = handoff.capture(plain_folder)
    real_chmod = os.chmod
    monkeypatch.setattr(handoff.platform_jobs, "is_windows", lambda: True)
    monkeypatch.setattr(handoff.os, "chmod",
                        lambda path, mode: real_chmod(path, 0o666 if mode & 0o200 else 0o444))
    report = handoff.restore(tmp_path / "t", archive)
    assert report["ok"] is True and report["mismatch"] == [], report


def test_a_plain_folder_restore_never_overwrites_a_different_file(plain_folder, tmp_path):
    archive, _ = handoff.capture(plain_folder)
    target = tmp_path / "t"
    (target / "notes").mkdir(parents=True)
    (target / "notes" / "plan.md").write_text("someone else's plan\n")
    (target / ".hidden").write_text("dotfile\n")  # identical: fine
    report = handoff.restore(target, archive)
    assert report["ok"] is False and "would be overwritten" in report["error"]
    assert "notes/plan.md" in report["error"]
    assert (target / "notes" / "plan.md").read_text() == "someone else's plan\n"
    assert not (target / "run.sh").exists()  # nothing written at all


def test_a_plain_folder_restore_reports_a_checksum_mismatch(plain_folder, tmp_path):
    import io
    import tarfile

    archive, _ = handoff.capture(plain_folder)
    members = handoff._members(archive)
    members["files/notes/plan.md"] = b"tampered\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    report = handoff.restore(tmp_path / "t", buf.getvalue())
    assert report["restored"] is True and report["ok"] is False
    assert report["mismatch"] == [{"what": "files", "missing": [], "changed": ["notes/plan.md"]}]


def test_a_plain_folder_is_capped(plain_folder):
    with pytest.raises(handoff.SnapshotError, match="over the"):
        handoff.capture(plain_folder, max_bytes=100)
    old = handoff.MAX_FOLDER_FILES
    handoff.MAX_FOLDER_FILES = 2
    try:
        with pytest.raises(handoff.SnapshotError, match="file cap"):
            handoff.capture(plain_folder)
    finally:
        handoff.MAX_FOLDER_FILES = old


def test_a_plain_folder_marker_sits_beside_the_files_and_is_never_packed(plain_folder, tmp_path):
    path = handoff.write_marker(plain_folder, {"ok": True})
    assert path == plain_folder / handoff.FOLDER_MARKER
    _, m = handoff.capture(plain_folder)
    assert handoff.FOLDER_MARKER not in m["files"]
    missing = tmp_path / "not-yet"
    assert handoff.write_marker(missing, {"ok": False}) == missing / handoff.FOLDER_MARKER


def test_a_git_snapshot_into_a_plain_folder_makes_it_a_checkout(origin, dirty_source, tmp_path):
    """The target has no clone of the repo, so the session's folder is plain: it
    becomes a checkout of the snapshot's origin, and the work restores exactly."""
    archive, _ = handoff.capture(dirty_source)
    target = tmp_path / "sessions" / "plain"
    target.mkdir(parents=True)
    (target / "scratch.txt").write_text("already here\n")
    report = handoff.restore(target, archive, origin_url=str(origin))
    assert report["ok"] is True, report
    assert any("made it one of" in n for n in report["notes"])
    assert git(target, "rev-parse", "HEAD") == git(dirty_source, "rev-parse", "HEAD")
    assert (target / "scratch.txt").read_text() == "already here\n"
    assert handoff.marker_path(target).parent.name == ".git"


def test_a_git_snapshot_into_a_plain_folder_that_cannot_be_made_one_is_left_alone(
        dirty_source, tmp_path):
    archive, _ = handoff.capture(dirty_source)
    target = tmp_path / "plain"
    target.mkdir()
    report = handoff.restore(target, archive, origin_url=str(tmp_path / "no-such-origin"))
    assert report["ok"] is False and report["error"]
    assert not (target / ".git").exists()


def test_origin_url_for_a_github_repo_only():
    assert handoff.origin_url_for("github.com/hlo-rgb/campaigndesk") == \
        "https://github.com/hlo-rgb/campaigndesk.git"
    assert handoff.origin_url_for("") == ""
    assert handoff.origin_url_for("canopy.example.com/git/ws/agent") == ""
