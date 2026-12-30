"""A turn the Claude usage limit answered goes back in the queue, once.

The runner reports `capped_attempt` when the limit was the turn's only output
(runner/canopy_runner/tests/test_capped_turn.py). These hold the server's half: the same
message runs again exactly once, never twice, and its sender can see when or where.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions.models import RunnerBinding
from apps.harness import claim, routing, services
from apps.harness import turn_status as ts
from apps.harness.models import Runner, RunnerAssignment, RunnerDrill, Turn
from tests.fixtures.midturn import midturn_ctx as _ctx
from tests.fixtures.midturn import running_turn as _running
from tests.fixtures.midturn import send_message as _send

pytestmark = pytest.mark.django_db(transaction=True)

NOTE = ("This runner's Claude credential reached its usage limit, so nothing was done for this "
        "message: You've hit your weekly limit · resets 9pm (UTC)")


def _pause(runner, hours=3):
    until = timezone.now() + dt.timedelta(hours=hours)
    services.pause(runner, note="Claude usage cap", until=until)
    return until


def _report(user, turn, attempt="a1", session_key="ace-1", **extra):
    c = Client()
    c.force_login(user)
    return c.post(f"/api/harness/turns/{turn.pk}/finish", content_type="application/json", data={
        "status": "failed", "result_note": NOTE, "session_key": session_key,
        "capped_attempt": attempt, **extra})


def _capped(paused=True):
    user, _ws, _agent, session, runner = _ctx()
    turn = _running(session, runner)
    if paused:
        _pause(runner)
    return user, session, runner, turn


def _resume(runner):
    runner.refresh_from_db()
    services.unpause(runner)


def test_the_same_message_is_queued_again_and_says_when_it_runs():
    user, _ws, _agent, session, runner = _ctx()
    turn = _running(session, runner)
    until = _pause(runner)
    resp = _report(user, turn)
    assert resp.status_code == 200 and resp.json()["status"] == "queued"
    turn.refresh_from_db()
    assert (turn.status, turn.claimed_by, turn.session_key, turn.attempts) == (Turn.QUEUED, None, "", 0)
    assert turn.prompt == "make the slide" and Turn.objects.count() == 1
    line = turn.events.filter(kind="status").order_by("seq").last().payload
    assert (line["requeued_after"], line["runner"]) == ("usage_limit", runner.name)

    waiting = ts.resolve(turn)
    assert waiting.state == ts.WAITING_RUNNER and waiting.parked
    assert waiting.held_until == until and waiting.runners == (runner.name,)
    assert claim.claim_next_turn(runner) is None, "not before the reset"

    _resume(runner)
    assert claim.claim_next_turn(runner) == turn


def test_another_runner_that_can_take_it_does():
    user, _session, runner, turn = _capped()
    other = Runner.objects.create(
        name="other-box", kind=Runner.EMDASH, host="h2", owner=user, workspace_id=runner.workspace_id,
        status=Runner.ONLINE, last_heartbeat_at=timezone.now(), capabilities={"sessions": True})
    RunnerAssignment.objects.create(agent=turn.chat_session.agent, runner=other, rank=1)
    _report(user, turn)
    turn.refresh_from_db()
    assert other.name in ts.resolve(turn).runners
    assert claim.claim_next_turn(other) == turn


def test_a_second_limit_ends_it():
    user, _session, runner, turn = _capped()
    _report(user, turn, "a1")
    _resume(runner)
    assert claim.claim_next_turn(runner) == turn
    _pause(runner)
    _report(user, turn, "a2")
    turn.refresh_from_db()
    assert turn.status == Turn.FAILED
    assert "send it again" in ts.resolve(turn).detail and "weekly limit" in turn.result_note


def test_the_same_report_sent_twice_is_one_report():
    """The answer to the first was lost, so the runner sends it again: while the turn
    waits, and after another claim has started it."""
    user, _session, runner, turn = _capped()
    _report(user, turn, "a1")
    assert _report(user, turn, "a1").status_code == 200
    turn.refresh_from_db()
    assert turn.status == Turn.QUEUED and turn.session_key == ""
    assert turn.events.filter(payload__requeued_after="usage_limit").count() == 1

    _resume(runner)
    claim.claim_next_turn(runner)
    assert _report(user, turn, "a1").status_code == 200
    turn.refresh_from_db()
    assert turn.status == Turn.CLAIMED and turn.session_key == "", "the new run is not its to end"


def test_never_back_to_a_runner_that_is_still_claiming():
    """Its pause did not land: queued again, the message would go straight back to the
    capped login."""
    user, _session, _runner, turn = _capped(paused=False)
    _report(user, turn)
    turn.refresh_from_db()
    assert turn.status == Turn.FAILED and "send it again" in turn.result_note


def test_a_stopped_turn_is_cancelled_not_queued_again():
    user, _session, _runner, turn = _capped()
    services.cancel_turn(turn, by="someone")
    _report(user, turn)
    turn.refresh_from_db()
    assert turn.status == Turn.CANCELLED


def test_a_drill_is_not_queued_again():
    user, _session, runner, turn = _capped()
    RunnerDrill.objects.create(runner=runner, agent=turn.chat_session.agent, turn=turn)
    _report(user, turn)
    turn.refresh_from_db()
    assert turn.status == Turn.FAILED


def test_a_turn_that_already_ended_stays_ended():
    user, _session, _runner, turn = _capped()
    services.finish_turn(turn, status=Turn.DONE)
    _report(user, turn)
    turn.refresh_from_db()
    assert turn.status == Turn.DONE


def test_a_plain_failure_with_a_session_is_untouched():
    """Without `capped_attempt` nothing vouches that the agent did nothing."""
    user, _session, _runner, turn = _capped()
    _report(user, turn, attempt="")
    turn.refresh_from_db()
    assert turn.status == Turn.FAILED and turn.session_key == "ace-1" and turn.result_note == NOTE


def test_follow_ups_typed_into_it_go_back_too_and_in_order():
    user, _ws, _agent, session, runner = _ctx()
    turn = _running(session, runner)
    _send(session, "k2", "skip the PR checks")
    rider = claim.claim_next_turn(runner)
    assert rider.rides_turn_id == turn.pk
    _pause(runner)
    _report(user, turn)
    rider.refresh_from_db()
    assert rider.status == Turn.QUEUED and rider.rides_turn_id is None
    assert rider.origin_ref[routing.MIDTURN_FAILED] is True

    _resume(runner)
    assert claim.claim_next_turn(runner) == turn
    assert claim.claim_next_turn(runner) is None, "it waits its own turn"
    services.finish_turn(turn, status=Turn.DONE)
    assert claim.claim_next_turn(runner) == rider


def test_a_follow_up_already_queued_again_once_ends_with_the_turn():
    user, _ws, _agent, session, runner = _ctx()
    turn = _running(session, runner)
    _send(session, "k2", "skip the PR checks")
    rider = claim.claim_next_turn(runner)
    Turn.objects.filter(pk=rider.pk).update(
        status=Turn.RUNNING, origin_ref={services.CAPPED_ATTEMPT: "earlier"})   # its runner typed it in
    _pause(runner)
    _report(user, turn)
    turn.refresh_from_db()
    rider.refresh_from_db()
    assert (turn.status, rider.status) == (Turn.QUEUED, Turn.FAILED)


def test_a_bound_chat_waits_for_its_own_runner():
    user, session, runner, turn = _capped()
    RunnerBinding.objects.update_or_create(session=session, defaults={"runner": runner})
    _report(user, turn)
    turn.refresh_from_db()
    st = ts.resolve(turn)
    assert st.state == ts.WAITING_RUNNER and st.held_until is not None
