"""GET /api/agents/schedules/week — personal roll-up (flat) + tenant scope (pinned)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.agents.models import Agent
from apps.harness import schedule_services as ss
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

START = "2026-07-13T00:00:00Z"


def _ws(slug, owner):
    w = Workspace.objects.create(slug=slug, display_name=slug, created_by=owner, access_request_domains=[])
    wsvc.ensure_member(w, owner, WorkspaceMembership.OWNER)
    return w


@built_once
def setup():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    a = _ws("alpha", owner)
    b = _ws("beta", owner)
    # One organisation: beta is a division of alpha. A flat read spans one
    # tenant tree only (`wsvc.read_scope`) — see the two-tree test below.
    b.parent = a
    b.save()
    # A third workspace the owner is NOT a member of.
    stranger = User.objects.create_user("s", "s@x.com", "pw")
    c = Workspace.objects.create(slug="gamma", display_name="g", created_by=stranger, access_request_domains=[])
    # Agents are referenced by slug in the schedules below; the bindings for eva
    # and hal are unused (pyflakes F841), so don't assign them. ghost is homed to
    # a workspace the owner isn't a member of, and its schedule is created
    # directly (below), so it keeps its binding.
    Agent.objects.create(slug="eva", name="Eva", workspace=a)
    Agent.objects.create(slug="hal", name="Hal", workspace=b)
    gc = Agent.objects.create(slug="ghost", name="Ghost", workspace=c)
    ss.create_schedule(owner, "eva", dict(name="A", prompt="p", cron="0 9 * * *", timezone="UTC",
                                          enabled=True, routing="prefer_local", grace_minutes=120, notify=["inbox"]))
    ss.create_schedule(owner, "hal", dict(name="B", prompt="p", cron="0 9 * * *", timezone="UTC",
                                          enabled=True, routing="prefer_local", grace_minutes=120, notify=["inbox"]))
    # ghost's schedule is created directly (owner can't via service — not a member)
    from apps.harness.models import AgentSchedule
    AgentSchedule.objects.create(agent=gc, name="C", prompt="p", cron="0 9 * * *", timezone="UTC")
    c_ = Client(); c_.force_login(owner)
    return c_


def test_personal_flat_spans_all_my_workspaces(setup):
    resp = setup.get(f"/api/agents/schedules/week?start={START}")
    assert resp.status_code == 200, resp.content
    names = {i["schedule"]["name"] for i in resp.json()["items"]}
    assert names == {"A", "B"}  # alpha + beta; NOT ghost's C (gamma, not a member)


def test_personal_flat_is_refused_across_two_tenant_trees(setup):
    """A caller whose workspaces sit in two organisations must name one: the
    union would put one org's schedules beside another's."""
    Workspace.objects.filter(slug="beta").update(parent=None)
    resp = setup.get(f"/api/agents/schedules/week?start={START}")
    assert resp.status_code == 422, resp.content
    assert "alpha" in resp.json()["detail"] and "beta" in resp.json()["detail"]
    pinned = setup.get(f"/api/w/beta/agents/schedules/week?start={START}")
    assert {i["schedule"]["name"] for i in pinned.json()["items"]} == {"B"}


def test_tenant_pinned_returns_that_workspace_and_those_below(setup):
    """A pinned read covers the caller's workspaces below the pin:
    beta sits under alpha, so alpha's week includes it and beta's does not reach up."""
    resp = setup.get(f"/api/w/alpha/agents/schedules/week?start={START}")
    assert resp.status_code == 200, resp.content
    assert {i["schedule"]["name"] for i in resp.json()["items"]} == {"A", "B"}
    below = setup.get(f"/api/w/beta/agents/schedules/week?start={START}")
    assert {i["schedule"]["name"] for i in below.json()["items"]} == {"B"}


def test_fires_present_in_the_week(setup):
    resp = setup.get(f"/api/agents/schedules/week?start={START}")
    item = next(i for i in resp.json()["items"] if i["schedule"]["name"] == "A")
    # daily; the window over-fetches 8 days so no local-day fire is dropped on a
    # DST week (the client's dayIdx<7 guard trims the surplus back to 7 columns).
    assert len(item["fires"]) == 8
    assert item["workspace_slug"] == "alpha"


def test_mine_narrows_to_schedules_the_caller_created(setup):
    # setup's A/B were created by jj. Add a teammate (member of alpha) who creates
    # their own schedule; jj?mine=true must NOT see it, and the teammate?mine=true
    # sees ONLY theirs — the actually-personal calendar.
    teammate = User.objects.create_user("t", "t@dimagi.com", "pw")
    from apps.workspaces.models import Workspace, WorkspaceMembership
    wsvc.ensure_member(Workspace.objects.get(slug="alpha"), teammate, WorkspaceMembership.EDITOR)
    ss.create_schedule(teammate, "eva", dict(name="T", prompt="p", cron="0 9 * * *", timezone="UTC",
                                             enabled=True, routing="prefer_local", grace_minutes=120, notify=["inbox"]))

    # jj's default (all my workspaces) sees everyone's; mine=true sees only jj's.
    all_names = {i["schedule"]["name"] for i in setup.get(f"/api/agents/schedules/week?start={START}").json()["items"]}
    assert {"A", "B", "T"} <= all_names
    mine = {i["schedule"]["name"] for i in setup.get(f"/api/agents/schedules/week?start={START}&mine=true").json()["items"]}
    assert mine == {"A", "B"}  # not T

    tc = Client(); tc.force_login(teammate)
    tmine = {i["schedule"]["name"] for i in tc.get(f"/api/agents/schedules/week?start={START}&mine=true").json()["items"]}
    assert tmine == {"T"}


def test_created_by_is_recorded_and_serialized(setup):
    # The schedule 'A' was created by jj via the service — its creator is recorded.
    row = next(i for i in setup.get(f"/api/agents/schedules/week?start={START}").json()["items"]
               if i["schedule"]["name"] == "A")
    assert row["schedule"]["created_by_email"] == "jj@dimagi.com"
