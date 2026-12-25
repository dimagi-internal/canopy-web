"""A connection lent to agents in a team (or a division) through the organisation's app.

An agent in a workspace below the app's own may be lent a connection made with that app when its
workspace connects with it (`services.app_reaches`: it has no app of its own for the provider, and
the nearest ancestor that has one shares it with the workspaces below). The lender still has to
administer the agent. Nobody outside the team learns which of its agents it was lent to: the
owner's workspace records "an agent elsewhere", and the connection's lists show the same to an
admin of the owner agent who is not in the team (docs/architecture/teams.md).
"""
from __future__ import annotations

import pytest
from django.test import Client

from apps.agents.models import Agent
from apps.connections import recipients as rcpt
from apps.connections import services, sharing
from apps.events.models import Event
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.connections import ShareWorld, browser_share, refused, sf_app

pytestmark = pytest.mark.django_db


@built_once
def world():
    w = ShareWorld()
    w.app.shared_with_children = True
    w.app.save()
    w.team = teams.create(w.ws, "Virtual board", by=w.person).workspace
    w.pg = Agent.objects.create(slug="pg-ai", name="Paul Graham", workspace=w.team, owner=w.person)
    return w


def lend(world, conn, *agents):
    return sharing.share(conn, user=world.person, **browser_share(conn, world.person, world.person_priv,
                                                                   agents=list(agents)))


def test_an_agents_connection_is_lent_to_an_agent_in_a_team_below_the_app(world):
    conn = lend(world, world.evas(), world.eva, world.pg)
    assert {a.slug for a in rcpt.grants_in_force(conn)} == {"eva", "pg-ai"}
    assert conn.pk in rcpt.lent_in_force(world.pg, [conn])
    assert services.connection_for_agent(world.pg, conn.provider).pk == conn.pk


def test_a_persons_connection_is_lent_the_same_way(world):
    conn = lend(world, world.persons(), world.pg)
    assert [a.slug for a in rcpt.grants_in_force(conn)] == ["pg-ai"]


def test_an_app_not_shared_with_the_workspaces_below_reaches_no_team(world):
    world.app.shared_with_children = False
    world.app.save()
    assert not services.app_reaches(world.app, world.team.slug)
    conn = world.evas()
    refused(conn, world.person, "agent_outside_workspace",
            **browser_share(conn, world.person, world.person_priv, agents=[world.eva, world.pg]))


def test_a_grant_stops_when_the_app_stops_reaching_the_team(world):
    conn = lend(world, world.evas(), world.eva, world.pg)
    world.app.shared_with_children = False
    world.app.save()
    assert [a.slug for a in rcpt.grants_in_force(conn)] == ["eva"]


def test_a_workspace_with_its_own_app_is_not_reached_from_above(world):
    div = Workspace.objects.create(slug="div", display_name="Div", parent=world.ws, created_by=world.person)
    sf_app(div)
    assert not services.app_reaches(world.app, div.slug)
    assert services.app_reaches(world.app, world.ws.slug)
    assert services.app_reaches(world.app, world.team.slug)


def test_the_share_screen_offers_team_agents_only_to_someone_in_the_team(world):
    conn = world.evas()
    assert "pg-ai" in {a.slug for a in sharing._choosable(conn, world.person)}
    # ada administers eva but is not in the team: she is offered nothing in it.
    assert "pg-ai" not in {a.slug for a in sharing._choosable(conn, world.ada)}


def test_the_owners_workspace_never_names_the_team_agent(world):
    lend(world, world.evas(), world.eva, world.pg)
    outside = Event.objects.filter(workspace=world.ws, kind="connections.granted")
    assert outside.exists()
    assert not [e for e in outside if "pg-ai" in e.summary or "pg-ai" in str(e.payload)]
    inside = Event.objects.filter(workspace=world.team, kind="connections.granted")
    assert [e for e in inside if "pg-ai" in e.summary]


def test_the_owner_agents_admins_outside_the_team_see_an_agent_elsewhere(world):
    lend(world, world.evas(), world.eva, world.pg)
    WorkspaceMembership.objects.filter(workspace=world.ws, user=world.ada).update(role=WorkspaceMembership.EDITOR)

    def shared_with(user):
        c = Client()
        c.force_login(user)
        r = c.get("/api/agents/eva/connections", HTTP_X_CANOPY_WORKSPACE=world.ws.slug)
        assert r.status_code == 200, r.content
        body = r.content.decode()
        return body, r.json()["connections"][0]["shared_with"]

    body, seen = shared_with(world.ada)
    assert "pg-ai" not in body
    assert seen == [f"an agent {teams.ELSEWHERE}"]
    _, seen = shared_with(world.person)
    assert seen == ["pg-ai"]
