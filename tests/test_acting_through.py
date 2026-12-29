"""An agent asked by someone who does not run it reads canopy as that person, and is told so: in the caller envelope
and by `me`, which names both the agent and the asker and says how the agent writes (`apps/harness/acting_through.py`)."""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.agents import roles
from apps.agents.models import Agent
from apps.harness import caller_context, caller_tokens, services
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import allow, declare, editors_run
from tests.fixtures.mcp_calls import as_token, call_tool

pytestmark = pytest.mark.django_db
M = WorkspaceMembership


@pytest.fixture
def w(db):
    op = User.objects.create_user("op", "op@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=op)
    M.objects.create(user=op, workspace=ws, role=M.OWNER)
    logins = {}
    for slug in ("hal", "trellis"):
        logins[slug] = User.objects.create_user(slug, f"{slug}@dimagi-ai.com", "pw")
        M.objects.create(user=logins[slug], workspace=ws, role=M.EDITOR)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=op, user=logins["hal"])
    trellis = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, owner=op, user=logins["trellis"])
    declare(trellis, None)
    allow(trellis, role=roles.EDITOR)
    editors_run(trellis)
    return {"op": op, "ws": ws, "hal": hal, "trellis": trellis, "logins": logins}


def _asked(user, agent):
    turn, _ = services.enqueue_turn(agent=agent, origin=Turn.ORIGIN_API, idempotency_key=uuid.uuid4().hex, prompt="x",
                                    initiator=who.for_user(user, via="api", assurance=who.PAT))
    return turn


def test_a_dispatched_turn_is_told_whom_its_tools_read_as_and_how_to_write(w):
    turn = _asked(w["logins"]["hal"], w["trellis"])
    assert caller_tokens.is_caller_scoped(turn)
    said = caller_context.build(turn)["authority"]
    assert said["acting_as"] == "trellis"
    tools = said["canopy_tools"]
    assert (tools["agent"], tools["read_as"], tools["may_write"]) == ("trellis", "hal@dimagi-ai.com", False)
    assert "`canopy` CLI" in tools["to_write"]


def test_me_names_the_agent_and_the_asker(w):
    raw = caller_tokens.mint(_asked(w["logins"]["hal"], w["trellis"]), scoped=True)
    with as_token(raw):
        me = call_tool("me", {})
    assert me["email"] == "hal@dimagi-ai.com"           # unchanged: the login the tools read as
    assert me["acting_for"]["agent"] == "trellis" and me["acting_for"]["read_as"] == me["email"]
    assert me["acting_for"]["may_write"] is False


def test_the_owners_turn_and_an_agents_own_login_say_nothing_of_it(w):
    assert caller_context.build(_asked(w["op"], w["trellis"]))["authority"]["canopy_tools"] is None
    raw, _ = PersonalToken.create_for_user(user=w["logins"]["trellis"], label="own")
    me = Client().get("/api/me/", HTTP_AUTHORIZATION=f"Bearer {raw}").json()
    assert me["email"] == "trellis@dimagi-ai.com" and me["acting_for"] is None


def test_a_repo_chat_is_the_persons_own_tool(w):
    turn = Turn.objects.create(agent=None, origin=Turn.ORIGIN_API, prompt="x", idempotency_key=uuid.uuid4().hex,
                               project="canopy-web", initiator_user=w["op"], initiator_kind=who.USER,
                               initiator_assurance=who.SESSION)
    from apps.harness import acting_through

    assert acting_through.of_turn(turn) is None
