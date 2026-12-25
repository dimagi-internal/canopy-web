"""Retiring a standalone runner into a runner fleet (`apps/harness/fleet_retire.py`,
`POST /api/harness/runners/{id}/retire-into-fleet`): every routing reference to the
runner in its tree becomes the fleet's, the runner leaves for the fleet, and quiet
sessions can be closed rather than moved."""
from __future__ import annotations

import datetime as dt
import json

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import runner_leave
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.events.models import SettingChange
from apps.harness import fleets
from apps.harness.models import (
    Runner,
    RunnerAdmin,
    RunnerAssignment,
    RunnerAccountList,
    RunnerFleet,
    RunnerFleetTree,
    RunnerLeave,
    Turn,
    WorkspaceRunnerOrder,
)
from apps.harness.testing import enrolled
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.runner_fleets import GROUP, ROLE

pytestmark = pytest.mark.django_db

A, B = "i-0aaaaaaaaaaaaaaa0", "i-0bbbbbbbbbbbbbbb0"
HAL = "hal@dimagi-ai.com"


class World:
    """dimagi and marshellis, both jj's; a fleet with a tree for each and two machines;
    a standalone runner `live` in dimagi that agents and the workspace route to."""

    def __init__(self):
        self.jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
        self.ws, self.m = (Workspace.objects.create(slug=s, display_name=s, created_by=self.jj)
                           for s in ("dimagi", "marshellis"))
        for w in (self.ws, self.m):
            WorkspaceMembership.objects.create(user=self.jj, workspace=w, role=WorkspaceMembership.OWNER)
        self.alist = RunnerAccountList.objects.create(name="s", workspace=self.ws, owner=self.jj)
        self.fleet = RunnerFleet.objects.create(
            name="dimagi-fleet-1", workspace=self.ws, owner=self.jj, role_arn=ROLE, role_jkt="r",
            region="us-east-1", group_name=GROUP, account_list=self.alist, status=RunnerFleet.ACTIVE)
        self.tree = RunnerFleetTree.objects.create(
            fleet=self.fleet, workspace=self.m, owner=self.jj, requested_by=self.jj,
            account_list=self.alist, status=RunnerFleetTree.ACTIVE)
        self.a, self.am = self.member(A), self.member(A, self.tree)
        self.b = self.member(B)
        now = timezone.now()
        self.live = enrolled(Runner.objects.create(
            name="cloud-ec2-live", workspace=self.ws, kind=Runner.CLOUD, owner=self.jj, host="live",
            status=Runner.ONLINE, last_heartbeat_at=now, capabilities={"sessions": True}), self.ws)
        self.laptop = enrolled(Runner.objects.create(
            name="laptop", workspace=self.ws, kind=Runner.EMDASH, owner=self.jj, host="laptop",
            status=Runner.ONLINE, last_heartbeat_at=now, capabilities={"sessions": True}), self.ws)
        self.ace = Agent.objects.create(slug="ace", name="Ace", workspace=self.ws, owner=self.jj)
        self.bailey = Agent.objects.create(slug="bailey", name="Bailey", workspace=self.m, owner=self.jj)
        self.c = Client()
        self.c.force_login(self.jj)

    def member(self, iid, tree=None):
        now = timezone.now()
        r = Runner.objects.create(
            name=fleets.tree_member_name(self.fleet, iid, tree) if tree else fleets.member_name(self.fleet, iid),
            kind=Runner.CLOUD, owner=self.jj, workspace=self.m if tree else self.ws, fleet=self.fleet,
            fleet_tree=tree, instance_id=iid, account_list=self.alist, power_changed_at=now,
            status=Runner.ONLINE, last_heartbeat_at=now, capabilities={"sessions": True})
        return enrolled(r, self.m if tree else self.ws)

    def route(self, runner, agent=None, rank=0, source="", actor="", strict=False, enabled=True):
        if agent is None:
            return WorkspaceRunnerOrder.objects.create(workspace=self.ws, runner=runner, rank=rank,
                                                       enabled=enabled)
        return RunnerAssignment.objects.create(agent=agent, runner=runner, rank=rank, source=source,
                                               actor=actor, strict=strict, enabled=enabled)

    def retire(self, client=None, code=200, **body):
        r = (client or self.c).post(f"/api/harness/runners/{self.live.pk}/retire-into-fleet",
                                    data={"fleet_id": str(self.fleet.pk), **body},
                                    content_type="application/json")
        assert r.status_code == code, r.content
        return r.json()

    def rows(self, runner, agent=None):
        if agent is None:
            return list(WorkspaceRunnerOrder.objects.filter(runner=runner).values_list("workspace_id", "rank"))
        return sorted(RunnerAssignment.objects.filter(runner=runner, agent=agent)
                      .values_list("source", "actor", "rank", "strict", "enabled"))


@built_once
def w():
    return World()


def test_a_dry_run_lists_every_reference_and_changes_nothing(w):
    w.route(w.live)
    w.route(w.live, w.ace, rank=0)
    w.route(w.laptop, w.ace, rank=1)
    w.route(w.live, w.ace, source="email", actor=HAL, strict=True)
    out = w.retire(dry_run=True, close_quiet_after_days=7)
    assert out["dry_run"] and out["tree"] == "dimagi" and out["leave"] is None
    assert out["counts"] == {"workspace_orders": 1, "agent_orders": 1, "agent_rules": 1, "strict_rules": 1,
                             "deduped": 0, "skipped": 0}
    kinds = {(r["kind"], r["agent"], r["source"], r["actor"], r["strict"]) for r in out["routes"]}
    assert kinds == {("workspace_order", "", "", "", False), ("agent_order", "ace", "", "", False),
                     ("agent_rule", "ace", "email", HAL, True)}
    assert out["fleet_runners"] == sorted([w.a.name, w.b.name])
    # Nothing moved, nothing left, nothing recorded.
    assert w.rows(w.live) == [("dimagi", 0)] and len(w.rows(w.live, w.ace)) == 2
    assert not RunnerAssignment.objects.filter(runner=w.a).exists()
    assert not RunnerLeave.objects.exists()
    w.fleet.refresh_from_db()
    assert w.fleet.routing == {}
    assert not SettingChange.objects.exists()


def test_each_reference_kind_moves_to_every_runner_of_the_fleets_tree(w):
    w.route(w.live, rank=0)
    w.route(w.laptop, rank=1)
    w.route(w.live, w.ace, rank=0)
    w.route(w.laptop, w.ace, rank=1)
    w.route(w.live, w.ace, source="ace_web", actor="mtheis@dimagi.com", rank=0)
    out = w.retire()
    assert out["counts"]["workspace_orders"] == 1 and out["counts"]["agent_orders"] == 1
    for member in (w.a, w.b):
        assert w.rows(member) == [("dimagi", 0)]
        assert w.rows(member, w.ace) == [("", "", 0, False, True), ("ace_web", "mtheis@dimagi.com", 0, False, True)]
    # The other organisation's runner on the same machine takes none of it.
    assert not RunnerAssignment.objects.filter(runner=w.am).exists()
    assert not WorkspaceRunnerOrder.objects.filter(runner=w.am).exists()
    # The old runner is in nothing; the laptop keeps its place behind the fleet.
    assert w.rows(w.live) == [] and w.rows(w.live, w.ace) == []
    assert w.rows(w.laptop) == [("dimagi", 1)]
    # The fleet's copy carries it, so a machine that joins later gets it, and the
    # scaler's routing sync finds nothing to change.
    w.fleet.refresh_from_db()
    assert json.dumps(["w", "dimagi"]) in w.fleet.routing
    assert fleets.sync_routing(w.fleet, [w.a, w.b]) == []
    assert SettingChange.objects.exists()


def test_a_strict_rule_stays_strict(w):
    w.route(w.live, w.ace, source="email", actor=HAL, strict=True)
    w.retire()
    for member in (w.a, w.b):
        assert w.rows(member, w.ace) == [("email", HAL, 0, True, True)]


def test_where_the_fleet_is_already_listed_the_two_become_one_row(w):
    # The fleet is second in ace's order and in a rule; the old runner first.
    for member in (w.a, w.b):
        w.route(member, w.ace, rank=2)
        w.route(member, w.ace, source="email", actor=HAL, rank=1, strict=True)
    w.route(w.live, w.ace, rank=0)
    w.route(w.laptop, w.ace, rank=1)
    w.route(w.live, w.ace, source="email", actor=HAL, rank=0, strict=True, enabled=False)
    out = w.retire()
    assert out["counts"]["deduped"] == 2
    for member in (w.a, w.b):
        assert w.rows(member, w.ace) == [("", "", 0, False, True), ("email", HAL, 0, True, True)]
    assert w.rows(w.live, w.ace) == []


def test_a_reference_in_another_organisation_is_left_and_reported(w):
    w.route(w.live, w.bailey, rank=0)
    out = w.retire()
    assert out["counts"]["skipped"] == 1 and out["skipped"][0]["agent"] == "bailey"
    assert w.rows(w.live, w.bailey) == [("", "", 0, False, True)]
    assert not RunnerAssignment.objects.filter(agent=w.bailey).exclude(runner=w.live).exists()


def test_the_runner_leaves_for_the_fleet_and_quiet_sessions_close(w):
    pinned_elsewhere = Turn.objects.create(workspace=w.ws, agent=w.ace, prompt="x", idempotency_key="p",
                                           origin=Turn.ORIGIN_EMAIL, enqueued_by=w.jj, pinned_runner=w.live)
    fresh, old = (Session.objects.create(workspace=w.ws, title=t, created_by=w.jj) for t in ("fresh", "old"))
    for s in (fresh, old):
        RunnerBinding.objects.create(session=s, runner=w.live, session_key=s.title, host="live",
                                     transcript_id="t" + s.title, thread_key=str(s.pk))
    long_ago = timezone.now() - dt.timedelta(days=20)
    RunnerBinding.objects.filter(session=old).update(last_interacted_at=long_ago)
    RunnerBinding.objects.filter(session=fresh).update(last_interacted_at=timezone.now() - dt.timedelta(days=2))

    out = w.retire(close_quiet_after_days=7)
    assert out["open_sessions"] == 2 and out["quiet_sessions"] == 1 and out["pinned_turns"] == 1
    leave = RunnerLeave.objects.get(runner=w.live)
    assert leave.to_any and leave.to_fleet_id == w.fleet.pk and leave.close_quiet_after_days == 7
    assert out["leave"]["to_fleet"] == "dimagi-fleet-1"
    pinned_elsewhere.refresh_from_db()
    assert pinned_elsewhere.pinned_runner_id is None  # back to its routing: the fleet

    report = runner_leave.drain(w.live.pk)
    by_title = {Session.objects.get(pk=s["session_id"]).title: s for s in report["sessions"]}
    assert by_title["old"]["state"] == "closed" and "quiet since" in by_title["old"]["why"]
    old.refresh_from_db()
    assert old.status == Session.ARCHIVED
    assert by_title["fresh"]["state"] == "moved" and by_title["fresh"]["to"] in {w.a.name, w.b.name}
    assert RunnerBinding.objects.get(session=fresh).runner_id in {w.a.pk, w.b.pk}


def test_without_close_quiet_every_session_moves(w):
    s = Session.objects.create(workspace=w.ws, title="old", created_by=w.jj)
    RunnerBinding.objects.create(session=s, runner=w.live, session_key="old", host="live",
                                 transcript_id="told", thread_key=str(s.pk),
                                 last_interacted_at=timezone.now() - dt.timedelta(days=60))
    w.retire()
    report = runner_leave.drain(w.live.pk)
    assert [x["state"] for x in report["sessions"]] == ["moved"]


def test_who_may_retire_a_runner_into_a_fleet(w):
    w.route(w.live, w.ace)
    sam = User.objects.create_user("sam", "sam@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=sam, workspace=w.ws, role=WorkspaceMembership.ADMIN)
    c = Client()
    c.force_login(sam)
    # An admin of the runner who does not own the fleet: the fleet is not theirs to see.
    RunnerAdmin.objects.create(runner=w.live, user=sam)
    w.retire(client=c, code=404)
    assert w.rows(w.live, w.ace) == [("", "", 0, False, True)]
    # The fleet's owner who does not administer the runner does not see it.
    RunnerAdmin.objects.filter(runner=w.live, user=sam).delete()
    w.retire(code=401, client=Client())  # nobody signed in
    w.retire(code=404, client=c)
    # Owning both is not enough without deciding routing at the tree's root.
    WorkspaceMembership.objects.filter(user=sam, workspace=w.ws).update(role=WorkspaceMembership.EDITOR)
    RunnerFleet.objects.filter(pk=w.fleet.pk).update(owner=sam)
    Runner.objects.filter(pk=w.live.pk).update(owner=sam)
    w.retire(client=c, code=403)
    assert w.rows(w.live, w.ace) == [("", "", 0, False, True)]
    # A fleet that serves none of the runner's organisations is refused.
    RunnerFleet.objects.filter(pk=w.fleet.pk).update(owner=w.jj)
    Runner.objects.filter(pk=w.live.pk).update(owner=w.jj)
    RunnerFleetTree.objects.filter(pk=w.tree.pk).update(status=RunnerFleetTree.RETIRED)
    w.live.enrollments.all().delete()
    enrolled(w.live, w.m)
    w.retire(code=422)
    assert not RunnerLeave.objects.exists()
