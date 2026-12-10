"""A confined email turn reads and answers its OWN thread with its caller token — nothing else.

An agent's caller turn (read mode) on a canopy-hosted (SES) mailbox holds a `cct_` caller token
and no login, so without `apps/mail/caller_thread.py` it could not even read the message it was
woken to answer. The token reaches exactly: resolve that thread, read it, reply on it — to people
already on it, with no Bcc and no attachment. Driven through the real middleware stack.
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.harness import caller_tokens
from apps.harness import initiator as who
from apps.harness.models import CallerToken, Turn
from apps.mail import ses
from apps.mail.models import MailDomain, MailMessage, MailRoute, MailThread
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import editors_run
from tests.token_helpers import bearer_headers

pytestmark = pytest.mark.django_db
M = WorkspaceMembership


@pytest.fixture()
def w(settings, monkeypatch):
    settings.MAIL_ENABLED = True
    sent = []
    monkeypatch.setattr(ses, "send_raw", lambda **kw: sent.append(kw) or f"ses-{len(sent)}")
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    M.objects.create(user=owner, workspace=ws, role=M.OWNER)
    d = MailDomain.objects.create(workspace=ws, name="dimagi.ai", status="verified", daily_send_cap=50)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=owner, email="eva@dimagi.ai")
    eva.user = User.objects.create_user("eva-login", "eva@dimagi.ai", "pw")
    eva.save(update_fields=["user"])
    M.objects.create(user=eva.user, workspace=ws, role=M.EDITOR)
    editors_run(eva)
    route = MailRoute.objects.create(domain=d, local_part="eva", kind="agent", agent=eva)
    mine = _thread(route, "otto@dimagi.ai", cc=["amy@dimagi.com"])
    other = _thread(route, "someone@else.org")
    return type("W", (), dict(owner=owner, ws=ws, eva=eva, route=route, mine=mine, other=other,
                              sent=sent))


def _thread(route, sender, cc=()):
    t = MailThread.objects.create(workspace=route.workspace, route=route, subject="Hello", message_count=1)
    MailMessage.objects.create(thread=t, direction="in", message_id=f"<{uuid.uuid4().hex}@x.org>",
                               from_addr=sender, to=["eva@dimagi.ai"], cc=list(cc), subject="Hello",
                               text="hi")
    return t


def _turn(w, *, thread=None, origin=Turn.ORIGIN_EMAIL, capability="ask", agent=None):
    agent = agent or w.eva
    session = Session.objects.create(workspace=w.ws, agent=agent, created_by=w.owner, title="mail")
    ref = {"thread_id": str((thread or w.mine).uuid), "backend": "ses"} if origin == Turn.ORIGIN_EMAIL else {}
    return Turn.objects.create(chat_session=session, origin=origin, origin_ref=ref, prompt="turn",
                               idempotency_key=uuid.uuid4().hex, initiator_kind=who.USER,
                               initiator_user=w.owner, initiator_assurance=who.SESSION,
                               capability=capability)


def _token(turn, **kw):
    return bearer_headers(caller_tokens.mint(turn, **kw))


def _read(client, t, headers):
    return client.get(f"/api/mail/threads/dimagi/{t.uuid}", **headers)


def _reply(client, t, headers, **body):
    return client.post(f"/api/mail/threads/dimagi/{t.uuid}/reply", {"text": "hi", **body},
                       content_type="application/json", **headers)


# -- its own thread ------------------------------------------------------------

def test_a_confined_email_turn_resolves_reads_and_replies_on_its_own_thread(client, w):
    h = _token(_turn(w))
    r = client.get("/api/mail/resolve", {"thread": str(w.mine.uuid)}, **h)
    assert r.status_code == 200, r.content
    assert r.json()["agent"] == "eva" and r.json()["workspace"] == "dimagi"
    r = _read(client, w.mine, h)
    assert r.status_code == 200, r.content
    assert r.json()["messages"][0]["from_addr"] == "otto@dimagi.ai"
    r = _reply(client, w.mine, h)
    assert r.status_code == 200, r.content
    assert w.sent[0]["from_addr"] == "eva@dimagi.ai" and w.sent[0]["to"] == ["otto@dimagi.ai"]


def test_reply_all_to_the_threads_own_people_is_allowed(client, w):
    r = _reply(client, w.mine, _token(_turn(w)), to=["Otto@dimagi.ai"], cc=["amy@dimagi.com"])
    assert r.status_code == 200, r.content


# -- nothing else --------------------------------------------------------------

def test_another_thread_of_the_same_agent_is_refused(client, w):
    h = _token(_turn(w))
    assert client.get("/api/mail/resolve", {"thread": str(w.other.uuid)}, **h).status_code == 403
    assert _read(client, w.other, h).status_code == 403
    assert _reply(client, w.other, h).status_code == 403
    assert w.sent == []


@pytest.mark.parametrize("method,path,body", [
    ("get", "/api/mail/threads/dimagi", None),                                  # list
    ("post", "/api/mail/send/dimagi", {"agent": "eva", "to": ["otto@dimagi.ai"],
                                       "subject": "s", "text": "x"}),          # a new thread
    ("get", "/api/mail/resolve?address=eva@dimagi.ai", None),                   # an address
    ("get", "/api/mail/agents/eva/mailbox", None),
])
def test_every_other_mail_request_is_refused(client, w, method, path, body):
    h = _token(_turn(w))
    kw = {"data": body, "content_type": "application/json"} if body else {}
    r = getattr(client, method)(path, **kw, **h)
    assert r.status_code == 403 and "one email thread" in r.json()["detail"]
    assert w.sent == []


def test_a_state_change_on_its_own_thread_is_refused(client, w):
    r = client.post(f"/api/mail/threads/dimagi/{w.mine.uuid}/state", {"archived": True},
                    content_type="application/json", **_token(_turn(w)))
    assert r.status_code == 403
    w.mine.refresh_from_db()
    assert w.mine.archived is False


def test_a_scoped_token_does_not_get_the_agents_mailbox(client, w):
    # A full-profile (scoped) token reads as its asker, never as the agent; writes stay refused.
    outsider = User.objects.create_user("o", "o@o.org", "pw")
    turn = _turn(w, capability="")
    turn.initiator_user = outsider
    turn.save(update_fields=["initiator_user"])
    h = _token(turn, scoped=True)
    assert _read(client, w.mine, h).status_code in (403, 404)
    assert _reply(client, w.mine, h).status_code == 403
    assert w.sent == []


def test_a_non_email_turn_is_refused_as_before(client, w):
    h = _token(_turn(w, origin=Turn.ORIGIN_CANOPY_WEB_CHAT))
    assert _read(client, w.mine, h).status_code == 401
    assert _reply(client, w.mine, h).status_code == 401


def test_an_agent_that_does_not_own_the_mailbox_is_refused(client, w):
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=w.ws, owner=w.owner)
    hal.user = User.objects.create_user("hal-login", "hal@dimagi.ai", "pw")
    hal.save(update_fields=["user"])
    M.objects.create(user=hal.user, workspace=w.ws, role=M.EDITOR)
    editors_run(hal)
    h = _token(_turn(w, agent=hal))
    assert _read(client, w.mine, h).status_code == 403


def test_an_agent_with_no_login_is_refused(client, w):
    turn = _turn(w)
    Agent.objects.filter(pk=w.eva.pk).update(user=None)
    assert _read(client, w.mine, _token(turn)).status_code == 403


# -- the reply never widens the audience ---------------------------------------

@pytest.mark.parametrize("body", [
    {"to": ["stranger@evil.org"]},
    {"to": ["otto@dimagi.ai"], "cc": ["stranger@evil.org"]},
    {"to": ["otto@dimagi.ai"], "bcc": ["amy@dimagi.com"]},
    {"to": ["otto@dimagi.ai"], "attachments": [str(uuid.uuid4())]},
])
def test_a_reply_that_widens_the_audience_is_refused(client, w, body):
    r = _reply(client, w.mine, _token(_turn(w)), **body)
    assert r.status_code == 403, r.content
    assert "confined turn" in r.json()["detail"]
    assert w.sent == []


def test_a_foreign_reply_to_default_is_still_held_to_the_thread(client, w):
    # Reply-To on the sender's own domain steers the default recipient; it is not on the thread.
    MailMessage.objects.filter(thread=w.mine).update(reply_to=["team@dimagi.ai"])
    r = _reply(client, w.mine, _token(_turn(w)))
    assert r.status_code == 403 and "team@dimagi.ai" in r.json()["detail"]


# -- a dead token is nothing ---------------------------------------------------

def test_an_expired_token_is_refused(client, w):
    h = _token(_turn(w))
    CallerToken.objects.update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    assert _read(client, w.mine, h).status_code == 401
    assert _reply(client, w.mine, h).status_code == 401


def test_a_void_token_is_refused(client, w):
    turn = _turn(w)
    h = _token(turn)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.FAILED,
                                           finished_at=timezone.now() - dt.timedelta(hours=1))
    assert _read(client, w.mine, h).status_code == 401


def test_a_sensitive_turn_is_refused(client, w, monkeypatch):
    from apps.harness import caller_tokens as ct

    real = ct.resolve

    def sensitive(raw):
        g = real(raw)
        if g is not None:
            g.sensitive = True
        return g

    monkeypatch.setattr(ct, "resolve", sensitive)
    assert _read(client, w.mine, _token(_turn(w))).status_code == 401
