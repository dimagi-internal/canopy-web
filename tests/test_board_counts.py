"""One board rule for every per-agent count.

An agent's board is `services.agent_tasks_q` — the tasks it is assigned and
the ones it filed that no agent is assigned. `services.board_counts` is the
one grouped count over it that the Agents table and Fleet health read, and
each agent's numbers are scoped to its home workspace's tree, which is where
its own page (and so the list each number links to) lives.
"""
import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from apps.agents import services
from apps.agents.models import Agent, AgentProject, AgentTask
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def world():
    u = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    root = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=u)
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=u, parent=root)
    commcare = Workspace.objects.create(slug="commcare", display_name="CommCare", created_by=u, parent=root)
    for ws in (root, connect, commcare):
        WorkspaceMembership.objects.create(user=u, workspace=ws, role=WorkspaceMembership.OWNER)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=connect, owner=u)
    client = Client()
    client.force_login(u)
    return client, u, hal, commcare


def test_board_counts_is_agent_tasks_q(world):
    """The grouped count holds exactly the tasks `agent_tasks_q` selects."""
    _, u, hal, _ = world
    other = Agent.objects.create(slug="ada", name="Ada", workspace=hal.workspace, owner=u)
    AgentTask.objects.create(agent=hal, title="assigned")
    AgentTask.objects.create(created_by_agent=hal, workspace=hal.workspace, title="filed, nobody assigned")
    AgentTask.objects.create(agent=other, created_by_agent=hal, title="filed for ada: ada's board")
    AgentTask.objects.create(workspace=hal.workspace, title="nobody's")

    counts = services.board_counts(AgentTask.objects.all(), [hal, other])
    for agent in (hal, other):
        assert counts.get(agent.pk, 0) == AgentTask.objects.filter(services.agent_tasks_q(agent)).count()
    assert counts == {hal.pk: 2, other.pk: 1}


def test_the_roster_counts_an_agent_in_its_home_workspace_only(world):
    """Pinned to the parent, the Agents table spans every workspace; an agent's
    row links to its page in its HOME workspace, whose Tasks tab lists that
    workspace's tree. A task on its board in a sibling workspace is in neither."""
    client, u, hal, commcare = world
    AgentTask.objects.create(agent=hal, title="home", status="todo")
    AgentTask.objects.create(agent=hal, workspace=commcare, title="sibling", status="todo", waiting_on_user=u)

    row = next(r for r in client.get("/api/w/dimagi/agent-roster/").json() if r["slug"] == "hal")
    assert row["url"] == "/w/connect/agents/hal"
    page = client.get("/api/w/connect/tasks/count/", {"agent": "hal", "category": "triage,backlog,unstarted,started"})
    assert row["open_tasks"] == page.json()["count"] == 1
    waiting = client.get("/api/w/connect/tasks/count/", {"agent": "hal", "waiting": "me"}).json()["count"]
    assert row["waiting_on_you"] == waiting == 0


def test_home_scopes_reach_the_workspaces_below_an_agents_home(world):
    """An agent homed in the root counts its board in the workspaces below it
    the caller may list — and only those; one homed in a child stops there."""
    _, u, hal, commcare = world
    root = Workspace.objects.get(slug="dimagi")
    grandchild = Workspace.objects.create(slug="cc-kenya", display_name="Kenya", created_by=u, parent=commcare)
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=root, owner=u)
    within = {"dimagi", "connect", "commcare", "cc-kenya"}
    scopes = services.home_scopes([ada, hal], within)
    assert scopes == {ada.pk: within, hal.pk: {"connect"}}
    assert services.home_scopes([ada], within - {"cc-kenya"})[ada.pk] == {"dimagi", "connect", "commcare"}

    AgentTask.objects.create(agent=ada, workspace=grandchild, title="two levels down", status="todo")
    AgentTask.objects.create(agent=ada, title="home", status="todo")
    assert services.board_counts(AgentTask.objects.all(), [ada], scopes=scopes) == {ada.pk: 2}
    narrowed = services.home_scopes([ada], {"dimagi"})
    assert services.board_counts(AgentTask.objects.all(), [ada], scopes=narrowed) == {ada.pk: 1}


def _queries(client, path, **params) -> int:
    with CaptureQueriesContext(connection) as ctx:
        r = client.get(path, params)
    assert r.status_code == 200, r.content
    return len(ctx.captured_queries)


def _more_agents(u, ws, n: int, start: int = 0):
    for i in range(start, start + n):
        a = Agent.objects.create(slug=f"a{i}", name=f"A{i}", workspace=ws, owner=u)
        p = AgentProject.objects.create(agent=a, ext_id="P1", name=f"P{i}", status="active")
        p.member_agents.add(a)
        AgentTask.objects.create(agent=a, title="open", status="todo", project=p)
        AgentTask.objects.create(agent=a, title="on you", status="todo", project=p, waiting_on_user=u)
        AgentTask.objects.create(created_by_agent=a, workspace=ws, title="filed", status="todo", ask_kind="question")


def test_the_roster_reads_a_fixed_number_of_queries(world):
    client, u, hal, _ = world
    _more_agents(u, hal.workspace, 2)
    few = _queries(client, "/api/w/dimagi/agent-roster/")
    _more_agents(u, hal.workspace, 6, start=2)
    assert _queries(client, "/api/w/dimagi/agent-roster/") == few


@pytest.mark.parametrize("path", ["/api/w/dimagi/projects/", "/api/me/projects/", "/api/w/connect/agents/a0/projects/"])
def test_project_lists_read_a_fixed_number_of_queries(world, path):
    client, u, hal, _ = world
    _more_agents(u, hal.workspace, 2)
    AgentProject.objects.filter(agent__slug__in=["a0", "a1"]).update(owner_user=u)
    for p in AgentProject.objects.all():
        p.member_agents.add(Agent.objects.get(slug="a0"))
    few = _queries(client, path, status="")
    _more_agents(u, hal.workspace, 6, start=2)
    AgentProject.objects.update(owner_user=u)
    for p in AgentProject.objects.all():
        p.member_agents.add(Agent.objects.get(slug="a0"))
    assert _queries(client, path, status="") == few
