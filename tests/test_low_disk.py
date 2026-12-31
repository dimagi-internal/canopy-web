"""A fleet machine whose disk is nearly full is shown as such, and leaves new work to the others."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import placement
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness import capacity, claim, fleet_replacements, fleets, routing_orders, waiting
from apps.harness.models import MachineSample, Runner, RunnerAssignment, Turn
from tests.fixtures.runner_fleets import CURRENT_SHA, STALE_SHA, approved_fleet, fake_aws
from tests.fixtures.runner_fleets import member as _member
from tests.fixtures.runner_fleets import turn as _turn
from tests.fixtures.runner_invitations import make_org

pytestmark = pytest.mark.django_db
I1, I2 = "i-0123456789abcdef0", "i-0fedcba9876543210"
GB = 1024
aws = pytest.fixture(fake_aws)


def _says(runner, *, free=50, why="", cpu=0.0, ago=0, mem=13 * GB):
    """`free`: percent of the disk that is free, None for a box that does not say."""
    MachineSample.objects.create(
        runner=runner, at=timezone.now() - dt.timedelta(seconds=ago), turn_cap=30, not_claiming=why, cpus=4,
        mem_total_mb=16 * GB, mem_available_mb=mem, cpu_wait_pct=cpu,
        disk_total_mb=None if free is None else 100_000_000, disk_free_mb=None if free is None else free * 1_000_000)


@pytest.fixture
def two(aws):
    """Two machines of one fleet. `low` would be the first asked, were its disk not nearly full."""
    org = make_org()
    fleet = approved_fleet(org)
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=org["ws"], owner=org["user"])
    aws.desired = 2
    boxes = []
    for iid in (I1, I2):
        aws.add(iid)
        boxes.append(_member(fleet, iid))
        RunnerAssignment.objects.create(agent=agent, runner=boxes[-1], rank=0)
    low, other = sorted(boxes, key=lambda r: r.name)
    _says(low, free=7)
    _says(other)
    return {"org": org, "fleet": fleet, "agent": agent, "low": low, "other": other}


def _takes(world, runner, turn=None, **kw):
    turn = turn or _turn(world["agent"], "new", **kw)
    got = claim.claim_next_turn(Runner.objects.get(pk=runner.pk))
    return got is not None and got.pk == turn.pk


def _low(runner):
    return capacity.rooms([runner])[runner.pk].low_disk


@pytest.mark.parametrize("age", [0, 30, 100])
def test_a_nearly_full_machine_leaves_new_work_to_another(two, age):
    turn = _turn(two["agent"], "new", age_seconds=age)
    assert not _takes(two, two["low"], turn)
    assert _takes(two, two["other"], turn)


def test_it_leaves_it_to_one_that_ranks_behind_it(two):
    RunnerAssignment.objects.filter(runner=two["other"]).update(rank=1)
    turn = _turn(two["agent"], "new")
    assert not _takes(two, two["low"], turn)
    assert _takes(two, two["other"], turn)


def test_a_starved_machine_takes_what_a_nearly_full_one_leaves(two):
    MachineSample.objects.filter(runner=two["other"]).delete()
    _says(two["other"], cpu=95.0)
    turn = _turn(two["agent"], "new", age_seconds=11)
    assert not _takes(two, two["low"], turn)
    assert _takes(two, two["other"], turn)


@pytest.mark.parametrize("other", ["low", "memory", "setup", "silent", "offline", "paused", "gone"])
def test_it_still_takes_work_no_other_machine_can(two, other):
    box = two["other"]
    if other in ("low", "memory", "setup", "silent"):
        MachineSample.objects.filter(runner=box).delete()
    if other == "low":
        _says(box, free=3)
    elif other in ("memory", "setup"):
        _says(box, why=other)
    elif other == "offline":
        Runner.objects.filter(pk=box.pk).update(status=Runner.DISCONNECTED,
                                                last_heartbeat_at=timezone.now() - dt.timedelta(hours=1))
    elif other == "paused":
        Runner.objects.filter(pk=box.pk).update(paused=True)
    elif other == "gone":
        Runner.objects.filter(pk=box.pk).update(status=Runner.RETIRED)
    assert _takes(two, two["low"], age_seconds=11)


def test_no_turn_waits_for_good_on_a_machine_that_does_not_take_it(two):
    assert _takes(two, two["low"], age_seconds=routing_orders.STARVED_HOLD_SECONDS + 1)


def test_a_chat_on_it_goes_on_and_a_pinned_turn_runs(two):
    chat = Session.objects.create(workspace=two["org"]["ws"], created_by=two["org"]["user"], agent=two["agent"])
    RunnerBinding.objects.create(session=chat, runner=two["low"])
    assert _takes(two, two["low"], _turn(None, "chat", chat_session=chat))
    assert _takes(two, two["low"], _turn(two["agent"], "pin", pinned_runner=two["low"]))


def test_a_machine_behind_the_deployed_code_takes_it_too(two, settings):
    settings.RUNNER_CLOUD_CODE_SHA = CURRENT_SHA
    Runner.objects.filter(pk=two["low"].pk).update(code_sha=CURRENT_SHA)
    Runner.objects.filter(pk=two["other"].pk).update(code_sha=STALE_SHA)
    turn = _turn(two["agent"], "new")
    assert not _takes(two, two["low"], turn)
    assert _takes(two, two["other"], turn)


# ---- the level, and back above it -------------------------------------------------------

def test_the_level_and_back_without_flapping(two):
    box = two["other"]
    MachineSample.objects.filter(runner=box).delete()
    for ago, free, want in ((160, 11, False), (150, 10, False), (140, 9, True), (130, 11, True), (120, 14, True),
                            (110, 15, False), (100, 12, False), (90, 9, True), (80, None, True)):
        _says(box, free=free, ago=ago)
        newest = timezone.now() - dt.timedelta(seconds=ago)
        assert capacity.rooms([box], newest)[box.pk].low_disk is want, (ago, free)


def test_every_runner_of_the_machine_reads_the_same(two):
    tree = Runner.objects.create(name="other-tree", kind=Runner.CLOUD, host="h", status=Runner.ONLINE,
                                 owner=two["low"].owner, instance_id=two["low"].instance_id, fleet=two["fleet"])
    _says(tree, free=None)
    assert _low(tree)
    # The machine's newest word counts, whichever of its runners said it.
    MachineSample.objects.filter(runner=two["low"]).update(at=timezone.now() - dt.timedelta(seconds=60))
    _says(tree, free=40)
    assert not _low(two["low"])


def test_a_machine_of_no_fleet_is_as_before(two):
    box = Runner.objects.create(name="solo", kind=Runner.CLOUD, host="h", status=Runner.ONLINE, owner=two["low"].owner)
    _says(box, free=5)
    assert not _low(box)


# ---- chats placed on the fleet, and moved -------------------------------------------------

def _chat(two, **meta):
    return Session.objects.create(workspace=two["org"]["ws"], created_by=two["org"]["user"], agent=two["agent"],
                                  metadata=meta)


def test_a_chat_started_on_the_fleet_goes_to_another_machine(two):
    fleet = two["fleet"]
    assert placement.fleet_member_for(_chat(two), fleet.pk) == two["other"]
    # ... also when the machine picked as the chat was made filled before its first message.
    chat = _chat(two, requested_runner_id=str(two["low"].pk), requested_fleet_id=str(fleet.pk))
    assert placement._resolve_placement(chat, None) == two["other"]
    # A machine someone chose by name is theirs to choose.
    assert placement._resolve_placement(_chat(two, requested_runner_id=str(two["low"].pk)), None) == two["low"]
    Runner.objects.filter(pk=two["other"].pk).update(paused=True)
    assert placement.fleet_member_for(_chat(two), fleet.pk) == two["low"]
    assert placement._resolve_placement(chat, None) == two["low"]


def test_chats_are_moved_to_a_machine_with_disk(two):
    from apps.canopy_sessions import runner_leave

    source = Runner.objects.create(name="old", kind=Runner.CLOUD, host="h", status=Runner.ONLINE, fleet=two["fleet"],
                                   owner=two["low"].owner, instance_id="i-0cccccccccccccccc")
    got = runner_leave.candidates(source, two["low"].owner, _chat(two))
    assert [r.pk for r in got] == [two["other"].pk, two["low"].pk]


@pytest.mark.parametrize("other", ["empty", "busy", "full"])
def test_a_chat_of_a_lost_machine_goes_to_one_with_disk(two, other):
    """However much busier that one is, unless it is full."""
    gone = _member(two["fleet"], "i-0cccccccccccccccc", online=False)
    Runner.objects.filter(pk=gone.pk).update(status=Runner.RETIRED)
    chat = _chat(two)
    RunnerBinding.objects.create(session=chat, runner=gone, session_key="k", host="h")
    _turn(None, "chat", chat_session=chat)
    if other == "busy":
        _turn(two["agent"], "busy", status=Turn.RUNNING, claimed_by=two["other"], claimed_at=timezone.now())
    elif other == "full":
        MachineSample.objects.filter(runner=two["other"]).delete()
        _says(two["other"], why="memory")
        _turn(two["agent"], "busy", status=Turn.RUNNING, claimed_by=two["other"], claimed_at=timezone.now())
    fleets.fail_over(two["fleet"], timezone.now())
    assert RunnerBinding.objects.get(session=chat).runner == two["low" if other == "full" else "other"]


def test_a_machine_is_not_emptied_onto_a_nearly_full_one(two):
    room = capacity.rooms([two["low"], two["other"]])
    low, other = room[two["low"].pk], room[two["other"].pk]
    assert low.short_of(other) == capacity.DISK and other.could_absorb(low)


# ---- said -------------------------------------------------------------------------------

def _shown(two):
    return {m["instance_id"]: m["low_disk"] for m in fleet_replacements.machines_out(two["fleet"])}


def test_the_fleets_page_says_so_and_what_happens_to_new_chats(two):
    low, other = two["low"], two["other"]
    assert _shown(two) == {low.instance_id: "held", other.instance_id: ""}
    Runner.objects.filter(pk=other.pk).update(paused=True)
    assert _shown(two) == {low.instance_id: "only", other.instance_id: ""}


def test_the_machines_page_says_it_too(two, client):
    client.force_login(two["org"]["user"])
    res = client.get("/api/harness/machines/")
    assert res.status_code == 200, res.content
    assert {m["key"]: m["low_disk"] for m in res.json()["machines"]} == {
        two["low"].instance_id: "held", two["other"].instance_id: ""}


def test_a_turn_left_to_another_machine_says_why(two):
    now = timezone.now()
    Runner.objects.filter(pk=two["low"].pk).update(last_claim_poll_at=now, last_heartbeat_at=now)
    said = waiting._runner_phrase(Runner.objects.get(pk=two["low"].pk), _turn(two["agent"], "new"), now)
    assert "nearly full disk" in said
