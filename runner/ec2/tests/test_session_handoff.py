"""A transfer onto or off a cloud box carries the work (canopy_runner/handoff.py).

The packing itself is tested in runner/canopy_runner/tests/test_handoff.py; this
is the cloud box's use of it: packing a chat session's WORK_DIR/sessions/<id>
worktree as a source, restoring into it as a target (before Claude starts), and
putting the source's transcript where `--resume` finds it. canopy-web's half is
tests/test_session_handoff.py at the repo root.
"""
from __future__ import annotations

import base64
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "canopy_runner"))
from canopy_runner import handoff  # noqa: E402

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import agent_git  # noqa: E402


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def box(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(handoff, "_temp_roots", lambda: [])     # this test's own folder is one pytest made
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@e.com"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@e.com")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(cloud_runner, "CLAUDE_PROJECTS_HOME", tmp_path / "projects")
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(cloud_runner, "_handoff_core", lambda: handoff)
    monkeypatch.setitem(cloud_runner._HEALTH, "code_clone", {"status": "ok"})
    calls: list = []

    def api(method, path, body=None, **kw):
        calls.append((method, path, body))
        if path.endswith("/handoffs"):
            return 200, {"handoffs": box.due}
        return 200, {}

    monkeypatch.setattr(cloud_runner, "_api", api)
    box.calls, box.due, box.tmp = calls, [], tmp_path
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(origin), str(seed))
    (seed / "app.py").write_text("v1\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "init")
    git(seed, "push", "-q", "origin", "main")
    box.origin = origin
    return box


def _worktree(box, path: pathlib.Path) -> pathlib.Path:
    """A session directory the way `_turn_cwd` makes one: a detached worktree."""
    clone = box.tmp / f"clone-{path.name}"
    if not clone.exists():
        git(box.tmp, "clone", "-q", str(box.origin), str(clone))
    path.parent.mkdir(parents=True, exist_ok=True)
    git(clone, "worktree", "add", "-q", "--detach", str(path), "origin/main")
    return path


def _dirty(wt: pathlib.Path) -> None:
    git(wt, "checkout", "-q", "-b", "wip")
    (wt / "app.py").write_text("v2\n")
    git(wt, "commit", "-q", "-am", "local only")
    (wt / "app.py").write_text("v3 uncommitted\n")
    (wt / "new.txt").write_text("untracked\n")


def test_a_laptop_snapshot_restores_into_the_session_dir_and_resumes(cloud_runner, box):
    laptop = _worktree(box, box.tmp / "laptop" / "task")
    _dirty(laptop)
    sid = "0b5e3c9a-1111-4222-8333-444455556666"
    transcript = box.tmp / f"{sid}.jsonl"
    transcript.write_text(json.dumps({"sessionId": sid, "type": "user"}) + "\n")
    archive, manifest = handoff.capture(laptop, transcript=transcript)
    box_cwd = _worktree(box, cloud_runner._session_workdir("chat-1"))
    cloud_runner._api_bytes = lambda path: archive

    resumed = cloud_runner._restore_handoff("r1", {"id": "h1", "resume": True}, box_cwd, None)

    assert resumed == sid
    assert cloud_runner._resume_target_exists(box_cwd, sid)
    assert handoff.status_entries(box_cwd) == handoff.status_entries(laptop)
    assert git(box_cwd, "rev-parse", "HEAD") == git(laptop, "rev-parse", "HEAD")
    marker = json.loads(handoff.marker_path(box_cwd).read_text())
    assert marker["ok"] is True
    (method, path, body), = [c for c in box.calls if c[1].endswith("/restored")]
    assert path == "/runners/r1/handoffs/h1/restored" and body["report"]["ok"] is True


def test_no_resume_unless_canopy_planned_it(cloud_runner, box):
    laptop = _worktree(box, box.tmp / "laptop" / "task")
    transcript = box.tmp / "abcdef12-0000-0000-0000-000000000000.jsonl"
    transcript.write_text("{}\n")
    archive, _ = handoff.capture(laptop, transcript=transcript)
    box_cwd = _worktree(box, cloud_runner._session_workdir("chat-2"))
    cloud_runner._api_bytes = lambda path: archive
    assert cloud_runner._restore_handoff("r1", {"id": "h2", "resume": False}, box_cwd, None) == ""


def test_a_missing_snapshot_is_reported_not_swallowed(cloud_runner, box):
    box_cwd = _worktree(box, cloud_runner._session_workdir("chat-3"))
    cloud_runner._api_bytes = lambda path: None
    assert cloud_runner._restore_handoff("r1", {"id": "h3", "resume": True}, box_cwd, None) == ""
    marker = json.loads(handoff.marker_path(box_cwd).read_text())
    assert marker["ok"] is False and "could not download" in marker["error"]


def test_as_the_source_it_packs_the_session_dir_and_uploads_it_in_parts(cloud_runner, box):
    wt = _worktree(box, cloud_runner._session_workdir("chat-src"))
    _dirty(wt)
    box.due = [{"id": "h4", "session_id": "chat-src", "session_key": "sid", "project": "",
                "capture": True, "close": False, "transcript": False}]

    cloud_runner._drain_handoffs("r1")

    parts = [b for m, p, b in box.calls if p.endswith("/archive")]
    archive = b"".join(base64.b64decode(b["data"]) for b in parts)
    (_, _, captured), = [c for c in box.calls if c[1].endswith("/captured")]
    assert captured["ok"] is True and captured["manifest"]["sha256"]
    target = _worktree(box, box.tmp / "elsewhere" / "wt")
    assert handoff.restore(target, archive)["ok"]


def test_as_the_source_a_session_with_no_worktree_says_so(cloud_runner, box):
    box.due = [{"id": "h5", "session_id": "never-here", "session_key": "sid",
                "capture": True, "close": False}]
    cloud_runner._drain_handoffs("r1")
    (_, _, captured), = [c for c in box.calls if c[1].endswith("/captured")]
    assert captured["ok"] is False and "no worktree" in captured["error"]
    # Nothing here could be lost, so canopy-web need not keep the task as the only copy.
    assert captured["nothing"] is True


def test_a_plain_folder_session_packs_as_files_and_restores_on_the_target(cloud_runner, box):
    """An agent that works in a plain folder (no git checkout): the source packs its
    files, the target lays them down in a folder it does not have yet, and the
    report — read by the agent's first command — says every checksum matched."""
    sid = "plain-dir"
    d = cloud_runner._session_workdir(sid)
    (d / "drafts").mkdir(parents=True)
    (d / "drafts" / "campaign.md").write_text("someone's work\n")
    (d / ".state.json").write_text("{}\n")
    (d / "tool.sh").write_text("#!/bin/sh\n")
    (d / "tool.sh").chmod(0o755)
    box.due = [{"id": "h6", "session_id": sid, "session_key": "sid", "capture": True, "close": False}]

    cloud_runner._drain_handoffs("r1")

    (_, _, captured), = [c for c in box.calls if c[1].endswith("/captured")]
    assert captured["ok"] is True and captured["manifest"]["kind"] == "folder"
    archive = b"".join(base64.b64decode(b["data"]) for m, p, b in box.calls if p.endswith("/archive"))
    target = box.tmp / "fleet" / "sessions" / sid  # the target box: no folder yet
    cloud_runner._api_bytes = lambda path: archive

    assert cloud_runner._restore_handoff("r2", {"id": "h6", "resume": False}, target, None) == ""

    assert (target / "drafts" / "campaign.md").read_text() == "someone's work\n"
    assert (target / ".state.json").exists() and (target / "tool.sh").stat().st_mode & 0o777 == 0o755
    marker = json.loads((target / handoff.FOLDER_MARKER).read_text())
    assert marker["ok"] is True and marker["counts"]["files"] == 3
    (_, path, body), = [c for c in box.calls if c[1].endswith("/restored")]
    assert path == "/runners/r2/handoffs/h6/restored" and body["report"]["ok"] is True


def test_as_the_source_an_empty_plain_folder_is_nothing(cloud_runner, box):
    sid = "empty-dir"
    cloud_runner._session_workdir(sid).mkdir(parents=True)
    box.due = [{"id": "h7", "session_id": sid, "session_key": "sid", "capture": True, "close": False}]
    cloud_runner._drain_handoffs("r1")
    (_, _, captured), = [c for c in box.calls if c[1].endswith("/captured")]
    assert captured["ok"] is False and captured["nothing"] is True


def test_a_git_snapshot_restores_into_a_plain_folder_target(cloud_runner, box, monkeypatch):
    """The target box has no clone of the agent's repo, so the session's folder is
    plain: the restore makes it a checkout of the snapshot's origin."""
    laptop = _worktree(box, box.tmp / "laptop" / "task")
    _dirty(laptop)
    archive, _ = handoff.capture(laptop)
    target = cloud_runner._session_workdir("chat-plain")
    target.mkdir(parents=True)
    cloud_runner._api_bytes = lambda path: archive
    real = handoff.restore
    monkeypatch.setattr(handoff, "restore",
                        lambda wt, a, env=None: real(wt, a, env=env, origin_url=str(box.origin)))

    cloud_runner._restore_handoff("r1", {"id": "h8", "resume": False}, target, None)

    assert handoff.status_entries(target) == handoff.status_entries(laptop)
    assert json.loads(handoff.marker_path(target).read_text())["ok"] is True


def test_closing_sets_the_session_dir_aside_so_a_transfer_back_starts_clean(cloud_runner, box):
    wt = _worktree(box, cloud_runner._session_workdir("chat-6"))
    _dirty(wt)
    box.due = [{"id": "h6", "session_id": "chat-6", "session_key": "sid",
                "capture": False, "close": True}]

    cloud_runner._drain_handoffs("r1")

    assert not wt.exists()
    aside = [p for p in wt.parent.iterdir() if p.name.startswith("chat-6.handed-off-")]
    assert len(aside) == 1 and (aside[0] / "new.txt").exists()
    (_, _, result), = [c for c in box.calls if c[1].endswith("/close-result")]
    assert result == {"ok": True}


def _capture_due(cloud_runner, box, name: str) -> dict:
    _dirty(_worktree(box, cloud_runner._session_workdir(name)))
    return {"id": f"id-{name}", "session_id": name, "session_key": "sid", "capture": True, "close": False}


def _answers(cloud_runner, monkeypatch, box, suffix: str, *statuses: int) -> None:
    """canopy-web answers the first calls to `suffix` with `statuses`, then 200."""
    left = list(statuses)

    def api(method, path, body=None, **kw):
        box.calls.append((method, path, body))
        return (left.pop(0) if left and path.endswith(suffix) else 200), {}

    monkeypatch.setattr(cloud_runner, "_api", api)
    monkeypatch.setattr(cloud_runner, "HANDOFF_RETRY_SECONDS", 0)


@pytest.mark.parametrize("away", [0, 429, 503])
def test_an_upload_starts_over_when_canopy_web_was_away(cloud_runner, box, monkeypatch, away):
    item = _capture_due(cloud_runner, box, "chat-away")
    monkeypatch.setattr(handoff, "chunks", lambda archive: [archive[:100], archive[100:]])
    _answers(cloud_runner, monkeypatch, box, "/archive", 200, away)

    cloud_runner._act_on_handoffs("r1", handoff, [item])

    assert [b["part"] for _, p, b in box.calls if p.endswith("/archive")] == [0, 1, 0, 1]
    assert [b["ok"] for _, p, b in box.calls if p.endswith("/captured")] == [True]


def test_the_last_word_of_an_upload_is_said_again_when_it_was_lost(cloud_runner, box, monkeypatch):
    item = _capture_due(cloud_runner, box, "chat-last")
    _answers(cloud_runner, monkeypatch, box, "/captured", 502)
    cloud_runner._act_on_handoffs("r1", handoff, [item])
    assert len([1 for _, p, _ in box.calls if p.endswith("/archive")]) == 1
    assert len([1 for _, p, _ in box.calls if p.endswith("/captured")]) == 2


@pytest.mark.parametrize("status,kind,tries", [(503, "HandoffNotSent", 3), (422, "HandoffRefused", 1)])
def test_a_failed_upload_is_looked_at_again_soon_and_says_its_status(cloud_runner, box, monkeypatch,
                                                                     status, kind, tries):
    from canopy_runner import error_report

    item = _capture_due(cloud_runner, box, "chat-fail")
    _answers(cloud_runner, monkeypatch, box, "/archive", *[status] * 9)
    raised = []
    monkeypatch.setattr(cloud_runner, "_count_error", lambda: raised.append(sys.exc_info()[1]))
    now = cloud_runner.time.monotonic()
    cloud_runner._SYNC.update(supported=True, version=7, at=now, want=False, full=False)

    cloud_runner._act_on_handoffs("r1", handoff, [item])

    assert len([1 for _, p, _ in box.calls if p.endswith("/archive")]) == tries
    assert not [1 for _, p, _ in box.calls if p.endswith("/captured")]
    exc, = raised
    assert type(exc).__name__ == kind and exc.code == status
    # Only a refusal is a defect of ours; canopy-web being away is not counted.
    assert isinstance(exc, error_report.NOT_OURS) is (status == 503)
    assert cloud_runner._sync_due(now) == (False, False)
    assert cloud_runner._sync_due(cloud_runner.time.monotonic() + cloud_runner.HANDOFF_AGAIN_SECONDS) == (True, True)
    assert not cloud_runner._HANDOFF_LOCK.locked()


def test_two_threads_never_send_one_snapshot_at_once(cloud_runner, box, monkeypatch):
    """The second waits, sends nothing, and has the list read again."""
    import threading

    began, go = threading.Event(), threading.Event()
    seen = []

    def capture(runner_id, hc, item):
        seen.append(item["id"])
        began.set()
        assert go.wait(10)

    monkeypatch.setattr(cloud_runner, "_capture_handoff", capture)
    cloud_runner._SYNC.update(supported=True, version=7, at=cloud_runner.time.monotonic(), want=False, full=False)
    items = [{"id": "h9", "capture": True}]
    threads = [threading.Thread(target=cloud_runner._act_on_handoffs, args=("r1", handoff, items))
               for _ in range(2)]
    threads[0].start()
    assert began.wait(10)
    threads[1].start()
    threads[1].join(0.2)
    assert threads[1].is_alive() and not cloud_runner._SYNC["full"]
    go.set()
    for t in threads:
        t.join(10)
    assert seen == ["h9"] and cloud_runner._SYNC["full"] is True


def test_a_turn_waiting_on_a_person_leaves_transfers_to_the_boxs_loop(cloud_runner, box, monkeypatch):
    acted = []
    monkeypatch.setattr(cloud_runner, "_act_on_handoffs", lambda *a: acted.append(a))
    answer = {"version": 8, "handoffs": [{"id": "h10", "capture": True}]}
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **kw: (200, answer))
    cloud_runner._SYNC.update(supported=True, version=7, at=cloud_runner.time.monotonic(), want=False, full=False)

    cloud_runner._check_sync_for_answers("r1")

    assert acted == []
    assert cloud_runner.maybe_sync("r1") is True and len(acted) == 1


# ---- a session whose turns ran as the agent's own user (turn_broker.py) ----

HID = "795e26f0-5334-4946-b103-7c6217145f1d"
SID = "da98db9f-2566-432c-90f2-4c53a607a675"


@pytest.fixture
def own_user(cloud_runner, box, monkeypatch):
    """Agent `echo`'s dispatched turn: it ran in the turn's worktree, tidied away since, and left a
    clone with work in its own /tmp, which only a process the broker starts can see."""
    agents, turns = box.tmp / "agents", box.tmp / "turns"
    git(box.tmp, "clone", "-q", str(box.origin), str(agents / "echo"))
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(agents))
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(turns))
    monkeypatch.setattr(cloud_runner, "RUNNER_INSTANCE", "")
    monkeypatch.setattr(cloud_runner, "turn_user_adoptions", lambda slug, cwd, env: [("agent", "")])
    monkeypatch.setattr(cloud_runner, "HANDOFF_PACK_SECONDS", 20)
    own_user.wt = cloud_runner._agent_turns_root("echo") / "65326484"
    projects = turns / "default" / "agents" / "echo" / "transcripts" / "x"
    projects.mkdir(parents=True)
    own_user.log = projects / f"{SID}.jsonl"
    own_user.log.write_text(json.dumps({"timestamp": "2020-01-01T00:00:00Z", "cwd": str(own_user.wt)}) + "\n")
    cloud_runner.CLAUDE_PROJECTS_HOME.mkdir(parents=True)
    (cloud_runner.CLAUDE_PROJECTS_HOME / cloud_runner._encode_project_dir(own_user.wt)).symlink_to(projects)
    private = box.tmp / "private-tmp"
    own_user.scratch = (private / f"claude-{os.getuid()}" / cloud_runner._encode_project_dir(own_user.wt)
                        / SID / "scratchpad")
    own_user.scratch.mkdir(parents=True)
    own_user.clone = own_user.scratch / "canopy"
    git(box.tmp, "clone", "-q", str(box.origin), str(own_user.clone))
    _dirty(own_user.clone)
    own_user.ops, own_user.tamper = [], None

    def broker(op, body=b"", **f):
        own_user.ops.append(op)
        if op == "clear":
            shutil.rmtree(turns / "default" / "turns" / f["turn"], ignore_errors=True)
        if op == "git":
            return {"ok": True, **agent_git.prepare(agents / "echo", box.tmp / "echos-own", pathlib.Path(f["cwd"]))}
        if op != "spawn":
            return {"ok": True}
        attempt = turns / "default" / "turns" / f["turn"] / "attempt-1"
        attempt.mkdir(parents=True)
        # In that process too, `box.origin` (a folder) stands for GitHub: the agent can reach it anywhere.
        flag, boot, *rest = f["argv"][1:]
        boot = boot.replace("getattr(pkg.handoff,", "pkg.handoff._only_here = lambda url: not url\n"
                            "pkg.handoff._temp_roots = lambda: []\ngetattr(pkg.handoff,")
        assert "_only_here" in boot, boot
        done = subprocess.run([sys.executable, flag, boot, *rest], cwd=f["cwd"], capture_output=True, text=True,
                              env={**os.environ, **json.loads(body), "TMPDIR": str(private)})
        own_user.said = done.stderr
        if own_user.tamper:
            own_user.tamper(attempt)
        (attempt / "exit.json").write_text(json.dumps({"code": done.returncode}))
        return {"ok": True, "attempt": str(attempt)}

    monkeypatch.setattr(cloud_runner, "_turn_broker", broker)
    own_user.broker = broker
    box.due = [{"id": HID, "session_id": "chat-own", "session_key": SID, "project": "echo",
                "capture": True, "close": False, "transcript": False}]
    return own_user


def _captured(box) -> dict:
    (_, _, body), = [c for c in box.calls if c[1].endswith("/captured")]
    return body


def test_a_clone_in_the_agents_own_tmp_travels_though_the_turns_folder_is_gone(cloud_runner, box, own_user):
    assert not own_user.wt.exists()
    cloud_runner._drain_handoffs("r1")
    said = _captured(box)
    assert said["ok"] is True, (said, own_user.said)
    [row] = said["manifest"]["clones"]
    assert row["path"] == str(own_user.clone) and row["local_commits"] == 1
    archive = b"".join(base64.b64decode(b["data"]) for _, p, b in box.calls if p.endswith("/archive"))
    target = _worktree(box, box.tmp / "elsewhere" / "wt")
    report = handoff.restore(target, archive, clone_url=lambda repo: str(box.origin))
    assert report["ok"] is True, report
    assert (target / handoff.CLONES_DIR / "canopy" / "app.py").read_text() == "v3 uncommitted\n"
    assert own_user.ops[-1] == "clear"                       # nothing of it stays behind


@pytest.mark.parametrize("as_agent", [True, False])
def test_a_snapshot_canopy_web_asks_to_have_proven_is_tried_out_before_it_is_sent(cloud_runner, box, request, as_agent):
    if as_agent:
        request.getfixturevalue("own_user")
    else:
        wt = _worktree(box, cloud_runner._session_workdir("chat-p"))
        (wt / "new.py").write_text("x = 1\n")
        box.due = [{"id": HID, "session_id": "chat-p", "session_key": "", "project": "", "capture": True}]
    box.due[0]["prove"] = True
    cloud_runner._drain_handoffs("r1")
    said = _captured(box)
    assert said["ok"] and said["manifest"]["proof"] == {"ok": True, "why": ""}, said


def test_when_the_agents_own_user_cannot_be_asked_it_is_not_called_nothing(cloud_runner, box, own_user, monkeypatch):
    def refuse(op, body=b"", **f):
        raise OSError("the turn broker isn't answering")
    monkeypatch.setattr(cloud_runner, "_turn_broker", refuse)
    cloud_runner._drain_handoffs("r1")
    said = _captured(box)
    assert said["ok"] is False and not said.get("nothing") and "may be left behind" in said["error"]


def test_a_pack_that_is_a_link_is_not_read(cloud_runner, box, own_user):
    """The agent's user fills that folder: a link there would have the runner send one of its own files."""
    secret = box.tmp / "runner-secret"
    secret.write_text("secret")

    def tamper(attempt):
        (attempt / "pack.tar.gz").unlink()
        (attempt / "pack.tar.gz").symlink_to(secret)
    own_user.tamper = tamper
    cloud_runner._drain_handoffs("r1")
    said = _captured(box)
    assert said["ok"] is False and not [c for c in box.calls if c[1].endswith("/archive")]


@pytest.mark.parametrize("downloaded", [True, False])
def test_work_is_put_back_by_the_agents_own_user(cloud_runner, box, own_user, monkeypatch, downloaded):
    """Restoring runs git in the agent's folder, so it is that user's to do, not the runner's."""
    source = _worktree(box, box.tmp / "source")
    _dirty(source)
    archive, _ = handoff.capture(source)
    monkeypatch.setattr(cloud_runner, "_api_bytes", lambda path: archive if downloaded else None)
    monkeypatch.setattr(cloud_runner, "ATTACHMENT_DIR", box.tmp / "work" / "attachments")
    monkeypatch.setattr(handoff, "restore", lambda *a, **k: pytest.fail("restored as the runner"))
    target = _worktree(box, own_user.wt)
    cloud_runner._TURN_ENV.own_user = True
    try:
        assert cloud_runner._restore_handoff("r1", {"id": HID}, target, {"PATH": os.environ["PATH"]}, "echo") == ""
    finally:
        cloud_runner._TURN_ENV.own_user = False
    [(_, _, body)] = [c for c in box.calls if c[1].endswith("/restored")]
    assert body["report"]["restored"] is downloaded, (body, own_user.said)
    assert (target / "app.py").read_text() == ("v3 uncommitted\n" if downloaded else "v1\n")
    assert json.loads(handoff.marker_path(target).read_text())["restored"] is downloaded
    assert not list((box.tmp / "work").glob("attachments/*/*"))        # the snapshot is not left behind


def test_work_that_cannot_be_put_back_stops_the_turn(cloud_runner, box, own_user, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_api_bytes", lambda path: None)
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
    cloud_runner._TURN_ENV.own_user = True
    try:
        with pytest.raises(cloud_runner.TurnUserError, match="full"):
            cloud_runner._restore_handoff("r1", {"id": HID}, own_user.wt, {}, "echo")
    finally:
        cloud_runner._TURN_ENV.own_user = False


def test_a_dispatched_turns_own_folder_is_what_moves(cloud_runner, box):
    """Without turn users too: its work is in the turn's worktree, not in sessions/<id>."""
    wt = _worktree(box, cloud_runner._agent_turns_root("echo") / "65326484")
    _dirty(wt)
    log = cloud_runner.CLAUDE_PROJECTS_HOME / cloud_runner._encode_project_dir(wt) / f"{SID}.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text("{}\n")
    box.due = [{"id": HID, "session_id": "chat-disp", "session_key": SID, "project": "echo",
                "capture": True, "close": False}]
    cloud_runner._drain_handoffs("r1")
    said = _captured(box)
    assert said["ok"] is True and said["manifest"]["branch"] == "wip"


# ---- asked, while a run goes on, whether it could be packed ----

def _checks(box) -> list:
    return [b for _, p, b in box.calls if p.endswith("/pack-checks")]


def test_a_check_answers_without_sending_or_closing_anything(cloud_runner, box):
    wt = _worktree(box, cloud_runner._session_workdir("chat-live"))
    _dirty(wt)
    before = handoff.status_entries(wt)
    box.due = [{"id": "chat-live", "session_id": "chat-live", "session_key": "sid", "check": True}]
    cloud_runner._drain_handoffs("r1")
    assert _checks(box) == [{"session_id": "chat-live", "ok": True, "why": ""}]
    assert handoff.status_entries(wt) == before
    assert not [p for _, p, _ in box.calls if "/archive" in p or "/captured" in p or "/close" in p]


def test_a_check_that_cannot_be_done_as_the_agents_own_user_is_a_no(cloud_runner, box, own_user, monkeypatch):
    box.due = [{"id": HID, "session_id": "chat-own", "session_key": SID, "project": "echo", "check": True}]
    cloud_runner._drain_handoffs("r1")
    assert [c["ok"] for c in _checks(box)] == [True], own_user.said
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda *a, **f: (_ for _ in ()).throw(OSError("away")))
    cloud_runner._drain_handoffs("r1")
    assert _checks(box)[-1]["ok"] is False and "away" in _checks(box)[-1]["why"]


def test_the_scratch_files_of_a_turn_whose_folder_is_gone_travel(cloud_runner, box, own_user):
    shutil.rmtree(own_user.clone)
    (own_user.scratch / "notes.md").write_text("found it\n")
    cloud_runner._drain_handoffs("r1")
    said = _captured(box)
    assert said["ok"] is True and list(said["manifest"]["scratch"]["files"]) == [f"{SID}/notes.md"]


def _late(cloud_runner, box, monkeypatch, own_user=False):
    """A packed session with one clone, and the chat's folder that went on without it."""
    source = _worktree(box, box.tmp / "source")
    clone = source / "canopy"
    git(box.tmp, "clone", "-q", str(box.origin), str(clone))
    (clone / "app.py").write_text("in the clone\n")
    archive, manifest = handoff.capture(source)
    [row] = manifest["clones"]
    monkeypatch.setattr(cloud_runner, "_api_bytes", lambda path: archive)
    monkeypatch.setattr(handoff, "origin_url_for", lambda repo: str(box.origin))
    monkeypatch.setattr(handoff, "LATE_CLONES_PAUSE", 0)
    turn = {"late_clones": [{"handoff": HID, "paths": [row["path"]]}]}
    return row["path"], turn


def test_clones_a_move_missed_go_in_before_a_later_turn_and_the_agent_is_told(cloud_runner, box, monkeypatch):
    path, turn = _late(cloud_runner, box, monkeypatch)
    target = _worktree(box, cloud_runner._session_workdir("chat-late"))
    note = cloud_runner._restore_late_clones("r1", turn, target, None)
    to = target / handoff.CLONES_DIR / "canopy"
    assert (to / "app.py").read_text() == "in the clone\n"
    assert f"{path} is now at {to}" in note
    [(_, _, body)] = [c for c in box.calls if c[1] == f"/runners/r1/handoffs/{HID}/restored"]
    assert body["report"]["late_clones"] is True and body["report"]["ok"] is True


def test_the_agents_own_user_puts_late_clones_in(cloud_runner, box, own_user, monkeypatch):
    path, turn = _late(cloud_runner, box, monkeypatch)
    monkeypatch.setattr(cloud_runner, "ATTACHMENT_DIR", box.tmp / "work" / "attachments")
    monkeypatch.setattr(handoff, "restore_late_clones", lambda *a, **k: pytest.fail("restored as the runner"))
    target = _worktree(box, own_user.wt)
    cloud_runner._TURN_ENV.own_user = True
    try:
        cloud_runner._restore_late_clones("r1", turn, target, {"PATH": os.environ["PATH"]}, "echo")
    finally:
        cloud_runner._TURN_ENV.own_user = False
    [(_, _, body)] = [c for c in box.calls if c[1].endswith("/restored")]
    [got] = body["report"]["clones"]
    assert got["path"] == path, (body, own_user.said)     # its origin is a local folder, so git may refuse it


def test_late_clones_that_fail_are_reported_and_never_stop_the_turn(cloud_runner, box, monkeypatch):
    _, turn = _late(cloud_runner, box, monkeypatch)
    target = _worktree(box, cloud_runner._session_workdir("chat-late2"))
    monkeypatch.setattr(handoff, "restore_late_clones", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert cloud_runner._restore_late_clones("r1", turn, target, None) == ""
    [(_, _, body)] = [c for c in box.calls if c[1].endswith("/restored")]
    assert body["report"]["ok"] is False and "disk full" in str(body["report"]["mismatch"])
    box.calls.clear()
    monkeypatch.setattr(cloud_runner, "_api_bytes", lambda path: None)     # canopy-web away: not a try
    assert cloud_runner._restore_late_clones("r1", turn, target, None) == ""
    assert box.calls == []


@pytest.mark.parametrize("fails, tries, reports, arrives", [
    (2, 3, 3, True), (3, 3, 3, False), (0, 3, 1, True), (1, 1, 1, False), (1, None, 1, False)])
def test_every_try_canopy_allows_is_made_before_the_agent_is_told(
        cloud_runner, box, monkeypatch, fails, tries, reports, arrives):
    path, turn = _late(cloud_runner, box, monkeypatch)
    if tries is not None:      # an older canopy-web names none
        turn["late_clones"][0]["tries"] = tries
    target = _worktree(box, cloud_runner._session_workdir("chat-late3"))
    real, calls = handoff.restore_late_clones, []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) <= fails:
            raise OSError("network")
        return real(*a, **k)

    monkeypatch.setattr(handoff, "restore_late_clones", flaky)
    note = cloud_runner._restore_late_clones("r1", turn, target, None)
    assert (f"{path} is now at" in note) is arrives
    assert len([c for c in box.calls if c[1].endswith("/restored")]) == reports


def test_a_try_brings_only_the_clones_still_missing(cloud_runner, box, monkeypatch):
    _, turn = _late(cloud_runner, box, monkeypatch)
    turn["late_clones"][0].update(paths=["/a", "/b"], tries=3)
    asked = []

    def one_each(cwd, archive, paths, env=None, **_):
        asked.append(paths)
        return {"late_clones": True, "ok": len(paths) == 1, "clones": [{"path": paths[0], "to": "x", "ok": True}]}

    monkeypatch.setattr(handoff, "restore_late_clones", one_each)
    note = cloud_runner._restore_late_clones("r1", turn, box.tmp, None)
    assert asked == [["/a", "/b"], ["/b"]] and "/a is now at x; /b is now at x" in note


def _tries(cloud_runner, monkeypatch, turn, takes=0.0, tries=3):
    """Every try fails after `takes` seconds of a clock that only pauses and tries move. -> (what is given to each, slept)"""
    now, given, slept = [1000.0], [], []
    turn["late_clones"][0]["tries"] = tries
    monkeypatch.setattr(handoff, "LATE_CLONES_PAUSE", 5)
    monkeypatch.setattr(cloud_runner.time, "monotonic", lambda: now[0])

    def sleep(s):
        slept.append(s)
        now[0] += s

    def fails(*a, seconds=None, **k):
        given.append(seconds)
        now[0] += takes
        raise OSError("network")

    monkeypatch.setattr(cloud_runner.time, "sleep", sleep)
    monkeypatch.setattr(handoff, "restore_late_clones", fails)
    return given, slept


def _reports(box) -> int:
    return len([c for c in box.calls if c[1].endswith("/restored")])


def test_all_tries_share_one_download_and_short_pauses(cloud_runner, box, monkeypatch):
    _, turn = _late(cloud_runner, box, monkeypatch)
    archive, downloads = cloud_runner._api_bytes(""), []
    monkeypatch.setattr(cloud_runner, "_api_bytes", lambda path: downloads.append(path) or archive)
    given, slept = _tries(cloud_runner, monkeypatch, turn)
    cloud_runner._restore_late_clones("r1", turn, box.tmp, None)
    assert len(given) == _reports(box) == 3 and len(downloads) == 1 and slept == [5, 5]


@pytest.mark.parametrize("takes, made", [(100, 3), (400, 2), (500, 1), (2000, 1)])
def test_the_tries_together_take_no_longer_than_one_may(cloud_runner, box, monkeypatch, takes, made):
    _, turn = _late(cloud_runner, box, monkeypatch)
    given, slept = _tries(cloud_runner, monkeypatch, turn, takes)
    cloud_runner._restore_late_clones("r1", turn, box.tmp, None)
    assert len(given) == _reports(box) == made and given[0] is None
    assert all(takes <= s <= cloud_runner.HANDOFF_RESTORE_SECONDS - takes for s in given[1:])


def test_a_stopped_turn_tries_no_more(cloud_runner, box, monkeypatch):
    _, turn = _late(cloud_runner, box, monkeypatch)
    given, slept = _tries(cloud_runner, monkeypatch, turn)
    turn["id"] = "t-stopped"
    monkeypatch.setitem(cloud_runner._STOP_REQUESTED, "t-stopped", 0.0)
    cloud_runner._restore_late_clones("r1", turn, box.tmp, None)
    assert len(given) == 1 and slept == []


def test_a_stop_during_the_pause_is_heard(cloud_runner, box, monkeypatch):
    _, turn = _late(cloud_runner, box, monkeypatch)
    given, slept = _tries(cloud_runner, monkeypatch, turn)
    turn["id"] = "t-stopped"
    monkeypatch.setattr(cloud_runner, "stop_requested", lambda t: t == "t-stopped" and bool(slept))
    cloud_runner._restore_late_clones("r1", turn, box.tmp, None)
    assert len(given) == 1 and slept == [5]


def test_a_canopy_runner_that_knows_no_more_tries_makes_one(cloud_runner, box, monkeypatch):
    _, turn = _late(cloud_runner, box, monkeypatch)
    given, _ = _tries(cloud_runner, monkeypatch, turn)
    monkeypatch.delattr(handoff, "LATE_CLONES_PAUSE")
    monkeypatch.delattr(handoff, "late_tries")
    assert cloud_runner._restore_late_clones("r1", turn, box.tmp, None) == ""
    assert given == [None] and _reports(box) == 1


def test_a_report_canopy_web_did_not_take_ends_the_tries(cloud_runner, box, monkeypatch):
    """Nothing was counted, so no second message is sent: as with one try."""
    _, turn = _late(cloud_runner, box, monkeypatch)
    given, _ = _tries(cloud_runner, monkeypatch, turn)
    monkeypatch.setattr(cloud_runner, "_api", lambda *a, **k: (0, None))
    cloud_runner._restore_late_clones("r1", turn, box.tmp, None)
    assert len(given) == 1


def test_the_agents_own_user_gets_only_the_time_that_is_left(cloud_runner, box, monkeypatch):
    _, turn = _late(cloud_runner, box, monkeypatch)
    _tries(cloud_runner, monkeypatch, turn)
    given = []

    def own(*a, seconds=cloud_runner.HANDOFF_RESTORE_SECONDS, **k):
        given.append(seconds)
        raise cloud_runner.TurnUserError("no")

    monkeypatch.setattr(cloud_runner, "_restore_as_turn_user", own)
    monkeypatch.setattr(cloud_runner._TURN_ENV, "own_user", True, raising=False)
    cloud_runner._restore_late_clones("r1", turn, box.tmp, None, "echo")
    assert given == [900, 895, 890]


def _closed_check(cloud_runner, box, sid="chat-own", **item) -> dict:
    box.due = [{"id": None, "session_id": sid, "session_key": SID, "project": "echo", "capture": False,
                "close": False, "check": True, "closed": True, **item}]
    cloud_runner._drain_handoffs("r1")
    (_, _, said), = [c for c in box.calls if c[1].endswith("/pack-checks")]
    assert not [c for c in box.calls if c[1].endswith(("/archive", "/captured"))]    # only the answer is sent
    return said


def test_a_closed_session_is_looked_at_as_its_own_user_and_its_folder_goes_again(
        cloud_runner, box, own_user, monkeypatch):
    theirs = box.tmp / "turns" / "default" / "agents" / "echo" / "worktree" / own_user.wt.name

    def broker(op, body=b"", **f):       # as the real one: the folder is its own, the runner has a link to it
        if op == "adopt" and f["kind"] == "worktree" and not own_user.wt.is_symlink():
            theirs.mkdir(parents=True)
            own_user.wt.parent.mkdir(parents=True, exist_ok=True)
            own_user.wt.symlink_to(theirs)
        if op != "spawn":
            return own_user.broker(op, body, **f)
        own_user.wt.unlink()             # the agent's user sees the folder itself there: a mount
        theirs.rename(own_user.wt)
        try:
            return own_user.broker(op, body, **f)
        finally:
            own_user.wt.rename(theirs)
            own_user.wt.symlink_to(theirs)
    monkeypatch.setattr(cloud_runner, "_turn_broker", broker)
    said = _closed_check(cloud_runner, box)
    assert said["ok"] and said["work"] is True, (said, own_user.said)
    assert said["held"] == {"mine": [], "others": []}
    assert theirs.exists() and not os.path.lexists(own_user.wt)     # made again only to look


def test_a_closed_session_with_everything_pushed_has_nothing_to_lose(cloud_runner, box, own_user):
    shutil.rmtree(own_user.clone)
    git(box.tmp, "clone", "-q", str(box.origin), str(own_user.clone))
    said = _closed_check(cloud_runner, box)
    assert said["ok"] and said["work"] is False, (said, own_user.said)


def test_a_closed_session_that_cannot_be_looked_at_is_not_called_nothing(cloud_runner, box, own_user, monkeypatch):
    def refuse(op, body=b"", **f):
        raise OSError("the turn broker isn't answering")
    monkeypatch.setattr(cloud_runner, "_turn_broker", refuse)
    said = _closed_check(cloud_runner, box)
    assert said["ok"] is False and said["work"] is None and "may be left behind" in said["why"]


@pytest.mark.parametrize("state", ["work", "clean", "gone"])
def test_a_closed_chat_the_runner_itself_ran(cloud_runner, box, state):
    wt = cloud_runner._session_workdir("chat-1")
    if state != "gone":
        _worktree(box, wt)
    if state == "work":
        _dirty(wt)
    said = _closed_check(cloud_runner, box, "chat-1", project="")
    assert said["ok"] and said["work"] is (state == "work"), said


def test_a_packer_that_died_says_how_it_ended(cloud_runner, monkeypatch, tmp_path):
    """Nothing but a missing answer file was said of it, so nobody could tell why a machine was kept."""
    from canopy_runner import handoff as hc
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(tmp_path))
    out = tmp_path / (cloud_runner.RUNNER_INSTANCE or "default") / "turns" / "h1" / "attempt-1"
    out.mkdir(parents=True)
    (out / "exit.json").write_text('{"code": 137}')
    (out / "stderr.log").write_text("Traceback\n  boom: no memory\n")
    monkeypatch.setattr(cloud_runner, "_ask_turn_broker", lambda *a, **k: None)
    monkeypatch.setattr(cloud_runner, "_adopt_folders", lambda *a: None)
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda *a, **k: {"attempt": str(out)})
    with pytest.raises(hc.SnapshotError, match=r"exit code 137: Traceback boom: no memory"):
        cloud_runner._capture_as_turn_user(hc, {"id": "h1", "project": "ada"}, tmp_path, None)


def test_nothing_is_packed_before_a_restart_has_its_own_code(cloud_runner, box, monkeypatch):
    """A release's one try at a pack that had failed ran with the packer of the release before it."""
    tried, asked = [], []
    monkeypatch.setattr(cloud_runner, "_capture_handoff", lambda _r, _hc, item: tried.append(item["id"]))
    monkeypatch.setattr(cloud_runner, "sync_again_in", asked.append)
    monkeypatch.delitem(cloud_runner._HEALTH, "code_clone")
    cloud_runner._act_on_handoffs("r1", handoff, [{"id": "h1", "capture": True}])
    assert not tried and asked == [5]
    cloud_runner._set_check("code_clone", "warn", "could not sync")     # an older clone beats none
    cloud_runner._act_on_handoffs("r1", handoff, [{"id": "h1", "capture": True}])
    assert tried == ["h1"]
