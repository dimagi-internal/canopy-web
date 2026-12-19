"""A connection shared with a TEAM (docs/architecture/vault-connections.md).

A team share is a standing intent: the signed statement still lists each agent, so an agent that joins
the team later waits for the next passkey share, and one that leaves stops at once. Outside the team the
share reads "a team elsewhere".
"""
from __future__ import annotations

import pytest
from django.test import Client

from apps.agents.models import Agent
from apps.connections import recipients as rcpt
from apps.connections import sharing
from apps.connections.models import ConnectionGrant, ConnectionTeamShare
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


def share(world, conn, agents, team_slugs=()):
    return sharing.share(conn, user=world.person, teams=list(team_slugs),
                         **browser_share(conn, world.person, world.person_priv, agents=list(agents)))


def test_sharing_with_a_team_lends_it_to_every_agent_through_the_team(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    assert ConnectionTeamShare.objects.filter(connection=conn, team=world.team).exists()
    assert {g.agent.slug: g.via_team_id for g in ConnectionGrant.objects.filter(connection=conn)} == {
        "adv-one": world.team.slug, "adv-two": world.team.slug}
    assert {a.slug for a in rcpt.grants_in_force(conn)} == {"eva", "adv-one", "adv-two"}
    [t] = sharing.team_shares(conn)
    assert t["agents"] == ["adv-one", "adv-two"] and t["waiting"] == [] and t["left"] == []
    assert [g.tool_classes for g in ConnectionGrant.objects.filter(connection=conn)] == [["read"], ["read"]]


def test_the_statement_must_list_every_agent_of_the_team(world):
    conn = world.evas()
    e = refused(conn, world.person, "team_agent_missing", teams=[world.team.slug],
                **browser_share(conn, world.person, world.person_priv, agents=[world.eva, world.a1]))
    assert "adv-two" in e.detail


def test_only_someone_in_the_team_may_share_with_it(world):
    conn = world.evas()
    with pytest.raises(sharing.WireError) as e:
        sharing._check_teams(conn, world.ada, [world.team.slug], [])
    assert e.value.code == "not_in_team"


def test_a_team_is_added_only_by_someone_who_administers_all_its_agents(world):
    op_agent = Agent.objects.create(slug="adv-three", name="Advisor Three", workspace=world.team, owner=world.op)
    WorkspaceMembership.objects.create(workspace=world.team, user=world.ada, role=WorkspaceMembership.EDITOR)
    conn = world.evas()
    with pytest.raises(sharing.WireError) as e:
        sharing._check_teams(conn, world.ada, [world.team.slug], [world.a1.pk, world.a2.pk, op_agent.pk])
    assert e.value.code == "not_an_admin"


def test_an_agent_that_joins_later_waits_for_the_next_share(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    late = Agent.objects.create(slug="adv-late", name="Late", workspace=world.team, owner=world.person)
    [t] = sharing.team_shares(conn)
    assert t["waiting"] == ["adv-late"]
    assert "adv-late" not in {a.slug for a in rcpt.grants_in_force(conn)}
    conn = share(world, conn, [world.eva, world.a1, world.a2, late], [world.team.slug])
    assert sharing.team_shares(conn)[0]["waiting"] == []
    assert ConnectionGrant.objects.get(connection=conn, agent=late).via_team_id == world.team.slug


def test_an_agent_that_leaves_the_team_stops_at_once(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    world.a2.workspace = world.ws
    world.a2.save()
    assert {a.slug for a in rcpt.grants_in_force(conn)} == {"eva", "adv-one"}
    assert conn.pk not in rcpt.lent_in_force(world.a2, [conn])
    assert sharing.team_shares(conn)[0]["left"] == ["adv-two"]


def test_dropping_the_team_ends_its_share(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    conn = share(world, conn, [world.eva, world.a1])
    assert not ConnectionTeamShare.objects.filter(connection=conn).exists()
    assert ConnectionGrant.objects.get(connection=conn, agent=world.a1).via_team_id is None
    assert not ConnectionGrant.objects.filter(connection=conn, agent=world.a2).exists()


def test_the_share_screen_offers_the_team(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    [t] = sharing.share_state(conn, world.person)["teams"]
    assert t["slug"] == world.team.slug and t["shared"] is True
    assert {a["slug"] for a in t["agents"]} == {"adv-one", "adv-two"}


def test_outside_the_team_the_share_reads_a_team_elsewhere(world):
    share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    WorkspaceMembership.objects.filter(workspace=world.ws, user=world.ada).update(role=WorkspaceMembership.EDITOR)

    def seen(user):
        c = Client()
        c.force_login(user)
        r = c.get("/api/agents/eva/connections", HTTP_X_CANOPY_WORKSPACE=world.ws.slug)
        assert r.status_code == 200, r.content
        return r.content.decode(), r.json()["connections"][0]["team_shares"]

    body, shares = seen(world.ada)
    assert world.team.slug not in body and "Board" not in body and "adv-one" not in body
    assert shares == [{"team": teams.ELSEWHERE, "name": f"a team {teams.ELSEWHERE}", "agents": [], "waiting": [],
                       "waiting_count": 0, "left": [], "tool_classes": ["read"]}]
    _, shares = seen(world.person)
    assert shares[0]["team"] == world.team.slug and shares[0]["agents"] == ["adv-one", "adv-two"]


def test_the_owners_workspace_records_a_team_elsewhere(world):
    share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    outside = Event.objects.filter(workspace=world.ws, kind="connections.team_shared")
    assert outside.exists()
    assert not [e for e in outside if world.team.slug in e.summary or world.team.slug in str(e.payload)]
    assert Event.objects.filter(workspace=world.team, kind="connections.team_shared").exists()


def test_a_team_share_sets_what_its_agents_may_do(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    c = Client()
    c.force_login(world.person)
    r = c.put(f"/api/connections/{conn.pk}/teams/{world.team.slug}/tools", {"tool_classes": ["read", "change"]},
              content_type="application/json", HTTP_X_CANOPY_WORKSPACE=world.ws.slug)
    assert r.status_code == 200, r.content
    assert ConnectionTeamShare.objects.get(connection=conn).tool_classes == ["read", "change"]
    assert {tuple(g.tool_classes) for g in ConnectionGrant.objects.filter(connection=conn)} == {("read", "change")}
    c.force_login(world.ada)
    r = c.put(f"/api/connections/{conn.pk}/teams/{world.team.slug}/tools", {"tool_classes": ["read"]},
              content_type="application/json", HTTP_X_CANOPY_WORKSPACE=world.ws.slug)
    assert r.status_code == 404


def test_a_share_that_does_not_name_teams_keeps_them(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    late = Agent.objects.create(slug="adv-late", name="Late", workspace=world.team, owner=world.person)
    # A reconnect's automatic re-share names what was signed before and says nothing of teams.
    conn = sharing.share(conn, user=world.person,
                         **browser_share(conn, world.person, world.person_priv, agents=[world.eva, world.a1, world.a2]))
    assert ConnectionTeamShare.objects.filter(connection=conn, team=world.team).exists()
    assert sharing.team_shares(conn)[0]["waiting"] == [late.slug]


def test_the_share_screen_says_which_team_agents_cannot_use_it_yet(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    # Nothing runs the advisors, so lending to them reached nothing yet: the page says so without unlocking.
    assert sharing.share_state(conn, world.person)["unreachable"] == [
        {"agent": "adv-one", "reason": "no_machine"}, {"agent": "adv-two", "reason": "no_machine"}]


def test_the_share_screen_never_names_an_unreachable_agent_in_a_team_the_viewer_left(world):
    conn = share(world, world.evas(), [world.eva, world.a1, world.a2], [world.team.slug])
    WorkspaceMembership.objects.filter(workspace=world.team, user=world.person).delete()
    assert {u["agent"] for u in rcpt.unreachable(conn)} >= {"adv-one", "adv-two"}
    assert all(u["agent"] not in {"adv-one", "adv-two"} for u in sharing.share_state(conn, world.person)["unreachable"])
