"""An app role given to a team (`AppRoleGrant.team`): held by each of the team's people who is also a member of
the app's workspace, and by nobody else; outside the team the grant reads "a team elsewhere".
docs/architecture/workspace-apps.md § Who has which role."""
from __future__ import annotations

import pytest
from django.db import IntegrityError

from apps.events.models import SettingChange
from apps.workspace_apps import access
from apps.workspace_apps.models import AppRoleGrant
from apps.workspaces import teams
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_with_password as _user
from tests.fixtures.workspace_apps import _client

pytestmark = pytest.mark.django_db

J = "application/json"
R = WorkspaceMembership
GRANTS = "/api/workspace-apps/dimagi/hiring/grants"


@pytest.fixture()
def board(world, hiring):
    """A team in the workspace: the admin and the viewer are in it, and so is someone who is in the team but not a
    member of the workspace (`deckhand`), and an agent's login that is a member of both."""
    team = teams.create(world["ws"], "Board", by=world["admin"]).workspace
    deckhand, login = _user("deckhand"), _user("advisor")
    for u in (world["viewer"], deckhand, login):
        R.objects.create(user=u, workspace=team, role=R.EDITOR)
    R.objects.create(user=login, workspace=world["ws"], role=R.VIEWER)
    return {"team": team, "deckhand": deckhand, "login": login}


def _give(user, team, role="interviewer"):
    return _client(user).post(GRANTS, {"team": team, "role": role}, content_type=J)


def test_each_person_of_the_team_who_is_a_member_holds_the_role(world, hiring, board):
    assert "interviewer" not in access.roles_for(world["viewer"], hiring)
    r = _give(world["admin"], board["team"].slug)
    assert r.status_code == 201, r.content
    assert r.json()["kind"] == "team" and r.json()["name"] == "Board" and r.json()["email"] == ""
    assert "interviewer" in access.roles_for(world["viewer"], hiring)
    assert "interviewer" in access.roles_for(board["login"], hiring)  # an agent's login, as any member
    assert access.roles_for(board["deckhand"], hiring) == {"public"}  # in the team, not in the workspace
    assert access.granted_roles(world["editor"], hiring) == {"recruiter"}  # not in the team: only their own grant


def test_leaving_the_team_ends_the_role_at_once(world, hiring, board):
    _give(world["admin"], board["team"].slug)
    R.objects.filter(user=world["viewer"], workspace=board["team"]).delete()
    assert "interviewer" not in access.roles_for(world["viewer"], hiring)


def test_only_someone_in_the_team_names_it(world, hiring, board):
    R.objects.filter(user=world["admin"], workspace=board["team"]).delete()
    r = _give(world["admin"], board["team"].slug)
    assert r.status_code == 422
    assert _give(world["admin"], "dimagi-nothing-1234").json()["detail"] == r.json()["detail"].replace(
        board["team"].slug, "dimagi-nothing-1234")
    assert not AppRoleGrant.objects.filter(team__isnull=False).exists()


def test_a_team_of_another_organisation_or_a_workspace_is_refused(world, hiring, board):
    other = teams.create(Workspace.objects.get(slug="other"), "Elsewhere", by=world["admin"]).workspace
    assert _give(world["admin"], other.slug).status_code == 422
    assert _give(world["admin"], "other").status_code == 422


def test_a_team_is_not_made_a_maintainer(world, hiring, board):
    assert _give(world["admin"], board["team"].slug, role="maintainer").status_code == 422
    assert _give(world["admin"], board["team"].slug, role="no-such-role").status_code == 422


def test_a_grant_names_a_person_or_a_team_never_both(world, hiring, board):
    c = _client(world["admin"])
    both = {"email": "viewer@dimagi.com", "team": board["team"].slug, "role": "interviewer"}
    assert c.post(GRANTS, both, content_type=J).status_code == 422
    assert c.post(GRANTS, {"role": "interviewer"}, content_type=J).status_code == 422
    with pytest.raises(IntegrityError):
        AppRoleGrant.objects.create(installation=hiring, user=world["viewer"], team=board["team"], role="interviewer")


def test_giving_it_twice_is_one_grant(world, hiring, board):
    first, again = _give(world["admin"], board["team"].slug), _give(world["admin"], board["team"].slug)
    assert first.json()["id"] == again.json()["id"]
    assert AppRoleGrant.objects.filter(team=board["team"]).count() == 1


def test_outside_the_team_the_grant_reads_a_team_elsewhere(world, hiring, board):
    grant = _give(world["admin"], board["team"].slug).json()
    R.objects.filter(user=world["editor"], workspace=world["ws"]).update(role=R.ADMIN)
    rows = {g["id"]: g for g in _client(world["editor"]).get(GRANTS).json()}
    assert (rows[grant["id"]]["team"], rows[grant["id"]]["name"]) == (teams.ELSEWHERE, "a team elsewhere")
    assert board["team"].slug not in _client(world["editor"]).get(GRANTS).content.decode()
    assert {g["team"] for g in _client(world["admin"]).get(GRANTS).json()} >= {board["team"].slug}


def test_an_admin_outside_the_team_takes_it_back(world, hiring, board):
    grant = _give(world["admin"], board["team"].slug).json()
    R.objects.filter(user=world["editor"], workspace=world["ws"]).update(role=R.ADMIN)
    assert _client(world["editor"]).delete(f"{GRANTS}/{grant['id']}").status_code == 204
    assert "interviewer" not in access.roles_for(world["viewer"], hiring)


def test_the_workspace_records_a_team_elsewhere(world, hiring, board):
    _give(world["admin"], board["team"].slug)
    rows = SettingChange.objects.filter(workspace=world["ws"])
    assert rows.exists()
    assert not any(board["team"].slug in str([r.summary, r.path, r.target, r.request, r.changes]) for r in rows)
