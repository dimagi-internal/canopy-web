"""A turn's reach reads the fleet-wide facts once, not once per box.

`claim.turn_reach` runs for every status a session publishes, and the runner's report
publishes one; it asks every box in the fleet whether it could take the turn. Each box
used to re-read the queued agents, the orders listing it and its owner's opt-in
(`SLOW_REQUEST repeats=` showed ~30 of each on POST runners/<id>/sessions).
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import claim
from apps.harness.models import Runner, Turn, WorkspaceRunnerOrder
from apps.harness.models.runner import ProjectOptIn
from apps.harness.testing import enrolled
from apps.workspaces import request_memo
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


@pytest.fixture
def world():
    owner = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    ProjectOptIn.objects.create(user=owner, everything=True, projects=[])
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws)
    Turn.objects.create(agent=agent, workspace=ws, origin=Turn.ORIGIN_API,
                        idempotency_key="a1", prompt="hi")
    turn = Turn.objects.create(project="canopy-web", workspace=ws, origin=Turn.ORIGIN_API,
                               idempotency_key="p1", prompt="fix it")
    return owner, ws, turn


def _boxes(owner, ws, n, start=0):
    for i in range(start, start + n):
        r = enrolled(Runner.objects.create(
            name=f"box{i}", kind=Runner.EMDASH, host=f"box{i}", owner=owner,
            status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
            capabilities={"projects": ["canopy-web"]}))
        WorkspaceRunnerOrder.objects.create(workspace=ws, runner=r, rank=i)


def _queries(turn) -> list[str]:
    with request_memo.scope(), CaptureQueriesContext(connection) as ctx:
        claim.turn_reach(turn)
    return [q["sql"] for q in ctx.captured_queries]


def _shapes(sqls, table):
    return sum(1 for s in sqls if f'FROM "{table}"' in s)


def test_the_fleet_wide_reads_do_not_grow_with_the_fleet(world):
    owner, ws, turn = world
    _boxes(owner, ws, 2)
    few = _queries(turn)
    _boxes(owner, ws, 6, start=2)
    many = _queries(turn)
    for table in ("project_opt_ins", "harness_workspacerunnerorder"):
        assert _shapes(many, table) == _shapes(few, table), table
    queued = [s for s in many if '"harness_turn"."status" = ' in s and '"agent_id"' in s
              and "DISTINCT" in s]
    assert len(queued) <= 1
