"""Who coaches: `/api/coaching/workspaces/{slug}/coaches/`. An owner designates an agent for the workspace and
everything below it (coaching is an agent's role: no person can be designated); members may see the list (it is
what a person agrees to when opting in); designating reads nobody (only people who opted in are ever read, by the
agent's login inside its own turn); removing ends a coach's reach at once."""
from __future__ import annotations

import json

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.agents.models import Agent
from apps.canopy_sessions import access
from apps.canopy_sessions.models import CoachingOptIn, CoachingRole, Session
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.session_world import coach_in_turn

pytestmark = pytest.mark.django_db


@pytest.fixture()
def w():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    other = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=owner)
    ed = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=ed, workspace=ws, role=WorkspaceMembership.EDITOR)
    outsider = User.objects.create_user("out", "out@example.org", "pw")
    login = User.objects.create_user("trellis-login", "trellis@dimagi-ai.com", "pw")
    WorkspaceMembership.objects.create(user=login, workspace=ws, role=WorkspaceMembership.EDITOR)
    trellis = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, owner=owner, user=login)
    foreign = Agent.objects.create(slug="foreign", name="Foreign", workspace=other, owner=owner)
    return {"owner": owner, "ed": ed, "outsider": outsider, "ws": ws, "trellis": trellis, "foreign": foreign}


def _c(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


def _post(user, body, slug="dimagi"):
    return _c(user).post(f"/api/coaching/workspaces/{slug}/coaches/", data=json.dumps(body), content_type="application/json")


def test_an_owner_designates_an_agent_and_a_member_can_see_who(w):
    r = _post(w["owner"], {"agent": "trellis"})
    assert r.status_code == 200 and (r.json()["kind"], r.json()["slug"]) == ("agent", "trellis")
    assert _post(w["owner"], {"agent": "trellis"}).json()["id"] == r.json()["id"]      # again: the same role
    listing = _c(w["ed"]).get("/api/coaching/workspaces/dimagi/coaches/").json()
    assert [(c["kind"], c["slug"], c["name"]) for c in listing] == [("agent", "trellis", "Trellis")]
    assert _c(w["outsider"]).get("/api/coaching/workspaces/dimagi/coaches/").status_code == 404


def test_a_person_cannot_be_designated_a_coach(w):
    """Coaching is an agent's role: naming a person (by email, alone or beside an agent) is refused, a member
    or not, and nothing is made."""
    assert _post(w["owner"], {"email": "ed@dimagi.com"}).status_code == 422
    assert _post(w["owner"], {"agent": "trellis", "email": "ed@dimagi.com"}).status_code == 422
    assert _post(w["owner"], {"agent": "", "email": "ed@dimagi.com"}).status_code == 422
    assert not CoachingRole.objects.exists()
    assert access.coach_scope(w["ed"]) == set()


def test_only_an_owner_designates_or_removes(w):
    assert _post(w["ed"], {"agent": "trellis"}).status_code == 403
    assert _post(w["outsider"], {"agent": "trellis"}).status_code == 404
    role = _post(w["owner"], {"agent": "trellis"}).json()
    assert _c(w["ed"]).delete(f"/api/coaching/workspaces/dimagi/coaches/{role['id']}/").status_code == 403
    assert _c(w["owner"]).delete(f"/api/coaching/workspaces/dimagi/coaches/{role['id']}/").status_code == 204
    assert _c(w["owner"]).delete(f"/api/coaching/workspaces/dimagi/coaches/{role['id']}/").status_code == 404
    assert _c(w["ed"]).get("/api/coaching/workspaces/dimagi/coaches/").json() == []


def test_name_an_agent_that_belongs_to_the_tree(w):
    assert _post(w["owner"], {}).status_code == 422
    assert _post(w["owner"], {"agent": ""}).status_code == 422
    assert _post(w["owner"], {"agent": "   "}).status_code == 422
    assert _post(w["owner"], {"agent": "foreign"}).status_code == 404         # another tree's agent
    assert _post(w["owner"], {"agent": "nobody"}).status_code == 404
    assert not CoachingRole.objects.exists()


def test_designating_a_coach_reads_nobody_until_a_person_opts_in_and_removing_ends_it(w):
    s = Session.objects.create(workspace=w["ws"], created_by=w["ed"], origin=Session.ORIGIN_WEB)

    def reads() -> bool:   # the coach's login inside a turn ed asked (a new turn each time: a fresh read)
        return coach_in_turn(w["trellis"], asked_by=w["ed"]).get(f"/api/canopy-sessions/{s.pk}").status_code == 200

    role = _post(w["owner"], {"agent": "trellis"}).json()
    assert reads() is False
    CoachingOptIn.objects.create(user=w["ed"])
    assert reads() is True
    _c(w["owner"]).delete(f"/api/coaching/workspaces/dimagi/coaches/{role['id']}/")
    assert reads() is False
    assert CoachingRole.objects.filter(revoked_at__isnull=False).count() == 1
