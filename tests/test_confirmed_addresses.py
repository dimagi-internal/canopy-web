"""A second email address its owner CONFIRMED counts as them on inbound mail, by the same rule as
the address they sign in with; one they only typed counts for nothing (`apps/contacts/address_proof.py`)."""
from __future__ import annotations

import re
from datetime import timedelta
from unittest import mock

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.contacts import address_proof, people
from apps.contacts import services as contacts
from apps.contacts.models import Contact, PersonAddress
from apps.harness import caller_context, services
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as _client
from tests.fixtures.built_once import built_once
from tests.fixtures.people_brain import _agent, _member

pytestmark = pytest.mark.django_db
SECOND = "gina@employer.org"
URL = "/api/people/me/addresses/"


@built_once
def home():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="family", display_name="Family", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    gina, kid = _member(ws, "gina"), _member(ws, "kid")
    for u in (owner, gina, kid):
        EmailAddress.objects.create(user=u, email=u.email, verified=True, primary=True)
    return {"owner": owner, "gina": gina, "kid": kid, "agent": _agent(ws, "bailey", owner)}


def _post(user, path="", **body):
    return _client(user).post(URL + path, body, content_type="application/json")


def _add(user, value=SECOND):
    return _post(user, kind="email", label="work", value=value)


def _token(n=-1) -> str:
    return re.search(r"confirm_address=([^#\s]+)", mail.outbox[n].body).group(1)


def _confirm(user, token=None):
    return _post(user, "confirm/", token=token or _token())


def _hdr(result="pass", domain="employer.org"):
    return [{"name": "Authentication-Results",
             "value": f"mx.google.com; dkim=pass; spf=pass; dmarc={result} header.from={domain}"}]


def _turn(home, key, headers=None, frm=SECOND):
    t, _ = services.enqueue_turn(agent=home["agent"], origin=Turn.ORIGIN_EMAIL, idempotency_key=key,
                                 origin_ref={"from": frm, "headers": headers or _hdr()})
    return t


def test_adding_an_email_mails_that_address_a_link_and_gives_nothing_yet(home):
    r = _add(home["gina"])
    assert (r.status_code, r.json()["link"], r.json()["confirmed"]) == (201, "sent", False)
    assert [m.to for m in mail.outbox] == [[SECOND]]
    assert contacts.user_for_verified_email(SECOND) is None
    assert _turn(home, "before").initiator_kind == who.CONTACT


def test_confirmed_it_triggers_exactly_as_the_sign_in_address_does(home):
    _turn(home, "before")  # a contact, and a correspondent of its own, already exist for it
    _add(home["gina"])
    r = _confirm(home["gina"])
    assert r.status_code == 200 and r.json()["confirmed"] is True, r.content
    second = _turn(home, "second")
    first = _turn(home, "first", _hdr(domain="dimagi.com"), "gina@dimagi.com")
    assert (second.initiator_kind, second.initiator_user_id) == (who.USER, home["gina"].pk)
    assert second.capability == first.capability
    a, b = caller_context.build(second), caller_context.build(first)
    assert (a["relationship"], a["verified"]) == (b["relationship"], b["verified"]) == ("member", True)
    assert people.by_email(SECOND) == contacts.person_for(user=home["gina"])


@pytest.mark.parametrize("headers", [_hdr("fail"), _hdr(domain="evil.example"), [{"name": "X", "value": "y"}]])
def test_a_forged_message_from_a_confirmed_address_is_still_a_contact(home, headers):
    _add(home["gina"])
    _confirm(home["gina"])
    assert _turn(home, "real").initiator_kind == who.USER
    assert _turn(home, "forged", headers).initiator_kind == who.CONTACT


def test_the_link_works_only_signed_in_as_the_account_that_added_it(home):
    _add(home["gina"])
    assert _confirm(home["kid"]).status_code == 403
    assert Client().post(URL + "confirm/", {"token": _token()},
                         content_type="application/json").status_code == 401
    assert contacts.user_for_verified_email(SECOND) is None


def test_a_token_can_neither_confirm_nor_send_a_link(home):
    raw, _ = PersonalToken.create_for_user(user=home["gina"], label="t")
    api = Client(headers={"authorization": f"Bearer {raw}"})
    r = api.post(URL, {"kind": "email", "label": "work", "value": SECOND}, content_type="application/json")
    assert r.status_code == 201 and r.json()["link"] == "" and mail.outbox == []
    assert api.post(f"{URL}{r.json()['id']}/send-link/").status_code == 403
    _post(home["gina"], f"{r.json()['id']}/send-link/")
    assert api.post(URL + "confirm/", {"token": _token()}, content_type="application/json").status_code == 403


def test_an_expired_altered_or_orphaned_link_is_refused(home):
    row_id = _add(home["gina"]).json()["id"]
    assert _confirm(home["gina"], _token() + "x").status_code == 400
    with mock.patch.object(address_proof, "LINK_LIFETIME", timedelta(seconds=-1)):
        assert _confirm(home["gina"]).status_code == 400
    _client(home["gina"]).delete(f"{URL}{row_id}/")
    assert _confirm(home["gina"]).status_code == 404
    assert contacts.user_for_verified_email(SECOND) is None


def test_the_first_account_to_confirm_an_address_keeps_it(home):
    _add(home["gina"])
    hers = _token()
    _add(home["kid"])
    assert _confirm(home["gina"], hers).status_code == 200
    mail.outbox = [m for m in mail.outbox if m.to == [SECOND]]
    assert _confirm(home["kid"]).status_code == 409
    assert contacts.user_for_verified_email(SECOND) == home["gina"]


def test_another_accounts_sign_in_address_cannot_be_confirmed(home):
    User.objects.create_user("x", "x@dimagi.com", "pw")  # never signed in: no verified row
    _add(home["gina"], "x@dimagi.com")
    assert _confirm(home["gina"]).status_code == 409


def test_an_agents_address_is_never_a_persons(home):
    address = home["agent"].email or "bailey@dimagi-ai.com"
    assert _add(home["gina"], address).status_code == 400
    row = PersonAddress.objects.create(person=contacts.person_for(user=home["gina"]), kind="email",
                                       label="old", value="echo@dimagi-ai.com")
    address_proof.send_link(row)
    assert _confirm(home["gina"]).status_code == 409


def test_the_sign_in_address_stays_the_sign_in_address(home):
    _add(home["gina"])
    _confirm(home["gina"])
    home["gina"].refresh_from_db()
    assert home["gina"].email == "gina@dimagi.com"
    assert list(EmailAddress.objects.filter(user=home["gina"], primary=True)
                .values_list("email", flat=True)) == ["gina@dimagi.com"]
    assert contacts.verified_address_of(home["gina"]) == "gina@dimagi.com"
    assert mail.outbox[-1].to == ["gina@dimagi.com"]  # told an address was added
    assert _add(home["gina"], "gina@dimagi.com").status_code == 400
    r = _client(home["gina"]).get("/accounts/email/")  # allauth's own page could change the primary
    assert r.status_code == 302 and r["Location"].startswith("/settings/account")


def test_removing_it_ends_it(home):
    row_id = _add(home["gina"]).json()["id"]
    _confirm(home["gina"])
    assert _turn(home, "in").initiator_kind == who.USER
    assert Contact.objects.get(email=SECOND).user_id == home["gina"].pk
    assert _client(home["gina"]).delete(f"{URL}{row_id}/").status_code == 204
    assert Contact.objects.get(email=SECOND).user_id is None
    assert _turn(home, "out").initiator_kind == who.CONTACT
    # Its next owner is not blocked by the last one.
    cache.clear()
    _add(home["kid"])
    assert _confirm(home["kid"]).status_code == 200
    assert _turn(home, "kid").initiator_user_id == home["kid"].pk


def test_an_address_added_before_links_existed_can_be_sent_one(home):
    row = PersonAddress.objects.create(person=contacts.person_for(user=home["gina"]), kind="email",
                                       label="work", value=SECOND)
    assert _post(home["kid"], f"{row.pk}/send-link/").status_code == 404
    assert _post(home["gina"], f"{row.pk}/send-link/").json()["link"] == "sent"
    assert _post(home["gina"], f"{row.pk}/send-link/").json()["link"] == "throttled"
    assert len(mail.outbox) == 1
    PersonAddress.objects.filter(pk=row.pk).update(link_sent_at=timezone.now() - timedelta(minutes=2))
    assert _post(home["gina"], f"{row.pk}/send-link/").json()["link"] == "sent"
    assert _confirm(home["gina"]).status_code == 200
    assert _post(home["gina"], f"{row.pk}/send-link/").status_code == 409


def test_one_person_cannot_make_canopy_mail_many_strangers(home):
    with mock.patch.object(address_proof, "LINKS_PER_DAY", 2):
        links = [_add(home["gina"], f"s{i}@else.org").json()["link"] for i in range(3)]
    assert links == ["sent", "sent", "throttled"]
