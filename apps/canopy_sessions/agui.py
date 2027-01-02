"""canopy's session frames, projected into AG-UI.

**The whole module is a seam.** AG-UI types are constructed here and nowhere
else, and canopy's own frames are never replaced by them — this is a projection
alongside `WsEvent`, not a migration of it. canopy's frames stay the in-memory
model at both ends; AG-UI is the wire between them. That was a hedge while the
protocol was a 0.1.x draft, and it still earns its keep on 1.0 (frozen): `canopy-ui` is on public npm with
ace-web downstream, so a 2.0 must cost one module, not a protocol migration
across two repos.

**Why AG-UI at all.** canopy invented this contract twice already — ACP turned
out to specify what the runner had hand-rolled, and AG-UI specifies what the
session socket had. The convergence goes further than the shape: AG-UI's
`Interrupt` carries `expires_at` and its resume carries `status="cancelled"`,
which are exactly the two corrections canopy paid for during the "clicking does
nothing" incident (a menu must carry its own staleness; a refusal must ride back
as a value, not a log line). A standard that independently reached canopy's
hard-won answers is a better place to keep them than a file only we read.

**What does not map, and why that is fine.** AG-UI models one user and one
agent. canopy's chat is multiplayer — a co-edited draft, a presence roster — and
its sessions are placed on a particular runner. Those ride `CUSTOM`, which is
one of three extension points AG-UI designs in on purpose (`CUSTOM`, the open
`activity_type` on `ACTIVITY_*`, and `metadata` on every event, where only the
`ag-ui` key is reserved and their own comment says "Every other key is user
space"). Extending is not working around it.

**Projection, not translation of meaning.** Every function here is pure: frames
in, events out, no ORM and no I/O, so the mapping is provable in a unit test
rather than asserted in a design doc. Skipping that proof is what let an earlier
attempt claim AG-UI adoption while shipping none of it.
"""

from __future__ import annotations

import json
from typing import Any

from ag_ui.core import events as E
from ag_ui.core import types as T

#: Prefix on every canopy-specific `CUSTOM` event. Namespaced so a client
#: reading a canopy stream can tell "the protocol says this" from "canopy says
#: this", and so a future AG-UI event with the same idea does not collide.
CUSTOM_PREFIX = "canopy."

#: Key under which canopy's own fields ride on an AG-UI event's `metadata`.
#:
#: AG-UI reserves only the `ag-ui` key and its own comment says "Every other key
#: is user space", so this is the extension point used as designed. It carries
#: the two things canopy needs that the protocol has no slot for:
#:
#:   turn_index — the transcript ordinal. It is how a live row sorts into the
#:                position it will occupy after a reload, and how a web send is
#:                told apart from the echo of the same text arriving from the
#:                runner. AG-UI orders by arrival, which is not the same thing.
#:   plaintext  — the settled text of a message that arrived WHOLE. An AG-UI
#:                client accumulates deltas and so never needs it; canopy's
#:                reducer dedupes a user message by comparing text, and cannot.
#:   block      — the runner's own tool payload, verbatim. `stream_map` passes
#:                it straight through from the transcript, so its shape is the
#:                PRODUCER's (Anthropic's `tool_use` block from the laptop, the
#:                cloud runner's from ACP) and canopy deliberately does not
#:                interpret it. AG-UI's tool call carries a name and an
#:                arguments string, which is the right thing for a third-party
#:                client and strictly less than the block holds — so the block
#:                rides alongside rather than being reconstructed on the way
#:                back, which would invent an `id` and a `type` that the real
#:                payload may not have had.
#:
#: Without these the projection is LOSSY, and a canopy client reading the AG-UI
#: stream would render a subtly worse conversation than one reading canopy's own
#: frames — which would make the projection a downgrade dressed as a standard.
METADATA_KEY = "canopy"

#: `ACTIVITY_SNAPSHOT.activity_type` for the agent's working/idle/blocked state.
#: An open string by design — this is the extension point, used as intended.
ACTIVITY_TYPE = "canopy.session"


def _tool_call_id(frame_data: dict) -> str:
    """The id AG-UI correlates a tool call by.

    canopy keys a tool row by `tool_message_id`, which is already unique per
    call and already what a reload sorts on, so it is reused rather than a
    second identifier being minted. Two id spaces for one call is how a
    `tool_call_update` ends up merging into nothing.
    """
    return str(frame_data.get("tool_message_id") or "")


def _meta(**fields: Any) -> dict | None:
    """canopy's own fields, namespaced, or None when there are none.

    None rather than an empty dict so `exclude_none` drops the key entirely: an
    event carrying `metadata: {"canopy": {}}` claims to say something about
    canopy and does not.
    """
    present = {k: v for k, v in fields.items() if v is not None}
    return {METADATA_KEY: present} if present else None


def _custom(name: str, value: Any) -> E.CustomEvent:
    return E.CustomEvent(type=E.EventType.CUSTOM, name=f"{CUSTOM_PREFIX}{name}", value=value)


def _interrupt_from_menu(menu: dict) -> T.Interrupt:
    """canopy's blocked-agent dialog as an AG-UI interrupt.

    The correspondence is unusually exact, and it is worth naming field by
    field because each of these cost canopy an incident:

      * `expires_at` ← `observed_at`. The dialog lives on a terminal; this
        object is a copy, and without an age the only way to discover the copy
        is stale is to tap it and be refused.
      * `response_schema` ← the option list. A dialog a client cannot render the
        right control for is a dialog nobody can answer: an `AskUserQuestion`
        draws checkboxes for a multi-select and a number key TOGGLES rather than
        answers, so a surface that cannot see that flag presses the wrong key.
      * `reason` distinguishes a parsed menu from a bare notification marker.
        A marker must not lock a composer — nothing was parsed to produce one,
        so "a dialog is up" is a guess, and a wrong guess has no way out.
    """
    questions = menu.get("questions") or []
    if not questions:
        # The single-question fields still describe question 1, which is what a
        # producer older than multi-question support sends.
        questions = [
            {
                "index": 0,
                "question": menu.get("question") or "",
                "options": menu.get("options") or [],
            }
        ]

    return T.Interrupt(
        id=str(menu.get("id") or menu.get("observed_at") or "menu"),
        # `source` says which producer saw it (transcript, hook, screen read).
        # Kept as the reason because "why is this run paused" is exactly that.
        reason=str(menu.get("source") or "ask_user_question"),
        message=menu.get("title") or menu.get("question") or "",
        response_schema={
            "type": "object",
            "properties": {
                f"q{q.get('index', i)}": {
                    "type": "array" if q.get("multi_select") else "string",
                    "title": q.get("question") or "",
                    "enum": [o.get("label") for o in (q.get("options") or [])],
                }
                for i, q in enumerate(questions)
            },
        },
        expires_at=_expires_at(menu),
        metadata={
            # The body is often the only thing that makes a dialog answerable
            # away from the keyboard: "Do you want to proceed?" says nothing
            # without the command it means.
            "canopy": {
                "body": menu.get("body") or "",
                "questions": questions,
                "answer_error": menu.get("answer_error") or "",
                "answer_note": menu.get("answer_note") or "",
                "restored": bool(menu.get("restored")),
            }
        },
    )


def _expires_at(menu: dict) -> str | None:
    """`observed_at` (epoch seconds) as an ISO-8601 string, or None.

    None where canopy does not know, rather than a far-future default: a menu
    that claims freshness it has not got is worse than one that admits it does
    not know, because the client stops warning about the case that matters.
    """
    observed = menu.get("observed_at")
    if not observed:
        return None
    from datetime import datetime, timezone

    try:
        return datetime.fromtimestamp(float(observed), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _agui_message(row: dict) -> T.Message | None:
    """One canopy message row in AG-UI's own vocabulary, or None.

    Only the two roles a generic AG-UI client can render without canopy's
    context. A tool row's shape belongs to its PRODUCER (see `METADATA_KEY`),
    and AG-UI's `ToolMessage` demands a `toolCallId` a transcript row does not
    reliably carry — inventing one is how a client ends up correlating a result
    to the wrong call. Those rows are still in the verbatim snapshot, so
    canopy's own client loses nothing.
    """
    role = row.get("role")
    mid = str(row.get("id") or "")
    text = row.get("plaintext") or ""
    if not mid:
        return None
    if role == "user":
        return T.UserMessage(id=mid, role="user", content=text)
    if role == "assistant":
        return T.AssistantMessage(id=mid, role="assistant", content=text)
    return None


def _verbatim(frame: dict) -> dict:
    """The original canopy frame, riding alongside a LOSSY projection.

    Some frames have an AG-UI spelling that is right for a third-party client
    and strictly less than canopy's own client needs — a run error has no slot
    for WHICH message failed, a messages snapshot has none for drafts, presence
    or a pending dialog. Reconstructing canopy's frame from the AG-UI one would
    invent or drop fields (the tool-block lesson, again), so the original rides
    under `metadata.canopy.frame` and the inverse returns it as-is.

    One key for every such frame, rather than a per-event field, so the inverse
    has ONE rule — "if the server gave you the original, use it" — instead of a
    case per event that someone has to remember to write.
    """
    return {METADATA_KEY: {"frame": frame}}


def project(frame: dict, *, thread_id: str, run_id: str = "") -> list[E.BaseEvent]:
    """One canopy `WsEvent` frame → zero or more AG-UI events.

    Zero is a real answer: some canopy frames carry no AG-UI meaning, and
    inventing one for them would put noise on a stream a third-party client
    reads. Unknown frames also return zero rather than raising — this projection
    must never be able to break the socket it rides on.
    """
    event = frame.get("event") or ""
    data = frame.get("data") or {}

    if event == "chat.stream_start":
        return [
            E.TextMessageStartEvent(
                type=E.EventType.TEXT_MESSAGE_START,
                message_id=str(data.get("message_id") or ""),
                role="assistant",
                metadata=_meta(turn_index=data.get("turn_index")),
            )
        ]

    if event == "chat.delta":
        text = data.get("text") or ""
        # AG-UI rejects an empty delta, and canopy has been known to emit one on
        # a keepalive. Dropping is correct: an empty chunk changes nothing.
        if not text:
            return []
        return [
            E.TextMessageContentEvent(
                type=E.EventType.TEXT_MESSAGE_CONTENT,
                message_id=str(data.get("message_id") or ""),
                delta=text,
            )
        ]

    if event == "chat.stream_complete":
        return [
            E.TextMessageEndEvent(
                type=E.EventType.TEXT_MESSAGE_END,
                message_id=str(data.get("message_id") or ""),
                metadata=_meta(plaintext=data.get("plaintext"), api_error=data.get("api_error"),
                               signed_out=data.get("signed_out"), usage=data.get("usage")),
            )
        ]

    if event == "chat.user_message":
        # A human typed into emdash rather than into this page. No client echoed
        # it, so without this frame it reaches a browser only on reload — and a
        # chunk is the right shape because it arrives whole, not streamed.
        return [
            E.TextMessageChunkEvent(
                type=E.EventType.TEXT_MESSAGE_CHUNK,
                message_id=str(data.get("message_id") or ""),
                role="user",
                delta=data.get("plaintext") or "",
                # `author` survives here for the same reason it exists at all
                #: a transcript-sourced session's durable row
                # carries no user beyond the runner's own login, so canopy's
                # only chance to say WHO typed this is this metadata, on this
                # frame, once.
                # And `client_id`, the send's own nonce: the sender's page matches
                # the line it drew when the button was pressed to this echo by it.
                metadata=_meta(turn_index=data.get("turn_index"), author=data.get("author"),
                               record=data.get("record"), client_id=data.get("client_id") or None,
                               automatic=data.get("automatic") or None),
            )
        ]

    if event == "chat.tool_use":
        block = data.get("block") or {}
        call_id = _tool_call_id(data)
        args = block.get("input")
        return [
            E.ToolCallStartEvent(
                type=E.EventType.TOOL_CALL_START,
                tool_call_id=call_id,
                tool_call_name=str(block.get("name") or "tool"),
                parent_message_id=(str(data["parent_message_id"])
                                   if data.get("parent_message_id") else None),
                metadata=_meta(turn_index=data.get("turn_index"), block=block),
            ),
            # Arguments arrive whole from canopy, not streamed, so one ARGS
            # frame carries the lot. The JSON string is AG-UI's shape: a tool
            # call's arguments are a string there precisely because they may be
            # streamed in fragments that are not individually valid JSON.
            E.ToolCallArgsEvent(
                type=E.EventType.TOOL_CALL_ARGS,
                tool_call_id=call_id,
                delta=json.dumps(args if args is not None else {}),
            ),
            E.ToolCallEndEvent(type=E.EventType.TOOL_CALL_END, tool_call_id=call_id),
        ]

    if event == "chat.tool_result":
        block = data.get("block") or {}
        content = block.get("content")
        return [
            E.ToolCallResultEvent(
                type=E.EventType.TOOL_CALL_RESULT,
                message_id=_tool_call_id(data),
                tool_call_id=_tool_call_id(data),
                content=content if isinstance(content, str) else json.dumps(content),
                metadata=_meta(
                    turn_index=data.get("turn_index"),
                    parent_message_id=data.get("parent_message_id"),
                    block=block,
                    # MCP Apps: this result has a View.
                    app=data.get("app"),
                    # It asked for one of the agent's secrets: the seal card.
                    secret_request=data.get("secret_request"),
                ),
            )
        ]

    if event == "session.activity":
        state = data.get("state") or ""
        out: list[E.BaseEvent] = [
            # The open `activity_type` is the designed extension point, so the
            # agent's own working/idle/blocked reading rides it rather than
            # being squeezed into run lifecycle, which answers a different
            # question (is a RUN open) on a much slower clock.
            E.ActivitySnapshotEvent(
                type=E.EventType.ACTIVITY_SNAPSHOT,
                message_id=str(data.get("message_id") or thread_id),
                activity_type=ACTIVITY_TYPE,
                content={"state": state},
                replace=True,
            )
        ]
        if state == "working" and run_id:
            out.append(
                E.RunStartedEvent(
                    type=E.EventType.RUN_STARTED, thread_id=thread_id, run_id=run_id
                )
            )
        return out

    if event == "session.menu":
        menu = data.get("menu")
        if not menu:
            # The retraction — somebody answered at the keyboard. There is no
            # "interrupt withdrawn" event, so it rides CUSTOM; a client that
            # ignores it simply keeps showing a dialog that will refuse, which
            # is the pre-existing behaviour and not a regression.
            return [_custom("menu.retracted", {"thread_id": thread_id})]
        if not run_id:
            # An interrupt outcome belongs to a RUN. Without one there is
            # nothing to attach it to, so it goes over CUSTOM rather than being
            # given a fabricated run id that no resume could ever match.
            return [_custom("menu", menu)]
        return [
            E.RunFinishedEvent(
                type=E.EventType.RUN_FINISHED,
                thread_id=thread_id,
                run_id=run_id,
                outcome=E.RunFinishedInterruptOutcome(
                    type="interrupt", interrupts=[_interrupt_from_menu(menu)]
                ),
                # The Interrupt is the right shape for a third-party client, and
                # rebuilding canopy's menu from it is lossy (`observed_at` comes
                # back as an ISO string, option objects lose their extra keys).
                # This is the blocked-agent dialog — the path the "clicking does
                # nothing" incident ran through — so it round-trips exactly.
                metadata=_verbatim(frame),
            )
        ]

    if event == "chat.stream_error":
        return [
            E.RunErrorEvent(
                type=E.EventType.RUN_ERROR,
                message=str(data.get("detail") or "stream failed"),
                code="stream_error",
                # Without this the inverse could only rebuild a `session.error`:
                # RUN_ERROR has no slot for WHICH message failed, so the reply
                # that died would be left spinning while a generic error toast
                # appeared somewhere else.
                metadata=_verbatim(frame),
            )
        ]

    if event == "session.error":
        return [
            E.RunErrorEvent(
                type=E.EventType.RUN_ERROR,
                message=str(data.get("message") or "session error"),
                code=str(data.get("code") or "session_error"),
                # `detail` names the send it refused; RUN_ERROR has no slot for it.
                metadata=_verbatim(frame) if data.get("detail") else None,
            )
        ]

    if event == "chat.stream_cancelled":
        # NOT a RUN_ERROR: a human stopping the agent is a normal outcome, and
        # reporting it as an error puts a red state on a deliberate act.
        if run_id:
            return [
                E.RunFinishedEvent(
                    type=E.EventType.RUN_FINISHED, thread_id=thread_id, run_id=run_id,
                    result={"cancelled": True,
                            "partial_len": data.get("partial_len") or 0},
                    metadata=_verbatim(frame),
                )
            ]
        # Named for the frame it IS. This was `stream.cancelled`, which the
        # inverse unwrapped to an event called `stream.cancelled` — a name the
        # reducer has never heard of — so on the path the live socket actually
        # takes (it passes no run id) a cancelled reply was never shown as one.
        return [_custom(event, data)]

    if event == "session.subagents":
        # What a session's subagents are doing has no AG-UI spelling (its
        # activity events describe the one agent of a run), so it rides CUSTOM.
        return [_custom(event, {"subagents": data.get("subagents") or []})]

    if event == "chat.sent_back":
        # A check at the end of the turn sent this reply back, so the agent writes it again.
        # AG-UI has no event about a message that already ended.
        return [_custom(event, {"message_id": str(data.get("message_id") or ""), "check": data.get("check"),
                                **({"by": data["by"]} if data.get("by") else {})})]

    if event == "page.invalidate":
        # AG-UI has no native "a resource you are showing changed" event — its
        # state channel is intra-run, and this fires from outside any run (the
        # fleet, a schedule, another tab). MCP's `notifications/resources/updated`
        # is the right vocabulary and canopy is not an MCP server to a browser,
        # so it rides CUSTOM carrying the same payload: the URI, and nothing
        # else. The day FastMCP grows a server-side subscription API, this is the
        # line that changes.
        return [_custom("page.invalidate", {"uri": data.get("uri") or ""})]

    if event == "host_grant.requested":
        # canopy's own: the agent needs the person's passkey for the page's act-as-you
        # permission. No AG-UI spelling; the grant id only.
        return [_custom(event, {"grant_id": data.get("grant_id")})]

    if event == "app.resource_updated":
        # A host resource a View subscribed to changed: which View (its tool call id)
        # and which URI, never data — the View re-reads as its viewer. MCP's
        # `notifications/resources/updated`, which AG-UI has no event for.
        return [_custom("app.resource_updated", {"tool_call_id": data.get("tool_call_id") or "",
                                                 "uri": data.get("uri") or ""})]

    if event == "session.title_updated":
        return [
            E.StateDeltaEvent(
                type=E.EventType.STATE_DELTA,
                delta=[{"op": "replace", "path": "/title", "value": data.get("title") or ""}],
            )
        ]

    # The connect snapshot — the frame a client cannot live without.
    #
    # It must not return nothing (a test allowlist, `KNOWN_UNMAPPED`, must not
    # record that as a decision): an AG-UI client would open every conversation
    # EMPTY, and lose its history again on every reconnect. A reply streaming
    # correctly into an empty conversation looks like a working chat, and the
    # round-trip fixture covers streaming frames only.
    #
    # Two audiences, so two halves. A third-party AG-UI client gets the history
    # in the protocol's own vocabulary (`MESSAGES_SNAPSHOT`, user and assistant
    # text). canopy's client gets the frame VERBATIM (`_verbatim`)
    # — drafts, participants, presence, the pending menu — because none of that
    # has an AG-UI spelling, and rebuilding canopy's message rows from AG-UI's
    # would invent fields the real rows may not have had (the same reason tool
    # blocks ride verbatim). The price is the message text travelling twice on
    # connect, once per audience; a lossy snapshot is the worse trade.
    if event == "session.state":
        out: list[E.BaseEvent] = [
            E.MessagesSnapshotEvent(
                type=E.EventType.MESSAGES_SNAPSHOT,
                messages=[m for m in (_agui_message(row) for row in data.get("messages") or []) if m],
                metadata=_verbatim(frame),
            ),
        ]
        # What the agent is doing now (`session_state.activity`), as the same
        # ACTIVITY_SNAPSHOT a live `session.activity` frame becomes, AFTER the
        # messages: a client that missed the live frame that ended a run is
        # corrected by its next connect instead of drawing "working" forever.
        if data.get("activity"):
            out.append(E.ActivitySnapshotEvent(
                type=E.EventType.ACTIVITY_SNAPSHOT,
                message_id=thread_id,
                activity_type=ACTIVITY_TYPE,
                content={"state": data["activity"]},
                replace=True,
            ))
        return out

    # canopy asking the PAGE to run something (`page_actions.py`). The host↔frame
    # contract, not the agent↔UI one — but the frame IS the client reading this
    # stream, and it is the party that relays the action to its host. Dropping
    # it would silently disable every page action once the widget speaks AG-UI.
    if event == "session.page_action":
        return [_custom(event, data)]

    # Whether the stop a human asked for actually LANDED — `requested` from the
    # consumer, then `stopped` or `failed` from the runner. The frame exists
    # because a stop can fail silently, and it travels server→client, so it
    # must not be dropped here. AG-UI's cancellation
    # is a run outcome (`chat.stream_cancelled` already maps onto it), which has
    # no way to say "we asked and it did not work" — so it rides CUSTOM.
    if event == "session.stop":
        return [_custom(event, data)]

    # Where the ask stands: queued behind an offline runner, unroutable, paused
    # on a box that died. AG-UI has `RUN_STARTED`/`RUN_FINISHED`, which say a run
    # began or ended — they cannot say a run has NOT begun and why, which is the
    # entire content of this frame. So it rides CUSTOM.
    #
    # Dropping it here would be silent, and would disable the status on BOTH
    # surfaces at once: canopy's chat page and the embedded widget are both on
    # ag-ui.
    if event == "session.turn_status":
        return [_custom(event, data)]

    # Human sends that have not reached the transcript yet, visible to every
    # watcher. No AG-UI spelling for "the ask isn't even a run
    # yet", so it rides CUSTOM like its `session.turn_status` sibling — and for
    # the identical reason: dropping it here would be silent, on both surfaces
    # that ride ag-ui at once.
    if event == "session.queued":
        return [_custom(event, data)]

    # Who is asking to join a private conversation (`join_requests.publish`): the
    # whole open list, names only. No AG-UI spelling for "someone wants in", so
    # it rides CUSTOM; dropped here, the request would reach the chat only on a
    # reload, on both surfaces that ride ag-ui (the chat page and the panel).
    if event == "session.join_requests":
        return [_custom(event, data)]

    # A move of this conversation was kept, dropped or not made: the page reads the session's `move`
    # again. No AG-UI spelling, so CUSTOM; dropped here, it would show only on a reload.
    if event == "session.move":
        return [_custom(event, data)]

    # The reply the agent is writing, whole so far (`chat.live_text`). Not AG-UI's text
    # message stream: that is append-only deltas under one id, and this is a snapshot a
    # watcher can join late and that the stored reply replaces. So it rides CUSTOM; dropped
    # here, the panel would show a reply only once it is finished.
    if event == "chat.live_text":
        return [_custom(event, data)]

    # Multiplayer and placement: canopy's, not AG-UI's. One user and one agent
    # is the protocol's model, so a co-edited draft, a presence roster and which
    # box a session is bound to have no native spelling. They are not dropped —
    # a canopy client needs them — they are namespaced.
    if event.startswith("draft.") or event.startswith("presence."):
        return [_custom(event, data)]

    # Unknown: silence. A projection that raises on an unrecognised frame would
    # let any new canopy event take down a third-party client's stream.
    return []


def encode(event: E.BaseEvent) -> dict:
    """Wire form: camelCase, and nothing absent spelled as null.

    `by_alias` is not cosmetic. The TypeScript and Go SDKs read `toolCallId`;
    emitting `tool_call_id` produces a stream that every non-Python client
    silently ignores — the exact failure this projection exists to avoid.
    """
    return event.model_dump(by_alias=True, exclude_none=True, mode="json")
