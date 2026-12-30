"""An email from someone with a canopy account is that person's, not an outsider's.

canopy keeps the address-book entry for the sender's address on the turn beside the person
(`channels.email.member_behind_email`). Learning asks the person, and nobody else, as long as they provably sent it and
every message on the thread went only to people in the session and agents of the same organisation
(`participants.own_mail_only`). Anyone else on it, or anything unclear, keeps the session shut: to the question about one
session and to the listing alike, with or without a refresh."""
from __future__ import annotations

import importlib
import uuid

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps as django_apps
from django.db.models import F
from django.utils import timezone

from apps.agents.models import Agent
from apps.brain import associate, sources
from apps.brain.eligibility import eligible, eligible_sources
from apps.brain.models import BrainSource, SourceParticipant
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.contacts.models import Contact
from apps.harness import initiator as who
from apps.harness import mail_coalesce, session_sync
from apps.harness.models import PendingMail, Turn
from apps.workspaces.models import Workspace
from tests.fixtures.brain_world import agree, brain_world
from tests.fixtures.built_once import built_once

pytestmark = [pytest.mark.django_db, pytest.mark.guard]
AGENT = "helper@example.org"


@built_once
def w():
    out = brain_world()
    for name in ("alice", "bob"):
        agree(out[name], "project")
        EmailAddress.objects.create(user=out[name], email=f"{name}@example.com", verified=True, primary=True)
    out["agent"] = Agent.objects.create(slug="helper", name="Helper", workspace=out["ws"], owner=out["owner"], email=AGENT)
    out["session"].agent = out["agent"]
    out["session"].save(update_fields=["agent"])
    out["entry"] = Contact.objects.create(workspace=out["ws"], email="alice@example.com", user=out["alice"])
    return out


def emailed(w, *, to=f"Helper <{AGENT}>", cc=None, quiet=False, **over):
    """The next message on the thread, from Alice to the agent. `quiet`: written with no signal, as `link_turn_session` is."""
    over.setdefault("chat_session", w["session"])
    before = [t.origin_ref.get("message_count", 0) for t in Turn.objects.filter(chat_session=over["chat_session"])
              if over["chat_session"] and isinstance(t.origin_ref, dict)]
    ref = {k: v for k, v in {"from": "alice@example.com", "to": to, "cc": cc, "thread_id": "t1",
                             "message_count": max(before, default=0) + 1}.items() if v is not None}
    ref |= over.pop("ref", {})
    turn = Turn(**{"origin": Turn.ORIGIN_EMAIL, "prompt": "x", "idempotency_key": uuid.uuid4().hex,
                   "initiator_kind": who.USER, "initiator_user": w["alice"], "initiator_assurance": Contact.AUTH_DMARC,
                   "initiator_contact": w["entry"], "origin_ref": ref, **over})
    Turn.objects.bulk_create([turn]) if quiet else turn.save()
    return turn


def live(w, source=None) -> tuple[bool, bool]:
    """(one session asked about, the listing), from the rows as they are."""
    source = source or w["source"]
    return (bool(eligible(source, w["proj"], "learn")),
            eligible_sources(w["proj"], "learn").filter(pk=source.pk).exists())


def answers(w) -> tuple[bool, bool]:
    """`live`, which must say the same before and after a refresh when it says no."""
    before = live(w)
    sources.refresh(w["source"])
    after = live(w)
    assert after == before or after == (True, True), (before, after)
    return after


def test_their_own_email_to_an_agent_is_read(w):
    emailed(w)
    assert answers(w) == (True, True)
    assert not SourceParticipant.objects.filter(source=w["source"], contact__isnull=False).exists()


def test_mail_on_no_threads_conversation_shuts_it(w):
    emailed(w, chat_session=None, canopy_session=w["session"], agent=w["agent"])
    assert answers(w) == SHUT


def test_a_colleague_in_the_session_copied_in_is_asked_like_anyone(w):
    emailed(w, cc="Bob <BOB@example.com>")
    assert answers(w) == (True, True)
    SessionParticipant.objects.create(session=w["session"], user=w["carol"])
    EmailAddress.objects.create(user=w["carol"], email="carol@example.com", verified=True, primary=True)
    emailed(w, cc="carol@example.com")
    assert answers(w) == (False, False)
    agree(w["carol"], "project")
    assert answers(w) == (True, True)


@pytest.mark.parametrize("over", [
    {"cc": "partner@elsewhere.example"},                            # an outsider copied in
    {"to": f"{AGENT}, partner@elsewhere.example"},                  # or written to
    {"cc": ["bob@example.com", "team-list@example.com"]},           # a list: nobody knows who is on it
    {"cc": "carol@example.com"},                                    # a colleague who is not in the session
    {"to": None}, {"to": ""}, {"to": "no address here"},            # it does not say who it went to
    {"origin_ref": []}, {"origin_ref": {}},
])
def test_anyone_else_on_the_message_keeps_it_shut(w, over):
    emailed(w, **over)
    assert answers(w) == (False, False)
    assert eligible(w["source"], w["proj"], "learn").reason == "contact_in_source"


def test_one_message_to_an_outsider_shuts_the_whole_conversation(w):
    emailed(w)
    emailed(w, cc="partner@elsewhere.example")
    assert answers(w) == (False, False)


def test_an_unverified_address_does_not_vouch(w):
    EmailAddress.objects.filter(user=w["bob"]).update(verified=False)
    emailed(w, cc="bob@example.com")
    assert answers(w) == (False, False)


def test_another_organisations_agent_is_not_one_of_us(w):
    other = Workspace.objects.create(slug="other", display_name="Other", created_by=w["owner"])
    Agent.objects.create(slug="theirs", name="Theirs", workspace=other, owner=w["owner"], email="theirs@example.net")
    emailed(w, cc="theirs@example.net")
    assert answers(w) == (False, False)


@pytest.mark.parametrize("change", [
    {"initiator_kind": who.CONTACT}, {"initiator_kind": who.CONTACT, "initiator_user": None},
    {"initiator_kind": who.SYSTEM}, {"initiator_kind": ""}, {"initiator_user": None},
])
def test_only_a_turn_that_runs_for_the_person_themselves_counts(w, change):
    """A trigger fired by mail carries its accountable person and the sender: the sender is still a contact."""
    emailed(w, quiet=True, **change)
    assert not eligible(w["source"], w["proj"], "learn")
    assert not eligible_sources(w["proj"], "learn").filter(pk=w["source"].pk).exists()
    assert answers(w) == (False, False)


@pytest.mark.parametrize("linked", [None, "bob"])
def test_an_entry_that_is_not_linked_to_that_person_is_a_contact(w, linked):
    Contact.objects.filter(pk=w["entry"].pk).update(user=w[linked] if linked else None)
    emailed(w, quiet=True)
    assert not eligible(w["source"], w["proj"], "learn")
    assert not eligible_sources(w["proj"], "learn").filter(pk=w["source"].pk).exists()
    assert answers(w) == (False, False)


def test_a_real_contact_beside_it_still_shuts_it(w):
    emailed(w)
    c = Contact.objects.create(workspace=w["ws"], email="partner@elsewhere.example")
    emailed(w, initiator_kind=who.CONTACT, initiator_user=None, initiator_contact=c)
    assert answers(w) == (False, False)


def test_the_sender_must_still_have_agreed(w):
    emailed(w, initiator_user=w["carol"],
            initiator_contact=Contact.objects.create(workspace=w["ws"], email="c@example.com", user=w["carol"]))
    assert answers(w) == (False, False)


def test_a_later_email_that_adds_an_outsider_is_seen_at_once(w, django_capture_on_commit_callbacks):
    emailed(w)
    assert answers(w) == (True, True)
    with django_capture_on_commit_callbacks(execute=True):
        emailed(w, cc="partner@elsewhere.example")
    assert not eligible_sources(w["proj"], "learn").filter(pk=w["source"].pk).exists()


def test_the_migration_looks_again_and_opens_only_what_the_rule_opens(w):
    emailed(w, quiet=True)
    SourceParticipant.objects.create(source=w["source"], contact=w["entry"])         # as it was stored
    BrainSource.objects.filter(pk=w["source"].pk).update(associate_due_at=None, associated_at=timezone.now())
    assert not eligible(w["source"], w["proj"], "learn")
    again = importlib.import_module("apps.brain.migrations.0056_own_email_sources_due_after_the_rollout")
    again.look_again(django_apps, None)
    associate.run_due()                                            # a tick of the version still serving
    assert not eligible(w["source"], w["proj"], "learn")
    BrainSource.objects.filter(associate_due_at__isnull=False).update(associate_due_at=F("associate_due_at") - again.AFTER)
    associate.run_due()
    w["source"].refresh_from_db()
    assert eligible(w["source"], w["proj"], "learn")


OUT = "partner@elsewhere.example"
SHUT = (False, False)


@pytest.mark.parametrize("cc", [
    f"{OUT} <{OUT}>", f"bob@example.com; {OUT}", f"Partner, Jane <{OUT}>", f"Team: {OUT};",
    f"Bob <bob@example.com>, x@y <{OUT}>", ["bob@example.com", f"x@y <{OUT}>"], {"a": OUT}, "undisclosed-recipients:;",
    "team-list", 7, [["n", OUT]], [{"email": OUT}], ["bob@example.com", ""], "bob+x@example.com", "b\u043eb@example.com",
    f'"{OUT}" <bob@example.com>', ["bob@example.com"] * 50 + [OUT], ", ".join(["bob@example.com"] * 50 + [OUT]),
    "helper+x@example.org",
], ids=lambda v: str(v)[:50])
def test_a_cc_that_is_not_read_in_full_shuts_it(w, cc):
    emailed(w, cc=cc)
    assert answers(w) == SHUT


@pytest.mark.parametrize("cc", ["BOB@EXAMPLE.COM", '"bob@example.com" <bob@example.com>', ["Bob B <bob@example.com>"], "", []])
def test_an_ordinary_cc_is_read(w, cc):
    emailed(w, cc=cc)
    assert answers(w) == (True, True)


@pytest.mark.parametrize("counts", [[2], [1, 4], [1, 1], [None], ["one"], [True]])
def test_a_message_on_the_thread_nobody_accounts_for_shuts_it(w, counts):
    for n in counts:
        emailed(w, ref={"message_count": n})
    assert answers(w) == SHUT


def test_a_conversation_by_email_with_the_agents_replies_between_is_read(w):
    for n in (1, 3, 5):
        emailed(w, ref={"message_count": n})
    assert answers(w) == (True, True)


@pytest.mark.parametrize("over", [
    {"initiator_assurance": ""}, {"initiator_assurance": Contact.TIER_SIGNED}, {"origin": "slack"}, {"origin": "api"},
    {"ref": {"coalesced_messages": 1}}, {"ref": {"coalesced_keys": ["k"]}},
    {"ref": {"thread_id": None}}, {"ref": {"thread_id": ""}}, {"ref": {"thread_id": 7}}, {"ref": {"backend": "ses"}}, {"ref": {"backend": "ses", "recipients_read": False}},
])
def test_an_email_not_provably_theirs_and_whole_shuts_it(w, over):
    emailed(w, **over)
    assert answers(w) == SHUT


def test_a_canopy_mailbox_says_when_it_read_every_address(w):
    from apps.mail import agent_mail
    from apps.mail.parse import parse

    def read(cc):
        return agent_mail._recipients_read(parse(f"From: a@example.com\r\nTo: {AGENT}\r\n{cc}Subject: x\r\n\r\nhi".encode()))

    assert read("") and read("Cc: Bob <bob@example.com>\r\n")
    assert not read(f"Cc: {OUT} <{OUT}>\r\n")
    assert not read(f"Cc: bob@example.com\r\nCc: {OUT} <{OUT}>\r\n")
    assert not read(f"Cc: bob@example.com\r\nCC : {OUT}\r\n")


def test_mail_on_a_canopy_mailboxs_thread_that_started_no_turn_shuts_it(w):
    from apps.mail.models import MailThread

    thread = MailThread.objects.create(workspace=w["ws"], address=AGENT, message_count=2)
    emailed(w, ref={"backend": "ses", "recipients_read": True, "thread_id": str(thread.uuid)})
    assert answers(w) == (True, True)                                        # the message, and the agent's reply
    MailThread.objects.filter(pk=thread.pk).update(message_count=3)
    assert live(w) == SHUT
    thread.delete()
    assert live(w) == SHUT


def test_a_blocked_senders_mail_on_the_thread_shuts_every_session_of_it(w):
    from apps.harness.channels import email as channel

    session, source = _work(w)
    assert session_sync.link_turn_session(emailed(w), session)
    assert live(w, source) == (True, True)
    channel.refused_email_turn(w["agent"], Contact.objects.create(workspace=w["ws"], email=OUT), origin="email",
                               idempotency_key="x", prompt="x", origin_ref={"thread_id": "t1"}, routing="prefer_local")
    assert live(w, source) == SHUT and live(w) == SHUT


def _work(w):
    session = Session.objects.create(workspace=w["ws"], created_by=w["alice"], agent=w["agent"], origin=Session.ORIGIN_WEB)
    SessionParticipant.objects.create(session=session, user=w["bob"])
    return session, sources.for_session(session)


def test_the_listing_asks_the_turns_as_they_are_when_mail_is_linked_to_a_work_session(w):
    session, source = _work(w)
    assert session_sync.link_turn_session(emailed(w), session)
    assert live(w, source) == (True, True)
    assert session_sync.link_turn_session(emailed(w, cc=OUT), session)
    assert live(w, source) == SHUT


def test_an_outsider_on_the_thread_shuts_the_work_session_too(w):
    session, source = _work(w)
    c = Contact.objects.create(workspace=w["ws"], email=OUT)
    emailed(w, initiator_kind=who.CONTACT, initiator_user=None, initiator_contact=c)
    assert session_sync.link_turn_session(emailed(w), session)
    assert live(w, source) == SHUT


def test_mail_folded_into_a_waiting_turn_does_not_hide_who_was_on_it(w):
    turn = emailed(w, cc=OUT)
    mail_coalesce._fold_into(turn, {"to": [AGENT], "cc": [], "message_id": "2"}, "k2")
    assert answers(w) == SHUT


@pytest.mark.parametrize("ours_last", [False, True])
def test_an_address_two_organisations_agents_claim_is_not_surely_ours(w, ours_last):
    other = Workspace.objects.create(slug="other", display_name="Other", created_by=w["owner"])
    for n, ws in enumerate([other, w["ws"]] if ours_last else [w["ws"], other]):
        Agent.objects.create(slug=f"twin{n}", name="T", workspace=ws, owner=w["owner"], email="dup@example.net")
    emailed(w, cc="dup@example.net")
    assert answers(w) == SHUT


def test_what_changes_later_is_seen_at_once(w):
    emailed(w, cc="bob@example.com")
    assert answers(w) == (True, True)
    EmailAddress.objects.filter(user=w["bob"]).delete()
    assert live(w) == SHUT
    EmailAddress.objects.create(user=w["bob"], email="bob@example.com", verified=True)
    assert live(w) == (True, True)
    Contact.objects.filter(pk=w["entry"].pk).update(user=None)
    assert live(w) == SHUT


def test_many_sessions_cost_the_listing_no_more_queries(w):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    cost = []
    for _ in range(2):
        for _ in range(4):
            session, _source = _work(w)
            emailed(w, chat_session=session)
        with CaptureQueriesContext(connection) as q:
            eligible_sources(w["proj"], "learn").count()
        cost.append(len(q))
    assert cost[0] == cost[1]


def test_mail_held_for_later_on_the_thread_shuts_it(w):
    emailed(w)
    assert answers(w) == (True, True)
    PendingMail.objects.create(session=w["session"], payload={}, keys=["k"], due_at=timezone.now())
    assert live(w) == SHUT


def test_a_real_email_and_the_chat_after_it_are_read(w):
    """Through the door the runner posts mail to: the turn, its thread's conversation and the work session it is linked to."""
    from apps.harness import services as harness

    turn, _ = harness.enqueue_turn(
        agent=w["agent"], origin=Turn.ORIGIN_EMAIL, idempotency_key="real", prompt="/helper:turn --thread t9", initiator=None,
        authserv_id="mx.example.net",
        origin_ref={"to": f"Helper AI <{AGENT}>", "from": "Alice <alice@example.com>", "backend": "gmail", "mailbox": AGENT,
                    "subject": "Hello", "inbox_row": "person", "thread_id": "t9", "message_id": "t9", "discovered_by": "push",
                    "message_count": 1, "headers": [{"name": "Authentication-Results", "value":
                                                     "mx.example.net; dmarc=pass (p=QUARANTINE) header.from=example.com"}]})
    turn.refresh_from_db()
    assert turn.initiator_user == w["alice"] and turn.initiator_contact_id
    session, source = _work(w)
    assert session_sync.link_turn_session(turn, session)
    session_sync._admit_mail_people(turn, session)
    Turn.objects.create(origin="canopy_web_chat", prompt="and?", idempotency_key="chat", chat_session=session,
                        initiator_kind=who.USER, initiator_user=w["alice"])
    Turn.objects.create(origin="canopy_web_chat", prompt="wait over", idempotency_key="watch", chat_session=session,
                        initiator_kind=who.SYSTEM, initiator_user=w["alice"])
    sources.refresh(source)
    assert live(w, source) == (True, True)
