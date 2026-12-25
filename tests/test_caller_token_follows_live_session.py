"""A laptop session's caller token lives as long as the session does, not its last turn.

On a laptop (emdash) runner a turn's end is not the end of the work: a chat turn finishes
when its reply is back, a runner that misses heartbeats has its turn marked lost, and the
Claude session goes on, woken by its own background jobs. Its canopy calls must keep
answering until the session itself ends. Driven through the real REST middleware and the
MCP verifier.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness import caller_tokens
from apps.harness import initiator as who
from apps.harness.models import CallerToken, Runner, Turn
from apps.mcp.auth import CanopyPATVerifier
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.token_helpers import bearer_headers
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
M = WorkspaceMembership
KEY = "c-harden-7fe8"


@built_once
def w():
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    lili = User.objects.create_user("lili", "lili@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    M.objects.create(user=jj, workspace=ws, role=M.OWNER)
    M.objects.create(user=lili, workspace=ws, role=M.EDITOR)
    runner = Runner.objects.create(name="laptop", kind=Runner.EMDASH, owner=jj, workspace=ws)
    session = Session.objects.create(workspace=ws, project="connect-labs", created_by=jj, title="work")
    RunnerBinding.objects.create(session=session, runner=runner, session_key=KEY)
    return {"jj": jj, "lili": lili, "ws": ws, "runner": runner, "session": session}


def _turn(w, *, status=Turn.DONE, note="chat reply bridged (2988 chars)", user=None, ago=1, **over):
    """A turn that ended `ago` hours ago (the clock the ten-minute cutoff runs from)."""
    fields = {"chat_session": w["session"], "origin": Turn.ORIGIN_CANOPY_WEB_CHAT, "prompt": "go on",
              "idempotency_key": uuid.uuid4().hex, "initiator_kind": who.USER,
              "initiator_user": user or w["jj"], "initiator_assurance": who.SESSION,
              "claimed_by": w["runner"], "status": status, "result_note": note,
              "finished_at": timezone.now() - timedelta(hours=ago), **over}
    return Turn.objects.create(**fields)


def _rest(client, raw):
    return client.get("/api/me/", **bearer_headers(raw))


def _mcp(raw):
    return async_to_sync(CanopyPATVerifier().verify_token)(raw)


@pytest.mark.parametrize("status, note", [
    (Turn.DONE, "chat reply bridged (2988 chars)"),
    (Turn.LOST, "[canopy] lost: the runner stopped heartbeating"),
])
def test_a_live_laptop_sessions_token_outlives_its_turn(client, w, status, note):
    raw = caller_tokens.mint(_turn(w, status=status, note=note), scoped=True)
    assert _rest(client, raw).status_code == 200
    assert _mcp(raw) is not None


def test_a_dispatch_typed_into_a_live_session_keeps_its_token(client, w):
    """A turn that is no chat turn finds its session by the key its runner recorded."""
    turn = _turn(w, chat_session=None, origin=Turn.ORIGIN_API, project="connect-labs", session_key=KEY,
                 note=f"delivered to existing session '{KEY}'")
    raw = caller_tokens.mint(turn, scoped=True)
    assert _rest(client, raw).status_code == 200


def test_an_agents_live_session_keeps_its_askers_token(w):
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=w["ws"], owner=w["jj"])
    Session.objects.filter(pk=w["session"].pk).update(agent=agent, project="")
    w["session"].refresh_from_db()
    grant = caller_tokens.resolve(caller_tokens.mint(_turn(w, user=w["lili"]), scoped=True))
    assert grant is not None and grant.user == w["lili"] and grant.read_only


def _archived(w):
    Session.objects.filter(pk=w["session"].pk).update(status=Session.ARCHIVED)


def _moved(w):
    other = Runner.objects.create(name="other", kind=Runner.EMDASH, owner=w["jj"], workspace=w["ws"])
    RunnerBinding.objects.update(runner=other)


def _unbound(w):
    RunnerBinding.objects.all().delete()


def _cloud(w):
    Runner.objects.filter(pk=w["runner"].pk).update(kind=Runner.CLOUD)


def _cancelled(w):
    Turn.objects.update(status=Turn.CANCELLED)


@pytest.mark.parametrize("ended", [_archived, _moved, _unbound, _cloud, _cancelled])
def test_it_dies_when_the_session_is_not_live_there(client, w, ended):
    raw = caller_tokens.mint(_turn(w), scoped=True)
    ended(w)
    resp = _rest(client, raw)
    assert resp.status_code == 401
    assert "its turn ended" in resp.json()["detail"]
    assert _mcp(raw) is None


def test_someone_elses_later_message_in_the_session_ends_it(w):
    """A dispatch's token names its own turn's asker, so once another person drives the
    session it must not go on reading as the first."""
    turn = _turn(w, chat_session=None, origin=Turn.ORIGIN_API, project="connect-labs", session_key=KEY,
                 note=f"delivered to existing session '{KEY}'", ago=2)
    raw = caller_tokens.mint(turn, scoped=True)
    assert caller_tokens.resolve(raw) is not None
    _turn(w, user=w["lili"])
    assert caller_tokens.resolve(raw) is None


def test_a_confined_token_still_ends_with_its_turn(w):
    turn = _turn(w)
    raw = caller_tokens.mint(turn)
    Turn.objects.filter(pk=turn.pk).update(capability="ask")
    assert caller_tokens.resolve(raw) is None


# -- the 401 says which cause it is ---------------------------------------------

def test_the_401_names_its_cause(client, w):
    def detail(raw):
        resp = _rest(client, raw)
        assert resp.status_code == 401
        text = resp.json()["detail"]
        assert text.startswith("this caller token does not reach REST: ")   # canopy's credential_guard reads this
        return text

    assert "did not issue" in detail("cct_" + "x" * 43)
    raw = caller_tokens.mint(_turn(w), scoped=True)
    CallerToken.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert "it expired" in detail(raw)

    raw = caller_tokens.mint(_turn(w), scoped=True)
    _turn(w, initiator_assurance=who.UNKNOWN)
    assert "verified asker" in detail(raw)

    agent = Agent.objects.create(slug="echo", name="Echo", workspace=w["ws"], owner=w["jj"])
    chat = Session.objects.create(workspace=w["ws"], agent=agent, created_by=w["jj"], title="agent chat")
    confined = _turn(w, chat_session=chat, status=Turn.RUNNING, finished_at=None)
    raw = caller_tokens.mint(confined)
    Turn.objects.filter(pk=confined.pk).update(capability="ask")
    assert "confined" in detail(raw)
