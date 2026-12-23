"""A turn waiting on a full runner says so, in every place that says why it waits."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import capacity, waiting
from apps.harness import turn_status as ts
from apps.harness.models import MachineSample, Runner, RunnerAssignment, Turn, TurnEvent
from apps.slack import status as slack_status
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


@pytest.fixture
def world():
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    ace = Agent.objects.create(slug="ace", name="ACE", workspace=ws)

    def box(name, rank, kind=Runner.CLOUD):
        r = Runner.objects.create(name=name, kind=kind, owner=jj, workspace=ws, status=Runner.ONLINE,
                                  last_heartbeat_at=timezone.now(), last_claim_poll_at=timezone.now(),
                                  capabilities={})
        RunnerAssignment.objects.create(agent=ace, runner=r, rank=rank)
        return r
    return {"agent": ace, "box": box}


def _sample(runner, *, cap=2, why="", age_s=20):
    MachineSample.objects.create(runner=runner, at=timezone.now() - dt.timedelta(seconds=age_s),
                                 turn_cap=cap, not_claiming=why)


def _turn(agent, key, *, on=None, **kw):
    return Turn.objects.create(agent=agent, origin=Turn.ORIGIN_API, idempotency_key=key,
                               status=Turn.RUNNING if on else Turn.QUEUED, claimed_by=on, **kw)


def test_a_box_at_its_cap_is_full_and_has_room_the_moment_one_ends(world):
    box = world["box"]("cloud-1", 0)
    _sample(box, why="turn_cap")
    running = [_turn(world["agent"], f"r{i}", on=box) for i in range(2)]
    assert capacity.full(box) == capacity.Full("turns", 2)
    Turn.objects.filter(pk=running[0].pk).update(status=Turn.DONE)
    assert capacity.full(box) is None  # the sample still says turn_cap


def test_a_turn_riding_another_takes_no_slot(world):
    box = world["box"]("cloud-1", 0)
    _sample(box)
    first = _turn(world["agent"], "a", on=box)
    _turn(world["agent"], "b", on=box, rides_turn=first)
    assert capacity.full(box) is None


@pytest.mark.parametrize("why", ["memory", "disk"])
def test_a_box_out_of_memory_or_disk_is_full_below_its_cap(world, why):
    box = world["box"]("cloud-1", 0)
    _sample(box, why=why)
    assert capacity.full(box) == capacity.Full(why)


def test_an_old_sample_or_a_laptop_says_nothing(world):
    box = world["box"]("cloud-1", 0)
    _sample(box, why="memory", age_s=600)
    assert capacity.full(box) is None
    laptop = world["box"]("jj-mbp", 1, kind=Runner.EMDASH)
    _sample(laptop, why="memory")
    assert capacity.full(laptop) is None


def test_the_status_says_full_only_when_no_runner_has_room(world):
    one, two = world["box"]("cloud-1", 0), world["box"]("cloud-2", 1)
    _sample(one, why="memory")
    turn = _turn(world["agent"], "q")
    st = ts.resolve(turn)
    assert st.state == ts.PICKING_UP and st.full is None
    assert st.queued_at == turn.created_at
    _sample(two, why="memory")
    st = ts.resolve(turn)
    assert (st.state, st.full, st.full_cap, st.stuck) == (ts.PICKING_UP, "memory", None, False)


def test_a_pinned_turn_waits_on_its_own_box(world):
    one, _two = world["box"]("cloud-1", 0), world["box"]("cloud-2", 1)
    _sample(one, cap=1)
    _turn(world["agent"], "r", on=one)
    st = ts.resolve(_turn(world["agent"], "q", pinned_runner=one))
    assert (st.full, st.full_cap) == ("turns", 1)


def test_slack_and_the_turns_own_timeline_say_it_too(world):
    box = world["box"]("cloud-1", 0)
    # A full box stops asking for work: the timeline must not call it asleep.
    Runner.objects.filter(pk=box.pk).update(last_claim_poll_at=timezone.now() - dt.timedelta(minutes=9))
    _sample(box, cap=1)
    _turn(world["agent"], "r", on=box)
    turn = _turn(world["agent"], "q")
    Turn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - dt.timedelta(minutes=9))
    turn.refresh_from_db()

    reach, cloud = ts.reach_and_cloud(turn)
    text, _ = slack_status.render(turn, reach=reach, cloud=cloud)
    assert "*cloud-1* is full (1 of 1 turns running)" in text

    waiting.note_waiting_turns()
    (note,) = TurnEvent.objects.filter(turn=turn, kind="waiting")
    assert "full: it is running 1 of 1 turns" in note.payload["why"]
    assert "asleep" not in note.payload["why"]
