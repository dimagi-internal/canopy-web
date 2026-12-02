"""Whose machine a session or run is on is told to its owner and the operators only.

"Runs in: <name>'s computer" and the box's macOS login are operator machinery
(docs/ui-vocabulary.md, "Where a session runs"). The server blanks them for any
other reader (`harness.whose_machine`), not only the UI: a member still learns
"a person's computer" (`runner_location`) and the runner's name, which their
transfer, fork and slash commands need.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import RunnerBinding, Session, SessionParticipant
from apps.canopy_sessions.participants import ensure_participant
from apps.harness.models import Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership as M

pytestmark = pytest.mark.django_db


def _user(name):
    return User.objects.create_user(name, f"{name}@dimagi.com", "pw", first_name=name.title())


@pytest.fixture()
def world():
    owner, admin, member, laptop = (_user(n) for n in ("owner", "admin", "member", "laptop"))
    ws = Workspace.objects.create(slug="dimagi", display_name="D", created_by=owner)
    M.objects.create(user=owner, workspace=ws, role=M.OWNER)
    M.objects.create(user=admin, workspace=ws, role=M.ADMIN)
    M.objects.create(user=member, workspace=ws, role=M.EDITOR)
    M.objects.create(user=laptop, workspace=ws, role=M.EDITOR)
    agent = Agent.objects.create(slug="ace", name="ACE", workspace=ws, owner=owner)
    box = Runner.objects.create(name="laptop-mbp", kind=Runner.EMDASH, host="laptop@mbp", owner=laptop,
                                workspace=ws, status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    session = Session.objects.create(workspace=ws, agent=agent, created_by=member, title="hello")
    RunnerBinding.objects.create(session=session, runner=box, session_key="k1", host="laptop@mbp",
                                 live_seen_at=timezone.now())
    for u in (owner, admin, member, laptop):
        ensure_participant(session, u, SessionParticipant.OWNER if u is member else SessionParticipant.EDITOR)
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="t1",
                        prompt="hi", status=Turn.DONE, claimed_by=box)
    return {"owner": owner, "admin": admin, "member": member, "laptop": laptop, "session": session,
            "agent": agent, "box": box}


def _as(user):
    c = Client()
    c.force_login(user)
    return c


def _reads(user, session):
    c = _as(user)
    row = c.get(f"/api/canopy-sessions/{session.pk}").json()
    listed = {r["id"]: r for r in c.get("/api/canopy-sessions/?state=all").json()}[str(session.pk)]
    info = c.get(f"/api/canopy-sessions/{session.pk}/info").json()
    return row, listed, info


@pytest.mark.parametrize("who", ["owner", "admin", "laptop"])
def test_an_operator_or_the_runners_owner_is_told_whose_machine(world, who):
    row, listed, info = _reads(world[who], world["session"])
    for r in (row, listed, info["session"]):
        assert r["runner_owner_name"] == "Laptop"
        assert r["runner_host"] == "laptop@mbp"
    assert info["binding"]["host"] == "laptop@mbp"
    assert info["turns"][0]["claimed_by_owner_name"] == "Laptop"


def test_a_member_learns_where_but_not_whose(world):
    row, listed, info = _reads(world["member"], world["session"])
    for r in (row, listed, info["session"]):
        assert r["runner_owner_name"] == ""
        assert r["runner_host"] == ""
        # What a member's own controls need stays: the box's name and kind of place.
        assert r["runner_name"] == "laptop-mbp"
        assert r["runner_location"] == "local"
        assert r["runner_online"] is True
    assert info["binding"]["host"] == ""
    assert info["binding"]["runner_name"] == "laptop-mbp"
    (turn,) = info["turns"]
    assert turn["claimed_by_owner_name"] == ""
    assert turn["claimed_by_location"] == "local"
    turns = _as(world["member"]).get(f"/api/harness/turns/{turn['id']}").json()
    assert turns["claimed_by_owner_name"] == ""


def test_the_list_reads_who_operates_once_per_page(world):
    """The viewer's operator workspaces are read once per request, not per row."""
    c = _as(world["member"])
    url = "/api/canopy-sessions/?state=all"
    assert c.get(url).status_code == 200  # warm the login session

    def queries():
        with CaptureQueriesContext(connection) as q:
            assert c.get(url).status_code == 200
        return sum('"workspaces_workspacemembership"' in x["sql"] for x in q.captured_queries)

    few = queries()
    assert few > 0
    for i in range(6):
        s = Session.objects.create(workspace=world["session"].workspace, agent=world["agent"],
                                   created_by=world["member"], title=f"s{i}")
        RunnerBinding.objects.create(session=s, runner=world["box"], session_key=f"x{i}", host="laptop@mbp",
                                     live_seen_at=timezone.now())
        ensure_participant(s, world["member"], SessionParticipant.OWNER)
    assert queries() == few
