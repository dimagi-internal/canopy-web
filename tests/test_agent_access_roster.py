"""GET /api/agents/{slug}/access — everyone's role on an agent, in one place.

The roster composes four sources (owner, explicit admins, implicit workspace-owner
admins, the agent's access list). It must say exactly what the harness would
do, so the parity test below checks it against `turn_context.for_turn` for a
real signed-in turn of every member.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.agents import published_profiles, roles, turn_context
from apps.agents.models import Agent, AgentAdmin
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import allow, declare, editors_run
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
M = WorkspaceMembership


@built_once
def world():
    boss = User.objects.create_user("boss", "boss@dimagi.com", "pw")     # workspace owner
    op = User.objects.create_user("op", "op@dimagi.com", "pw")           # agent owner
    adm = User.objects.create_user("adm", "adm@dimagi.com", "pw")        # granted admin
    ed = User.objects.create_user("ed", "ed@dimagi.com", "pw")           # plain editor
    vw = User.objects.create_user("vw", "vw@partner.org", "pw")          # viewer, other domain
    out = User.objects.create_user("out", "out@else.org", "pw")          # not a member
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=boss)
    for u, role in ((boss, M.OWNER), (op, M.EDITOR), (adm, M.EDITOR), (ed, M.EDITOR), (vw, M.VIEWER)):
        M.objects.create(user=u, workspace=ws, role=role)
    agent = Agent.objects.create(slug="ace", name="Ace", workspace=ws, owner=op)
    AgentAdmin.objects.create(agent=agent, user=adm, granted_by=op)
    return {"boss": boss, "op": op, "adm": adm, "ed": ed, "vw": vw, "out": out, "agent": agent}


def _get(user, slug="ace"):
    c = Client()
    c.force_login(user)
    return c.get(f"/api/agents/{slug}/access")


def _by_email(body):
    return {r["email"]: r for r in body["members"]}


def test_every_member_listed_with_role_and_reason(world):
    r = _get(world["ed"])
    assert r.status_code == 200
    rows = _by_email(r.json())
    assert set(rows) == {"boss@dimagi.com", "op@dimagi.com", "adm@dimagi.com", "ed@dimagi.com", "vw@partner.org"}
    assert (rows["op@dimagi.com"]["agent_role"], rows["op@dimagi.com"]["basis"]) == ("owner", "Owns this agent")
    assert (rows["boss@dimagi.com"]["agent_role"], rows["boss@dimagi.com"]["basis"]) == ("admin", "Owns the workspace")
    assert rows["adm@dimagi.com"]["agent_role"] == "admin"
    assert rows["adm@dimagi.com"]["basis"] == "Made admin by op@dimagi.com"
    assert rows["ed@dimagi.com"]["agent_role"] == "member"
    # strongest role first
    assert [m["agent_role"] for m in r.json()["members"]][:3] == ["owner", "admin", "admin"]


def test_a_new_agent_with_no_lines_is_for_its_owner_and_admins_only(world):
    # agent-roles design: a workspace editor no longer gets in implicitly.
    rows = _by_email(_get(world["ed"]).json())
    assert rows["ed@dimagi.com"]["access"] == "none"
    assert rows["vw@partner.org"]["access"] == "none"
    assert rows["adm@dimagi.com"]["access"] == "full"
    assert rows["adm@dimagi.com"]["may_request_auto"] is True


def test_an_editor_line_for_workspace_editors_means_admins_and_editors_only(world):
    # A line "everyone in the workspace at least editor -> editor, manual only": admins and
    # editors reach the whole agent — editors manual only — and a viewer reaches nothing.
    editors_run(world["agent"])
    body = _get(world["ed"]).json()
    rows = _by_email(body)
    assert rows["ed@dimagi.com"]["access"] == "full"
    assert rows["ed@dimagi.com"]["manual_only"] is True
    assert rows["ed@dimagi.com"]["may_request_auto"] is False
    assert rows["vw@partner.org"]["access"] == "none"
    assert rows["adm@dimagi.com"]["access"] == "full"
    assert rows["adm@dimagi.com"]["manual_only"] is False
    assert rows["adm@dimagi.com"]["may_request_auto"] is True


def test_the_access_list_confines_members_by_their_line(world):
    a = world["agent"]
    declare(a, {
        "ask": {"description": "Ask a question"},
        "status": {"description": "Status"},
    })
    allow(a, role=roles.EDITOR, domain="dimagi.com")
    allow(a, role=roles.EDITOR, contact=True, domain="dimagi.com", verified=True)
    allow(a, role=roles.READ_ONLY)
    allow(a, role=roles.READ_ONLY, contact=True)
    allow(a, capability="status", domain="dimagi.com")
    editors_run(a)
    body = _get(world["ed"]).json()
    rows = _by_email(body)
    # a dimagi member is lifted to the whole agent by their editor line
    assert rows["ed@dimagi.com"]["access"] == "full"
    assert rows["ed@dimagi.com"]["role"] == "editor"
    # a partner-domain viewer is confined to what lists plain `member`
    assert rows["vw@partner.org"]["access"] == "confined"
    assert rows["vw@partner.org"]["profiles"] == ["ask"]
    # admins are never confined
    assert rows["adm@dimagi.com"]["access"] == "full"


def test_member_listed_nowhere_has_no_access(world):
    a = world["agent"]
    declare(a, {"ask": {"description": "Ask"}})
    allow(a, role=roles.READ_ONLY, domain="dimagi.com")
    editors_run(a)
    rows = _by_email(_get(world["boss"]).json())
    assert rows["vw@partner.org"]["access"] == "none"
    assert rows["vw@partner.org"]["profiles"] == []


def test_a_grant_whose_holder_left_is_not_listed(world):
    M.objects.filter(user=world["adm"]).delete()
    assert "adm@dimagi.com" not in _by_email(_get(world["ed"]).json())


def test_non_member_gets_404(world):
    assert _get(world["out"]).status_code == 404


@pytest.mark.parametrize("published", [False, True])
def test_roster_agrees_with_the_harness_for_a_signed_in_turn(world, published):
    a = world["agent"]
    if published:
        declare(a, {"ask": {"description": "Ask"}})
        allow(a, role=roles.EDITOR, domain="dimagi.com")
        allow(a, role=roles.READ_ONLY, domain="partner.org")
        editors_run(a)
    else:
        editors_run(a)
    rows = _by_email(_get(world["boss"]).json())
    for key in ("boss", "op", "adm", "ed", "vw"):
        user = world[key]
        turn = Turn(agent=a, prompt="hi", initiator_kind=who.USER,
                    initiator_assurance=who.SESSION, initiator_user=user)
        decided = turn_context.for_turn(turn, a).stamped
        row = rows[user.email]
        if decided == published_profiles.FULL_STAMP:
            assert row["access"] == "full", user.email
        elif decided is None:
            assert row["access"] == "none", user.email
        else:
            assert row["access"] == "confined" and decided in row["profiles"], user.email


def test_the_roster_lists_the_agents_own_login_as_the_system_not_a_person(tmp_path):
    """The roster is a response with a closed set of roles: the agent's own login (`Agent.user`)
    decides as `system`, and used to fail validation, taking the whole Access setting down for
    every agent that has a login."""
    from django.contrib.auth import get_user_model
    from django.test import Client

    from apps.agents.models import Agent
    from apps.workspaces.models import Workspace
    from apps.workspaces.models import WorkspaceMembership as M

    mk = get_user_model().objects.create_user
    boss, bot = mk("rboss", "rboss@dimagi.com", "pw"), mk("rhal", "rhal@dimagi-ai.com", "pw")
    ws = Workspace.objects.create(slug="rconnect", display_name="Connect", created_by=boss)
    M.objects.create(user=boss, workspace=ws, role=M.OWNER)
    M.objects.create(user=bot, workspace=ws, role=M.EDITOR)
    Agent.objects.create(slug="rhal", name="Hal", workspace=ws, owner=boss, user=bot)
    c = Client()
    c.force_login(boss)
    r = c.get("/api/agents/rhal/access")
    assert r.status_code == 200, r.content
    rows = {m["email"]: m for m in r.json()["members"]}
    assert (rows["rhal@dimagi-ai.com"]["role"], rows["rhal@dimagi-ai.com"]["source"]) == ("system", "system")
    assert "acts as the agent itself" in rows["rhal@dimagi-ai.com"]["via"]
    assert rows["rboss@dimagi.com"]["role"] == "owner"
