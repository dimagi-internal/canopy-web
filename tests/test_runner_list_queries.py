"""The fleet list reads each box's `github.<slug>` checks in a fixed number of queries.

Every row's health asks which agents the box runs (`routing.agents_routed_to`) and
each agent's GitHub readiness (`delegations.readiness`). Asked row by row that is a
membership walk and a delegation read per (runner, agent) pair; the list reads them
once for the lot (`api_runners_fleet.prime_github_readiness`), with the same answer.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import routing
from apps.harness import runners as harness_runners
from apps.harness.models import Runner, RunnerAssignment, WorkspaceRunnerOrder
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.runners import online_runner

pytestmark = pytest.mark.django_db


@built_once
def fleet():
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    viewer = get_user_model().objects.create_user(username="vi", email="vi@dimagi.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=viewer, role=WorkspaceMembership.VIEWER)
    agents = [Agent.objects.create(slug=f"a{i}", name=f"A{i}", workspace=ws, owner=jj) for i in range(6)]
    return {"jj": jj, "viewer": viewer, "ws": ws, "agents": agents}


def _runner(fleet, i, *, owner=None, assign=True, **kw):
    r = online_runner(f"r{i}", owner or fleet["jj"], kind=kw.pop("kind", Runner.CLOUD), host=f"r{i}",
                      workspace=fleet["ws"],
                      health={"checks": [{"name": "disk", "status": "ok", "detail": ""}],
                              "received_at": timezone.now().isoformat()},
                      **kw)
    harness_runners.enroll_runner(r, "dimagi") if r.owner_id == fleet["jj"].pk else None
    if assign:
        for a in fleet["agents"]:
            RunnerAssignment.objects.create(agent=a, runner=r, rank=i, enabled=True)
    return r


def _list_queries(user) -> tuple[int, list]:
    c = Client()
    c.force_login(user)
    c.get("/api/harness/runners/")  # warm the session
    with CaptureQueriesContext(connection) as ctx:
        resp = c.get("/api/harness/runners/")
    assert resp.status_code == 200, resp.content
    return len(ctx.captured_queries), resp.json()


def test_the_list_costs_the_same_for_three_boxes_or_nine(fleet):
    for i in range(3):
        _runner(fleet, i)
    few, rows = _list_queries(fleet["jj"])
    assert {n for r in rows for n in r["health_checks"]} >= {f"github.a{i}" for i in range(6)}
    for i in range(3, 9):
        _runner(fleet, i)
    many, rows = _list_queries(fleet["jj"])
    assert len(rows) == 9
    assert many == few, (few, many)


def test_many_runners_route_the_same_agents_as_one_at_a_time(fleet):
    jj, agents = fleet["jj"], fleet["agents"]
    plain = _runner(fleet, 0)
    _runner(fleet, 1, assign=False)  # routes nothing
    one = _runner(fleet, 2, capabilities={"serves": {"kind": "agent", "slug": "a1"}})
    orphan = _runner(fleet, 3, owner=None)
    Runner.objects.filter(pk=orphan.pk).update(owner=None)
    viewers = _runner(fleet, 4, owner=fleet["viewer"])  # its owner may hold none of them
    follower = _runner(fleet, 5, assign=False)
    WorkspaceRunnerOrder.objects.create(workspace=fleet["ws"], runner=follower, rank=0, enabled=True)
    RunnerAssignment.objects.filter(runner=plain, agent=agents[2]).update(enabled=False)
    # No order of its own: it follows the workspace's, which lists `follower`.
    Agent.objects.create(slug="lone", name="Lone", workspace=fleet["ws"], owner=jj)
    rows = list(Runner.objects.all())
    bulk = routing.agents_routed_to_of(rows)
    for r in rows:
        assert [a.slug for a in bulk[r.pk]] == [a.slug for a in routing.agents_routed_to(r)], r.name
    assert [a.slug for a in bulk[one.pk]] == ["a1"]
    assert "a2" not in [a.slug for a in bulk[plain.pk]]
    assert bulk[viewers.pk] == []
    assert "lone" in [a.slug for a in bulk[follower.pk]]


def test_boxes_on_a_workspace_order_cost_the_same_three_or_nine(fleet):
    """Agents with no order of their own follow the workspace's. Each box on that
    order is asked which agents follow it, and the inherited orders and every owner's
    standing are read once for the lot, not once per box and per (box, agent) pair."""
    users = get_user_model().objects

    def box(i):
        owner = users.create_user(username=f"o{i}", email=f"o{i}@dimagi.com")
        WorkspaceMembership.objects.create(workspace=fleet["ws"], user=owner,
                                           role=WorkspaceMembership.OWNER if i % 2 else WorkspaceMembership.VIEWER)
        r = _runner(fleet, i, owner=owner, assign=False)
        WorkspaceRunnerOrder.objects.create(workspace=fleet["ws"], runner=r, rank=i, enabled=True)
        return r

    for i in range(3):
        box(i)
    few, rows = _list_queries(fleet["jj"])
    for i in range(3, 9):
        box(i)
    many, rows = _list_queries(fleet["jj"])
    assert len(rows) == 9
    assert many == few, (few, many)
    # The viewers' boxes may not hold the agents; the owners' boxes run all six.
    held = {r["name"]: {n for n in r["health_checks"] if n.startswith("github.")} for r in rows}
    assert held["r1"] == {f"github.a{i}" for i in range(6)} and held["r2"] == set()


def test_the_list_costs_the_same_for_six_agents_or_eighteen_with_tokens_lent(fleet):
    """Each agent a box runs has its `github.<slug>` check answered from its repos and its
    GitHub entry. Read per agent that was two queries and a membership walk for whoever lent
    it the token (prod: 32 + 32 + 14 on a list of 32 agents); the list reads them for all
    agents at once (`delegations.readiness_many`), with the same verdicts as one at a time."""
    from apps.agents.credentials import accounts, delegations
    from apps.agents.models import AgentCredential, RepoIdentity, VaultEntryAccount

    users = get_user_model().objects

    def agent(i):
        a = Agent.objects.create(slug=f"x{i}", name=f"X{i}", workspace=fleet["ws"], owner=fleet["jj"])
        lender = users.create_user(username=f"l{i}", email=f"l{i}@dimagi.com")
        WorkspaceMembership.objects.create(workspace=fleet["ws"], user=lender,
                                           role=WorkspaceMembership.OWNER if i % 2 else WorkspaceMembership.VIEWER)
        AgentCredential.objects.create(agent=a, name=accounts.GITHUB_ENTRY, provider="github",
                                       account=VaultEntryAccount.DELEGATED, delegated_by=lender,
                                       checks=[{"repo": "o/r", "ok": i % 3 != 0, "detail": "d"}])
        RepoIdentity.objects.create(agent=a, repo_slug=f"o/r{i}")
        return a

    for i in range(2):
        _runner(fleet, i)
    for i in range(6):
        agent(i)
    RunnerAssignment.objects.bulk_create([RunnerAssignment(agent=a, runner=r, rank=0, enabled=True)
                                          for a in Agent.objects.filter(slug__startswith="x")
                                          for r in Runner.objects.all()])
    few, _ = _list_queries(fleet["jj"])
    for i in range(6, 18):
        agent(i)
    RunnerAssignment.objects.bulk_create([RunnerAssignment(agent=a, runner=r, rank=0, enabled=True)
                                          for a in Agent.objects.filter(slug__startswith="x").exclude(
                                              runner_assignments__isnull=False)
                                          for r in Runner.objects.all()])
    many, rows = _list_queries(fleet["jj"])
    assert many == few, (few, many)
    xs = list(Agent.objects.filter(slug__startswith="x"))
    bulk = delegations.readiness_many(xs)
    assert {a.pk: delegations.readiness(a) for a in xs} == bulk
    assert {s for s, _ in bulk.values()} == {"ok", "fail"}
    checks = rows[0]["health_checks"]
    assert {checks[f"github.{a.slug}"]["status"] for a in xs} == {"ok", "fail"}
