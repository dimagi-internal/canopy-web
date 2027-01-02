"""Replacing a fleet's machines (`apps/harness/fleet_replacements.py`): a used machine is
emptied and deleted, never stopped and kept.

The rules these hold:
- a clean machine is ready for EVERY tree the old one serves before anything moves, and one
  that never gets ready leaves the old one working, as a problem;
- each runner leaves for the same tree's runner on the new machine, under the fleet's limit;
- nothing is deleted while any session, run or handoff is still on the machine;
- AWS can only ever remove the emptied machine;
- one machine at a time, within the fleet's bounds; off by default;
- how each one went is kept after the machine, its runners and their leaves are gone.
"""
from __future__ import annotations

import datetime as dt
import threading

import pytest
from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, Vault, VaultKeyWrap
from apps.attention import alerts
from apps.attention.models import Alert
from apps.canopy_sessions import handoff, runner_leave
from apps.canopy_sessions.models import HandoffArchive, RunnerBinding, Session, SessionHandoff
from apps.events.models import Activity
from apps.harness import fleet_replacements, fleets
from apps.harness.alerts import runner_fleet as alert
from apps.harness.models import (
    FleetHold,
    Runner,
    RunnerAccountList,
    RunnerAssignment,
    RunnerDeviceKey,
    RunnerFleet,
    RunnerFleetReplacement,
    RunnerFleetTree,
    RunnerLeave,
    Turn,
)
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.realtime import group_messages
from tests.fixtures.repair_agent import looks_into_failures
from tests.fixtures.runner_fleets import FLEETS, GROUP, ROLE, fake_aws

pytestmark = [pytest.mark.django_db]

OLD, NEW, THIRD = "i-0aaaaaaaaaaaaaaa0", "i-0bbbbbbbbbbbbbbb0", "i-0ccccccccccccccc0"
Row = RunnerFleetReplacement

aws = pytest.fixture(fake_aws)


class World:
    """A fleet of two trees (dimagi's own, marshellis's) owned by one person who runs both,
    with one machine in service and an agent of each tree."""

    def __init__(self, aws):
        self.aws = aws
        self.jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
        self.ws, self.m = (Workspace.objects.create(slug=s, display_name=s, created_by=self.jj)
                           for s in ("dimagi", "marshellis"))
        for w in (self.ws, self.m):
            WorkspaceMembership.objects.create(user=self.jj, workspace=w, role=WorkspaceMembership.OWNER)
        self.set = RunnerAccountList.objects.create(name="s", workspace=self.ws, owner=self.jj)
        self.fleet = RunnerFleet.objects.create(
            name="dimagi", workspace=self.ws, owner=self.jj, role_arn=ROLE, role_jkt="r", region="us-east-1",
            group_name=GROUP, min_members=1, max_members=3, member_turns=2, account_list=self.set,
            status=RunnerFleet.ACTIVE)
        self.tree = RunnerFleetTree.objects.create(
            fleet=self.fleet, workspace=self.m, owner=self.jj, requested_by=self.jj, account_list=self.set,
            status=RunnerFleetTree.ACTIVE)
        self.old = self.machine(OLD, joined=dt.timedelta(hours=30))
        self.echo = Agent.objects.create(slug="echo", name="Echo", workspace=self.ws, owner=self.jj)
        RunnerAssignment.objects.create(agent=self.echo, runner=self.old[0], rank=0)
        self.c = Client()
        self.c.force_login(self.jj)

    def runner(self, iid, tree=None, *, joined=dt.timedelta()):
        now = timezone.now()
        r = Runner.objects.create(
            name=fleets.tree_member_name(self.fleet, iid, tree) if tree else fleets.member_name(self.fleet, iid),
            kind=Runner.CLOUD, owner=self.jj, workspace=self.m if tree else self.ws, fleet=self.fleet,
            fleet_tree=tree, instance_id=iid, account_list=self.set, power_changed_at=now,
            status=Runner.ONLINE, last_heartbeat_at=now, capabilities={"sessions": True})
        Runner.objects.filter(pk=r.pk).update(paired_at=now - joined)
        return r

    def machine(self, iid, **kw):
        self.aws.add(iid)
        return [self.runner(iid, **kw), self.runner(iid, self.tree, **kw)]

    def session(self, runner, key="s1", *, running=False):
        s = Session.objects.create(workspace=runner.workspace, title=key, created_by=self.jj)
        RunnerBinding.objects.create(session=s, runner=runner, session_key=key, host="h",
                                     transcript_id="t" + key, thread_key=str(s.pk))
        turn = Turn.objects.create(chat_session=s, workspace=runner.workspace, idempotency_key=key, prompt="hi",
                                   origin=Turn.ORIGIN_CANOPY_WEB_CHAT, enqueued_by=self.jj, status=Turn.RUNNING,
                                   claimed_by=runner, claimed_at=timezone.now()) if running else None
        return s, turn

    def ask(self, iid=OLD, code=200):
        r = self.c.post(f"{FLEETS}{self.fleet.pk}/machines/{iid}/replace")
        assert r.status_code == code, r.content
        return r.json()

    def put(self, **body):
        r = self.c.put(f"{FLEETS}{self.fleet.pk}/rotation", data=body, content_type="application/json")
        assert r.status_code == 200, r.content
        self.fleet.refresh_from_db()
        return r.json()

    def row(self, iid=OLD):
        return Row.objects.filter(fleet=self.fleet, instance_id=iid).latest("created_at")

    def tick(self, later=dt.timedelta()):
        runner_leave.tick()
        return fleets.tick(timezone.now() + later)

    def starting(self):
        """Asked for, and the group asked for one more."""
        self.ask()
        self.tick()
        assert self.row().status == Row.STARTING and self.aws.calls == [("desired", 2)]

    def hand_over(self):
        """The boxes pack, restore and close what moved, and the transfer turns end."""
        SessionHandoff.objects.update(settled_at=timezone.now(), close_status=SessionHandoff.CLOSED)


@pytest.fixture
def w(aws):
    return World(aws)


# ---- the whole of it ------------------------------------------------------------------------

def test_a_machine_is_replaced_emptied_and_deleted_and_the_record_is_kept(
        w, aws, django_capture_on_commit_callbacks):
    idle, _ = w.session(w.old[1], "idle")
    busy, run = w.session(w.old[0], "busy", running=True)
    w.starting()
    w.tick()
    assert w.row().note.startswith("a clean machine is starting") and not RunnerLeave.objects.exists()

    new = w.machine(NEW)
    w.tick()
    row = w.row()
    assert row.status == Row.DRAINING and row.replacement_instance_id == NEW and row.ready_at
    leaves = {x.runner_id: x for x in RunnerLeave.objects.all()}
    assert {r: x.to_runner_id for r, x in leaves.items()} == {a.pk: b.pk for a, b in zip(w.old, new, strict=True)}
    assert {x.time_limit_minutes for x in leaves.values()} == {30}

    w.tick()
    assert RunnerBinding.objects.get(session=idle).runner_id == new[1].pk
    assert RunnerBinding.objects.get(session=busy).runner_id == w.old[0].pk
    out = w.c.get(f"{FLEETS}{w.fleet.pk}/replacements").json()[0]
    assert {r["workspace"]: r["remaining"] for r in out["runners"]} == {"dimagi": 1, "marshellis": 0}
    assert w.row().status == Row.DRAINING and ("desired", 1) not in aws.calls

    # The run outlives its limit: stopped, moved, carried on.
    RunnerLeave.objects.update(deadline=timezone.now() - dt.timedelta(seconds=1))
    w.tick()
    from apps.harness import services
    with django_capture_on_commit_callbacks(execute=True):
        services.finish_turn(run, status=Turn.CANCELLED, result_note="stopped")
    assert RunnerBinding.objects.get(session=busy).runner_id == new[0].pk
    w.tick()
    assert w.row().status == Row.DRAINING, "the old machine still owes the handoffs"
    w.hand_over()
    w.tick()
    assert aws.calls[1:] == [("protect", OLD, False), ("desired", 1)]
    assert w.row().status == Row.DELETING
    w.tick()
    assert ("protect", OLD, True) not in aws.calls, "its protection stays off until AWS acts"

    assert aws.settle() == [OLD]
    w.tick()
    row = w.row()
    assert row.status == Row.DONE and row.ended_at
    assert {Runner.objects.get(pk=r.pk).status for r in w.old} == {Runner.RETIRED}
    assert not RunnerLeave.objects.exists()
    out = w.c.get(f"{FLEETS}{w.fleet.pk}/replacements").json()[0]
    assert (out["reason"], out["status"], out["asked_by_email"]) == ("asked", "done", "jj@dimagi.com")
    assert (out["moved"], out["stopped"], out["refused"]) == (2, 1, 0) and out["ready_after_s"] is not None
    assert {(x["title"], x["outcome"], x["ended"]) for x in out["sessions"]} == {
        ("idle", "moved", "finished"), ("busy", "moved", "stopped")}
    assert Activity.objects.get(kind="runner.fleet.replaced").meta["moved"] == 2
    # Nothing else goes: the fleet is at its minimum.
    w.tick(dt.timedelta(hours=2))
    assert aws.calls[3:] == []


# ---- ready for every tree --------------------------------------------------------------------

def test_the_old_machine_works_on_until_the_new_one_is_ready_for_every_tree(w, aws):
    w.starting()
    aws.add(NEW)
    home = w.runner(NEW)
    w.tick()
    assert "its runner for marshellis has not joined" in w.row().note
    other = w.runner(NEW, w.tree)
    Runner.objects.filter(pk=other.pk).update(ready=False, ready_note="no Claude login")
    w.tick()
    assert "not ready: no Claude login" in w.row().note and not RunnerLeave.objects.exists()

    # Never ready: a problem, with the old one untouched and nothing more asked for.
    w.tick(fleet_replacements.READY_WITHIN)
    row = w.row()
    assert row.status == Row.STARTING and f"{OLD} works on" in row.problem
    assert not RunnerLeave.objects.exists() and aws.calls == [("desired", 2)]
    assert row.problems[0]["problem"] == row.problem
    raised = alert.reconcile(timezone.now() + fleet_replacements.READY_WITHIN + alert.STUCK_AFTER)
    assert len(raised) == 1

    Runner.objects.filter(pk=other.pk).update(ready=True, ready_note="")
    w.tick()
    assert w.row().status == Row.DRAINING and w.row().problem == ""
    assert RunnerLeave.objects.get(runner=w.old[0]).to_runner_id == home.pk
    assert len(w.row().problems) == 1, "the problem it had is kept"


@pytest.mark.parametrize("steward", [True, False])
def test_the_steward_agent_has_the_alert_first_and_the_owner_only_when_there_is_none(w, aws, steward):
    """Most are a fault in canopy, which an agent can fix: the owner was mailed about each one."""
    agent = None
    if steward:
        login = User.objects.create_user("steward", "steward@dimagi-ai.com", "pw")
        WorkspaceMembership.objects.create(workspace=w.ws, user=login, role="editor")
        agent = looks_into_failures(Agent.objects.create(slug="steward", name="Steward", email=login.email,
                                                         workspace=w.ws, owner=w.jj, user=login))
    w.starting()
    Row.objects.update(problem="AWS refused to delete it", problem_since=timezone.now() - dt.timedelta(hours=1))
    for _ in range(2):   # the next tick leaves it where it is
        now = timezone.now()
        alerts.apply_reconcile(alert.KIND, alert.reconcile(now), now)
    a = Alert.objects.get(kind=alert.KIND)
    assert (a.handler_agent, a.handler_user) == ((agent, None) if steward else (None, w.jj))
    if steward:
        alerts.hand_off(a, ask="May the old copy go?", by=agent.user)
        a.refresh_from_db()
        assert a.handler_user == w.jj, "what needs a person goes to the fleet's owner"


def test_a_new_machine_without_the_vault_key_is_not_ready(w):
    vault = Vault.objects.create(workspace=w.ws, kind=Vault.WORKSPACE, name="v", kv=1)
    w.fleet.vault_wraps = {str(vault.pk): {"kv": 1, "wrap": {"ct": "x"}}}
    w.fleet.save(update_fields=["vault_wraps"])
    new = w.machine(NEW)
    old = list(Runner.objects.filter(instance_id=OLD))
    assert "no copy of its vault key" in fleet_replacements.not_ready(old, list(Runner.objects.filter(instance_id=NEW)))
    key = RunnerDeviceKey.objects.create(runner=new[0], kind=RunnerDeviceKey.SOFTWARE, jkt="k",
                                         status=RunnerDeviceKey.ACTIVE)
    VaultKeyWrap.objects.create(vault=vault, kv=1, kind=VaultKeyWrap.DEVICE, device_key=key, wrap={"ct": "x"})
    assert fleet_replacements.not_ready(old, list(Runner.objects.filter(instance_id=NEW))) == ""


CURRENT, STALE = "27f42ba53" + "0" * 31, "2ac4a0018" + "0" * 31


doorbells = pytest.fixture(group_messages)


def test_a_new_machine_behind_the_deployed_code_is_not_ready_and_takes_no_sessions(w, aws, settings, doorbells):
    """A spare wakes on the code it was stopped with. Until each of its runners reports the
    deployed code it takes over nothing and no new chat is placed on it; then it does."""
    settings.RUNNER_CLOUD_CODE_SHA = CURRENT
    Runner.objects.filter(instance_id=OLD).update(code_sha=CURRENT)
    s, _run = w.session(w.old[0], running=True)
    w.starting()
    new = w.machine(NEW)
    Runner.objects.filter(instance_id=NEW).update(code_sha=STALE)
    w.tick()
    row = w.row()
    assert row.status == Row.STARTING and not row.ready_at and not RunnerLeave.objects.exists()
    assert "updating to current code" in row.note and "runner code 2ac4a0018, expected 27f42ba53" in row.note
    assert row.problem == ""
    # It was asked to update now, not on its own clock.
    from apps.realtime import groups
    assert {g for g, m in doorbells if m == {"type": "runner.update_available", "expected_sha": CURRENT}} == {
        groups.runner_group(r.pk) for r in new}
    # A new chat goes to the current machine of its tree, never to the behind one.
    members = list(Runner.objects.filter(fleet=w.fleet))
    assert set(fleets.in_service(members)) == set(w.old)
    assert RunnerBinding.objects.get(session=s).runner_id == w.old[0].pk

    # Updated: ready, and it takes over.
    Runner.objects.filter(instance_id=NEW).update(code_sha=CURRENT)
    w.tick()
    row = w.row()
    assert row.status == Row.DRAINING and row.replacement_instance_id == NEW and row.ready_at
    assert RunnerLeave.objects.get(runner=w.old[0]).to_runner_id == new[0].pk


def test_a_machine_that_does_not_update_is_a_problem_after_the_update_limit(w, aws, settings, doorbells):
    settings.RUNNER_CLOUD_CODE_SHA = CURRENT
    Runner.objects.filter(instance_id=OLD).update(code_sha=CURRENT)
    w.starting()
    w.machine(NEW)
    Runner.objects.filter(instance_id=NEW).update(code_sha=STALE)
    w.tick(fleet_replacements.UPDATE_WITHIN - dt.timedelta(minutes=1))
    assert w.row().problem == ""
    w.tick(fleet_replacements.UPDATE_WITHIN)
    row = w.row()
    assert row.status == Row.STARTING and not RunnerLeave.objects.exists()
    assert "updating to current code" in row.problem and f"{OLD} works on" in row.problem
    assert fleet_replacements.UPDATE_WITHIN < fleet_replacements.READY_WITHIN


def test_a_machine_ahead_of_the_deploy_or_of_unknown_code_is_not_held_back(w, settings):
    settings.RUNNER_CLOUD_CODE_SHA = CURRENT
    settings.RUNNER_CLOUD_CODE_COMMITTED_AT = 1000
    new = w.machine(NEW)
    old = list(Runner.objects.filter(instance_id=OLD))
    Runner.objects.filter(instance_id=NEW).update(code_sha=STALE, code_committed_at=2000)
    assert fleet_replacements.not_ready(old, list(Runner.objects.filter(instance_id=NEW))) == ""
    Runner.objects.filter(instance_id=NEW).update(code_sha="", code_committed_at=0)
    assert fleet_replacements.not_ready(old, list(Runner.objects.filter(instance_id=NEW))) == ""
    assert new


def test_a_new_machine_behind_the_canopy_release_is_asked_to_refresh(w, aws, monkeypatch, doorbells):
    from apps.harness import canopy_release
    monkeypatch.setattr(canopy_release, "expected", lambda: "0.2.900")
    w.starting()
    new = w.machine(NEW)
    # It bootstrapped after the release appeared and is still behind, so canopy's own
    # CLI-behind ask (`refresh_owed`) is spent: the replacement asks for a Refresh itself.
    from django.core.cache import cache
    cache.set(f"{canopy_release.CACHE_KEY}:seen:0.2.900", timezone.now().timestamp() - 3600)
    booted = {"canopy_version": "0.2.800", "bootstrapped_at": timezone.now().timestamp() - 60}
    Runner.objects.filter(instance_id=NEW).update(health=booted)
    w.tick()
    row = w.row()
    assert row.status == Row.STARTING and "canopy 0.2.800, expected 0.2.900" in row.note
    assert all(Runner.objects.get(pk=r.pk).refresh_requested() for r in new)
    Runner.objects.filter(instance_id=NEW).update(health={"canopy_version": "0.2.900"})
    w.tick()
    assert w.row().status == Row.DRAINING


def test_when_the_new_machine_goes_away_the_old_one_takes_work_again_until_another_is_ready(w, aws):
    s, _run = w.session(w.old[0], running=True)
    w.starting()
    w.machine(NEW)
    w.tick()
    assert RunnerLeave.objects.count() == 2
    del aws.instances[NEW]
    w.tick()
    row = w.row()
    assert row.status == Row.STARTING and NEW in row.problem and not RunnerLeave.objects.exists()
    third = w.machine(THIRD)
    w.tick()
    assert w.row().replacement_instance_id == THIRD
    assert RunnerLeave.objects.get(runner=w.old[0]).to_runner_id == third[0].pk
    assert aws.calls == [("desired", 2)] and RunnerBinding.objects.get(session=s).runner_id == w.old[0].pk


# ---- AWS can only remove the emptied machine ----------------------------------------------------

def test_the_machine_is_deleted_only_while_the_group_is_settled_and_the_rest_protected(w, aws):
    w.starting()
    w.machine(NEW)
    w.tick()
    aws.add(THIRD, lifecycle="Pending:Wait")  # growth: one more is coming
    aws.desired = 3
    w.tick()
    assert "settle" in w.row().note and ("protect", OLD, False) not in aws.calls
    aws.instances[THIRD]["lifecycle"] = "InService"
    aws.instances[THIRD]["protected"] = False
    w.tick()
    assert ("protect", THIRD, True) in aws.calls and ("protect", OLD, False) not in aws.calls
    w.tick()
    assert aws.calls[-2:] == [("protect", OLD, False), ("desired", 2)]
    assert [k for k, v in aws.instances.items() if not v["protected"]] == [OLD]


def test_a_minimum_raised_meanwhile_is_met_by_one_more_machine_first(w, aws):
    w.starting()
    w.machine(NEW)
    w.tick()
    RunnerFleet.objects.update(min_members=2)
    w.tick()
    assert "fewest the fleet may run" in w.row().note and aws.calls[-1] == ("desired", 3)
    w.machine(THIRD)
    w.tick()
    assert aws.calls[-2:] == [("protect", OLD, False), ("desired", 2)]


def test_a_group_that_keeps_used_machines_replaces_and_removes_nothing(w, aws):
    aws.reuses = True
    w.ask()
    w.machine(NEW)
    aws.desired = 2
    w.tick(dt.timedelta(hours=2))
    assert "fleet.sh up" in w.row().problem and aws.calls == []
    assert "fleet.sh up" in w.c.get(f"{FLEETS}{w.fleet.pk}").json()["group_problem"]
    aws.reuses = False
    w.tick()
    assert w.row().status != Row.WAITING


def test_a_machine_aws_kept_or_never_deleted_is_a_problem(w, aws):
    w.starting()
    w.machine(NEW)
    w.tick()
    w.tick()
    assert w.row().status == Row.DELETING
    w.tick(fleet_replacements.DELETE_WITHIN)
    assert "has not deleted it yet" in w.row().problem
    aws.instances[OLD]["lifecycle"] = "Warmed:Stopped"
    w.tick()
    assert "by hand" in w.row().problem


def test_aws_refusing_one_more_machine_is_a_problem_and_is_tried_again(w, aws, monkeypatch):
    def refuse(name, n):
        raise fleets.AwsError("set desired capacity: above the group's MaxSize")

    w.ask()
    monkeypatch.setattr(aws, "set_desired", refuse)
    w.tick()
    assert "MaxSize" in w.row().problem and w.row().status == Row.WAITING
    monkeypatch.undo()
    monkeypatch.setattr(fleets, "get", lambda region: aws)
    w.tick()
    assert w.row().status == Row.STARTING and w.row().problem == ""


# ---- what cannot move keeps the machine ------------------------------------------------------------

def test_a_session_that_cannot_move_keeps_the_machine_until_it_is_tried_again(w, aws, monkeypatch):
    s, _ = w.session(w.old[0])
    real = runner_leave._movable
    monkeypatch.setattr(runner_leave, "_movable", lambda leave, session: (None, "it has no Codex login", False))
    w.starting()
    w.machine(NEW)
    w.tick()
    w.tick()
    row = w.row()
    assert ("1 session cannot move (A session started by jj@dimagi.com): it has no Codex login" in row.problem
            and ("desired", 1) not in aws.calls)
    (rec,) = w.c.get(f"{FLEETS}{w.fleet.pk}/replacements").json()[0]["sessions"]
    assert (rec["outcome"], rec["why"]) == ("refused", "it has no Codex login")
    monkeypatch.setattr(runner_leave, "_movable", real)
    w.tick()
    assert w.row().status == Row.DRAINING, "refused once, kept until someone asks"
    assert w.ask()["problem"] == ""
    w.tick()
    w.hand_over()
    w.tick()
    assert w.row().status == Row.DELETING
    assert fleet_replacements.counts(w.row()) == {"moved": 1, "closed": 0, "stopped": 0, "asking": 0, "refused": 1, "reassigned": 0}


def test_work_that_is_never_stopped_is_a_problem_once_it_is_well_past_the_limit(w):
    Turn.objects.create(agent=w.echo, origin=Turn.ORIGIN_CANOPY_SCHEDULER, idempotency_key="j", job="nightly",
                        job_repo="a/b", status=Turn.RUNNING, claimed_by=w.old[0], claimed_at=timezone.now())
    w.starting()
    w.machine(NEW)
    w.tick()
    w.tick()
    assert w.row().problem == ""
    w.tick(dt.timedelta(minutes=30) + fleet_replacements.DRAIN_GRACE + dt.timedelta(minutes=1))
    assert "1 run still going" in w.row().problem and w.row().status == Row.DRAINING


def test_a_held_trees_sessions_keep_the_machine(w, aws):
    w.session(w.old[1])
    WorkspaceMembership.objects.filter(workspace=w.m).update(role=WorkspaceMembership.VIEWER)
    w.ask()
    w.tick()
    assert "marshellis is on hold" in w.row().note and aws.calls == []
    WorkspaceMembership.objects.filter(workspace=w.m).update(role=WorkspaceMembership.OWNER)
    w.tick()
    assert w.row().status == Row.STARTING


# ---- stopping it ----------------------------------------------------------------------------------

def test_a_quiet_chat_that_is_only_reassigned_is_counted_apart_from_one_that_was_packed(w, aws):
    """"238 chats moved" read as 238 chats at work: most were the same quiet ones, never copied again."""
    w.session(w.old[1], "packed")
    quiet, _ = w.session(w.old[0], "quiet")
    RunnerBinding.objects.filter(session=quiet).update(session_key="")
    earlier = Runner.objects.create(workspace=w.old[0].workspace, owner=w.jj, name="earlier", kind="cloud")
    now = timezone.now()
    SessionHandoff.objects.create(session=quiet, source_runner=earlier, target_runner=w.old[0], quiet=True,
                                  parked_at=now, settled_at=now, capture_status=SessionHandoff.CAPTURED,
                                  close_status=SessionHandoff.CLOSED)
    w.starting()
    w.tick()
    w.machine(NEW)
    w.tick()
    w.tick()
    assert SessionHandoff.objects.filter(session=quiet).count() == 1
    counted = fleet_replacements.counts(w.row())
    assert (counted["moved"], counted["reassigned"]) == (2, 1)
    assert w.c.get(f"{FLEETS}{w.fleet.pk}/replacements").json()[0]["reassigned"] == 1


def test_cancelling_puts_the_machine_back_to_work_and_the_extra_one_is_removed_later(w, aws):
    w.put(rotate_after_hours=24)
    w.tick()
    assert w.row().reason == Row.AGE and w.row().status == Row.STARTING
    w.machine(NEW)
    w.tick()
    r = w.c.post(f"{FLEETS}{w.fleet.pk}/replacements/{w.row().pk}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and not RunnerLeave.objects.exists()
    w.tick()
    assert Row.objects.count() == 1, "not due again for as long as the fleet's age"


def test_a_leave_stopped_by_hand_keeps_the_machine(w):
    w.session(w.old[0], running=True)
    w.starting()
    w.machine(NEW)
    w.tick()
    runner_leave.cancel(w.old[0])
    w.tick()
    assert w.row().status == Row.CANCELLED and not RunnerLeave.objects.exists()


def test_an_empty_machine_being_deleted_cannot_be_kept(w):
    w.starting()
    w.machine(NEW)
    w.tick()
    w.tick()
    assert w.c.post(f"{FLEETS}{w.fleet.pk}/replacements/{w.row().pk}/cancel").status_code == 409


def test_retiring_the_fleet_stops_what_it_was_replacing(w):
    w.starting()
    w.c.post(f"{FLEETS}{w.fleet.pk}/retire")
    assert w.row().status == Row.CANCELLED


# ---- when, and how many at once ---------------------------------------------------------------------

def test_nothing_is_replaced_by_age_unless_the_fleet_has_one(w, aws):
    out = w.c.get(f"{FLEETS}{w.fleet.pk}").json()
    assert out["rotate_after_hours"] is None and out["drain_minutes"] == 30
    w.tick(dt.timedelta(days=90))
    assert not Row.objects.exists() and aws.calls == []


def test_age_counts_from_going_into_service_and_the_oldest_goes_first_one_at_a_time(w, aws):
    w.put(rotate_after_hours=24, drain_minutes=45)
    RunnerFleet.objects.update(max_members=4)
    second = w.machine(NEW)
    aws.desired = 2
    w.fleet.in_service_since = {OLD: (timezone.now() - dt.timedelta(hours=40)).isoformat(),
                                NEW: (timezone.now() - dt.timedelta(hours=30)).isoformat()}
    w.fleet.save(update_fields=["in_service_since"])
    # A spare that joined long ago, and went into service just now, is new.
    aws.add(THIRD, lifecycle="Warmed:Stopped")
    w.runner(THIRD, joined=dt.timedelta(days=9)), w.runner(THIRD, w.tree, joined=dt.timedelta(days=9))
    w.tick()
    assert [(r.instance_id, r.status) for r in Row.objects.order_by("created_at")] == [
        (OLD, Row.STARTING), (NEW, Row.WAITING)]
    aws.instances[THIRD]["lifecycle"] = "InService"
    w.tick()
    assert w.row(OLD).replacement_instance_id == THIRD
    assert {x.time_limit_minutes for x in RunnerLeave.objects.all()} == {45}
    assert not RunnerLeave.objects.filter(runner__in=second).exists()
    assert aws.calls == [("desired", 3)]


@pytest.mark.parametrize(("ago", "stuck", "due"), [(3, True, True), (1, True, False), (1, False, True)])
def test_an_idle_removal_the_scaler_gave_up_does_not_put_off_the_machines_age(w, aws, ago, stuck, due):
    """On 30 Dec 2026 one did, for a day. One that could not be emptied is left for two hours."""
    w.put(rotate_after_hours=24)
    Row.objects.create(fleet=w.fleet, instance_id=OLD, reason=Row.IDLE, status=Row.CANCELLED,
                       problems=[{"at": "x", "problem": "1 session cannot move"}] if stuck else [],
                       ended_at=timezone.now() - dt.timedelta(hours=ago))
    w.tick()
    assert Row.objects.filter(instance_id=OLD, reason=Row.AGE).exists() is due


def test_a_full_fleet_waits_for_room(w, aws):
    RunnerFleet.objects.update(max_members=1)
    w.ask()
    w.tick()
    row = w.row()
    assert row.status == Row.WAITING and "all 1 machines" in row.note and row.problem == "" and aws.calls == []
    RunnerFleet.objects.update(max_members=2)
    w.tick()
    assert w.row().status == Row.STARTING


def test_a_due_machine_nobody_needs_goes_without_starting_another(w, aws):
    """On 24 Dec 2026 an idle machine reached its age, and a third one was started to replace it."""
    new = w.machine(NEW)
    aws.desired = 2
    s, _ = w.session(w.old[0], "open")
    w.ask()
    w.tick(dt.timedelta(minutes=31))
    row = w.row()
    assert (row.status, row.replacement_instance_id) == (Row.DRAINING, NEW) and ("desired", 3) not in aws.calls
    w.tick(dt.timedelta(minutes=31))
    assert RunnerBinding.objects.get(session=s).runner_id == new[0].pk


def test_a_due_machine_nobody_needs_goes_before_an_older_one_that_works(w, aws):
    w.machine(NEW)
    aws.desired = 2
    w.session(w.old[0], "busy", running=True)
    w.ask()  # OLD, asked first
    w.ask(NEW)
    w.tick(dt.timedelta(minutes=31))
    assert w.row(NEW).status == Row.DRAINING and w.row().status == Row.WAITING
    assert ("desired", 3) not in aws.calls


def test_a_held_runner_fleet_starts_nothing(w, aws):
    FleetHold.objects.update_or_create(pk=FleetHold.SINGLETON_PK, defaults={"held": True})
    w.ask()
    w.tick()
    assert "held" in w.row().note and aws.calls == []


def test_a_machine_the_fleet_no_longer_needs_hands_its_open_chats_over_before_it_goes(w, aws):
    """Deleting it with its disk would lose them: idle is not empty."""
    new = w.machine(NEW)
    aws.desired = 2
    chats = [w.session(w.old[0], k)[0] for k in ("a", "b")]
    chat, _ = w.session(new[0], "c")
    late = dt.timedelta(minutes=31)
    w.tick(late)
    row = w.row(NEW)  # the one with fewer open chats
    assert row.reason == Row.IDLE and row.status == Row.DRAINING and row.replacement_instance_id == OLD
    w.tick(late)
    assert RunnerBinding.objects.get(session=chat).runner_id == w.old[0].pk and ("desired", 1) not in aws.calls
    w.hand_over()
    Turn.objects.update(status=Turn.DONE)
    w.tick(late)
    assert aws.calls == [("protect", NEW, False), ("desired", 1)]
    assert {RunnerBinding.objects.get(session=s).runner_id for s in chats} == {w.old[0].pk}


@pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need PostgreSQL")
@pytest.mark.django_db(transaction=True)
def test_keeping_a_machine_while_its_chats_are_being_moved_does_not_deadlock(w, aws, monkeypatch):
    """The drain moves two chats, so it updates each runner's row twice, and PostgreSQL then checks
    that row's fleet again as it commits. The tick holds the fleet and waits for the drain's leave."""
    new = w.machine(NEW)
    aws.desired = 2
    for k in ("a", "b", "c"):
        w.session(w.old[0], k)
    chats = [w.session(new[0], k)[0] for k in ("d", "e")]
    late = dt.timedelta(minutes=31)
    fleets.tick(timezone.now() + late)
    assert w.row(NEW).reason == Row.IDLE and w.row(NEW).status == Row.DRAINING
    aws.desired = 1  # the fleet needs it after all

    moved, waiting, failed = threading.Event(), threading.Event(), []
    unpin, cancel = runner_leave.unpin, runner_leave.cancel

    def unpin_then_let_the_tick_in(leave):
        unpin(leave)
        moved.set()
        waiting.wait(20)
        # The tick is about to ask for this drain's leave: commit once it is waiting for it.
        threading.Event().wait(0.5)

    def cancel_says_so(runner):
        if runner.pk == new[0].pk:
            waiting.set()
        return cancel(runner)

    monkeypatch.setattr(runner_leave, "unpin", unpin_then_let_the_tick_in)
    monkeypatch.setattr(runner_leave, "cancel", cancel_says_so)

    def drain():
        try:
            runner_leave.drain(new[0].pk)
        except Exception as e:  # noqa: BLE001 — carried back to the test's own thread
            failed.append(e)
        finally:
            connections.close_all()

    t = threading.Thread(target=drain)
    t.start()
    assert moved.wait(20)
    fleets.tick(timezone.now() + late)
    t.join(20)
    assert not t.is_alive() and not failed, failed
    assert waiting.is_set() and w.row(NEW).status == Row.CANCELLED and not RunnerLeave.objects.exists()
    assert {RunnerBinding.objects.get(session=s).runner_id for s in chats} == {w.old[0].pk}


@pytest.mark.parametrize("new_is_working", [True, False])
def test_an_idle_machines_chats_go_to_the_one_least_likely_to_go_next(w, aws, new_is_working):
    """Not to the quietest: it goes idle next, and every chat moved twice within the hour."""
    new, third = w.machine(NEW), w.machine(THIRD)
    aws.desired = 3
    now, late = timezone.now(), dt.timedelta(minutes=31)
    chat, _ = w.session(w.old[0], "chat")
    w.session(new[0], "n1", running=new_is_working)
    w.session(new[0], "n2")
    w.session(third[0], "t1")
    w.session(third[0], "t2")
    if not new_is_working:  # NEW worked a minute ago, THIRD twenty
        Runner.objects.filter(instance_id=NEW).update(power_changed_at=now + dt.timedelta(minutes=30))
        Runner.objects.filter(instance_id=THIRD).update(power_changed_at=now + dt.timedelta(minutes=11))
    w.tick(late)
    row = w.row(OLD)
    assert row.reason == Row.IDLE and row.replacement_instance_id == NEW
    w.tick(late)
    assert RunnerBinding.objects.get(session=chat).runner_id == new[0].pk
    notice = handoff.move_notice(SessionHandoff.objects.get(session=chat))
    assert "because the old one had been idle and is being shut down" in notice


def test_kept_work_holds_only_its_own_machine(w, aws):
    """Kept work pins its machine until a person settles it, and stops no other from going:
    the pinned one cannot be the next to be emptied, so nothing moved onto it moves back."""
    new = w.machine(NEW)
    aws.desired = 2
    moved, _ = w.session(new[0], "moved")
    SessionHandoff.objects.create(session=moved, source_runner=w.old[0], target_runner=new[0],
                                  source_session_key="moved", capture_status=SessionHandoff.CAPTURED,
                                  restore_status=SessionHandoff.FAILED, close_status=SessionHandoff.KEPT,
                                  settled_at=timezone.now())
    w.tick(dt.timedelta(minutes=31))
    assert w.row(NEW).reason == Row.IDLE
    assert not Row.objects.filter(fleet=w.fleet, instance_id=OLD).exists()


def _old_keeps_work(w):
    """OLD is emptied onto NEW but for work only it has. -> (NEW's runners, that work's handoff)"""
    w.starting()
    new = w.machine(NEW)
    w.tick()
    moved, _ = w.session(new[0], "moved")
    h = SessionHandoff.objects.create(session=moved, source_runner=w.old[0], target_runner=new[0],
                                      source_session_key="moved", capture_status=SessionHandoff.FAILED,
                                      close_status=SessionHandoff.KEPT, settled_at=timezone.now())
    w.tick()
    assert w.row().problem and not w.row().set_aside
    return new, h


def test_a_machine_kept_for_work_lets_the_next_be_replaced_and_goes_once_that_is_settled(w, aws):
    _new, h = _old_keeps_work(w)
    w.ask(NEW)
    w.tick(dt.timedelta(minutes=5))
    assert w.row(NEW).status == Row.WAITING and not w.row().set_aside, "it may settle by itself"
    w.tick(dt.timedelta(minutes=11))
    assert (w.row().set_aside, w.row().status) == (True, Row.DRAINING) and w.row().problem
    w.tick(dt.timedelta(minutes=11))
    assert w.row(NEW).status == Row.STARTING and aws.calls[-1] == ("desired", 3)

    third = w.machine(THIRD)
    w.tick(dt.timedelta(minutes=12))
    assert w.row(NEW).replacement_instance_id == THIRD
    w.tick(dt.timedelta(minutes=12))
    w.hand_over()
    SessionHandoff.objects.filter(pk=h.pk).update(close_status=SessionHandoff.KEPT)   # OLD's is still undecided
    w.tick(dt.timedelta(minutes=13))
    w.hand_over()           # settled while NEW is being deleted: OLD waits for that
    assert w.row(NEW).status == Row.DELETING and w.row().set_aside
    assert aws.calls[-2:] == [("protect", NEW, False), ("desired", 2)]
    assert aws.settle() == [NEW]
    w.tick(dt.timedelta(minutes=14))
    assert w.row(NEW).status == Row.DONE

    # The machine it was emptied onto is gone, and it needs none: it does not go back to work.
    w.tick(dt.timedelta(minutes=15))
    assert (w.row().status, w.row().set_aside) == (Row.DELETING, False)
    assert aws.settle() == [OLD]
    w.tick(dt.timedelta(minutes=16))
    assert w.row().status == Row.DONE
    assert {r.instance_id for r in w.fleet.members.exclude(status=Runner.RETIRED)} == {THIRD}
    assert not RunnerLeave.objects.filter(runner__in=third).exists()


def test_a_run_that_is_never_stopped_holds_only_its_own_machine_and_follows_the_fleet(w, aws, monkeypatch):
    """A run whose files cannot be packed whole goes on past the limit. The next machine is replaced
    meanwhile, the one it was to move to included, and it moves to what has taken over by then."""
    monkeypatch.setattr(runner_leave.pack_checks, "hold", lambda *_a: "its files cannot be moved whole")
    chat, run = w.session(w.old[0], "long", running=True)
    w.starting()
    w.machine(NEW)
    w.tick()
    w.ask(NEW)
    late = fleet_replacements.DRAIN_GRACE + dt.timedelta(minutes=31)
    w.tick(late)
    assert "well past its time limit" in w.row().problem and not w.row().set_aside
    w.tick(late + dt.timedelta(minutes=11))
    assert w.row().set_aside and w.row().problem
    w.tick(late + dt.timedelta(minutes=12))
    assert w.row(NEW).status == Row.STARTING

    third = w.machine(THIRD)
    w.tick(late + dt.timedelta(minutes=13))
    assert w.row(NEW).status == Row.DRAINING
    assert {x.to_runner_id for x in RunnerLeave.objects.filter(runner__in=w.old)} == {t.pk for t in third}

    from apps.harness import services
    services.finish_turn(run, status=Turn.DONE, result_note="ok")
    w.tick(late + dt.timedelta(minutes=14))
    assert RunnerBinding.objects.get(session=chat).runner_id == third[0].pk, "never the machine that is leaving"
    w.hand_over()
    for m in (15, 16, 17, 18):
        w.tick(late + dt.timedelta(minutes=m))
        aws.settle()
    assert (w.row().status, w.row(NEW).status) == (Row.DONE, Row.DONE)


def test_a_machine_whose_sessions_cannot_move_still_holds_up_the_next(w, aws, monkeypatch):
    """It is not only work to decide about: its sessions live there, and go on needing a place."""
    new, _h = _old_keeps_work(w)
    w.session(w.old[0], "stays", running=True)
    w.ask(NEW)
    w.tick(dt.timedelta(minutes=11))
    w.tick(dt.timedelta(minutes=25))
    assert not w.row().set_aside and w.row(NEW).status == Row.WAITING


def test_machines_set_aside_count_among_the_most_a_fleet_may_run(w, aws):
    _old_keeps_work(w)
    w.fleet.max_members = 2
    w.fleet.save(update_fields=["max_members"])
    w.ask(NEW)
    w.tick(dt.timedelta(minutes=11))
    w.tick(dt.timedelta(minutes=11))
    assert w.row().set_aside and w.row(NEW).status == Row.WAITING and "all 2 machines" in w.row(NEW).note


@pytest.mark.parametrize(("manifest", "goes"), [({"untracked_files": ["a.md"], "skipped": []}, True),
                                                ({"skipped": [{"path": "big.csv", "why": "over 5 MB"}]}, False)])
def test_kept_work_canopy_web_holds_whole_keeps_no_machine(w, aws, manifest, goes):
    """Packed late, it is stored here until a person decides: its machine need not wait for them.
    One that left a file behind still holds the only copy of it."""
    new = w.machine(NEW)
    aws.desired = 2
    w.session(new[0], "open")
    moved, _ = w.session(new[0], "moved")
    h = SessionHandoff.objects.create(session=moved, source_runner=w.old[0], target_runner=new[0],
                                      source_session_key="moved", capture_status=SessionHandoff.CAPTURED,
                                      close_status=SessionHandoff.KEPT, manifest=manifest, settled_at=timezone.now())
    HandoffArchive.objects.create(handoff=h, data=b"x")
    assert (runner_leave.owes(w.old[0]) == (0, [])) is goes
    w.tick(dt.timedelta(minutes=31))
    assert Row.objects.filter(fleet=w.fleet, instance_id=OLD).exists() is goes


def test_idle_removal_skips_a_machine_still_owing_a_transfer(w, aws):
    new = w.machine(NEW)
    aws.desired = 2
    moved, _ = w.session(new[0], "moved")
    SessionHandoff.objects.create(session=moved, source_runner=w.old[0], target_runner=new[0],
                                  source_session_key="moved", close_status=SessionHandoff.PENDING,
                                  settled_at=timezone.now())
    w.tick(dt.timedelta(minutes=31))
    # OLD has fewer open chats, but its drain could not finish: NEW goes instead.
    assert w.row(NEW).reason == Row.IDLE
    assert not Row.objects.filter(fleet=w.fleet, instance_id=OLD).exists()


# ---- who may, and what they see ------------------------------------------------------------------------

def test_only_the_fleets_owner_replaces_or_reads(w):
    other = Client()
    other.force_login(User.objects.create_user("x", "x@dimagi.com", "pw"))
    base = f"{FLEETS}{w.fleet.pk}"
    assert other.post(f"{base}/machines/{OLD}/replace").status_code == 404
    assert other.get(f"{base}/machines").status_code == 404
    assert other.get(f"{base}/replacements").status_code == 404
    assert other.put(f"{base}/rotation", data={}, content_type="application/json").status_code == 404
    w.ask(THIRD, 422)
    Runner.objects.filter(instance_id=OLD).update(power=Runner.POWER_STOPPED)
    w.ask(OLD, 422)  # a spare has never done work


def test_the_machines_say_where_each_is_and_what_it_holds(w, aws):
    Runner.objects.filter(pk=w.old[0].pk).update(
        health={"checks": [{"name": "disk", "status": "ok", "detail": "/ 61% used (36.6 of 60.0 GiB, 23 GiB free)"}]})
    w.session(w.old[1])
    aws.add(THIRD, lifecycle="Warmed:Stopped")
    w.runner(THIRD)
    w.put(rotate_after_hours=48)
    w.tick()
    one, spare = w.c.get(f"{FLEETS}{w.fleet.pk}/machines").json()
    assert (one["instance_id"], one["state"], one["disk_pct"]) == (OLD, "running", 61)
    assert {r["workspace"]: r["open_sessions"] for r in one["runners"]} == {"dimagi": 0, "marshellis": 1}
    assert one["due_at"] > one["in_service_since"]
    assert (spare["instance_id"], spare["state"], spare["in_service_since"]) == (THIRD, "spare", None)


def test_the_runner_list_says_which_machine_is_a_spare(w, aws):
    """A warm-pool spare is stopped and never heartbeats: the runner list says it is a spare,
    on each tree's runner of it, so a reader does not take it for a stale box."""
    aws.add(THIRD, lifecycle="Warmed:Stopped")
    w.runner(THIRD)
    w.runner(THIRD, w.tree)
    Runner.objects.filter(instance_id=THIRD).update(last_heartbeat_at=timezone.now() - dt.timedelta(hours=3))
    w.tick()
    rows = w.c.get("/api/harness/runners/").json()
    state = {(r["instance_id"], r["fleet_tree"]): r["machine_state"] for r in rows}
    assert state == {(OLD, "dimagi"): "running", (OLD, "marshellis"): "running",
                     (THIRD, "dimagi"): "spare", (THIRD, "marshellis"): "spare"}
    one = w.c.get(f"/api/harness/runners/{w.old[0].pk}/").json()
    assert one["machine_state"] == "running"


def test_a_runner_of_no_fleet_has_no_machine_state(w):
    Runner.objects.create(name="laptop", kind=Runner.EMDASH, owner=w.jj, workspace=w.ws)
    rows = {r["name"]: r for r in w.c.get("/api/harness/runners/").json()}
    assert rows["laptop"]["machine_state"] == ""


def test_another_owners_runner_is_counted_and_never_described(w, aws, monkeypatch):
    mo = User.objects.create_user("mo", "mo@marshellis.com", "pw")
    WorkspaceMembership.objects.create(user=mo, workspace=w.m, role=WorkspaceMembership.OWNER)
    RunnerFleetTree.objects.update(owner=mo)
    Runner.objects.filter(fleet_tree=w.tree).update(owner=mo)
    w.session(w.old[1])
    monkeypatch.setattr(runner_leave, "_movable", lambda leave, session: (None, "Mo's secret plan", False))
    w.starting()
    w.machine(NEW)
    Runner.objects.filter(instance_id=NEW, fleet_tree=w.tree).update(owner=mo)
    w.tick()
    w.tick()
    assert w.row().problem.startswith("1 session cannot move.")
    assert RunnerLeave.objects.get(runner=w.old[1]).started_by_id == mo.pk
    mine = {r["workspace"]: r["mine"] for r in w.c.get(f"{FLEETS}{w.fleet.pk}/replacements").json()[0]["runners"]}
    assert mine == {"dimagi": True, "marshellis": False}


def test_a_leave_names_only_the_sessions_its_reader_may_read(w):
    """Whoever administers a runner may empty it without reading its people's sessions."""
    mo = User.objects.create_user("mo", "mo@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=mo, workspace=w.ws, role=WorkspaceMembership.EDITOR)
    mine, _ = w.session(w.old[0], "mine")
    theirs, _ = w.session(w.old[0], "theirs")
    Session.objects.filter(pk=theirs.pk).update(created_by=mo)
    w.starting()
    w.machine(NEW)
    w.tick()
    rows = {s["session_id"]: s for s in w.c.get(f"/api/harness/runners/{w.old[0].pk}/leave").json()["sessions"]}
    assert (rows[str(mine.pk)]["title"], rows[str(mine.pk)]["workspace"]) == ("mine", "dimagi")
    assert (rows[str(theirs.pk)]["title"], rows[str(theirs.pk)]["workspace"]) == ("", "")


def test_the_alert_names_each_session_holding_work_and_how_to_settle_it(w, aws):
    """The email said only "4 moved sessions left work here": the owner could not tell which,
    or what to do. The alert names each, with why and a link, and the task's own alert stays
    up however old it is while it holds the machine (its "Close it anyway" settles it)."""
    from apps.canopy_sessions import alerts_handoff

    s, _ = w.session(w.old[0], "export-audit")
    w.starting()
    w.machine(NEW)
    w.tick()
    w.tick()
    assert RunnerBinding.objects.get(session=s).runner_id != w.old[0].pk
    why = "left open: a sensitive conversation's work is never packed, so this task holds the only copy"
    SessionHandoff.objects.update(settled_at=timezone.now(), close_status=SessionHandoff.KEPT, close_error=why,
                                  created_at=timezone.now() - alerts_handoff.WINDOW * 2)
    w.tick()
    assert "1 moved session left work here" in w.row().problem
    (raised,) = alert.reconcile(timezone.now() + alert.STUCK_AFTER + dt.timedelta(minutes=1))
    assert raised.details == f"{w.row().problem}\n- {s.pk}: {why}"
    assert '"export-audit"' in raised.body and why in raised.body
    assert f"/sessions/{s.pk}" in raised.body and "Close it anyway" in raised.body
    (left_open,) = alerts_handoff.reconcile(timezone.now())
    assert "export-audit" in left_open.title, "past its window, it still holds a leaving machine"
    RunnerLeave.objects.all().delete()
    assert alerts_handoff.reconcile(timezone.now()) == [], "with no leave, an old one is history"


def test_code_canopy_is_fetching_itself_keeps_the_machine_but_is_nobodys_problem(w, aws, monkeypatch):
    """The owner was mailed about a finished chat's one missing clone, which canopy could fetch."""
    from apps.canopy_sessions import handoff

    w.session(w.old[0], "export-audit")
    w.starting()
    w.machine(NEW)
    w.tick()
    w.tick()
    SessionHandoff.objects.update(settled_at=timezone.now(), close_status=SessionHandoff.KEPT, close_error="a clone")
    with monkeypatch.context() as m:
        m.setattr(handoff, "fetching_late_clones", lambda h, now=None: True)
        w.tick()
        assert w.row().problem == "" and w.row().status == w.row().DRAINING
    w.tick()
    assert "1 moved session left work here" in w.row().problem


def test_what_a_handover_did_names_each_session_by_agent_and_person(w, aws):
    """An alert read `"c6d14d8b-…" was left open on dimagi-fleet-1-045459acadd351330`: a task id
    and a machine nobody can name. Every line about the move names the session's agent, who
    started it and the machine as "fleet · machine 0aaaaa"; and the replacement row says, per
    session, what became of it and why, without a trip to each runner's leave and handoffs."""
    from apps.canopy_sessions import alerts_handoff

    s, _ = w.session(w.old[0], "export-audit")
    Session.objects.filter(pk=s.pk).update(agent=w.echo)
    w.starting()
    w.machine(NEW)
    w.tick()
    w.tick()
    why = "left open: a sensitive conversation's work is never packed, so this task holds the only copy"
    SessionHandoff.objects.update(settled_at=timezone.now(), close_status=SessionHandoff.KEPT, close_error=why)
    w.tick()
    named = "Echo session started by jj@dimagi.com"
    assert f"1 moved session left work here that exists nowhere else ({named})" in w.row().problem
    (raised,) = alert.reconcile(timezone.now() + alert.STUCK_AFTER + dt.timedelta(minutes=1))
    assert raised.title == "A shared computer cannot be replaced: dimagi · machine 0aaaaa"
    assert f'{named} ("export-audit") (dimagi · machine 0aaaaa)' in raised.body
    (left_open,) = alerts_handoff.reconcile(timezone.now())
    assert left_open.title == f'An old copy of {named} ("export-audit") is still open'
    (rec,) = w.c.get(f"{FLEETS}{w.fleet.pk}/replacements").json()[0]["sessions"]
    assert rec == {"session_id": str(s.pk), "outcome": "kept", "why": why, "ended": "finished",
                   "agent": "Echo", "person": "jj@dimagi.com", "title": "export-audit"}

    # Only code did not copy across: said in words, never the runner's own report.
    path = "/tmp/claude-1/scratchpad/repo"
    SessionHandoff.objects.update(
        close_error=f"left open: x could not restore its work exactly ([{{'what': 'the clone {path}'}}])",
        manifest={"clones": [{"path": path, "local_commits": 1}]},
        restore_report={"clones": [{"path": path, "ok": False}],
                        "mismatch": [{"what": f"the clone {path}", "why": "y"}]})
    (raised,) = alert.reconcile(timezone.now() + alert.STUCK_AFTER + dt.timedelta(minutes=1))
    assert "did not copy across. When the chat moved, that code had 1 saved change not yet on GitHub." in raised.body
    assert path not in raised.body and "[{" not in raised.body

    # Could not be packed: the same.
    raw = "left open: its work could not be packed (/home/x is not a git worktree), so this task holds the only copy"
    SessionHandoff.objects.update(close_error=raw, restore_report={}, manifest={})
    (raised,) = alert.reconcile(timezone.now() + alert.STUCK_AFTER + dt.timedelta(minutes=1))
    assert "its work could not be packed\n" in raised.body and "/home/x" not in raised.body
    assert raw in raised.details, "the agent still has the cause"

    SessionHandoff.objects.update(close_status=SessionHandoff.PENDING, close_error="",
                                  restore_status=SessionHandoff.MISMATCH,
                                  restore_report={"mismatch": "git status differs"})
    (rec,) = fleet_replacements.session_records([w.row()])[w.row().pk]
    assert (rec["outcome"], rec["why"]) == ("restore_failed", "restore: git status differs")


def test_a_replacement_names_only_the_sessions_its_reader_may_read(w, aws):
    s, _ = w.session(w.old[0], "theirs")
    w.starting()
    w.machine(NEW)
    w.tick()
    w.tick()
    stranger = User.objects.create_user("x", "x@example.com", "pw")
    Session.objects.filter(pk=s.pk).update(workspace=Workspace.objects.create(
        slug="elsewhere", display_name="e", created_by=stranger), created_by=stranger)
    (rec,) = w.c.get(f"{FLEETS}{w.fleet.pk}/replacements").json()[0]["sessions"]
    assert rec["outcome"] == "moved" and (rec["agent"], rec["person"], rec["title"]) == ("", "", "")


# ── a machine kept only because an organisation is ready on no other ─────────

def _unready(w):
    return w.c.get(f"{FLEETS}{w.fleet.pk}").json()


def _for_minutes(w, n, start=31):
    for m in range(start, start + n):
        w.tick(dt.timedelta(minutes=m))


def _two_idle(w, aws):
    new = w.machine(NEW)
    aws.desired = 2
    note = "needs a Claude sign-in: no long-lived token"
    Runner.objects.filter(fleet_tree=w.tree).update(ready=False, ready_note=note)
    return new


@pytest.fixture
def clock(monkeypatch):
    """The page asks now; the ticks ran later."""
    from apps.harness import api_runner_invitations, fleet_minutes

    real = fleet_minutes.unready_since

    def at_the_last_minute(fleet, now, span):
        last = fleet.minutes.order_by("-at").values_list("at", flat=True).first()
        return real(fleet, last or now, span)

    monkeypatch.setattr(api_runner_invitations.fleet_minutes, "unready_since", at_the_last_minute)


def test_the_fleet_says_which_organisation_keeps_a_machine_it_does_not_need(w, aws, clock):
    _two_idle(w, aws)
    _for_minutes(w, 5)
    assert not Row.objects.exists() and aws.calls == []       # nothing is removed while one is not ready
    assert _unready(w)["unready"] == ""                       # not yet for longer than the idle time
    _for_minutes(w, 8, start=36)
    page = _unready(w)
    assert "marshellis" in page["unready"] and "needs a Claude sign-in" in page["unready"]
    assert page["unready_since"]
    last = w.fleet.minutes.order_by("-at").first()
    assert "marshellis" in last.unready and "marshellis" in last.why
    assert aws.calls == []


def test_it_stops_saying_so_once_the_organisation_is_ready(w, aws, clock):
    _two_idle(w, aws)
    _for_minutes(w, 13)
    assert _unready(w)["unready"]
    Runner.objects.filter(fleet_tree=w.tree).update(ready=True, ready_note="")
    _for_minutes(w, 1, start=44)
    assert _unready(w)["unready"] == ""


def test_the_fewest_machines_or_a_needed_one_is_not_said_to_be_kept(w, aws, clock):
    _two_idle(w, aws)
    RunnerFleet.objects.update(min_members=2)
    _for_minutes(w, 13)
    assert _unready(w)["unready"] == ""


def test_what_closed_conversations_held_is_still_there_after_the_machine_is_gone(w, aws, monkeypatch):
    """The machine's own record went with it, so whether a closed conversation had unsaved work could not be told."""
    from apps.canopy_sessions import closed_work

    monkeypatch.setattr(closed_work, "outcomes", lambda leave: {"s-1": "nothing", "s-2": "saved"})
    w.starting()
    w.machine(NEW)
    for _ in range(3):
        w.tick()
    assert w.row().status == Row.DELETING and aws.settle() == [OLD]
    w.tick()
    assert not RunnerLeave.objects.exists()
    rows = w.c.get(f"{FLEETS}{w.fleet.pk}/replacements").json()
    done = next(r for r in rows if r["instance_id"] == OLD)
    assert (done["status"], done["closed_looked_at"]) == ("done", {"nothing": 1, "saved": 1, "only_there": 0})
