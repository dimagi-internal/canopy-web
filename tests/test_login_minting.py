"""A login that ends cannot make one that does not.

Pinned: a login issued for one turn or machine, and a session a token opened, mint no token;
a session minted from a token works only while that token does, over REST and the socket;
the runner's token routes answer the runner alone.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from django.contrib.sessions.backends.db import SessionStore
from django.test import Client
from django.utils import timezone

from apps.agents.models import AgentAdmin
from apps.common.views_debug import DEBUG_SESSION_MARKER
from apps.harness import act_as, turn_agent_tokens
from apps.harness.models import MachineAgentToken, RunnerDeviceKey
from apps.mcp import api_tools
from apps.realtime.channels_auth import _session_user_sync
from apps.tokens.mint_session import MAX_TTL_SECONDS, is_live
from apps.tokens.models import PersonalToken
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from tests.test_turn_agent_token import _runner_token, _turn, agent, operator, runner  # noqa: F401 — fixtures

pytestmark = pytest.mark.django_db

MINT = "/api/debug/mint-session/"


def _bearer(raw) -> Client:
    return Client(HTTP_AUTHORIZATION=f"Bearer {raw}")


def _make_token(client):
    return client.post("/api/tokens/", data=json.dumps({"label": "x", "ttl_days": 0}),
                       content_type="application/json")


@pytest.fixture
def turn_login(agent, runner):  # noqa: F811
    """(raw, row) of the login issued for a turn the runner holds."""
    raw = turn_agent_tokens.issue(_turn(agent, runner=runner), runner)["token"]
    return raw, PersonalToken.lookup(raw)


@pytest.fixture
def machine_login(agent, runner):  # noqa: F811
    raw, row = PersonalToken.create_for_user(user=agent.user, label="machine", ttl_days=1)
    key = RunnerDeviceKey.objects.create(runner=runner, kind=RunnerDeviceKey.SOFTWARE, jkt="j",
                                         status=RunnerDeviceKey.ACTIVE)
    MachineAgentToken.objects.create(agent=agent, runner=runner, device_key=key, token=row)
    return raw, row


def _opened(raw) -> Client:
    out = _bearer(raw).post(MINT, data=json.dumps({"ttl_seconds": MAX_TTL_SECONDS}),
                            content_type="application/json").json()
    client = Client()
    client.cookies[out["cookie_name"]] = out["cookie_value"]
    return client


@pytest.mark.parametrize("login", ["turn_login", "machine_login"])
def test_a_login_for_one_turn_or_machine_mints_no_token(login, request, agent):  # noqa: F811
    raw, _row = request.getfixturevalue(login)
    wsvc.ensure_member(agent.workspace, agent.user, WorkspaceMembership.EDITOR)
    AgentAdmin.objects.create(agent=agent, user=agent.user)  # it may manage the agent; its login still may not mint
    before = PersonalToken.objects.count()
    assert _make_token(_bearer(raw)).status_code == 403
    assert _bearer(raw).post(f"/api/agents/{agent.slug}/canopy-token", data="{}",
                             content_type="application/json").status_code == 403
    assert PersonalToken.objects.count() == before


@pytest.mark.parametrize("login", ["turn_login", "machine_login"])
def test_a_session_ends_with_the_login_that_opened_it(login, request):
    raw, row = request.getfixturevalue(login)
    client = _opened(raw)
    assert client.get("/api/me/").status_code == 200
    row.revoked_at = timezone.now()
    row.save(update_fields=["revoked_at"])
    assert client.get("/api/me/").status_code == 401


def test_a_session_ends_when_its_token_expires(agent):  # noqa: F811
    raw, row = PersonalToken.create_for_user(user=agent.user, label="p", ttl_days=1)
    client = _opened(raw)
    assert client.get("/api/me/").status_code == 200
    PersonalToken.objects.filter(pk=row.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
    assert client.get("/api/me/").status_code == 401


def test_a_session_a_token_opened_mints_nothing(agent):  # noqa: F811
    raw, _ = PersonalToken.create_for_user(user=agent.user, label="p")
    client = _opened(raw)
    assert _make_token(client).status_code == 403
    assert client.post(MINT).status_code == 403


def test_the_socket_refuses_an_ended_session(agent):  # noqa: F811
    raw, row = PersonalToken.create_for_user(user=agent.user, label="p")
    cookie = _opened(raw).cookies["sessionid"].value
    scope = {"headers": [(b"cookie", f"sessionid={cookie}".encode())]}
    assert _session_user_sync(scope) == (agent.user, True)
    row.revoked_at = timezone.now()
    row.save(update_fields=["revoked_at"])
    assert _session_user_sync(scope) is None


@pytest.mark.parametrize("marker, live", [
    (None, True),
    (True, False),
    ({}, True),
    ({"minted_for_email": "a@b.c"}, False),
    ({"minted_at": "not a date"}, False),
])
def test_a_marker_that_says_too_little_opens_nothing(marker, live):
    session = SessionStore()
    if marker is not None:
        session[DEBUG_SESSION_MARKER] = marker
    assert is_live(session) is live


def test_a_session_with_no_token_recorded_ends_however_much_it_is_used():
    session = SessionStore()
    for age, live in ((MAX_TTL_SECONDS - 60, True), (MAX_TTL_SECONDS + 60, False)):
        session[DEBUG_SESSION_MARKER] = {"minted_at": (timezone.now() - timedelta(seconds=age)).isoformat()}
        assert is_live(session) is live


def test_only_the_runner_is_answered_with_a_turns_tokens(agent, runner, turn_login):  # noqa: F811
    raw, row = turn_login
    turn = row.turn_grant.turn
    base = f"/api/harness/runners/{runner.pk}/turns/{turn.pk}"
    assert _bearer(raw).get(f"{base}/connections/google/temporary").status_code == 403
    assert _bearer(raw).post(f"{base}/github-token").status_code == 403
    owner_raw, _ = PersonalToken.create_for_user(user=runner.owner, label="owner")
    assert _bearer(owner_raw).get(f"{base}/connections/google/temporary").status_code == 403
    # The runner itself gets past the door: nothing is lent here, so 404.
    assert _bearer(_runner_token(runner)).get(f"{base}/connections/google/temporary").status_code == 404


def test_no_tool_and_no_act_as_token_reaches_a_turns_tokens():
    assert "turn_temporary_token" in api_tools.EXCLUDED
    for tail in ("agent-token", "github-token", "connections/google/temporary", "connections/google"):
        assert act_as.excluded(f"/api/harness/runners/r/turns/t/{tail}", "GET"), tail
