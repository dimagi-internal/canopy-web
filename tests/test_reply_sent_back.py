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


def _check(index, words):
    """A check's record as Claude Code 2.1.358 writes it: one for each Stop hook that refused, also when several did."""
    return {"index": index, "role": "user", "text": f"Stop hook feedback:\n{words}", "content": {"record": {"meta": True}}}


def _by(session, turn_index=64):
    return Message.objects.get(session=session, turn_index=turn_index).content.get("sent_back_by")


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
    assert first.sent_back == {str(Message.objects.get(session=s, turn_index=64).pk): {"check": CHECK["index"]}}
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


# ── which check it was ───────────────────────────────────────────────────────

OPEN_PR = "[canopy-check: open-pr] canopy open_pr_guard: this session opened a PR that is still open:\n  - o/r#7"
REPLY = "[canopy-check: reply-no-link reply-own-call] Before this reply goes out:\n- put the link there."
COMMAND = 'python3 "$CLAUDE_PROJECT_DIR/hooks/gdoc_gate.py" check'


@pytest.mark.parametrize(("words", "codes"), [
    (OPEN_PR, ["open-pr"]),
    (REPLY, ["reply-no-link", "reply-own-call"]),
    # A hook that answers with exit code 2, and a prompt hook: Claude Code puts the command, or the whole prompt, first.
    (f"[{COMMAND}]: [canopy-check: gdoc] BLOCKED: you are handing over 1 link", ["gdoc"]),
    ("[[canopy-check: decide]\nJudge the message [as JSON]. $ARGUMENTS]: You handed back a call.", ["decide"]),
    # No code: an older canopy, another plugin, an agent's own hook.
    ("Before this reply goes out:\n- put the link there.", None),
    (f"[{COMMAND}]: BLOCKED: you are handing over 1 link", None),
    # A quoted code is the reply's words, wherever it stands.
    ('You end on "[canopy-check: open-pr] done". Say what is open.', None),
    ("Your reply:\n[canopy-check: open-pr] done", None),
    (f"[{COMMAND}]: you wrote [canopy-check: open-pr] there", None),
    (OPEN_PR + "\n[canopy-check: closeout] said the reply", ["open-pr"]),
    # Nothing but codes of the one shape.
    ("[canopy-check: Priya] x", None),
    ("[canopy-check: the-rota-of-priya-and-the-garden-shed] x", None),
    ("[canopy-check: open_pr] x", None),
    ("[canopy-check: open-pr, closeout] x", None),
    ("[canopy-check: open-pr\ncloseout] x", None),
    ("[canopy-check: ] x", None),
    ("[canopy-check: 7] x", None),
    ("[canopy-check: " + " ".join(f"c{i}" for i in range(13)) + "] x", None),
    ("[canopy-check: open-pr]x", None),
    # Only canopy's own codes are kept: words put in that shape (a hook quoting a reply first) say just that it was another check.
    ("[canopy-check: priya-is-ill so-she-stays-home] x", ["other"]),
    ("[canopy-check: open-pr priya-is-ill] x", ["open-pr", "other"]),
])
def test_the_mark_says_which_check_it_was_and_only_that(words, codes):
    s = _session()
    transcript_ingest.persist_transcript_rows(s, [SAID, FIRST, _check(192, words), SECOND])
    content = Message.objects.get(session=s, turn_index=64).content
    want = {"usage": {"context_tokens": 9}, "sent_back": 192, **({"sent_back_by": {"192": codes}} if codes else {})}
    assert content == want


def test_two_checks_of_one_reply_are_both_named_in_one_batch_or_two():
    s = _session()
    transcript_ingest.record_transcript(s, [SAID, FIRST, _check(192, OPEN_PR), _check(256, REPLY), SECOND])
    both = {"192": ["open-pr"], "256": ["reply-no-link", "reply-own-call"]}
    assert _by(s) == both
    s2 = Session.objects.create(workspace=s.workspace, origin=Session.ORIGIN_RUNNER, title="later")
    transcript_ingest.record_transcript(s2, [SAID, FIRST, _check(192, OPEN_PR)])
    pk = str(Message.objects.get(session=s2, turn_index=64).pk)
    assert transcript_ingest.record_transcript(s2, [_check(256, REPLY)]).sent_back == {pk: {"check": 192, "by": both}}
    assert _by(s2) == both
    assert transcript_ingest.record_transcript(s2, [SAID, FIRST, _check(192, OPEN_PR), _check(256, REPLY)]).sent_back == {}
    assert Message.objects.get(session=s2, turn_index=64).content["sent_back"] == 192


def test_a_check_with_no_code_beside_one_with_a_code():
    s = _session()
    transcript_ingest.persist_transcript_rows(s, [SAID, FIRST, CHECK, _check(256, OPEN_PR)])
    assert _by(s) == {"256": ["open-pr"]}
    assert Message.objects.get(session=s, turn_index=64).content["sent_back"] == CHECK["index"]


def test_checks_that_arrive_before_their_reply_take_their_codes_with_them():
    """The second reply's check lands on the first reply until the second is there, beside the first one's own."""
    s = _session()
    first, second = _check(192, OPEN_PR), _check(512, REPLY)
    transcript_ingest.persist_transcript_rows(s, [SAID, FIRST, first, second])
    transcript_ingest.persist_transcript_rows(s, [SAID, FIRST, first, SECOND, second])
    assert _by(s) == {"192": ["open-pr"]}
    assert _by(s, 448) == {"512": ["reply-no-link", "reply-own-call"]}
    assert Message.objects.get(session=s, turn_index=448).content["sent_back"] == 512


def test_the_first_check_leaving_a_reply_leaves_the_others_mark():
    s = _session()
    older = {"index": 32, "role": "assistant", "text": "Looking."}
    checks = [_check(192, OPEN_PR), _check(256, REPLY)]
    transcript_ingest.persist_transcript_rows(s, [SAID, older, *checks])
    transcript_ingest.persist_transcript_rows(s, [FIRST, checks[0]])
    assert _by(s, 32) == {"256": ["reply-no-link", "reply-own-call"]}
    transcript_ingest.persist_transcript_rows(s, [checks[1]])
    assert _marked(s) == [64] and _by(s, 32) is None
    assert _by(s) == {"192": ["open-pr"], "256": ["reply-no-link", "reply-own-call"]}


def test_a_mark_stored_before_codes_existed_gets_its_code_from_a_re_ship():
    s = _session()
    transcript_ingest.persist_transcript_rows(s, [SAID, FIRST, CHECK])
    assert _by(s) is None
    transcript_ingest.persist_transcript_rows(s, [SAID, FIRST, _check(CHECK["index"], OPEN_PR)])
    assert _by(s) == {"192": ["open-pr"]}


def test_a_code_a_runner_or_a_person_ships_is_ignored():
    s = _session()
    typed = {**_check(192, OPEN_PR), "content": {"record": {"turn_origin": "human"}}}
    transcript_ingest.persist_transcript_rows(
        s, [SAID, {**FIRST, "content": {"sent_back_by": {"192": ["open-pr"]}}}, typed])
    assert Message.objects.get(session=s, turn_index=64).content == {}


def test_a_sensitive_conversation_does_not_say_which_check(w):
    """A code says something about words canopy-web cannot read ("it asks for a decision", "it came by email")."""
    transcript_ingest.persist_transcript_rows(w["hot"], [SAID, FIRST, _check(192, REPLY)])
    content = Message.objects.get(session=w["hot"], turn_index=64).content
    assert content["sent_back"] == 192 and "reply-" not in str(content) and "sent_back_by" not in content


def test_the_code_is_served_to_who_reads_the_session_and_to_who_watches_it(monkeypatch):
    from apps.canopy_sessions import agui, stream_map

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
                   for r in (FIRST, _check(192, OPEN_PR))]})
    rows = c.get(f"/api/canopy-sessions/{s.id}/messages?before=1000").json()["messages"]
    assert [m["content"] for m in rows] == [{"usage": {"context_tokens": 9}, "sent_back": 192, "sent_back_by": {"192": ["open-pr"]}}]
    frame, = stream_map.turn_event_to_frames(published[1], lambda _o: rows[0]["id"])
    data = {"message_id": rows[0]["id"], "check": 192, "by": {"192": ["open-pr"]}}
    assert frame == {"event": "chat.sent_back", "data": data}
    assert [agui.encode(e)["value"] for e in agui.project(frame, thread_id="t")] == [data]
