"""Members inherit agent access: a workspace setting, off by default (`apps/agents/member_access.py`).

The case: a member of the parent workspace (dimagi) emails an agent in a division (connect). With the
setting off they reach nothing on it beyond what its own lines say; the dimagi owner turns it on, and
every dimagi member reaches every agent in dimagi and below by their dimagi role.
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from apps.agents import access, member_access, roles, turn_context
from apps.agents.models import Agent, AgentGrant
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db
M, G = WorkspaceMembership, AgentGrant
URL = "/api/workspaces/dimagi/agent-defaults"


@pytest.fixture()
def w():
    mk = get_user_model().objects.create_user
    u = {n: mk(n, f"{n}@dimagi.com", "pw") for n in ("boss", "rootadmin", "out", "look", "ed")}
    root = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=u["boss"])
    connect = Workspace.objects.create(slug="connect", display_name="Connect", created_by=u["boss"], parent=root)
    M.objects.create(user=u["boss"], workspace=root, role=M.OWNER)
    M.objects.create(user=u["rootadmin"], workspace=root, role=M.ADMIN)
    M.objects.create(user=u["out"], workspace=root, role=M.EDITOR)     # in dimagi, not connect
    M.objects.create(user=u["look"], workspace=root, role=M.VIEWER)    # a dimagi viewer
    M.objects.create(user=u["ed"], workspace=connect, role=M.EDITOR)   # in connect only
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=connect, owner=u["boss"])
    return {"root": root, "connect": connect, "hal": hal, **u}


def _c(user):
    c = Client()
    c.force_login(user)
    return c


def _put(w, who, on: bool):
    return _c(w[who]).put("/api/workspaces/dimagi/members-inherit", {"on": on}, content_type="application/json")


def _on_hal(w, who):
    return turn_context.for_asker(w["hal"], w[who], verified=True)


def test_off_by_default_so_a_parent_member_reaches_nothing(w):
    assert member_access.is_on(w["root"]) is False
    assert _c(w["boss"]).get(URL).json()["members_inherit"] is False
    assert _on_hal(w, "out").access == turn_context.REFUSED


def test_on_a_parent_editor_drives_a_division_agent_and_a_viewer_reads(w):
    r = _put(w, "boss", True)
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["members_inherit"] is True
    managed = [ln for ln in body["lines"] if ln["managed"] == member_access.MEMBERS_INHERIT]
    assert {(ln["at_least"], ln["role"]) for ln in managed} == {("", "read_only"), ("editor", "read_write")}
    assert all(ln["can_edit"] is False for ln in managed)          # changed only by the setting

    out = _on_hal(w, "out")
    assert (out.access, out.standing.agent_role) == (access.FULL, roles.READ_WRITE)
    assert "members inherit agent access" in out.standing.via     # the envelope says why
    look = _on_hal(w, "look")
    assert (look.access, look.standing.agent_role) == (turn_context.CONFINED, roles.READ_ONLY)
    # Membership of the parent only: a connect-only member gains nothing from dimagi's setting.
    assert _on_hal(w, "ed").access == turn_context.REFUSED


def test_off_again_takes_it_away_and_is_idempotent(w):
    assert _put(w, "boss", True).status_code == 200
    assert _put(w, "boss", True).status_code == 200                # twice: still two lines
    assert G.objects.filter(workspace=w["root"], managed=member_access.MEMBERS_INHERIT).count() == 2
    assert _put(w, "boss", False).json()["members_inherit"] is False
    assert _on_hal(w, "out").access == turn_context.REFUSED


def test_an_agent_that_opts_out_of_workspace_defaults_opts_out_of_this(w):
    _put(w, "boss", True)
    w["hal"].inherit_workspace_defaults = False
    w["hal"].save(update_fields=["inherit_workspace_defaults"])
    assert _on_hal(w, "out").access == turn_context.REFUSED


@pytest.mark.parametrize("who,status", [("boss", 200), ("rootadmin", 403), ("out", 403)])
def test_only_the_workspace_owner_turns_it_on(w, who, status):
    """It gives write on every agent below, so it is the owner's call, like any default that does."""
    assert _put(w, who, True).status_code == status
    assert member_access.is_on(w["root"]) is (status == 200)


def test_a_managed_line_cannot_be_removed_by_hand(w):
    line = _put(w, "boss", True).json()["lines"][0]
    r = _c(w["boss"]).delete(f"{URL}/{line['id']}")
    assert r.status_code == 409 and "turn that off instead" in r.json()["detail"]


def test_a_hand_written_default_for_the_same_people_is_not_taken_over(w):
    r = _c(w["boss"]).post(URL, {"kind": "workspace", "workspace": "dimagi", "at_least": "editor",
                                "role": "editor"}, content_type="application/json")
    assert r.status_code == 201, r.content
    r = _put(w, "boss", True)
    assert r.status_code == 422 and "remove it first" in r.json()["detail"]
    assert member_access.is_on(w["root"]) is False
    assert G.objects.get(workspace=w["root"]).role == "editor"      # theirs, untouched
