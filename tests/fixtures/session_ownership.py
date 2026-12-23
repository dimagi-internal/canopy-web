"""The world the child-session ownership tests share: a workspace with jj (owner), mate
(editor), Ada and Hal (agents whose logins are editors), a chat of jj's with Ada whose turn is
running, and jj's runner — plus the few helpers that make a child in it."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionParticipant
from apps.harness.models import Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import editors_run
from tests.token_helpers import pat_client

User = get_user_model()


@pytest.fixture
def w():
    jj = User.objects.create_user("jj", "jj@dimagi.com")
    mate = User.objects.create_user("mate", "mate@dimagi.com")
    ada_login = User.objects.create_user("ada", "ada@dimagi-ai.com")
    hal_login = User.objects.create_user("hal", "hal@dimagi-ai.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    for u, role in ((jj, WorkspaceMembership.OWNER), (mate, WorkspaceMembership.EDITOR),
                    (ada_login, WorkspaceMembership.EDITOR), (hal_login, WorkspaceMembership.EDITOR)):
        WorkspaceMembership.objects.create(workspace=ws, user=u, role=role)
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=jj, user=ada_login)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=jj, user=hal_login)
    editors_run(hal)
    parent = Session.objects.create(workspace=ws, agent=ada, created_by=jj, title="jj and ada")
    SessionParticipant.objects.create(session=parent, user=jj, role=SessionParticipant.OWNER)
    turn = Turn.objects.create(chat_session=parent, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="go",
                               idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=jj,
                               initiator_assurance="session", status=Turn.RUNNING)
    box = Runner.objects.create(name="cloud-1", kind=Runner.EMDASH, owner=jj, workspace=ws,
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    return {"ws": ws, "jj": jj, "mate": mate, "ada": ada, "hal": hal, "ada_login": ada_login,
            "parent": parent, "turn": turn, "box": box}


def _create(client, w, **body):
    payload = {"agent_slug": "hal", "title": "child",
               "parent": {"turn": str(w["turn"].pk), "session": str(w["parent"].pk)}, **body}
    return client.post("/api/canopy-sessions/", payload, content_type="application/json")


def _as(user) -> Client:
    c = Client()
    c.force_login(user)
    return c


def _managed_child(w):
    r = _create(pat_client(w["ada_login"]), w, ownership="managed")
    return Session.objects.get(pk=r.json()["id"])


def _dispatched_turn(child, w, **fields):
    """The live turn a runner runs in a dispatched child: it names the session it made. The
    turn that dispatched it is over: a managed child outlives it."""
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    return Turn.objects.create(**{"canopy_session": child, "agent": w["hal"], "origin": Turn.ORIGIN_API,
                                  "prompt": "build it", "status": Turn.RUNNING, "ownership": "managed",
                                  "idempotency_key": uuid.uuid4().hex, "initiator_kind": "user",
                                  "initiator_user": w["ada_login"], **fields})


def _reports_in_parent(w):
    return Turn.objects.filter(chat_session=w["parent"], prompt__startswith="REPORT BACK")


def _orphan(w, *, reply="All done, PR merged.", turn_status=Turn.DONE, reported=True):
    """A managed child whose parent turn is over, quiet for two days after one turn of work.
    `reported`: it reported back as finished after that turn (the case the reaper closes)."""
    child = _managed_child(w)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="x", status=turn_status,
                        idempotency_key=uuid.uuid4().hex)
    Message.objects.create(session=child, role=Message.USER, plaintext="go", typed=True, turn_index=0)
    Message.objects.create(session=child, role=Message.ASSISTANT, plaintext=reply, turn_index=1)
    old = timezone.now() - timedelta(days=2)
    Session.objects.filter(pk=child.pk).update(created_at=old)
    Message.objects.filter(session=child).update(created_at=old)
    if reported:
        Session.objects.filter(pk=child.pk).update(reported_back_at=timezone.now())
        child.refresh_from_db()
    return child


U, A, CALL, RESULT = Message.USER, Message.ASSISTANT, Message.TOOL_USE, Message.TOOL_RESULT
DIED = ((U, "/hal:turn alarm"), (CALL, ""), (RESULT, "Exit code 137"))


def _session(w, rows=DIED, *, idle_min=20, origin=Turn.ORIGIN_EMAIL, turn=None, **binding):
    """A session the laptop made for an alarm: its turn done at creation, its box reporting it."""
    now = timezone.now()
    then = now - timedelta(minutes=idle_min)
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], title="hal: alarm", origin="runner")
    t = Turn.objects.create(**{**dict(
        agent=w["hal"], canopy_session=s, origin=origin, prompt="/hal:turn alarm", status=Turn.DONE, turn_mode="auto",
        initiator_kind="system", claimed_by=w["box"], finished_at=then - timedelta(minutes=2),
        idempotency_key=uuid.uuid4().hex), **(turn or {})})
    for i, (role, text) in enumerate(rows):
        Message.objects.create(session=s, role=role, plaintext=text, turn_index=i)
    Message.objects.filter(session=s).update(created_at=then)
    Session.objects.filter(pk=s.pk).update(created_at=then - timedelta(minutes=3))
    Turn.objects.filter(pk=t.pk).update(created_at=then - timedelta(minutes=3))
    RunnerBinding.objects.create(**{**dict(
        session=s, runner=w["box"], session_key=f"c-{s.pk}", agent_status="idle", reported_at=now, live_seen_at=now,
        last_interacted_at=then), **binding})
    return s, t
