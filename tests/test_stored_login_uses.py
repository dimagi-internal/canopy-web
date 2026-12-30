"""Every use of an agent's STORED canopy login is recorded — and nothing else changes.

The stored login (the vault's `CANOPY_WEB_PAT`) is a fallback under review
(`apps/tokens/stored_login.py`): a use is one aggregated `AgentStoredLoginUse` row per day,
route template, client, address, fallback reason and turn; a turn's or session's own login
and a person's token are never recorded; recording never refuses or fails a request.
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness.models import Runner, Turn, TurnAgentToken
from apps.mcp.api_tools import FORWARDED_HEADERS
from apps.tokens import stored_login
from apps.tokens.models import AgentStoredLoginUse, PersonalToken
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


@built_once
def owner():
    return User.objects.create_user("olive", "olive@dimagi.com", "pw")


@built_once
def agent(owner):
    ws = a_workspace()
    wsvc.ensure_member(ws, owner, WorkspaceMembership.OWNER)
    login = User.objects.create_user("echo-agent", "echo@dimagi-ai.com", "pw")
    return Agent.objects.create(slug="echo", name="Echo", workspace=ws, owner=owner, user=login)


@built_once
def stored(agent):
    raw, tok = PersonalToken.create_for_user(user=agent.user, label="canopy-pat", ttl_days=0)
    return raw, tok


def _get(raw, path="/api/me/", **headers):
    return Client().get(path, HTTP_AUTHORIZATION=f"Bearer {raw}", **headers)


def test_a_stored_login_use_is_recorded_with_its_route_reason_and_turn(agent, stored):
    raw, tok = stored
    turn = str(uuid.uuid4())
    r = _get(raw, HTTP_USER_AGENT="canopy-cli/1.0", HTTP_X_CANOPY_LOGIN_FALLBACK="turn-token-refused-409",
             HTTP_X_CANOPY_TURN_ID=turn)
    assert r.status_code == 200
    row = AgentStoredLoginUse.objects.get()
    assert (row.agent_id, row.token_id, row.method, row.via) == (agent.pk, tok.pk, "GET", "rest")
    assert row.route.startswith("api/") and "me" in row.route
    assert (row.client, row.reason, row.turn_id, row.count, row.last_status) == (
        "canopy-cli/1.0", "turn-token-refused-409", turn, 1, 200)
    assert raw not in str(row.__dict__)


def test_uses_within_a_minute_are_counted_at_the_next_write(agent, stored, monkeypatch):
    raw, _ = stored
    for _ in range(3):
        _get(raw)
    row = AgentStoredLoginUse.objects.get()
    assert row.count == 1  # the first wrote; two more wait in the cache
    cache.delete_many([k for k in (f"stored-login:flush:{row.key}",)])
    _get(raw)
    row.refresh_from_db()
    assert row.count == 4
    assert AgentStoredLoginUse.objects.count() == 1


def test_a_different_reason_or_route_is_its_own_row(agent, stored):
    raw, _ = stored
    _get(raw, HTTP_X_CANOPY_LOGIN_FALLBACK="no-turn")
    _get(raw, HTTP_X_CANOPY_LOGIN_FALLBACK="opted-out")
    _get(raw, path="/api/agents/echo/")
    assert AgentStoredLoginUse.objects.count() == 3
    assert set(AgentStoredLoginUse.objects.values_list("reason", flat=True)) == {"no-turn", "opted-out", ""}


def test_a_turns_own_login_is_not_recorded(agent, owner):
    raw, tok = PersonalToken.create_for_user(user=agent.user, label="turn", ttl_days=1)
    runner = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=owner, workspace=agent.workspace)
    turn = Turn.objects.create(agent=agent, origin=Turn.ORIGIN_EMAIL, prompt="x",
                               idempotency_key=uuid.uuid4().hex, status=Turn.CLAIMED, claimed_by=runner)
    TurnAgentToken.objects.create(turn=turn, runner=runner, token=tok)
    assert _get(raw).status_code == 200
    assert not AgentStoredLoginUse.objects.exists()


def test_a_persons_token_is_not_recorded(owner):
    raw, _ = PersonalToken.create_for_user(user=owner, label="mine")
    assert _get(raw).status_code == 200
    assert not AgentStoredLoginUse.objects.exists()


def test_recording_never_fails_the_request(agent, stored, monkeypatch):
    raw, _ = stored

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(stored_login, "_write", boom)
    assert _get(raw).status_code == 200


def test_a_reason_is_kept_as_a_short_code():
    assert stored_login.clean_reason("Turn-Token-Refused-409") == "turn-token-refused-409"
    assert stored_login.clean_reason("a b\n<script>") == "abscript"
    assert len(stored_login.clean_reason("x" * 500)) == 64


def test_an_mcp_call_forwards_the_reason():
    assert "x-canopy-login-fallback" in FORWARDED_HEADERS


def test_an_mcp_tool_call_is_recorded_as_mcp(agent, stored):
    _, tok = stored

    class Req:
        auth_credential = {"type": "pat", "id": tok.pk}
        via_mcp = True
        method = "GET"
        resolver_match = None
        META = {"HTTP_X_CANOPY_LOGIN_FALLBACK": "session-token-miss", "REMOTE_ADDR": "10.0.0.1"}

    class Resp:
        status_code = 200

    stored_login.note_request(Req(), Resp())
    row = AgentStoredLoginUse.objects.get()
    assert (row.via, row.reason, row.route, row.ip) == ("mcp", "session-token-miss", "(unmatched)", "10.0.0.1")


# ---- the review route -------------------------------------------------------------------

def _uses(user, query=""):
    c = Client()
    c.force_login(user)
    return c.get(f"/api/agents/stored-login-uses{query}")


def test_a_workspace_owner_reads_the_uses(agent, stored, owner):
    raw, _ = stored
    _get(raw, HTTP_X_CANOPY_LOGIN_FALLBACK="no-turn")
    r = _uses(owner, "?agent=echo")
    assert r.status_code == 200, r.content
    (row,) = r.json()
    assert (row["agent"], row["reason"], row["count"], row["token_label"]) == ("echo", "no-turn", 1, "canopy-pat")
    assert "token" not in {k for k in row if k not in ("token_id", "token_label")}


def test_since_narrows_by_day(agent, stored, owner):
    raw, _ = stored
    _get(raw)
    AgentStoredLoginUse.objects.update(day=timezone.localdate() - dt.timedelta(days=40))
    assert _uses(owner).json() == []
    since = (timezone.localdate() - dt.timedelta(days=45)).isoformat()
    assert len(_uses(owner, f"?since={since}").json()) == 1


def test_who_can_see_an_agent_but_not_open_the_list_is_told_who_may(agent, stored):
    raw, _ = stored
    _get(raw)
    editor = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    wsvc.ensure_member(agent.workspace, editor, WorkspaceMembership.EDITOR)
    assert _uses(editor).json() == []
    refused = _uses(editor, "?agent=echo")
    assert refused.status_code == 403
    assert "an owner of its workspace" in refused.json()["detail"]
    assert "stored" in refused.json()["detail"] and "canopy-pat" not in refused.content.decode()


def test_who_may_not_know_of_an_agent_gets_the_answer_for_one_that_does_not_exist(agent, stored):
    """The same answer to the letter, whether the agent exists, was used or neither: signed in with no
    workspace of its own, as the owner of another workspace, and through that workspace's address."""
    raw, _ = stored
    _get(raw)
    nobody = User.objects.create_user("nobody", "nobody@dimagi.com", "pw")
    owner_elsewhere = User.objects.create_user("else", "else@dimagi.com", "pw")
    wsvc.ensure_member(a_workspace("elsewhere"), owner_elsewhere, WorkspaceMembership.OWNER)
    for user in (nobody, owner_elsewhere):
        real, made_up = _uses(user, "?agent=echo"), _uses(user, "?agent=ghost")
        assert (real.status_code, made_up.status_code) == (404, 404)
        assert real.json()["detail"].replace("echo", "ghost") == made_up.json()["detail"]
    editor = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    wsvc.ensure_member(agent.workspace, editor, WorkspaceMembership.EDITOR)
    assert _uses(editor, "?agent=ghost").status_code == 404
    c = Client()
    c.force_login(owner_elsewhere)
    assert c.get("/api/w/elsewhere/agents/stored-login-uses?agent=echo").status_code == 404
