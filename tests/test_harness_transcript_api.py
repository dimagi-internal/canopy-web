"""Task 2 (run-convergence, canopy side) — HTTP routes for the raw-transcript
store: POST/GET /api/harness/turns/{turn_id}/transcript.

Reuses `turn_or_404` for tenancy exactly as every other turn route does — a
transcript is strictly more sensitive than a turn's status, so it gets no
bespoke gate of its own (that's how the session-turn tenancy leak happened).
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.canopy_sessions.models import Session
from apps.harness import ledger
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import (
    browser_of_owner,
    browser_of_stranger,
    canopy_of_owner,
    owner_signs_up,
    stranger_signs_up,
    user_at,
)
from tests.fixtures.agents import echo_in_workspace
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

owner = built_once(owner_signs_up)
workspace = built_once(canopy_of_owner)
stranger = built_once(stranger_signs_up)
agent = built_once(echo_in_workspace)
owner_client = built_once(browser_of_owner)
stranger_client = built_once(browser_of_stranger)


def _enqueue(client, slug="echo", key="k1"):
    resp = client.post(
        "/api/harness/turns/",
        {"agent_slug": slug, "origin": "manual", "idempotency_key": key, "prompt": "/echo:turn"},
        content_type="application/json",
    )
    assert resp.status_code == 201, resp.content
    return resp.json()["id"]


def _post_lines(client, turn_id, lines, batch_id=None, url_prefix=""):
    body = {"lines": lines}
    if batch_id is not None:
        body["batch_id"] = batch_id
    return client.post(
        f"{url_prefix}/api/harness/turns/{turn_id}/transcript",
        body,
        content_type="application/json",
    )


def _get(client, turn_id, url_prefix=""):
    return client.get(f"{url_prefix}/api/harness/turns/{turn_id}/transcript")


def _body(response) -> bytes:
    """The route streams a StreamingHttpResponse — it has no `.content`, only `.streaming_content`
    (a one-shot iterator of chunks). Tests just concatenate it; there is no
    decoding step because the wire format is plain JSONL bytes, full stop."""
    return b"".join(response.streaming_content)


def test_append_then_read_back_exactly(owner_client, agent):
    turn_id = _enqueue(owner_client)
    lines = ['{"type": "assistant", "text": "hi"}', '{"type": "result"}']

    resp = _post_lines(owner_client, turn_id, lines)
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["line_count"] == 2
    assert body["bytes_raw"] == len("\n".join(lines).encode("utf-8"))
    assert body["truncated"] is False

    read = _get(owner_client, turn_id)
    assert read.status_code == 200
    assert read["Content-Type"] == "application/x-ndjson"
    # Plaintext on the wire: no
    # Content-Encoding, no client-side inflation required — _body(read) IS
    # the transcript, not a compressed blob a caller must know to decode.
    assert "Content-Encoding" not in read
    assert _body(read) == "\n".join(lines).encode("utf-8")


def test_append_accumulates_across_two_requests(owner_client, agent):
    turn_id = _enqueue(owner_client)
    _post_lines(owner_client, turn_id, ['{"a": 1}'])
    _post_lines(owner_client, turn_id, ['{"a": 2}'])

    read = _get(owner_client, turn_id)
    assert _body(read) == b'{"a": 1}\n{"a": 2}'


def test_reading_a_turn_with_no_transcript_is_200_empty_not_404(owner_client, agent):
    turn_id = _enqueue(owner_client)

    resp = _get(owner_client, turn_id)

    assert resp.status_code == 200
    assert _body(resp) == b""


def test_unknown_turn_404s_on_both_routes(owner_client, agent):
    missing = uuid.uuid4()
    assert _post_lines(owner_client, missing, ["x"]).status_code == 404
    assert _get(owner_client, missing).status_code == 404


# --- F4: uniform 404 body, no existence/identity leak -----------------------


def test_stranger_gets_404_not_403_on_both_routes_with_a_uniform_body(owner_client, stranger_client, agent):
    turn_id = _enqueue(owner_client)
    _post_lines(owner_client, turn_id, ["seed line"])

    post_resp = _post_lines(stranger_client, turn_id, ["x"])
    get_resp = _get(stranger_client, turn_id)

    assert post_resp.status_code == 404
    assert get_resp.status_code == 404
    for resp in (post_resp, get_resp):
        body = resp.json()
        # Uniform message — never leaks which agent owns the turn.
        assert body["title"] == "Not Found"
        assert body["detail"] == "turn not found"
        assert "echo" not in body["title"].lower()
        assert "echo" not in (body["detail"] or "").lower()


def test_stranger_gets_404_on_a_session_turn_transcript(owner, stranger_client, workspace):
    """Regression twin of test_harness_session_turn_tenancy.py: a session turn
    derives tenancy from chat_session.workspace, not from agent — the exact
    fall-through the earlier leak exploited. Both transcript routes must gate
    through the same turn_or_404 the session-turn fix lives in."""
    session = Session.objects.create(workspace=workspace, created_by=owner, title="t")
    turn = Turn.objects.create(chat_session=session, prompt="hi")

    assert _post_lines(stranger_client, turn.id, ["x"]).status_code == 404
    assert _get(stranger_client, turn.id).status_code == 404


# --- F1: a workspace-less agent must fail CLOSED, not fall open -------------
#
# The test that lived here built an agent with workspace=None and proved
# _agent_or_404 404s it rather than falling open — handing a stranger the
# agent's full raw `claude -p` output. It is gone with the row it needed:
# Agent.workspace is NOT NULL as of agents/0013, so the ungated state is
# unrepresentable rather than merely refused. See
# tests/test_agent_workspace_not_null.py. The cross-tenant transcript gates
# above and below are unaffected and still the live assertions.


# --- F7: the tenant-prefixed /api/w/{ws}/... form is gated too --------------


def test_tenant_prefixed_form_404s_for_a_member_of_a_different_workspace(owner, agent):
    """The two turn_or_404 branches that only fire when request.workspace_slug
    is pinned (via /api/w/{ws}/...) were previously unexercised by any
    transcript test. A member of workspace B probing an agent-turn that lives
    in workspace A (`agent`/`workspace` fixtures) via B's own tenant-prefixed
    URL must still 404 — pinned-to-B does not imply visibility into A."""
    other = User.objects.create_user("other", "other@dimagi.com", "pw")
    other_ws = Workspace.objects.create(slug="other-ws", display_name="Other", created_by=other)
    WorkspaceMembership.objects.create(user=other, workspace=other_ws, role=WorkspaceMembership.OWNER)
    other_client = Client()
    other_client.force_login(other)

    owner_client = Client()
    owner_client.force_login(owner)
    turn_id = _enqueue(owner_client)

    prefix = "/api/w/other-ws"
    assert _post_lines(other_client, turn_id, ["x"], url_prefix=prefix).status_code == 404
    assert _get(other_client, turn_id, url_prefix=prefix).status_code == 404


def test_oversized_batch_is_422(owner_client, agent):
    turn_id = _enqueue(owner_client)
    # Past our 1MB application-level cap, but comfortably under Django's
    # DATA_UPLOAD_MAX_MEMORY_SIZE ceiling (2.5MB, pinned in settings) — so
    # this must reach the view and get our clean 422, not a raw-body 500.
    huge = "x" * (int(1.5 * 1024 * 1024))

    resp = _post_lines(owner_client, turn_id, [huge])

    assert resp.status_code == 422
    # Nothing was persisted from the rejected batch.
    read = _get(owner_client, turn_id)
    assert _body(read) == b""


def test_append_to_a_terminal_turn_still_succeeds(owner_client, agent):
    """A runner may flush its last batch after finishing — appending to a
    DONE turn must not be blocked."""
    turn_id = _enqueue(owner_client)
    turn = Turn.objects.get(pk=turn_id)
    turn.status = Turn.DONE
    turn.save(update_fields=["status"])

    resp = _post_lines(owner_client, turn_id, ['{"type": "result"}'])

    assert resp.status_code == 200, resp.content
    read = _get(owner_client, turn_id)
    assert _body(read) == b'{"type": "result"}'


# --- F2: a per-turn ceiling never fails a live turn --------------------------


def test_crossing_the_per_turn_ceiling_still_200s_and_reports_truncated(owner_client, agent, monkeypatch):
    """The whole point of F2: a turn that's still executing must not 4xx just
    because its retained transcript got long. Monkeypatches the real 100MB
    ceiling down to something a single request can cross."""
    monkeypatch.setattr(ledger, "TRANSCRIPT_TURN_MAX_BYTES", 10)
    turn_id = _enqueue(owner_client)

    resp = _post_lines(owner_client, turn_id, ["this batch is way more than ten bytes"])

    assert resp.status_code == 200, resp.content
    assert resp.json()["truncated"] is True
    read = _get(owner_client, turn_id)
    assert b"way more than ten bytes" not in _body(read)


# --- F5: a replayed batch_id is a no-op, not a double-append ----------------


def test_replaying_the_same_batch_id_does_not_double_append(owner_client, agent):
    turn_id = _enqueue(owner_client)
    first = _post_lines(owner_client, turn_id, ["line one"], batch_id="b1")
    assert first.status_code == 200 and first.json()["line_count"] == 1

    # Simulates the runner retrying after the first response was lost.
    retry = _post_lines(owner_client, turn_id, ["line one"], batch_id="b1")

    assert retry.status_code == 200, retry.content
    read = _get(owner_client, turn_id)
    assert _body(read) == b"line one"  # not "line one\nline one"


def test_a_new_batch_id_still_appends_normally(owner_client, agent):
    turn_id = _enqueue(owner_client)
    _post_lines(owner_client, turn_id, ["line one"], batch_id="b1")

    _post_lines(owner_client, turn_id, ["line two"], batch_id="b2")

    read = _get(owner_client, turn_id)
    assert _body(read) == b"line one\nline two"


# ---- the reading view: GET /turns/{id}/messages -----------------------------
# A cloud-runner agent turn has no canopy Session; its transcript is the only
# record of what it did, so this view is how a person reads it.

_CLI_LINES = [
    '{"type": "system", "subtype": "init", "session_id": "cli-1"}',
    '{"type": "user", "message": {"content": "do the daily turn"}}',
    '{"type": "assistant", "message": {"id": "m1", "content": ['
    '{"type": "text", "text": "Reading the board. "},'
    '{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}}',
    '{"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "a.txt"}]}}',
    '{"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": "Nothing to do."}]}}',
    '{"type": "result"}',
]


def test_messages_parses_the_transcript_into_readable_turns(owner_client, agent):
    turn_id = _enqueue(owner_client)
    assert _post_lines(owner_client, turn_id, _CLI_LINES).status_code == 200

    resp = owner_client.get(f"/api/harness/turns/{turn_id}/messages")
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert [m["role"] for m in body["messages"]] == [
        "user", "assistant", "tool_use", "tool_result", "assistant",
    ]
    assert body["messages"][-1]["plaintext"] == "Nothing to do."
    assert body["truncated"] is False
    assert body["note"] == ""


def test_messages_is_empty_for_a_turn_with_no_transcript(owner_client, agent):
    turn_id = _enqueue(owner_client)
    resp = owner_client.get(f"/api/harness/turns/{turn_id}/messages")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["messages"], body["truncated"]) == ([], False)
    assert "kept no readable transcript" in body["note"]


def test_messages_names_the_session_of_a_turn_with_no_transcript(owner_client, workspace, agent, owner):
    session = Session.objects.create(workspace=workspace, agent=agent, created_by=owner)
    turn = Turn.objects.create(chat_session=session, prompt="hi")
    body = owner_client.get(f"/api/harness/turns/{turn.pk}/messages").json()
    assert body["messages"] == []
    assert str(session.pk) in body["note"]


def test_the_note_does_not_name_a_session_the_reader_cannot_open(workspace, agent, owner):
    """An agent followed the note to a session that answered it 404."""
    session = Session.objects.create(workspace=workspace, agent=agent, created_by=owner)
    turn = Turn.objects.create(chat_session=session, prompt="hi")
    note = ledger.no_messages_note(turn, user_at("someone.else@dimagi.com"))
    assert str(session.pk) not in note and "not open to you" in note


def test_messages_is_cut_short_and_says_so(owner_client, agent):
    turn_id = _enqueue(owner_client)
    lines = [f'{{"type": "user", "message": {{"content": "q{i}"}}}}' for i in range(7)]
    _post_lines(owner_client, turn_id, lines)
    turn = Turn.objects.get(pk=turn_id)
    messages, truncated = ledger.transcript_messages(turn, max_messages=3)
    assert [m["plaintext"] for m in messages] == ["q0", "q1", "q2"]
    assert truncated is True


def test_messages_read_on_after_the_last_one(owner_client, agent):
    turn_id = _enqueue(owner_client)
    _post_lines(owner_client, turn_id, [f'{{"type": "user", "message": {{"content": "q{i}"}}}}' for i in range(7)])
    body = owner_client.get(f"/api/harness/turns/{turn_id}/messages?after=4").json()
    assert [(m["turn_index"], m["plaintext"]) for m in body["messages"]] == [(5, "q5"), (6, "q6")]
    assert body["truncated"] is False
    end = owner_client.get(f"/api/harness/turns/{turn_id}/messages?after=6").json()
    assert end["messages"] == [] and end["note"] == ""  # read to its end, not a turn that kept nothing
    messages, truncated = ledger.transcript_messages(Turn.objects.get(pk=turn_id), max_messages=3, after=2)
    assert [m["plaintext"] for m in messages] == ["q3", "q4", "q5"] and truncated is True


def test_a_long_turn_s_reads_fit_one_answer_as_tools(owner_client, agent, owner):
    """A 2 MB transcript came back whole, as a file the agent then had to search."""
    import json

    from asgiref.sync import async_to_sync

    from apps.mcp import list_answers
    from apps.mcp.server import mcp
    from tests.fixtures.mcp_calls import as_pat_of

    turn_id = _enqueue(owner_client)
    _post_lines(owner_client, turn_id, [
        json.dumps({"type": "user", "message": {"content": f"q{i} " + "x" * 3000}}) for i in range(60)])
    with as_pat_of(owner):
        raw = async_to_sync(mcp.call_tool)("read_turn_transcript", {"turn_id": turn_id})
        text = "".join(part.text for part in raw.content)
        assert len(text) <= list_answers.MAX_LIST_CHARS and "read_turn_messages" in text.split("\n")[0]
        seen, after = [], -1
        while True:
            page = async_to_sync(mcp.call_tool)("read_turn_messages", {"turn_id": turn_id, "after": after}).structured_content
            assert len(json.dumps(page)) <= list_answers.MAX_LIST_CHARS
            seen += [m["turn_index"] for m in page["messages"]]
            after = seen[-1]
            if not page["truncated"]:
                break
    assert seen == list(range(60))


def test_messages_scrubs_secrets(owner_client, agent):
    turn_id = _enqueue(owner_client)
    secret = "ghp_" + "a" * 36
    _post_lines(owner_client, turn_id, [
        f'{{"type": "user", "message": {{"content": "token {secret}"}}}}',
    ])
    text = owner_client.get(f"/api/harness/turns/{turn_id}/messages").content.decode()
    assert secret not in text


def test_messages_is_tenant_gated_like_the_raw_route(owner_client, stranger_client, agent):
    turn_id = _enqueue(owner_client)
    _post_lines(owner_client, turn_id, _CLI_LINES)
    assert stranger_client.get(f"/api/harness/turns/{turn_id}/messages").status_code == 404
