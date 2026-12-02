"""A runner leaving (`apps/canopy_sessions/runner_leave.py`): emptying a box without
interrupting anyone, so machines can be rotated routinely.

The box claims nothing new and finishes what it holds; idle sessions move at once and a
busy one the moment its turn ends, carrying its work; a message sent meanwhile runs on the
target; a session the housekeeping would close is closed by it; one that cannot move is
refused once, with the reason, and the box keeps serving it; `done` is the signal the box
can be terminated.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.utils import timezone

from apps.canopy_sessions import handoff, housekeeping, ownership, placement, runner_leave
from apps.canopy_sessions.models import RunnerBinding, Session, SessionHandoff
from apps.harness import claim, claim_reach, turn_status
from apps.harness import runner_requirements as rr
from apps.harness.models import Runner, RunnerFlag, RunnerLeave, Turn
from apps.harness.testing import enrolled
from apps.harness.turn_close import close_turn
from apps.workspaces.models import Workspace, WorkspaceMembership

from .fixtures.session_ownership import _orphan, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w  # the shared fixture (tests/fixtures/session_ownership.py)

CAPS = {"sessions": True}


def _runner(name, owner, ws, **kw):
    return enrolled(Runner.objects.create(
        name=name, workspace=ws, kind=Runner.CLOUD, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), owner=owner, host=name, capabilities=dict(CAPS), **kw))


@pytest.fixture
def ctx():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    old = _runner("cloud-old", user, ws)
    new = _runner("cloud-new", user, ws)
    c = Client()
    c.force_login(user)
    return SimpleNamespace(user=user, ws=ws, old=old, new=new, c=c)


def _session(ctx, key="task-1", runner=None, **kw):
    s = Session.objects.create(workspace=ctx.ws, title=key, created_by=ctx.user, **kw)
    RunnerBinding.objects.create(session=s, runner=runner or ctx.old, session_key=key,
                                 host="cloud-old", transcript_id="t-" + key, thread_key=str(s.id))
    return s


def _turn(session, status=Turn.QUEUED, **kw):
    kw.setdefault("enqueued_by", session.created_by)
    return Turn.objects.create(chat_session=session, workspace=session.workspace,
                               origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                               idempotency_key=uuid.uuid4().hex, status=status, **kw)


def _leave(ctx, to=None):
    to = ctx.new if to is None else to
    body = {"to_runner": to.name if to else ""}
    r = ctx.c.post(f"/api/harness/runners/{ctx.old.id}/leave", data=body,
                   content_type="application/json")
    assert r.status_code == 200, r.content
    return r.json()


def _bound_to(s):
    return RunnerBinding.objects.get(session=s).runner_id


# --- idle sessions move at once, carrying their work --------------------------------

def test_an_idle_session_moves_at_once_and_the_box_is_done_once_its_handoff_is(ctx):
    s = _session(ctx)
    out = _leave(ctx)
    assert out["leaving"] and out["to_runner"] == "cloud-new"
    assert (out["moved"], out["remaining"], out["refused"]) == (1, 0, 0)
    assert _bound_to(s) == ctx.new.id
    h = SessionHandoff.objects.get(session=s)
    assert (h.source_runner_id, h.target_runner_id) == (ctx.old.id, ctx.new.id)
    # The source still owes its pack: the box is not done until it has handed over.
    assert out["handoffs_owed"] == 1 and not out["done"]

    SessionHandoff.objects.filter(pk=h.pk).update(settled_at=timezone.now(),
                                                  close_status=SessionHandoff.CLOSED)
    state = ctx.c.get(f"/api/harness/runners/{ctx.old.id}/leave").json()
    assert state["done"] and "can be terminated" in state["summary"]
    assert [x["state"] for x in state["sessions"]] == ["moved"]


# --- the box claims nothing new -------------------------------------------------------

def test_a_leaving_box_claims_no_new_session_and_nothing_is_placed_on_it(ctx):
    RunnerLeave.objects.create(runner=ctx.old, to_runner=ctx.new, started_by=ctx.user)
    fresh = Session.objects.create(workspace=ctx.ws, created_by=ctx.user)
    _turn(fresh)
    assert claim.claim_next_turn(ctx.old) is None
    assert claim.claim_next_turn(ctx.new) is not None  # the work goes elsewhere

    other = _session(ctx, "elsewhere", runner=ctx.new)
    with pytest.raises(ValueError, match="cloud-old is leaving"):
        placement.transfer_session(session=other, placement=str(ctx.old.id), user=ctx.user)


# --- a busy session moves when its turn ends, and a message sent meanwhile follows --------

def test_a_busy_session_moves_when_its_turn_ends_and_a_queued_message_runs_on_the_target(
        ctx, django_capture_on_commit_callbacks):
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old)
    out = _leave(ctx)
    assert (out["moved"], out["remaining"]) == (0, 1)
    assert "executing" in out["sessions"][0]["why"]
    assert _bound_to(s) == ctx.old.id

    # A message sent now, pinned to the box ("wait"): the leaving box does not take it.
    msg = _turn(s, pinned_runner=ctx.old)
    reach = claim_reach.turn_reach(msg)
    # Waiting behind the turn still running on the old box, not "moving now".
    assert reach.kind == claim_reach.LIVE and reach.runners == [ctx.new]
    assert reach.behind is not None and reach.behind.pk == running.pk and not reach.transfer
    status = turn_status.derive(msg, reach=reach)
    assert status.state == turn_status.QUEUED_BEHIND and status.behind == "session"
    assert status.runners == ("cloud-old",)  # where the turn it waits for runs

    with django_capture_on_commit_callbacks(execute=True):
        close_turn(running, Turn.DONE, from_states=[Turn.RUNNING])
    assert _bound_to(s) == ctx.new.id, "the turn's end moved it"
    msg.refresh_from_db()
    assert msg.status == Turn.QUEUED and msg.pinned_runner_id == ctx.new.id
    assert claim.claim_next_turn(ctx.old) is None

    # Once the transfer turn exists it runs first on the target, then the message.
    h = SessionHandoff.objects.get(session=s)
    handoff.settle(h)
    first = claim.claim_next_turn(ctx.new)
    assert first is not None and first.pk == SessionHandoff.objects.get(pk=h.pk).turn_id
    close_turn(first, Turn.DONE, from_states=[Turn.CLAIMED])
    second = claim.claim_next_turn(ctx.new)
    assert second is not None and second.pk == msg.pk


def test_the_clock_moves_a_session_whose_turn_ended_without_the_hook(ctx):
    s = _session(ctx)
    running = _turn(s, status=Turn.RUNNING, claimed_by=ctx.old)
    _leave(ctx)
    Turn.objects.filter(pk=running.pk).update(status=Turn.DONE)  # no close_turn hook
    assert runner_leave.tick() == 1
    assert _bound_to(s) == ctx.new.id
    # Idempotent: a second drain finds nothing left to do.
    runner_leave.tick()
    assert SessionHandoff.objects.filter(session=s).count() == 1


# --- one that cannot move is refused, reported, kept and served ---------------------------

def test_a_session_the_target_cannot_run_is_refused_once_and_kept(ctx):
    # The leaving box holds sensitive data; the target does not.
    RunnerFlag.objects.create(runner=ctx.old, flag=rr.SENSITIVE_DATA, declared_by=ctx.user)
    Runner.objects.filter(pk=ctx.old.pk).update(
        capabilities={**CAPS, rr.DATA_MODE_KEY: rr.SENSITIVE_DATA})
    ctx.old.refresh_from_db()
    s = _session(ctx, metadata={rr.METADATA_KEY: [rr.SENSITIVE_DATA]})
    out = _leave(ctx)
    assert (out["refused"], out["moved"]) == (1, 0) and not out["done"]
    row = out["sessions"][0]
    assert row["state"] == "refused" and "requires" in row["why"]
    assert _bound_to(s) == ctx.old.id

    # The box keeps serving it: its next message is claimed there, and nothing else.
    msg = _turn(s)
    other = Session.objects.create(workspace=ctx.ws, created_by=ctx.user)
    _turn(other)
    got = claim.claim_next_turn(ctx.old)
    assert got is not None and got.pk == msg.pk
    close_turn(got, Turn.DONE, from_states=[Turn.CLAIMED])
    assert claim.claim_next_turn(ctx.old) is None

    # Not retried on its own…
    runner_leave.tick()
    assert not SessionHandoff.objects.filter(session=s).exists()
    # …only when the leave is started again.
    again = _leave(ctx)
    assert again["refused"] == 1


# --- dead sessions are closed by the housekeeping, not moved ---------------------------------

@override_settings(SESSION_SETTLE_ENABLED=True)
def test_a_session_the_settle_would_close_is_closed_not_moved(ctx, monkeypatch):
    s = _session(ctx)

    def settle(*, dry_run, session_ids=None, **kw):
        assert not dry_run and session_ids == [s.pk]
        Session.objects.filter(pk=s.pk).update(status=Session.ARCHIVED)
        return [ownership.Row(s, ownership.SETTLED, "its last turn is done and asks nothing")]

    monkeypatch.setattr(housekeeping, "settle", settle)
    out = _leave(ctx)
    assert (out["closed"], out["moved"]) == (1, 0)
    assert "turn-end settle" in out["sessions"][0]["why"]
    assert not SessionHandoff.objects.exists()


def test_a_session_with_a_message_waiting_is_moved_not_closed(ctx, monkeypatch):
    s = _session(ctx)
    _turn(s)
    monkeypatch.setattr(housekeeping, "settle", lambda **kw: pytest.fail("must not judge it"))
    assert _leave(ctx)["moved"] == 1
    assert _bound_to(s) == ctx.new.id


def test_an_orphan_the_reaper_would_close_is_closed_by_it(w):
    child = _orphan(w)
    RunnerBinding.objects.create(session=child, runner=w["box"], session_key="child",
                                 thread_key=str(child.id))
    spare = Runner.objects.create(name="spare", kind=Runner.EMDASH, owner=w["jj"], workspace=w["ws"],
                                  status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
                                  capabilities=dict(CAPS))
    runner_leave.start(runner=w["box"], to_runner=spare, user=w["jj"])
    out = runner_leave.drain(w["box"].pk)
    assert out["closed"] == 1 and "orphan reaper" in out["sessions"][0]["why"]
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ARCHIVED, ownership.REAPED)
    assert not SessionHandoff.objects.exists()


# --- what the box still owes keeps it from being done --------------------------------------

def test_work_owed_from_before_the_leave_keeps_the_box_and_a_retry_keeps_started_at(ctx):
    earlier = _session(ctx, "earlier", runner=ctx.new)
    SessionHandoff.objects.create(session=earlier, source_runner=ctx.old, target_runner=ctx.new,
                                  source_session_key="earlier", close_status=SessionHandoff.KEPT,
                                  close_error="left open: sensitive", settled_at=timezone.now())
    other = _session(ctx, "other", runner=ctx.new)
    SessionHandoff.objects.create(session=other, source_runner=ctx.old, target_runner=ctx.new,
                                  source_session_key="other", close_status=SessionHandoff.PENDING,
                                  settled_at=timezone.now())
    first = _leave(ctx)
    assert not first["done"] and first["handoffs_owed"] == 1 and len(first["work_left"]) == 1
    started = RunnerLeave.objects.get(runner=ctx.old).started_at
    again = _leave(ctx)  # the documented retry
    assert RunnerLeave.objects.get(runner=ctx.old).started_at == started
    assert not again["done"] and again["handoffs_owed"] == 1 and len(again["work_left"]) == 1


# --- pins to a leaving box ------------------------------------------------------------------

def test_a_pin_to_a_leaving_box_is_refused_at_dispatch(ctx):
    from apps.agents.models import Agent

    Agent.objects.create(slug="echo", name="Echo", workspace=ctx.ws, owner=ctx.user)
    RunnerLeave.objects.create(runner=ctx.old, to_runner=ctx.new, started_by=ctx.user)
    r = ctx.c.post("/api/harness/turns/", data={"agent_slug": "echo", "prompt": "x", "origin": "api", "idempotency_key": "pin-1",
                                                "runner_id": str(ctx.old.id)},
                   content_type="application/json")
    assert r.status_code == 422 and "leaving" in r.content.decode()


def test_wait_on_a_leaving_box_follows_the_session_and_every_drain_releases_pins(ctx):
    from apps.agents.models import Agent

    on_old = _session(ctx, "on-old")
    _turn(on_old, status=Turn.RUNNING, claimed_by=ctx.old)
    RunnerLeave.objects.create(runner=ctx.old, to_runner=ctx.new, started_by=ctx.user)
    assert placement._resolve_placement(on_old, "wait") is None

    # A send that read the binding before its move committed: pinned to the old box
    # for a session that is already on the new one; and an agent turn pinned there.
    moved = _session(ctx, "moved", runner=ctx.new)
    raced = _turn(moved, pinned_runner=ctx.old)
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=ctx.ws, owner=ctx.user)
    work = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_API, prompt="x",
                               idempotency_key="agent-1", pinned_runner=ctx.old)
    waiting = _turn(on_old, pinned_runner=ctx.old)
    state = runner_leave.report(RunnerLeave.objects.get(runner=ctx.old))
    assert state["pinned_turns"] == 3 and not state["done"]

    out = runner_leave.drain(ctx.old.pk)
    for t in (raced, work, waiting):
        t.refresh_from_db()
    assert raced.pinned_runner_id == ctx.new.id       # follows its session
    assert work.pinned_runner_id is None              # back to its routing
    assert waiting.pinned_runner_id is None           # held by its binding until it moves
    assert out["pinned_turns"] == 0


# --- drills, and a transfer that was on its way here -----------------------------------------

def test_a_leaving_box_is_not_drilled_and_a_waiting_drill_is_cancelled_not_rerouted(ctx):
    from apps.agents.models import Agent
    from apps.harness import drills
    from apps.harness.models import RunnerAssignment, RunnerDrill

    agent = Agent.objects.create(slug="echo", name="Echo", workspace=ctx.ws, owner=ctx.user)
    RunnerAssignment.objects.create(agent=agent, runner=ctx.old, rank=0)
    (drill,) = drills.start_drill(ctx.old, [agent], started_by=ctx.user)  # before the leave
    RunnerLeave.objects.create(runner=ctx.old, to_runner=ctx.new, started_by=ctx.user)

    with pytest.raises(ValueError, match="leaving"):
        drills.start_drill(ctx.old, [agent], started_by=ctx.user)
    r = ctx.c.post(f"/api/harness/runners/{ctx.old.id}/drill", data={},
                   content_type="application/json")
    assert r.status_code == 422 and "leaving" in r.content.decode()

    runner_leave.drain(ctx.old.pk)
    turn = Turn.objects.get(pk=drill.turn_id)
    assert turn.status == Turn.CANCELLED and turn.pinned_runner_id == ctx.old.id
    drill.refresh_from_db()
    assert drill.outcome == RunnerDrill.OUTCOME_FAIL and "leaving" in drill.summary


def test_a_transfer_turn_bound_for_the_leaving_box_is_cancelled_not_carried_on(ctx):
    elsewhere = _runner("cloud-a", ctx.user, ctx.ws)
    s = _session(ctx, "inbound", runner=elsewhere)
    # A→L began just before the leave: the binding is on L, the transfer turn queued for L.
    placement.transfer_session(session=s, placement=str(ctx.old.id), user=ctx.user)
    h = SessionHandoff.objects.get(session=s, target_runner=ctx.old)
    handoff.settle(h)
    stale = SessionHandoff.objects.get(pk=h.pk).turn
    assert stale.pinned_runner_id == ctx.old.id and stale.status == Turn.QUEUED

    out = _leave(ctx)
    assert out["moved"] == 1 and _bound_to(s) == ctx.new.id
    stale.refresh_from_db()
    assert stale.status == Turn.CANCELLED, "it must not follow the session to the next box"
    onward = SessionHandoff.objects.get(session=s, source_runner=ctx.old, target_runner=ctx.new)
    handoff.settle(onward)
    first = claim.claim_next_turn(ctx.new)
    assert first is not None and first.pk == SessionHandoff.objects.get(pk=onward.pk).turn_id


# --- sessions the box no longer reports ------------------------------------------------------

def test_a_session_no_longer_reported_but_with_a_message_waiting_is_moved(ctx):
    from apps.canopy_sessions import staleness

    Runner.objects.filter(pk=ctx.old.pk).update(sessions_reported_at=timezone.now())
    ctx.old.refresh_from_db()
    quiet = _session(ctx, "quiet")
    gone = _session(ctx, "gone")
    RunnerBinding.objects.filter(session__in=[quiet, gone]).update(
        live_seen_at=timezone.now() - staleness.SESSION_LIVE_WINDOW * 10)
    assert not staleness.active(Session.objects.filter(pk__in=[quiet.pk, gone.pk])).exists()
    msg = _turn(quiet)
    out = _leave(ctx)
    assert out["moved"] == 1 and _bound_to(quiet) == ctx.new.id
    assert _bound_to(gone) == ctx.old.id  # not open and nobody waiting: not the leave's
    msg.refresh_from_db()
    assert msg.status == Turn.QUEUED


# --- a leave to any runner ---------------------------------------------------------------

def test_a_leave_to_any_runner_picks_one_its_starter_administers(ctx):
    stranger = User.objects.create_user("x", "x@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=stranger, workspace=ctx.ws, role=WorkspaceMembership.EDITOR)
    _runner("a-strangers-box", stranger, ctx.ws)
    s = _session(ctx)
    r = ctx.c.post(f"/api/harness/runners/{ctx.old.id}/leave", data={"to_runner": ""},
                   content_type="application/json")
    assert r.status_code == 200, r.content
    out = r.json()
    assert out["to_any"] and out["sessions"][0]["to"] == "cloud-new"
    assert _bound_to(s) == ctx.new.id


def test_a_leave_to_any_runner_waits_while_no_runner_is_online(ctx):
    Runner.objects.filter(pk=ctx.new.pk).update(last_heartbeat_at=timezone.now() - timezone.timedelta(hours=1))
    s = _session(ctx)
    r = ctx.c.post(f"/api/harness/runners/{ctx.old.id}/leave", data={"to_runner": ""},
                   content_type="application/json")
    out = r.json()
    assert (out["refused"], out["remaining"]) == (0, 1) and "online" in out["sessions"][0]["why"]
    Runner.objects.filter(pk=ctx.new.pk).update(last_heartbeat_at=timezone.now())
    runner_leave.tick()
    assert _bound_to(s) == ctx.new.id


# --- the routes ----------------------------------------------------------------------------

def test_the_routes_refuse_a_target_you_do_not_administer_and_cancel(ctx):
    stranger = User.objects.create_user("x", "x@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=stranger, workspace=ctx.ws, role=WorkspaceMembership.EDITOR)
    theirs = _runner("theirs", stranger, ctx.ws)
    url = f"/api/harness/runners/{ctx.old.id}/leave"
    r = ctx.c.post(url, data={"to_runner": "theirs"}, content_type="application/json")
    assert r.status_code == 403 and not RunnerLeave.objects.exists()
    r = ctx.c.post(url, data={"to_runner": str(ctx.old.id)}, content_type="application/json")
    assert r.status_code == 422

    sc = Client()
    sc.force_login(stranger)
    assert sc.post(f"/api/harness/runners/{theirs.id}/leave", data={"to_runner": "cloud-new"},
                   content_type="application/json").status_code == 403
    assert sc.post(url, data={}, content_type="application/json").status_code == 404

    _leave(ctx)
    assert ctx.c.get(url).json()["leaving"] is True
    assert ctx.c.post(url + "/cancel").json()["leaving"] is False
    assert not RunnerLeave.objects.exists()
    assert ctx.c.get(url).json()["leaving"] is False
