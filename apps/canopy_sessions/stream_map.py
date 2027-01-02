"""Translate a TurnEvent ledger row into canonical ace-web chat.* stream frames.

Pure and Django-free: the consumer supplies a `resolve_message_id(seq) -> str`
callback (a projected Message id, or a synthetic id) and this returns the client
frames for one ledger event. The ledger stays the source of truth; this is only a
presentation mapping.

Today the stub runner emits a whole `assistant` event (no token deltas), so an
assistant event maps to stream_start + stream_complete. A future delta-emitting
runner would instead yield incremental `chat.delta` frames — out of scope here,
and the client reducer already tolerates either.
"""
from __future__ import annotations

from typing import Callable

from . import authorship


def turn_event_to_frames(evt: dict, resolve_message_id: Callable[[int], str]) -> list[dict]:
    kind = evt.get("kind")
    seq = evt.get("seq")
    payload = evt.get("payload") or {}
    # Where the client sorts and upserts the row: the stored row's own
    # `turn_index` when the event names one (a transcript row the server just
    # persisted, `harness.session_sync._ingest`), else the event's `seq`.
    stored = evt.get("turn_index")
    ordinal = stored if isinstance(stored, int) else seq

    if isinstance(kind, str) and kind.startswith("activity:"):
        # A turn boundary, not a chat row. It answers "is the agent working right
        # now" — which nothing else could: between a prompt and the first tool
        # call Claude is thinking and emits no content at all, so the session read
        # as idle for the most interesting part of a turn.
        data = {"state": kind.split(":", 1)[1]}
        # A "blocked" event may carry the dialog the agent is waiting on. The
        # runner reads it off the session's screen, because a hook can say
        # somebody is wanted but never what is being asked — and without the
        # question and its options, "blocked" is not answerable from a phone.
        menu = payload.get("menu")
        if isinstance(menu, dict) and menu:
            data["menu"] = menu
        return [{"event": "session.activity", "data": data}]

    if isinstance(kind, str) and kind.startswith("stop:"):
        # Did the stop the human asked for actually land. Its own frame rather than
        # a value of `activity`, because the two are independent: a stop that FAILED
        # leaves the agent `working`, which is true and has to stay true, and a
        # `stop:failed` folded into activity would either overwrite that with a lie
        # or be dropped as "still working, nothing to say" — which is precisely the
        # silence this frame exists to break.
        return [{"event": "session.stop", "data": {"state": kind.split(":", 1)[1]}}]
    if kind == "user":
        # Text a human typed straight into emdash. It reaches no web client any
        # other way — there was no optimistic echo, because no web client sent
        # it. Carries the transcript ordinal so the client can upsert rather
        # than append, which is what keeps a re-delivery from doubling it.
        mid = resolve_message_id(ordinal)
        # Same parse as the durable path, so a watcher sees the stripped text and
        # the author before any reload — and the sender's echo matches on text.
        author, text, _turn = authorship.parse(str(payload.get("text", "")))
        if author is None:
            # No marker (the common case): the durable write
            # that just ran alongside this frame (persist_transcript_rows)
            # already matched the row to its turn — post_session_stream hands
            # the result back in the payload so a watcher does not have to
            # wait for a reload to see it.
            author = payload.get("author")
            if author is not None:
                text = authorship.as_shown(text)  # as the stored row reads
        data = {"message_id": mid, "turn_index": ordinal, "plaintext": text, "author": author}
        # The send's nonce, when this line was a web send (session_sync hands it
        # over from the stored row): the sender's browser matches its own
        # optimistic row on it exactly, instead of on recent identical words.
        if isinstance(payload.get("client_id"), str) and payload["client_id"]:
            data["client_id"] = payload["client_id"]
        # The transcript record's provenance (`canopy_transcript.record_flags`),
        # as history rows carry it in `content["record"]` — so a compaction
        # summary renders as one live, not as a line the human typed.
        if isinstance(payload.get("record"), dict):
            data["record"] = payload["record"]
        # No person typed it (`MessageOut.automatic`), as the stored row says.
        if payload.get("automatic") is True:
            data["automatic"] = True
        return [{"event": "chat.user_message", "data": data}]
    if kind == "assistant":
        mid = resolve_message_id(ordinal)
        done = {"message_id": mid, "plaintext": payload.get("text", "")}
        # Claude Code's own error notice, not the agent talking
        # (`canopy_transcript.rows_for_record`) — so a watcher sees "didn't run"
        # live, not only after a reload.
        if payload.get("api_error"):
            done["api_error"] = str(payload["api_error"])
            if payload.get("signed_out"):
                done["signed_out"] = True
        # How full the context window was for this call (`canopy_transcript.
        # record_window`), as the stored row carries it — the chat's meter reads
        # the newest row that has it, live or from history.
        if isinstance(payload.get("usage"), dict):
            done["usage"] = payload["usage"]
        return [
            {"event": "chat.stream_start", "data": {"message_id": mid, "turn_index": ordinal}},
            {"event": "chat.stream_complete", "data": done},
        ]
    # "tool_start"/"tool_end" are the cloud runner's names for these; the laptop
    # runner ships the transcript's own block types. Both reach the same frame —
    # a renderer should never have to know which producer it was talking to.
    if kind in ("tool_start", "tool_use"):
        mid, ordinal = _tool_identity(ordinal, payload.get("id"), "use", resolve_message_id)
        return [{"event": "chat.tool_use",
                 "data": {"parent_message_id": None, "tool_message_id": mid,
                          "turn_index": ordinal, "block": payload}}]
    if kind in ("tool_end", "tool_result"):
        mid, ordinal = _tool_identity(ordinal, payload.get("tool_use_id"), "result", resolve_message_id)
        return [{"event": "chat.tool_result",
                 "data": {"parent_message_id": None, "tool_message_id": mid,
                          "turn_index": ordinal, "block": payload}}]
    if kind == "sent_back":
        # A check sent back a reply already on screen (`transcript_ingest._mark_sent_back`).
        return [{"event": "chat.sent_back", "data": {"message_id": resolve_message_id(ordinal),
                                                    "check": payload.get("check"),
                                                    **({"by": payload["by"]} if payload.get("by") else {})}}]
    if kind == "error":
        mid = resolve_message_id(ordinal)
        return [{"event": "chat.stream_error",
                 "data": {"message_id": mid, "detail": payload.get("detail") or payload.get("text", "error")}}]
    # status / heartbeat / question / approval carry no client-visible stream frame.
    return []


def _tool_identity(seq, call_id, side: str, resolve_message_id: Callable[[int], str]):
    """(message id, ordinal) for a tool row.

    A live row from a hook or ACP (`seq` -1) has no transcript ordinal, so
    `resolve_message_id` names every one of them `seq:-1` — one id shared by
    every tool call in the session, which the client upserts on. Each new call
    then rewrote the first row still holding it, wherever that row sat. Name it
    by its own call instead, and send no ordinal rather than a -1 that sorts
    above everything."""
    if isinstance(seq, int) and seq < 0 and call_id:
        return f"live:{side}:{call_id}", None
    return resolve_message_id(seq), seq
