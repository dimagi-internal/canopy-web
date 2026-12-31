"""Which machine of a fleet takes work, and when the fleet grows and shrinks: by the room each
machine measured (`capacity.Room`), never by a fixed order or a count of turns."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session, SessionHandoff
from apps.harness import capacity, claim, fleet_admins, fleet_minutes, fleets, ledger, routing_orders
from apps.harness.models import (
    MachineSample,
    Runner,
    RunnerAssignment,
    RunnerFleet,
    RunnerFleetMinute,
    RunnerLeave,
    Turn,
)
from apps.harness.models import RunnerFleetReplacement as Row
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.runner_fleets import CURRENT_SHA, STALE_SHA, approved_fleet, fake_aws
from tests.fixtures.runner_fleets import member as _member
from tests.fixtures.runner_fleets import turn as _turn
from tests.fixtures.runner_fleets import waiting_chat as _waiting_chat
from tests.fixtures.runner_invitations import make_org

pytestmark = pytest.mark.django_db
User = get_user_model()
I1, I2 = "i-0123456789abcdef0", "i-0fedcba9876543210"
I3 = "i-0cccccccccccccccc"
GB = 1024


def _says(runner, *, free=13 * GB, cpu=0.0, why="", turns_mb=0, ago=0):
    MachineSample.objects.filter(runner=runner).delete()
    MachineSample.objects.create(
        runner=runner, at=timezone.now() - dt.timedelta(seconds=ago), turn_cap=30, not_claiming=why, cpus=4,
        mem_total_mb=16 * GB, mem_available_mb=free, cpu_wait_pct=cpu, cpu_pct=min(100, cpu), turns_mb=turns_mb)


def _busy(world, runner, n=1, *, minutes=5):
    at = timezone.now() - dt.timedelta(minutes=minutes)
    for i in range(n):
        _turn(world["agent"], f"busy-{runner.pk}-{minutes}-{i}", status=Turn.RUNNING, claimed_by=runner, claimed_at=at)


aws = pytest.fixture(fake_aws)


@pytest.fixture
def world(aws):
    org = make_org()
    fleet = approved_fleet(org)
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=org["ws"], owner=org["user"])
    aws.add(I1)
    one = _member(fleet, I1)
    RunnerAssignment.objects.create(agent=agent, runner=one, rank=0)
    return {"fleet": fleet, "agent": agent, "one": one, "org": org}


@pytest.fixture
def two(world, aws):
    """Two machines of one fleet, listed at one rank as `sync_routing` lists them, both empty."""
    aws.add(I2)
    aws.desired = 2
    second = _member(world["fleet"], I2)
    RunnerAssignment.objects.create(agent=world["agent"], runner=second, rank=0)
    _says(world["one"])
    _says(second)
    first, last = sorted((world["one"], second), key=lambda r: r.name)
    return {**world, "first": first, "last": last}


def _takes(world, runner, key="new", **kw):
    turn = Turn.objects.filter(idempotency_key=key).first() or _turn(world["agent"], key, **kw)
    got = claim.claim_next_turn(Runner.objects.get(pk=runner.pk))
    return got is not None and got.pk == turn.pk


# ---- who takes the next turn ----------------------------------------------------------

@pytest.mark.parametrize("load", [{"free": 3 * GB}, {"cpu": 80.0}])
@pytest.mark.parametrize(("strained", "other"), [("first", "last"), ("last", "first")])
def test_a_machine_without_room_leaves_new_work_to_one_with_room(two, load, strained, other):
    _says(two[strained], **load)
    assert not _takes(two, two[strained])
    assert _takes(two, two[other])


def test_a_full_machine_holds_no_turn_back(two):
    _says(two["first"], why="memory")
    assert _takes(two, two["last"])


def test_light_work_gathers_on_one_machine_and_spills_at_one_turn_per_processor(two):
    _busy(two, two["first"], 3)
    assert not _takes(two, two["last"]) and _takes(two, two["first"])
    _busy(two, two["first"], 1, minutes=6)
    assert not _takes(two, two["first"], "next") and _takes(two, two["last"], "next")


def test_a_burst_since_the_last_sample_counts(two):
    """The sample says 9 GB free; four turns claimed since are taken to hold 1 GB each."""
    _says(two["first"], free=9 * GB, ago=50)
    _busy(two, two["first"], 4, minutes=0.1)
    room = capacity.rooms([two["first"]])[two["first"].pk]
    assert room.free_mb == 5 * GB and not room.has


def test_every_runner_of_a_machine_counts(two):
    """Another organisation's runner on the same machine fills the same memory."""
    neighbour = Runner.objects.create(name="other-tree", kind=Runner.CLOUD, host="h", status=Runner.ONLINE,
                                      owner=two["first"].owner, instance_id=two["first"].instance_id)
    _busy(two, neighbour, 2)
    assert capacity.rooms([two["first"]])[two["first"].pk].turns == 2


def test_the_machine_that_should_take_a_turn_has_ten_seconds_to(two):
    assert not _takes(two, two["last"], age_seconds=5)
    Turn.objects.filter(idempotency_key="new").update(created_at=timezone.now() - dt.timedelta(seconds=11))
    assert _takes(two, two["last"])


def _aged(seconds, key="new"):
    Turn.objects.filter(idempotency_key=key).update(created_at=timezone.now() - dt.timedelta(seconds=seconds))


@pytest.mark.parametrize("age", [30, 170])
def test_a_machine_badly_short_of_processors_leaves_a_new_turn_to_one_with_room(two, age):
    """Past the ten seconds, and past the cascade's minute, but never for good."""
    _says(two["first"], cpu=95.0)
    assert not _takes(two, two["first"], age_seconds=age)
    _aged(routing_orders.STARVED_HOLD_SECONDS + 1)
    assert _takes(two, two["first"])


@pytest.mark.parametrize("other", ["busy", "full", "silent", "offline", "paused"])
def test_a_starved_machine_takes_the_turn_when_no_other_can(two, other):
    _says(two["first"], cpu=95.0)
    last = two["last"]
    if other == "silent":
        MachineSample.objects.filter(runner=last).delete()
    elif other in ("offline", "paused"):
        Runner.objects.filter(pk=last.pk).update(
            **({"paused": True} if other == "paused" else
               {"status": Runner.DISCONNECTED, "last_heartbeat_at": timezone.now() - dt.timedelta(hours=1)}))
    else:
        _says(last, **({"why": "memory"} if other == "full" else {"cpu": 70.0}))
    assert _takes(two, two["first"], age_seconds=11)


def test_a_starved_machine_holds_a_new_turn_for_one_that_is_starting(two):
    _says(two["first"], cpu=95.0)
    MachineSample.objects.filter(runner=two["last"]).delete()
    Runner.objects.filter(pk=two["last"].pk).update(power=Runner.POWER_WAKING)
    assert not _takes(two, two["first"], age_seconds=61)
    _aged(routing_orders.STARVED_HOLD_SECONDS + 1)
    assert _takes(two, two["first"])


def test_a_starved_machine_still_takes_what_is_pinned_to_it(two):
    _says(two["first"], cpu=95.0)
    assert _takes(two, two["first"], pinned_runner=two["first"])


def test_a_turn_held_off_a_starved_machine_says_why_it_waits(two):
    from apps.harness import waiting

    now = timezone.now()
    Runner.objects.filter(pk=two["first"].pk).update(last_claim_poll_at=now, last_heartbeat_at=now)
    turn = _turn(two["agent"], "new")

    def said():
        return waiting._runner_phrase(Runner.objects.get(pk=two["first"].pk), turn, timezone.now())

    assert "short of processors" not in said()
    _says(two["first"], cpu=95.0)
    assert "very short of processors" in said() and "then takes it itself" in said()


def test_a_claim_records_the_room_every_machine_had(two):
    assert _takes(two, two["first"])
    event = Turn.objects.get(idempotency_key="new").events.filter(kind="status").order_by("-seq").first()
    assert {m["runner"]: m["room"] for m in event.payload["machines"]} == {two["first"].name: True, two["last"].name: True}


def test_a_current_machine_that_is_full_does_not_keep_work_from_one_behind(two, settings):
    settings.RUNNER_CLOUD_CODE_SHA = CURRENT_SHA
    Runner.objects.filter(pk=two["first"].pk).update(code_sha=CURRENT_SHA)
    Runner.objects.filter(pk=two["last"].pk).update(code_sha=STALE_SHA)
    assert not _takes(two, two["last"])
    _says(two["first"], why="memory")
    assert _takes(two, two["last"])


# ---- growing --------------------------------------------------------------------------

def test_the_fleet_grows_before_anyone_waits_when_no_machine_has_room(two, aws):
    _busy(two, two["first"])
    _busy(two, two["last"])
    _says(two["first"], free=4 * GB)
    fleets.tick()
    assert aws.calls == []  # the other has room
    _says(two["last"], free=5 * GB)
    fleets.tick()
    assert aws.calls == [("desired", 3)]
    minute = RunnerFleetMinute.objects.first()
    assert (minute.decision, minute.with_room) == ("grow", 0) and "no machine had room" in minute.why
    # The new one is busy setting itself up: that is no reason for another yet.
    aws.add(I3)
    _says(_member(two["fleet"], I3), free=3 * GB)
    RunnerFleet.objects.update(max_members=4)
    fleets.tick()
    assert aws.calls == [("desired", 3)]
    RunnerFleetMinute.objects.update(at=timezone.now() - dt.timedelta(minutes=6))
    fleets.tick()
    assert aws.calls[-1] == ("desired", 4)


def _busy_minutes(two, minutes, **machine):
    now = timezone.now()
    for m in range(minutes, 0, -1):
        RunnerFleetMinute.objects.create(fleet=two["fleet"], at=now - dt.timedelta(minutes=m), machines=[
            {"machine": I1, "known": True, "room": False}, {"machine": I2, "known": True, "room": False, **machine}])


@pytest.mark.parametrize(("minutes", "second", "grows"), [
    (0, {}, False), (2, {}, False), (4, {}, True), (4, {"room": True}, False),
    (4, {"room": True, "emptying": True}, True)])
def test_busy_processors_grow_the_fleet_only_once_that_has_lasted(two, aws, minutes, second, grows):
    """A minute's burst is over before a new machine is up. Memory that ran out does not wait."""
    _busy(two, two["first"], 2)
    _busy(two, two["last"])
    _busy_minutes(two, minutes, **second)
    _says(two["first"], cpu=70.0)
    _says(two["last"], cpu=70.0)
    fleets.tick()
    assert (aws.calls == [("desired", 3)]) is grows
    if not minutes:
        assert "for a moment" in RunnerFleetMinute.objects.get().why


def test_a_machine_busy_with_one_turn_or_its_own_upkeep_starts_no_other(two, aws):
    """Another machine could not take any of that work."""
    _busy(two, two["first"])
    _busy_minutes(two, 5)
    for r in (two["first"], two["last"]):
        _says(r, cpu=90.0)
    fleets.tick()
    assert aws.calls == []


@pytest.mark.parametrize(("free", "minutes", "grows"), [
    (13 * GB, 0, False),   # a burst: the next sample says what it really holds
    (13 * GB, 4, True),    # sample after sample, still none
    (5 * GB, 0, True)])    # and memory measured short waits for nothing
def test_turns_just_claimed_start_a_machine_only_when_the_shortage_lasts(two, aws, free, minutes, grows):
    for r in (two["first"], two["last"]):
        _busy(two, r, 9, minutes=0)
        _says(r, free=free, ago=30)
    _busy_minutes(two, minutes)
    fleets.tick()
    assert (aws.calls == [("desired", 3)]) is grows
    if not grows:
        assert "just claimed" in RunnerFleetMinute.objects.first().why


def test_one_machine_at_a_time_is_started_for_room(two, aws):
    _says(two["first"], free=4 * GB)
    _says(two["last"], free=4 * GB)
    aws.add(I3, lifecycle="Pending")
    aws.desired = 3
    fleets.tick()
    assert aws.calls == []


def test_a_machine_that_has_said_nothing_yet_is_not_taken_for_full(two, aws):
    _says(two["first"], free=4 * GB)
    MachineSample.objects.filter(runner=two["last"]).delete()
    fleets.tick()
    assert aws.calls == []


def test_a_chat_stuck_on_a_full_machine_moves_and_buys_nothing(two, aws):
    _says(two["one"], why="memory")
    _waiting_chat(two, age=90)
    fleets.tick()
    assert aws.calls == []


# ---- shrinking ------------------------------------------------------------------------

def test_many_light_turns_do_not_keep_a_machine(two, aws):
    """What they hold decides, not how many they are."""
    _busy(two, two["first"], 6)
    _busy(two, two["last"], 3)
    _spare_for(two["fleet"], 11)
    fleets.tick()
    assert RunnerLeave.objects.get().runner_id == two["last"].pk


@pytest.mark.parametrize(("load", "said"), [({"cpu": 30.0}, "processors"), ({"free": 7 * GB, "turns_mb": 6 * GB}, "memory")])
def test_a_minute_says_why_no_machine_goes(two, aws, load, said):
    _busy(two, two["first"])
    _busy(two, two["last"])
    _says(two["first"], **load)
    _says(two["last"], **load)
    fleets.tick()
    minute = RunnerFleetMinute.objects.get()
    assert not minute.spare and said in minute.why
    now = timezone.now()
    out = fleet_minutes.report(two["fleet"], now - dt.timedelta(hours=1), now)
    assert out["holds"] == [{"why": minute.why, "share": 1.0}]


def _spare_for(fleet, minutes, *, hole=False):
    now = timezone.now()
    for m in range(minutes, 0, -1):
        if not (hole and 3 <= m <= 8):
            RunnerFleetMinute.objects.create(fleet=fleet, at=now - dt.timedelta(minutes=m), spare=True)


def test_a_machine_another_could_stand_in_for_goes_though_it_is_never_idle(two, aws):
    _busy(two, two["first"], 2)
    _busy(two, two["last"], 1)
    fleets.tick()
    assert not RunnerLeave.objects.exists() and RunnerFleetMinute.objects.get().spare
    RunnerFleetMinute.objects.all().delete()
    _spare_for(two["fleet"], 11)
    fleets.tick()
    leave = RunnerLeave.objects.get()
    assert leave.runner_id == two["last"].pk  # the one running least
    assert leave.time_limit_minutes is None  # and what it runs is never stopped for it


@pytest.mark.parametrize("why", ["not_long_enough", "a_hole", "needed"])
def test_a_machine_stays_while(two, aws, why):
    _busy(two, two["first"], 2)
    _busy(two, two["last"], 1)
    _spare_for(two["fleet"], 5 if why == "not_long_enough" else 12, hole=why == "a_hole")
    if why == "needed":
        _says(two["first"], free=7 * GB)
        _says(two["last"], free=9 * GB, turns_mb=4 * GB)
        MachineSample.objects.filter(runner=two["first"]).update(turns_mb=6 * GB)
    fleets.tick()
    assert not RunnerLeave.objects.exists()


@pytest.mark.parametrize("elsewhere", ["a_stuck_chat", "kept_work", "behind"])
def test_trouble_on_one_machine_does_not_keep_an_idle_one(two, aws, settings, elsewhere):
    one, idle = two["one"], next(r for r in (two["first"], two["last"]) if r.pk != two["one"].pk)
    _busy(two, one, 1, minutes=0)
    if elsewhere == "a_stuck_chat":
        aws.add(I3)
        aws.desired = 3
        _says(_member(two["fleet"], I3))
        _says(one, why="memory")
        _waiting_chat(two, age=90)
    elif elsewhere == "kept_work":
        session = Session.objects.create(workspace=two["org"]["ws"], created_by=two["org"]["user"], agent=two["agent"])
        SessionHandoff.objects.create(session=session, source_runner=one, target_runner=idle, source_session_key="k",
                                      close_status=SessionHandoff.KEPT, settled_at=timezone.now())
    else:
        settings.RUNNER_CLOUD_CODE_SHA = CURRENT_SHA
        Runner.objects.update(code_sha=CURRENT_SHA)
        Runner.objects.filter(pk=one.pk).update(code_sha=STALE_SHA)
    fleets.tick()
    assert RunnerLeave.objects.exists() and not RunnerLeave.objects.filter(runner=one).exists()


def test_a_due_machine_is_replaced_at_the_most_allowed_once_another_can_stand_in(two, aws):
    RunnerFleet.objects.update(max_members=2, rotate_after_hours=24)
    Runner.objects.filter(pk=two["first"].pk).update(paired_at=timezone.now() - dt.timedelta(hours=30))
    _busy(two, two["first"], 1)
    _busy(two, two["last"], 1)
    fleets.tick()
    row = Row.objects.get()
    assert (row.instance_id, row.status, row.reason) == (two["first"].instance_id, Row.DRAINING, Row.AGE)


def test_an_unneeded_machine_with_something_that_cannot_move_works_again(two, aws, monkeypatch):
    row = Row.objects.create(fleet=two["fleet"], instance_id=two["last"].instance_id, reason=Row.IDLE,
                             status=Row.DRAINING, replacement_instance_id=two["first"].instance_id,
                             problem="1 session cannot move. The machine is kept until that is settled",
                             problems=[{"at": "x", "problem": "1 session cannot move"}],
                             problem_since=timezone.now() - dt.timedelta(minutes=11), leaves=[str(two["last"].pk)])
    RunnerLeave.objects.create(runner=two["last"], to_runner=two["first"], started_by=two["org"]["user"])
    monkeypatch.setattr("apps.harness.fleet_replacements._standing", lambda *a: {"note": "", "problem": row.problem})
    _busy(two, two["last"], 1)
    fleets.tick()
    row.refresh_from_db()
    assert row.status == Row.CANCELLED and not RunnerLeave.objects.exists()
    _spare_for(two["fleet"], 12)
    fleets.tick()  # and it is not tried again at once: the other one goes instead
    assert not RunnerLeave.objects.filter(runner=two["last"]).exists()


# ---- the record and the report ---------------------------------------------------------

def test_one_minute_is_written_down_a_minute(two, aws):
    _busy(two, two["first"])
    _busy(two, two["last"])
    fleets.tick()
    fleets.tick()
    assert RunnerFleetMinute.objects.count() == 1
    minute = RunnerFleetMinute.objects.get()
    assert (minute.in_service, minute.with_room, len(minute.machines)) == (2, 2, 2) and minute.why


def test_the_report_replays_the_work_on_other_shapes(two, aws):
    now = timezone.now()
    for m in range(30):
        at = now - dt.timedelta(minutes=m + 1)
        MachineSample.objects.create(runner=two["first"], at=at, mem_total_mb=16 * GB, mem_available_mb=14 * GB,
                                     cpu_pct=1, cpus=4, turns=0)
        MachineSample.objects.create(runner=two["last"], at=at, mem_total_mb=16 * GB, mem_available_mb=8 * GB,
                                     cpu_pct=100, cpus=4, turns=8)
    Turn.objects.create(agent=two["agent"], origin=Turn.ORIGIN_API, idempotency_key="t", status=Turn.DONE,
                        claimed_by=two["last"], claimed_at=now, memory_use={"peak_mb": 900, "cpu_seconds": 40})
    fleets.tick()
    out = fleet_minutes.report(two["fleet"], now - dt.timedelta(hours=1), now + dt.timedelta(minutes=1))
    small, _, big, _ = out["shapes"]
    assert small["machines"]["median"] == 2 and small["limited_by_processor"] > 0.9
    assert big["machines"]["median"] == 1
    assert out["turn_peak_mb"]["median"] == 900 and out["turn_cpu_seconds"]["most"] == 40
    assert out["machines"]["most"] == 2 and out["minutes"] == 1


def _report(world):
    now = timezone.now()
    return fleet_minutes.report(world["fleet"], now - dt.timedelta(hours=2), now + dt.timedelta(minutes=1))


def test_the_report_says_why_runs_started_late(two):
    """More machines help only the runs no machine could take, so those are counted apart."""
    now = timezone.now()

    def ran(key, sent, began, ended=None, **kw):
        t = _turn(None if "chat_session" in kw else two["agent"], key, status=Turn.DONE, claimed_by=two["first"], **kw)
        ago = {k: v and now - dt.timedelta(minutes=v) for k, v in
               {"created_at": sent, "claimed_at": began, "finished_at": ended}.items()}
        Turn.objects.filter(pk=t.pk).update(**ago)

    chat = Session.objects.create(workspace=two["org"]["ws"], created_by=two["org"]["user"], agent=two["agent"])
    ran("first", 60, 60, 40, chat_session=chat)
    ran("behind-it", 55, 40, 39, chat_session=chat)
    ran("on-time", 30, 30, 29, chat_session=chat)
    ran("just-ending", 100, 90, 88, chat_session=chat)  # the one before it ended moments after: not why
    ran("just-ended", 105, 105, 99.8, chat_session=chat)
    sent = Session.objects.create(workspace=two["org"]["ws"], created_by=two["org"]["user"], agent=two["agent"])
    ran("scheduled", 80, 80, 70, canopy_session=sent)
    ran("behind-scheduled", 78, 70, 69, chat_session=sent)
    RunnerFleetMinute.objects.create(fleet=two["fleet"], at=now - dt.timedelta(minutes=19), starving=1)
    ran("no-machine", 20, 15, 10)
    ran("unexplained", 9, 6, 5)
    late = _report(two)["late_starts"]
    longest = late.pop("longest")
    assert late == {"runs": 5, "own_chat_busy": 2, "no_machine": 1, "other": 2, "longest_no_machine_s": 300}
    assert [(w["waited_s"], w["why"]) for w in longest] == [
        (900, "own_chat_busy"), (600, "other"), (480, "own_chat_busy"), (300, "no_machine"), (180, "other")]


def test_the_longest_waits_name_their_run_to_whoever_may_open_it(two, client):
    """Or a long wait in the report can be explained by nobody."""
    now = timezone.now()
    chat = Session.objects.create(workspace=two["org"]["ws"], created_by=two["org"]["user"], agent=two["agent"])
    waited = _turn(None, "waited", status=Turn.DONE, claimed_by=two["first"], chat_session=chat)
    Turn.objects.filter(pk=waited.pk).update(created_at=now - dt.timedelta(minutes=97), claimed_at=now)
    ledger.append_events(waited, [{"kind": "waiting", "payload": {"why": "It waits for the first thing."}},
                                  {"kind": "waiting", "payload": {"why": "It waits for the move."}},
                                  {"kind": "waiting", "payload": {"runner": "a", "skipped": "busy"}}])
    admin = User.objects.create_user(username="keeper", email="keeper@example.org")
    WorkspaceMembership.objects.create(workspace=two["org"]["ws"], user=admin, role=WorkspaceMembership.EDITOR)
    fleet_admins.grant(two["fleet"], admin, by=two["org"]["user"])
    url = f"/api/harness/runner-fleets/{two['fleet'].pk}/report"

    def longest(user):
        client.force_login(user)
        return client.get(url).json()["late_starts"]["longest"]

    (theirs,) = longest(two["org"]["user"])
    assert theirs["turn_id"] == str(waited.pk) and theirs["waited_s"] == 97 * 60 and not theirs["withheld"]
    assert theirs["said"] == "It waits for the move." and theirs["sent_at"]
    (hidden,) = longest(admin)
    assert hidden == {"turn_id": None, "sent_at": None, "waited_s": 97 * 60, "why": "other", "said": "", "withheld": True}


def test_the_report_counts_machines_that_came_and_went_unused(two):
    now = timezone.now()
    for instance in (I2, I3):
        Row.objects.create(fleet=two["fleet"], instance_id=instance, reason=Row.IDLE, status=Row.DONE, ended_at=now)
    Row.objects.create(fleet=two["fleet"], instance_id=I1, reason=Row.AGE, status=Row.DONE, ended_at=now)
    _turn(two["agent"], "t", status=Turn.DONE, claimed_by=two["last"], claimed_at=now)
    assert _report(two)["added"] == {"removed": 2, "never_used": 1}


def test_the_report_says_how_full_the_disks_got(two):
    assert _report(two)["disk"] == {"fullest": None, "machines": 0, "nearly_full": 0}
    for runner, free in ((two["first"], 50), (two["first"], 10), (two["last"], 60)):
        MachineSample.objects.create(runner=runner, at=timezone.now() - dt.timedelta(minutes=free),
                                     disk_total_mb=100, disk_free_mb=free)
    assert _report(two)["disk"] == {"fullest": 0.9, "machines": 2, "nearly_full": 1}


def test_the_report_says_since_when_it_holds_and_what_it_leaves_out(two):
    """A month asked of a fleet recorded for a week is a week, and memory it ran out of may be long fixed."""
    out = _report(two)
    assert (out["recorded_since"], out["last_oom_at"], out["changes_total"]) == (None, None, 0)
    first, killed = (timezone.now() - dt.timedelta(minutes=m) for m in (50, 40))
    RunnerFleetMinute.objects.bulk_create([RunnerFleetMinute(
        fleet=two["fleet"], at=first + dt.timedelta(seconds=i), did=["x"]) for i in range(201)])
    for at, kills in ((killed, 1), (timezone.now(), 0)):
        MachineSample.objects.create(runner=two["first"], at=at, oom_kills=kills)
    out = _report(two)
    assert (out["recorded_since"], out["last_oom_at"], out["changes_total"]) == (first, killed, 201)
    assert len(out["changes"]) == 200


def test_only_the_fleets_owner_reads_its_report(two, client):
    url = f"/api/harness/runner-fleets/{two['fleet'].pk}/report"
    assert client.get(url).status_code == 401
    client.force_login(two["org"]["user"])
    res = client.get(url)
    assert res.status_code == 200 and res.json()["minutes"] == 0
    stranger = User.objects.create_user(username="stranger", email="stranger@example.org")
    client.force_login(stranger)
    assert client.get(url).status_code == 404


def test_old_minutes_are_pruned(two):
    RunnerFleetMinute.objects.create(fleet=two["fleet"], at=timezone.now() - dt.timedelta(days=181))
    assert fleet_minutes.prune() == 1
