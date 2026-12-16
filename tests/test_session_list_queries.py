"""The session list reads each row's working runner in one query for the page.

Every row asks whether its in-flight turn's runner is still reachable
(`session_state.turn_in_flight`). Asked row by row that is a runner read per
session, and `/api/me/sessions/` (up to 500 rows, once per organisation) is
canopy-web's most-called slow request; `session_state.prime_working_runners`
reads them once for the lot, with the same answer.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.harness.models import Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


@pytest.fixture
def world():
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="a0", name="A0", workspace=ws, owner=jj)
    live = Runner.objects.create(name="live", kind=Runner.CLOUD, host="live", owner=jj, workspace=ws,
                                 status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    gone = Runner.objects.create(name="gone", kind=Runner.CLOUD, host="gone", owner=jj, workspace=ws,
                                 status=Runner.DISCONNECTED,
                                 last_heartbeat_at=timezone.now() - timezone.timedelta(days=2))
    return {"jj": jj, "ws": ws, "agent": agent, "live": live, "gone": gone}


def _session(world, i, runner):
    s = Session.objects.create(workspace=world["ws"], agent=world["agent"], created_by=world["jj"], title=f"s{i}")
    now = timezone.now()
    Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                        idempotency_key=uuid.uuid4().hex, status=Turn.CLAIMED, claimed_by=runner,
                        claimed_at=now, lease_expires_at=now + timezone.timedelta(minutes=5))
    return s


def _list(user, path="/api/me/sessions/"):
    c = Client()
    c.force_login(user)
    c.get(path)  # warm the session
    with CaptureQueriesContext(connection) as ctx:
        resp = c.get(path)
    assert resp.status_code == 200, resp.content
    return len(ctx.captured_queries), resp.json()


@pytest.mark.parametrize("path", ["/api/me/sessions/", "/api/canopy-sessions/search"])
def test_the_list_costs_the_same_for_three_sessions_or_twelve(world, path):
    for i in range(3):
        _session(world, i, world["live"] if i % 2 else world["gone"])
    few, _ = _list(world["jj"], path)
    for i in range(3, 12):
        _session(world, i, world["live"] if i % 2 else world["gone"])
    many, _ = _list(world["jj"], path)
    assert many == few, (few, many)


def test_running_is_read_from_the_runner_the_turn_is_on(world):
    on_live = _session(world, 1, world["live"])
    on_gone = _session(world, 2, world["gone"])
    _, rows = _list(world["jj"])
    running = {r["id"]: r["running"] for r in rows}
    assert running[str(on_live.pk)] is True
    assert running[str(on_gone.pk)] is False  # a turn on a box that stopped heartbeating is paused
