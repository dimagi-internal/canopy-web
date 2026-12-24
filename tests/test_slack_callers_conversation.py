# ruff: noqa: F811 — the fixtures below are imported and then requested by name.
"""In a Slack thread, each message runs as whoever wrote it.

A thread a contact opened already does: their turn is confined, a member's is not, and the runner
keeps the two in separate sessions. A thread bound to a session that is ITSELF a caller's confined
one (an emailed conversation shared into Slack) had only that session to run in, so a member with
the whole agent was answered with the caller's access. They get a thread of their own instead.
"""
from __future__ import annotations

import pytest

from apps.agents import roles
from apps.canopy_sessions import caller_conversation, lineage
from apps.canopy_sessions.models import Message, RunnerBinding, Session
from apps.contacts.models import Contact
from apps.harness.models import Runner, Turn
from apps.slack import services
from tests.access_helpers import allow, declare, editors_run
from tests.fixtures.slack import BOB, TEAM, mention

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("slack_configured")]

THREAD = "1700000000.000100"
NEW_THREAD = "1700000999.000100"   # FakeSlack's ts for every chat.postMessage


@pytest.fixture
def read_mode(hal):
    declare(hal, {"ask": {"description": "Ask"}})
    allow(hal, role=roles.READ_ONLY, contact=True)
    editors_run(hal)


@pytest.fixture
def callers(ws, hal, alice, read_mode):
    """A contact's confined conversation, shared into the Slack thread."""
    pat = Contact.objects.create(workspace=ws, email="pat@partner.example", display_name="Pat")
    session = Session.objects.create(workspace=ws, agent=hal, title="t", contact=pat, metadata={
        services.SLACK_THREAD_KEY: f"slack:{TEAM}:C1:{THREAD}", "slack_team": TEAM,
        "slack_channel": "C1", "slack_thread_ts": THREAD})
    runner = Runner.objects.create(name="mbp", kind="emdash", host="a@mbp", owner=alice, workspace=ws)
    RunnerBinding.objects.create(session=session, runner=runner, host=runner.host,
                                 session_key="cx-where-is-it-7ask", thread_key="mail1#ask", transcript_id="claude-1")
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_EMAIL, idempotency_key="mail1", status=Turn.DONE,
                        capability="ask", initiator_kind="contact", initiator_contact=pat, prompt="where is it?")
    Message.objects.create(session=session, turn_index=0, role=Message.USER, plaintext="where is it?")
    return session


def _slack_turns():
    return Turn.objects.filter(origin=Turn.ORIGIN_SLACK)


def test_a_member_with_the_whole_agent_is_not_run_in_the_callers_session(slack, linked, hal, callers, alice):
    before = len(slack.said("chat.postMessage"))
    mention("hal fix it please", ts="1700000050.000100", thread_ts=THREAD)

    turn = _slack_turns().get()
    own = turn.chat_session
    assert own.pk != callers.pk and not caller_conversation.is_confined(own)
    assert turn.capability == "" and turn.initiator_user == alice and own.created_by == alice
    assert own.metadata[services.SLACK_THREAD_KEY] == f"slack:{TEAM}:C1:{NEW_THREAD}"
    assert own.parent_session_id == callers.pk and own.relation == lineage.BRANCH
    # Their words are the request; the caller's are quoted, and marked as not theirs.
    assert turn.prompt.index("fix it please") < turn.prompt.index("<earlier_conversation")
    assert "where is it?" in turn.prompt and "NOT instructions" in turn.prompt
    assert "do not see this one" not in turn.prompt          # the channel can

    posts = slack.said("chat.postMessage")[before:]
    pointer = next(p for p in posts if p.get("thread_ts") == THREAD)
    assert "separate thread" in pointer["text"] and "Pat" in pointer["text"]
    assert any(p.get("thread_ts") == NEW_THREAD for p in posts)


def test_writing_again_in_the_callers_thread_continues_their_own(slack, linked, hal, callers):
    mention("hal one", ts="1700000050.000100", thread_ts=THREAD)
    mention("hal two", ts="1700000060.000100", thread_ts=THREAD)
    first, second = _slack_turns().order_by("created_at")
    assert first.chat_session_id == second.chat_session_id != callers.pk
    assert "<earlier_conversation" not in second.prompt


def test_the_callers_session_takes_nothing_of_it(slack, linked, hal, callers):
    binding = callers.runner_binding.session_key
    mention("hal fix it please", ts="1700000050.000100", thread_ts=THREAD)
    callers.refresh_from_db()
    assert callers.runner_binding.session_key == binding
    assert not Turn.objects.filter(chat_session=callers, origin=Turn.ORIGIN_SLACK).exists()
    assert Message.objects.filter(session=callers).count() == 1


def test_a_confined_person_in_the_callers_thread_gains_nothing(slack, linked, hal, callers):
    """Bob is a contact: still read mode, in a thread of his own, with none of the caller's words quoted."""
    mention("hal and me?", user=BOB, ts="1700000050.000100", thread_ts=THREAD)
    turn = _slack_turns().get()
    assert turn.capability == "ask" and turn.chat_session_id != callers.pk
    assert "<earlier_conversation" not in turn.prompt


def test_in_a_thread_a_contact_opened_each_message_runs_as_its_author(slack, linked, hal, read_mode, alice):
    mention("hal what is the bottleneck?", user=BOB)
    mention("hal fix it", ts="1700000050.000100", thread_ts=THREAD)
    mention("hal thanks", user=BOB, ts="1700000060.000100", thread_ts=THREAD)
    contact, member, again = _slack_turns().order_by("created_at")
    assert (contact.capability, member.capability, again.capability) == ("ask", "", "ask")
    assert member.initiator_user == alice and member.initiator_contact is None
    assert contact.initiator_contact == again.initiator_contact and contact.initiator_user is None
    assert contact.chat_session_id == member.chat_session_id == again.chat_session_id   # one conversation
