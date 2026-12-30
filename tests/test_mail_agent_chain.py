"""Agents that reply-all to each other stop on their own (agent_mail._agent_chain)."""
from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.harness.models import Turn
from apps.mail import agent_mail, ses
from apps.mail.models import MailDomain, MailMessage, MailRoute, MailThread
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db
PERSON = "jj@example.org"
_n = itertools.count(1)


@pytest.fixture()
def routes(settings, monkeypatch):
    settings.MAIL_ENABLED = True
    settings.MAIL_AGENT_REPLIES_PER_PERSON = 2
    monkeypatch.setattr(ses, "keep", lambda k: "kept/" + k)
    monkeypatch.setattr(ses, "send_raw", lambda **k: f"ses-{next(_n)}")
    u = User.objects.create_user("jj", PERSON, "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W", created_by=u)
    d = MailDomain.objects.create(workspace=ws, name="w1.example.com", status="verified")
    return [MailRoute.objects.create(
        domain=d, local_part=s, kind="agent",
        agent=Agent.objects.create(slug=s, name=s, workspace=ws, owner=u)) for s in ("one", "two")]


def _mail(sender, to, first=None):
    i = next(_n)
    return SimpleNamespace(
        headers_whole=True,
        message_id=f"<m{i}@x>", in_reply_to=first or "", references=[first] if first else [],
        from_addr=sender, from_name="", to=[to], cc=[], reply_to="", subject="Deck", text="hi", html="",
        attachments=[], automated=False, headers=[])


def _reply(route, thread):
    agent_mail.send(route, to=[PERSON], text="mine", thread=thread)


def test_an_agents_mail_wakes_another_agent_until_it_has_had_its_say(routes):
    one, two = routes
    ask = _mail(PERSON, one.address)
    assert agent_mail.deliver(one, ask, "k") == "agent"
    thread = MailThread.objects.get()
    for _ in range(2):
        assert agent_mail.deliver(one, _mail(two.address, one.address, ask.message_id), "k") == "agent"
        _reply(one, thread)
    turns = Turn.objects.count()
    held = _mail(two.address, one.address, ask.message_id)
    assert agent_mail.deliver(one, held, "k") == "stored:agent-chain"
    assert agent_mail.deliver(one, held, "k") == "duplicate"  # a redelivery does not wake it either
    assert Turn.objects.count() == turns
    thread.refresh_from_db()
    assert thread.unread is False and MailMessage.objects.filter(message_id=held.message_id).exists()


def test_a_person_always_wakes_the_agent_and_starts_the_count_again(routes):
    one, two = routes
    ask = _mail(PERSON, one.address)
    agent_mail.deliver(one, ask, "k")
    thread = MailThread.objects.get()
    for _ in range(3):
        _reply(one, thread)
    assert agent_mail.deliver(one, _mail(two.address, one.address, ask.message_id), "k") == "stored:agent-chain"
    assert agent_mail.deliver(one, _mail(PERSON, one.address, ask.message_id), "k") == "agent"
    assert agent_mail.deliver(one, _mail(two.address, one.address, ask.message_id), "k") == "agent"


def test_an_agent_known_only_by_its_own_address_counts_as_an_agent(routes):
    one, two = routes
    Agent.objects.filter(pk=two.agent_id).update(google_account="two@elsewhere.example")
    ask = _mail("two@elsewhere.example", one.address)
    agent_mail.deliver(one, ask, "k")
    thread = MailThread.objects.get()
    _reply(one, thread)
    _reply(one, thread)
    again = _mail("two@elsewhere.example", one.address, ask.message_id)
    assert agent_mail.deliver(one, again, "k") == "stored:agent-chain"


def test_zero_turns_the_limit_off(routes, settings):
    settings.MAIL_AGENT_REPLIES_PER_PERSON = 0
    one, two = routes
    ask = _mail(PERSON, one.address)
    agent_mail.deliver(one, ask, "k")
    for _ in range(5):
        _reply(one, MailThread.objects.get())
    assert agent_mail.deliver(one, _mail(two.address, one.address, ask.message_id), "k") == "agent"
