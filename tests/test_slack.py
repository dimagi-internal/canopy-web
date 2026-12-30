"""Slack as a channel (apps/slack) — driven through the real signed webhooks.

Slack's Web API is faked at the ``requests`` boundary; nothing between the
signed request and the queued Turn is mocked. That is the lesson of ace-web's
``/ace run``, which never executed anything for two months while every test
passed — because every test mocked the function that was supposed to start it.
So these assert the damage end to end: a Turn exists, on the right session,
with the right origin and actor, or it does not exist at all.
"""
from __future__ import annotations

import json
import time
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest
from django.test import Client

from apps.agents import roles
from apps.agents.models import Agent
from apps.canopy_sessions.access import visible_session_q
from apps.canopy_sessions.models import Session
from apps.contacts import services as contacts_services
from apps.contacts.models import Contact
from apps.events.models import Event
from apps.harness.models import Turn
from apps.passkeys.testing import grant_step_up
from apps.slack import services
from apps.slack.models import SlackInstallation, SlackUserLink
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_user, a_workspace
from tests.access_helpers import allow, declare, editors_run
from tests.fixtures.slack import (
    ALICE,
    BOB,
    BOT,
    TEAM,
    _commands,
    _link_client,
    _owner,
    _post,
    click,
    command,
    event,
    mention,
    thread_reply,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("slack_configured")]


@pytest.fixture
def hal(hal):
    """Hal as these tests were written for him: workspace editors may drive him, manually.
    A new agent's access list is empty, which lets in only its owner and admins."""
    editors_run(hal)
    return hal


# ---- the channel --------------------------------------------------------------

def test_unconfigured_deployment_says_so(settings, slack):
    settings.SLACK_SIGNING_SECRET = "PLACEHOLDER"   # what the CFN container is born holding
    assert mention("hal hi").status_code == 503


def test_bad_signature_is_refused(slack, linked, hal):
    assert mention("hal hi", secret="wrong").status_code == 401
    assert not Turn.objects.exists()


def test_replayed_old_request_is_refused(slack, linked, hal):
    assert mention("hal hi", req_ts=str(int(time.time()) - 3600)).status_code == 401
    assert not Turn.objects.exists()


def test_url_verification_challenge(slack):
    body = json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    resp = _post("/api/slack/events", body, "application/json")
    assert resp.status_code == 200 and resp.json() == {"challenge": "abc"}


# ---- a message becomes a turn ------------------------------------------------

def test_mention_queues_a_slack_turn_on_a_private_session(slack, linked, hal, alice):
    resp = mention(f"<@{BOT}> hal summarise this thread")
    assert resp.status_code == 200

    turn = Turn.objects.get()
    assert turn.origin == Turn.ORIGIN_SLACK
    assert turn.enqueued_by == alice          # the actor half of the routing key
    assert turn.prompt == "summarise this thread"
    session = turn.chat_session
    assert session.agent == hal
    assert session.created_by == alice
    assert session.metadata[services.SLACK_THREAD_KEY] == f"slack:{TEAM}:C1:1700000000.000100"

    # Only Alice can see it — a colleague in the same workspace cannot.
    bob = a_user("bob@dimagi.com")
    wsvc.ensure_member(hal.workspace, bob, WorkspaceMembership.EDITOR)
    assert not Session.objects.filter(visible_session_q(bob), pk=session.pk).exists()
    assert Session.objects.filter(visible_session_q(alice), pk=session.pk).exists()

    # She is told at once, in the thread, where it stands — here, that nothing
    # can run it — with the canopy link. Public and threaded: a status line,
    # not a private note that reads as silence (the first live mention on labs).
    assert not slack.said("chat.postEphemeral")
    (line,) = slack.said("chat.postMessage")
    assert line["thread_ts"] == "1700000000.000100"
    assert "no runner is set up to run `hal`" in line["text"]
    assert f"/w/{hal.workspace_id}/sessions/{session.id}" in line["text"]


def test_a_routed_runner_without_sessions_is_named_not_reported_as_no_runner(slack, linked, hal, alice):
    """A freshly paired laptop that never declared `sessions` IS routed — it just
    can't take chat. "No runner is set up" sent the first person to hit it chasing
    identity and routes; the line must name the box and the cause."""
    from apps.harness.models import Runner, RunnerAssignment

    box = Runner.objects.create(name="new-laptop", kind=Runner.EMDASH, owner=alice,
                                workspace=hal.workspace, status=Runner.ONLINE,
                                capabilities={"agents": ["hal"]})
    RunnerAssignment.objects.create(agent=hal, runner=box, rank=0)
    mention(f"<@{BOT}> hal summarise this thread")
    (line,) = slack.said("chat.postMessage")
    assert "*new-laptop*" in line["text"] and "capabilities.sessions" in line["text"]
    assert "no runner is set up" not in line["text"]


def test_unrouted_line_names_a_sensitive_requirement(slack, linked, hal):
    from types import SimpleNamespace

    from apps.harness import claim
    from apps.slack import status as slack_status

    mention(f"<@{BOT}> hal summarise this thread")
    turn = Turn.objects.select_related("chat_session__agent").get()
    turn.chat_session.metadata = {**turn.chat_session.metadata, "runner_requirements": ["sensitive_data"]}
    turn.chat_session.save(update_fields=["metadata"])
    text, _ = slack_status.render(turn, reach=SimpleNamespace(
        kind=claim.UNROUTED, runners=[], blocked_by_requirements=True))
    assert "needs a sensitive-data runner" in text and "none of `hal`'s runners is declared one" in text
    # Not the blocker (the routing is): the ordinary unrouted line, no sensitive-data.
    text, _ = slack_status.render(turn, reach=SimpleNamespace(
        kind=claim.UNROUTED, runners=[], blocked_by_requirements=False))
    assert "sensitive-data" not in text and "no runner is set up" in text


def test_slack_redelivery_does_not_ask_the_agent_twice(slack, linked, hal):
    mention("hal do it")
    mention("hal do it")
    assert Turn.objects.count() == 1


def test_reply_in_the_thread_continues_the_same_session(slack, linked, hal):
    mention("hal first", ts="1700000000.000100")
    mention("and a follow-up", ts="1700000050.000100", thread_ts="1700000000.000100")
    sessions = {t.chat_session_id for t in Turn.objects.all()}
    assert Turn.objects.count() == 2 and len(sessions) == 1
    assert Turn.objects.order_by("created_at").last().prompt == "and a follow-up"


def test_someone_else_in_the_thread_joins_as_a_participant(slack, linked, hal, installation, ws):
    bob = a_user("bob@dimagi.com")
    wsvc.ensure_member(ws, bob, WorkspaceMembership.EDITOR)
    SlackUserLink.objects.create(installation=installation, slack_user_id=BOB, user=bob)
    mention("hal first")
    mention("hal me too", user=BOB, ts="1700000060.000100", thread_ts="1700000000.000100")
    session = Session.objects.get()
    assert Session.objects.filter(visible_session_q(bob), pk=session.pk).exists()


def test_dm_to_the_bot_is_one_ongoing_conversation(slack, linked, hal):
    for ts in ("1700000000.000100", "1700000100.000100"):
        event({"type": "message", "channel_type": "im", "user": ALICE, "text": "hal hello",
               "ts": ts, "channel": "D1"})
    assert Turn.objects.count() == 2
    session = Session.objects.get()
    assert session.metadata[services.SLACK_THREAD_KEY] == f"slack:{TEAM}:D1:dm"


def test_bots_and_edits_are_ignored(slack, linked, hal):
    event({"type": "message", "channel_type": "im", "bot_id": "B1", "user": ALICE,
           "text": "hal hi", "ts": "1", "channel": "D1"})
    event({"type": "message", "channel_type": "im", "subtype": "message_changed", "user": ALICE,
           "text": "hal hi", "ts": "2", "channel": "D1"})
    # A plain channel message is not something we subscribe to — never ingest it.
    event({"type": "message", "channel_type": "channel", "user": ALICE, "text": "hal hi",
           "ts": "3", "channel": "C1"})
    assert not Turn.objects.exists()
    assert not slack.calls


# ---- and when it must not ----------------------------------------------------

def test_reply_inside_a_thread_stays_in_that_thread(slack, linked, hal):
    mention("hal more", ts="1700000050.000100", thread_ts="1700000000.000100")
    assert slack.said("chat.postMessage")[0]["thread_ts"] == "1700000000.000100"


def test_member_matched_by_email_is_linked_without_a_click(slack, installation, hal, alice):
    mention("hal hello")
    assert SlackUserLink.objects.get(slack_user_id=ALICE).user == alice
    turn = Turn.objects.get()
    assert turn.enqueued_by == alice
    assert (turn.initiator_kind, turn.initiator_assurance) == ("user", "slack_email")
    assert turn.chat_session.created_by == alice and turn.chat_session.contact is None


def test_an_unverified_account_email_is_not_linked(slack, installation, hal, ws):
    """`User.email` is a free field: an account that merely says alice@ is not
    alice (contacts.services.user_for_verified_email, as on every channel)."""
    claimant = a_user("alice@dimagi.com")
    wsvc.ensure_member(ws, claimant, WorkspaceMembership.EDITOR)
    mention("hal hello")
    assert not SlackUserLink.objects.exists()
    _is_contact_turn(Turn.objects.get())


def _is_contact_turn(turn) -> Contact:
    session = turn.chat_session
    assert session.created_by is None and session.contact is not None
    assert turn.enqueued_by is None
    assert (turn.initiator_kind, turn.initiator_contact) == ("contact", session.contact)
    return session.contact


def test_someone_with_no_canopy_account_is_answered_as_a_contact(slack, installation, hal, ws):
    mention("hal who owns the budget?")
    contact = _is_contact_turn(Turn.objects.get())
    assert contact.workspace == ws and contact.source == Contact.SOURCE_SLACK
    assert contact.external_id == f"{TEAM}:{ALICE}"
    # A full member of our own Slack: the email was provisioned by Dimagi.
    assert contact.auth_result == Contact.AUTH_SLACK_MEMBER
    assert (contact.email, contact.display_name) == ("alice@dimagi.com", "Alice A")
    # Grants nothing: not a member. The agent's admins (here the workspace
    # owner) can read the conversation, and no one else.
    assert not WorkspaceMembership.objects.filter(workspace=ws, user__email="alice@dimagi.com").exists()
    owner = _owner(ws)
    assert list(Session.objects.filter(visible_session_q(owner))) == [Turn.objects.get().chat_session]
    # No canopy link in the status line — a contact could not open it.
    assert "/w/" not in slack.said("chat.postMessage")[0]["text"]


@pytest.mark.parametrize("stub", [True, False])
def test_a_contacts_thread_session_is_made_by_the_one_constructor(slack, installation, hal,
                                                                  settings, stub):
    # `create_session(contact=...)`, as a widget contact's session is: the
    # transcript stamp and the request's provenance come from there, not a copy.
    from apps.canopy_sessions import services as session_services

    settings.CHAT_STUB_EXECUTOR = stub
    with mock.patch.object(session_services, "create_session",
                           wraps=session_services.create_session) as made:
        mention("hal who owns the budget?")
    session = Session.objects.get()
    assert made.call_args.kwargs["contact"] == session.contact is not None
    assert session.created_by_id is None
    assert session.provenance, "provenance.session_fields was skipped"
    assert bool(session.metadata.get(session_services.TRANSCRIPT_SOURCED)) is (not stub)


def test_the_same_slack_user_is_one_contact(slack, installation, hal):
    mention("hal one", ts="1700000000.000100")
    mention("hal two", ts="1700000100.000100")
    assert Contact.objects.count() == 1
    assert Contact.objects.get().message_count == 2


def test_a_guest_is_a_contact_even_with_a_member_email(slack, installation, hal, alice):
    slack.users[ALICE]["is_restricted"] = True
    mention("hal hello")
    _is_contact_turn(Turn.objects.get())
    assert not SlackUserLink.objects.exists()


def test_a_colleague_on_our_slack_is_a_verified_caller(slack, installation, hal, ws):
    # A full member of Dimagi's Slack with no canopy account who drives an agent
    # from Slack is a verified caller (not `verified: false`).
    from apps.harness.caller_context import build

    mention("hal who owns the budget?")
    turn = Turn.objects.get()
    assert _is_contact_turn(turn).last_auth_result == Contact.AUTH_SLACK_MEMBER
    assert build(turn)["verified"] is True


@pytest.mark.parametrize("who_they_are", [
    {"is_restricted": True},                    # a guest
    {"is_ultra_restricted": True},              # a single-channel guest
    {"team_id": "T_PARTNER"},                   # Slack Connect: homed in someone else's org
    {"team_id": None},                          # nothing to show it is ours
])
def test_anyone_else_on_slack_stays_unverified(slack, installation, hal, ws, who_they_are):
    from apps.harness.caller_context import build

    slack.users[ALICE].update(who_they_are)
    mention("hal who owns the budget?")
    turn = Turn.objects.get()
    assert _is_contact_turn(turn).last_auth_result == Contact.AUTH_SLACK
    assert build(turn)["verified"] is False


def test_a_member_matched_by_email_is_verified(slack, installation, hal, alice):
    from apps.harness.caller_context import build

    mention("hal hello")
    assert build(Turn.objects.get())["verified"] is True


def test_a_slack_connect_visitor_is_never_linked_by_email(slack, installation, hal, alice):
    # Their org sets their profile email; ours matching it proves nothing.
    slack.users[ALICE]["team_id"] = "T_PARTNER"
    mention("hal hello")
    _is_contact_turn(Turn.objects.get())
    assert not SlackUserLink.objects.exists()


def test_an_ambiguous_email_is_not_linked(slack, installation, hal, alice):
    from allauth.account.models import EmailAddress

    other = a_user("ALICE@dimagi.com")  # a second account, same address, also verified
    EmailAddress.objects.create(user=other, email=other.email, verified=True, primary=True)
    mention("hal hello")
    _is_contact_turn(Turn.objects.get())
    assert not SlackUserLink.objects.exists()


def test_a_linked_user_outside_the_workspace_is_a_contact(slack, installation, hal):
    outsider = a_user("outsider@dimagi.com")
    wsvc.ensure_member(a_workspace("elsewhere"), outsider, WorkspaceMembership.OWNER)
    SlackUserLink.objects.create(installation=installation, slack_user_id=ALICE, user=outsider)
    mention("hal do it")
    _is_contact_turn(Turn.objects.get())
    assert not wsvc.is_member(outsider, hal.workspace_id)


def test_a_blocked_contact_is_refused_and_logged(slack, installation, hal, ws):
    mention("hal first", ts="1700000000.000100")
    contacts_services.block(Contact.objects.get(), reason="spam")
    mention("hal again", ts="1700000100.000100")
    assert Turn.objects.count() == 1
    assert Event.objects.filter(workspace=ws, source="slack", kind="slack.blocked").exists()


def test_a_member_joining_a_contacts_thread_can_then_see_it(slack, installation, hal, alice):
    slack.users[BOB] = {"profile": {"email": "stranger@partner.org"}}
    mention("hal hi", user=BOB)
    mention("hal me too", ts="1700000060.000100", thread_ts="1700000000.000100")
    session = Session.objects.get()
    assert session.contact is not None
    assert Session.objects.filter(visible_session_q(alice), pk=session.pk).exists()


def test_a_refusal_leaves_a_row_in_the_event_log(slack, linked, ws):
    Agent.objects.create(slug="eva", name="Eva", workspace=ws, slack_enabled=True)
    Agent.objects.create(slug="ada", name="Ada", workspace=ws, slack_enabled=True)
    mention("no agent named here")
    event = Event.objects.get(source="slack")
    assert event.kind == "slack.no_agent" and event.payload["user"] == ALICE


def edited(text: str, *, user=ALICE, ts="1700000000.000100", channel_type="channel"):
    """Slack's `message_changed`: the message as it now reads, under `message`."""
    return event({"type": "message", "subtype": "message_changed", "channel": "C1",
                  "channel_type": channel_type,
                  "message": {"type": "message", "user": user, "text": text, "ts": ts,
                              "edited": {"user": user, "ts": "1700000100.000000"}}})


@pytest.fixture
def eva(ws):
    return Agent.objects.create(slug="eva", name="Eva", workspace=ws, slack_enabled=True)


def test_editing_the_agent_into_a_refused_mention_asks_it(slack, linked, hal, eva):
    mention(f"<@{BOT}> what's your email?")
    assert not Turn.objects.exists()
    edited(f"<@{BOT}> hal what's your email?")
    turn = Turn.objects.get()
    assert turn.chat_session.agent == hal and turn.prompt == "what's your email?"


def test_a_refused_mention_is_retried_by_its_edit_only_once(slack, linked, hal, eva):
    mention(f"<@{BOT}> what's your email?")
    edited(f"<@{BOT}> hal what's your email?")
    edited(f"<@{BOT}> hal what's your email address?")
    assert Turn.objects.count() == 1


def test_an_edit_that_still_names_no_agent_can_be_edited_again(slack, linked, hal, eva):
    mention(f"<@{BOT}> what's your email?")
    edited(f"<@{BOT}> what is your email?")
    assert not Turn.objects.exists()
    edited(f"<@{BOT}> hal what is your email?")
    assert Turn.objects.count() == 1


def test_an_edit_of_a_message_that_went_through_is_ignored(slack, linked, hal, eva):
    mention(f"<@{BOT}> hal what's your email?")
    edited(f"<@{BOT}> hal what's your email address?")
    assert Turn.objects.count() == 1


def test_an_edit_of_some_other_message_is_ignored(slack, linked, hal, eva):
    mention(f"<@{BOT}> what's your email?")
    edited(f"<@{BOT}> hal hi", ts="1700000999.000100")
    edited(f"<@{BOT}> hal hi", user=BOB)
    assert not Turn.objects.exists()


def test_an_edit_that_drops_the_mention_is_ignored(slack, linked, hal, eva):
    mention(f"<@{BOT}> what's your email?")
    edited("hal what's your email?")
    assert not Turn.objects.exists()


def test_agent_not_turned_on_for_slack_is_unreachable(slack, linked, ws):
    Agent.objects.create(slug="hal", name="Hal", workspace=ws, slack_enabled=False)
    Agent.objects.create(slug="eva", name="Eva", workspace=ws, slack_enabled=True)
    Agent.objects.create(slug="ada", name="Ada", workspace=ws, slack_enabled=True)
    mention("hal do it")
    assert not Turn.objects.exists()
    text = slack.said("chat.postEphemeral")[0]["text"]
    assert "`ada`" in text and "`eva`" in text and "`hal`" not in text


def test_agent_in_another_workspace_is_unreachable(slack, linked):
    other = a_workspace("elsewhere")
    Agent.objects.create(slug="hal", name="Hal", workspace=other, slack_enabled=True)
    mention("hal do it")
    assert not Turn.objects.exists()


def test_only_enabled_agent_is_the_default(slack, linked, hal):
    mention(f"<@{BOT}> what's on today?")
    assert Turn.objects.get().prompt == "what's on today?"


def test_the_prompt_is_what_the_person_typed_not_slacks_escaping(slack, linked, hal):
    """Slack sends `&`, `<`, `>` as entities; the agent must read the characters."""
    mention(f"<@{BOT}> hal convince their VP of R&amp;D that 3 &lt; 5 &gt; 4, not &amp;lt;")
    assert Turn.objects.get().prompt == "convince their VP of R&D that 3 < 5 > 4, not &lt;"


def test_a_typed_mention_is_text_not_a_mention(slack, linked, hal):
    mention(f"<@{BOT}> hal what does &lt;@{BOT}&gt; do?")
    assert Turn.objects.get().prompt == f"what does <@{BOT}> do?"


# ---- /canopy ----------------------------------------------------------------

def test_slash_command_anchors_a_thread_and_queues(slack, linked, hal):
    resp = command("hal draft the update")
    assert resp.status_code == 200 and resp.json()["response_type"] == "ephemeral"
    # ONE message: the anchor IS the status line, edited in place. Two would say
    # half the story each ("you asked hal…" / "picking this up on…").
    (anchor,) = slack.said("chat.postMessage")
    assert anchor["channel"] == "C1" and "asked *hal*: draft the update" in anchor["text"]
    (edit,) = slack.said("chat.update")
    assert edit["ts"] == "1700000999.000100"
    # One message, both halves: what was asked, and what is happening to it.
    assert "asked *hal*: draft the update" in edit["text"] and "Queued" in edit["text"]
    turn = Turn.objects.get()
    assert turn.origin == Turn.ORIGIN_SLACK and turn.prompt == "draft the update"
    assert turn.chat_session.metadata["slack_thread_ts"] == "1700000999.000100"


def test_a_slash_command_prompt_is_unescaped(slack, linked, hal):
    command("hal brief me on R&amp;D")
    assert Turn.objects.get().prompt == "brief me on R&D"


def test_a_slash_command_line_keeps_the_ask_on_every_later_edit(slack, linked, hal, alice):
    """The turn moves on; the message must not lose what was asked."""
    from django.utils import timezone as _tz

    from apps.harness.models import Runner as _Runner
    from apps.slack import status

    command("hal draft the update")
    turn = Turn.objects.get()
    turn.claimed_by = _Runner.objects.create(name="jj-mbp", kind=_Runner.EMDASH, host="jj-mac",
                                             owner=alice, workspace=hal.workspace,
                                             status=_Runner.ONLINE, last_heartbeat_at=_tz.now())
    turn.status = Turn.RUNNING
    turn.save(update_fields=["status", "claimed_by"])
    status.refresh(turn)
    assert "asked *hal*: draft the update" in slack.said("chat.update")[-1]["text"]


def test_a_long_slash_command_ask_is_not_cut_off_by_the_status_edit(slack, linked, hal):
    """The anchor is rewritten from the stored prefix on every edit, so a cap
    there truncated the person's own words the moment the turn was queued."""
    ask = "please look at the delivered orgs and " + "explain the resolution approach " * 120
    command(f"hal {ask}")
    edit = slack.said("chat.update")[-1]
    assert ask.strip() in edit["text"]
    sections = [b["text"]["text"] for b in edit.get("blocks") or [] if b.get("type") == "section"]
    assert all(len(t) <= 3000 for t in sections)
    if sections:
        assert ask.strip() in "".join(sections)


def test_slash_command_when_bot_is_not_in_the_channel(slack, linked, hal):
    slack.fail["chat.postMessage"] = "not_in_channel"
    resp = command("hal draft the update")
    assert "/invite" in resp.json()["text"]
    assert not Turn.objects.exists()


def test_slash_command_from_a_contact_is_answered(slack, installation, hal):
    """hal publishes no interface, so a contact is refused on arrival — and told
    so, rather than saying "Sent … the reply will come back here" over a turn that
    was already cancelled: a promise of a reply that could never come."""
    resp = command("hal draft the update")
    assert resp.json()["text"].startswith("`hal` didn't run this")
    turn = Turn.objects.get()
    _is_contact_turn(turn)
    assert turn.status == Turn.CANCELLED


# ---- linking an account --------------------------------------------------------


def _token_from(url: str) -> str:
    return parse_qs(urlparse(url).query)["token"][0]


def test_link_joins_accounts_whose_emails_match(slack, installation, alice):
    token = _token_from(services.link_url(TEAM, ALICE))
    resp = _link_client(alice).get("/auth/slack/link/", {"token": token})
    assert resp.status_code == 200
    assert SlackUserLink.objects.get(slack_user_id=ALICE).user == alice


def test_link_refuses_a_forwarded_link(slack, installation, alice):
    """The phishing case: Bob's Slack link, opened by Alice, must not bind them."""
    token = _token_from(services.link_url(TEAM, BOB))
    resp = _link_client(alice).get("/auth/slack/link/", {"token": token})
    assert resp.status_code == 403
    assert not SlackUserLink.objects.exists()


def test_link_rejects_a_tampered_token(slack, installation, alice):
    resp = _link_client(alice).get("/auth/slack/link/", {"token": "not-a-token"})
    assert resp.status_code == 400 and not SlackUserLink.objects.exists()


# ---- installing -----------------------------------------------------------------


def test_only_an_admin_or_owner_may_install(slack, ws, alice):
    resp = _link_client(alice).get("/auth/slack/install/", {"workspace": ws.slug})
    assert resp.status_code == 403


def test_a_workspace_admin_may_install(slack, ws):
    admin = a_user("admin@dimagi.com")
    wsvc.ensure_member(ws, admin, WorkspaceMembership.ADMIN)
    resp = _link_client(admin).get("/auth/slack/install/", {"workspace": ws.slug})
    assert resp.status_code == 302


def test_install_round_trip_stores_an_encrypted_token(slack, ws):
    c = _link_client(_owner(ws))
    start = c.get("/auth/slack/install/", {"workspace": ws.slug})
    assert start.status_code == 302
    state = parse_qs(urlparse(start["Location"]).query)["state"][0]
    resp = c.get("/auth/slack/callback/", {"code": "abc", "state": state})
    assert resp.status_code == 200
    inst = SlackInstallation.objects.get(team_id=TEAM)
    assert inst.workspace_ids() == [ws.slug] and inst.bot_user_id == BOT
    # The installer proved both identities in that one trip, so they are linked.
    assert SlackUserLink.objects.get(slack_user_id=ALICE).user.email == "owner@dimagi.com"
    assert inst.bot_token == "xoxb-new" and "xoxb-new" not in inst.bot_token_enc
    from apps.slack.views_auth import BOT_SCOPES
    assert inst.granted_scopes.split(",") == BOT_SCOPES
    assert c.get(f"/api/slack-config/{ws.slug}").json()["reinstall"] == {"needed": False, "turns_on": []}


def _install(slack, ws):
    c = _link_client(_owner(ws))
    start = c.get("/auth/slack/install/", {"workspace": ws.slug})
    state = parse_qs(urlparse(start["Location"]).query)["state"][0]
    assert c.get("/auth/slack/callback/", {"code": "abc", "state": state}).status_code == 200
    return c


def test_an_install_missing_permissions_says_what_a_reinstall_turns_on(slack, ws):
    from apps.slack.views_auth import BOT_SCOPES
    slack.granted = [s for s in BOT_SCOPES if s not in {"assistant:write", "channels:read", "groups:read"}]
    c = _install(slack, ws)
    assert c.get(f"/api/slack-config/{ws.slug}").json()["reinstall"] == {
        "needed": True,
        "turns_on": ['Slack\'s own "Working…" indicator and Stop button', "finding channels by name (#general)"],
    }
    slack.granted = None                                          # reinstalled: the notice goes
    _install(slack, ws)
    assert c.get(f"/api/slack-config/{ws.slug}").json()["reinstall"]["needed"] is False


def test_an_older_install_is_asked_once_what_it_holds(slack, ws, installation, owner_client):
    from apps.slack.views_auth import BOT_SCOPES
    slack.header_scopes = [s for s in BOT_SCOPES if s != "files:read"]
    body = owner_client.get(f"/api/slack-config/{ws.slug}").json()
    assert body["reinstall"] == {"needed": True, "turns_on": ["files and screenshots people send"]}
    installation.refresh_from_db()
    assert "files:read" not in installation.granted_scopes and installation.granted_scopes
    asked = len(slack.said("auth.test"))
    owner_client.get(f"/api/slack-config/{ws.slug}")
    assert len(slack.said("auth.test")) == asked                  # remembered, not asked each load


def test_when_slack_does_not_say_nothing_is_reported_missing(slack, ws, installation, owner_client):
    assert owner_client.get(f"/api/slack-config/{ws.slug}").json()["reinstall"] == {"needed": False, "turns_on": []}


def test_connecting_slack_syncs_the_app_when_canopy_can_edit_it(slack, ws, installation, managed):
    del slack.manifest["features"]["agent_view"]
    _install(slack, ws)
    assert "agent_view" in slack.manifest["features"]


def test_install_callback_rejects_a_foreign_state(slack, ws):
    c = _link_client(_owner(ws))
    c.get("/auth/slack/install/", {"workspace": ws.slug})
    resp = c.get("/auth/slack/callback/", {"code": "abc", "state": "forged"})
    assert resp.status_code == 400 and not SlackInstallation.objects.exists()


def test_a_second_workspace_joins_a_connected_slack_beside_the_first(slack, installation, ws):
    """One Slack serves several tenants: connecting another ADDS a link and
    leaves the first tenant's in place (it is neither refused nor re-pointed)."""
    other = a_workspace("elsewhere")
    c = _link_client(_owner(other))
    start = c.get("/auth/slack/install/", {"workspace": other.slug})
    state = parse_qs(urlparse(start["Location"]).query)["state"][0]
    resp = c.get("/auth/slack/callback/", {"code": "abc", "state": state})
    assert resp.status_code == 200
    assert SlackInstallation.objects.count() == 1
    installation.refresh_from_db()
    assert installation.workspace_ids() == [ws.slug, other.slug]
    # The shared bot token is refreshed for every tenant.
    assert installation.bot_token == "xoxb-new"


# ---- the owner's switch -----------------------------------------------------------

def test_only_an_owner_turns_slack_on(ws, alice):
    Agent.objects.create(slug="hal", name="Hal", workspace=ws)
    denied = _link_client(alice).patch("/api/agents/hal/slack", {"slack_enabled": True},
                                       content_type="application/json")
    assert denied.status_code == 403
    ok = _link_client(_owner(ws)).patch("/api/agents/hal/slack", {"slack_enabled": True},
                                        content_type="application/json")
    assert ok.status_code == 200 and ok.json()["slack_enabled"] is True
    assert Agent.objects.get(slug="hal").slack_enabled is True


# ---- replies come back to the thread (apps/slack/relay.py) -------------------------
#
# Driven through `append_events`, the call the runner's POST lands on, with
# on_commit callbacks executed — the signal is post-commit, so a test that did
# not run them would pass with the relay disconnected.

from apps.harness import services as harness_services
from apps.harness import claim, ledger  # noqa: E402
from apps.slack.models import SlackRelayPost  # noqa: E402


def _reply(turn, *events, capture):
    with capture(execute=True):
        ledger.append_events(turn, list(events))


def test_the_agents_reply_is_posted_into_the_thread(slack, linked, hal, django_capture_on_commit_callbacks):
    mention("hal summarise")
    turn = Turn.objects.get()
    slack.calls.clear()                            # the status line; replies are what is under test
    _reply(turn,
           {"kind": "status", "payload": {"status": "running"}},
           {"kind": "tool_start", "payload": {"text": "Bash"}},
           {"kind": "assistant", "payload": {"text": "**Done.** See [the doc](https://example.com/d)."}},
           capture=django_capture_on_commit_callbacks)
    (post,) = slack.said("chat.postMessage")
    assert post["channel"] == "C1" and post["thread_ts"] == "1700000000.000100"
    assert post["text"] == "*Done.* See <https://example.com/d|the doc>."   # Slack's dialect
    assert SlackRelayPost.objects.get(turn=turn).slack_ts == "1700000999.000100"


def test_a_reply_is_never_posted_twice(slack, linked, hal, django_capture_on_commit_callbacks):
    from apps.slack.relay import relay

    mention("hal summarise")
    turn = Turn.objects.get()
    slack.calls.clear()
    _reply(turn, {"kind": "assistant", "payload": {"text": "once"}}, capture=django_capture_on_commit_callbacks)
    relay(turn, list(turn.events.all()))          # a re-delivered signal
    assert len(slack.said("chat.postMessage")) == 1


def test_a_failed_turn_says_so_in_the_thread(slack, linked, hal, django_capture_on_commit_callbacks):
    mention("hal summarise")
    turn = Turn.objects.get()
    slack.calls.clear()
    _reply(turn, {"kind": "status", "payload": {"status": "failed", "result_note": "runner lost"}},
           capture=django_capture_on_commit_callbacks)
    assert "failed: runner lost" in slack.said("chat.postMessage")[0]["text"]


def test_a_dm_reply_goes_to_the_dm_unthreaded(slack, linked, hal, django_capture_on_commit_callbacks):
    event({"type": "message", "channel_type": "im", "user": ALICE, "text": "hal hi",
           "ts": "1700000000.000100", "channel": "D1"})
    slack.calls.clear()
    _reply(Turn.objects.get(), {"kind": "assistant", "payload": {"text": "hello"}},
           capture=django_capture_on_commit_callbacks)
    (post,) = slack.said("chat.postMessage")
    assert post["channel"] == "D1" and "thread_ts" not in post


def test_a_long_reply_is_split_into_whole_posts(slack, linked, hal, django_capture_on_commit_callbacks):
    mention("hal summarise")
    body = "\n\n".join(f"paragraph {i} " + "x" * 2900 for i in range(8))
    _reply(Turn.objects.get(), {"kind": "assistant", "payload": {"text": body}},
           capture=django_capture_on_commit_callbacks)
    posts = [p for p in slack.said("chat.postMessage") if p.get("blocks")]
    assert len(posts) > 1 and all(len(p["blocks"][0]["text"]) <= 11_000 for p in posts)
    assert "".join(p["blocks"][0]["text"] for p in posts).count("paragraph") == 8


def test_a_reply_renders_as_markdown_tables_included(slack, linked, hal, django_capture_on_commit_callbacks):
    """A table must not arrive as rows of pipes: mrkdwn has no tables, a markdown block does."""
    mention("hal summarise")
    body = "**Plan**\n\n| Piece | New? |\n|---|---|\n| `state` meta | **New** |"
    _reply(Turn.objects.get(), {"kind": "assistant", "payload": {"text": body}},
           capture=django_capture_on_commit_callbacks)
    post = next(p for p in slack.said("chat.postMessage") if p.get("blocks"))
    assert post["blocks"] == [{"type": "markdown", "text": body}]   # the agent's own Markdown
    assert post["text"].startswith("*Plan*")                          # mrkdwn for notifications


def test_a_refused_markdown_block_still_delivers_the_reply(slack, linked, hal,
                                                           django_capture_on_commit_callbacks):
    from apps.slack import relay

    with mock.patch.object(relay.client, "post_message", wraps=relay.client.post_message) as post:
        def refuse(*a, **kw):
            if kw.get("blocks"):
                raise relay.client.SlackApiError("chat.postMessage", "invalid_blocks")
            return "1700000999.000100"
        post.side_effect = refuse
        mention("hal summarise")
        _reply(Turn.objects.get(), {"kind": "assistant", "payload": {"text": "**done**"}},
               capture=django_capture_on_commit_callbacks)
    assert any(c.kwargs.get("text") == "*done*" and not c.kwargs.get("blocks") for c in post.call_args_list)


def test_a_non_slack_session_is_left_alone(slack, hal, alice, django_capture_on_commit_callbacks):
    from apps.canopy_sessions import services as session_services
    from apps.canopy_sessions import send as session_send

    session = session_services.create_session(workspace=hal.workspace, created_by=alice, agent=hal)
    _msg, turn = session_send.send_message(session=session, text="hi", user=alice)
    _reply(turn, {"kind": "assistant", "payload": {"text": "web only"}}, capture=django_capture_on_commit_callbacks)
    assert not slack.said("chat.postMessage")


def test_a_relay_that_fails_is_logged_and_does_not_break_the_append(slack, linked, hal, ws,
                                                                      django_capture_on_commit_callbacks):
    mention("hal summarise")
    turn = Turn.objects.get()
    slack.fail["chat.postMessage"] = "not_in_channel"
    _reply(turn, {"kind": "assistant", "payload": {"text": "lost"}}, capture=django_capture_on_commit_callbacks)
    assert turn.events.filter(kind="assistant").exists()          # the ledger still has it
    assert "not_in_channel" in SlackRelayPost.objects.get(turn=turn).error
    assert Event.objects.filter(workspace=ws, kind="slack.relay_failed").exists()


# ---- back and forth: plain replies in a thread canopy is in ------------------------


def test_a_plain_reply_in_the_thread_continues_the_conversation(slack, linked, hal):
    mention("hal first")
    thread_reply("and what about next week?")
    turns = list(Turn.objects.order_by("created_at"))
    assert len(turns) == 2 and turns[0].chat_session_id == turns[1].chat_session_id
    assert turns[1].prompt == "and what about next week?"
    # Every message gets its own public status line; nothing private.
    assert len(slack.said("chat.postMessage")) == 2 and not slack.said("chat.postEphemeral")


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64
SHOT = {"name": "image.png", "mimetype": "image/png", "size": len(PNG),
        "url_private_download": "https://files.slack.com/files-pri/T1-F1/download/image.png"}


def _file_reply(text="here's what I see", files=(SHOT,)):
    event({"type": "message", "subtype": "file_share", "channel_type": "channel", "user": ALICE,
           "text": text, "ts": "1700000050.000100", "thread_ts": "1700000000.000100",
           "channel": "C1", "files": list(files)})


def _download(content_type="image/png", body=PNG):
    resp = mock.Mock(status_code=200, headers={"Content-Type": content_type}, content=body,
                     history=[], url=SHOT["url_private_download"])
    resp.raise_for_status = lambda: None
    return mock.patch("apps.slack.files.requests.get", return_value=resp)


@pytest.fixture
def bucket(settings):
    settings.CANOPY_ATTACHMENTS_BUCKET = "test-bucket"
    with mock.patch("apps.canopy_sessions.attachment_storage.put") as put:
        yield put


def test_an_image_in_slack_reaches_the_agent_as_an_attachment(slack, linked, hal, bucket):
    """Slack marks a message carrying a file `subtype: file_share`. It is not
    dropped with the edits and joins (a reply with a screenshot would vanish); the
    file becomes a session attachment the runner downloads, like a web one."""
    from apps.canopy_sessions.models import Attachment

    mention("hal first")
    with _download() as get:
        _file_reply()
    assert get.call_args.kwargs["headers"]["Authorization"].startswith("Bearer ")
    turns = list(Turn.objects.order_by("created_at"))
    assert len(turns) == 2 and turns[0].chat_session_id == turns[1].chat_session_id
    assert turns[1].prompt == "here's what I see"
    att = Attachment.objects.get()
    assert (att.session_id, att.filename, att.content_type) == (turns[1].chat_session_id, "image.png", "image/png")
    assert att.sent_at is not None                       # never swept into a later send
    assert turns[1].origin_ref["attachments"] == [
        {"id": str(att.id), "filename": "image.png", "content_type": "image/png"}]
    assert bucket.call_args.args[1] == PNG


def test_an_image_with_no_text_is_still_sent(slack, linked, hal, bucket):
    mention("hal first")
    with _download():
        _file_reply(text="")
    turn = Turn.objects.order_by("created_at").last()
    assert turn.prompt == "(sent an attachment)" and len(turn.origin_ref["attachments"]) == 1


def test_without_the_files_scope_slack_answers_a_web_page_and_the_agent_is_told(slack, linked, hal, bucket):
    """Slack does not refuse a download without `files:read`: it returns 200 and
    an HTML sign-in page. That must not be stored as image.png."""
    from apps.canopy_sessions.models import Attachment

    mention("hal first")
    with _download(content_type="text/html; charset=utf-8", body=b"<html>sign in</html>"):
        _file_reply()
    turn = Turn.objects.order_by("created_at").last()
    assert not Attachment.objects.exists() and "attachments" not in (turn.origin_ref or {})
    assert turn.prompt.startswith("here's what I see") and "files:read" in turn.prompt


def test_without_the_files_scope_slack_redirects_to_sign_in_and_the_agent_is_told(slack, linked, hal, bucket):
    """What Slack does in production without `files:read`:
    a redirect to the workspace's sign-in page, which then 403s. That read as a
    generic "could not be downloaded", hiding the one fix — the scope."""
    from apps.canopy_sessions.models import Attachment

    mention("hal first")
    import requests as _requests

    resp = mock.Mock(status_code=403, headers={"Content-Type": "text/html"}, content=b"<html/>",
                     url="https://acme.slack.com/?redir=%2Ffiles-pri%2FT1-F1%2Fdownload%2Fimage.png",
                     history=[mock.Mock(status_code=302)])
    resp.raise_for_status = mock.Mock(side_effect=_requests.HTTPError("403 Client Error: Forbidden"))
    with mock.patch("apps.slack.files.requests.get", return_value=resp):
        _file_reply()
    turn = Turn.objects.order_by("created_at").last()
    assert not Attachment.objects.exists()
    assert "files:read" in turn.prompt and "could not be downloaded" not in turn.prompt


def test_a_file_of_any_type_is_attached(slack, linked, hal, bucket):
    from apps.canopy_sessions.models import Attachment
    mention("hal first")
    with _download(content_type="application/pdf", body=b"%PDF-1.4") as get:
        _file_reply(files=({"name": "notes.pdf", "mimetype": "application/pdf", "size": 10,
                            "url_private_download": "https://files.slack.com/x"},))
    assert get.called
    assert Attachment.objects.get().content_type == "application/pdf"


def test_messages_in_threads_canopy_is_not_in_are_dropped_unread(slack, linked, hal):
    thread_reply("colleagues talking among themselves", thread_ts="1699999999.000100")
    event({"type": "message", "channel_type": "channel", "user": ALICE, "text": "hal top level",
           "ts": "1700000070.000100", "channel": "C1"})
    assert not Turn.objects.exists() and not Session.objects.exists()
    assert not slack.calls                      # not even a users.info lookup
    assert not Event.objects.filter(source="slack").exists()


def test_a_reply_that_mentions_the_bot_is_handled_once(slack, linked, hal):
    mention("hal first")
    text = f"<@{BOT}> hal again"
    mention(text, ts="1700000050.000100", thread_ts="1700000000.000100")
    thread_reply(text)                          # Slack sends both events for this one message
    assert Turn.objects.count() == 2


# ---- a blocked agent's question, over Slack ----------------------------------------
#
# The question reaches canopy through the runner's session REPORT, the same POST
# that puts it on the phone, so these drive that endpoint rather than setting
# `pending_question` by hand.

from django.utils import timezone  # noqa: E402

from apps.canopy_sessions.models import RunnerBinding  # noqa: E402
from apps.harness.models import Runner  # noqa: E402

MENU = {
    "question": "How should the run proceed?", "title": "Phase 3→4", "body": "", "selected": None,
    "options": [{"number": 1, "label": "Proceed to Phase 4", "description": "carry on"},
                {"number": 2, "label": "Stop the run here", "description": ""}],
    "source": "hook",
}


@pytest.fixture
def bound(slack, linked, hal, alice):
    """A Slack thread whose session a runner is driving (task `c-hal-slack`)."""
    mention("hal run it")
    session = Session.objects.get()
    runner = Runner.objects.create(name="jj-mbp", kind=Runner.EMDASH, host="jj-mac", owner=alice,
                                   workspace=hal.workspace, status=Runner.ONLINE,
                                   last_heartbeat_at=timezone.now())
    RunnerBinding.objects.create(session=session, runner=runner, session_key="c-hal-slack",
                                 emdash_project="hal", thread_key=str(session.id))
    slack.calls.clear()
    return session, runner, alice


def _report(runner, runner_owner, question, capture, observed_at=1.0):
    c = Client()
    c.force_login(runner_owner)
    task = {"emdash_task": "c-hal-slack", "project": "hal"}
    if question:
        task["question"] = {**question, "observed_at": observed_at}
    with capture(execute=True):
        assert c.post(f"/api/harness/runners/{runner.id}/sessions", {"sessions": [task]},
                      content_type="application/json").status_code == 200


def test_the_question_is_posted_into_the_thread_once(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    # Re-reported every ~10s, re-stamped by some producers: still ONE post.
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks, observed_at=2.0)
    (post,) = slack.said("chat.postMessage")
    assert post["thread_ts"] == "1700000000.000100"
    assert "waiting on you" in post["text"] and "How should the run proceed?" in post["text"]
    assert "`1` Proceed to Phase 4 — carry on" in post["text"]


def test_the_same_question_asked_again_later_is_posted_again(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    _report(runner, runner_owner, None, django_capture_on_commit_callbacks)          # answered at the laptop
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks, observed_at=9.0)
    assert len(slack.said("chat.postMessage")) == 2


def test_a_number_in_the_thread_answers_it(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    thread_reply("2", ts="1700000200.000100")
    binding = RunnerBinding.objects.get(session=session)
    assert binding.pending_answer["option"] == 2 and binding.pending_answer["selections"] == [[2]]
    assert Turn.objects.count() == 1                 # an answer is not a new message to the agent
    assert "Answered: Stop the run here" in slack.said("chat.postEphemeral")[-1]["text"]


def test_cancel_dismisses_it(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    thread_reply("cancel", ts="1700000200.000100")
    assert RunnerBinding.objects.get(session=session).pending_answer["option"] is None


def test_anything_else_while_it_waits_is_not_sent(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    for reply in ("what do you recommend?", "3", "1,2"):
        thread_reply(reply, ts=f"17000002{len(reply):02d}.000100")
    assert Turn.objects.count() == 1 and RunnerBinding.objects.get(session=session).pending_answer is None
    assert "reply with the option number" in slack.said("chat.postEphemeral")[-1]["text"]


def test_multi_select_and_several_questions(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    two = {**MENU, "questions": [
        {"index": 0, "question": "Colours?", "header": "", "multi_select": True,
         "options": [{"number": 1, "label": "Red"}, {"number": 2, "label": "Blue"}, {"number": 3, "label": "Green"}]},
        {"index": 1, "question": "Ship?", "header": "", "multi_select": False,
         "options": [{"number": 1, "label": "Yes"}, {"number": 2, "label": "No"}]},
    ]}
    _report(runner, runner_owner, two, django_capture_on_commit_callbacks)
    assert "one answer per question" in slack.said("chat.postMessage")[0]["text"]
    thread_reply("1, 3; 2", ts="1700000200.000100")
    assert RunnerBinding.objects.get(session=session).pending_answer["selections"] == [[1, 3], [2]]


def test_a_question_canopy_cannot_read_is_shown_but_does_not_capture_replies(
        bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    marker = {"question": "Claude needs your permission to use Bash", "title": "Waiting on you",
              "body": "", "selected": None, "options": [], "source": "notification"}
    _report(runner, runner_owner, marker, django_capture_on_commit_callbacks)
    assert "can't read the options" in slack.said("chat.postMessage")[0]["text"]
    thread_reply("go ahead", ts="1700000200.000100")
    assert Turn.objects.count() == 2                 # an ordinary message, as on canopy-web


def test_a_refused_answer_comes_back_to_the_thread(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    _report(runner, runner_owner, {**MENU, "answer_error": "wrong_pane",
                             "answer_note": "The terminal shown was not the Claude pane."},
            django_capture_on_commit_callbacks)
    assert "didn't land: The terminal shown" in slack.said("chat.postMessage")[-1]["text"]


def test_parse_answer_is_strict():
    from apps.slack.menus import CANCEL, parse_answer

    assert parse_answer("2", MENU) == [[2]]
    assert parse_answer(" 1. ", MENU) == [[1]]
    assert parse_answer("Cancel", MENU) == CANCEL
    for bad in ("", "0", "3", "1 2", "two", "2 please", "1;2"):
        assert parse_answer(bad, MENU) is None, bad


# ---- buttons: the question as Block Kit, answered by a click ------------------------


def _buttons(post):
    return {e["action_id"]: e for b in post.get("blocks", []) if b["type"] == "actions" for e in b["elements"]}


def test_the_question_comes_with_a_button_per_option(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    (post,) = slack.said("chat.postMessage")
    buttons = _buttons(post)
    assert set(buttons) == {"menu_pick_1", "menu_pick_2", "menu_dismiss"}
    assert buttons["menu_pick_2"]["text"]["text"] == "Stop the run here"
    assert "How should the run proceed?" in post["text"]           # the fallback is still there


def test_a_click_answers_it_and_the_buttons_go_away(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    value = _buttons(slack.said("chat.postMessage")[0])["menu_pick_2"]["value"]
    assert click("menu_pick_2", value).status_code == 200
    assert RunnerBinding.objects.get(session=session).pending_answer["selections"] == [[2]]
    (update,) = slack.said("chat.update")
    assert update["ts"] == "1700000999.000100"
    assert f"Answered by <@{ALICE}>: Stop the run here" in update["text"]
    assert not [b for b in update["blocks"] if b["type"] == "actions"]
    # When the dialog then clears, that "Answered by" is not overwritten.
    _report(runner, runner_owner, None, django_capture_on_commit_callbacks)
    assert len(slack.said("chat.update")) == 1


def test_a_question_answered_elsewhere_loses_its_buttons(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    _report(runner, runner_owner, None, django_capture_on_commit_callbacks)      # answered at the laptop
    (update,) = slack.said("chat.update")
    assert "Answered." in update["text"] and not [b for b in update["blocks"] if b["type"] == "actions"]


def test_a_click_on_a_question_that_moved_on_answers_nothing(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    old = _buttons(slack.said("chat.postMessage")[0])["menu_pick_1"]["value"]
    _report(runner, runner_owner, {**MENU, "question": "A different question now?"}, django_capture_on_commit_callbacks)
    click("menu_pick_1", old)
    assert RunnerBinding.objects.get(session=session).pending_answer is None
    assert "no longer open" in slack.said("chat.postEphemeral")[-1]["text"]


def test_a_click_naming_another_channels_session_answers_nothing(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    value = _buttons(slack.said("chat.postMessage")[0])["menu_pick_1"]["value"]
    click("menu_pick_1", value, channel="C_OTHER")
    assert RunnerBinding.objects.get(session=session).pending_answer is None


def test_pick_any_and_several_questions_submit_their_state(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    two = {**MENU, "questions": [
        {"index": 0, "question": "Colours?", "header": "", "multi_select": True,
         "options": [{"number": 1, "label": "Red"}, {"number": 2, "label": "Blue"}, {"number": 3, "label": "Green"}]},
        {"index": 1, "question": "Ship?", "header": "", "multi_select": False,
         "options": [{"number": 1, "label": "Yes"}, {"number": 2, "label": "No"}]},
    ]}
    _report(runner, runner_owner, two, django_capture_on_commit_callbacks)
    post = slack.said("chat.postMessage")[0]
    kinds = {e["action_id"]: e["type"] for b in post["blocks"] if b["type"] == "actions" for e in b["elements"]}
    assert kinds == {"q0": "checkboxes", "q1": "radio_buttons", "menu_submit": "button", "menu_dismiss": "button"}
    # A toggle is only a change of selection — nothing happens until Submit,
    # and nothing is said either (a note per tick would be noise).
    before = len(slack.calls)
    click("q0", "")
    assert RunnerBinding.objects.get(session=session).pending_answer is None
    assert len(slack.calls) == before
    state = {"values": {
        "menu_q0": {"q0": {"type": "checkboxes", "selected_options": [{"value": "1"}, {"value": "3"}]}},
        "menu_q1": {"q1": {"type": "radio_buttons", "selected_option": {"value": "2"}}},
    }}
    click("menu_submit", _buttons(post)["menu_submit"]["value"], state=state)
    assert RunnerBinding.objects.get(session=session).pending_answer["selections"] == [[1, 3], [2]]


def test_submit_with_a_question_unanswered_is_refused(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    two = {**MENU, "questions": [
        {"index": 0, "question": "Ship?", "header": "", "multi_select": False,
         "options": [{"number": 1, "label": "Yes"}, {"number": 2, "label": "No"}]},
        {"index": 1, "question": "When?", "header": "", "multi_select": False,
         "options": [{"number": 1, "label": "Now"}, {"number": 2, "label": "Later"}]},
    ]}
    _report(runner, runner_owner, two, django_capture_on_commit_callbacks)
    value = _buttons(slack.said("chat.postMessage")[0])["menu_submit"]["value"]
    click("menu_submit", value, state={"values": {"menu_q0": {"q0": {"selected_option": {"value": "1"}}}}})
    assert RunnerBinding.objects.get(session=session).pending_answer is None
    assert "each question" in slack.said("chat.postEphemeral")[-1]["text"]


def test_dismiss_button(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    click("menu_dismiss", _buttons(slack.said("chat.postMessage")[0])["menu_dismiss"]["value"])
    assert RunnerBinding.objects.get(session=session).pending_answer["option"] is None


def test_an_unsigned_click_is_refused(bound, slack):
    from urllib.parse import urlencode
    body = urlencode({"payload": "{}"}).encode()
    assert _post("/api/slack/interactions", body, "application/x-www-form-urlencoded",
                 secret="wrong").status_code == 401


# ---- speaking as the agent, and /<agent> commands -----------------------------------

def test_replies_are_posted_as_the_agent(slack, linked, hal, django_capture_on_commit_callbacks):
    hal.avatar_url = "https://example.com/hal.png"
    hal.save()
    mention("hal summarise")
    slack.calls.clear()                            # the status line is canopy's, not the agent's
    _reply(Turn.objects.get(), {"kind": "assistant", "payload": {"text": "hi"}},
           capture=django_capture_on_commit_callbacks)
    (post,) = slack.said("chat.postMessage")
    assert (post["username"], post["icon_url"]) == ("Hal", "https://example.com/hal.png")


def test_an_install_without_the_customize_scope_still_gets_the_reply(slack, linked, hal,
                                                                     django_capture_on_commit_callbacks):
    real = slack.__call__

    def no_customize(url, headers=None, json=None, data=None, timeout=None):
        if url.endswith("chat.postMessage") and json and "username" in json:
            slack.calls.append(("chat.postMessage", json))
            resp = mock.Mock(status_code=200)
            resp.raise_for_status = lambda: None
            resp.json = lambda: {"ok": False, "error": "missing_scope"}
            return resp
        return real(url, headers=headers, json=json, data=data, timeout=timeout)

    mention("hal summarise")
    slack.calls.clear()
    with mock.patch("apps.slack.client.requests.post", side_effect=no_customize):
        _reply(Turn.objects.get(), {"kind": "assistant", "payload": {"text": "hi"}},
               capture=django_capture_on_commit_callbacks)
    posts = slack.said("chat.postMessage")
    assert len(posts) == 2 and "username" not in posts[-1] and posts[-1]["text"] == "hi"


def _agent_command(command: str, text: str, user=ALICE):
    from urllib.parse import urlencode
    body = urlencode({"team_id": TEAM, "channel_id": "C1", "user_id": user,
                      "command": command, "text": text}).encode()
    return _post("/api/slack/commands", body, "application/x-www-form-urlencoded")


def test_a_command_named_after_an_agent_goes_to_that_agent(slack, linked, hal):
    _agent_command("/hal", "what's on my plate?")
    turn = Turn.objects.get()
    assert turn.chat_session.agent == hal and turn.prompt == "what's on my plate?"


def test_a_command_for_an_agent_not_on_for_slack_does_nothing(slack, linked, ws):
    Agent.objects.create(slug="ace", name="ACE", workspace=ws, slack_enabled=False)
    Agent.objects.create(slug="hal", name="Hal", workspace=ws, slack_enabled=True)
    resp = _agent_command("/ace", "run it")
    assert not Turn.objects.exists() and "`hal`" in resp.json()["text"]


def test_a_bare_agent_command_says_how_to_use_it(slack, linked, hal):
    assert "`/hal <ask>`" in _agent_command("/hal", "").json()["text"]


# ---- the status line: working on it, or blocked and why ----------------------
#
# Driven through real routing: a runner with an assignment for `hal`, online or
# with a lapsed heartbeat, and the real claim/finish calls a runner's POSTs land
# on — so "picked up" is asserted against what claiming actually does.

import datetime as _dt  # noqa: E402

from apps.harness.models import RunnerAdmin, RunnerAssignment  # noqa: E402
from apps.slack.models import SlackTurnPost  # noqa: E402


def _runner(name, *, kind=Runner.EMDASH, online=True, runner_owner, agent=None):
    beat = timezone.now() - (_dt.timedelta(0) if online else _dt.timedelta(hours=2))
    r = Runner.objects.create(name=name, kind=kind, host=name, owner=runner_owner, workspace_id=runner_owner_ws(runner_owner),
                              status=Runner.ONLINE, last_heartbeat_at=beat,
                              capabilities={"sessions": True})
    if agent is not None:
        RunnerAssignment.objects.create(agent=agent, runner=r, rank=0)
        # A box holds an agent — its turns AND its chats' turns — only when its
        # owner is one of the agent's admins (runner_may_hold_agent).
        from apps.agents.models import AgentAdmin

        AgentAdmin.objects.get_or_create(agent=agent, user=runner_owner)
    return r


def runner_owner_ws(user):
    return WorkspaceMembership.objects.filter(user=user).values_list("workspace_id", flat=True).first()


def _line(slack):
    return slack.said("chat.postMessage")[-1]


def test_a_restarting_runner_says_so(slack, linked, hal, alice):
    runner = _runner("jj-mbp", runner_owner=alice, agent=hal)
    runner.health = {"setting_up": "restarting"}
    runner.save(update_fields=["health"])
    mention("hal summarise")
    text = _line(slack)["text"]
    assert "*jj-mbp* is restarting" in text and "`hal` picks this up as soon as it is back" in text


def test_a_live_runner_says_it_is_picking_it_up(slack, linked, hal, alice):
    _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal summarise")
    line = _line(slack)
    assert "`hal` is picking this up on *jj-mbp*" in line["text"]
    assert "Open in canopy" in line["text"] and not line.get("blocks")


def test_an_offline_runner_says_it_is_blocked(slack, linked, hal, alice):
    _runner("jj-mbp", runner_owner=alice, agent=hal, online=False)
    mention("hal summarise")
    assert "*jj-mbp* is offline" in _line(slack)["text"]
    assert not _line(slack).get("blocks")          # no cloud runner, so no button


def test_continuing_from_the_web_while_the_runner_is_offline_still_tells_the_thread(
        slack, linked, hal, alice, django_capture_on_commit_callbacks):
    """The gap this closes: a Slack-born conversation continued from
    canopy-web or a phone got its line only when a runner CLAIMED the turn —
    and an offline runner never claims. So the thread heard nothing: not the
    question, not that it was stuck. Meanwhile the chat page, driven by the
    enqueue signal, said "queued, runner offline". Now both hear it from the
    same event."""
    from apps.canopy_sessions import send as session_send

    _runner("jj-mbp", runner_owner=alice, agent=hal, online=False)
    mention("hal summarise")
    session = Turn.objects.get(origin=Turn.ORIGIN_SLACK).chat_session
    before = len(slack.said("chat.postMessage"))

    with django_capture_on_commit_callbacks(execute=True):
        _msg, turn = session_send.send_message(
            session=session, text="and the bit about budgets?", user=alice,
            origin=Turn.ORIGIN_CANOPY_WEB_CHAT)

    assert turn.status == Turn.QUEUED           # nothing will claim it
    posted = slack.said("chat.postMessage")[before:]
    assert len(posted) == 1, "the thread heard nothing about an ask made elsewhere"
    text = posted[0]["text"]
    assert "continued this in canopy" in text   # who asked, and where
    assert "the bit about budgets" in text      # and WHAT — or the reply answers nothing visible
    assert "*jj-mbp* is offline" in text        # and that it is stuck


def test_the_slash_command_anchor_travels_on_the_turn(slack, linked, hal):
    """The line is posted from a signal that holds only the turn, so the anchor
    to adopt has to be ON it. Without that, whichever path posted first would
    claim the row, post a fresh message beside the anchor, and leave the
    command's own message orphaned — two messages for one ask."""
    command("hal what changed?")
    turn = Turn.objects.get(origin=Turn.ORIGIN_SLACK)
    adopt_ts, prefix = slack_status.adoption(turn)
    assert adopt_ts, "the slash command's anchor was not written onto the turn"
    assert SlackTurnPost.objects.get(turn=turn).slack_ts == adopt_ts
    # Adopted, not posted: the command's anchor is the only message about it.
    assert not slack.said("chat.postMessage")[1:], "a second message was posted beside the anchor"


def test_a_redelivered_event_does_not_post_a_second_line(slack, linked, hal, alice):
    """Slack redelivers events it thinks we missed. The turn collapses onto the
    first one, so no enqueue happens and no second line may appear."""
    _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal summarise")
    mention("hal summarise")
    assert SlackTurnPost.objects.count() == 1
    assert len(slack.said("chat.postMessage")) == 1


def test_the_line_is_edited_as_the_turn_moves(slack, linked, hal, alice, django_capture_on_commit_callbacks):
    runner = _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal summarise")
    with django_capture_on_commit_callbacks(execute=True):
        turn = claim.claim_next_turn(runner)
    assert turn is not None
    assert "working on this on *jj-mbp*" in slack.said("chat.update")[-1]["text"]
    with django_capture_on_commit_callbacks(execute=True):
        harness_services.finish_turn(turn, status=Turn.DONE)
    assert "finished this on *jj-mbp*" in slack.said("chat.update")[-1]["text"]
    assert slack.said("chat.update")[-1]["ts"] == SlackTurnPost.objects.get(turn=turn).slack_ts
    assert len(slack.said("chat.postMessage")) == 1          # one line per ask, edited in place


def test_a_follow_up_sent_mid_turn_says_it_is_queued_behind_then_moves(
        slack, linked, hal, alice, django_capture_on_commit_callbacks):
    """A follow-up sent while the thread's previous message is
    still executing is held by the claim, so "picking this up" was a promise
    nothing kept and the message looked lost. It says it is queued behind, then
    moves on its own when the turn ahead ends."""
    runner = _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal first", ts="1700000000.000100")
    with django_capture_on_commit_callbacks(execute=True):
        first = claim.claim_next_turn(runner)
    with django_capture_on_commit_callbacks(execute=True):
        mention("and a follow-up", ts="1700000050.000100", thread_ts="1700000000.000100")
    follow_up = Turn.objects.get(status=Turn.QUEUED)

    def line():
        return SlackTurnPost.objects.get(turn=follow_up).rendered

    assert "still finishing the previous message in this thread on *jj-mbp*" in line()
    assert "picking this up" not in line()
    assert claim.claim_next_turn(runner) is None      # the claim agrees

    with django_capture_on_commit_callbacks(execute=True):
        harness_services.finish_turn(first, status=Turn.DONE)
    assert "is picking this up on *jj-mbp*" in line()
    with django_capture_on_commit_callbacks(execute=True):
        assert claim.claim_next_turn(runner) == follow_up
    assert "working on this on *jj-mbp*" in line()


def test_a_follow_up_mid_turn_is_delivered_into_the_running_turn(
        slack, linked, hal, alice, django_capture_on_commit_callbacks):
    """On a runner that delivers mid-turn the follow-up is not
    queued behind at all — it is claimed into the running turn, says it is being
    worked on, and finishes when that turn does."""
    runner = _runner("jj-mbp", runner_owner=alice, agent=hal)
    runner.capabilities = {**runner.capabilities, "midturn": 1}
    runner.save(update_fields=["capabilities"])
    mention("hal first", ts="1700000000.000100")
    with django_capture_on_commit_callbacks(execute=True):
        first = claim.claim_next_turn(runner)
    with django_capture_on_commit_callbacks(execute=True):
        mention("and a follow-up", ts="1700000050.000100", thread_ts="1700000000.000100")
    follow_up = Turn.objects.get(status=Turn.QUEUED)

    def line():
        return SlackTurnPost.objects.get(turn=follow_up).rendered

    assert "is picking this up on *jj-mbp*" in line()
    with django_capture_on_commit_callbacks(execute=True):
        assert claim.claim_next_turn(runner) == follow_up
    assert "working on this on *jj-mbp*" in line()
    harness_services.mark_running(follow_up)
    with django_capture_on_commit_callbacks(execute=True):
        harness_services.finish_turn(first, status=Turn.DONE)
    follow_up.refresh_from_db()
    assert follow_up.status == Turn.DONE and follow_up.rides_turn_id == first.pk


def test_queued_behind_renders_for_the_session_and_for_a_transfer(slack, linked, hal):
    from types import SimpleNamespace

    from apps.harness import claim
    from apps.slack import status as slack_status

    mention("hal summarise this thread")
    turn = Turn.objects.select_related("chat_session__agent").get()
    box = SimpleNamespace(name="acedimagi-mbp-cdp")
    ahead = SimpleNamespace(claimed_by_id=1, claimed_by=box, chat_session_id=turn.chat_session_id)
    text, blocks = slack_status.render(turn, reach=SimpleNamespace(
        kind=claim.LIVE, runners=[box], blocked_by_requirements=False, behind=ahead))
    assert ":hourglass: Queued — `hal` is still finishing the previous message in this thread " \
           "on *acedimagi-mbp-cdp*, and this one runs next." in text
    assert blocks is None and "picking this up" not in text
    text, _ = slack_status.render(turn, reach=SimpleNamespace(
        kind=claim.LIVE, runners=[box], blocked_by_requirements=False, behind=None, transfer=True))
    assert "this conversation is moving to *acedimagi-mbp-cdp*" in text


@pytest.fixture
def cloud(ws, hal):
    """An online cloud runner owned by someone else, and an offline laptop for hal."""
    owner = a_user("ops@dimagi.com")
    wsvc.ensure_member(ws, owner, WorkspaceMembership.EDITOR)
    # Trusted with hal: a box runs an agent's work only when its owner is one
    # of the agent's admins (agents.services.runner_may_hold_agent).
    from apps.agents.models import AgentAdmin

    AgentAdmin.objects.create(agent=hal, user=owner)
    return _runner("cloud-ec2-1", kind=Runner.CLOUD, runner_owner=owner)


def _route_button(post):
    return next(e for b in post.get("blocks", []) if b["type"] == "actions" for e in b["elements"]
                if e["action_id"] == "route_cloud")


def test_blocked_with_a_cloud_runner_offers_the_button(slack, linked, hal, alice, cloud):
    _runner("jj-mbp", runner_owner=alice, agent=hal, online=False)
    mention("hal summarise")
    line = _line(slack)
    assert "send it to *cloud-ec2-1*" in line["text"]
    assert _route_button(line)["text"]["text"] == "Run on cloud-ec2-1"


def test_only_a_cloud_runner_admin_may_press_it(slack, linked, hal, alice, cloud):
    _runner("jj-mbp", runner_owner=alice, agent=hal, online=False)
    mention("hal summarise")
    value = _route_button(_line(slack))["value"]
    click("route_cloud", value)
    turn = Turn.objects.get()
    assert turn.pinned_runner_id is None
    assert "Only an admin of *cloud-ec2-1*" in slack.said("chat.postEphemeral")[-1]["text"]
    assert Event.objects.filter(kind="slack.forbidden").exists()


def test_an_admin_sends_an_unbound_conversation_to_the_cloud(slack, linked, hal, alice, cloud):
    _runner("jj-mbp", runner_owner=alice, agent=hal, online=False)
    RunnerAdmin.objects.create(runner=cloud, user=alice)
    mention("hal summarise")
    click("route_cloud", _route_button(_line(slack))["value"])
    turn = Turn.objects.get()
    assert turn.pinned_runner == cloud
    assert turn.chat_session.metadata["requested_runner_id"] == str(cloud.id)   # later sends follow
    assert "Sent to *cloud-ec2-1*" in slack.said("chat.update")[-1]["text"]
    assert not [b for b in slack.said("chat.update")[-1]["blocks"] if b["type"] == "actions"]
    # And the cloud box really claims it.
    assert claim.claim_next_turn(cloud) == turn


def test_a_bound_conversation_is_transferred_and_the_handoff_runs_first(
        slack, linked, hal, alice, cloud, django_capture_on_commit_callbacks):
    laptop = _runner("jj-mbp", runner_owner=alice, agent=hal, online=False)
    RunnerAdmin.objects.create(runner=cloud, user=alice)
    mention("hal first")
    session = Session.objects.get()
    RunnerBinding.objects.create(session=session, runner=laptop, session_key="c-hal",
                                 emdash_project="hal", thread_key=str(session.id))
    mention("and then this", ts="1700000050.000100", thread_ts="1700000000.000100")
    click("route_cloud", _route_button(_line(slack))["value"])
    assert RunnerBinding.objects.get(session=session).runner == cloud
    first = claim.claim_next_turn(cloud)
    assert "transferred from jj-mbp to cloud-ec2-1" in first.prompt
    assert "2 message(s) waiting" in first.prompt


def test_slash_cloud_moves_everything_of_mine_that_is_stuck(slack, linked, hal, alice, cloud):
    _runner("jj-mbp", runner_owner=alice, agent=hal, online=False)
    RunnerAdmin.objects.create(runner=cloud, user=alice)
    mention("hal one", ts="1700000000.000100")
    mention("hal two", ts="1700000100.000100")
    resp = command("cloud")
    assert "Sent 1 waiting message(s) to *cloud-ec2-1*" in resp.json()["text"]
    assert set(Turn.objects.values_list("pinned_runner_id", flat=True)) == {cloud.id}


def test_mention_cloud_is_the_same_and_leaves_live_work_alone(slack, linked, hal, alice, cloud):
    _runner("jj-mbp", runner_owner=alice, agent=hal)                  # online: nothing is stuck
    RunnerAdmin.objects.create(runner=cloud, user=alice)
    mention("hal one")
    mention("cloud", ts="1700000200.000100")
    assert "Nothing of yours is waiting" in slack.said("chat.postEphemeral")[-1]["text"]
    assert Turn.objects.get().pinned_runner_id is None


# ---- the conversation carrying on somewhere else --------------------------------

def test_a_turn_sent_from_canopy_web_is_announced_in_the_thread(
        slack, linked, hal, alice, django_capture_on_commit_callbacks):
    from apps.canopy_sessions import send as session_send

    runner = _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal first")
    session = Session.objects.get()
    with django_capture_on_commit_callbacks(execute=True):
        harness_services.finish_turn(claim.claim_next_turn(runner), status=Turn.DONE)
    slack.calls.clear()
    session_send.send_message(session=session, text="now do the second half", user=alice)
    with django_capture_on_commit_callbacks(execute=True):
        claim.claim_next_turn(runner)
    (line,) = slack.said("chat.postMessage")
    assert line["thread_ts"] == "1700000000.000100"
    assert "continued this in canopy: _now do the second half_" in line["text"]
    assert "working on this on *jj-mbp*" in line["text"]


def _stream(runner, runner_owner, session, events, capture):
    c = Client()
    c.force_login(runner_owner)
    with capture(execute=True):
        resp = c.post(f"/api/harness/runners/{runner.id}/session-stream",
                      {"session_id": str(session.id), "transcript_id": "t1", "events": events},
                      content_type="application/json")
    assert resp.status_code == 200, resp.content


def test_typing_straight_into_emdash_is_announced_once(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    session.metadata = {**session.metadata, "transcript_sourced": True}
    session.save()
    Turn.objects.filter(chat_session=session).update(status=Turn.DONE)
    ev = lambda i, kind, text: {"seq": i, "index": i * 1000, "kind": kind, "payload": {"text": text}}  # noqa: E731
    _stream(runner, runner_owner, session, [ev(1, "user", "actually, check the logs first")],
            django_capture_on_commit_callbacks)
    _stream(runner, runner_owner, session, [ev(2, "user", "and the metrics")], django_capture_on_commit_callbacks)
    (note,) = slack.said("chat.postMessage")
    assert "directly in its session on *jj-mbp*" in note["text"]
    assert "replies will keep appearing here" in note["text"]
    assert note["thread_ts"] == "1700000000.000100"


def test_a_prompt_delivered_by_a_slack_turn_is_not_announced(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    session.metadata = {**session.metadata, "transcript_sourced": True}
    session.save()
    Turn.objects.filter(chat_session=session).update(status=Turn.DONE)
    _stream(runner, runner_owner, session, [{"seq": 1, "index": 1000, "kind": "user",
                                       "payload": {"text": "run it"}}], django_capture_on_commit_callbacks)
    assert not slack.said("chat.postMessage")


def test_a_marked_prompt_delivered_by_a_slack_turn_is_not_announced(
        bound, slack, django_capture_on_commit_callbacks):
    # A legacy row (or an old runner) may still carry the author marker canopy
    # used to prepend — `Turn.prompt` never did. Compared raw, a turn's own
    # line would read as someone typing straight into emdash.
    from apps.canopy_sessions.testing import legacy_marker

    session, runner, runner_owner = bound
    session.metadata = {**session.metadata, "transcript_sourced": True}
    session.save()
    Turn.objects.filter(chat_session=session).update(status=Turn.DONE)
    turn = Turn.objects.filter(chat_session=session).first()
    marked = legacy_marker(turn.prompt, name="Alice", user_id=runner_owner.id, turn_id=turn.pk)
    _stream(runner, runner_owner, session, [{"seq": 1, "index": 1000, "kind": "user",
                                       "payload": {"text": marked}}], django_capture_on_commit_callbacks)
    assert not [p for p in slack.said("chat.postMessage") if "carrying on directly" in p["text"]]


def test_the_agent_reading_an_image_is_not_someone_typing(bound, slack, django_capture_on_commit_callbacks):
    # After a Slack turn ends, an agent that finishes waiting on a deploy,
    # reads its own screenshot, and writes the answer. Reading an image makes Claude
    # Code write "[Image: original WxH, ...]" as a `type: "user"` record — which
    # posted "carrying on directly in the agent's session" AND, by becoming the
    # latest human message, stopped the answer itself reaching the thread.
    session, runner, runner_owner = bound
    session.metadata = {**session.metadata, "transcript_sourced": True}
    session.save()
    Turn.objects.filter(chat_session=session).update(status=Turn.DONE)
    ev = lambda i, kind, text: {"seq": i, "index": i * 1000, "kind": kind, "payload": {"text": text}}  # noqa: E731
    _stream(runner, runner_owner, session, [ev(1, "user", "run it")], django_capture_on_commit_callbacks)
    _stream(runner, runner_owner, session, [
        ev(2, "user", "Stop hook feedback:\nYou ended by OFFERING to do something rather than doing it"),
        ev(3, "user", "[Image: original 1440x3214, displayed at 896x2000. "
                      "Multiply coordinates by 1.61 to map to original image.]"),
        ev(4, "assistant", "Both deploys finished, and I checked the live pages."),
    ], django_capture_on_commit_callbacks)
    said = [p["text"] for p in slack.said("chat.postMessage")]
    assert not [t for t in said if "carrying on directly" in t]
    assert [t for t in said if "Both deploys finished" in t]


# ---- a runner that goes away MID-turn --------------------------------------------
#
# The laptop-lid case. Unlike a queued turn on an offline box, nothing marks the
# moment: the turn was claimed, reads RUNNING, and the runner simply stops
# heartbeating. The line must notice on its own (the sweep), ping the thread,
# offer the move, and ping again if the box returns.

from apps.slack import status as slack_status  # noqa: E402


def _lapse(runner):
    Runner.objects.filter(pk=runner.pk).update(last_heartbeat_at=timezone.now() - _dt.timedelta(minutes=5))


def _revive(runner):
    Runner.objects.filter(pk=runner.pk).update(last_heartbeat_at=timezone.now())


def _claimed(slack, hal, alice, capture, text="hal summarise"):
    runner = _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention(text)
    with capture(execute=True):
        turn = claim.claim_next_turn(runner)
    assert turn is not None
    return runner, turn


def _pings(slack, needle):
    return [p for p in slack.said("chat.postMessage") if needle in p["text"]]


def test_a_runner_dying_mid_turn_is_noticed_and_pinged_once(slack, linked, hal, alice, cloud,
                                                            django_capture_on_commit_callbacks):
    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    _lapse(runner)
    slack_status.sweep(force=True)
    slack_status.sweep(force=True)                 # the next pass: no second ping

    line = slack.said("chat.update")[-1]
    assert "Paused — *jj-mbp* went offline while `hal` was working" in line["text"]
    assert _route_button(line)["text"]["text"] == "Run on cloud-ec2-1"
    (ping,) = _pings(slack, "went offline while")
    assert ping["thread_ts"] == "1700000000.000100"


def test_a_working_turn_that_goes_quiet_says_so_and_recovers(slack, linked, hal, alice,
                                                            django_capture_on_commit_callbacks):
    """A box whose token was revoked keeps heartbeating, claims turns
    and can report nothing back — each would read "working on this" for its whole
    lease. After QUIET_AFTER_SECONDS the line states the fact instead, in Slack
    date tokens so the sweep does not edit it every minute."""
    from apps.harness.models import TurnEvent
    from apps.harness.turn_status import QUIET_AFTER_SECONDS

    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    ago = timezone.now() - _dt.timedelta(seconds=QUIET_AFTER_SECONDS + 60)
    Turn.objects.filter(pk=turn.pk).update(claimed_at=ago)
    TurnEvent.objects.filter(turn=turn).update(ts=ago)
    slack_status.sweep(force=True)
    text = slack.said("chat.update")[-1]["text"]
    assert f"*jj-mbp* took this at <!date^{int(ago.timestamp())}^" in text
    assert "nothing has come back from it since" in text

    n = len(slack.said("chat.update"))
    slack_status.sweep(force=True)
    assert len(slack.said("chat.update")) == n, "a quiet line must not be edited every sweep"

    # Something comes back: the line is a working line again …
    ledger.append_events(turn, [{"kind": "assistant", "payload": {"text": "on it"}}])
    slack_status.sweep(force=True)
    assert "working on this on *jj-mbp*" in slack.said("chat.update")[-1]["text"]
    # … until that, too, is a while ago.
    later = timezone.now() - _dt.timedelta(seconds=QUIET_AFTER_SECONDS + 30)
    TurnEvent.objects.filter(turn=turn).update(ts=later)
    slack_status.sweep(force=True)
    assert "Nothing new from *jj-mbp* since" in slack.said("chat.update")[-1]["text"]


def test_the_runner_coming_back_is_pinged_and_the_line_recovers(slack, linked, hal, alice,
                                                                django_capture_on_commit_callbacks):
    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    _lapse(runner)
    slack_status.sweep(force=True)
    _revive(runner)
    slack_status.sweep(force=True)

    assert _pings(slack, "*jj-mbp* is back online")
    assert "working on this on *jj-mbp*" in slack.said("chat.update")[-1]["text"]
    assert SlackTurnPost.objects.get(turn=turn).offline_notice_ts == ""
    _lapse(runner)                                 # a second outage pings again
    slack_status.sweep(force=True)
    assert len(_pings(slack, "went offline while")) == 2


def test_the_sweep_runs_on_the_off_request_clock(slack, linked, hal, alice, cloud,
                                               django_capture_on_commit_callbacks):
    from django.core.cache import cache

    from apps.common import ticks

    runner, _turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    _lapse(runner)
    cache.delete(slack_status.SWEEP_LOCK)
    job = ticks._JOBS["slack.status_sweep"]                   # canopy-web's off-request clock
    job.last_run = float("-inf")
    assert ticks.run_job(job)
    assert _pings(slack, "went offline while")


def test_an_admin_moves_a_stranded_turn_to_the_cloud(slack, linked, hal, alice, cloud,
                                                     django_capture_on_commit_callbacks):
    RunnerAdmin.objects.create(runner=cloud, user=alice)
    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    _lapse(runner)
    slack_status.sweep(force=True)
    value = _route_button(slack.said("chat.update")[-1])["value"]

    with django_capture_on_commit_callbacks(execute=True):
        click("route_cloud", value)

    turn.refresh_from_db()
    assert turn.status == Turn.LOST                           # the dead box lets go
    from apps.events import activity
    from apps.events.models import Activity

    # ...and analytics hears it ended, once, as lost.
    assert list(Activity.objects.filter(kind=activity.TURN_FINISHED, ref=str(turn.pk))
                .values_list("meta__status", flat=True)) == [Turn.LOST]
    again = Turn.objects.exclude(pk=turn.pk).get(prompt="summarise")
    assert again.pinned_runner == cloud                       # the same ask, on the cloud
    assert claim.claim_next_turn(cloud) == again
    # The thread sees the new attempt, and the old line loses its button.
    assert SlackTurnPost.objects.filter(turn=again).exclude(slack_ts="").exists()
    old = [u for u in slack.said("chat.update") if u["ts"] == SlackTurnPost.objects.get(turn=turn).slack_ts][-1]
    assert "went away before it was done" in old["text"]
    assert not [b for b in old["blocks"] if b["type"] == "actions"]


def test_a_private_conversation_is_not_moved_from_slack(slack, linked, hal, alice, cloud,
                                                        django_capture_on_commit_callbacks):
    """"Run on cloud" on a private conversation would close its turn as lost and then
    have Slack re-ask it, which a private conversation refuses: the turn was lost and
    `/canopy cloud` stopped on the uncaught refusal. Now it is refused up front, and
    nothing changes."""
    RunnerAdmin.objects.create(runner=cloud, user=alice)
    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    _lapse(runner)
    slack_status.sweep(force=True)
    value = _route_button(slack.said("chat.update")[-1])["value"]
    session = turn.chat_session
    session.metadata = {**session.metadata, "runner_requirements": ["sensitive_data"]}
    session.save(update_fields=["metadata"])

    with django_capture_on_commit_callbacks(execute=True):
        resp = click("route_cloud", value)

    assert resp.status_code == 200
    turn.refresh_from_db()
    assert turn.status == Turn.CLAIMED and Turn.objects.count() == 1
    assert "private" in slack.said("chat.postEphemeral")[-1]["text"]
    # `/canopy cloud` says the same for it, and does not stop.
    mention("hal two", ts="1700000300.000100")
    queued = Turn.objects.get(status=Turn.QUEUED)
    queued.chat_session.metadata = {**queued.chat_session.metadata, "runner_requirements": ["sensitive_data"]}
    queued.chat_session.save(update_fields=["metadata"])
    out = command("cloud").json()["text"]
    assert "private" in out
    assert Turn.objects.filter(status=Turn.LOST).count() == 0


def test_a_stranded_turn_is_not_moved_by_a_non_admin(slack, linked, hal, alice, cloud,
                                                     django_capture_on_commit_callbacks):
    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    _lapse(runner)
    slack_status.sweep(force=True)
    click("route_cloud", _route_button(slack.said("chat.update")[-1])["value"])
    turn.refresh_from_db()
    assert turn.status == Turn.CLAIMED and Turn.objects.count() == 1


def test_a_move_leaves_a_runner_that_is_still_there_alone(slack, linked, hal, alice, cloud,
                                                          django_capture_on_commit_callbacks):
    """A stale button pressed after the laptop came back must not kill live work."""
    RunnerAdmin.objects.create(runner=cloud, user=alice)
    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    _lapse(runner)
    slack_status.sweep(force=True)
    value = _route_button(slack.said("chat.update")[-1])["value"]
    _revive(runner)
    click("route_cloud", value)
    turn.refresh_from_db()
    assert turn.status == Turn.CLAIMED and Turn.objects.count() == 1


def test_a_lost_turn_can_be_run_again_on_the_cloud(slack, linked, hal, alice, cloud,
                                                   django_capture_on_commit_callbacks):
    RunnerAdmin.objects.create(runner=cloud, user=alice)
    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    _lapse(runner)
    Turn.objects.filter(pk=turn.pk).update(lease_expires_at=timezone.now() - _dt.timedelta(seconds=1))
    with django_capture_on_commit_callbacks(execute=True):
        claim.sweep_expired_leases()               # what the fleet does 15 min later
    line = slack.said("chat.update")[-1]
    assert "went away before it was done" in line["text"]
    with django_capture_on_commit_callbacks(execute=True):
        click("route_cloud", _route_button(line)["value"])
    again = Turn.objects.exclude(pk=turn.pk).get(prompt="summarise")
    assert again.pinned_runner == cloud


# ---- text the agent writes after its turn closed ---------------------------------
#
# emdash ends a turn when the agent yields to background work, so the ledger relay
# posts what was written up to then; the real answer (after CI, a merge, a deploy)
# arrives only on the transcript stream.

def _yielded(bound, capture, bridged="Waiting on CI — back when it lands."):
    """The Slack turn delivered, bridged its reply so far, then closed on a yield."""
    session, runner, runner_owner = bound
    session.metadata = {**session.metadata, "transcript_sourced": True}
    session.save()
    turn = Turn.objects.get(chat_session=session)
    _reply(turn, {"kind": "assistant", "payload": {"text": bridged}}, capture=capture)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    _stream(runner, runner_owner, session, [
        {"seq": 1, "index": 1000, "kind": "user", "payload": {"text": "run it"}},
        {"seq": 2, "index": 2000, "kind": "assistant", "payload": {"text": bridged}},
    ], capture)
    return session, runner, runner_owner


def test_the_answer_written_after_the_turn_closed_reaches_the_thread(
        bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = _yielded(bound, django_capture_on_commit_callbacks)
    slack.calls.clear()
    done = {"seq": 3, "index": 3000, "kind": "assistant", "payload": {"text": "**Merged** and deployed."}}
    _stream(runner, runner_owner, session, [done], django_capture_on_commit_callbacks)
    _stream(runner, runner_owner, session, [done], django_capture_on_commit_callbacks)      # re-shipped batch
    (post,) = slack.said("chat.postMessage")
    assert post["text"] == "*Merged* and deployed." and post["thread_ts"] == "1700000000.000100"
    assert post["username"] == "Hal"                                                  # as the agent


def test_text_already_bridged_by_the_turn_is_not_posted_again(bound, slack, django_capture_on_commit_callbacks):
    _yielded(bound, django_capture_on_commit_callbacks)
    # The yield's own text arrived on the stream too; only the ledger's copy was posted.
    assert [p["text"] for p in slack.said("chat.postMessage")].count("Waiting on CI — back when it lands.") == 1


def test_a_reply_to_something_typed_in_emdash_reaches_the_thread_but_the_typing_does_not(
        bound, slack, django_capture_on_commit_callbacks):
    """A conversation that lives in a Slack thread
    keeps the thread in step even when someone carries it on from the laptop —
    the agent's replies are posted; what was typed in emdash is not."""
    session, runner, runner_owner = _yielded(bound, django_capture_on_commit_callbacks)
    slack.calls.clear()
    _stream(runner, runner_owner, session, [
        {"seq": 3, "index": 3000, "kind": "user", "payload": {"text": "an aside typed on the laptop"}},
        {"seq": 4, "index": 4000, "kind": "assistant", "payload": {"text": "sure — here's the aside"}},
    ], django_capture_on_commit_callbacks)
    note, reply = slack.said("chat.postMessage")
    assert "replies will keep appearing here" in note["text"]
    assert reply["text"] == "sure — here's the aside" and reply["username"] == "Hal"
    assert not any("an aside typed on the laptop" in p["text"] for p in slack.said("chat.postMessage"))


def test_something_typed_in_emdash_during_the_slack_turn_does_not_hold_back_the_answer(
        bound, slack, django_capture_on_commit_callbacks):
    """The owner adds a screenshot in emdash while the Slack turn is
    running. The turn then yielded to a merge-wait, and the merge, the deploy and
    the summary never reached the thread — the mid-turn note was the latest human
    message, so the guard read the conversation as having moved into emdash."""
    from django.utils import timezone

    session, runner, runner_owner = bound
    session.metadata = {**session.metadata, "transcript_sourced": True}
    session.save()
    turn = Turn.objects.get(chat_session=session)
    _stream(runner, runner_owner, session, [
        {"seq": 1, "index": 1000, "kind": "user", "payload": {"text": "run it"}},
        {"seq": 2, "index": 2000, "kind": "user", "payload": {"text": "here's the screenshot, also fix X"}},
    ], django_capture_on_commit_callbacks)
    _reply(turn, {"kind": "assistant", "payload": {"text": "Waiting on the merge."}},
           capture=django_capture_on_commit_callbacks)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE, finished_at=timezone.now())
    slack.calls.clear()
    _stream(runner, runner_owner, session, [{"seq": 3, "index": 3000, "kind": "assistant",
                                       "payload": {"text": "Merged and deployed."}}],
            django_capture_on_commit_callbacks)
    assert [p["text"] for p in slack.said("chat.postMessage")] == ["Merged and deployed."]


def test_a_reply_to_a_slack_message_with_an_attachment_reaches_the_thread(
        bound, slack, django_capture_on_commit_callbacks):
    """The runner appends "The user attached the following file…" to
    the prompt it types, so the transcript's copy of the person's message is no
    longer the turn's prompt — and every reply after the turn closed was held
    back as if the conversation had moved into emdash. Seen exactly as stored:
    the newline before the note is gone too."""
    session, runner, runner_owner = _yielded(bound, django_capture_on_commit_callbacks)
    slack.calls.clear()
    _stream(runner, runner_owner, session, [
        {"seq": 3, "index": 3000, "kind": "user", "payload": {
            "text": "run itThe user attached the following file. Read it with the Read tool "
                    "before replying:- /Users/x/.canopy/attachments/abc/image.png"}},
        {"seq": 4, "index": 4000, "kind": "assistant", "payload": {"text": "Yes, I can see the map."}},
    ], django_capture_on_commit_callbacks)
    assert [p["text"] for p in slack.said("chat.postMessage")] == ["Yes, I can see the map."]


def test_nothing_is_relayed_this_way_while_a_turn_is_running(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = _yielded(bound, django_capture_on_commit_callbacks)
    Turn.objects.filter(chat_session=session).update(status=Turn.RUNNING)
    slack.calls.clear()
    _stream(runner, runner_owner, session, [{"seq": 3, "index": 3000, "kind": "assistant",
                                       "payload": {"text": "mid-turn text"}}], django_capture_on_commit_callbacks)
    assert not slack.said("chat.postMessage")                    # the ledger relay owns a live turn


# ---- canopy keeps the app's /<agent> commands in step (apps/slack/commands.py) -------


@pytest.fixture
def managed(slack, installation, owner_client, ws):
    installation.app_id = "A_CANOPY"
    installation.save()
    grant_step_up(owner_client)   # handing canopy a Slack token is a secret write
    resp = owner_client.put(f"/api/slack-config/{ws.slug}/config-token", {"refresh_token": "xoxe-pasted"},
                            content_type="application/json")
    assert resp.status_code == 200, resp.content
    return resp.json()


def test_connecting_the_token_rotates_it_and_syncs_enabled_agents(slack, hal, installation, managed):
    rotate = slack.said("tooling.tokens.rotate")[0]
    assert rotate["refresh_token"] == "xoxe-pasted"
    installation.refresh_from_db()
    # The pasted refresh token is spent; the NEW pair is what is kept, encrypted.
    from apps.common.encryption import decrypt_secret as _dec
    assert installation.config_refresh_enc and "xoxe" not in installation.config_refresh_enc
    assert _dec(installation.config_refresh_enc) == "xoxe-refresh-1"
    assert managed["status"] == "synced" and managed["added"] == ["/hal"]
    cmds = _commands(slack)
    assert set(cmds) == {"/canopy", "/standup", "/hal"}
    assert cmds["/hal"]["url"] == "https://canopy.test/canopy/api/slack/commands"
    # Everything else in the manifest is written back untouched (the agent events are added beside it).
    assert slack.manifest["settings"]["event_subscriptions"]["bot_events"][:2] == ["app_mention", "message.im"]
    assert cmds["/standup"]["url"] == "https://elsewhere.example/standup"
    # The app's bot scopes are made to cover what the install asks for — files:read
    # included, or attachments could never download. Takes effect on a re-install.
    from apps.slack.views_auth import BOT_SCOPES
    bot = set(slack.manifest["oauth_config"]["scopes"]["bot"])
    assert set(BOT_SCOPES) <= bot
    assert "files:read" in managed["scopes_added"]
    # And it is declared an agent in the same sync — no button.
    assert slack.manifest["features"]["agent_view"]["agent_description"]
    assert managed["declared"] and installation.agent_declared_at is not None


def test_flipping_the_switch_adds_and_removes_the_command(slack, hal, managed, owner_client):
    off = owner_client.patch("/api/agents/hal/slack", {"slack_enabled": False},
                             content_type="application/json").json()
    assert off == {"slack_enabled": False, "command_status": "synced", "command_detail": "Removed /hal from Slack."}
    assert "/hal" not in _commands(slack) and "/canopy" in _commands(slack)
    on = owner_client.patch("/api/agents/hal/slack", {"slack_enabled": True},
                            content_type="application/json").json()
    assert on["command_detail"] == "Added /hal to Slack." and "/hal" in _commands(slack)


def test_the_commands_say_how_to_include_channel_history(slack, hal, managed):
    """`--history <minutes>` worked in a slash command and no command said so."""
    cmds = _commands(slack)
    assert "--history" in cmds["/hal"]["usage_hint"] and "--history" in cmds["/canopy"]["usage_hint"]


def test_a_managed_command_whose_wording_changed_is_updated_in_place(slack, hal, ws, managed, owner_client):
    """Reconcile used to only add and remove, so a command created before its
    hint changed kept the old wording forever."""
    for cmd in slack.manifest["features"]["slash_commands"]:
        if cmd["command"] == "/hal":
            cmd["usage_hint"] = "<ask>"
    resp = owner_client.post(f"/api/slack-config/{ws.slug}/sync").json()
    assert "--history" in _commands(slack)["/hal"]["usage_hint"]
    assert resp.get("updated") == ["/hal"]
    assert _commands(slack)["/standup"]["url"] == "https://elsewhere.example/standup"   # not ours: untouched


def test_moving_canopys_address_moves_its_commands_and_its_install_callback(
        slack, hal, ws, managed, owner_client, settings):
    """canopy moved from labs.connect.dimagi.com/canopy to canopy.dimagi.com. A
    sync compared command URLs to decide which were its own, so after the move
    it disowned every command it had created: never moved, never removed."""
    old, new = "https://labs.test/canopy", "https://canopy.test"
    for cmd in slack.manifest["features"]["slash_commands"]:
        if cmd["command"] in ("/canopy", "/hal"):
            cmd["url"] = f"{old}/api/slack/commands"
    settings.CANOPY_PUBLIC_BASE_URL, settings.CANOPY_IDENTITY_BASE_URL = new, old

    resp = owner_client.post(f"/api/slack-config/{ws.slug}/sync").json()

    cmds = _commands(slack)
    assert cmds["/hal"]["url"] == cmds["/canopy"]["url"] == f"{new}/api/slack/commands"
    assert set(resp["updated"]) == {"/canopy", "/hal"}
    assert cmds["/standup"]["url"] == "https://elsewhere.example/standup"     # not ours: untouched
    assert f"{new}/auth/slack/callback/" in slack.manifest["oauth_config"]["redirect_urls"]

    # And a command on the old address is still canopy's to remove.
    owner_client.patch("/api/agents/hal/slack", {"slack_enabled": False}, content_type="application/json")
    assert "/hal" not in _commands(slack)


def test_a_sync_moves_the_event_and_interactivity_urls_off_a_former_address(
        slack, hal, ws, managed, owner_client, settings):
    """Once the identity moved too, the old address is known only from
    CANOPY_FORMER_BASE_URLS — and Slack's two webhooks have to move with the
    commands, or every event keeps going to the address canopy left."""
    old, new = "https://labs.test/canopy", "https://canopy.test"
    settings.CANOPY_PUBLIC_BASE_URL = settings.CANOPY_IDENTITY_BASE_URL = new
    settings.CANOPY_FORMER_BASE_URLS = [old]
    for cmd in slack.manifest["features"]["slash_commands"]:
        if cmd["command"] == "/hal":
            cmd["url"] = f"{old}/api/slack/commands"
    slack.manifest.setdefault("settings", {}).update({
        "event_subscriptions": {"request_url": f"{old}/api/slack/events", "bot_events": ["message.im"]},
        "interactivity": {"is_enabled": True, "request_url": f"{old}/api/slack/interactions"},
    })

    resp = owner_client.post(f"/api/slack-config/{ws.slug}/sync").json()

    conf = slack.manifest["settings"]
    assert conf["event_subscriptions"]["request_url"] == f"{new}/api/slack/events"
    assert conf["event_subscriptions"]["bot_events"][0] == "message.im"   # kept (agent events beside it)
    assert conf["interactivity"]["request_url"] == f"{new}/api/slack/interactions"
    assert set(resp["webhooks_moved"]) == {"event_subscriptions", "interactivity"}
    assert _commands(slack)["/hal"]["url"] == f"{new}/api/slack/commands"


def test_a_sync_removes_the_sign_in_callback_on_a_former_address(
        slack, hal, ws, managed, owner_client, settings):
    """The old address redirects every browser page to the new one, so its
    callback is never built again; left on the app it only lets Slack send an
    install where canopy is not. A callback canopy does not own stays."""
    old, new = "https://labs.test/canopy", "https://canopy.test"
    settings.CANOPY_PUBLIC_BASE_URL = settings.CANOPY_IDENTITY_BASE_URL = new
    settings.CANOPY_FORMER_BASE_URLS = [old]
    oauth = slack.manifest.setdefault("oauth_config", {})
    oauth["redirect_urls"] = [f"{old}/auth/slack/callback/", f"{new}/auth/slack/callback/",
                              "https://elsewhere.example/callback"]

    resp = owner_client.post(f"/api/slack-config/{ws.slug}/sync").json()

    assert slack.manifest["oauth_config"]["redirect_urls"] == [
        f"{new}/auth/slack/callback/", "https://elsewhere.example/callback"]
    assert resp["redirects_removed"] == [f"{old}/auth/slack/callback/"]


def test_a_webhook_canopy_does_not_own_is_never_moved(slack, hal, ws, managed, owner_client, settings):
    settings.CANOPY_PUBLIC_BASE_URL = settings.CANOPY_IDENTITY_BASE_URL = "https://canopy.test"
    settings.CANOPY_FORMER_BASE_URLS = ["https://labs.test/canopy"]
    slack.manifest.setdefault("settings", {})["event_subscriptions"] = {
        "request_url": "https://elsewhere.example/events"}
    owner_client.post(f"/api/slack-config/{ws.slug}/sync")
    assert slack.manifest["settings"]["event_subscriptions"]["request_url"] == "https://elsewhere.example/events"


def test_a_command_canopy_does_not_own_is_never_removed(slack, ws, managed, owner_client):
    # `/hal` exists but points somewhere else: not canopy's to remove.
    Agent.objects.create(slug="hal", name="Hal", workspace=ws, slack_enabled=False)
    slack.manifest["features"]["slash_commands"].append(
        {"command": "/hal", "url": "https://elsewhere.example/hal", "description": "someone else's"})
    owner_client.post(f"/api/slack-config/{ws.slug}/sync")
    assert _commands(slack)["/hal"]["url"] == "https://elsewhere.example/hal"


def test_an_expired_config_token_is_rotated_before_use_and_never_reused(slack, hal, installation, managed,
                                                                          owner_client, ws):
    from django.utils import timezone as tz
    installation.refresh_from_db()
    installation.config_expires_at = tz.now()
    installation.save()
    owner_client.post(f"/api/slack-config/{ws.slug}/sync")
    rotations = slack.said("tooling.tokens.rotate")
    assert len(rotations) == 2 and rotations[1]["refresh_token"] == "xoxe-refresh-1"


def test_without_a_config_token_the_switch_still_works_and_says_so(slack, installation, alice, ws, owner_client):
    Agent.objects.create(slug="hal", name="Hal", workspace=ws)
    resp = owner_client.patch("/api/agents/hal/slack", {"slack_enabled": True},
                              content_type="application/json").json()
    assert resp["slack_enabled"] is True and resp["command_status"] == "not_configured"
    assert Agent.objects.get(slug="hal").slack_enabled is True


def test_when_slack_refuses_the_switch_still_flips_and_the_error_is_kept(slack, hal, installation, managed,
                                                                          owner_client):
    slack.fail["apps.manifest.update"] = "invalid_manifest"
    resp = owner_client.patch("/api/agents/hal/slack", {"slack_enabled": False},
                              content_type="application/json").json()
    assert resp["slack_enabled"] is False and resp["command_status"] == "error"
    installation.refresh_from_db()
    assert "invalid_manifest" in installation.commands_sync_error


def test_a_slug_too_long_for_slack_is_reported_not_truncated(slack, installation, managed, ws, owner_client):
    long = "a" * 40
    Agent.objects.create(slug=long, name="Long", workspace=ws)
    resp = owner_client.patch(f"/api/agents/{long}/slack", {"slack_enabled": True},
                              content_type="application/json").json()
    assert "too long" in resp["command_detail"]
    assert not [c for c in _commands(slack) if c.startswith("/aaa")]


def test_only_an_owner_hands_canopy_the_config_token(slack, installation, alice, ws):
    resp = _link_client(alice).put(f"/api/slack-config/{ws.slug}/config-token",
                                   {"refresh_token": "xoxe-x"}, content_type="application/json")
    assert resp.status_code == 403 and not slack.said("tooling.tokens.rotate")


def test_a_browser_hands_canopy_the_config_token_only_after_a_passkey_step_up(
        slack, installation, owner_client, ws):
    installation.app_id = "A_CANOPY"
    installation.save()
    resp = owner_client.put(f"/api/slack-config/{ws.slug}/config-token",
                            {"refresh_token": "xoxe-x"}, content_type="application/json")
    assert resp.status_code == 403 and resp.json()["error"] == "step_up_required"
    assert not slack.said("tooling.tokens.rotate")


def test_the_config_read_never_returns_a_token(slack, installation, managed, alice, ws):
    body = _link_client(alice).get(f"/api/slack-config/{ws.slug}").content.decode()
    assert "xoxe" not in body
    assert '"managed":true' in body.replace(" ", "")


def test_install_records_the_app_id(slack, ws):
    c = _link_client(_owner(ws))
    start = c.get("/auth/slack/install/", {"workspace": ws.slug})
    state = parse_qs(urlparse(start["Location"]).query)["state"][0]
    c.get("/auth/slack/callback/", {"code": "abc", "state": state})
    assert SlackInstallation.objects.get(team_id=TEAM).app_id == "A_CANOPY"


# ---- Slack's OWN working indicator (agent sessions) ------------------------------
#
# The native affordance for "I am doing something": a spinner Slack draws in the
# thread, with a Stop button, driven by agents.sessions.setStatus rather than by
# editing message text. It only renders for an app declared an agent, so every
# call has to degrade to nothing on a deployment where that has not been done.

def _statuses(slack):
    return [p["status"] for p in slack.said("agents.sessions.setStatus")]


def test_the_indicator_follows_the_turn(slack, linked, hal, alice, django_capture_on_commit_callbacks):
    runner = _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal summarise")
    assert _statuses(slack) == ["processing"]          # queued, a live runner has it
    call = slack.said("agents.sessions.setStatus")[-1]
    assert call["channel_id"] == "C1" and call["thread_ts"] == "1700000000.000100"

    with django_capture_on_commit_callbacks(execute=True):
        turn = claim.claim_next_turn(runner)
    assert _statuses(slack)[-1] == "processing"
    with django_capture_on_commit_callbacks(execute=True):
        harness_services.finish_turn(turn, status=Turn.DONE)
    assert _statuses(slack)[-1] == "active"            # the spinner stops when the work does


def test_an_offline_runner_suspends_rather_than_spins(slack, linked, hal, alice):
    _runner("jj-mbp", runner_owner=alice, agent=hal, online=False)
    mention("hal summarise")
    assert _statuses(slack)[-1] == "suspended"


def test_a_runner_dying_mid_turn_stops_the_spinner(slack, linked, hal, alice,
                                                   django_capture_on_commit_callbacks):
    runner, _turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    assert _statuses(slack)[-1] == "processing"
    _lapse(runner)
    slack_status.sweep(force=True)
    assert _statuses(slack)[-1] == "suspended"         # it needs a person, and says so
    _revive(runner)
    slack_status.sweep(force=True)
    assert _statuses(slack)[-1] == "processing"


def test_a_question_suspends_the_session(bound, slack, django_capture_on_commit_callbacks):
    session, runner, runner_owner = bound
    # Mid-turn, so "suspended" can only be the QUESTION talking.
    Turn.objects.filter(chat_session=session).update(status=Turn.RUNNING, claimed_by=runner)
    _report(runner, runner_owner, MENU, django_capture_on_commit_callbacks)
    assert _statuses(slack)[-1] == "suspended"
    _report(runner, runner_owner, None, django_capture_on_commit_callbacks)
    assert _statuses(slack)[-1] == "processing"        # answered at the keyboard; back to work


def test_an_app_that_is_not_an_agent_yet_still_works(slack, linked, hal, alice):
    """Until the app is declared an agent every call is refused. The thread must
    be exactly as good as it was before — the text line is the load-bearing half."""
    slack.fail["agents.sessions.setStatus"] = "feature_disabled"
    _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal summarise")
    assert Turn.objects.count() == 1
    assert "is picking this up on *jj-mbp*" in _line(slack)["text"]


def test_a_slack_stop_press_cancels_the_turn(slack, linked, hal, alice,
                                             django_capture_on_commit_callbacks):
    runner, turn = _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    resp = event({"type": "agent_session_stopped", "channel_id": "C1",
                  "thread_ts": "1700000000.000100", "user": ALICE})
    assert resp.status_code == 200
    turn.refresh_from_db()
    assert turn.events.filter(kind="cancel_requested").exists() or turn.status == Turn.CANCELLED
    # The stop records WHO pressed it, so the line can say so.
    from apps.harness.services import stopped_by
    assert stopped_by(turn) == (alice.get_full_name() or alice.email)


def test_a_slack_stop_of_a_live_turn_does_not_also_interrupt_the_session(
        slack, linked, hal, alice, monkeypatch, django_capture_on_commit_callbacks):
    """The ONE stop (`control.stop_session`): a turn that owns the work is cancelled
    and its bridge interrupts; a second, session-shaped interrupt could land after
    the agent moved on to the next message."""
    from apps.canopy_sessions import control

    interrupts = []
    monkeypatch.setattr(control, "interrupt_session", lambda session: interrupts.append(session) or "sent")
    _claimed(slack, hal, alice, django_capture_on_commit_callbacks)
    event({"type": "agent_session_stopped", "channel_id": "C1",
           "thread_ts": "1700000000.000100", "user": ALICE})
    assert interrupts == []


def test_a_stopped_turn_reads_stopped_by_the_person(slack, linked, hal, alice):
    from apps.harness.services import cancel_turn
    from apps.slack import status

    _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal summarise")
    turn = Turn.objects.get()
    cancel_turn(turn, by="Jonathan Jackson")
    turn.refresh_from_db()
    assert turn.status == Turn.CANCELLED
    text, _ = status.render(turn)
    assert ":octagonal_sign: Stopped by Jonathan Jackson." in text and "Cancelled" not in text


def test_a_stop_without_a_name_still_reads_stopped(slack, linked, hal, alice):
    from apps.harness.services import cancel_turn
    from apps.slack import status

    _runner("jj-mbp", runner_owner=alice, agent=hal)
    mention("hal summarise")
    turn = Turn.objects.get()
    cancel_turn(turn)
    turn.refresh_from_db()
    assert status.render(turn)[0].startswith(":octagonal_sign: Stopped.")


def test_a_stop_for_a_thread_we_do_not_know_is_harmless(slack, linked, hal, alice):
    assert event({"type": "agent_session_stopped", "channel_id": "CZZZ",
                  "thread_ts": "1700009999.000100", "user": ALICE}).status_code == 200


# ---- declaring the app an agent ----------------------------------------------------
#
# The manifest edits that make Slack draw its own indicator. Every sync makes them;
# the owner-only endpoint stays for an operator.


def _declare(owner_client, ws):
    return owner_client.post(f"/api/slack-config/{ws.slug}/declare-agent")


def test_the_sync_makes_the_three_manifest_edits(slack, ws, installation, managed, owner_client):
    assert slack.manifest["features"]["agent_view"]["agent_description"]
    assert "assistant:write" in slack.manifest["oauth_config"]["scopes"]["bot"]
    events = slack.manifest["settings"]["event_subscriptions"]["bot_events"]
    assert {"agent_session_stopped", "agent_session_title_changed", "app_context_changed"} <= set(events)
    assert "app_mention" in events and "message.im" in events    # what was there is kept
    assert "/standup" in {c["command"] for c in slack.manifest["features"]["slash_commands"]}

    installation.refresh_from_db()
    assert installation.agent_declared_at is not None
    body = _declare(owner_client, ws).json()                     # the endpoint finds nothing left to do
    assert body["status"] == "already_declared" and body["changed"] == []


def test_declaring_twice_writes_nothing_the_second_time(slack, ws, installation, managed, owner_client):
    _declare(owner_client, ws)
    writes = len(slack.said("apps.manifest.update"))
    body = _declare(owner_client, ws).json()
    assert body["status"] == "already_declared" and body["changed"] == []
    assert len(slack.said("apps.manifest.update")) == writes     # idempotent


def test_an_app_on_the_older_assistant_view_is_refused(slack, ws, installation, managed, owner_client):
    del slack.manifest["features"]["agent_view"]
    slack.manifest["features"]["assistant_view"] = {"assistant_description": "old"}
    writes = len(slack.said("apps.manifest.update"))
    assert _declare(owner_client, ws).status_code == 422          # one-way switch: a human decides
    assert len(slack.said("apps.manifest.update")) == writes
    # A sync leaves it alone too, and still syncs.
    synced = owner_client.post(f"/api/slack-config/{ws.slug}/sync").json()
    assert synced["status"] == "synced" and synced["declared"] == []
    assert "agent_view" not in slack.manifest["features"]


def test_only_an_owner_may_declare(slack, ws, installation, managed, alice):
    member = _link_client(alice)                                  # a member, not an owner
    writes = len(slack.said("apps.manifest.update"))
    assert member.post(f"/api/slack-config/{ws.slug}/declare-agent").status_code == 403
    assert len(slack.said("apps.manifest.update")) == writes


def test_declaring_without_a_config_token_says_so(slack, ws, installation, owner_client):
    assert _declare(owner_client, ws).status_code == 409           # nothing to edit the app with


# ---- a reply that will NOT reach the conversation above it says so ---------------------

def test_a_confined_reply_says_it_is_a_separate_session(slack, installation, hal):
    """In Slack a confined turn looks exactly like typing into the thread, but it
    runs in its own session on the runner."""
    _read_mode_for_contacts(hal, "Ask Hal")
    mention("hal who owns the budget?")
    assert Turn.objects.get().capability == "ask"
    text = _line(slack)["text"]
    assert "Questions only" in text and "Alice A" in text and "`ask`" in text


def test_a_member_in_full_gets_no_separate_session_note(slack, linked, hal):
    mention("hal summarise")
    assert Turn.objects.get().capability == ""
    assert "Questions only" not in _line(slack)["text"]


# ---- a confined reply in someone else's thread gets a thread of its own ----------------

ROOT = "1700000999.000100"   # FakeSlack's ts for every chat.postMessage


def _read_mode_for_contacts(agent, description="Ask"):
    declare(agent, {"ask": {"description": description}})
    allow(agent, role=roles.READ_ONLY, contact=True)
    editors_run(agent)


def test_a_confined_reply_in_a_members_thread_forks_to_its_own_thread(slack, linked, hal, alice):
    """A colleague's correction on an agent thread that queues behind the owner's
    turn must not be answered in a side session nobody can find. It gets its own
    Slack thread and session, and the original thread links to it."""
    from apps.harness import routing

    _read_mode_for_contacts(hal)
    mention("hal build the bot", ts="1700000000.000100")
    owner_turn = Turn.objects.get()
    owner_turn.status = Turn.RUNNING
    owner_turn.save(update_fields=["status"])
    before = len(slack.said("chat.postMessage"))

    mention("hal discharge is 4+ visits, not weight", user=BOB, ts="1700000050.000100",
            thread_ts="1700000000.000100")

    fork_turn = Turn.objects.exclude(pk=owner_turn.pk).get()
    fork = fork_turn.chat_session
    parent = owner_turn.chat_session
    assert fork.pk != parent.pk and fork_turn.capability == "ask"
    assert fork.created_by_id is None and fork.contact.email == "bob@dimagi.com"
    assert fork.metadata[services.SLACK_THREAD_KEY] == f"slack:{TEAM}:C1:{ROOT}"
    assert fork.metadata[services.FORKED_FROM_SESSION] == str(parent.pk)
    # Its own conversation, so nothing of the owner's holds it.
    assert routing.blocking_turn(fork_turn) is None

    posts = slack.said("chat.postMessage")[before:]
    root = next(p for p in posts if "thread_ts" not in p)
    assert "Bob B" in root["text"] and "a session of their own" in root["text"]
    pointer = next(p for p in posts if p.get("thread_ts") == "1700000000.000100")
    assert "separate thread" in pointer["text"] and "Bob B" in pointer["text"]
    assert any(p.get("thread_ts") == ROOT for p in posts)       # its status line goes to the fork
    # The fork starts with the thread Bob was reading.
    assert "discharge is 4+ visits" in fork_turn.prompt


def test_writing_again_in_the_original_thread_continues_the_same_fork(slack, linked, hal):
    _read_mode_for_contacts(hal)
    mention("hal build the bot", ts="1700000000.000100")
    mention("hal one", user=BOB, ts="1700000050.000100", thread_ts="1700000000.000100")
    mention("hal two", user=BOB, ts="1700000060.000100", thread_ts="1700000000.000100")
    forks = Session.objects.filter(**{f"metadata__{services.FORKED_FROM_KEY}__isnull": False})
    assert forks.count() == 1
    assert Turn.objects.filter(chat_session=forks.get()).count() == 2
    assert any("Sent to *Bob B*'s" in p["text"] and p.get("thread_ts") == "1700000000.000100"
               for p in slack.said("chat.postMessage"))


def test_a_reply_inside_the_fork_continues_it_without_forking_again(slack, linked, hal):
    _read_mode_for_contacts(hal)
    mention("hal build the bot", ts="1700000000.000100")
    mention("hal one", user=BOB, ts="1700000050.000100", thread_ts="1700000000.000100")
    mention("hal and another", user=BOB, ts="1700000070.000100", thread_ts=ROOT)
    assert Session.objects.count() == 2
    fork = Session.objects.get(**{f"metadata__{services.FORKED_FROM_KEY}__isnull": False})
    assert Turn.objects.filter(chat_session=fork).count() == 2


def test_a_member_in_full_still_joins_the_owners_thread(slack, linked, hal, installation, ws):
    bob = a_user("bob@dimagi.com")
    wsvc.ensure_member(ws, bob, WorkspaceMembership.EDITOR)
    SlackUserLink.objects.create(installation=installation, slack_user_id=BOB, user=bob)
    _read_mode_for_contacts(hal)
    mention("hal first")
    mention("hal me too", user=BOB, ts="1700000060.000100", thread_ts="1700000000.000100")
    assert Session.objects.count() == 1


def test_a_contact_starting_their_own_thread_is_not_forked(slack, installation, hal):
    _read_mode_for_contacts(hal)
    mention("hal who owns the budget?", user=BOB)
    mention("hal and the timeline?", user=BOB, ts="1700000060.000100", thread_ts="1700000000.000100")
    assert Session.objects.count() == 1


# ---- `@canopy branch <ask>` splits a thread's conversation into a new thread ---------------

def _say(session, role, text, idx):
    from apps.canopy_sessions.models import Message

    return Message.objects.create(session=session, turn_index=idx, role=role, plaintext=text)


def test_branch_starts_a_new_thread_seeded_with_the_conversation(slack, linked, hal, alice):
    from apps.canopy_sessions.models import Message
    from apps.slack import branch

    mention("hal build the KMC bot", ts="1700000000.000100")
    parent = Session.objects.get()
    _say(parent, Message.ASSISTANT, "Drafted the registry measures.", 10)
    before = len(slack.said("chat.postMessage"))

    mention("branch try the discharge-criteria version", ts="1700000080.000100",
            thread_ts="1700000000.000100")

    child = Session.objects.exclude(pk=parent.pk).get()
    assert child.parent_session_id == parent.pk and child.created_by == alice
    assert child.metadata[services.SLACK_THREAD_KEY] == f"slack:{TEAM}:C1:{ROOT}"
    assert child.metadata[branch.BRANCHED_FROM_KEY] == parent.metadata[services.SLACK_THREAD_KEY]
    turn = Turn.objects.get(chat_session=child)
    assert "Drafted the registry measures." in turn.prompt
    assert turn.prompt.rstrip().endswith("try the discharge-criteria version")
    assert turn.capability == ""                                     # the starter's own branch, full
    posts = slack.said("chat.postMessage")[before:]
    root = next(p for p in posts if "thread_ts" not in p)
    assert "branched a conversation with `hal`" in root["text"]
    pointer = next(p for p in posts if p.get("thread_ts") == "1700000000.000100")
    assert "branched this conversation into" in pointer["text"]
    # The parent got no turn from it.
    assert Turn.objects.filter(chat_session=parent).count() == 1


def test_branching_twice_makes_two_siblings(slack, linked, hal):
    slack.ts_seq = [f"17000010{i:02d}.000100" for i in range(20)]
    mention("hal build it", ts="1700000000.000100")
    mention("branch way one", ts="1700000080.000100", thread_ts="1700000000.000100")
    mention("branch way two", ts="1700000090.000100", thread_ts="1700000000.000100")
    parent = Session.objects.get(parent_session__isnull=True)
    assert Session.objects.filter(parent_session=parent).count() == 2


def test_a_member_outside_the_conversation_may_not_branch(slack, linked, hal, installation, ws):
    bob = a_user("bob@dimagi.com")
    wsvc.ensure_member(ws, bob, WorkspaceMembership.EDITOR)
    SlackUserLink.objects.create(installation=installation, slack_user_id=BOB, user=bob)
    mention("hal build it", ts="1700000000.000100")
    mention("branch my way", user=BOB, ts="1700000080.000100", thread_ts="1700000000.000100")
    assert Session.objects.count() == 1
    (note,) = slack.said("chat.postEphemeral")
    assert "Only people in this conversation" in note["text"]


def test_an_editor_in_the_conversation_may_branch(slack, linked, hal, installation, ws):
    slack.ts_seq = [f"17000010{i:02d}.000100" for i in range(20)]
    bob = a_user("bob@dimagi.com")
    wsvc.ensure_member(ws, bob, WorkspaceMembership.EDITOR)
    SlackUserLink.objects.create(installation=installation, slack_user_id=BOB, user=bob)
    mention("hal build it", ts="1700000000.000100")
    mention("hal and the timeline?", user=BOB, ts="1700000060.000100", thread_ts="1700000000.000100")
    mention("branch my way", user=BOB, ts="1700000080.000100", thread_ts="1700000000.000100")
    parent = Session.objects.get(parent_session__isnull=True)
    child = Session.objects.get(parent_session=parent)
    assert child.created_by == bob


def test_branch_outside_a_thread_says_how_it_works(slack, linked, hal):
    mention("branch something")
    assert not Turn.objects.exists()
    assert "works inside a thread" in slack.said("chat.postEphemeral")[-1]["text"]


def test_branch_seed_keeps_the_first_ask_and_the_end_when_long(hal, ws):
    from apps.canopy_sessions import exports
    from apps.canopy_sessions.models import Message

    s = Session.objects.create(workspace=ws, agent=hal, title="t")
    _say(s, Message.USER, "THE ORIGINAL ASK", 0)
    for i in range(1, 60):
        _say(s, Message.ASSISTANT, f"step {i} " + "x" * 200, i)
    Message.objects.create(session=s, turn_index=99, role=Message.TOOL_RESULT, plaintext="SECRET OUTPUT")
    seed, omitted = exports.build_branch_seed(s, max_chars=2000)
    assert seed.startswith("## You\n\nTHE ORIGINAL ASK") and "step 59" in seed
    assert omitted > 0 and "left out to fit" in seed and len(seed) < 2300
    assert "SECRET OUTPUT" not in seed                               # tool output never seeds


# --- why a Slack sender was a contact (services.identity_reason) -------------


def _identity(turn) -> dict:
    from apps.harness.caller_context import build
    from apps.harness.models import TurnEvent

    ref = turn.origin_ref["slack_identity"]
    assert build(turn)["slack_identity"] == ref
    logged = TurnEvent.objects.filter(turn=turn, kind=services.IDENTITY_EVENT)
    assert [e.payload for e in logged] == [ref]
    return ref


def test_a_guest_contact_says_it_was_a_guest(slack, installation, hal, alice):
    slack.users[ALICE]["is_restricted"] = True
    mention("hal hello")
    why = _identity(Turn.objects.get())
    assert why["reason"] == services.GUEST and why["is_guest"] is True
    assert why["profile_email"] == "alice@dimagi.com"
    assert "guest" in why["detail"]


def test_an_unverified_account_email_names_the_near_miss(slack, installation, hal, ws):
    claimant = a_user("alice@dimagi.com")
    wsvc.ensure_member(ws, claimant, WorkspaceMembership.EDITOR)
    mention("hal hello")
    why = _identity(Turn.objects.get())
    assert why["reason"] == services.NO_VERIFIED_ACCOUNT
    assert why["account_email_unverified"] == claimant.pk


def _unlinked_notes(slack) -> list[dict]:
    return [c for c in slack.said("chat.postEphemeral") if "doesn't know your Slack account" in c["text"]]


def test_an_unlinked_colleague_is_told_once_ever_and_the_fix_it_names_works(slack, installation, hal, ws):
    mention("hal hello")
    _is_contact_turn(Turn.objects.get())
    (note,) = _unlinked_notes(slack)
    assert note["user"] == ALICE and "alice@dimagi.com" in note["text"] and "`/canopy link`" in note["text"]
    # Not again: another message, the slash command, or after the Slack was reconnected.
    mention("hal again", ts="1700000100.000100")
    command("hal and again")
    team, bot = installation.team_id, installation.bot_user_id
    installation.delete()
    fresh = SlackInstallation(team_id=team, team_name="Dimagi", bot_user_id=bot)
    fresh.bot_token = "xoxb-test"
    fresh.save()
    fresh.links.create(workspace=ws)
    mention("hal once more", ts="1700000200.000100")
    assert len(_unlinked_notes(slack)) == 1

    # What it says to do: sign in with that address, then `/canopy link`.
    user = a_user("alice@dimagi.com")
    wsvc.ensure_member(ws, user, WorkspaceMembership.EDITOR)
    c = Client()
    c.force_login(user)
    url = urlparse(command("link").json()["text"].split()[-1])
    assert c.get(f"/auth/slack/link/?{url.query}").status_code == 200
    mention("hal me now", ts="1700000300.000100")
    assert Turn.objects.order_by("created_at").last().enqueued_by == user


def test_one_person_in_two_slacks_is_told_once(slack, installation, hal):
    from apps.slack.models import SlackUnlinkedNote

    mention("hal hello")
    SlackUnlinkedNote.objects.update(team_id="T_OTHER", slack_user_id="U_OTHER")
    mention("hal hello", ts="1700000100.000100")
    assert len(_unlinked_notes(slack)) == 1


def test_a_member_a_guest_and_a_non_member_account_are_not_told(slack, installation, hal, alice):
    mention("hal hello")                                             # matched: a member
    SlackUserLink.objects.all().delete()
    slack.users[ALICE]["is_restricted"] = True
    mention("hal hello", ts="1700000100.000100")                     # a guest
    slack.users[ALICE]["is_restricted"] = False
    WorkspaceMembership.objects.filter(user=alice).delete()
    mention("hal hello", ts="1700000200.000100")                     # known, but not in this workspace
    assert Turn.objects.filter(initiator_kind="contact").count() == 2
    assert not _unlinked_notes(slack)


def test_another_slack_team_is_named(slack, installation, hal, alice):
    slack.users[ALICE]["team_id"] = "T_PARTNER"
    mention("hal hello")
    why = _identity(Turn.objects.get())
    assert (why["reason"], why["slack_team"]) == (services.OTHER_TEAM, "T_PARTNER")


def test_a_linked_user_outside_the_workspace_is_named(slack, installation, hal):
    outsider = a_user("outsider@dimagi.com")
    SlackUserLink.objects.create(installation=installation, slack_user_id=ALICE, user=outsider)
    mention("hal do it")
    why = _identity(Turn.objects.get())
    assert (why["reason"], why["account"]) == (services.LINKED_NOT_MEMBER, outsider.pk)


def test_a_member_carries_no_identity_note(slack, installation, hal, alice):
    from apps.harness.caller_context import build

    mention("hal hello")
    turn = Turn.objects.get()
    assert "slack_identity" not in (turn.origin_ref or {})
    assert build(turn)["slack_identity"] is None


# --- a sub-workspace member named by the agent's access list -----------------
# An agent in `dimagi` whose list says "everyone in dimagi or any workspace below it":
# a member of `connect` (below dimagi, not in it) is one of its people and speaks as
# herself, as on the web — not as an unknown contact the same list then refuses.


def _below_member(ws, installation):
    from allauth.account.models import EmailAddress

    child = a_workspace("child-ws", parent=ws)
    user = a_user("alice@dimagi.com")
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    wsvc.ensure_member(child, user, WorkspaceMembership.EDITOR)
    return child, user


def _line_below(agent, *, include_below: bool):
    from apps.agents.models import AgentGrant

    return AgentGrant.objects.create(
        agent=agent, kind=AgentGrant.WORKSPACE, subject_workspace_id=agent.workspace_id,
        include_below=include_below, role=roles.EDITOR,
        subject_key=AgentGrant.key_of(AgentGrant.WORKSPACE, subject_workspace=agent.workspace_id,
                                      include_below=include_below),
        verified=False)


def test_a_sub_workspace_member_named_by_an_include_below_line_speaks_as_herself(slack, installation, ws):
    agent = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, slack_enabled=True)
    _line_below(agent, include_below=True)
    _child, user = _below_member(ws, installation)
    assert not wsvc.is_member(user, ws.slug)

    mention("trellis why can't I see ace?")
    turn = Turn.objects.get()
    assert turn.enqueued_by == user
    assert turn.initiator_kind == "user" and turn.initiator_user == user
    assert turn.chat_session.created_by == user and turn.chat_session.contact is None
    assert "slack_identity" not in (turn.origin_ref or {})


def test_a_sub_workspace_member_stays_a_contact_without_a_line_reaching_below(slack, installation, ws):
    agent = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, slack_enabled=True)
    _line_below(agent, include_below=False)
    _child, user = _below_member(ws, installation)

    mention("trellis hello")
    turn = Turn.objects.get()
    _is_contact_turn(turn)
    assert _identity(turn)["reason"] == services.MATCHED_NOT_MEMBER


def test_a_host_site_line_alone_does_not_make_a_sub_workspace_member_a_principal(slack, installation, ws):
    from apps.agents.models import AgentGrant

    agent = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, slack_enabled=True)
    AgentGrant.objects.create(
        agent=agent, kind=AgentGrant.WORKSPACE, subject_workspace_id=ws.slug, include_below=True,
        capability="canopy",
        subject_key=AgentGrant.key_of(AgentGrant.WORKSPACE, subject_workspace=ws.slug,
                                      include_below=True, site="canopy"),
        verified=False)
    _below_member(ws, installation)

    mention("trellis hello")
    _is_contact_turn(Turn.objects.get())
