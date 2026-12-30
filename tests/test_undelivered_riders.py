"""A message claimed into a running turn and never reported delivered (`harness.riders`): never lost with the box
or the turn, never run after a person's stop, and not run twice when the report arrives late.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.harness import claim, riders
from apps.harness import services as harness
from apps.harness.models import Runner, Turn
from tests.fixtures.midturn import BY_CANOPY, midturn_ctx, send_message

pytestmark = pytest.mark.django_db(transaction=True)

ENDS = [Turn.DONE, Turn.FAILED]


@pytest.fixture(params=["chat", "dispatched"])
def ride(request):
    """(runner, the running turn, the message claimed into it), in a chat's own turn and in a dispatched one."""
    _user, _ws, agent, session, runner = midturn_ctx(kind=Runner.CLOUD)
    if request.param == "chat":
        first = send_message(session, "k1", "make the slide")
        assert claim.claim_next_turn(runner) == first
    else:
        first, _ = harness.enqueue_turn(initiator=BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                                        idempotency_key="k1", prompt="make the slide")
        assert claim.claim_next_turn(runner) == first
        Turn.objects.filter(pk=first.pk).update(canopy_session=session)
    Turn.objects.filter(pk=first.pk).update(session_key="s1", status=Turn.RUNNING)
    first.refresh_from_db()
    rider = _send_into(first, session, runner, "k2")
    return runner, first, rider


def _send_into(first, session, runner, key):
    message = send_message(session, key, "stop: the plan changed")
    rider = claim.claim_next_turn(runner)
    assert rider == message and rider.rides_turn_id == first.pk
    return rider


def _lapse(turn, minutes):
    Turn.objects.filter(pk=turn.pk).update(lease_expires_at=timezone.now() - dt.timedelta(minutes=minutes))


def _status(turn):
    return Turn.objects.get(pk=turn.pk).status


def _waits_alone(rider):
    rider.refresh_from_db()
    assert (rider.status, rider.rides_turn_id, rider.claimed_by_id) == (Turn.QUEUED, None, None)
    return True


# --- the box dies ----------------------------------------------------------------------------


@pytest.mark.parametrize("lapsed", [(1, 2), (2, 1), (1, None), (None, 1)],
                         ids=["message first", "turn first", "turn alone", "message alone"])
def test_a_message_the_dead_box_never_put_in_is_queued_again(ride, lapsed):
    runner, first, rider = ride
    for turn, minutes in zip((first, rider), lapsed):
        if minutes:
            _lapse(turn, minutes)
    claim.sweep_expired_leases()
    assert _waits_alone(rider)
    assert _status(first) == (Turn.LOST if lapsed[0] else Turn.RUNNING)


def test_a_message_the_agent_had_is_lost_with_its_box(ride):
    runner, first, rider = ride
    harness.mark_running(rider)
    for turn in (first, rider):
        _lapse(turn, 1)
    claim.sweep_expired_leases()
    assert (_status(first), _status(rider)) == (Turn.LOST, Turn.LOST)


@pytest.mark.parametrize("message_first", [True, False])
def test_a_stopped_message_does_not_run_after_its_box_died(ride, message_first):
    runner, first, rider = ride
    harness.cancel_turn(first, by="Jo")
    _lapse(first, 1 if message_first else 2)
    _lapse(rider, 2 if message_first else 1)
    claim.sweep_expired_leases()
    assert (_status(first), _status(rider)) == (Turn.CANCELLED, Turn.CANCELLED)


# --- canopy moves the session ----------------------------------------------------------------


@pytest.mark.parametrize("ended", [Turn.CANCELLED, *ENDS, "swept"])
def test_a_message_cut_off_by_a_move_runs_where_the_session_lands(ride, ended):
    runner, first, rider = ride
    harness.cancel_turn(first, by="Canopy", for_move=True)
    if ended == "swept":
        _lapse(first, 1)
        _lapse(rider, 1)
        claim.sweep_expired_leases()
    else:
        harness.finish_turn(first, status=ended)
    assert _waits_alone(rider)


def test_a_persons_stop_during_a_move_still_stops_the_message(ride):
    runner, first, rider = ride
    harness.cancel_turn(first, by="Canopy", for_move=True)
    harness.cancel_turn(first, by="Jo")
    harness.finish_turn(first, status=Turn.CANCELLED)
    assert _status(rider) == Turn.CANCELLED


# --- a person stops the turn -----------------------------------------------------------------


@pytest.mark.parametrize("ended", ENDS)
def test_a_stopped_message_never_runs_however_its_turn_ends(ride, ended):
    runner, first, rider = ride
    harness.cancel_turn(first, by="Jo")
    harness.finish_turn(first, status=ended)
    assert (_status(first), _status(rider)) == (ended, Turn.CANCELLED)
    assert claim.claim_next_turn(runner) is None


def test_a_message_handed_back_after_the_stop_does_not_run(ride):
    """Its box could not put it in, and says so once the person has pressed Stop."""
    runner, first, rider = ride
    harness.cancel_turn(first, by="Jo")
    harness.finish_turn(rider, status=Turn.FAILED, result_note="the adapter did not take it")
    assert _status(rider) == Turn.CANCELLED


@pytest.mark.parametrize("ended", [Turn.CANCELLED, *ENDS])
def test_a_message_sent_after_the_stop_is_not_stopped_by_it(ride, ended):
    runner, first, rider = ride
    harness.cancel_turn(first, by="Jo")
    later = _send_into(first, rider.chat_session, runner, "k3")
    harness.finish_turn(first, status=ended)
    assert _status(rider) == Turn.CANCELLED
    assert _waits_alone(later)


# --- the report arrives late -----------------------------------------------------------------


def _report(rider, claimed_at, who="jj"):
    client = Client()
    client.force_login(User.objects.get(username=who))
    return client.post(f"/api/harness/turns/{rider.pk}/start",
                       {"session_id": "s1", "claimed_at": claimed_at.isoformat()}, content_type="application/json")


@pytest.mark.parametrize("ended", ENDS)
def test_a_late_report_takes_the_message_out_of_the_queue(ride, ended):
    runner, first, rider = ride
    harness.finish_turn(first, status=ended)
    assert _waits_alone(Turn.objects.get(pk=rider.pk))

    assert _report(rider, rider.claimed_at).status_code == 200
    done = Turn.objects.get(pk=rider.pk)
    assert (done.status, done.rides_turn_id, done.claimed_by_id) == (ended, first.pk, runner.pk)
    assert claim.claim_next_turn(runner) is None
    assert _report(rider, rider.claimed_at).status_code == 409


def test_a_late_report_while_the_turn_still_runs_ends_the_message_with_it(ride):
    runner, first, rider = ride
    _lapse(rider, 1)
    claim.sweep_expired_leases()
    assert _report(rider, rider.claimed_at).status_code == 200
    assert _status(rider) == Turn.RUNNING
    harness.finish_turn(first, status=Turn.DONE)
    assert _status(rider) == Turn.DONE


def test_a_late_report_never_touches_the_messages_next_run(ride):
    runner, first, rider = ride
    harness.finish_turn(first, status=Turn.DONE)
    again = claim.claim_next_turn(runner)
    assert again == rider and again.rides_turn_id is None
    assert _report(rider, rider.claimed_at).status_code == 409
    again.refresh_from_db()
    assert (again.status, again.rides_turn_id) == (Turn.CLAIMED, None)
    assert _report(rider, again.claimed_at).status_code == 200


def test_a_late_report_is_refused_when_the_turn_it_rode_runs_again(ride):
    """That run does the work again, and never saw the message."""
    runner, first, rider = ride
    harness.finish_turn(first, status=Turn.DONE)
    Turn.objects.filter(pk=first.pk).update(status=Turn.RUNNING, claimed_at=timezone.now())
    assert _report(rider, rider.claimed_at).status_code == 409
    assert _waits_alone(rider)


def test_only_the_box_that_held_the_claim_reports_late(ride):
    runner, first, rider = ride
    harness.finish_turn(first, status=Turn.DONE)
    User.objects.create_user("sam", "sam@dimagi.com", "pw")
    assert _report(rider, rider.claimed_at, who="sam").status_code == 404
    assert _report(rider, rider.claimed_at + dt.timedelta(seconds=1)).status_code == 409
    assert _waits_alone(rider)


def test_a_sender_cannot_write_the_claim_themselves():
    _user, _ws, _agent, session, _runner = midturn_ctx()
    turn, _ = harness.enqueue_turn(initiator=BY_CANOPY, session=session, origin=Turn.ORIGIN_API, idempotency_key="k",
                                   prompt="hi", origin_ref={riders.UNREPORTED: {"runner": "x"}, "kept": 1})
    assert riders.UNREPORTED not in turn.origin_ref and turn.origin_ref["kept"] == 1
