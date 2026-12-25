"""An agent's `general_purpose` flag: whether it is offered when someone starts a
new chat or session. On by default; its admins turn it off for a specialist people
reach another way (the virtual board advisors, reached by email)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

URL = "/api/w/canopy/agents/paul-graham-ai/general-purpose"


@built_once
def world():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    editor = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="canopy", display_name="Canopy", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=editor, workspace=ws, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="paul-graham-ai", name="Paul Graham AI", workspace=ws, owner=owner)
    return owner, editor, agent


def _patch(user, value):
    return _as(user).patch(URL, {"general_purpose": value}, content_type="application/json")


def test_an_agent_is_general_purpose_by_default(world):
    owner, _editor, agent = world
    assert agent.general_purpose is True
    assert _as(owner).get("/api/w/canopy/agents/paul-graham-ai/").json()["general_purpose"] is True
    listed = _as(owner).get("/api/me/agents/").json()["items"]
    assert [a["general_purpose"] for a in listed if a["slug"] == "paul-graham-ai"] == [True]


def test_an_admin_turns_it_off_and_the_lists_still_carry_the_agent(world):
    owner, _editor, agent = world
    r = _patch(owner, False)
    assert r.status_code == 200, r.content
    assert r.json()["general_purpose"] is False
    agent.refresh_from_db()
    assert agent.general_purpose is False
    # Left out of the new-session pickers only (the client filters): every list still has it.
    for url in ("/api/me/agents/", "/api/w/canopy/agents/"):
        row = [a for a in _as(owner).get(url).json()["items"] if a["slug"] == "paul-graham-ai"]
        assert row and row[0]["general_purpose"] is False, url
    assert _patch(owner, True).json()["general_purpose"] is True


def test_an_editor_may_not_change_it(world):
    _owner, editor, agent = world
    assert _patch(editor, False).status_code == 403
    agent.refresh_from_db()
    assert agent.general_purpose is True


def test_the_repo_upsert_cannot_set_it(world):
    owner, _editor, agent = world
    r = _as(owner).post("/api/w/canopy/agents/", {"slug": "paul-graham-ai", "name": "Paul Graham AI",
                                                  "general_purpose": False},
                        content_type="application/json")
    assert r.status_code == 422
    agent.refresh_from_db()
    assert agent.general_purpose is True
