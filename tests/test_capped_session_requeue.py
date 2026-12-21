"""A laptop turn whose session the Claude usage limit answered goes back in the queue.

A laptop finishes an agent turn DONE the moment its emdash session exists, so the cap
that answers that session seconds later used to leave the work undone and the turn
reading "done". The runner pauses itself and then reports the cap
(runner/canopy_runner/tests/test_capped_session_report.py); these hold the server's half.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions.models import Session
from apps.harness import claim, services
from apps.harness.models import Runner, RunnerAssignment, Turn
from tests.fixtures.midturn import BY_CANOPY
from tests.fixtures.midturn import midturn_ctx as _ctx

pytestmark = pytest.mark.django_db(transaction=True)

NOTE = "usage limit before the agent did anything: You've hit your weekly limit · resets 4pm"


def _finished_on_laptop(origin=Turn.ORIGIN_CANOPY_SCHEDULER):
    user, ws, agent, _session, runner = _ctx()
    turn, _ = services.enqueue_turn(initiator=BY_CANOPY, agent=agent, origin=origin,
                                    idempotency_key="sched-1", prompt="/eva:goals")
    assert claim.claim_next_turn(runner) == turn
    work = Session.objects.create(workspace=ws, created_by=user, agent=agent, title="goals")
    services.finish_turn(turn, status=Turn.DONE, result_note="created session 'goals'")
    Turn.objects.filter(pk=turn.pk).update(canopy_session=work, session_key="goals")
    turn.refresh_from_db()
    return user, agent, runner, turn


def _pause(runner):
    services.pause(runner, note="Claude usage cap", until=timezone.now() + dt.timedelta(hours=3))


def _report(user, turn, attempt="cap-1"):
    c = Client()
    c.force_login(user)
    return c.post(f"/api/harness/turns/{turn.pk}/capped", content_type="application/json",
                  data={"attempt": attempt, "note": NOTE})


def test_a_finished_laptop_turn_goes_back_to_the_queue_off_its_capped_session():
    user, agent, runner, turn = _finished_on_laptop()
    _pause(runner)
    resp = _report(user, turn)
    assert resp.status_code == 200 and resp.json()["status"] == "queued"
    turn.refresh_from_db()
    assert (turn.status, turn.claimed_by, turn.finished_at, turn.canopy_session,
            turn.session_key) == (Turn.QUEUED, None, None, None, "")
    assert turn.result_note == NOTE and Turn.objects.count() == 1
    line = turn.events.filter(kind="status").order_by("seq").last().payload
    assert (line["requeued_after"], line["runner"]) == ("usage_limit", runner.name)

    other = Runner.objects.create(
        name="fleet-box", kind=Runner.EMDASH, host="h2", owner=user,
        workspace_id=runner.workspace_id, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), capabilities={"sessions": True})
    RunnerAssignment.objects.create(agent=agent, runner=other, rank=1)
    assert claim.claim_next_turn(runner) is None, "the capped box is paused"
    assert claim.claim_next_turn(other) == turn


def test_the_same_report_twice_is_one_requeue():
    user, _agent, runner, turn = _finished_on_laptop()
    _pause(runner)
    assert _report(user, turn).status_code == 200
    assert _report(user, turn).status_code == 200
    turn.refresh_from_db()
    assert turn.events.filter(payload__requeued_after="usage_limit").count() == 1


def test_not_while_the_runner_is_not_paused():
    user, _agent, _runner, turn = _finished_on_laptop()
    assert _report(user, turn).status_code == 409
    turn.refresh_from_db()
    assert turn.status == Turn.DONE


def test_not_long_after_it_finished():
    user, _agent, runner, turn = _finished_on_laptop()
    Turn.objects.filter(pk=turn.pk).update(
        finished_at=timezone.now() - services.CAPPED_SESSION_WINDOW - dt.timedelta(minutes=1))
    _pause(runner)
    assert _report(user, turn).status_code == 409


def test_only_once_a_second_cap_leaves_it_done():
    user, _agent, runner, turn = _finished_on_laptop()
    _pause(runner)
    _report(user, turn, "cap-1")
    services.unpause(runner)
    assert claim.claim_next_turn(runner) == turn
    services.finish_turn(turn, status=Turn.DONE, result_note="created session")
    _pause(runner)
    assert _report(user, turn, "cap-2").status_code == 409


def test_a_mail_turn_keeps_its_thread():
    user, _agent, runner, turn = _finished_on_laptop(origin=Turn.ORIGIN_EMAIL)
    _pause(runner)
    assert _report(user, turn).status_code == 409


def test_a_stranger_cannot_requeue_it():
    _user, _agent, runner, turn = _finished_on_laptop()
    _pause(runner)
    from django.contrib.auth.models import User

    stranger = User.objects.create_user("x", "x@else.org", "pw")
    assert _report(stranger, turn).status_code == 404
