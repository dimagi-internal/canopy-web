"""A chat with no agent in it (a repo or project chat) asks to act as the person attending it,
with its own caller token, exactly as an agent's turn does with its turn login
(`apps/harness/act_as.py::_chat_ask`).

Pinned here: the person must be typing in the canopy-web chat and present in it; the grant
names no agent and is attributed "chat as <person>"; only that conversation's caller token
collects and stops it; it still needs the person's own passkey approval, and the token it
yields signs in as them for the same routes, the same 30 minutes and the same exclusions.
"""
# ruff: noqa: F811 — `w` and `_fresh_cache` are pytest fixtures shared from test_act_as_you_on_canopy
from __future__ import annotations

import json
import uuid

import pytest
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions.models import Session
from apps.harness import act_as, caller_tokens
from apps.harness.models import ActAsGrant, Turn
from tests.test_act_as_you_on_canopy import REQUESTS, _approve, _fresh_cache, w  # noqa: F401 — fixtures
from tests.token_helpers import bearer_headers

pytestmark = pytest.mark.django_db


@pytest.fixture
def present(monkeypatch):
    """The person is in the chat now (`presence.is_present`)."""
    from apps.canopy_sessions import presence

    monkeypatch.setattr(presence, "is_present", lambda session_id, user_id: True)


def _chat(w, *, by=None, **turn_kw):
    """A project chat with no agent, and the person's current message in it."""
    session = Session.objects.create(workspace=w["ws"], project="canopy-web", created_by=w["jj"],
                                     title="repo chat")
    turn_kw.setdefault("status", Turn.RUNNING)
    turn = Turn.objects.create(
        agent=None, chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="publish my drafts",
        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_via="chat",
        initiator_assurance="session", initiator_user=by or w["jj"], claimed_by=w["box"], **turn_kw)
    return session, turn, caller_tokens.mint(turn, scoped=True)


def _ask(token, scope="write", reason="Publish my two project-files drafts"):
    return Client().post(REQUESTS, json.dumps({"reason": reason, "scope": scope}),
                         content_type="application/json", **bearer_headers(token))


def test_an_agentless_chat_asks_and_the_grant_names_no_agent(w, present):
    session, turn, token = _chat(w)
    asked = _ask(token)
    assert asked.status_code == 201, asked.content
    grant = ActAsGrant.objects.get(pk=asked.json()["id"])
    assert grant.agent is None and grant.person == w["jj"] and grant.login_session_id == session.pk
    assert act_as.attribution(grant) == f"chat as {w['jj'].email}"
    status = Client().get(f"{REQUESTS}{grant.pk}", **bearer_headers(token)).json()
    assert status["agent"] == "chat" and status["token"] is None  # nothing until the passkey approval


def test_the_passkey_approval_gives_that_chat_a_token_once(w, present):
    _, _, token = _chat(w)
    gid = _ask(token).json()["id"]
    assert _approve(w, gid, "write").status_code == 200
    first = Client().get(f"{REQUESTS}{gid}", **bearer_headers(token)).json()
    assert first["status"] == ActAsGrant.APPROVED and first["token"].startswith(act_as.PREFIX)
    again = Client().get(f"{REQUESTS}{gid}", **bearer_headers(token)).json()
    assert again["token"] is None
    raw = first["token"]
    me = Client().get("/api/me/", **bearer_headers(raw))
    assert me.status_code == 200 and me.json()["email"] == w["jj"].email
    assert Client().get("/api/tokens/", **bearer_headers(raw)).status_code == 403  # still excluded


def test_a_person_who_is_not_present_is_not_asked(w):
    _, _, token = _chat(w)
    asked = _ask(token)
    assert asked.status_code == 403 and "present" in asked.json()["detail"]


def test_a_finished_turn_or_an_agents_chat_asks_no_one(w, present):
    _, _, token = _chat(w, status=Turn.DONE, finished_at=timezone.now())
    assert _ask(token).status_code in (401, 403)
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"], title="hal chat")
    turn = Turn.objects.create(
        agent=None, chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="x",
        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_via="chat",
        initiator_assurance="session", initiator_user=w["jj"], claimed_by=w["box"], status=Turn.RUNNING)
    with pytest.raises(act_as.Refused) as exc:
        act_as._chat_turn(w["jj"], {"type": "caller_token", "id": 1, "turn_id": str(turn.pk)})
    assert "agent's turn asks with the login" in str(exc.value)


def test_another_conversations_caller_token_neither_reads_nor_stops_it(w, present):
    _, _, token = _chat(w)
    gid = _ask(token).json()["id"]
    _, _, other = _chat(w)
    assert Client().get(f"{REQUESTS}{gid}", **bearer_headers(other)).status_code == 404
    assert Client().post(f"{REQUESTS}{gid}/stop", **bearer_headers(other)).status_code == 404
    stopped = Client().post(f"{REQUESTS}{gid}/stop", **bearer_headers(token))
    assert stopped.status_code == 200 and stopped.json()["status"] == ActAsGrant.STOPPED


def test_the_approval_card_says_it_is_a_chat_with_no_agent(w, present):
    from apps.approvals.models import ApprovalRequest

    _, _, token = _chat(w)
    gid = _ask(token).json()["id"]
    card = ApprovalRequest.objects.get(idempotency_key=f"agent.act_as:{gid}")
    assert "this canopy chat (no agent)" in card.title and card.workspace_id == w["ws"].pk
