"""Mail outlives the address it came to, and whoever managed it then can still clear it.

An address's route goes when it is removed; its threads stay in the agent's inbox. Marking, archiving,
trashing and deleting them asked the ROUTE which agent the mail was for, so each was refused (409, "this
address no longer exists") and nobody could clear them. The thread names its agent itself. Sending still
needs the address, and nobody gains a thread they could not change while the address existed.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.mail import domains, ses
from apps.mail.models import MailDomain, MailMessage, MailRoute, MailThread
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import editors_run
from tests.fixtures.accounts import logged_in as _c
from tests.token_helpers import pat_headers

pytestmark = pytest.mark.django_db


def _agent(ws, owner, slug):
    a = Agent.objects.create(slug=slug, name=slug, workspace=ws, owner=owner)
    a.user = User.objects.create_user(f"{slug}-login", f"{slug}@example.org", "pw")
    a.save(update_fields=["user"])
    WorkspaceMembership.objects.create(workspace=ws, user=a.user, role="viewer")
    return a


def _thread(ws, route):
    t = MailThread.objects.create(workspace=ws, route=route, subject="Invite", message_count=1)
    MailMessage.objects.create(thread=t, direction="in", message_id=f"<{t.uuid}@x.org>", from_addr="x@x.org",
                               subject="Invite", text="hi")
    return t


@pytest.fixture()
def w(settings, monkeypatch):
    settings.MAIL_ENABLED = True
    sent = []
    monkeypatch.setattr(ses, "send_raw", lambda **kw: sent.append(kw) or "ses-1")
    monkeypatch.setattr(ses, "delete_objects", lambda keys: None)
    people = {n: User.objects.create_user(n, f"{n}@x.com", "pw") for n in ("owner", "editor", "viewer", "stranger")}
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=people["owner"])
    for role in ("owner", "editor", "viewer"):
        WorkspaceMembership.objects.create(workspace=ws, user=people[role], role=role)
    d = MailDomain.objects.create(workspace=ws, name="example.org", status="verified", daily_send_cap=5)
    helper, other = _agent(ws, people["owner"], "helper"), _agent(ws, people["owner"], "other")
    route = MailRoute.objects.create(domain=d, local_part="signup", kind="agent", agent=helper)
    t = _thread(ws, route)
    route.delete()
    t.refresh_from_db()
    assert t.route_id is None and t.agent_slug == "helper"
    return type("W", (), dict(people, ws=ws, d=d, helper=helper, other=other, t=t, sent=sent))


def _url(t):
    return f"/api/mail/threads/acme/{t.uuid}"


def _state(client, t, **body):
    return client.post(f"{_url(t)}/state", body, content_type="application/json")


def _empty(client, agent="helper"):
    return client.post(f"/api/mail/empty-folder/acme?folder=trash&agent={agent}")


def _agent_client(client, agent):
    client.defaults.update(pat_headers(agent.user))
    return client


@pytest.mark.parametrize("who", ["owner", "agent"])
def test_it_is_marked_read_archived_trashed_and_deleted(w, client, who):
    c = _c(w.owner) if who == "owner" else _agent_client(client, w.helper)
    assert _state(c, w.t, unread=False).json()["unread"] is False
    assert _state(c, w.t, archived=True).json()["archived"] is True
    assert c.delete(_url(w.t)).status_code == 409  # still only from Trash or Spam
    assert _state(c, w.t, trashed=True).json()["trashed"] is True
    assert c.delete(_url(w.t)).status_code == 204
    assert not MailThread.objects.filter(pk=w.t.pk).exists()


def test_it_still_cannot_be_replied_to(w):
    r = _c(w.owner).post(f"{_url(w.t)}/reply", {"text": "x"}, content_type="application/json")
    assert r.status_code == 409 and r.json()["detail"] == "this address no longer exists"
    assert w.sent == []


def test_nobody_else_may_change_it(w, client):
    MailThread.objects.filter(pk=w.t.pk).update(trashed_at=timezone.now())
    for c, status in ((_c(w.stranger), 404), (_c(w.viewer), 403), (_agent_client(client, w.other), 403)):
        assert _state(c, w.t, unread=False).status_code == status
        assert c.delete(_url(w.t)).status_code == status
        assert _empty(c).status_code == status
    assert MailThread.objects.filter(pk=w.t.pk).exists()


def test_an_editor_needs_the_agent_itself_as_before(w):
    assert _state(_c(w.editor), w.t, unread=False).status_code == 403
    editors_run(w.helper)
    assert _state(_c(w.editor), w.t, unread=False).status_code == 200


def test_an_agent_that_reuses_the_name_does_not_get_the_old_mail(w):
    MailMessage.objects.filter(thread=w.t).update(created_at=w.helper.created_at - timedelta(days=1))
    MailThread.objects.filter(pk=w.t.pk).update(trashed_at=timezone.now())
    c = _c(w.owner)
    assert _state(c, w.t, unread=False).status_code == 409
    assert c.delete(_url(w.t)).status_code == 409
    assert _empty(c).json() == {"deleted": 0}


def test_mail_whose_agent_is_gone_stays_refused(w):
    w.helper.delete()
    assert _state(_c(w.owner), w.t, unread=False).status_code == 409


def test_trash_empties_for_an_agent_with_no_address_left(w):
    MailThread.objects.filter(pk=w.t.pk).update(trashed_at=timezone.now())
    assert not MailRoute.objects.exists()
    assert _empty(_c(w.owner)).json() == {"deleted": 1}
    assert _empty(_c(w.owner), agent="nobody").status_code == 404


def _moved_to_other(w):
    """A thread that began at Helper's address, which is Other's now. The editor runs Helper only."""
    editors_run(w.helper)
    route = MailRoute.objects.create(domain=w.d, local_part="help", kind="agent", agent=w.helper)
    t = _thread(w.ws, route)
    MailThread.objects.filter(pk=t.pk).update(trashed_at=timezone.now())
    route.agent = w.other
    route.save()
    return route, t


def test_emptying_leaves_mail_at_an_address_that_is_now_another_agents(w):
    _, t = _moved_to_other(w)
    assert _state(_c(w.editor), t, unread=False).status_code == 403
    assert _empty(_c(w.editor)).json() == {"deleted": 0}
    assert MailThread.objects.filter(pk=t.pk).exists()


@pytest.mark.parametrize("removed", ["route", "domain"])
def test_removing_an_address_leaves_its_mail_with_the_agent_that_had_it_last(w, removed):
    route, t = _moved_to_other(w)
    (route if removed == "route" else w.d).delete()
    assert _state(_c(w.editor), t, unread=False).status_code == 403
    assert _empty(_c(w.editor)).json() == {"deleted": 0}
    assert _empty(_c(w.owner), agent="other").json() == {"deleted": 1}


def test_a_thread_with_no_messages_is_nobodys_once_its_address_is_gone(w):
    MailMessage.objects.filter(thread=w.t).delete()
    MailThread.objects.filter(pk=w.t.pk).update(trashed_at=timezone.now())
    assert _state(_c(w.owner), w.t, unread=False).status_code == 409
    assert _empty(_c(w.owner)).json() == {"deleted": 0}


@pytest.mark.parametrize("then_removed", [False, True])
def test_an_address_turned_to_drop_leaves_its_mail_with_the_agent_that_had_it_last(w, then_removed):
    route, t = _moved_to_other(w)
    domains.save_route(w.d, local_part="help", kind="drop")
    if then_removed:
        route.delete()
    assert _state(_c(w.editor), t, unread=False).status_code == (403 if then_removed else 409)
    assert _empty(_c(w.editor)).json() == {"deleted": 0}
    assert _empty(_c(w.owner), agent="other").json() == {"deleted": 1}


def test_a_persons_own_thread_never_becomes_an_agents(w):
    route = MailRoute.objects.create(domain=w.d, local_part="me", kind="forward", forward_to=w.editor)
    t = _thread(w.ws, route)
    MailThread.objects.filter(pk=t.pk).update(owner=w.editor)
    domains.save_route(w.d, local_part="me", kind="agent", agent_slug="helper")
    MailRoute.objects.get(local_part="me").delete()
    t.refresh_from_db()
    assert t.agent_slug == "" and t.owner_id == w.editor.pk
