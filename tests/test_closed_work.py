"""Before a machine goes, the closed sessions it ran are looked at for work nobody pushed (canopy_sessions/closed_work.py).

What canopy finds it saves, for the session to get back when someone writes in it; what it cannot save, or cannot
look at, keeps the machine for a stated time and is told to the person whose work it is.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.canopy_sessions import (
    alerts_handoff,
    attention_blocked,
    attention_saved,
    blocked,
    closed_work,
    control,
    handoff,
    judging,
    lineage_api,
    reaper,
    runner_leave,
    send,
)
from apps.canopy_sessions.models import HandoffArchive, RunnerBinding, Session, SessionHandoff
from apps.harness import sensitivity, services
from apps.harness.models import Runner, RunnerLeave, Turn

from .fixtures.runner_leave import _bound_to, _session, _turn, ctx  # noqa: F401 — the fixture
from .test_blocked_until_answered import CLOSING_WORDS
from .test_managed_child_signals import _reply

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runner" / "canopy_runner"))
from canopy_runner import clones  # noqa: E402
from canopy_runner import handoff as box  # noqa: E402

pytestmark = pytest.mark.django_db
_WORLD = ctx
DATA = b"\x1f\x8b the work"


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    settings.CHAT_STUB_EXECUTOR = False


@pytest.fixture
def able(ctx):  # noqa: F811
    """The machine runs code that answers for closed sessions."""
    services.heartbeat(ctx.old, active_turn_ids=[], pack_check=closed_work.ANSWERS)
    return ctx


def _closed(ctx, key="done", **kw):  # noqa: F811
    s = _session(ctx, key, **kw)
    control.archive_session(s)
    return s


def _leave(ctx, **kw):  # noqa: F811
    RunnerLeave.objects.create(runner=ctx.old, to_runner=ctx.new, started_by=ctx.user, **kw)
    return runner_leave.drain(ctx.old.pk)


def _report(ctx):  # noqa: F811
    return runner_leave.report(RunnerLeave.objects.get(runner=ctx.old))


def _due(ctx) -> list:  # noqa: F811
    return ctx.c.get(f"/api/harness/runners/{ctx.old.id}/handoffs").json()["handoffs"]


def _answer(ctx, s, **said):  # noqa: F811
    r = ctx.c.post(f"/api/harness/runners/{ctx.old.id}/pack-checks", content_type="application/json",
                   data={"session_id": str(s.pk), "ok": True, "why": "", **said})
    assert r.status_code == 200 and r.json()["recorded"], r.content


def _packed(s, data=DATA, **manifest):
    h = SessionHandoff.objects.get(session=s)
    handoff.receive_part(h, part=0, parts=1, data=data)
    return handoff.record_capture(h, ok=True, error="", manifest={
        "branch": "wip", "head": "a" * 40, "local_commits": 2, "sha256": hashlib.sha256(data).hexdigest(), **manifest})


def _alerts() -> dict:
    return {a.subject_key: a for a in alerts_handoff.reconcile(timezone.now())}


def _saved_for(user):
    return attention_saved.items(SimpleNamespace(user=user), slugs={"w1"})


def test_a_machine_waits_until_its_closed_sessions_are_looked_at_and_nothing_found_lets_it_go(able):
    s = _closed(able)
    out = _leave(able)
    assert not out["done"] and out["closed_to_check"] == 1 and "closed session" in out["summary"]
    (item,) = _due(able)
    assert item["check"] and item["closed"] and item["session_id"] == str(s.pk)
    _answer(able, s, work=False)
    assert _report(able)["done"] and not SessionHandoff.objects.exists() and _bound_to(s) == able.old.pk
    assert not _due(able)


def test_work_found_is_saved_the_session_stays_closed_and_its_person_is_told(able):
    s = _closed(able)
    _leave(able)
    _answer(able, s, work=True)
    assert not _report(able)["done"]                       # not before the copy is here
    h = _packed(s)
    s.refresh_from_db()
    assert s.status == Session.ARCHIVED and not Turn.objects.exists()
    assert h.parked and h.closed_session and h.work_of == able.user and _bound_to(s) == able.new.pk
    (item,) = _due(able)
    assert item["close"]
    handoff.record_close(h, ok=True, error="")
    assert _report(able)["done"]
    row, = _saved_for(able.user)
    assert "2 commits" in row.body and "Write in the session" in row.body and str(s.pk) in row.url
    # Kept a month, not the week an idle chat's snapshot is.
    HandoffArchive.objects.update(created_at=timezone.now() - dt.timedelta(days=20))
    handoff.drop_old_archives(timezone.now())
    assert HandoffArchive.objects.exists()
    handoff.drop_old_archives(timezone.now() + dt.timedelta(days=11))
    assert not HandoffArchive.objects.exists() and not _saved_for(able.user)


@pytest.mark.parametrize("how", ["error", "cannot tell", "silent", "older code"])
def test_a_check_that_fails_counts_as_maybe_work(ctx, how):  # noqa: F811
    if how != "older code":
        services.heartbeat(ctx.old, active_turn_ids=[], pack_check=closed_work.ANSWERS)
    s = _closed(ctx)
    _leave(ctx)
    if how == "error":
        _answer(ctx, s, ok=False, why="the turn broker is away")
    elif how == "cannot tell":
        _answer(ctx, s)
    elif how == "silent":
        for _ in range(closed_work.MAX_ASKS):
            leave = RunnerLeave.objects.get(runner=ctx.old)
            assert not SessionHandoff.objects.exists()
            leave.checks[str(s.pk)]["asked_at"] = (timezone.now() - closed_work.WAIT).isoformat()
            leave.save()
            runner_leave.tick()
    assert SessionHandoff.objects.get(session=s).capture_status == SessionHandoff.PENDING
    assert not _report(ctx)["done"]


def test_work_that_cannot_be_saved_keeps_the_machine_for_a_stated_time_and_its_person_knows(able):
    s = _closed(able)
    _leave(able)
    _answer(able, s, work=True)
    h = handoff.record_capture(SessionHandoff.objects.get(session=s), ok=False, manifest=None, error="disk full")
    assert h.close_status == SessionHandoff.KEPT and not _report(able)["done"]
    alert = _alerts()[f"handoff:{h.pk}"]
    until = f"{closed_work.keeps_until(h):%-d %B, %H:%M} UTC"
    assert until in alert.body and "write in the session" in alert.body.lower()
    assert alerts_handoff.default_person(SimpleNamespace(subject_key=alert.subject_key)) == able.user

    # Its time runs out: the machine goes, and what its person reads says so.
    SessionHandoff.objects.filter(pk=h.pk).update(created_at=timezone.now() - closed_work.HOLD_FOR)
    assert _report(able)["done"]
    after = _alerts()[f"handoff:{h.pk}"]
    assert "no longer keeps" in after.body and after.fingerprint != alert.fingerprint


def test_a_machine_that_stops_answering_is_not_waited_for_longer_than_the_limit(able):
    _closed(able)
    _leave(able)
    Runner.objects.filter(pk=able.old.pk).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=1))
    runner_leave.tick()
    assert _report(able)["closed_to_check"] == 1
    RunnerLeave.objects.update(started_at=timezone.now() - closed_work.HOLD_FOR)
    assert _report(able)["done"]


def test_a_private_conversations_files_are_never_copied_so_its_machine_is_kept(able, monkeypatch):
    s = _closed(able)
    monkeypatch.setattr(sensitivity, "is_sensitive", lambda x: getattr(x, "pk", None) == s.pk)
    _leave(able)
    _answer(able, s, work=True)
    h = SessionHandoff.objects.get(session=s)
    assert h.close_status == SessionHandoff.KEPT and h.target_runner is None and _bound_to(s) == able.old.pk
    assert not [x for x in _due(able) if x["capture"]]
    out = _report(able)
    assert not out["done"] and out["closed_to_check"] == 0 and [w["session_id"] for w in out["work_left"]] == [str(s.pk)]
    # Its person says nothing there is needed: the machine sets the folder aside and goes.
    alert = SimpleNamespace(subject_key=f"handoff:{h.pk}")
    assert f"handoff:{h.pk}" in _alerts()
    alerts_handoff.perform(alert, able.user, "close")
    (item,) = _due(able)
    assert item["close"]
    handoff.record_close(SessionHandoff.objects.get(pk=h.pk), ok=True, error="")
    assert _report(able)["done"]


def test_deleted_conversations_and_those_that_never_ran_there_are_not_looked_at(able):
    gone, never = _closed(able, "deleted"), _closed(able, "never")
    Session.objects.filter(pk=gone.pk).update(content_deleted_at=timezone.now())
    RunnerBinding.objects.filter(session=never).update(session_key="")
    assert _leave(able)["done"]


def test_only_so_many_are_asked_about_at_once(able, monkeypatch):
    monkeypatch.setattr(closed_work, "BATCH", 2)
    every = [_closed(able, f"s{n}") for n in range(3)]
    _leave(able)
    assert len(_due(able)) == 2
    _answer(able, every[0], work=False)
    assert len(_due(able)) == 2 and _report(able)["closed_to_check"] == 2


def test_held_work_no_session_answers_for_keeps_the_machine_up_to_the_limit(able):
    a, b = _closed(able, "a"), _closed(able, "b")
    _leave(able)
    _answer(able, a, work=True, held={"mine": ["ada/one"], "others": ["ada/two", "ada/three"]})
    _answer(able, b, work=False, held={"mine": ["ada/three"], "others": ["ada/one", "ada/two"]})
    out = _report(able)
    assert out["held_left"] == ["ada/two"] and not out["done"] and "held folders" in out["summary"]
    RunnerLeave.objects.update(started_at=timezone.now() - closed_work.HOLD_FOR)
    assert not _report(able)["held_left"]


# -- 26 December 2026, from beginning to end, with real files ---------------------------------

def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _machine(tmp_path, name, origin):
    """A machine's disk: a home, and a session's folder checked out in it."""
    home = tmp_path / name
    folder = home / "work" / "session"
    folder.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", str(origin), str(folder))
    return home, folder


@pytest.mark.parametrize("closed_by", ["nobody", "a person"])
def test_the_26_december_loss_replayed_and_the_code_survives(able, tmp_path, monkeypatch, closed_by):
    """A blocked report, a closing summary, the machine replaced. Whether the session is still open then, or a
    person closed it, the code it held on that machine comes back on the next one."""
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@example.com")
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "app.py").write_text("v1\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "first")
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))

    # The old machine: a clone with two commits never pushed, and a bundle of them in the held folder.
    home, folder = _machine(tmp_path, "old", origin)
    clone, held = folder / "repo", home / ".hal" / "held" / "ACME-1"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    for n in (1, 2):
        (clone / f"mail{n}.py").write_text(f"part {n}\n")
        _git(clone, "add", ".")
        _git(clone, "commit", "-qm", f"part {n}")
    tip = _git(clone, "rev-parse", "HEAD")
    held.mkdir(parents=True)
    command = f"D={held}; mkdir -p $D && git bundle create $D/mail.bundle origin/main..HEAD"
    _git(clone, "bundle", "create", str(held / "mail.bundle"), "origin/main..HEAD")
    log = tmp_path / "log.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in (
        {"timestamp": (timezone.now() - dt.timedelta(minutes=5)).isoformat()},
        {"message": {"content": [{"type": "tool_use", "input": {"command": command}}]}})) + "\n")

    # The evening itself: dispatched by another conversation, blocked, then the closing words.
    parent = Session.objects.create(workspace=able.ws, created_by=able.user, title="the asker")
    asked = _turn(parent, status=Turn.DONE, initiator_kind="user", initiator_user=able.user)
    child = _session(able, "child", ownership="managed", parent_session=parent, parent_turn=asked)
    run = _turn(child, status=Turn.DONE, claimed_by=able.old, claimed_at=timezone.now())
    _reply(child, CLOSING_WORDS)
    lineage_api.report_back(child, asker=able.user, summary="May I ship it?", kind="blocked")
    run.report_title, run.report_summary = "Built, not shipped", "Nothing is pushed."
    lineage_api.relay_closeout(run)
    assert not reaper.reap(session_ids=[child.pk], ignore_ttl=True)
    child.refresh_from_db()
    assert child.status == Session.ACTIVE and blocked.is_unanswered(child) and judging.asks_something(CLOSING_WORDS)
    if closed_by == "a person":
        control.archive_session(child, user=able.user)

    # The machine is replaced. It packs what it is asked for, as its runner does.
    _leave(able)
    if closed_by == "a person":
        with monkeypatch.context() as m:
            m.setenv("HOME", str(home))
            assert box.own_work(box.capture(folder, session_log=log)[1])
        _answer(able, child, work=True)
    item, = [x for x in _due(able) if x["capture"]]
    monkeypatch.setattr(clones.Path, "home", classmethod(lambda cls: home))
    archive, manifest = box.capture(folder, session_log=log)
    h = SessionHandoff.objects.get(pk=item["id"])
    handoff.receive_part(h, part=0, parts=1, data=archive)
    h = handoff.record_capture(h, ok=True, manifest=manifest, error="")
    handoff.record_close(h, ok=True, error="")
    assert _report(able)["done"]
    subprocess.run(["rm", "-rf", str(home)], check=True)
    Runner.objects.filter(pk=able.old.pk).update(status=Runner.RETIRED)

    # Its person sees it, answers in it, and the next machine puts the work back.
    child.refresh_from_db()
    assert child.status == (Session.ARCHIVED if closed_by == "a person" else Session.ACTIVE)
    if closed_by == "a person":
        assert "held item" in _saved_for(able.user)[0].body
    else:
        Turn.objects.filter(chat_session=child).update(created_at=timezone.now() - dt.timedelta(days=3))
        Session.objects.filter(pk=child.pk).update(blocked_at=timezone.now() - dt.timedelta(days=2))
        assert attention_blocked.items(SimpleNamespace(user=able.user), slugs={"w1"})
    send.send_message(session=Session.objects.get(pk=child.pk), text="Ship it.", user=able.user,
                      client_id=uuid.uuid4().hex)
    bring = Turn.objects.get(idempotency_key__startswith=f"transfer:{child.pk.hex}")
    assert bring.pinned_runner == able.new and bring.origin_ref["handoff"]["id"] == str(h.pk)
    got = able.c.get(f"/api/harness/runners/{able.new.id}/handoffs/{h.pk}/archive")
    data = got.content if got.headers["Content-Type"] != "application/json" else base64.b64decode(got.json()["data"])
    new_home, new_folder = _machine(tmp_path, "new", origin)
    report = box.restore(new_folder, io.BytesIO(data).getvalue(), clone_url=lambda repo: str(origin))
    assert report["ok"], report
    back = new_folder / box.CLONES_DIR / "repo"
    assert _git(back, "rev-parse", "HEAD") == tip and (back / "mail2.py").read_text() == "part 2\n"
    bundle = new_folder / box.SCRATCH_DIR / "held" / "hal" / "ACME-1" / "mail.bundle"
    assert tip in _git(back, "bundle", "list-heads", str(bundle))


def test_what_was_found_is_kept_by_session_for_the_record_that_outlives_the_machine(able):
    clean, work, private = _closed(able, "clean"), _closed(able, "work"), _closed(able, "none")
    _leave(able)
    _answer(able, clean, work=False)
    _answer(able, work, work=True)
    leave = RunnerLeave.objects.get(runner=able.old)
    assert closed_work.outcomes(leave) == {str(clean.pk): "nothing", str(work.pk): "only_there"}
    _packed(work)
    closed_work._keep(leave, private, "it could not be moved")
    assert closed_work.outcomes(leave) == {
        str(clean.pk): "nothing", str(work.pk): "saved", str(private.pk): "only_there"}
