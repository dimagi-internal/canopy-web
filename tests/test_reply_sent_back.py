"""A reply a turn-end check (a Stop hook) sent back is marked, so the chat can fold it.

Claude Code writes the check's words as a user record right after the reply. That record is
harness output and is dropped (`transcript_noise`), so without the mark nothing says why two
nearly identical reports stand one after the other. What the chat does with the mark is
`frontend/packages/canopy-ui/src/chat/sentBack.test.tsx`.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions import transcript_ingest
from apps.canopy_sessions.models import Message, RunnerBinding, Session
from apps.harness.models import Runner
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.sensitive import world

pytestmark = pytest.mark.django_db

w = built_once(world)

FEEDBACK = "Stop hook feedback:\nBefore this reply goes out:\n- put the link there."
SAID = {"index": 0, "role": "user", "text": "export the garden data"}
FIRST = {"index": 64, "role": "assistant", "text": "It is in the folder.", "content": {"usage": {"context_tokens": 9}}}
CHECK = {"index": 192, "role": "user", "text": FEEDBACK, "content": {"record": {"meta": True}}}
SECOND = {"index": 448, "role": "assistant", "text": "It is at https://example.com/garden."}


def _session():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    return Session.objects.create(workspace=ws, origin=Session.ORIGIN_RUNNER, title="s")


def _marked(session):
    return [m.turn_index for m in Message.objects.filter(session=session) if "sent_back" in m.content]


def test_the_reply_before_the_check_is_marked_and_nothing_is_lost():
    s = _session()
    transcript_ingest.persist_transcript_rows(s, [SAID, FIRST, CHECK, SECOND])
    assert _marked(s) == [64]
    kept = Message.objects.filter(session=s).order_by("turn_index")
    assert [m.plaintext for m in kept] == [SAID["text"], FIRST["text"], SECOND["text"]]
    assert kept[1].content["usage"] == {"context_tokens": 9}
    assert kept[1].content["sent_back"] == CHECK["index"]


def test_it_is_marked_when_the_check_arrives_in_a_later_batch_and_once_only():
    s = _session()
    transcript_ingest.record_transcript(s, [SAID, FIRST])
    assert _marked(s) == []
    first = transcript_ingest.record_transcript(s, [CHECK])
    assert _marked(s) == [64]
    assert first.sent_back == {str(Message.objects.get(session=s, turn_index=64).pk): CHECK["index"]}
    assert transcript_ingest.record_transcript(s, [CHECK, SECOND]).sent_back == {}


@pytest.mark.parametrize("before", [
    {"index": 64, "role": "user", "text": "one more thing"},
    {"index": 64, "role": "tool_result", "text": "ok", "content": {"tool_use_id": "t1", "is_error": False}},
    {"index": 64, "role": "assistant", "text": "Not logged in", "content": {"api_error": "api_error"}},
])
def test_only_a_reply_directly_before_the_check_is_marked(before):
    s = _session()
    transcript_ingest.persist_transcript_rows(s, [{"index": 0, "role": "assistant", "text": "hi"}, before, CHECK])
    assert _marked(s) == []


def test_other_harness_output_and_a_person_quoting_a_check_mark_nothing():
    s = _session()
    transcript_ingest.persist_transcript_rows(s, [
        FIRST, {"index": 128, "role": "user", "text": "<system-reminder>\nremember"},
        {"index": 192, "role": "user", "text": "what is 'Stop hook feedback:'?"}, SECOND])
    assert _marked(s) == []


@pytest.mark.parametrize("record", [None, {}, {"turn_origin": "human", "prompt_source": "sdk"}])
def test_a_line_not_shown_to_be_the_harnesss_own_marks_nothing(record):
    s = _session()
    typed = {**CHECK, "content": {} if record is None else {"record": record}}
    transcript_ingest.persist_transcript_rows(s, [SAID, FIRST, typed, SECOND])
    assert _marked(s) == []


@pytest.mark.parametrize("claimed", [True, "yes", 5, None, {"a": 1}])
def test_a_mark_a_runner_ships_is_ignored(claimed):
    s = _session()
    first = {**FIRST, "content": {"sent_back": claimed}}
    transcript_ingest.persist_transcript_rows(s, [SAID, first])
    assert _marked(s) == []
    transcript_ingest.persist_transcript_rows(s, [CHECK, {**SECOND, "content": {"sent_back": claimed}}])
    assert Message.objects.get(session=s, turn_index=64).content["sent_back"] == CHECK["index"]
    assert _marked(s) == [64]


def test_a_check_that_arrives_before_its_reply_ends_on_that_reply():
    """Its reply is shipped later with the history: the older reply loses the mark."""
    s = _session()
    older = {"index": 32, "role": "assistant", "text": "Looking."}
    transcript_ingest.persist_transcript_rows(s, [SAID, older, CHECK])
    transcript_ingest.persist_transcript_rows(s, [SAID, older, FIRST, CHECK, SECOND])
    assert _marked(s) == [64]


def test_a_sensitive_conversation_keeps_the_mark_and_no_words(w):
    transcript_ingest.persist_transcript_rows(w["hot"], [SAID, FIRST, CHECK])
    row = Message.objects.get(session=w["hot"], turn_index=64)
    assert row.content["sent_back"] == CHECK["index"]
    assert row.plaintext == "" and "folder" not in str(row.content)


def test_someone_watching_is_told_after_the_reply_they_were_shown(monkeypatch):
    s = _session()
    runner = Runner.objects.create(name="laptop", workspace=s.workspace, location=Runner.LOCAL, status=Runner.ONLINE,
                                   owner=s.workspace.created_by, last_heartbeat_at=timezone.now())
    RunnerBinding.objects.create(session=s, runner=runner, session_key="echo-1", stream_desired=True)
    published = []
    monkeypatch.setattr("apps.realtime.groups.publish", lambda _g, m: published.append(m.get("event") or {}))
    c = Client()
    c.force_login(s.workspace.created_by)
    c.post(f"/api/harness/runners/{runner.id}/session-stream", content_type="application/json", data={
        "session_id": str(s.id),
        "events": [{"kind": r["role"], "seq": r["index"], "index": r["index"], "payload": {**r.get("content", {}), "text": r["text"]}}
                   for r in (FIRST, CHECK)]})
    from apps.canopy_sessions import stream_map

    assert [e["kind"] for e in published] == ["assistant", "sent_back"]
    assert published[1]["message_id"] == published[0]["message_id"]
    assert stream_map.turn_event_to_frames(published[1], lambda _o: published[1]["message_id"]) == [
        {"event": "chat.sent_back", "data": {"message_id": published[0]["message_id"], "check": CHECK["index"]}}]
