"""A reply goes to whoever holds the address when it arrives, never into an earlier holder's thread.

Changing what an address does edits its route in place, so a reply to a thread from before still named that
route. The copy kept for a person was put in the agent's old thread, which the whole workspace may read.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from apps.agents.models import Agent
from apps.mail import agent_mail, domains, inbound, ses
from apps.mail.models import MailDomain, MailMessage, MailRoute, MailThread
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as _c

pytestmark = pytest.mark.django_db
ADDRESS = "help@example.org"


@pytest.fixture()
def w(settings, monkeypatch):
    settings.MAIL_ENABLED = True
    box, woken, forwarded = {}, [], []
    monkeypatch.setattr(ses, "get_object", lambda key: box["raw"])
    monkeypatch.setattr(ses, "keep", lambda key: "kept/" + key.split("/", 1)[-1])
    monkeypatch.setattr(ses, "send_raw", lambda **kw: forwarded.append(kw["to"]) or "ses-1")
    monkeypatch.setattr(agent_mail, "_wake",
                        lambda route, parsed, msg, thread, via=None: woken.append((route.agent.slug, thread.pk)))
    people = {n: User.objects.create_user(n, f"{n}@mail.test", "pw") for n in ("owner", "person", "second", "member")}
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=people["owner"])
    for name, user in people.items():
        WorkspaceMembership.objects.create(workspace=ws, user=user, role="owner" if name == "owner" else "editor")
    d = MailDomain.objects.create(workspace=ws, name="example.org", status="verified")
    for slug in ("helper", "other"):
        Agent.objects.create(slug=slug, name=slug, workspace=ws, owner=people["owner"])

    def arrive(n, *, cites=None):
        reply = f"In-Reply-To: <m{cites}@x.org>\r\nReferences: <m{cites}@x.org>\r\n" if cites else ""
        box["raw"] = (f"From: A <a@x.org>\r\nTo: {ADDRESS}\r\nSubject: Hello\r\nMessage-ID: <m{n}@x.org>\r\n"
                      f"{reply}\r\nwords {n}\r\n").encode()
        out = inbound.handle({"receipt": {
            "recipients": [ADDRESS], "spamVerdict": {"status": "PASS"}, "virusVerdict": {"status": "PASS"},
            "action": {"objectKey": f"incoming/m{n}"}}, "mail": {"messageId": f"ses-{n}"}})
        return out[0]["outcome"]

    def to(kind, target=None, local="help"):
        kw = {"agent_slug": target} if kind == "agent" else {}
        if kind == "forward":
            kw = {"forward_to_user_id": people[target].pk}
        return domains.save_route(d, local_part=local, kind=kind, **kw)

    return type("W", (), dict(people, d=d, arrive=staticmethod(arrive), to=staticmethod(to), woken=woken,
                              forwarded=forwarded))


def _thread_of(n):
    return MailMessage.objects.get(message_id=f"<m{n}@x.org>").thread


def _reads(user, thread) -> bool:
    c = _c(user)
    one = c.get(f"/api/mail/threads/acme/{thread.uuid}").status_code == 200
    listed = any(i["thread_id"] == str(thread.uuid) for flag in (True, False)
                 for i in c.get("/api/mail/threads/acme", {"forwarded": flag}).json()["items"])
    assert one == listed
    return one


def _only_the_persons(w, n, person):
    t = _thread_of(n)
    assert t.owner_id == person.pk and t.agent_slug == ""
    readers = [name for name in ("owner", "person", "second", "member") if _reads(getattr(w, name), t)]
    assert readers == [person.username]


def test_a_reply_after_the_address_turns_to_a_person_is_that_persons_alone(w):
    w.to("agent", "helper")
    assert w.arrive(1) == "agent"
    old = _thread_of(1)
    w.to("forward", "person")

    assert w.arrive(2, cites=1) == "forwarded"
    assert w.forwarded == [["person@mail.test"]]
    _only_the_persons(w, 2, w.person)
    # The conversation goes on in the person's own thread.
    w.arrive(3, cites=2)
    assert _thread_of(3) == _thread_of(2)
    # What came before the change is as it was, for the same people.
    old.refresh_from_db()
    assert (old.message_count, old.agent_slug, old.owner_id) == (1, "helper", None)
    assert [m.message_id for m in old.messages.all()] == ["<m1@x.org>"]
    assert _reads(w.member, old) and _reads(w.person, old)
    assert len(w.woken) == 1


def test_a_reply_to_a_thread_that_already_took_a_persons_mail_is_theirs_too(w):
    """Mail put in the agent's thread before this rule stays there, and draws no more after it."""
    route = w.to("agent", "helper")
    w.arrive(1)
    w.to("forward", "person")
    MailMessage.objects.create(thread=_thread_of(1), direction="in", mailbox=route.address, message_id="<m2@x.org>")
    w.arrive(3, cites=2)
    _only_the_persons(w, 3, w.person)
    assert _thread_of(2) == _thread_of(1)


def test_a_reply_after_the_address_turns_to_drop_is_kept_nowhere(w):
    w.to("agent", "helper")
    w.arrive(1)
    w.to("drop")
    assert w.arrive(2, cites=1) == "dropped:drop-route"
    assert MailMessage.objects.count() == 1


@pytest.mark.parametrize("through_drop", [False, True])
def test_a_reply_after_the_address_goes_to_another_agent_starts_that_agents_thread(w, through_drop):
    w.to("agent", "helper")
    w.arrive(1)
    if through_drop:
        w.to("drop")
    w.to("agent", "other")
    assert w.arrive(2, cites=1) == "agent"
    new = _thread_of(2)
    assert new != _thread_of(1) and new.agent_slug == "other" and _thread_of(1).agent_slug == "helper"
    assert w.woken[-1] == ("other", new.pk)


@pytest.mark.parametrize("gone", ["removed", "disabled"])
def test_a_reply_the_catch_all_takes_is_its_persons_alone(w, gone):
    w.to("forward", "person", local="*")
    route = w.to("agent", "helper")
    w.arrive(1)
    if gone == "removed":
        route.delete()
    else:
        MailRoute.objects.filter(pk=route.pk).update(enabled=False)
    assert w.arrive(2, cites=1) == "forwarded"
    _only_the_persons(w, 2, w.person)


@pytest.mark.parametrize("local", ["help", "*"])
def test_a_reply_after_the_address_turns_to_a_second_person_is_not_the_firsts(w, local):
    w.to("forward", "person", local=local)
    w.arrive(1)
    w.to("forward", "second", local=local)
    w.arrive(2, cites=1)
    _only_the_persons(w, 1, w.person)
    _only_the_persons(w, 2, w.second)


def test_a_reply_after_a_persons_address_turns_to_an_agent_is_the_agents(w):
    w.to("forward", "person")
    w.arrive(1)
    w.to("agent", "helper")
    assert w.arrive(2, cites=1) == "agent"
    new = _thread_of(2)
    assert new.owner_id is None and new.agent_slug == "helper" and w.woken == [("helper", new.pk)]
    _only_the_persons(w, 1, w.person)


def test_the_agent_that_gets_its_address_back_goes_on_in_its_own_thread(w):
    w.to("agent", "helper")
    w.arrive(1)
    w.to("forward", "person")
    w.arrive(2, cites=1)
    w.to("agent", "helper")
    w.arrive(3, cites=1)
    assert _thread_of(3) == _thread_of(1)
    _only_the_persons(w, 2, w.person)


@pytest.mark.parametrize("before", [("agent", "helper"), ("forward", "person")])
def test_a_redelivery_wakes_no_agent_on_an_earlier_holders_thread(w, before):
    w.to(*before)
    w.arrive(1)
    woken = list(w.woken)
    w.to("agent", "other")
    assert w.arrive(1) == "duplicate"
    assert w.woken == woken and MailThread.objects.count() == 1
