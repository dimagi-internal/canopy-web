"""An agent's own login is a VIEWER in its workspace (`give_agent_canopy_login` makes it so),
and it still answers its OWN mailbox's threads as itself.

The virtual board's advisors are viewers in their team's workspace: their email turns wrote a
reply and `POST /reply` refused it, `403 not allowed`, because replying asked `agent.work`
(editor) of whoever called. Replying as the agent from its own mailbox needs no workspace role:
every other rule on the reply (FULL on the agent, the caller thread's confinement, recipients)
still holds. Anyone else, an agent's login included, still needs `agent.work`.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.harness import caller_tokens
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.mail import ses
from apps.mail.models import MailDomain, MailMessage, MailRoute, MailThread
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import editors_run
from tests.token_helpers import bearer_headers, pat_headers

pytestmark = pytest.mark.django_db
M = WorkspaceMembership


def _advisor(ws, owner, d, slug):
    a = Agent.objects.create(slug=slug, name=slug, workspace=ws, owner=owner, email=f"{slug}@dimagi.ai")
    a.user = User.objects.create_user(f"{slug}-login", f"{slug}@dimagi.ai", "pw")
    a.save(update_fields=["user"])
    M.objects.create(user=a.user, workspace=ws, role=M.VIEWER)
    editors_run(a)
    route = MailRoute.objects.create(domain=d, local_part=slug, kind="agent", agent=a)
    t = MailThread.objects.create(workspace=ws, route=route, subject="Board pack", message_count=1)
    MailMessage.objects.create(thread=t, direction="in", message_id=f"<{uuid.uuid4().hex}@x.org>",
                               from_addr="jj@dimagi.com", to=[f"{slug}@dimagi.ai"], subject="Board pack",
                               text="thoughts?")
    return a, t


@pytest.fixture()
def w(settings, monkeypatch):
    settings.MAIL_ENABLED = True
    sent = []
    monkeypatch.setattr(ses, "send_raw", lambda **kw: sent.append(kw) or f"ses-{len(sent)}")
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="board", display_name="Board", created_by=owner)
    M.objects.create(user=owner, workspace=ws, role=M.OWNER)
    d = MailDomain.objects.create(workspace=ws, name="dimagi.ai", status="verified", daily_send_cap=50)
    ben, ben_t = _advisor(ws, owner, d, "ben")
    paul, paul_t = _advisor(ws, owner, d, "paul")
    reader = User.objects.create_user("vi", "vi@dimagi.com", "pw")
    M.objects.create(user=reader, workspace=ws, role=M.VIEWER)
    return type("W", (), dict(owner=owner, ws=ws, ben=ben, ben_t=ben_t, paul=paul, paul_t=paul_t,
                              reader=reader, sent=sent))


def _reply(client, t, headers):
    return client.post(f"/api/mail/threads/board/{t.uuid}/reply", {"text": "my view"},
                       content_type="application/json", **headers)


def _caller_token(w, agent, t):
    session = Session.objects.create(workspace=w.ws, agent=agent, created_by=w.owner, title="mail")
    turn = Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_EMAIL,
                               origin_ref={"thread_id": str(t.uuid), "backend": "ses"}, prompt="turn",
                               idempotency_key=uuid.uuid4().hex, initiator_kind=who.USER,
                               initiator_user=w.owner, initiator_assurance=who.SESSION, capability="ask")
    return bearer_headers(caller_tokens.mint(turn))


def test_a_viewer_agent_login_replies_on_its_own_mailbox(client, w):
    r = _reply(client, w.ben_t, pat_headers(w.ben.user))
    assert r.status_code == 200, r.content
    assert w.sent[0]["from_addr"] == "ben@dimagi.ai" and w.sent[0]["to"] == ["jj@dimagi.com"]


def test_a_viewer_agents_confined_email_turn_replies_on_its_own_thread(client, w):
    r = _reply(client, w.ben_t, _caller_token(w, w.ben, w.ben_t))
    assert r.status_code == 200, r.content
    # The sent message names its turn and request (`turn_asker.turn_id_of`).
    sent = MailMessage.objects.get(thread=w.ben_t, direction=MailMessage.OUT)
    assert (sent.turn_id, sent.request_id) == (str(Turn.objects.get().pk), r["X-Request-Id"])
    assert w.sent[0]["from_addr"] == "ben@dimagi.ai"


def test_a_viewer_agent_login_may_not_reply_as_another_agent(client, w):
    r = _reply(client, w.paul_t, pat_headers(w.ben.user))
    assert r.status_code == 403
    assert w.sent == []


def test_a_viewer_person_still_may_not_reply_as_an_agent(client, w):
    r = _reply(client, w.ben_t, pat_headers(w.reader))
    assert r.status_code == 403
    assert w.sent == []


def test_a_viewer_agent_login_marks_its_own_thread_read(client, w):
    r = client.post(f"/api/mail/threads/board/{w.ben_t.uuid}/state", {"unread": False},
                    content_type="application/json", **pat_headers(w.ben.user))
    assert r.status_code == 200, r.content
