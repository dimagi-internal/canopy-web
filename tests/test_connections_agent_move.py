"""An agent's connection works only while the agent is in its app's workspace.

Connect already holds "an agent connects with its own workspace's app"; this pins
the use-time half (final review I1): a moved agent's old connection is
`not_connected` for its turns and absent from what the runner stages, and a grant
of it stops. A grant is in force only while the grantee is in the app's workspace
too (spec §3), so one across workspaces, or to a grantee that moved, does not
count. The move's dry run names what stops.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.agents import move
from apps.agents.models import Agent, AgentAdmin
from apps.connections import services, sharing
from apps.connections.models import Connection, ConnectionGrant
from apps.harness.models import Runner, RunnerAccessToken, RunnerAssignment, RunnerDeviceKey, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.connections import _stored, browser_share, in_force, sealed_to_owner, sf_app, vault_key

pytestmark = pytest.mark.django_db


@built_once
def user():
    return get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")


def _ws(user, slug):
    w = Workspace.objects.create(slug=slug, display_name=slug.upper(), created_by=user)
    WorkspaceMembership.objects.create(workspace=w, user=user, role=WorkspaceMembership.OWNER)
    return w


@built_once
def dimagi(user):
    return _ws(user, "dimagi")


@built_once
def x(user):
    return _ws(user, "x")


def _agent(ws, user, slug):
    a = Agent.objects.create(slug=slug, name=slug.title(), workspace=ws, owner=user)
    AgentAdmin.objects.get_or_create(agent=a, user=user)
    return a


def _moved(agent, dest):
    Agent.objects.filter(pk=agent.pk).update(workspace=dest)
    return Agent.objects.get(pk=agent.pk)


def test_a_moved_agents_old_connection_is_not_connected(user, dimagi, x):
    eva = _agent(dimagi, user, "eva")
    in_force(_stored({"agent": eva}, user, app=sf_app(dimagi)))
    assert services.connection_for_agent(eva, "salesforce")
    assert services.providers_for_agent(eva) == ["salesforce"]
    eva = _moved(eva, x)
    with pytest.raises(services.NotConnected):
        services.connection_for_agent(eva, "salesforce")
    assert services.providers_for_agent(eva) == []


def test_reconnecting_after_a_move_is_one_connection_not_ambiguous(user, dimagi, x):
    eva = _agent(dimagi, user, "eva")
    in_force(_stored({"agent": eva}, user, app=sf_app(dimagi)))
    eva = _moved(eva, x)
    here = in_force(_stored({"agent": eva}, user, app=sf_app(x)))
    assert services.connection_for_agent(eva, "salesforce").pk == here.pk


def test_a_grant_to_an_agent_outside_the_apps_workspace_is_not_in_force(user, dimagi, x):
    eva, echo = _agent(dimagi, user, "eva"), _agent(x, user, "echo")
    in_force(_stored({"agent": eva}, user, app=sf_app(dimagi)), echo, by=user)
    with pytest.raises(services.NotConnected):
        services.connection_for_agent(echo, "salesforce")
    assert services.providers_for_agent(echo) == []


def test_a_grant_stops_when_its_owner_moves(user, dimagi, x):
    eva, echo = _agent(dimagi, user, "eva"), _agent(dimagi, user, "echo")
    conn = in_force(_stored({"agent": eva}, user, app=sf_app(dimagi)), echo, by=user)
    assert services.connection_for_agent(echo, "salesforce").pk == conn.pk
    _moved(eva, x)
    with pytest.raises(services.NotConnected):
        services.connection_for_agent(echo, "salesforce")
    assert services.providers_for_agent(echo) == []


def test_a_grantee_that_moves_out_of_the_apps_workspace_loses_the_grant(user, dimagi, x):
    eva, echo = _agent(dimagi, user, "eva"), _agent(dimagi, user, "echo")
    conn = in_force(_stored({"agent": eva}, user, app=sf_app(dimagi)), echo, by=user)
    assert services.connection_for_agent(echo, "salesforce").pk == conn.pk
    echo = _moved(echo, x)
    with pytest.raises(services.NotConnected):
        services.connection_for_agent(echo, "salesforce")


def test_a_moved_agents_turn_lists_no_connection(user, dimagi, x):
    eva = _agent(dimagi, user, "eva")
    in_force(_stored({"agent": eva}, user, app=sf_app(dimagi)))
    assert services.providers_for_agent(eva) == ["salesforce"]  # it lists before the move, so its absence means something
    eva = _moved(eva, x)
    runner = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=user, workspace=x,
                                   last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    RunnerAssignment.objects.create(agent=eva, runner=runner, rank=0)
    key = RunnerDeviceKey.objects.create(runner=runner, kind=RunnerDeviceKey.SOFTWARE,
                                         jkt=uuid.uuid4().hex, status=RunnerDeviceKey.ACTIVE)
    raw, _ = RunnerAccessToken.mint(key)
    turn = Turn.objects.create(agent=eva, origin=Turn.ORIGIN_EMAIL, prompt="x",
                               idempotency_key=uuid.uuid4().hex, status=Turn.CLAIMED, claimed_by=runner)
    base = f"/api/harness/runners/{runner.pk}/turns/{turn.pk}"
    listed = Client().get(f"{base}/connections", HTTP_AUTHORIZATION=f"Bearer {raw}")
    assert listed.json() == {"providers": [], "temporary": []}


def test_the_move_dry_run_names_the_connections_that_stop(user, dimagi, x):
    eva, echo = _agent(dimagi, user, "eva"), _agent(dimagi, user, "echo")
    conn = _stored({"agent": eva}, user, app=sf_app(dimagi), account_label="eva@dimagi-ai.com")
    ConnectionGrant.objects.create(connection=conn, agent=echo, granted_by=user)
    p = move.plan(eva, x, by=user)
    stops = [s for s in p.stops_working if s["kind"] == "connections"]
    assert len(stops) == 1
    assert "Salesforce, shared with 1 agent(s)" in stops[0]["detail"]
    # Stored in the destination's Event: never the account or the grantees' slugs.
    assert "eva@dimagi-ai.com" not in stops[0]["detail"] and "echo" not in stops[0]["detail"]
    assert "'dimagi'" in stops[0]["detail"] and "'x'" in stops[0]["detail"]
    assert {"table": "connections.Connection", "rows": 1,
            "why": "made with 'dimagi's connection apps, which stay there"} in p.left_behind


def test_moving_writes_nothing_to_connections_and_moving_back_resumes(user, dimagi, x):
    eva = _agent(dimagi, user, "eva")
    conn = _stored({"agent": eva}, user, app=sf_app(dimagi))
    p = move.move(eva, x, by=user)
    assert any(s["kind"] == "connections" for s in p.stops_working)
    assert Connection.objects.get(pk=conn.pk).app.workspace_id == "dimagi"
    back = move.plan(Agent.objects.get(pk=eva.pk), dimagi, by=user)
    assert [s["kind"] for s in back.stops_working if s["kind"].startswith("connections")] == ["connections_resume"]


def test_an_agent_without_connections_adds_nothing_to_a_move(user, dimagi, x):
    eva = _agent(dimagi, user, "eva")
    p = move.plan(eva, x, by=user)
    assert not [s for s in p.stops_working if s["kind"].startswith("connections")]
    assert not [t for t in p.left_behind if t["table"] == "connections.Connection"]


def test_a_moved_agents_connection_cannot_be_shared(user, dimagi, x):
    priv = vault_key(user)
    eva, echo = _agent(dimagi, user, "eva"), _agent(dimagi, user, "echo")
    conn = sealed_to_owner({"agent": eva}, user, app=sf_app(dimagi))
    _moved(eva, x)
    with pytest.raises(sharing.WireError) as e:
        sharing.share(conn, user=user, **browser_share(conn, user, priv, agents=[eva, echo], to=[]))
    assert e.value.code == "agent_outside_workspace"
    assert not ConnectionGrant.objects.exists()


def test_disconnecting_a_moved_agents_connection_is_recorded_in_the_apps_workspace_too(user, dimagi, x):
    from apps.events.models import Event

    eva = _agent(dimagi, user, "eva")
    conn = _stored({"agent": eva}, user, app=sf_app(dimagi))
    _moved(eva, x)
    services.disconnect(Connection.objects.get(pk=conn.pk), by=user)
    kinds = set(Event.objects.filter(kind="connections.disconnected").values_list("workspace_id", flat=True))
    assert kinds == {"dimagi", "x"}


def test_moved_agent_loses_its_grants(django_capture_on_commit_callbacks):
    """A grant is in force only while the grantee is in the app's workspace (spec §3):
    moving the grantee out ends it. The dry run says so (never naming the lender or
    the account); the move deletes the grant, records `grant_revoked`, and once it
    commits drops the agent's boxes from the envelope."""
    from apps.events.models import Event
    from tests.fixtures.connections import ShareWorld

    world = ShareWorld()
    conn = world.shared(world.evas(), agents=[world.eva, world.echo])
    assert ("device", world.echo_box.ecdh_jkt) in zk_seal_targets(conn)
    x = _ws(world.person, "x")
    p = move.plan(world.echo, x, by=world.person)
    [stop] = [s for s in p.stops_working if s["kind"] == "connections_lent"]
    assert "1 connection(s) lent to it" in stop["detail"] and "Salesforce" in stop["detail"]
    assert "jj@dimagi.com" not in stop["detail"] and "eva" not in stop["detail"]
    assert ConnectionGrant.objects.filter(agent=world.echo).exists()  # the dry run wrote nothing

    with django_capture_on_commit_callbacks(execute=True):
        move.move(world.echo, x, by=world.person)
    assert not ConnectionGrant.objects.filter(agent=world.echo).exists()
    assert ("device", world.echo_box.ecdh_jkt) not in zk_seal_targets(conn)
    assert ("device", world.eva_box.ecdh_jkt) in zk_seal_targets(conn)
    revoked = [e for e in Event.objects.filter(kind="connections.grant_revoked")
               if e.payload.get("grantee") == "echo"]
    assert revoked and {e.payload["during"] for e in revoked} == {"moved"}


def zk_seal_targets(conn):
    from apps.agents.credentials import zk_seal

    return zk_seal.sealed_targets(Connection.objects.get(pk=conn.pk).sealed)
