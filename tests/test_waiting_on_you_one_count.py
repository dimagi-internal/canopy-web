"""One "Waiting on you" number everywhere.

Home (`/api/me/attention/`), the Waiting tab it links to
(`GET /api/me/tasks/?waiting=me`) and the live supervisor's headline (the
socket snapshot's `total_waiting`) all read `services.waiting_on_you`. The
snapshot used to count tasks waiting on ANYONE, only those assigned to an
agent, one query per agent — so the headline and the list it opens disagreed.
"""
import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents import services
from apps.agents.models import Agent, AgentTask
from apps.realtime.snapshot import supervisor_snapshot
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def world():
    u = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    other = User.objects.create_user("andrea", "andrea@dimagi.com", "pw")
    root = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=u)
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=u, parent=root)
    elsewhere = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=other)
    # An owner of the root: `connect` is theirs by inheritance, with no row of its own.
    WorkspaceMembership.objects.create(user=u, workspace=root, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=other, workspace=elsewhere, role=WorkspaceMembership.OWNER)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=root, owner=u)
    stranger = Agent.objects.create(slug="stranger", name="Stranger", workspace=elsewhere, owner=other)
    client = Client()
    client.force_login(u)
    return client, u, other, hal, stranger, root, connect, elsewhere


def _mix(u, other, hal, stranger, root, connect, elsewhere):
    """Four tasks wait on `u`; the rest wait on someone else, nobody, or are elsewhere."""
    AgentTask.objects.create(agent=hal, title="parked on you", status="todo", waiting_on_user=u)
    AgentTask.objects.create(created_by_agent=hal, workspace=root, title="filed by hal, nobody assigned",
                             status="todo", waiting_on_user=u)
    AgentTask.objects.create(workspace=root, title="unrouted ask", status="todo", ask_kind="question")
    AgentTask.objects.create(agent=hal, workspace=connect, title="below the root", status="todo",
                             waiting_on_user=u)
    # Not on you:
    AgentTask.objects.create(agent=hal, title="parked on andrea", status="todo", waiting_on_user=other)
    AgentTask.objects.create(agent=hal, title="answered", status="todo", ask_kind="review",
                             ask_closed_at=timezone.now())
    AgentTask.objects.create(agent=hal, title="done", status="done", waiting_on_user=u)
    AgentTask.objects.create(workspace=elsewhere, title="another tenant's unrouted ask", status="todo",
                             ask_kind="question")
    AgentTask.objects.create(agent=stranger, title="another tenant's", status="todo", ask_kind="review")


def test_the_supervisor_headline_is_the_list_it_opens_and_homes_count(world):
    client, u, other, hal, stranger, root, connect, elsewhere = world
    _mix(u, other, hal, stranger, root, connect, elsewhere)

    listed = client.get("/api/me/tasks/", {"waiting": "me"})
    assert listed.status_code == 200, listed.content
    titles = {t["title"] for t in listed.json()}
    assert titles == {"parked on you", "filed by hal, nobody assigned", "unrouted ask", "below the root"}

    att = client.get("/api/me/attention/").json()
    home = [r for k in ("now", "quiet", "hidden") for r in att[k] if r["kind"] == "task"]

    snap = supervisor_snapshot(u)
    assert snap["total_waiting"] == len(titles) == len(home) == 4
    # Per agent: hal's board in its home tree — the unrouted ask is on no board,
    # so the total is the set, not the sum.
    assert snap["waiting"] == {"hal": 3}
    total, per_agent = services.waiting_on_you_counts(u, [hal], within={"dimagi", "connect"})
    assert (total, per_agent) == (4, {hal.pk: 3})


def test_the_roster_and_the_snapshot_agree_per_agent(world):
    client, u, other, hal, stranger, root, connect, elsewhere = world
    _mix(u, other, hal, stranger, root, connect, elsewhere)
    row = next(r for r in client.get("/api/w/dimagi/agent-roster/").json() if r["slug"] == "hal")
    assert row["waiting_on_you"] == supervisor_snapshot(u)["waiting"]["hal"] == 3


def _snapshot_queries(u) -> int:
    with CaptureQueriesContext(connection) as ctx:
        supervisor_snapshot(u)
    return len(ctx.captured_queries)


def test_the_snapshot_reads_a_fixed_number_of_queries(world):
    _, u, _, hal, _, root, _, _ = world
    AgentTask.objects.create(agent=hal, title="on you", status="todo", waiting_on_user=u)
    one = _snapshot_queries(u)
    for i in range(6):
        a = Agent.objects.create(slug=f"a{i}", name=f"A{i}", workspace=root, owner=u)
        AgentTask.objects.create(agent=a, title="on you", status="todo", waiting_on_user=u)
    assert _snapshot_queries(u) == one
    assert supervisor_snapshot(u)["total_waiting"] == 7
