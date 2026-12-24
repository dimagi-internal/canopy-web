"""The turn status actually reaching a chat client.

`test_turn_status.py` pins the state machine and `test_slack.py` pins Slack's
words for it; this pins the chain in between — enqueue fires, the session group
gets a frame, and the connect snapshot carries the same answer for a client
that was not watching when it changed.

The case driven throughout is a turn queued behind an OFFLINE runner, because
it is the one a client cannot derive for itself and the one that would render
as an empty panel indistinguishable from a reply being written.
"""
from __future__ import annotations

import datetime as _dt

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import status_feed
from apps.canopy_sessions.models import Session
from apps.harness import claim, ledger, routing
from apps.harness import initiator as _initiator
from apps.harness import services as harness
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership

# Queued by canopy itself: these tests are about the queue, not about who asked.
_BY_CANOPY = _initiator.system(via="test")

pytestmark = pytest.mark.django_db(transaction=True)


def _ctx():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws)
    session = Session.objects.create(workspace=ws, created_by=user, agent=agent, title="t")
    return user, ws, agent, session


def _runner(name, *, runner_owner, ws, agent=None, online=True):
    beat = timezone.now() - (_dt.timedelta(0) if online else _dt.timedelta(hours=2))
    r = Runner.objects.create(name=name, kind=Runner.EMDASH, host=name, owner=runner_owner,
                              workspace_id=ws.pk, status=Runner.ONLINE,
                              last_heartbeat_at=beat, capabilities={"sessions": True})
    if agent is not None:
        RunnerAssignment.objects.create(agent=agent, runner=r, rank=0)
    return r


def _capture(monkeypatch):
    """`status_feed` binds `publish` at import, so patch it where it is USED.

    Patching `apps.realtime.groups.publish` would silently capture nothing here
    and leave the test passing while asserting on an empty list.
    """
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr("apps.canopy_sessions.status_feed.publish",
                        lambda g, m: sent.append((g, m)))
    return sent


def _statuses(sent, session):
    return [m["status"] for g, m in sent
            if g.endswith(session.id.hex) and m.get("type") == "session.turn_status"]


# -- the send moment -----------------------------------------------------------

def test_enqueueing_behind_an_offline_runner_says_so_immediately(monkeypatch):
    """The whole point. Nothing has touched the turn and nothing will, so no
    later event would ever report it — the status has to ride the enqueue."""
    user, ws, agent, session = _ctx()
    _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=False)
    sent = _capture(monkeypatch)

    harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                         idempotency_key="k1", prompt="hi")

    [status] = _statuses(sent, session)
    assert status["state"] == "waiting_runner"
    assert status["runners"] == ["jj-mbp"]
    # The one question a client actually asks of this.
    assert status["stuck"] is True
    assert status["settled"] is False


def test_enqueueing_with_a_live_runner_says_it_is_being_picked_up(monkeypatch):
    user, ws, agent, session = _ctx()
    _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    sent = _capture(monkeypatch)

    harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                         idempotency_key="k1", prompt="hi")

    [status] = _statuses(sent, session)
    assert status["state"] == "picking_up"
    # Nothing for a person to do — this resolves itself.
    assert status["stuck"] is False


def test_an_agent_with_no_runner_at_all_is_reported_as_unrouted(monkeypatch):
    """Distinct from 'offline' on purpose: waiting helps in one case and never
    helps in the other, and only the words can tell you which you are in."""
    user, ws, agent, session = _ctx()
    sent = _capture(monkeypatch)

    harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                         idempotency_key="k1", prompt="hi")

    [status] = _statuses(sent, session)
    assert status["state"] == "unrouted"
    assert status["stuck"] is True


def test_a_turn_with_no_session_publishes_nothing(monkeypatch):
    """An agent or project turn has no chat socket to push to."""
    user, ws, agent, session = _ctx()
    sent = _capture(monkeypatch)

    harness.enqueue_turn(initiator=_BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                         idempotency_key="k1", prompt="hi")

    assert _statuses(sent, session) == []


# -- the transitions after it -------------------------------------------------

def test_the_status_is_republished_as_the_turn_moves(monkeypatch):
    user, ws, agent, session = _ctx()
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    turn, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                                   idempotency_key="k1", prompt="hi")
    turn.status, turn.claimed_by = Turn.RUNNING, runner
    turn.save(update_fields=["status", "claimed_by"])

    sent = _capture(monkeypatch)
    ledger.append_events(turn, [{"kind": "status", "payload": {"state": "running"}}])

    assert _statuses(sent, session)[-1]["state"] == "working"


def test_a_turn_stopped_while_its_queued_status_is_worked_out_ends_on_cancelled(monkeypatch):
    """Stop right after a send: "cancelled" goes out first, then the send's older "queued".
    The page must not be left on "queued"."""
    from apps.harness import turn_status as ts

    user, ws, agent, session = _ctx()
    _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    turn, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                                   idempotency_key="k1", prompt="hi")
    sent = _capture(monkeypatch)
    resolve, stopped = ts.resolve, []

    def stop_meanwhile(t):
        status = resolve(t)
        if not stopped:
            stopped.append(True)
            harness.cancel_turn(Turn.objects.get(pk=t.pk))
        return status

    monkeypatch.setattr(ts, "resolve", stop_meanwhile)
    status_feed.publish_for_turn(turn)

    states = [s["state"] for s in _statuses(sent, session)]
    assert "picking_up" in states
    assert states[-1] == "cancelled"


def test_a_non_status_row_does_not_republish(monkeypatch):
    """Every assistant token would otherwise re-derive the status, which means
    a fleet query per token."""
    user, ws, agent, session = _ctx()
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    turn, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                                   idempotency_key="k1", prompt="hi")
    turn.status, turn.claimed_by = Turn.RUNNING, runner
    turn.save(update_fields=["status", "claimed_by"])

    sent = _capture(monkeypatch)
    ledger.append_events(turn, [{"kind": "assistant", "payload": {"text": "hi"}}])

    assert _statuses(sent, session) == []


# -- the client that was not watching -----------------------------------------

def test_the_connect_snapshot_carries_the_same_answer():
    """A live-only frame reaches nobody who opened the page after it went quiet,
    which is the case that matters: you look BECAUSE it stopped."""
    from apps.canopy_sessions import serializers

    user, ws, agent, session = _ctx()
    _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=False)
    harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                         idempotency_key="k1", prompt="hi")

    state = serializers.session_state_dto(
        session=session, current_user_id=user.pk, participants=[],
        present_ids=[], draft=None, messages=[])

    assert state["turn_status"]["state"] == "waiting_runner"


def test_a_session_nobody_has_asked_anything_has_no_status():
    from apps.canopy_sessions import serializers

    user, ws, agent, session = _ctx()
    state = serializers.session_state_dto(
        session=session, current_user_id=user.pk, participants=[],
        present_ids=[], draft=None, messages=[])
    # Null rather than a synthetic "idle", so a client needs no second code path
    # and cannot mistake "never asked" for "finished".
    assert state["turn_status"] is None


# -- the frame survives the AG-UI projection ----------------------------------

def test_the_frame_reaches_an_ag_ui_client():
    """Both canopy's chat page and the embedded widget run `protocol: 'ag-ui'`,
    where an unmapped frame is silently DROPPED. Without this the status would
    be published correctly and seen by nobody."""
    from apps.canopy_sessions import agui

    events = agui.project(
        {"event": "session.turn_status", "data": {"status": {"state": "waiting_runner"}}},
        thread_id="t1", run_id="r1")

    assert events, "session.turn_status is dropped by the AG-UI projection"
    [event] = events
    assert event.name == "canopy.session.turn_status"
    assert event.value["status"]["state"] == "waiting_runner"


# -- the sweep, and what it must not cost -------------------------------------

def test_the_sweep_is_throttled_across_the_fleet(monkeypatch):
    """It runs on every web process's clock (`ticks`), and each run costs a
    `turn_reach` fleet query per unfinished session. Without a shared lock that is
    one scan per process per interval for a signal — a laptop closing — that nobody
    needs answered faster than this."""
    from django.core.cache import cache

    from apps.canopy_sessions import status_feed

    cache.delete(status_feed.SWEEP_LOCK)
    user, ws, agent, session = _ctx()
    _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=False)
    harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                         idempotency_key="k1", prompt="hi")

    sent = _capture(monkeypatch)
    assert status_feed.sweep() == 1          # takes the lock
    assert status_feed.sweep() == 0          # second caller inside the window
    assert status_feed.sweep() == 0
    # Exactly one session's worth of frames, not three.
    assert len(_statuses(sent, session)) == 1


def test_force_bypasses_the_throttle_so_a_test_does_not_depend_on_lock_state():
    from django.core.cache import cache

    from apps.canopy_sessions import status_feed

    user, ws, agent, session = _ctx()
    _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=False)
    harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                         idempotency_key="k1", prompt="hi")
    cache.add(status_feed.SWEEP_LOCK, 1, timeout=60)   # somebody else holds it
    assert status_feed.sweep(force=True) == 1


def test_a_settled_turn_is_not_swept(monkeypatch):
    """A finished status cannot go stale, so sweeping it is pure cost."""
    from django.core.cache import cache

    from apps.canopy_sessions import status_feed

    cache.delete(status_feed.SWEEP_LOCK)
    user, ws, agent, session = _ctx()
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    turn, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                                   idempotency_key="k1", prompt="hi")
    turn.status, turn.claimed_by = Turn.DONE, runner
    turn.save(update_fields=["status", "claimed_by"])

    sent = _capture(monkeypatch)
    assert status_feed.sweep(force=True) == 0
    assert _statuses(sent, session) == []


def _idles(sent, session):
    return [m for g, m in sent
            if g.endswith(session.id.hex) and m.get("type") == "chat.turn_event"
            and m["event"]["kind"] == "activity:idle"]


def _ended(session, runner, *, minutes_ago):
    turn, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                                   idempotency_key=f"k{minutes_ago}", prompt="hi")
    turn.status, turn.claimed_by = Turn.DONE, runner
    turn.finished_at = timezone.now() - _dt.timedelta(minutes=minutes_ago)
    turn.save(update_fields=["status", "claimed_by", "finished_at"])
    return turn


def test_the_sweep_says_idle_again_for_a_session_whose_turn_ended_recently(monkeypatch):
    """The live frame that ends a run is never stored and its backstops fire once,
    so a page that missed them drew "Thinking…" over a finished reply until it
    reconnected. The sweep says it again while the turn is recent."""
    from django.core.cache import cache

    cache.delete(status_feed.SWEEP_LOCK)
    user, ws, agent, session = _ctx()
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    _ended(session, runner, minutes_ago=6)

    sent = _capture(monkeypatch)
    status_feed.sweep(force=True)
    assert len(_idles(sent, session)) == 1


@pytest.mark.parametrize("minutes_ago", [0, 45])
def test_not_while_the_turn_has_only_just_ended_nor_long_after(monkeypatch, minutes_ago):
    from django.core.cache import cache

    cache.delete(status_feed.SWEEP_LOCK)
    user, ws, agent, session = _ctx()
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    _ended(session, runner, minutes_ago=minutes_ago)

    sent = _capture(monkeypatch)
    status_feed.sweep(force=True)
    assert _idles(sent, session) == []


def test_not_for_a_session_just_typed_into_on_its_laptop(monkeypatch):
    """A prompt typed straight into emdash makes no Turn, and the engine flag that
    would say "working" arrives a report late: re-saying idle there would put the
    page wrong the other way."""
    from django.core.cache import cache

    from apps.canopy_sessions.models import RunnerBinding

    cache.delete(status_feed.SWEEP_LOCK)
    user, ws, agent, session = _ctx()
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    _ended(session, runner, minutes_ago=6)
    RunnerBinding.objects.update_or_create(session=session, defaults={
        "runner": runner, "last_interacted_at": timezone.now()})

    sent = _capture(monkeypatch)
    status_feed.sweep(force=True)
    assert _idles(sent, session) == []


# -- queued behind the turn ahead ---------------------------
#
# The status and the claim must give the same answer, so these drive the real
# claim beside the real status: "queued behind" exactly when `claim_next_turn`
# will not take it, "picking up" again the moment it will.

def test_a_follow_up_behind_a_running_message_is_queued_behind_until_it_ends(monkeypatch):
    from apps.harness import turn_status as ts

    user, ws, agent, session = _ctx()
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    first, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                                    idempotency_key="k1", prompt="first")
    assert claim.claim_next_turn(runner) == first

    sent = _capture(monkeypatch)
    follow_up, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=session,
                                        origin=Turn.ORIGIN_API, idempotency_key="k2",
                                        prompt="and a follow-up")
    [status] = _statuses(sent, session)
    assert status["state"] == "queued_behind"
    assert status["behind"] == "session"
    assert status["runners"] == ["jj-mbp"]
    assert status["stuck"] is False
    assert routing.blocking_turn(follow_up) == first
    assert claim.claim_next_turn(runner) is None          # the claim agrees

    # The turn ahead ends: the page hears about the FOLLOW-UP, not the finished
    # turn's "done", and it can now be claimed.
    sent.clear()
    harness.finish_turn(first, status=Turn.DONE)
    assert _statuses(sent, session)[-1]["state"] == "picking_up"
    assert routing.blocking_turn(follow_up) is None
    assert ts.resolve(follow_up).state == ts.PICKING_UP
    assert claim.claim_next_turn(runner) == follow_up


def test_an_agent_turn_is_not_queued_behind_the_agents_running_turn():
    """An agent is not a lane: the next turn is picked up at once, beside the running one."""
    from apps.harness import turn_status as ts

    user, ws, agent, _session = _ctx()
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    first, _ = harness.enqueue_turn(initiator=_BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                                    idempotency_key="a1", prompt="one")
    assert claim.claim_next_turn(runner) == first
    second, _ = harness.enqueue_turn(initiator=_BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                                     idempotency_key="a2", prompt="two")

    st = ts.resolve(second)
    assert st.state == ts.PICKING_UP and st.behind is None
    assert claim.claim_next_turn(runner) == second


def test_a_busy_session_does_not_hold_another_sessions_turn():
    """The rule is per conversation: one busy thread must not make every other
    thread on the same agent read as queued behind it."""
    from apps.harness import turn_status as ts

    user, ws, agent, session = _ctx()
    other = Session.objects.create(workspace=ws, created_by=user, agent=agent, title="t2")
    runner = _runner("jj-mbp", runner_owner=user, ws=ws, agent=agent, online=True)
    first, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                                    idempotency_key="k1", prompt="first")
    assert claim.claim_next_turn(runner) == first
    elsewhere, _ = harness.enqueue_turn(initiator=_BY_CANOPY, session=other,
                                        origin=Turn.ORIGIN_API, idempotency_key="k2",
                                        prompt="unrelated")
    assert routing.blocking_turn(elsewhere) is None
    assert ts.resolve(elsewhere).state == ts.PICKING_UP
    assert claim.claim_next_turn(runner) == elsewhere


# -- a turn an agent's session merely ran (`Turn.canopy_session`, not `chat_session`) ------------

def _driven_turn(session, ws, agent, *, status, note="", key="d1"):
    turn, _ = harness.enqueue_turn(initiator=_BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                                   idempotency_key=key, prompt="hi", workspace=ws)
    Turn.objects.filter(pk=turn.pk).update(canopy_session=session, status=status, result_note=note,
                                           finished_at=timezone.now())
    return Turn.objects.get(pk=turn.pk)


def test_a_failed_turn_says_why_on_the_session_it_ran_in():
    """An aborted turn's session page must say why, not stay silent: the note was on the turn, which only `canopy_session` links to that session."""
    _, ws, agent, session = _ctx()
    _driven_turn(session, ws, agent, status=Turn.FAILED, note="Aborted by canopy: because.")

    status = status_feed.status_for_session(session)
    assert status["state"] == "failed"
    assert status["detail"] == "Aborted by canopy: because."


def test_a_finished_turn_says_nothing_on_the_session_it_ran_in():
    """A laptop turn is `done` seconds in while its session carries on working, so only a failure
    is news here."""
    _, ws, agent, session = _ctx()
    _driven_turn(session, ws, agent, status=Turn.DONE)
    assert status_feed.status_for_session(session) is None


def test_a_newer_turn_replaces_an_old_failure_on_the_session_it_ran_in():
    _, ws, agent, session = _ctx()
    _driven_turn(session, ws, agent, status=Turn.FAILED, note="old", key="d1")
    _driven_turn(session, ws, agent, status=Turn.DONE, key="d2")
    assert status_feed.status_for_session(session) is None


def test_a_failure_reaches_someone_already_watching_the_session_it_ran_in(monkeypatch):
    _, ws, agent, session = _ctx()
    turn = _driven_turn(session, ws, agent, status=Turn.FAILED, note="Aborted by canopy: because.")
    sent = _capture(monkeypatch)

    status_feed.publish_for_turn(turn)

    [status] = _statuses(sent, session)
    assert status["detail"] == "Aborted by canopy: because."


def test_the_sweep_is_off_the_runners_report():
    """A runner's ~10s session report must not pay for the whole fleet's status
    re-derivation: both sweeps are clock jobs, and the report signal runs neither."""
    from apps.common import ticks
    from apps.harness.signals import sessions_reported

    assert {"canopy_sessions.turn_status_sweep", "slack.status_sweep"} <= set(ticks._JOBS)
    names = {getattr(r[1](), "__module__", "") + "." + getattr(r[1](), "__name__", "")
             for r in sessions_reported.receivers}
    assert not any(n.endswith("._status_sweep") for n in names), names
