"""A queued turn says why it is queued.

A dispatch pinned to an online, ready laptop must not sit queued for hours while every
surface says a live runner is about to take it. The heartbeat alone does not show whether
the runner is asking for work at all.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.harness import claim, waiting
from apps.harness.models import FleetHold, Runner, RunnerAssignment, Turn, TurnEvent
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def fleet():
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    ace = Agent.objects.create(slug="ace", name="ACE", workspace=ws)
    now = timezone.now()
    laptop = Runner.objects.create(name="jj-mbp", kind=Runner.EMDASH, owner=jj, workspace=ws,
                                   status=Runner.ONLINE, last_heartbeat_at=now, capabilities={})
    cloud = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=jj, workspace=ws,
                                  status=Runner.ONLINE, last_heartbeat_at=now, capabilities={})
    RunnerAssignment.objects.create(agent=ace, runner=cloud, rank=0)
    return {"ws": ws, "agent": ace, "laptop": laptop, "cloud": cloud}


def _queued(agent, *, key="k1", age_s=600, pinned=None):
    turn = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_API, idempotency_key=key,
                               routing=Turn.PREFER_LOCAL, pinned_runner=pinned)
    Turn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - dt.timedelta(seconds=age_s))
    turn.refresh_from_db()
    return turn


def _waiting(turn):
    return [e.payload for e in TurnEvent.objects.filter(turn=turn, kind="waiting").order_by("seq")]


def test_asking_for_work_is_recorded_apart_from_the_heartbeat(fleet):
    laptop = fleet["laptop"]
    assert laptop.last_claim_poll_at is None
    claim.claim_next_turn(laptop)
    laptop.refresh_from_db()
    assert laptop.last_claim_poll_at is not None
    first = laptop.last_claim_poll_at
    claim.claim_next_turn(laptop)  # inside the throttle: no second write
    laptop.refresh_from_db()
    assert laptop.last_claim_poll_at == first


def test_a_pinned_turn_on_a_runner_that_heartbeats_but_never_asks_says_so(fleet):
    laptop = fleet["laptop"]
    Runner.objects.filter(pk=laptop.pk).update(last_claim_poll_at=timezone.now() - dt.timedelta(hours=5))
    turn = _queued(fleet["agent"], pinned=laptop)

    assert waiting.note_waiting_turns() == 1

    (note,) = _waiting(turn)
    assert "jj-mbp is online" in note["why"]
    assert "has not asked for work for 5h" in note["why"]
    assert "heartbeat alone does not take turns" in note["why"]


def test_a_runner_that_stopped_claiming_itself_names_its_own_reason(fleet):
    laptop = fleet["laptop"]
    detail = "not claiming for 1h22m: / has 0.6 GiB free < 2.0 GiB floor (2/20 turns in flight)"
    Runner.objects.filter(pk=laptop.pk).update(
        last_claim_poll_at=timezone.now() - dt.timedelta(minutes=90),
        health={"checks": [{"name": "disk", "status": "fail", "detail": "/ 100% used"},
                           {"name": "claim", "status": "warn", "detail": detail}]})
    turn = _queued(fleet["agent"], pinned=laptop)

    waiting.note_waiting_turns()

    why = _waiting(turn)[0]["why"]
    assert "has stopped taking work by itself" in why
    assert detail in why
    assert "asleep, stuck or closed" not in why


def test_an_ok_claim_check_keeps_the_asleep_wording(fleet):
    laptop = fleet["laptop"]
    Runner.objects.filter(pk=laptop.pk).update(
        last_claim_poll_at=timezone.now() - dt.timedelta(minutes=90),
        health={"checks": [{"name": "claim", "status": "ok", "detail": "claiming"}]})
    turn = _queued(fleet["agent"], pinned=laptop)
    waiting.note_waiting_turns()
    assert "heartbeat alone does not take turns" in _waiting(turn)[0]["why"]


def test_a_runner_with_no_poll_on_record_says_that(fleet):
    turn = _queued(fleet["agent"], pinned=fleet["laptop"])
    waiting.note_waiting_turns()
    assert "no record of it ever asking for work" in _waiting(turn)[0]["why"]


def test_a_box_that_passes_a_turn_over_says_why_on_the_turn(fleet):
    RunnerAssignment.objects.create(agent=fleet["agent"], runner=fleet["laptop"], rank=1)
    turn = _queued(fleet["agent"], age_s=5)
    # The cloud box is ranked first and is up, so the laptop must leave it alone — and say so.
    assert claim.claim_next_turn(fleet["laptop"]) is None
    (skip,) = [e for e in _waiting(turn) if "skipped" in e]
    assert skip["runner"] == "jj-mbp"
    assert "not in ace's runner order" in skip["skipped"]
    # ...once, not on every poll.
    Runner.objects.filter(pk=fleet["laptop"].pk).update(last_claim_poll_at=None)
    claim.claim_next_turn(Runner.objects.get(pk=fleet["laptop"].pk))
    assert len([e for e in _waiting(turn) if "skipped" in e]) == 1


def test_a_runner_that_is_asking_and_skipping_is_named_with_the_reason(fleet):
    turn = _queued(fleet["agent"], pinned=fleet["laptop"], age_s=600)
    TurnEvent.objects.create(turn=turn, seq=1, kind="waiting",
                             payload={"runner": "jj-mbp", "skipped": "no agent CLI on this box can run it"})
    Runner.objects.filter(pk=fleet["laptop"].pk).update(last_claim_poll_at=timezone.now())
    waiting.note_waiting_turns()
    why = [e for e in _waiting(turn) if "why" in e][0]["why"]
    assert "is asking for work and is passing this turn over: no agent CLI" in why


def test_an_unchanged_explanation_is_not_repeated_until_it_is_old(fleet):
    turn = _queued(fleet["agent"], pinned=fleet["laptop"])
    now = timezone.now()   # one clock: the explanation says how many seconds ago the runner was heard
    assert waiting.note_waiting_turns(now=now) == 1
    assert waiting.note_waiting_turns(now=now) == 0
    later = now + waiting.REPEAT_EVERY + dt.timedelta(seconds=1)
    assert waiting.note_waiting_turns(now=later) == 1
    assert len(_waiting(turn)) == 2


def test_a_young_turn_is_left_alone(fleet):
    _queued(fleet["agent"], age_s=10, pinned=fleet["laptop"])
    assert waiting.note_waiting_turns() == 0


def test_a_fleet_hold_is_named(fleet):
    turn = _queued(fleet["agent"])
    FleetHold.objects.update_or_create(pk=FleetHold.SINGLETON_PK, defaults={"held": True})
    waiting.note_waiting_turns()
    assert "whole fleet is on hold" in _waiting(turn)[0]["why"]


def test_an_offline_runner_is_named(fleet):
    Runner.objects.filter(pk=fleet["cloud"].pk).update(
        last_heartbeat_at=timezone.now() - dt.timedelta(hours=2))
    turn = _queued(fleet["agent"])
    waiting.note_waiting_turns()
    assert "No runner that could take it is online" in _waiting(turn)[0]["why"]


def test_a_runner_mid_restart_says_so_rather_than_sounding_stuck(fleet):
    cloud = fleet["cloud"]
    cloud.last_claim_poll_at = timezone.now() - dt.timedelta(minutes=5)
    cloud.health = {"setting_up": "installing updated tools"}
    cloud.save()
    why = waiting.explain(_queued(fleet["agent"]))
    assert "cloud-1 is installing updated tools" in why
    assert "takes new turns as soon as that finishes" in why
    assert "asleep" not in why


def test_a_box_stuck_setting_up_without_a_login_does_not_promise_to_finish(fleet):
    """19 Dec 2026: a fleet box sat "setting up for the first time" for 15h with no
    Claude login, and the stuck notice told the sender it would take the work "as soon
    as that finishes"."""
    cloud = fleet["cloud"]
    cloud.last_claim_poll_at = None
    cloud.health = {"setting_up": "setting up for the first time"}
    cloud.ready = False
    cloud.ready_note = "needs a Claude sign-in: no long-lived token"
    cloud.save()
    why = waiting.explain(_queued(fleet["agent"]))
    assert "cannot finish on its own: needs a Claude sign-in" in why
    assert "as soon as that finishes" not in why


def test_parked_runners_say_why_and_when_they_resume(fleet):
    cloud = fleet["cloud"]
    until = timezone.now() + dt.timedelta(days=2)
    cloud.paused = True
    cloud.paused_note = "[box] no working Claude credential — token:a: at its usage cap"
    cloud.unpause_at = until
    cloud.save()
    why = waiting.explain(_queued(fleet["agent"]))
    assert "Every runner that could take it is paused" in why
    assert "no working Claude credential" in why
    assert "[box]" not in why
    assert f"resumes on its own at {until:%a %d %b %H:%M} UTC" in why


def test_parked_runners_with_no_scheduled_resume_say_a_person_must_unpause(fleet):
    cloud = fleet["cloud"]
    cloud.paused = True
    cloud.paused_note = "maintenance"
    cloud.save()
    why = waiting.explain(_queued(fleet["agent"]))
    assert ": maintenance." in why
    assert "a person has to unpause one" in why


def test_a_turn_whose_chat_was_busy_at_the_last_poll_is_not_called_a_bug(fleet):
    chat = Session.objects.create(workspace=fleet["ws"], created_by=fleet["cloud"].owner, agent=fleet["agent"])
    now = timezone.now()
    Runner.objects.filter(pk=fleet["cloud"].pk).update(last_claim_poll_at=now - dt.timedelta(seconds=30))
    turn = Turn.objects.create(chat_session=chat, origin=Turn.ORIGIN_API, idempotency_key="next",
                               pinned_runner=fleet["cloud"])
    turn.refresh_from_db()
    assert "bug in the claim" in waiting.explain(turn)
    # A dispatched run names its chat in `canopy_session`.
    Turn.objects.create(agent=fleet["agent"], origin=Turn.ORIGIN_API, idempotency_key="ahead", status=Turn.DONE,
                        canopy_session=chat, claimed_at=now - dt.timedelta(hours=1),
                        finished_at=now - dt.timedelta(seconds=10))
    said = waiting.explain(turn)
    assert "has just ended" in said and "bug" not in said
