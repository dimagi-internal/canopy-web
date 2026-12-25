"""A workspace editor who is only a reader: the access list gives editors a `read_only` line, so
they go through read mode and the host sites like any member instead of driving the whole agent. The retired
`editors: confined` setting is refused at publish and points at the access list.
docs/architecture/access.md; the entry-point-by-entry-point matrix is in tests/test_access_matrix.py."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from apps.agents import access, roles, turn_context
from apps.agents.published_profiles import InterfaceError, parse
from apps.agents.models import Agent, AgentAdmin, AgentGrant
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests.access_helpers import allow, declare, editors_run
from tests.fixtures.built_once import built_once

READ_MODE_DOC = {"ask": {"tools": ["Read"]}}


@pytest.mark.parametrize("value", ["confined", "full", "confine", "", None, True])
def test_the_editors_setting_is_retired_and_points_at_the_access_list(value):
    with pytest.raises(InterfaceError) as exc:
        parse({"editors": value, "capabilities": {"ask": {"tools": ["Read"]}}})
    assert "access list" in str(exc.value)


@built_once
def w(db):
    op = User.objects.create_user("op", "op@dimagi.com", "pw")
    adm = User.objects.create_user("adm", "adm@dimagi.com", "pw")
    ed = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    vw = User.objects.create_user("vw", "vw@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=op)
    for u, role in ((op, M.OWNER), (adm, M.EDITOR), (ed, M.EDITOR), (vw, M.VIEWER)):
        M.objects.create(user=u, workspace=ws, role=role)
    agent = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, owner=op,
                                 turn_mode="auto")
    AgentAdmin.objects.create(agent=agent, user=adm, granted_by=op)
    return {"agent": agent, "owner": op, "admin": adm, "editor": ed, "viewer": vw}


def _editors_are_users(agent, role=roles.READ_ONLY):
    """Everyone in the workspace at least editor gets only a `read_only` line."""
    return AgentGrant.objects.create(
        agent=agent, kind=AgentGrant.WORKSPACE, subject_workspace_id=agent.workspace_id,
        at_least="editor", role=role)


def _support(w):
    declare(w["agent"], READ_MODE_DOC)
    allow(w["agent"], role=roles.READ_ONLY)
    _editors_are_users(w["agent"])


def test_editor_who_is_only_a_user_is_confined_to_ask_with_no_manual_cap(w):
    _support(w)
    d = turn_context.for_asker(w["agent"], w["editor"], verified=True)
    assert (d.access, d.stamped, d.basis) == (access.CONFINED, "ask", "capability:ask")
    assert d.review.manual_only is False and d.review.may_request_auto is False
    row = next(r for r in access.roster(w["agent"]) if r["user_id"] == w["editor"].pk)
    assert (row["access"], row["profiles"], row["manual_only"]) == ("confined", ["ask"], False)


def test_editor_given_an_editor_line_is_full(w):
    _support(w)
    editors_run(w["agent"], manual_only=False)
    d = turn_context.for_asker(w["agent"], w["editor"], verified=True)
    assert (d.access, d.review.manual_only) == (access.FULL, False)


def test_an_editor_whose_line_names_another_host_site_is_refused_read_mode(w):
    declare(w["agent"], {"ask": {"tools": ["Read"]}, "data": {"tools": ["Read"]}})
    AgentGrant.objects.create(agent=w["agent"], kind=AgentGrant.WORKSPACE,
                              subject_workspace_id=w["agent"].workspace_id, at_least="editor",
                              capability="data")
    d = turn_context.for_asker(w["agent"], w["editor"], verified=True, requested="data")
    assert (d.access, d.stamped) == (access.CONFINED, "data")
    assert d.standing.agent_role is None and d.standing.permissions == {roles.use("data")}      # a host site, not a role
    assert turn_context.for_asker(w["agent"], w["editor"], verified=True).access == turn_context.REFUSED   # no read-mode line


def test_editors_who_run_the_agent_are_full_and_manual(w):
    declare(w["agent"], READ_MODE_DOC)
    allow(w["agent"], role=roles.READ_ONLY)
    editors_run(w["agent"])
    d = turn_context.for_asker(w["agent"], w["editor"], verified=True)
    assert (d.access, d.review.manual_only) == (access.FULL, True)


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_owner_and_admins_unaffected(w, who):
    _support(w)
    d = turn_context.for_asker(w["agent"], w[who], verified=True)
    assert d.access == access.FULL and d.review.manual_only is False and d.review.may_request_auto is True


def test_viewer_unaffected_by_the_editor_line(w):
    declare(w["agent"], READ_MODE_DOC)
    allow(w["agent"], role=roles.READ_ONLY)
    before = turn_context.for_asker(w["agent"], w["viewer"], verified=True)
    _editors_are_users(w["agent"])
    assert turn_context.for_asker(w["agent"], w["viewer"], verified=True) == before
    assert before.access == access.CONFINED and before.stamped == "ask"
