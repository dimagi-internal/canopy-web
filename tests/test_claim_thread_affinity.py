"""A turn that continues a thread goes back to the box holding its conversation.

An email reply on a thread whose session lives on a cloud box must not be claimed by a
better-ranked laptop that comes online: the laptop would start a fresh session without
the conversation and re-point the thread's binding at itself (`thread_affinity`).
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness import claim
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

THREAD = "1a2b3c4d5e6f7081"


@built_once
def fleet():
    owner = get_user_model().objects.create_user(username="owner", email="owner@example.com")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="ada", name="Ada", workspace=ws)
    now = timezone.now()
    laptop = Runner.objects.create(name="laptop", kind=Runner.EMDASH, owner=owner, workspace=ws,
                                   status=Runner.ONLINE, last_heartbeat_at=now, capabilities={})
    cloud = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=owner, workspace=ws,
                                  status=Runner.ONLINE, last_heartbeat_at=now, capabilities={})
    RunnerAssignment.objects.create(agent=agent, runner=laptop, rank=0)
    RunnerAssignment.objects.create(agent=agent, runner=cloud, rank=1)
    return {"ws": ws, "agent": agent, "laptop": laptop, "cloud": cloud}


def _hold_thread(fleet, runner, key=THREAD):
    session = Session.objects.create(agent=fleet["agent"], workspace=fleet["ws"], origin=Session.ORIGIN_RUNNER)
    RunnerBinding.objects.create(session=session, runner=runner, host=runner.host or "h",
                                 session_key="c-thread", thread_key=key)
    return session


def _email_turn(agent, key, *, thread=THREAD, age_seconds=0):
    turn = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_EMAIL, idempotency_key=key,
                               routing=Turn.PREFER_LOCAL, origin_ref={"thread_id": thread})
    if age_seconds:
        Turn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - dt.timedelta(seconds=age_seconds))
        turn.refresh_from_db()
    return turn


def test_a_reply_goes_back_to_the_box_holding_its_thread(fleet):
    _hold_thread(fleet, fleet["cloud"])
    _email_turn(fleet["agent"], "k1")

    assert claim.claim_next_turn(fleet["laptop"]) is None
    claimed = claim.claim_next_turn(fleet["cloud"])
    assert claimed is not None
    assert claimed.events.filter(kind="status", payload__rule="thread").exists()


def test_the_laptop_says_why_it_left_the_reply(fleet):
    _hold_thread(fleet, fleet["cloud"])
    turn = _email_turn(fleet["agent"], "k1")

    claim.claim_next_turn(fleet["laptop"])

    skipped = [e.payload.get("skipped", "") for e in turn.events.filter(kind="waiting")]
    assert any("cloud-1" in why for why in skipped)


def test_a_new_thread_follows_the_order(fleet):
    _hold_thread(fleet, fleet["cloud"])
    _email_turn(fleet["agent"], "k1", thread="ffffffffffffffff")

    assert claim.claim_next_turn(fleet["cloud"]) is None
    assert claim.claim_next_turn(fleet["laptop"]) is not None


def test_a_holder_that_is_offline_does_not_hold_the_reply(fleet):
    _hold_thread(fleet, fleet["cloud"])
    Runner.objects.filter(pk=fleet["cloud"].pk).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=1))
    _email_turn(fleet["agent"], "k1")

    assert claim.claim_next_turn(fleet["laptop"]) is not None


def test_the_grace_opens_the_reply_to_the_order(fleet):
    """A holder that is up but never claims must not stall the thread."""
    _hold_thread(fleet, fleet["cloud"])
    _email_turn(fleet["agent"], "k1", age_seconds=600)

    assert claim.claim_next_turn(fleet["laptop"]) is not None


def test_a_strict_rule_still_keeps_the_holder_out(fleet):
    """The holder takes a thread's turn only if the agent's list for that source has it."""
    _hold_thread(fleet, fleet["cloud"])
    RunnerAssignment.objects.create(agent=fleet["agent"], runner=fleet["laptop"], rank=0,
                                    source=Turn.ORIGIN_EMAIL, strict=True)
    _email_turn(fleet["agent"], "k1")

    assert claim.claim_next_turn(fleet["cloud"]) is None
    assert claim.claim_next_turn(fleet["laptop"]) is not None
