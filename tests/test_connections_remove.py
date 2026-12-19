"""Taking an agent or a team off a connection, at once and with no passkey (docs/architecture/vault-connections.md).

canopy-web may always hand out less than the owner's signed statement allows: the grant goes, the machines are
pruned, and a `ConnectionGrantRemoval` row keeps the server from ever giving that agent the connection again from
the older statement that still names it. Only a fresh signed share that adds the agent on purpose does.
"""
from __future__ import annotations

import pytest
from django.test import Client

from apps.agents.credentials import zk_seal
from apps.agents.models import Agent, AgentAdmin
from apps.connections import recipients as rcpt
from apps.connections import sharing
from apps.connections.models import ConnectionGrant, ConnectionGrantRemoval, ConnectionTeamShare
from apps.events.models import Event
from apps.workspaces import teams
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.connections import ShareWorld, browser_share, refused

pytestmark = pytest.mark.django_db


@pytest.fixture
def world():
    w = ShareWorld()
    w.app.shared_with_children = True
    w.app.save()
    w.team = teams.create(w.ws, "Board", by=w.person).workspace
    w.a1 = Agent.objects.create(slug="adv-one", name="Advisor One", workspace=w.team, owner=w.person)
    w.a2 = Agent.objects.create(slug="adv-two", name="Advisor Two", workspace=w.team, owner=w.person)
    return w


def _client(user) -> Client:
    # No step-up: taking something off never needs a passkey.
    c = Client()
    c.force_login(user)
    return c


def _delete(world, user, conn, what: str):
    return _client(user).delete(f"/api/connections/{conn.pk}/{what}", HTTP_X_CANOPY_WORKSPACE=world.ws.slug)


def _share(world, conn, agents, team_slugs=None, add=()):
    return sharing.share(conn, user=world.person, teams=None if team_slugs is None else list(team_slugs),
                         add_agents=[str(a.pk) for a in add],
                         **browser_share(conn, world.person, world.person_priv, agents=list(agents)))


def _in_force(conn) -> set[str]:
    conn.refresh_from_db()
    return {a.slug for a in rcpt.grants_in_force(conn)}


# ---- one agent -----------------------------------------------------------------------------------------------

def test_taking_an_agent_off_stops_it_at_once_with_no_passkey(world):
    conn = world.shared(world.persons(), agents=[world.eva, world.echo])
    assert ("device", world.echo_box.ecdh_jkt) in zk_seal.sealed_targets(conn.sealed)
    r = _delete(world, world.person, conn, "grants/echo")
    assert r.status_code == 200, r.content
    assert _in_force(conn) == {"eva"}
    assert not ConnectionGrant.objects.filter(connection=conn, agent=world.echo).exists()
    assert ConnectionGrantRemoval.objects.filter(connection=conn, agent=world.echo, removed_by=world.person).exists()
    # Its machine is taken out of the stored sign-in, though the signed statement still names it.
    assert ("device", world.echo_box.ecdh_jkt) not in zk_seal.sealed_targets(conn.sealed)
    assert str(world.echo.pk) in conn.statement["agents"]
    # Nothing lists it as lent, or as a gap to fix.
    body = r.json()
    assert body["statement"]["agents"] == ["eva"]
    assert [u["agent"] for u in body["unreachable"]] == []
    assert Event.objects.filter(kind="connections.grant_revoked", payload__during="removed").exists()


def test_the_old_statement_never_gives_it_back(world):
    conn = world.shared(world.persons(), agents=[world.eva, world.echo])
    sharing.remove_agent(conn, user=world.person, slug="echo")
    # A reconnect's automatic re-share, or a tab opened before the removal, still names echo: refused.
    refused(conn, world.person, "agent_removed",
            **browser_share(conn, world.person, world.person_priv, agents=[world.eva, world.echo]))
    assert _in_force(conn) == {"eva"}
    assert not ConnectionGrant.objects.filter(connection=conn, agent=world.echo).exists()
    # The statement in force is the old one and still names echo; it reaches none of echo's machines.
    conn.refresh_from_db()
    assert str(world.echo.pk) in conn.statement["agents"]
    assert world.echo_box.ecdh_jkt not in {k.ecdh_jkt for k in rcpt.devices(conn)}
    assert rcpt.prune(conn) == []


def test_the_next_share_drops_it_and_the_removal_stays(world):
    conn = world.shared(world.persons(), agents=[world.eva, world.echo])
    sharing.remove_agent(conn, user=world.person, slug="echo")
    conn = _share(world, conn, [world.eva])
    assert conn.statement["agents"] == [str(world.eva.pk)]
    assert ConnectionGrantRemoval.objects.filter(connection=conn, agent=world.echo).exists()
    refused(conn, world.person, "agent_removed",
            **browser_share(conn, world.person, world.person_priv, agents=[world.eva, world.echo]))


def test_only_a_fresh_share_that_adds_it_on_purpose_gives_it_back(world):
    conn = world.shared(world.persons(), agents=[world.eva, world.echo])
    sharing.remove_agent(conn, user=world.person, slug="echo")
    conn = _share(world, conn, [world.eva, world.echo], add=[world.echo])
    assert _in_force(conn) == {"eva", "echo"}
    assert not ConnectionGrantRemoval.objects.filter(connection=conn).exists()


def test_who_may_take_an_agent_off(world):
    conn = world.shared(world.evas(), agents=[world.eva, world.echo])
    # ada administers eva (so she sees eva's connection) but not echo.
    assert _delete(world, world.ada, conn, "grants/echo").status_code == 404
    assert _in_force(conn) == {"eva", "echo"}
    # Nobody who cannot see it, and never the owner agent itself.
    stranger = type(world.person).objects.create_user(username="x", email="x@dimagi.com")
    assert _delete(world, stranger, conn, "grants/echo").status_code == 404
    assert _delete(world, world.person, conn, "grants/eva").status_code == 404
    assert _delete(world, world.person, conn, "grants/nobody").status_code == 404
    # An admin of echo may.
    assert _delete(world, world.op, conn, "grants/echo").status_code == 200
    assert _in_force(conn) == {"eva"}


def test_the_person_whose_connection_it_is_may_take_off_an_agent_they_no_longer_administer(world):
    conn = world.shared(world.persons(), agents=[world.eva, world.echo])
    AgentAdmin.objects.filter(agent=world.echo, user=world.person).delete()
    assert _delete(world, world.person, conn, "grants/echo").status_code == 200
    assert not ConnectionGrant.objects.filter(connection=conn, agent=world.echo).exists()


def test_an_agent_lent_through_a_shared_team_comes_off_with_the_team(world):
    conn = _share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    r = _delete(world, world.person, conn, "grants/adv-one")
    assert r.status_code == 409 and r.json()["error"] == "through_team"
    assert _in_force(conn) == {"eva", "adv-one", "adv-two"}


# ---- a team --------------------------------------------------------------------------------------------------

def test_taking_a_team_off_ends_every_lend_made_through_it(world):
    conn = _share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    r = _delete(world, world.person, conn, f"teams/{world.team.slug}")
    assert r.status_code == 200, r.content
    assert not ConnectionTeamShare.objects.filter(connection=conn).exists()
    assert _in_force(conn) == {"eva"}
    assert set(ConnectionGrantRemoval.objects.filter(connection=conn).values_list("agent__slug", flat=True)) == {
        "adv-one", "adv-two"}
    assert Event.objects.filter(workspace=world.team, kind="connections.team_unshared").exists()
    # The reconnect's re-share (no teams) still names them: refused.
    refused(conn, world.person, "agent_removed",
            **browser_share(conn, world.person, world.person_priv, agents=[world.eva, world.a1, world.a2]))
    # Shared with the team again on purpose, its agents are back.
    conn = _share(world, conn, [world.eva, world.a1, world.a2], [world.team.slug], add=[world.a1, world.a2])
    assert _in_force(conn) == {"eva", "adv-one", "adv-two"}
    assert ConnectionTeamShare.objects.filter(connection=conn, team=world.team).exists()


def test_taking_a_team_off_takes_those_that_left_it_too(world):
    conn = _share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    world.a2.workspace = world.ws
    world.a2.save()
    sharing.remove_team(conn, user=world.person, team=world.team.slug)
    assert not ConnectionGrant.objects.filter(connection=conn).exists()


def test_only_someone_in_the_team_takes_it_off_and_nobody_else_learns_it_is_there(world):
    conn = _share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    # ada administers eva and both advisors, but is not in the team.
    for a in (world.a1, world.a2):
        AgentAdmin.objects.create(agent=a, user=world.ada)
    for what in (f"teams/{world.team.slug}", "teams/no-such-team", "grants/adv-one", "grants/adv-two"):
        r = _delete(world, world.ada, conn, what)
        assert r.status_code == 404, what
        # What was asked for comes back in the 404; nothing else does.
        text = r.content.decode().replace(what, "")
        assert world.team.slug not in text and "Board" not in text
    assert _in_force(conn) == {"eva", "adv-one", "adv-two"}


# ---- what the page reads -------------------------------------------------------------------------------------

def test_the_share_state_lists_who_has_it_and_who_was_taken_off(world):
    conn = _share(world, world.evas(), [world.eva, world.echo, world.a1, world.a2], [world.team.slug])
    sharing.remove_agent(conn, user=world.person, slug="echo")
    st = sharing.share_state(conn, world.person)
    assert {(g["slug"], g["via_team"], g["may_remove"]) for g in st["granted"]} == {
        ("adv-one", world.team.slug, True), ("adv-two", world.team.slug, True)}
    assert st["removed"] == [str(world.echo.pk)]
    assert st["teams_elsewhere"] == 0


def test_the_share_state_conceals_a_team_the_viewer_is_not_in(world):
    conn = _share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    WorkspaceMembership.objects.filter(workspace=world.team, user=world.person).delete()
    st = sharing.share_state(conn, world.person)
    assert st["teams_elsewhere"] == 1
    assert all(g["id"] == "" and g["slug"] == "" and g["via_team"] == teams.ELSEWHERE and not g["may_remove"]
               for g in st["granted"])
    assert "adv-one" not in str(st["granted"]) and world.team.slug not in str(st["granted"])
