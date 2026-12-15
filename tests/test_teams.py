"""Making a team, who may be in it, and what leaving the organisation takes with it (docs/architecture/teams.md)."""
from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command

from apps.agents import roleadmin, turn_context
from apps.agents.models import Agent
from apps.workspaces import services as wsvc
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceInvite, WorkspaceMembership
from tests.fixtures.personal_project_world import _client

pytestmark = pytest.mark.django_db
J = "application/json"
R = WorkspaceMembership


def _user(name: str) -> User:
    return User.objects.create_user(name, f"{name}@dimagi.com", "pw")


@pytest.fixture()
def org():
    boss, ed, other = _user("boss"), _user("ed"), _user("other")
    root = Workspace.objects.create(slug="org", display_name="Org", created_by=boss)
    strategy = Workspace.objects.create(slug="strategy", display_name="Strategy", created_by=boss, parent=root)
    R.objects.create(user=boss, workspace=root, role=R.OWNER)
    R.objects.create(user=other, workspace=root, role=R.OWNER)
    R.objects.create(user=ed, workspace=root, role=R.EDITOR)
    return {"boss": boss, "ed": ed, "other": other, "root": root, "strategy": strategy}


def _make(org, name="Virtual board", user="boss") -> dict:
    r = _client(org[user]).post("/api/workspaces/strategy/teams", {"name": name}, content_type=J)
    assert r.status_code == 201, r.content
    return r.json()


def _add(org, team, user, role="editor", by="boss"):
    return _client(org[by]).post(f"/api/workspaces/{team}/members/", {"user_id": user.pk, "role": role}, content_type=J)


def test_a_team_starts_with_its_maker_alone_and_the_other_owner_outside(org):
    team = _make(org)
    assert re.fullmatch(r"strategy-virtual-board-[0-9a-f]{4}", team["slug"])
    assert (team["workspace"], team["role"], team["people"], team["agents"]) == ("strategy", "owner", 1, 0)
    assert [t["name"] for t in _client(org["boss"]).get("/api/workspaces/strategy/teams").json()] == ["Virtual board"]
    other = _client(org["other"])
    assert other.get("/api/workspaces/strategy/teams").json() == []
    assert other.get(f"/api/workspaces/{team['slug']}/").status_code == 404
    # A second team of the same name is made beside it: its slug has the same shape, so it says nothing of the first.
    assert re.fullmatch(r"strategy-virtual-board-[0-9a-f]{4}", _make(org, user="other")["slug"])


def test_its_access_lines_say_this_team_and_not_a_slug(org):
    slug = _make(org)["slug"]
    lines = _client(org["boss"]).get(f"/api/workspaces/{slug}/agent-defaults").json()["lines"]
    assert [ln["who"] for ln in lines] == ["Everyone in this team", "Everyone in this team, editor or above"]


def test_making_a_team_takes_managing_the_workspace(org):
    R.objects.create(user=org["ed"], workspace=org["strategy"], role=R.EDITOR)
    assert _client(org["ed"]).post("/api/workspaces/strategy/teams", {"name": "x"}, content_type=J).status_code == 403
    assert _client(_user("nobody")).post("/api/workspaces/strategy/teams", {"name": "x"}, content_type=J).status_code == 404
    assert _client(org["boss"]).post("/api/workspaces/strategy/teams", {"name": " "}, content_type=J).status_code == 422


def test_people_and_agents_already_in_the_organisation_are_added_and_nobody_else(org):
    slug = _make(org)["slug"]
    login = _user("advisor")
    agent = Agent.objects.create(slug="advisor", name="Advisor", workspace=org["root"], owner=org["boss"], user=login)
    R.objects.create(user=login, workspace=org["root"], role=R.EDITOR)
    stranger = _user("stranger")
    found = _client(org["boss"]).get(f"/api/workspaces/{slug}/team-candidates").json()
    assert {(c["email"], c["agent_slug"]) for c in found} == {
        ("ed@dimagi.com", ""), ("other@dimagi.com", ""), ("advisor@dimagi.com", "advisor")}
    assert _add(org, slug, org["ed"]).status_code == 201 and _add(org, slug, login).status_code == 201
    assert _add(org, slug, stranger).status_code == 404
    r = _client(org["boss"]).post(f"/api/workspaces/{slug}/invites/", {"email": "x@else.org", "role": "editor"}, content_type=J)
    assert r.status_code == 422 and not WorkspaceInvite.objects.exists()
    assert _client(org["ed"]).get(f"/api/workspaces/{slug}/team-candidates").status_code == 403
    assert _client(org["boss"]).get("/api/workspaces/strategy/team-candidates").status_code == 422
    # Moved in, the agent answers the team, and no longer the organisation.
    r = _client(org["boss"]).post(f"/api/agents/{agent.slug}/move", {"workspace": slug}, content_type=J)
    assert r.status_code == 200, r.content
    agent.refresh_from_db()
    assert agent.workspace_id == slug
    assert turn_context.for_asker(agent, org["ed"], verified=True).access == "full"
    assert turn_context.for_asker(agent, org["other"], verified=True).refused
    assert _client(org["boss"]).get("/api/workspaces/strategy/teams").json()[0] | {"created_at": ""} == {
        "slug": slug, "name": "Virtual board", "workspace": "strategy", "role": "owner", "people": 2, "agents": 1,
        "created_at": ""}


def test_agents_in_one_team_may_ask_each_other(org):
    slug = _make(org)["slug"]
    team = Workspace.objects.get(slug=slug)
    agents = []
    for name in ("pg", "ben"):
        login = _user(name)
        wsvc.ensure_member(team, login)
        agents.append(Agent.objects.create(slug=name, name=name, workspace=team, owner=org["boss"], user=login))
    assert turn_context.for_asker(agents[0], agents[1].user, verified=True).access == "full"


def test_a_team_holds_nothing_and_stays_where_it_is(org):
    slug = _make(org)["slug"]
    c = _client(org["boss"])
    assert c.post("/api/workspaces/", {"slug": "below", "display_name": "B", "parent": slug}, content_type=J).status_code == 422
    assert c.post(f"/api/workspaces/{slug}/teams", {"name": "x"}, content_type=J).status_code == 422
    assert c.put(f"/api/workspaces/{slug}/parent", {"parent": None}, content_type=J).status_code == 422
    team = Workspace.objects.get(slug=slug)
    for field, value in (("kind", Workspace.WORKSPACE), ("parent", None)):
        with pytest.raises(ValidationError):
            setattr(team, field, value)
            team.save()
        team.refresh_from_db()
    with pytest.raises(roleadmin.RoleError):
        roleadmin._check_key(slug, "own_role")
    # The workspace it is in cannot be deleted around it, and the refusal does not name it.
    r = _client(org["other"]).delete("/api/workspaces/strategy/")
    assert r.status_code == 409 and "virtual" not in r.content.decode()
    assert c.delete(f"/api/workspaces/{slug}/").status_code == 204


def test_a_teams_last_owner_cannot_step_down_because_someone_above_owns_the_workspace(org):
    slug = _make(org)["slug"]
    _add(org, slug, org["ed"])
    c = _client(org["boss"])
    assert c.delete(f"/api/workspaces/{slug}/members/{org['boss'].pk}/").status_code == 400
    assert c.patch(f"/api/workspaces/{slug}/members/{org['boss'].pk}/", {"role": "viewer"}, content_type=J).status_code == 400


def test_leaving_the_organisation_leaves_its_teams_and_the_team_keeps_an_owner(org):
    slug = _make(org)["slug"]
    login = _user("advisor")
    team = Workspace.objects.get(slug=slug)
    wsvc.ensure_member(team, login, R.ADMIN)
    Agent.objects.create(slug="advisor", name="Advisor", workspace=team, owner=org["boss"], user=login)
    _add(org, slug, org["ed"])
    R.objects.create(user=org["boss"], workspace=org["strategy"], role=R.VIEWER)
    c = _client(org["other"])
    assert c.delete(f"/api/workspaces/org/members/{org['boss'].pk}/").status_code == 204
    assert wsvc.member_role(org["boss"], slug) == "owner"  # still in Strategy, so still in the organisation
    assert c.delete(f"/api/workspaces/strategy/members/{org['boss'].pk}/").status_code == 204
    assert wsvc.member_role(org["boss"], slug) is None
    assert wsvc.member_role(org["ed"], slug) == "owner"  # the person, not the agent's higher-ranked login
    assert wsvc.member_role(org["other"], slug) is None


def test_an_agents_login_stays_in_and_can_rejoin_the_team_it_lives_in(org):
    slug = _make(org)["slug"]
    team = Workspace.objects.get(slug=slug)
    login = _user("advisor")
    R.objects.create(user=login, workspace=org["root"], role=R.EDITOR)
    Agent.objects.create(slug="advisor", name="Advisor", workspace=team, owner=org["boss"], user=login)
    wsvc.ensure_member(team, login, R.VIEWER)
    stray = _user("stray")
    Agent.objects.create(slug="stray", name="Stray", workspace=org["root"], owner=org["boss"], user=stray)
    wsvc.ensure_member(team, stray, R.VIEWER)
    R.objects.create(user=stray, workspace=org["root"], role=R.EDITOR)
    c = _client(org["boss"])
    assert c.delete(f"/api/workspaces/org/members/{login.pk}/").status_code == 204
    assert c.delete(f"/api/workspaces/org/members/{stray.pk}/").status_code == 204
    assert wsvc.member_role(login, slug) == "viewer"  # its agent lives here
    assert wsvc.member_role(stray, slug) is None  # its agent lives elsewhere
    assert c.delete(f"/api/workspaces/{slug}/members/{login.pk}/").status_code == 204
    found = [x["email"] for x in c.get(f"/api/workspaces/{slug}/team-candidates").json()]
    assert found.count("advisor@dimagi.com") == 1
    assert _add(org, slug, login, role="viewer").status_code == 201
    assert _add(org, slug, stray, role="viewer").status_code == 404


def test_an_operator_names_an_owner_only_for_a_team_without_one(org):
    slug = _make(org)["slug"]
    with pytest.raises(CommandError):
        call_command("team_owner", slug, "ed@dimagi.com")
    R.objects.filter(workspace_id=slug).delete()
    _user("stranger")
    with pytest.raises(CommandError):
        call_command("team_owner", slug, "stranger@dimagi.com")
    call_command("team_owner", slug, "ed@dimagi.com")
    assert wsvc.member_role(org["ed"], slug) == "owner"


def test_someone_reached_only_by_a_role_above_is_not_a_candidate_twice(org):
    team = Workspace.objects.get(slug=_make(org)["slug"])
    found = [u.email for u in teams.candidates(org["boss"], team)]
    assert sorted(found) == sorted(set(found)) == ["ed@dimagi.com", "other@dimagi.com"]
