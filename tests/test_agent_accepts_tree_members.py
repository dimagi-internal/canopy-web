"""An agent accepts members from across its workspace tree: an agent setting, off by default
(`apps/agents/member_access.py`).

The case: Hal lives in `connect`, a division of `dimagi`. A dimagi member emails Hal and reaches
nothing beyond Hal's own lines. Hal's admin turns the setting on, and every member of any workspace
in the dimagi tree reaches Hal by their role there.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from apps.agents import access, member_access, roles, turn_context
from apps.agents.models import Agent, AgentAdmin, AgentGrant
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db
M, G = WorkspaceMembership, AgentGrant
URL = "/api/agents/hal/access-list"


@pytest.fixture()
def w():
    mk = get_user_model().objects.create_user
    u = {n: mk(n, f"{n}@dimagi.com", "pw") for n in ("boss", "halowner", "haladmin", "out", "look", "sib", "ed")}
    root = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=u["boss"])
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=u["boss"], parent=root)
    ops = Workspace.objects.create(slug="ops", display_name="Ops", created_by=u["boss"], parent=root)
    other = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=u["boss"])
    M.objects.create(user=u["boss"], workspace=root, role=M.OWNER)
    M.objects.create(user=u["halowner"], workspace=connect, role=M.EDITOR)
    M.objects.create(user=u["haladmin"], workspace=connect, role=M.EDITOR)
    M.objects.create(user=u["out"], workspace=root, role=M.EDITOR)      # in dimagi, not connect (the case)
    M.objects.create(user=u["look"], workspace=root, role=M.VIEWER)     # a dimagi viewer
    M.objects.create(user=u["sib"], workspace=ops, role=M.EDITOR)       # a sibling division's editor
    M.objects.create(user=u["ed"], workspace=other, role=M.EDITOR)      # another tree entirely
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=connect, owner=u["halowner"])
    AgentAdmin.objects.create(agent=hal, user=u["haladmin"], granted_by=u["halowner"])
    return {"root": root, "connect": connect, "hal": hal, **u}


def _c(user):
    c = Client()
    c.force_login(user)
    return c


def _put(w, who, on: bool):
    return _c(w[who]).put("/api/agents/hal/accept-tree-members", {"on": on}, content_type="application/json")


def _on_hal(w, who):
    return turn_context.for_asker(w["hal"], w[who], verified=True)


def test_off_by_default_so_a_parent_member_reaches_nothing(w):
    assert member_access.is_on(w["hal"]) is False
    body = _c(w["halowner"]).get(URL).json()
    assert (body["accept_tree_members"], body["tree_root"]) == (False, "dimagi")
    assert _on_hal(w, "out").access == turn_context.REFUSED


def test_on_members_across_the_tree_reach_the_agent_by_their_role_there(w):
    r = _put(w, "halowner", True)
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["accept_tree_members"] is True
    managed = [ln for ln in body["lines"] if ln["managed"] == member_access.TREE_MEMBERS]
    assert {(ln["subject_workspace"], ln["include_below"], ln["at_least"], ln["role"]) for ln in managed} == {
        ("dimagi", True, "", "read_only"), ("dimagi", True, "editor", "read_write")}
    assert all(ln["can_edit"] is False for ln in managed)          # changed only by the setting

    out = _on_hal(w, "out")                                         # dimagi editor: drives Hal
    assert (out.access, out.standing.agent_role) == (access.FULL, roles.READ_WRITE)
    assert "accepts members from across its workspace tree" in out.standing.via
    sib = _on_hal(w, "sib")                                         # a sibling division's editor too
    assert (sib.access, sib.standing.agent_role) == (access.FULL, roles.READ_WRITE)
    look = _on_hal(w, "look")                                       # a viewer reads
    assert (look.access, look.standing.agent_role) == (turn_context.CONFINED, roles.READ_ONLY)
    assert _on_hal(w, "ed").access == turn_context.REFUSED          # another organisation: nothing


def test_off_again_takes_it_away_and_on_is_idempotent(w):
    assert _put(w, "halowner", True).status_code == 200
    assert _put(w, "halowner", True).status_code == 200
    assert G.objects.filter(agent=w["hal"], managed=member_access.TREE_MEMBERS).count() == 2
    assert _put(w, "halowner", False).json()["accept_tree_members"] is False
    assert _on_hal(w, "out").access == turn_context.REFUSED


# Hal's owner need not be in dimagi: the setting names only the agent's own tree. Someone who cannot
# see Hal at all gets 404, as for every agent route.
@pytest.mark.parametrize("who,status", [("halowner", 200), ("haladmin", 200), ("boss", 200), ("out", 404)])
def test_the_agents_admins_change_it(w, who, status):
    assert _put(w, who, True).status_code == status
    assert member_access.is_on(w["hal"]) is (status == 200)


def test_a_managed_line_cannot_be_changed_or_removed_by_hand(w):
    line = next(ln for ln in _put(w, "halowner", True).json()["lines"] if ln["managed"])
    c = _c(w["halowner"])
    r = c.delete(f"{URL}/{line['id']}")
    assert r.status_code == 409 and "turn that off instead" in r.json()["detail"]
    r = c.patch(f"{URL}/{line['id']}", {"role": "editor"}, content_type="application/json")
    assert r.status_code == 409


def test_a_hand_written_line_for_the_same_people_is_not_taken_over(w):
    r = _c(w["boss"]).post(URL, {"kind": "workspace", "workspace": "dimagi", "include_below": True,
                                     "role": "read_only"}, content_type="application/json")
    assert r.status_code == 201, r.content
    r = _put(w, "halowner", True)
    assert r.status_code == 422 and "remove that line first" in r.json()["detail"]
    assert member_access.is_on(w["hal"]) is False


def test_a_line_the_old_workspace_setting_kept_becomes_an_ordinary_line():
    """Migration 0153 releases it rather than deleting it: nobody loses access by the move."""
    import importlib

    from django.apps import apps as live_apps

    boss = get_user_model().objects.create_user("b2", "b2@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=boss)
    line = G.objects.create(workspace=ws, kind=G.WORKSPACE, subject_workspace=ws, role=roles.READ_ONLY,
                            verified=False, managed="members_inherit")
    importlib.import_module("apps.agents.migrations.0153_tree_members_on_the_agent").release(live_apps, None)
    line.refresh_from_db()
    assert line.managed == ""
