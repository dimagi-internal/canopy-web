"""A reply sent into the conversation an AGENT turn is still running in.

The agent turn has no `chat_session` (one target only); its conversation is its
`canopy_session`. A second process resuming the Claude session the first still holds
ends the first one, so the reply is never run as a turn of its own while the agent
turn executes. It is delivered INTO that turn (`Turn.rides_turn`) by a cloud box that
can, and otherwise it is "queued behind" it and not claimable until it ends.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions.models import RunnerBinding
from apps.harness import claim, routing
from apps.harness import services as harness
from apps.harness import signals
from apps.harness import turn_status as ts
from apps.harness.models import Runner, RunnerAssignment, Turn
from tests.fixtures.midturn import BY_CANOPY
from tests.fixtures.midturn import midturn_ctx as _ctx
from tests.fixtures.midturn import send_message as _send

pytestmark = pytest.mark.django_db(transaction=True)


def _running_agent_turn(agent, session, runner):
    turn, _ = harness.enqueue_turn(initiator=BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                                   idempotency_key="a1", prompt="improve the targeting")
    assert claim.claim_next_turn(runner) == turn
    Turn.objects.filter(pk=turn.pk).update(canopy_session=session)
    turn.refresh_from_db()
    return turn


def _on_a_cloud_box():
    _user, _ws, agent, session, runner = _ctx(kind=Runner.CLOUD)
    return agent, session, runner, _running_agent_turn(agent, session, runner)


def _started_beside(first, session):
    """Turns that would run a process of their own in the conversation `first` still runs in."""
    return Turn.objects.filter(chat_session=session, status__in=routing.EXECUTING,
                               rides_turn__isnull=True).exclude(pk=first.pk)


def _waits_then_runs(reply, first, runner):
    assert routing.blocking_turn(reply) == first
    assert claim.claim_next_turn(runner) is None
    assert claim.claim_next_turn(runner, riders_only=True) is None

    harness.finish_turn(first, status=Turn.DONE)
    assert routing.blocking_turn(reply) is None
    claimed = claim.claim_next_turn(runner)
    assert claimed == reply and claimed.rides_turn_id is None


def test_a_reply_is_delivered_into_the_agent_turn_a_cloud_box_runs():
    agent, session, runner, first = _on_a_cloud_box()
    reply = _send(session, "k2", "stop: the plan changed")

    assert routing.blocking_turn(reply) is None
    assert ts.resolve(reply).state == ts.PICKING_UP
    claimed = claim.claim_next_turn(runner, riders_only=True)
    assert claimed == reply and claimed.rides_turn_id == first.pk
    assert not _started_beside(first, session).exists()

    harness.mark_running(claimed)
    harness.finish_turn(first, status=Turn.DONE)
    reply.refresh_from_db()
    assert reply.status == Turn.DONE
    assert claim.claim_next_turn(runner) is None, "answered in the turn it rode, never again"


@pytest.mark.parametrize("ended", [Turn.DONE, Turn.FAILED])
def test_a_reply_the_agent_never_got_runs_after_the_turn_that_ended(ended):
    """The turn ends while its box is still putting the message in."""
    agent, session, runner, first = _on_a_cloud_box()
    Turn.objects.filter(pk=first.pk).update(session_key="s1")
    reply = _send(session, "k2", "stop: the plan changed")
    assert claim.claim_next_turn(runner).rides_turn_id == first.pk

    harness.finish_turn(first, status=ended)
    claimed = claim.claim_next_turn(runner)
    assert claimed == reply and claimed.rides_turn_id is None


def test_a_reply_never_joins_a_turn_that_ends_during_the_claim(monkeypatch):
    """Joined to a turn already over, nothing would close it or queue it again."""
    agent, session, runner, first = _on_a_cloud_box()
    reply = _send(session, "k2", "stop: the plan changed")
    real = claim.may_ride

    def ends_after(turn, holder):
        rides = real(turn, holder)
        harness.finish_turn(first, status=Turn.DONE)
        return rides

    monkeypatch.setattr(claim, "may_ride", ends_after)
    assert claim.claim_next_turn(runner) is None
    monkeypatch.setattr(claim, "may_ride", real)
    claimed = claim.claim_next_turn(runner)
    assert claimed == reply and claimed.rides_turn_id is None


def test_a_reply_waits_for_both_when_two_agent_turns_run_in_its_conversation():
    agent, session, runner, first = _on_a_cloud_box()
    second, _ = harness.enqueue_turn(initiator=BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                                     idempotency_key="a2", prompt="carry on")
    assert claim.claim_next_turn(runner) == second
    Turn.objects.filter(pk=second.pk).update(canopy_session=session)
    reply = _send(session, "k2", "stop: the plan changed")
    assert routing.blocking_turn(reply) in (first, second)
    assert claim.claim_next_turn(runner) is None


def test_no_reply_ever_runs_beside_the_agent_turn():
    """However many are sent, and through a delivery that failed: each rides or waits."""
    agent, session, runner, first = _on_a_cloud_box()
    replies = [_send(session, f"k{n}", f"note {n}") for n in range(3)]
    for _ in range(6):
        got = claim.claim_next_turn(runner)
        assert not _started_beside(first, session).exists()
        if got is not None:
            assert got.rides_turn_id == first.pk
            harness.finish_turn(got, status=Turn.FAILED, result_note="the adapter did not take it")
    assert all(routing.blocking_turn(Turn.objects.get(pk=r.pk)) == first for r in replies)

    harness.finish_turn(first, status=Turn.DONE)
    claimed = claim.claim_next_turn(runner)
    assert claimed == replies[0] and claimed.rides_turn_id is None
    assert claim.claim_next_turn(runner) is None, "one at a time once the agent turn is over"


def test_a_reply_that_could_not_be_delivered_waits_for_the_agent_turn():
    agent, session, runner, first = _on_a_cloud_box()
    reply = _send(session, "k2", "stop: the plan changed")
    harness.finish_turn(claim.claim_next_turn(runner), status=Turn.FAILED, result_note="it carries attachments")
    reply.refresh_from_db()
    _waits_then_runs(reply, first, runner)


@pytest.mark.parametrize("ctx", [{"kind": Runner.CLOUD, "midturn": False}, {"kind": Runner.EMDASH}],
                         ids=["a cloud box that cannot steer", "a laptop"])
def test_a_reply_waits_where_it_cannot_be_delivered_into_an_agent_turn(ctx):
    """A laptop holds no live bridge for an agent turn, so a rider there would be an ordinary send."""
    _user, _ws, agent, session, runner = _ctx(**ctx)
    first = _running_agent_turn(agent, session, runner)
    _waits_then_runs(_send(session, "k2", "ship it, don't wait for review"), first, runner)


def test_a_reply_waits_while_the_agent_is_on_a_question():
    agent, session, runner, first = _on_a_cloud_box()
    RunnerBinding.objects.update_or_create(session=session, defaults={
        "runner": runner, "thread_key": "t", "pending_question": {"options": [{"label": "Yes"}]}})
    reply = _send(session, "k2", "yes")
    assert routing.blocking_turn(reply) == first
    assert claim.claim_next_turn(runner) is None


@pytest.mark.parametrize("confined", ["reply", "agent turn"])
def test_a_confined_turn_on_either_side_never_rides(confined):
    agent, session, runner, first = _on_a_cloud_box()
    reply = _send(session, "k2", "what is this?")
    Turn.objects.filter(pk=(reply if confined == "reply" else first).pk).update(capability="ask")
    reply.refresh_from_db()
    assert routing.blocking_turn(reply) == first
    assert claim.claim_next_turn(runner) is None
    assert not _started_beside(first, session).exists()


def test_a_box_that_does_not_hold_the_agent_turn_never_takes_the_reply():
    user, ws, agent, session, runner = _ctx(kind=Runner.CLOUD)
    first = _running_agent_turn(agent, session, runner)
    other = Runner.objects.create(
        name="other", kind=Runner.CLOUD, host="o", owner=user, workspace_id=ws.pk, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), capabilities={"sessions": True, "midturn": 1})
    RunnerAssignment.objects.create(agent=agent, runner=other, rank=1)
    _send(session, "k2", "stop: the plan changed")
    assert claim.claim_next_turn(other) is None
    assert not _started_beside(first, session).exists()


def test_the_sender_is_told_once_when_the_turn_their_reply_rode_into_ends():
    """The agent turn has no chat of its own, so its end tells nobody: the reply's does."""
    agent, session, runner, first = _on_a_cloud_box()
    replies = [_send(session, k, "a note") for k in ("k2", "k3")]
    for _ in replies:
        rider = claim.claim_next_turn(runner)
        assert rider.rides_turn_id == first.pk
        harness.mark_running(rider)
    ended = []

    def heard(sender, turn, **_kw):
        ended.append(turn.pk)

    signals.session_turn_finished.connect(heard)
    try:
        harness.finish_turn(first, status=Turn.DONE)
    finally:
        signals.session_turn_finished.disconnect(heard)
    assert ended == [replies[-1].pk]


def test_who_may_send_there_is_what_it_was():
    """Delivery is decided after the send: a person without the session still cannot write into its turn."""
    agent, session, runner, first = _on_a_cloud_box()
    stranger = User.objects.create_user("sam", "sam@dimagi.com", "pw")
    client = Client()
    client.force_login(stranger)
    r = client.post(f"/api/canopy-sessions/{session.pk}/send", {"text": "do this instead"},
                    content_type="application/json")
    assert r.status_code in (403, 404)
    assert claim.claim_next_turn(runner) is None
    assert not Turn.objects.filter(chat_session=session).exists()


def test_a_finished_agent_turn_does_not_hold_its_conversation():
    _user, _ws, agent, session, runner = _ctx()
    first = _running_agent_turn(agent, session, runner)
    Turn.objects.filter(pk=first.pk).update(status=Turn.FAILED)
    reply = _send(session, "k2", "and the other one")
    assert routing.blocking_turn(reply) is None
    assert claim.claim_next_turn(runner) == reply
