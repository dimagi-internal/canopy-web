"""Bridge an emdash session's live response back into the harness ledger.

The laptop runner injects a chat prompt into an emdash session and then TAILS that
session's Claude Code transcript (.jsonl), posting each new assistant TEXT block as
an `assistant` TurnEvent — which the chat SessionConsumer translates to chat.stream_*
so the website streams the reply. This is the piece the normal agent/project path
deliberately omits (there the work just continues in the visible emdash session).

Completion is STRUCTURAL, read off the transcript's own end-of-turn marker (see
`hands_back_to_human`) — NOT "the file went quiet". Claude Code writes a
turn-done marker on every assistant record (`message.stop_reason`), so an idle
window is the wrong signal. An agent turn is SILENT for as long as its longest
tool call (296s in one measured session), so a 3s quiet window would end the turn
at the first `Bash` call: chat would show the agent's opening line, declare it
done, and drop the actual answer on the floor.

A turn therefore outlives the runner tick that started it. `LiveBridge` holds that
state between ticks and `chat_pump.pump_chat_bridges` advances it, so the runner keeps
heartbeating and claiming while an agent works. The step function stays pure
(records in, texts out) so the state machine unit-tests without files or a clock.
"""
from __future__ import annotations

import fnmatch
import json
import uuid
from dataclasses import dataclass, field

# The transcript core lives in canopy_transcript so the cloud runner shares it
# verbatim. These re-exports keep call sites and tests importing from
# chat_bridge working; this module is the emdash BRIDGE state machine, and
# nothing else.
from canopy_transcript import (  # noqa: F401
    BLOCK_STRIDE,
    TOOL_INPUT_JSON_MAX,
    TOOL_INPUT_STR_MAX,
    TOOL_TEXT_MAX,
    TRANSCRIPT_BATCH_MAX_BYTES,
    assistant_text as _assistant_text,
    chunk_raw_lines,
    compose_index,
    conversational_messages,
    end_index,
    is_resume_placeholder,
    read_records,
    row_payload,
    scrub,
    stream_event,
    user_text as _user_text,
)
from canopy_transcript.usage_limit import limit_in_record

# In-flight chat bridges, keyed by turn_id: {turn_id: LiveBridge}. Module-level so
# execute.py can register one and main.py can pump it without an import cycle
# (both already import this module), matching how main keeps _tail_readers /
# _stream_readers / CANCELLED_TURNS. A runner restart drops the registry: those
# turns stay EXECUTING until the server's lease sweep reclaims them — the same
# outcome a restart mid-bridge had before.
IN_FLIGHT: dict[str, LiveBridge] = {}


def new_assistant_texts(records: list[dict], since: int) -> list[str]:
    """Assistant TEXT messages in records[since:], oldest->newest, non-empty only.

    Prose only, deliberately: the bridge's events go to the turn ledger while the
    same records also reach the client with tool rows down the durable stream
    path, so emitting tools here too would render each call twice under two
    message ids. `canopy_transcript.rows_for_record` is the full-fidelity reader.
    """
    texts: list[str] = []
    for rec in records[since:]:
        if rec.get("type") != "assistant" or is_resume_placeholder(rec):
            continue
        msg = rec.get("message")
        content = msg.get("content", "") if isinstance(msg, dict) else ""
        t = _assistant_text(content)
        if t:
            texts.append(t)
    return texts


def hands_back_to_human(rec: dict) -> bool:
    """True when this record ENDS the agent's turn — the floor is back with the human.

    Claude Code stamps every assistant record with the API's `stop_reason`.
    "tool_use" means "I'm calling a tool and will continue after its result"; every
    other terminal value ("end_turn", "stop_sequence", "max_tokens", a refusal)
    means the model stopped and is waiting on a person. That distinction is the ONLY
    completion signal immune to how long a tool takes, which is what makes it the
    right one: silence means a tool is running, never that the turn is over.

    A missing/None stop_reason is NOT an ending — a writer that omits the field
    leaves us on the idle backstop rather than ending the turn on every record.
    """
    if rec.get("type") != "assistant" or is_resume_placeholder(rec):
        return False   # Claude Code's own line, written BEFORE it takes the message
    msg = rec.get("message")
    reason = msg.get("stop_reason") if isinstance(msg, dict) else None
    return isinstance(reason, str) and reason != "tool_use"


# Backstops, in PUMP TICKS (one per runner loop iteration, ~5s at the default
# poll_seconds) — deliberately counted in ticks, not wall-clock, so the state
# machine stays deterministic under an injected clock.
#
# IDLE_TICKS is "the transcript produced NOTHING for this long", not "the agent is
# thinking": it exists only for a writer that never stamps a stop_reason, and for a
# session whose injection silently never landed. It must stay far longer than any
# plausible tool call (the old 3s is what broke this) while staying under the
# server's 900s turn lease... which the heartbeat renews for as long as we report
# the turn as active, so the real ceiling is "before a human gives up".
IDLE_TICKS = 180          # ~15 min of a completely silent transcript
MAX_TICKS = 2880          # ~4 h total, so a wedged bridge can't hold a session forever

#: Reported on the heartbeat as `midturn`: this code delivers a follow-up INTO a
#: running chat turn (`Rider`). canopy-web hands a rider only to
#: a runner reporting it — older code would bridge the same reply twice.
MIDTURN_VERSION = 1

#: What Claude Code's background-task notices look like when they pass through
#: its prompt queue. They are the agent's own plumbing, never a person's message,
#: so they must not count as a rider arriving.
_TASK_NOTICE = "<task-notification"


def _norm(s: str) -> str:
    return " ".join((s or "").split())


def received_prompt(rec: dict) -> str | None:
    """The text of a person's message that Claude Code has just HANDED TO THE
    MODEL, or None if `rec` is not that.

    Typed into a busy session, a message is queued (`queue-operation` enqueue)
    and then taken one of two ways, both measured in this repo's own sessions:
    mid-turn it is `remove`d from
    the queue and injected as a `queued_command` attachment the model reads at
    its next step; once the turn has ended it is `dequeue`d and arrives as an
    ordinary `user` prompt. The enqueue itself is NOT receipt — the model has
    not seen it yet. Neither is the `remove`: it always precedes the
    attachment, so counting both would receive one message twice."""
    kind = rec.get("type")
    text = None
    if kind == "attachment":
        att = rec.get("attachment") or {}
        if att.get("type") == "queued_command" and isinstance(att.get("prompt"), str):
            text = att["prompt"]
    elif kind == "user" and not rec.get("isMeta"):
        msg = rec.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            text = content
        elif isinstance(content, list) and not any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            text = "\n".join(b.get("text", "") for b in content
                             if isinstance(b, dict) and b.get("type") == "text")
    if text is None or text.lstrip().startswith(_TASK_NOTICE):
        return None
    return text


def required_mcp_tools(profile: dict | None) -> tuple[str, ...]:
    """The MCP tool patterns a confined profile works through (`mcp__*canopy-web__site_call`, ...).

    Empty for a full-profile turn and for a profile that names no MCP tool: nothing
    to require, so the bridge streams exactly as it always has."""
    tools = (profile or {}).get("tools") or []
    return tuple(t for t in tools if isinstance(t, str) and t.startswith("mcp__"))


def apply_tools_delta(seen: set[str], rec: dict) -> bool:
    """Fold one `deferred_tools_delta` attachment into `seen`; True when `rec` was one.

    Claude Code writes one whenever the session's deferred tool list changes: at
    startup, and again when a still-connecting MCP server lands. A server that
    did not authenticate shows up as only `<server>__authenticate` and
    `__complete_authentication`, never its real tools."""
    if rec.get("type") != "attachment":
        return False
    att = rec.get("attachment") or {}
    if att.get("type") != "deferred_tools_delta":
        return False
    seen.update(n for n in att.get("addedNames") or [] if isinstance(n, str))
    seen.difference_update(n for n in att.get("removedNames") or [] if isinstance(n, str))
    return True


def tools_in_transcript(path: str, upto: int) -> tuple[set[str], int]:
    """The deferred tools a session had by byte `upto` of its transcript, and how many
    deltas said so. Seeds a bridge that starts mid-session (a reused chat session),
    whose reader never sees the startup deltas. Unreadable lines are skipped."""
    seen: set[str] = set()
    deltas = 0
    try:
        with open(path, "rb") as fh:
            data = fh.read(max(0, upto))
    except OSError:
        return seen, 0
    for raw in data.splitlines():
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if isinstance(rec, dict) and apply_tools_delta(seen, rec):
            deltas += 1
    return seen, deltas


@dataclass
class Rider:
    """A follow-up typed into this bridge's session while its turn was running.
    Its reply is part of this turn's reply, so the turn must
    not end until the model has actually RECEIVED it."""

    turn_id: str
    probe: str
    received: bool = False


@dataclass
class LiveBridge:
    """One chat turn being bridged, ACROSS runner ticks.

    Holds the between-tick state the old inline loop kept on its stack. `reader` is
    anything with `read_new() -> list[dict]` (a `tail.TailReader` in production, a
    list-popping stub in tests); the pump owns the I/O, this owns the decisions.

    `pending` is the retry queue: text is only dropped once the server has taken it,
    so a transient POST failure delays a line instead of losing it — and the turn
    never finishes with text still undelivered.
    """

    turn_id: str
    task: str
    reader: object
    pending: list[str] = field(default_factory=list)
    collected: list[str] = field(default_factory=list)
    idle_ticks: int = 0
    ticks: int = 0
    done_reason: str = ""
    # Raw JSONL awaiting a flush to POST /turns/{id}/transcript, and the count of
    # batches already accepted (the batch_id's sequence number, so a lost-ack
    # retry dedupes server-side instead of double-appending).
    raw_pending: list[str] = field(default_factory=list)
    raw_batches_sent: int = 0
    transcript_truncated: bool = False
    # Stops attempted on this turn whose interrupt did NOT confirm. Between-tick
    # state for the same reason everything else here is: `cancel_chat_bridge` retries
    # the Escape across ticks rather than finishing on the first unconfirmed press.
    cancel_attempts: int = 0
    # The emdash project that owns `task`. Task names are unique per project only,
    # so the stop's Escape must be aimed by (project, task) — see cdp_control.interrupt.
    project: str = ""
    # Follow-ups delivered into this turn (`add_rider`), in delivery order.
    riders: list[Rider] = field(default_factory=list)
    # A CONFINED turn's profile MCP tools (`required_mcp_tools`). While the session
    # has none of them, its text is HELD, not streamed; a hand-back without one
    # fails the turn (`missing_tools`) and the held text is never relayed, because
    # an answer written without the caller's data tools is an answer from nothing.
    required_tools: tuple[str, ...] = ()
    # The session's deferred tools so far, and whether any delta was ever seen:
    # a session that never reports its tools is not gated (we cannot tell).
    tools_seen: set[str] = field(default_factory=set)
    tools_reported: bool = False
    held: list[str] = field(default_factory=list)
    # This delivery of the turn, as the server knows it: a turn queued again is
    # delivered again, so its transcript batches and its `capped` finish must not be
    # mistaken for the first delivery's.
    attempt: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    # The reader starts before the message was typed, so its prompt record will be read.
    # Until it is, a usage-limit notice answers something else in this session.
    awaiting_prompt: bool = False
    # Claude Code's usage-limit notice, held back while it is all this turn has. With
    # nothing `worked` it ends the turn `capped` and is never relayed as the reply.
    cap_text: str = ""
    worked: bool = False
    # Ticks spent on reporting a capped turn (`chat_pump.finish_capped_bridge`).
    cap_attempts: int = 0

    def add_rider(self, turn_id: str, prompt: str) -> None:
        """A follow-up was typed into this session mid-turn. The turn now runs
        until the model has received it AND handed the floor back after that.

        Re-opens a turn whose `end_turn` was already read but which is still
        flushing text: the follow-up's reply has not started yet."""
        from .delivery import probe_of

        self.riders.append(Rider(turn_id=turn_id, probe=probe_of(prompt)))
        if self.done_reason in ("end_turn", "capped"):
            self.done_reason = ""

    @property
    def awaiting_riders(self) -> bool:
        return any(not r.received for r in self.riders)

    def _note_received(self, text: str) -> None:
        """Match a received prompt to a waiting rider: by its words first; failing
        that, the oldest waiting one — Claude Code may rewrite what was typed
        (a collapsed paste, an attachment path), and a rider that can never be
        matched would hold the turn open to the idle backstop."""
        waiting = [r for r in self.riders if not r.received]
        if not waiting:
            return
        norm = _norm(text)
        match = next((r for r in waiting if r.probe and r.probe in norm), None)
        (match or waiting[0]).received = True

    def step(self, new_records: list[dict], raw_lines: list[str] | None = None,
             blocked: bool = False, tick: bool = True) -> None:
        """Consume one tick's worth of newly-appended records.

        `raw_lines` is the verbatim JSONL for those records (TailReader.last_raw).
        Optional so the state machine still unit-tests from records alone.

        `blocked` is "this session has a dialog up right now". It suppresses the
        idle backstop ONLY — an agent waiting on a human is silent by definition,
        so the one signal that says "this writer has stopped stamping stop_reason"
        cannot tell it apart from a wedge. Measured cost of not knowing: a turn
        finished `done` after 15 minutes carrying 936 characters of preamble while
        its dialog was still on screen, so the phone showed a completed chat whose
        answer never came. MAX_TICKS still bounds it, so a
        dialog nobody ever answers cannot hold a session open forever.

        `tick=False` is a fast pump between loop ticks (`pump_chat_bridges(fast=True)`):
        it consumes records like any step but is not a tick, so the backstops, which
        are counted in loop ticks, keep their meaning.
        """
        if self.done_reason == "capped":
            return   # settled: only its report is left
        if tick:
            self.ticks += 1
        if raw_lines and not self.transcript_truncated:
            self.raw_pending.extend(raw_lines)
        if new_records:
            self.idle_ticks = 0
        elif tick:
            self.idle_ticks += 1
        # In ORDER: a hand-back only ends the turn once every rider has been
        # received — one taken after this `end_turn` gets its own reply, which
        # ends with its own hand-back. Tool deltas are folded in order too, so
        # text written before the caller's tools landed is held, not streamed.
        for rec in new_records:
            if self.required_tools and apply_tools_delta(self.tools_seen, rec):
                self.tools_reported = True
            cap = limit_in_record(rec)
            texts = [] if cap else new_assistant_texts([rec], 0)
            if not cap and rec.get("type") == "assistant" and not is_resume_placeholder(rec):
                self.worked = True   # text, thinking or a tool call: the agent started
                self._release_cap()
            if texts:
                self.collected.extend(texts)
                (self.pending if self.tools_ready else self.held).extend(texts)
            if self.held and self.tools_ready:
                self.pending.extend(self.held)
                self.held.clear()
            text = received_prompt(rec) if self.riders or self.awaiting_prompt else None
            if text is not None:
                self.awaiting_prompt = False
                self._note_received(text)
            if cap:
                if self.awaiting_prompt:
                    continue   # this session's earlier work hit it; ours is still to come
                self.cap_text = cap
                if not self.awaiting_riders:
                    if not self.worked:
                        self.done_reason = "capped"
                        return
                    self._release_cap()
                    self.done_reason = "end_turn"
            elif hands_back_to_human(rec) and not self.awaiting_riders:
                self.done_reason = "end_turn" if self.tools_ready else "missing_tools"
        if self.done_reason == "missing_tools":
            self.held.clear()   # never relayed: it was written without the caller's tools
            return
        if self.done_reason != "end_turn":
            if self.idle_ticks >= IDLE_TICKS and not blocked:
                self.done_reason = "idle"
            elif self.ticks >= MAX_TICKS:
                self.done_reason = "max_ticks"
            if self.done_reason:
                self._release_cap()   # the only thing there is to show

    def _release_cap(self) -> None:
        """The turn has more than the notice, so the notice is part of its reply."""
        if self.cap_text:
            self.collected.append(self.cap_text)
            self.pending.append(self.cap_text)
            self.cap_text = ""

    @property
    def tools_ready(self) -> bool:
        """The session has a tool its confined profile works through, or there is
        nothing to check (a full-profile turn, or no tool list reported yet)."""
        if not self.required_tools or not self.tools_reported:
            return True
        return any(fnmatch.fnmatchcase(name, pat)
                   for name in self.tools_seen for pat in self.required_tools)

    @property
    def finished(self) -> bool:
        """Done AND fully delivered — undelivered text keeps the turn open so the
        next tick can retry it.

        Deliberately does NOT wait on `raw_pending`: the retained transcript is a
        derived artifact, the reply is the turn's actual product, and holding a
        finished turn open over a transcript flush would make a storage hiccup
        look like an agent still working. The pump makes a final flush attempt at
        finish time instead."""
        return bool(self.done_reason) and not self.pending

    @property
    def note(self) -> str:
        chars = len("\n\n".join(self.collected))
        rode = f"; {len(self.riders)} follow-up(s) delivered mid-turn" if self.riders else ""
        if self.done_reason == "missing_tools":
            mcp = sorted(n for n in self.tools_seen if n.startswith("mcp__"))
            return ("chat: the confined session has none of its profile's tools ("
                    + ", ".join(self.required_tools) + "); its MCP tools were: "
                    + (", ".join(mcp) or "none")
                    + ". The canopy-web MCP did not authenticate as the caller; "
                    f"reply ({chars} chars) withheld, not relayed")
        if self.done_reason == "capped":
            return ("This runner's Claude credential reached its usage limit, so nothing was "
                    f"done for this message: {self.cap_text.strip()[:300]}")
        if self.done_reason == "end_turn":
            return f"chat reply bridged ({chars} chars{rode})"
        return f"chat reply bridged ({chars} chars; ended on {self.done_reason}{rode})"
