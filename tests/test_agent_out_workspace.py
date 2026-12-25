"""AgentOut must serialize the agent's workspace slug (fleet spans workspaces,
so clients need it to build the correct /w/<workspace>/agents/<slug> deep link
instead of assuming the active workspace — see commit 483c821)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.workspaces.models import Workspace
from tests.fixtures.accounts import browser_of_owner, canopy_of_owner, owner_signs_up
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

owner = built_once(owner_signs_up)
workspace = pytest.fixture(canopy_of_owner)
client = built_once(browser_of_owner)


def test_list_agents_serializes_workspace_slug(client, workspace):
    Agent.objects.create(slug="echo", name="Echo", workspace=workspace)

    body = client.get("/api/agents/").json()
    items = body["items"] if "items" in body else body
    echo = next(a for a in items if a["slug"] == "echo")
    assert echo["workspace"] == "canopy"


def test_agent_detail_serializes_workspace_slug(client, workspace):
    Agent.objects.create(slug="echo", name="Echo", workspace=workspace)

    body = client.get("/api/agents/echo/").json()
    assert body["workspace"] == "canopy"


def test_another_tenants_agent_is_invisible(client):
    """`_visible_agent_workspace_ids` gates the WHOLE agents surface: tasks,
    task actions (a write), projects, skills, PUT /runners (a write),
    and GET /{slug}/turns/ (which serializes AgentTurnOut.share_token — a
    public transcript link). Non-membership must be indistinguishable from
    non-existence on every one of them.

    An unhomed agent cannot be created at all (agents/0013; see
    tests/test_agent_workspace_not_null.py), so cross-tenant is what is left to
    prove."""
    stranger_owner = User.objects.create_user("stranger", "stranger@dimagi.com", "pw")
    # access_request_domains=[] keeps this workspace unreachable by anything but an
    # explicit membership row — there is no more auto-join to silently admit
    # a domain-matching caller.
    other = Workspace.objects.create(
        slug="other", display_name="Other", created_by=stranger_owner, access_request_domains=[]
    )
    Agent.objects.create(slug="secret", name="Secret", workspace=other)

    list_body = client.get("/api/agents/").json()
    items = list_body["items"] if "items" in list_body else list_body
    assert not any(a["slug"] == "secret" for a in items)

    assert client.get("/api/agents/secret/").status_code == 404
