"""A better-ranked box holds a turn back only while the claim would let it take the turn.

A fleet's spare heartbeats, online and ready, for a few minutes before AWS stops it, and a
leaving box heartbeats until it is empty. The claim refuses both, so counting them as
available parks the turn until the cascade's grace, when a laptop further down the order
can take work an idle fleet machine had asked for.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import claim, services
from apps.harness import initiator as _initiator
from apps.harness.models import (
    Runner,
    RunnerAccountList,
    RunnerFleet,
    RunnerLeave,
    Turn,
    WorkspaceRunnerOrder,
)
from apps.harness.testing import enrolled
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user

pytestmark = pytest.mark.django_db


def _box(owner, name, *, kind=Runner.CLOUD, **kw):
    return enrolled(Runner.objects.create(
        name=name, kind=kind, host=name, owner=owner, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), capabilities={"projects": ["ada"]}, **kw))


@pytest.fixture
def fleet_first():
    """Ada follows a workspace order: a fleet's other machine, its working one, a laptop."""
    jj = _user("jj")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    accounts = RunnerAccountList.objects.create(name="accounts", owner=jj, workspace=ws)
    fleet = RunnerFleet.objects.create(name="f1", workspace=ws, owner=jj, account_list=accounts,
                                       status=RunnerFleet.ACTIVE)
    other, working = _box(jj, "f1-other", fleet=fleet), _box(jj, "f1-working", fleet=fleet)
    laptop = _box(jj, "laptop", kind=Runner.EMDASH)
    for rank, r in enumerate((other, working, laptop)):
        WorkspaceRunnerOrder.objects.create(workspace=ws, runner=r, rank=rank)
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=ws)

    def enqueue(**kw):
        kw = kw or {"agent": ada}
        turn, _ = services.enqueue_turn(initiator=_initiator.system(via="test"), origin=Turn.ORIGIN_API,
                                        idempotency_key="t1", prompt="go", **kw)
        return turn

    return other, working, laptop, enqueue, ws


@pytest.mark.parametrize("power", [Runner.POWER_STOPPED, Runner.POWER_WAKING, Runner.POWER_HELD])
def test_a_heartbeating_member_out_of_service_does_not_hold_the_turn_back(fleet_first, power):
    other, working, laptop, enqueue, _ws = fleet_first
    Runner.objects.filter(pk=other.pk).update(power=power)
    other.refresh_from_db()
    turn = enqueue()
    assert claim.claim_next_turn(other) is None
    assert claim.claim_next_turn(laptop) is None  # still behind the working machine
    assert claim.claim_next_turn(working).pk == turn.pk


def test_a_leaving_box_does_not_hold_the_turn_back(fleet_first):
    other, working, laptop, enqueue, _ws = fleet_first
    RunnerLeave.objects.create(runner=other, to_any=True, deadline=timezone.now() + dt.timedelta(hours=1))
    turn = enqueue()
    assert claim.claim_next_turn(other) is None
    assert claim.claim_next_turn(laptop) is None
    assert claim.claim_next_turn(working).pk == turn.pk


def test_a_repo_turn_is_not_held_back_by_a_box_that_cannot_take_it(fleet_first):
    other, working, _laptop, enqueue, ws = fleet_first
    RunnerLeave.objects.create(runner=other, to_any=True, deadline=timezone.now() + dt.timedelta(hours=1))
    turn = enqueue(project="ada", workspace=ws)
    assert claim.claim_next_turn(other) is None
    assert claim.claim_next_turn(working).pk == turn.pk


def test_a_member_in_service_still_comes_first(fleet_first):
    other, working, laptop, enqueue, _ws = fleet_first
    turn = enqueue()
    assert claim.claim_next_turn(laptop) is None
    assert claim.claim_next_turn(working) is None
    assert claim.claim_next_turn(other).pk == turn.pk
