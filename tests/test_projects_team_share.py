"""A project shared with a team (`ProjectShare` naming a team): the team's people and its agents'
logins read the project; its agents never join it, are never assigned its work and write nothing in
it; outside the team the share reads "a team elsewhere". docs/architecture/work.md § Sharing a project.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from apps.agents import services
from apps.agents.models import Agent, AgentProject, AgentTask, ProjectShare
from apps.events.models import SettingChange
from apps.passkeys.testing import grant_step_up
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.accounts import user_with_password as _user
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

J = "application/json"
R = WorkspaceMembership
ADDR = "/api/workspace-projects/dimagi/canopy-support/"
SHARES = ADDR + "shares/"


@built_once
def world():
    owner, captain, editor, sailor = _user("jj"), _user("captain"), _user("ed"), _user("sailor")
    dimagi = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    for u, role in ((owner, R.OWNER), (captain, R.EDITOR), (editor, R.EDITOR), (sailor, R.VIEWER)):
        R.objects.create(user=u, workspace=dimagi, role=role)
    team = teams.create(dimagi, "Board", by=captain).workspace
    R.objects.create(user=sailor, workspace=team, role=R.EDITOR)
    advisor_login = User.objects.create_user("advisor", "advisor@agents.test", "pw")
    advisor = Agent.objects.create(slug="advisor", name="Advisor", workspace=team, owner=captain, user=advisor_login)
    R.objects.create(user=advisor_login, workspace=team, role=R.EDITOR)
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=dimagi, owner=owner)
    project = AgentProject.objects.create(agent=ada, ext_id="P1", name="Canopy support", workspace=dimagi,
                                          handle="canopy-support")
    task = AgentTask.objects.create(agent=ada, workspace=dimagi, project=project, title="Write the guide")
    return {"owner": owner, "captain": captain, "editor": editor, "sailor": sailor, "dimagi": dimagi, "team": team,
            "advisor": advisor, "advisor_login": advisor_login, "ada": ada, "project": project, "task": task}


def _share(user, slug):
    return _client(user).post(SHARES, {"workspace": slug}, content_type=J)


def test_someone_in_the_team_shares_the_project_with_it(world):
    r = _share(world["captain"], world["team"].slug)
    assert r.status_code == 201, r.content
    assert r.json()["kind"] == "team" and r.json()["name"] == "Board" and r.json()["member_agents"] == []
    assert services.project_share_slugs(world["project"]) == {world["team"].slug}


def test_a_team_someone_is_not_in_is_the_same_404_as_none(world):
    r = _share(world["editor"], world["team"].slug)
    assert r.status_code == 404 and world["team"].slug in r.json()["detail"]
    assert _share(world["editor"], "dimagi-nothing-1234").json()["detail"] == r.json()["detail"].replace(
        world["team"].slug, "dimagi-nothing-1234")
    assert not ProjectShare.objects.exists()


def test_the_teams_people_and_its_agents_logins_read_it(world):
    _share(world["captain"], world["team"].slug)
    for who in ("sailor", "advisor_login"):
        R.objects.filter(user=world[who], workspace=world["dimagi"]).delete()
        c = _client(world[who])
        assert c.get(ADDR).status_code == 200, who
        assert c.get(f"/api/tasks/{world['task'].key}/").status_code == 200, who
        listed = c.get("/api/workspace-projects/", {"workspace": world["team"].slug}).json()
        assert [(p["address"], p["shared_in"]) for p in listed] == [("dimagi/canopy-support", True)], who


def test_without_the_share_the_team_reads_nothing(world):
    R.objects.filter(user=world["sailor"], workspace=world["dimagi"]).delete()
    assert _client(world["sailor"]).get(ADDR).status_code == 404


def test_a_teams_agent_never_joins_or_is_assigned_its_work(world):
    _share(world["captain"], world["team"].slug)
    project, advisor = world["project"], world["advisor"]
    assert not services.may_join_workspace_project(advisor, project)
    r = _client(world["captain"]).patch(ADDR, {"member_agents": ["ada", "advisor"]}, content_type=J)
    assert r.status_code in (404, 422)
    assert not project.member_agents.filter(slug="advisor").exists()
    with pytest.raises(services.AssigneeError):
        services.resolve_assignee("dimagi", "advisor", project)
    assert services.get_project(advisor, "dimagi/canopy-support") is None


def test_a_teams_agent_writes_nothing_in_it(world):
    _share(world["captain"], world["team"].slug)
    R.objects.filter(user=world["sailor"], workspace=world["dimagi"]).delete()
    url = f"/api/tasks/{world['task'].key}/actions"
    r = _client(world["advisor_login"]).post(url, {"action": "comment", "comment": "from the board"}, content_type=J)
    assert r.status_code == 403
    # A person of the team may, as any reader through a share.
    r = _client(world["sailor"]).post(url, {"action": "comment", "comment": "from a person"}, content_type=J)
    assert r.status_code == 200, r.content


def test_a_teams_people_are_not_made_the_projects_people(world):
    _share(world["captain"], world["team"].slug)
    R.objects.filter(user=world["sailor"], workspace=world["dimagi"]).delete()
    c = _client(world["owner"])
    grant_step_up(c)
    r = c.post(ADDR + "members/", {"email": "sailor@dimagi.com", "role": "member"}, content_type=J)
    assert r.status_code == 422 and r.json()["error"] == "project_not_in_reach"


def test_outside_the_team_the_share_reads_a_team_elsewhere(world):
    share = _share(world["captain"], world["team"].slug).json()
    slug = world["team"].slug
    for who in ("owner", "editor"):
        c = _client(world[who])
        rows = c.get(SHARES).json()
        assert [(r["workspace"], r["kind"], r["name"], r["added_by"]) for r in rows] == [
            (teams.ELSEWHERE, "team", "a team elsewhere", None)]
        assert c.get(ADDR).json()["shared_with"] == [teams.ELSEWHERE]
        assert slug not in c.get(SHARES).content.decode() and slug not in c.get(ADDR).content.decode()
    assert _client(world["captain"]).get(SHARES).json()[0]["workspace"] == slug
    assert share["id"] == ProjectShare.objects.get().pk


def test_the_projects_workspace_records_a_team_elsewhere(world):
    _share(world["captain"], world["team"].slug)
    rows = SettingChange.objects.filter(workspace=world["dimagi"])
    assert rows.exists()
    assert not any(world["team"].slug in str([r.summary, r.path, r.target, r.request, r.changes]) for r in rows)


def test_an_editor_outside_the_team_stops_the_share_by_its_id(world):
    share = _share(world["captain"], world["team"].slug).json()
    c = _client(world["editor"])
    assert c.delete(SHARES + f"{teams.ELSEWHERE}/").status_code == 404
    assert c.delete(SHARES + f"dimagi/?share_id={share['id']}").status_code == 404
    r = c.delete(SHARES + f"{teams.ELSEWHERE}/?share_id={share['id']}")
    assert r.status_code == 200, r.content
    assert not ProjectShare.objects.exists()


def test_someone_in_the_team_stops_it_by_its_slug(world):
    _share(world["captain"], world["team"].slug)
    assert _client(world["captain"]).delete(SHARES + f"{world['team'].slug}/").status_code == 200
    assert not ProjectShare.objects.exists()


def test_a_teams_own_project_is_still_never_shared_out(world):
    inside = AgentProject.objects.create(agent=world["advisor"], ext_id="P2", name="Board work",
                                         workspace=world["team"], handle="board-work")
    with pytest.raises(services.ProjectScopeError):
        services.share_project(inside, "dimagi", by=world["captain"])
