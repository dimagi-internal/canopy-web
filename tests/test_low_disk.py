"""A fleet machine whose disk is nearly full is shown as such, and is passed over for new work only while
another machine can really take that very work now (`apps/harness/low_disk.py`)."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import placement, runner_leave
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness import claim, fleet_replacements, fleets, low_disk, waiting
from apps.harness.models import (
    MachineSample,
    ProjectOptIn,
    Runner,
    RunnerAdmin,
    RunnerAssignment,
    RunnerLeave,
    Turn,
    WorkspaceRunnerOrder,
)
from apps.harness.testing import enrolled
from tests.fixtures.runner_fleets import CURRENT_SHA, STALE_SHA, approved_fleet, fake_aws
from tests.fixtures.runner_fleets import member as _member
from tests.fixtures.runner_fleets import turn as _turn
from tests.fixtures.runner_invitations import make_org

pytestmark = pytest.mark.django_db
I1, I2, I3 = "i-0123456789abcdef0", "i-0fedcba9876543210", "i-0fffffffffffffff0"
GB = 1024
REPO = "canopy-web"
aws = pytest.fixture(fake_aws)


def _samples(runner, *, why="", cpu=0.0, mem=13 * GB, ago=0):
    MachineSample.objects.filter(runner=runner).delete()
    MachineSample.objects.create(
        runner=runner, at=timezone.now() - dt.timedelta(seconds=ago), turn_cap=30, not_claiming=why, cpus=4,
        mem_total_mb=16 * GB, mem_available_mb=mem, cpu_wait_pct=cpu)


def _set(runner, **fields):
    Runner.objects.filter(pk=runner.pk).update(**fields)


def _disk(free):
    """The heartbeat's checks of a box with `free` percent of its disk free (`cloud_runner._disk_check`)."""
    return {"checks": [{"name": "disk", "status": "ok", "detail":
                        f"/ {100 - free:.0f}% used ({200 - 2 * free:.1f} of 200.0 GiB, {2 * free:.1f} GiB free)"}]}


def _box(fleet, iid, free=50):
    box = _member(fleet, iid)
    _set(box, health=_disk(free), last_claim_poll_at=timezone.now(),
         capabilities={"sessions": True, "projects": [REPO], "project_repo_owner": True})
    _samples(box)
    return enrolled(box, box.workspace)


@pytest.fixture
def two(aws):
    """Two machines of one fleet. `low` is the one asked first, were its disk not nearly full."""
    org = make_org()
    fleet = approved_fleet(org)
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=org["ws"], owner=org["user"])
    aws.desired = 2
    aws.add(I1)
    aws.add(I2)
    low, other = _box(fleet, I1, free=7), _box(fleet, I2)
    assert low.name < other.name
    for r in (low, other):
        RunnerAssignment.objects.create(agent=agent, runner=r, rank=0)
    ProjectOptIn.objects.update_or_create(user=low.owner,
                                          defaults={"projects": [REPO], "repos": {REPO: f"acme/{REPO}"}})
    return {"org": org, "fleet": fleet, "agent": agent, "low": low, "other": other}


def _takes(runner, turn, **kw):
    got = claim.claim_next_turn(Runner.objects.get(pk=runner.pk), **kw)
    return got is not None and got.pk == turn.pk


def _chat(two, *, agent=True, **meta):
    return Session.objects.create(workspace=two["org"]["ws"], created_by=two["org"]["user"], metadata=meta,
                                  **({"agent": two["agent"]} if agent else {"project": REPO}))


# ---- the preference --------------------------------------------------------------------

def test_a_nearly_full_machine_leaves_new_work_to_another_at_once(two):
    turn = _turn(two["agent"], "new")
    assert not _takes(two["low"], turn)
    assert _takes(two["other"], turn)


def test_a_new_chat_with_an_agent_too(two):
    turn = _turn(None, "chat", chat_session=_chat(two))
    assert not _takes(two["low"], turn)
    assert _takes(two["other"], turn)


def test_never_for_longer_than_machines_leave_work_to_each_other_anyway(two):
    assert _takes(two["low"], _turn(two["agent"], "new", age_seconds=11))


@pytest.mark.parametrize(("free", "is_low"), [(2, True), (9.9, True), (10, False), (50, False)])
def test_the_level(two, free, is_low):
    _set(two["low"], health=_disk(free))
    assert low_disk.low(Runner.objects.get(pk=two["low"].pk)) is is_low
    assert _takes(two["low"], _turn(two["agent"], "new")) is not is_low


def test_a_machine_of_no_fleet_or_that_says_nothing_is_not_low(two):
    solo = Runner(name="solo", kind=Runner.CLOUD, health=_disk(3))
    assert low_disk.free_share(solo) == pytest.approx(0.03) and not low_disk.low(solo)
    for health in ({}, {"checks": []}, {"checks": [{"name": "disk", "detail": "could not read usage of /"}]}):
        assert not low_disk.low(Runner(name="x", kind=Runner.CLOUD, fleet=two["fleet"], health=health))


# ---- in any doubt the nearly full one takes it, at once, as it did ---------------------------

def _make(two, what, settings):
    """Leave `other` unable, or not surely able, to take the agent's next turn."""
    box = two["other"]
    old = timezone.now() - dt.timedelta(minutes=5)
    if what in ("memory", "disk", "setup", "turn_cap", "token_refused"):
        _samples(box, why=what)
    elif what == "silent":
        MachineSample.objects.filter(runner=box).delete()
    elif what == "starved":
        _samples(box, cpu=95.0)
    elif what == "code":
        settings.RUNNER_CLOUD_CODE_SHA = CURRENT_SHA
        _set(two["low"], code_sha=CURRENT_SHA)
        _set(box, code_sha=STALE_SHA)
    elif what == "leaving":
        RunnerLeave.objects.create(runner=box, started_by=two["org"]["user"])
    else:
        caps = box.capabilities
        _set(box, **{
            "low": {"health": _disk(4)}, "no disk report": {"health": {}},
            "restarting": {"health": {**_disk(50), "setting_up": "restarting"}},
            "not polling": {"last_claim_poll_at": old}, "never polled": {"last_claim_poll_at": None},
            "signed out": {"capabilities": {**caps, "clis": {"claude-code": {"signed_in": False}}}},
            "agent not set up": {"capabilities": {**caps, "unprepared": ["echo"]}},
            "offline": {"last_heartbeat_at": timezone.now() - dt.timedelta(hours=1)}, "paused": {"paused": True},
            "not ready": {"ready": False}, "spare": {"power": Runner.POWER_STOPPED},
            "gone": {"status": Runner.RETIRED},
        }[what])


DOUBTS = ["memory", "disk", "setup", "turn_cap", "token_refused", "silent", "starved", "code", "leaving", "low",
          "no disk report", "restarting", "not polling", "never polled", "signed out", "agent not set up", "offline",
          "paused", "not ready", "spare", "gone"]


@pytest.mark.parametrize("what", DOUBTS)
def test_work_another_machine_may_not_take_waits_for_nobody(two, what, settings):
    _make(two, what, settings)
    assert _takes(two["low"], _turn(two["agent"], "new"))


def test_an_agent_the_other_says_it_is_not_taking_now(two):
    """It is preparing that agent, or cannot read its credentials for now: it says so as it asks for work."""
    turn = _turn(two["agent"], "new")
    assert not _takes(two["other"], turn, exclude_slugs=["echo"])
    assert _takes(two["low"], turn)


def test_a_job_waits_for_nobody(two):
    _set(two["low"], capabilities={"sessions": True, "jobs": True})
    _set(two["other"], capabilities={"sessions": True, "jobs": True})
    assert _takes(two["low"], _turn(two["agent"], "job", job="nightly", job_repo="canopy"))


def _third(two, **kw):
    box = _box(two["fleet"], I3)
    RunnerAssignment.objects.create(agent=two["agent"], runner=box, rank=0)
    _set(box, **kw)
    return box


def test_two_machines_never_each_leave_it_to_another(two):
    """The other would itself leave the turn to a third, better by name but unable: nobody waits."""
    _set(two["low"], name="z-low")
    _set(two["other"], name="b-other")
    third = _third(two, name="a-third", capabilities={"sessions": True, "clis": {"claude-code": {"signed_in": False}}})
    turn = _turn(two["agent"], "new")
    # As before this change: each leaves it to the third for ten seconds. The low one adds nothing to that.
    assert not _takes(two["low"], turn) and not _takes(two["other"], turn)
    _set(third, paused=True)
    assert not _takes(two["low"], turn) and _takes(two["other"], turn)


def test_starved_other_with_a_third_starting(two):
    _samples(two["other"], cpu=95.0)
    _third(two, power=Runner.POWER_WAKING)
    assert _takes(two["low"], _turn(two["agent"], "new"))


def test_older_other_with_a_current_third_setting_up(two, settings):
    settings.RUNNER_CLOUD_CODE_SHA = CURRENT_SHA
    _set(two["low"], code_sha=CURRENT_SHA)
    _set(two["other"], code_sha=STALE_SHA)
    third = _third(two, code_sha=CURRENT_SHA)
    _samples(third, why="setup")
    assert _takes(two["low"], _turn(two["agent"], "new"))


def test_all_machines_on_older_code_still_pass_over_the_low_one(two, settings):
    settings.RUNNER_CLOUD_CODE_SHA = CURRENT_SHA
    Runner.objects.filter(fleet=two["fleet"]).update(code_sha=STALE_SHA)
    turn = _turn(two["agent"], "new")
    assert not _takes(two["low"], turn)
    assert _takes(two["other"], turn)


def test_what_lives_on_the_low_machine_runs_there(two):
    chat = _chat(two)
    RunnerBinding.objects.create(session=chat, runner=two["low"])
    assert _takes(two["low"], _turn(None, "chat", chat_session=chat))
    assert _takes(two["low"], _turn(two["agent"], "pin", pinned_runner=two["low"]))


# ---- repo turns and project chats in a workspace with no runner order ---------------------------

def _repo_turn(two, kind, **kw):
    if kind == "turn":
        return _turn(None, "repo", project=REPO, workspace=two["org"]["ws"], **kw)
    return _turn(None, "repo", chat_session=_chat(two, agent=False), enqueued_by=two["low"].owner, **kw)


@pytest.mark.parametrize("order", [False, True])
@pytest.mark.parametrize("kind", ["turn", "chat"])
def test_repo_work_goes_to_the_other(two, kind, order):
    if order:
        for i, r in enumerate((two["low"], two["other"])):
            WorkspaceRunnerOrder.objects.create(workspace=two["org"]["ws"], runner=r, rank=i)
    turn = _repo_turn(two, kind)
    assert not _takes(two["low"], turn)
    assert _takes(two["other"], turn)


@pytest.mark.parametrize("what", ["memory", "signed out", "silent", "low", "leaving", "offline", "no repo", "waited"])
@pytest.mark.parametrize("kind", ["turn", "chat"])
def test_repo_work_the_other_may_not_take_waits_for_nobody(two, kind, what, settings):
    if what == "no repo":
        _set(two["other"], capabilities={"sessions": True})
    elif what != "waited":
        _make(two, what, settings)
    assert _takes(two["low"], _repo_turn(two, kind, age_seconds=11 if what == "waited" else 0))


def test_a_project_chat_only_goes_to_a_machine_its_person_administers(two):
    person = get_user_model().objects.create_user("p", email="p@example.org")
    RunnerAdmin.objects.create(runner=two["low"], user=person)
    turn = _repo_turn(two, "chat")
    Turn.objects.filter(pk=turn.pk).update(enqueued_by=person)
    assert _takes(two["low"], turn)


# ---- chats placed on the fleet, and moved ----------------------------------------------------

def test_a_chat_started_on_the_fleet_goes_to_the_other(two):
    assert placement.fleet_member_for(_chat(two), two["fleet"].pk) == two["other"]
    # A machine someone chose by name is theirs to choose.
    assert placement._resolve_placement(_chat(two, requested_runner_id=str(two["low"].pk)), None) == two["low"]


@pytest.mark.parametrize("what", DOUBTS)
def test_a_chat_is_never_pinned_to_a_machine_that_may_not_take_it(two, what, settings):
    _make(two, what, settings)
    assert placement.fleet_member_for(_chat(two), two["fleet"].pk) == two["low"]


@pytest.mark.parametrize(("what", "first"), [(None, "other"), ("memory", "low"), ("setup", "low"), ("silent", "low")])
def test_the_chats_of_a_machine_being_emptied(two, what, first, settings):
    if what:
        _make(two, what, settings)
    source = _member(two["fleet"], "i-0cccccccccccccccc")
    got = runner_leave.candidates(source, two["low"].owner, _chat(two))
    assert [r.pk for r in got][0] == two[first].pk and len(got) == 2


def _lost_chat(two):
    gone = _member(two["fleet"], "i-0cccccccccccccccc", online=False)
    _set(gone, status=Runner.RETIRED)
    chat = _chat(two)
    RunnerBinding.objects.create(session=chat, runner=gone, session_key="k", host="h")
    _turn(None, "chat", chat_session=chat)
    return chat


def test_the_chats_of_a_lost_machine(two, settings):
    low, other = two["low"], two["other"]
    _turn(two["agent"], "busy", status=Turn.RUNNING, claimed_by=other, claimed_at=timezone.now())
    chat = _lost_chat(two)
    fleets.fail_over(two["fleet"], timezone.now())
    assert RunnerBinding.objects.get(session=chat).runner == other
    assert low.pk != other.pk


def test_the_chats_of_a_lost_machine_do_not_go_to_a_full_one(two, settings):
    _make(two, "memory", settings)
    third = _third(two)
    for r in (two["other"], third):
        _turn(two["agent"], f"busy-{r.name}", status=Turn.RUNNING, claimed_by=r, claimed_at=timezone.now())
    chat = _lost_chat(two)
    fleets.fail_over(two["fleet"], timezone.now())
    assert RunnerBinding.objects.get(session=chat).runner == third


def test_as_many_chats_leave_a_full_machine_as_before(two, settings):
    full = _box(two["fleet"], I3)
    _samples(full, why="memory")
    for i in range(8):
        chat = _chat(two)
        RunnerBinding.objects.create(session=chat, runner=full, session_key=f"k{i}", host="h")
        _turn(None, f"c{i}", chat_session=chat, age_seconds=60, enqueued_by=two["org"]["user"])
    did = fleets.relieve_full(list(two["fleet"].members.select_related("fleet", "owner")), timezone.now())
    assert len(did) == 2 * fleets.MOVES_PER_TARGET
    assert did[0].endswith(two["other"].name)


# ---- what it costs ---------------------------------------------------------------------------

def _queries(runner, key):
    turn = _turn(runner.fleet and Agent.objects.get(slug="echo"), key)
    box = Runner.objects.get(pk=runner.pk)
    with CaptureQueriesContext(connection) as ctx:
        got = claim.claim_next_turn(box)
    Turn.objects.filter(pk=turn.pk).delete()
    return got, len(ctx.captured_queries)


def test_a_claim_and_the_pages_read_no_more_for_a_low_disk(two, client):
    _third(two)
    client.force_login(two["org"]["user"])
    pages = [f"/api/harness/runner-fleets/{two['fleet'].pk}/machines", "/api/harness/machines/"]

    def read(url):
        with CaptureQueriesContext(connection) as ctx:
            assert client.get(url).status_code == 200, url
        return len(ctx.captured_queries)

    def read_all(low_free, others_free):
        Runner.objects.filter(fleet=two["fleet"]).update(health=_disk(others_free))
        _set(two["low"], health=_disk(low_free))
        taken, asked = _queries(two["low"], f"q{low_free}{others_free}")
        return taken is not None, asked, *map(read, pages)

    read_all(50, 50)  # what is read once per process
    healthy = read_all(50, 50)
    assert healthy[0] and read_all(7, 7) == healthy
    left = read_all(7, 50)
    assert not left[0] and left[1] <= healthy[1] and left[2:] == healthy[2:]


def test_unlisted_repo_work_reads_the_other_machines_once(two):
    """However many turns and machines."""
    def count():
        box = Runner.objects.get(pk=two["low"].pk)
        with CaptureQueriesContext(connection) as ctx:
            assert claim.claim_next_turn(box) is None
        return len([q for q in ctx.captured_queries if '"harness_runner"."fleet_id" =' in q["sql"]]), len(
            [q for q in ctx.captured_queries if "harness_machinesample" in q["sql"]])

    _repo_turn(two, "turn")
    one = count()
    _third(two)
    for i in range(3):
        _turn(None, f"more{i}", project=REPO, workspace=two["org"]["ws"])
    assert count() == one == (1, 1)


# ---- said --------------------------------------------------------------------------------------

def test_the_fleets_page_and_the_machines_page_say_so(two, client):
    assert {m["instance_id"]: m["low_disk"] for m in fleet_replacements.machines_out(two["fleet"])} == {
        two["low"].instance_id: True, two["other"].instance_id: False}
    client.force_login(two["org"]["user"])
    res = client.get("/api/harness/machines/")
    assert res.status_code == 200, res.content
    assert {m["key"]: m["low_disk"] for m in res.json()["machines"]} == {
        two["low"].instance_id: True, two["other"].instance_id: False}


def test_a_chat_that_lives_on_it_is_promised_no_other_machine(two):
    chat = _chat(two)
    RunnerBinding.objects.create(session=chat, runner=two["low"])
    said = waiting.explain(_turn(None, "chat", chat_session=chat, age_seconds=1))
    assert two["low"].name in said and "disk" not in said and "leave" not in said
