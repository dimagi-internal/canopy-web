"""What a team's agents are told about it: its purpose, and who else is in it (apps/agents/team_context.py)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User

from apps.agents import team_context
from apps.agents.models import Agent
from apps.harness import caller_context
from apps.harness.models import Turn
from apps.workspaces import services as wsvc
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.personal_project_world import _client

pytestmark = pytest.mark.django_db
J = "application/json"


@built_once
def world():
    boss = User.objects.create_user("boss", "boss@dimagi.com", "pw", first_name="Bo", last_name="Ss")
    above = User.objects.create_user("above", "above@dimagi.com", "pw")
    reader = User.objects.create_user("reader", "reader@dimagi.com", "pw")
    org = Workspace.objects.create(slug="org", display_name="Org", created_by=boss)
    for u in (boss, above):
        WorkspaceMembership.objects.create(user=u, workspace=org, role=WorkspaceMembership.OWNER)
    wsvc.ensure_member(org, reader)
    team = teams.create(org, "Board", by=boss).workspace
    WorkspaceMembership.objects.create(user=reader, workspace=team, role=WorkspaceMembership.VIEWER)
    agents = {}
    for name, does in (("ben", "The CEO's hard call."), ("warren", "Cash and candour.")):
        login = User.objects.create_user(name, f"{name}@adv.test", "pw")
        wsvc.ensure_member(team, login)
        agents[name] = Agent.objects.create(slug=name, name=name.title(), workspace=team, owner=boss, user=login,
                                            email=f"{name}@adv.test", description=does)
    outside = Agent.objects.create(slug="eva", name="Eva", workspace=org, owner=boss)
    return SimpleNamespace(boss=boss, above=above, reader=reader, org=org, team=team, outside=outside, **agents)


def _put(user, team, purpose):
    return _client(user).put(f"/api/workspaces/{team.slug}/team/purpose", {"purpose": purpose}, content_type=J)


def test_an_agent_is_told_the_purpose_and_who_else_is_in_the_team(world):
    assert _put(world.boss, world.team, "  Advice on decks.  ").json()["purpose"] == "Advice on decks."
    world.ben.refresh_from_db()
    told = team_context.for_agent(world.ben)
    assert (told["name"], told["purpose"], told["address"]) == ("Board", "Advice on decks.", "")
    assert told["agents"] == [{"slug": "warren", "name": "Warren", "email": "warren@adv.test",
                               "description": "Cash and candour."}]
    assert [p["email"] for p in told["people"]] == ["boss@dimagi.com", "reader@dimagi.com"]
    assert told["people"][0]["name"] == "Bo Ss"


def test_a_new_member_is_known_to_the_others_at_once(world):
    Agent.objects.create(slug="atul", name="Atul", workspace=world.team, owner=world.boss,
                         description="The clinic.\n" * 60)
    told = {a["slug"]: a for a in team_context.for_agent(world.ben)["agents"]}
    assert set(told) == {"atul", "warren"}
    assert len(told["atul"]["description"]) <= team_context.DESCRIPTION_MAX and "\n" not in told["atul"]["description"]


def test_an_agent_of_a_workspace_is_told_of_no_team(world):
    assert team_context.for_agent(world.outside) is None


def test_the_envelope_carries_it_for_a_member_and_not_for_someone_outside(world):
    turn = Turn.objects.create(agent=world.ben, prompt="hi", origin="api", idempotency_key="t1",
                               initiator_kind="user", initiator_user=world.boss, initiator_assurance="session")
    env = caller_context.build(turn)
    assert env["relationship"] == caller_context.OWNER and env["team"]["name"] == "Board"
    assert caller_context._team(world.ben, caller_context.CONTACT) is None


def test_only_the_teams_owners_and_admins_say_what_it_is_for(world):
    assert _put(world.reader, world.team, "mine").status_code == 403
    assert _put(world.above, world.team, "mine").status_code == 404  # outside it: no such team
    assert _put(world.boss, world.org, "mine").status_code == 422  # a workspace has none
    assert _put(world.boss, world.team, "x" * 601).status_code == 422
    world.team.refresh_from_db()
    assert world.team.purpose == ""
