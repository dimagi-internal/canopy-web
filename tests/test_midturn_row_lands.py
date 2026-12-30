"""A message delivered mid-turn is in the chat once, as its sender wrote it.

The cloud runner opens such a message with a line naming the sender (`_rider_prompt`).
Matched with that line on, the transcript's row never found its send: the chat showed
the row, preamble and all, AND the send still waiting as "delivered into the current
turn". The prompts here come from the runner's own function, so its wording and the
server's `authorship._RIDER_NOTE` cannot drift apart.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.canopy_sessions import authorship, send, stream_map, transcript_ingest, transcript_read
from apps.canopy_sessions import services as chat
from apps.canopy_sessions.models import Message
from apps.harness.models import Turn
from apps.slack import relay
from apps.workspaces.models import Workspace, WorkspaceMembership

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def delivered():
    """(prompt, name, email) -> the text the cloud runner steers into the turn."""
    name = "cloud_runner_rider_prompt"
    spec = importlib.util.spec_from_file_location(name, ROOT / "runner/ec2/cloud_runner.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    yield lambda prompt, who="Jo Ann", email="jo@example.org": module._rider_prompt(
        {"prompt": prompt, "initiator": {"user": {"name": who, "email": email}}})
    sys.modules.pop(name, None)


@pytest.fixture
def busy(db):
    """A conversation, its owner, and a way to send a message that rides its running turn."""
    owner = User.objects.create_user("jo", "jo@example.org", "pw", first_name="Jo")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    session = chat.create_session(workspace=ws, created_by=owner)
    session.metadata = {**(session.metadata or {}), chat.TRANSCRIPT_SOURCED: True}
    session.save(update_fields=["metadata"])
    _m, host = send.send_message(session=session, text="make the deck", user=owner, client_id="c0")
    Turn.objects.filter(pk=host.pk).update(status=Turn.RUNNING, claimed_at=timezone.now())
    transcript_ingest.persist_transcript_rows(session, [{"index": 0, "role": "user", "text": "make the deck"}])

    def ride(text, client_id):
        _m, turn = send.send_message(session=session, text=text, user=owner, client_id=client_id)
        Turn.objects.filter(pk=turn.pk).update(
            status=Turn.RUNNING, claimed_at=timezone.now(), rides_turn=host)
        return turn

    return owner, session, ride


def test_the_row_takes_the_place_of_the_waiting_send(busy, delivered):
    owner, session, ride = busy
    turn = ride("use the\nother deck", "c1")
    assert [q["state"] for q in send.queued_messages(session)] == ["midturn"]

    text = delivered("use the\nother deck")
    transcript_ingest.persist_transcript_rows(
        session, [{"index": 64, "role": "user", "text": text, "content": {"text": text}}])

    row = Message.objects.get(session=session, turn_index=64)
    assert row.plaintext == "use the\nother deck"
    assert "[canopy]" not in str(row.content)
    assert row.source_turn_id == turn.pk
    assert row.author["user_id"] == owner.pk
    assert row.content["client_id"] == "c1"
    assert send.queued_messages(session) == []


def test_two_taken_at_once_each_find_their_own_send(busy, delivered):
    """Claude Code hands over what queued during one tool call as blocks of ONE record."""
    _owner, session, ride = busy
    first, second = ride("skip slide two", "c1"), ride("and add a chart", "c2")
    transcript_ingest.persist_transcript_rows(session, [
        {"index": 64, "role": "user", "text": delivered("skip slide two")},
        {"index": 65, "role": "user", "text": delivered("and add a chart")}])
    assert list(Message.objects.filter(session=session, turn_index__gte=64).order_by("turn_index")
                .values_list("source_turn_id", "plaintext")) == [
        (first.pk, "skip slide two"), (second.pk, "and add a chart")]
    assert send.queued_messages(session) == []


def test_code_that_arrives_late_is_not_shown_as_the_persons_words(busy):
    _owner, session, ride = busy
    note = ("[canopy] Code from before this chat moved computers has arrived: /a is now at /b. "
            "It was not here until now. Nothing else in your folder changed.")
    turn = ride("carry on", "c9")
    transcript_ingest.persist_transcript_rows(session, [{"index": 64, "role": "user", "text": f"carry on\n\n{note}"}])
    row = Message.objects.get(session=session, turn_index=64)
    assert (row.source_turn_id, row.plaintext) == (turn.pk, "carry on")


def test_an_unmatched_row_keeps_the_line_that_names_its_sender(busy, delivered):
    _owner, session, _ride = busy
    text = delivered("from another agent", who="Hal", email="")
    transcript_ingest.persist_transcript_rows(session, [{"index": 64, "role": "user", "text": text}])
    row = Message.objects.get(session=session, turn_index=64)
    assert row.plaintext == text and row.author is None


def test_every_comparison_with_the_prompt_reads_the_words_sent(delivered):
    text = delivered("use the other deck")
    assert authorship.as_sent(text) == "use the other deck"
    assert transcript_read._normalized_prompt(text) == "use the other deck"
    assert relay._asked(text) == "use the other deck"
    quoted = "why did I see: " + text
    assert authorship.without_rider_note(quoted) == quoted


def test_the_note_about_a_file_that_did_not_come_is_not_the_senders(delivered):
    from runner.canopy_runner.canopy_runner import execute  # noqa: PLC0415 — the laptop's own words

    said = "[Image #1] what is wrong?"
    typed = execute.prompt_with_attachments(said, [])
    for text in (delivered(said), typed, " ".join(typed.split())):  # a laptop types it as one line
        assert "No file came" in text
        assert authorship.as_sent(text) == said and authorship.as_shown(text) == said


def test_the_live_frame_reads_as_the_stored_row(delivered):
    def frame(**extra):
        return stream_map.turn_event_to_frames(
            {"kind": "user", "seq": 5, "payload": {"text": delivered("hi"), **extra}}, lambda _s: "m1")[0]["data"]

    assert frame(author={"name": "Jo", "user_id": 1})["plaintext"] == "hi"
    assert frame()["plaintext"] == delivered("hi")
