"""Reading a session's transcript: the tail and scroll-back, which rows a
person typed, what a list shows (opening, last reply, activity), whether a
session is running, and asking a runner for a backfill.
"""
from __future__ import annotations

import bisect
import copy as _copy
import datetime as _dt
import json
import logging
import re
from dataclasses import dataclass

from canopy_transcript import BLOCK_STRIDE, contract
from django.db import transaction
from django.db.models import BooleanField, ExpressionWrapper, F, OuterRef, Q, Subquery
from django.db.models.fields.json import KT
from django.db.models.functions import MD5, Coalesce
from django.utils import timezone

from apps.agents.credentials import secret_requests
from apps.common import redact
from apps.harness import runner_requirements, runner_sync, sensitivity
from apps.harness.models import Turn, TurnEvent
from apps.mcp_apps_host import mcp_apps_views

from . import authorship, staleness, transcript_ingest
from .models import Message, Session, SessionSeen
from .transcript_noise import is_system_noise

logger = logging.getLogger(__name__)

# Ledger kinds we surface as transcript rows, and the Message role each maps to.
_ROLE_FOR_KIND = {
    "assistant": Message.ASSISTANT,
    "tool_start": Message.TOOL_USE,
    "tool_use": Message.TOOL_USE,
    "tool_end": Message.TOOL_RESULT,
    "tool_result": Message.TOOL_RESULT,
}

# --- Tail-first loading contract (Plan 2) ---------------------------------
# The server never ships a full transcript by default. SESSION_TAIL_DEFAULT is
# the single home for the tail size, shared by the REST handler and the WS
# snapshot so the two can't drift; SCROLLBACK_PAGE_DEFAULT is the "Load earlier"
# page size (aligned with apps/realtime's cursor-paging conventions).
#
# 60, not 20, because tool calls are rows: ~72% of a session's rows are
# tool_use/tool_result, so a 20-row tail would open on only 5 or 6 messages of
# conversation. 60 rows holds the conversational density at about 20 messages.
SESSION_TAIL_DEFAULT = 60
SCROLLBACK_PAGE_DEFAULT = 50
# Rows still count tool calls, and an agent's turn can be 50 of them: a 60-row
# tail of a tool-heavy session can hold 4 replies and none of the person's
# messages — one turn, with no sign of what was asked. So the
# default tail also reaches back to the start of the person's last few messages,
# up to a ceiling that keeps a tool-heavy session's open from shipping megabytes.
SESSION_TAIL_ASKS = 3
SESSION_TAIL_MAX = 300


def tail_messages(session: Session, limit: int | None = None):
    """The last `limit` messages, chronological, plus a backward cursor.

    Returns (messages, has_more_before, oldest_loaded_turn_index). This is what
    a client gets by default — enough to continue, never the whole history.
    The default reaches back to the person's last `SESSION_TAIL_ASKS` messages
    (rows a person typed, `Message.typed`) too, at most `SESSION_TAIL_MAX` rows;
    an explicit `limit` is exact.
    """
    if limit is None:
        limit = SESSION_TAIL_DEFAULT
        asks = (session.messages.filter(role=Message.USER, typed=True)
                .order_by("-turn_index").values_list("turn_index", flat=True)[:SESSION_TAIL_ASKS])
        if asks:
            reach = session.messages.filter(turn_index__gte=list(asks)[-1]).count()
            limit = max(limit, min(reach, SESSION_TAIL_MAX))
    newest_first = list(session.messages.order_by("-turn_index")[:limit])
    messages = list(reversed(newest_first))
    if not messages:
        return [], False, None
    oldest = messages[0].turn_index
    has_more = session.messages.filter(turn_index__lt=oldest).exists()
    return messages, has_more, oldest


def messages_before(session: Session, before: int, limit: int | None = None):
    """The window of up to `limit` messages immediately older than `before`
    (exclusive), chronological, plus whether anything older still exists.

    Returns (messages, has_more_before). Drives the scroll-back endpoint.
    """
    limit = SCROLLBACK_PAGE_DEFAULT if limit is None else limit
    newest_first = list(
        session.messages.filter(turn_index__lt=before).order_by("-turn_index")[:limit]
    )
    messages = list(reversed(newest_first))
    if not messages:
        return [], False
    has_more = session.messages.filter(turn_index__lt=messages[0].turn_index).exists()
    return messages, has_more


def _normalized_prompt(text: str) -> str:
    return authorship.as_sent(text or "").strip()


def program_prompts(session: Session) -> set[str]:
    """The prompts PROGRAMS delivered into this session, normalized.

    A USER row is whatever arrived on the human's side of the transcript, and
    not all of it was typed by a person: a scheduled turn (`/hal:turn`), an
    email turn, an MCP/API caller or a transfer preamble lands there too. The
    turns that drove the session say which: a chat send (`authorship.
    is_chat_send`) is a person, unless nobody typed it (`authorship.is_automatic`);
    every other turn on the session — a chat-bound
    one, or an agent turn the runner opened this session for (same agent and
    `session_key`, the `with_driving_turn` rule) — is a program, and its prompt
    is what its USER row reads.
    """
    from django.db.models import Q

    match = Q(chat_session_id=session.pk)
    binding = getattr(session, "runner_binding", None)
    if binding is not None and binding.session_key and session.agent_id:
        match |= Q(agent_id=session.agent_id, session_key=binding.session_key)
    turns = Turn.objects.filter(match).only(
        "prompt", "origin", "idempotency_key", "chat_session_id",
        "initiator_user_id", "initiator_contact_id", "initiator_kind", "origin_ref",
    )
    out = set()
    for t in turns:
        if not t.prompt or (authorship.is_chat_send(t) and not authorship.is_automatic(t)):
            continue
        out.add(_normalized_prompt(t.prompt))
        if authorship.is_automatic(t):
            # A laptop types it without its line breaks (`transcript_ingest._squash`).
            out.add(transcript_ingest._squash(_normalized_prompt(t.prompt)))
        # A move that planned to resume carries the prompt for a box that could not
        # (`handoff.settle`): the runner sends that one instead, and it is a program's too.
        cold = ((t.origin_ref or {}).get("handoff") or {}).get("cold_prompt") \
            if isinstance(t.origin_ref, dict) else None
        if isinstance(cold, str) and cold:
            out.add(_normalized_prompt(cold))
    return out


#: A user record's `promptSource` when a PROGRAM put it there: an agent's own
#: ScheduleWakeup/cron fire, a peer session's message, a task notification, the
#: usage-limit auto-continue. "typed", "queued" (typed while a turn ran) and
#: "sdk" are a person.
_PROGRAM_PROMPT_SOURCES = frozenset({"system"})

#: LAST-RESORT text shapes, used only for a row with no captured provenance (one
#: shipped before runners kept `content["record"]`): what the harness writes on
#: the human's side that no structural signal on the server can identify. Each
#: was checked against the transcripts' own flags.
#: A compaction summary may open with a preamble
#: ("<artifact-content-authored-by-others/>"), so it is looked for in a window.
_COMPACTION_SHAPE = "this session is being continued from a previous conversation"
_SHAPE_WINDOW = 400
_NOT_TYPED_PREFIXES = (
    "another claude session sent a message:",
    "your claude.ai usage limit has reset. continue the task",
    "[usage limit reached;",
    "[earlier usage-limit notes",
    "[cross-session delivery notice]",
    # Beside a person's attached image / around a local command: the person's
    # own words are a separate row; these are Claude Code's annotations.
    "[image: source: ",
    "<local-command-caveat>",
)
_NOT_TYPED_EXACT = ("continue from where you left off.",)
#: A tool-carried prompt shorter than this is not matched: "keep going" is as
#: likely typed as scheduled, and dropping a person's words is the worse error.
_DISPATCHED_MIN = 40
_TRUNCATION_MARK = "\n… [truncated "


def record_flags(message) -> dict | None:
    """The provenance a runner captured from the transcript record behind this
    row (`canopy_transcript.record_flags`), or None for a row shipped before
    runners captured it — the cue to fall back to `InjectedPrompts`."""
    content = getattr(message, "content", None)
    flags = content.get("record") if isinstance(content, dict) else None
    return flags if isinstance(flags, dict) else None


def typed_by_flags(flags: dict) -> bool:
    """Do the record's own flags say a person typed it? Not a slash command's
    or skill's injected body (`meta`, `source_tool_use_id`), not a subagent's
    record (`sidechain`), not a compaction summary, and not a prompt a program
    put there (`prompt_source` "system")."""
    return not (
        flags.get("meta") or flags.get("sidechain") or flags.get("compact_summary")
        or flags.get("source_tool_use_id")
        or flags.get("prompt_source") in _PROGRAM_PROMPT_SOURCES
    )


def is_loaded_text(message, injected: InjectedPrompts) -> bool:
    """Is this USER row text Claude Code loaded for the model rather than a message to it: a
    compaction summary, or a skill's or slash command's body? Narrower than "nobody typed it": a
    scheduled prompt or another session's message is one too (`prompt_source` "system"), and says
    what the agent was asked."""
    if message.role != Message.USER or getattr(message, "author", None):
        return False
    flags = record_flags(message)
    if flags is None:
        return injected.loaded(message)
    return bool(flags.get("compact_summary") or flags.get("source_tool_use_id")
                or (flags.get("meta") and flags.get("prompt_source") not in _PROGRAM_PROMPT_SOURCES))


class InjectedPrompts:
    """For rows WITHOUT captured provenance: what the session's own stored rows
    prove was injected rather than typed. Structural, from the server's copy of
    the transcript, and loaded lazily — a session whose rows all carry flags
    never pays for it.

    - `exact`/`prefixes`: every prompt a tool call carried (`input.prompt`;
      a prefix when the producer capped it). An
      agent's `ScheduleWakeup`/`CronCreate` fire and an `Agent`/`Task`
      dispatch arrive later as a user row with exactly that text.
    - `expansion_records`: the record ordinal straight after a `Skill` call's
      result, or after a `<command-name>` row — where Claude Code writes the
      skill's or slash command's whole body as a user record. (The command
      row itself is what the person typed and stays.)
    """

    def __init__(self, session: Session):
        self.session = session
        self._loaded = False

    def _load(self):
        if self._loaded:
            return
        rows = self.session.messages
        self.exact: set[str] = set()
        self.prefixes: list[str] = []
        for prompt in rows.filter(role=Message.TOOL_USE, content__input__has_key="prompt") \
                .values_list("content__input__prompt", flat=True):
            if not isinstance(prompt, str) or not prompt.strip():
                continue
            if _TRUNCATION_MARK in prompt:   # capped at the producer (rows.TOOL_INPUT_STR_MAX)
                self.prefixes.append(transcript_ingest._squash(prompt.split(_TRUNCATION_MARK, 1)[0]))
            else:
                self.exact.add(transcript_ingest._squash(prompt))
        skill_ids = [i for i in rows.filter(role=Message.TOOL_USE, content__name="Skill")
                     .values_list("content__id", flat=True) if i]
        skill_parents = list(rows.filter(role=Message.TOOL_RESULT, content__tool_use_id__in=skill_ids)
                             .values_list("turn_index", flat=True)) if skill_ids else []
        parents = skill_parents + list(rows.filter(role=Message.USER, plaintext__regex=r"^\s*<command-(message|name)>")
                        .values_list("turn_index", flat=True))
        self.expansion_records = {i // BLOCK_STRIDE + 1 for i in parents}
        # A skill RE-invoked in one session writes two records after its result:
        # a "(Re-invocation of /x …)" note, then the body.
        self.expansion_records |= {i // BLOCK_STRIDE + 2 for i in skill_parents}
        self._loaded = True

    def loaded(self, message) -> bool:
        """A skill's or command's body by its place, or a compaction summary by its shape."""
        self._load()
        return (message.turn_index // BLOCK_STRIDE in self.expansion_records
                or transcript_ingest._squash(_COMPACTION_SHAPE)
                in transcript_ingest._squash(message.plaintext or "")[:_SHAPE_WINDOW].lower())

    def injected(self, message) -> bool:
        self._load()
        if message.turn_index // BLOCK_STRIDE in self.expansion_records:
            return True
        text = transcript_ingest._squash(_normalized_prompt(message.plaintext))
        if len(text) >= _DISPATCHED_MIN and (
                text in self.exact or any(len(p) >= 150 and text.startswith(p) for p in self.prefixes)):
            return True
        return _harness_shaped(text)


def _harness_shaped(text: str) -> bool:
    """Does `text` (already `_squash`ed) carry one of the harness's own shapes —
    a compaction summary, a peer message, an auto-continue? The last-resort
    test for a row with no captured provenance."""
    # `_squash` is whitespace-BLIND (see its docstring), so the shapes are too.
    head = text[:_SHAPE_WINDOW].lower()
    return (transcript_ingest._squash(_COMPACTION_SHAPE) in head
            or any(head.startswith(transcript_ingest._squash(p)) for p in _NOT_TYPED_PREFIXES)
            or head in {transcript_ingest._squash(e) for e in _NOT_TYPED_EXACT})


#: A `/model` slash-command row and nothing else. On a runner the ACP adapter writes
#: one at the start of every resumed turn, re-applying the model the claim sent
#: (claude-agent-acp's `session-model.js` calls `setModel`, which Claude Code records
#: as `/model`), and hides it from its own replay (`REPLAY_HIDDEN_COMMANDS`). No
#: person typed it, and on a person's own machine it changes nothing they said.
_MODEL_SWITCH = re.compile(
    r"\s*<command-name>/model</command-name>\s*<command-message>[^<]*</command-message>"
    r"\s*(<command-args>[^<]*</command-args>\s*)?")


def is_model_switch(text: str | None) -> bool:
    """Is this row only a `/model` command (`_MODEL_SWITCH`)?"""
    return bool(text) and _MODEL_SWITCH.fullmatch(text) is not None


#: Claude Code logs a slash command as tags around its name and its arguments, in either order of name and message.
_COMMAND_LINE = re.compile(r"\s*(?:<command-message>[^<]*</command-message>\s*)?<command-name>([^<]*)</command-name>\s*"
                           r"(?:<command-message>[^<]*</command-message>\s*)?"
                           r"(?:<command-args>((?:(?!</command-args>).)*)</command-args>\s*)?", re.DOTALL)


def command_as_sent(line: str | None) -> str:
    """A transcript's user line as it was sent: a slash command's row ("/ada:turn --thread x") without the tags Claude Code
    puts around its name and arguments; any other line as it is."""
    command = _COMMAND_LINE.fullmatch(line or "")
    return f"{command[1].strip()} {(command[2] or '').strip()}".strip() if command is not None else line or ""


def is_human_input(message, program: set[str], injected: InjectedPrompts | None = None) -> bool:
    """Is this row something a person typed?

    A USER row, not harness noise (`is_system_noise` — re-applied on read, since
    rows persisted before a prefix was added still carry it), and then:

    1. **Provenance, when captured** (`record_flags`): the transcript record's
       own flags decide — they are the ground truth, see `typed_by_flags`.
    2. **Otherwise the session's own rows** (`InjectedPrompts`): a prompt a
       tool call carried, a skill/command body, and — last resort — the text
       shapes of a compaction summary, peer message or auto-continue.

    Either way a row attributed to a person (`author`) is theirs, one attributed to an agent's
    session (`authorship.automatic_name`) is nobody's typing, and one whose
    text is a program's prompt (a scheduled/email turn, an API caller) is not.
    """
    if getattr(message, "role", None) != Message.USER:
        return False
    text = message.plaintext or ""
    if is_system_noise(text) or is_model_switch(text):
        return False
    flags = record_flags(message)
    if flags is not None:
        if not typed_by_flags(flags):
            return False
    elif injected is not None and injected.injected(message):
        return False
    author = getattr(message, "author", None)
    if author:
        return not authorship.automatic_name(author)
    command = command_as_sent(text)
    if command != text:
        # A schedule's `/ada:turn …` is stored in tags, so it never reads as the prompt that was sent.
        sent = transcript_ingest._squash(_normalized_prompt(command))
        return all(transcript_ingest._squash(p) != sent for p in program)
    said = _normalized_prompt(text)
    return said not in program and transcript_ingest._squash(said) not in program


def is_automatic(message) -> bool:
    """Is this a stored USER row that no person typed (`Message.typed` False)?

    Only a saved `Message` answers yes: an unsaved send's echo (`send.py`'s
    transient row, pk `transient:…`) and a local session's tail (`TailMessage`)
    have not been judged, and a person's words drawn as automatic is the worse
    error than the reverse."""
    if not isinstance(message, Message) or message.role != Message.USER:
        return False
    if message.pk is None or str(message.pk).startswith("transient:"):
        return False
    # A `/model` row stored as typed before `is_human_input` knew it is folded too.
    return not message.typed or is_model_switch(message.plaintext)


def mark_typed(session: Session, turn_indices) -> int:
    """Set `Message.typed` on those of `session`'s USER rows at `turn_indices` that
    a person typed (`is_human_input`). Run once as rows are stored, so every
    reader of "what the person said" asks the column instead of re-deciding.
    Returns how many rows were marked."""
    indices = list(turn_indices)
    if not indices:
        return 0
    rows = list(session.messages.filter(role=Message.USER, turn_index__in=indices, typed=False))
    if not rows:
        return 0
    program = program_prompts(session)
    injected = InjectedPrompts(session)
    ids = [m.pk for m in rows if is_human_input(m, program, injected)]
    if ids:
        Message.objects.filter(pk__in=ids).update(typed=True)
    return len(ids)


def human_inputs(session: Session, *, after: int | None = None, limit: int = SCROLLBACK_PAGE_DEFAULT):
    """What PEOPLE typed into this session, oldest first, `limit` at a time.

    Returns (messages, next_cursor, source). `after` is an exclusive turn_index
    cursor (None = from the start); `next_cursor` is the turn_index to pass back,
    or None when nothing later exists. Tool results, the agent's own output,
    system rows, harness records and program prompts are all excluded — see
    `is_human_input`.

    A session with no durable rows yet (a local runner session before its
    backfill) answers from the binding's rolling tail, source "tail", unpaged.
    """
    if after is None and not session.messages.exists():
        program = program_prompts(session)
        tail = [m for m in tail_as_messages(session, getattr(session, "runner_binding", None))
                if is_human_input(m, program)]
        return tail[-limit:], None, "tail"
    out: list = []
    for m in view_rows(session, USERINPUT, after=after):      # the `userinput` view of the core read
        out.append(m)
        if len(out) == limit:
            break
    if len(out) < limit:
        return out, None, "transcript"
    cursor = out[-1].turn_index
    more = session.messages.filter(role=Message.USER, turn_index__gt=cursor).exists()
    return out, (cursor if more else None), "transcript"


#: What an embedded widget never receives: the agent's tool calls and their
#: results. A widget's visitor asked a question and wants the answer; which MCP
#: tools ran, with what arguments, is noise to them and often a page of JSON.
#: Not a host option — a widget cannot ask for them. The transcript keeps every
#: call, and canopy's own chat page shows them.
WIDGET_HIDDEN_ROLES = frozenset({Message.TOOL_USE, Message.TOOL_RESULT})


def for_widget(messages):
    """`messages` as an embedded widget may see them — without tool rows.

    Except a tool result that carries an MCP Apps View (`app`, set by
    `mcp_apps_host.mcp_apps_views.annotate`): the View IS the host's UI for the person
    on the page, so it reaches the widget — stripped to its call id, never the
    raw result (the View reads what it needs as the viewer)."""
    from apps.mcp_apps_host.mcp_apps_views import strip_for_widget

    return [strip_for_widget(m) if getattr(m, "app", None) else m for m in messages
            if getattr(m, "role", None) not in WIDGET_HIDDEN_ROLES or getattr(m, "app", None)]


#: How much of a conversation's first message a list shows to name it.
OPENING_CHARS = 140


def first_typed(session):
    """The first row a person typed into `session` (`Message.typed`), or None —
    what names a conversation (`opening_of`, `autotitle`)."""
    return session.messages.filter(role=Message.USER, typed=True).order_by("turn_index").first()


def with_opening(sessions):
    """`sessions` annotated with `_opening`: the text of the first message a
    person typed into each (`Message.typed`), in the same query — a list of fifty
    must not become fifty-one."""
    first = (
        Message.objects.filter(session=OuterRef("pk"), role=Message.USER, typed=True)
        .order_by("turn_index")
        .values("plaintext")[:1]
    )
    return sessions.annotate(_opening=Subquery(first))


def opening_of(session) -> str:
    """What the person first asked, as a list names a conversation.

    A widget's session title is canopy's, not the visitor's, and reads as noise
    to them; the question they typed is the name they would recognise. Only the
    first paragraph: the widget appends the page's context block to the opening
    message after a blank line, and that is canopy talking, not the person.
    """
    text = (getattr(session, "_opening", None) or "").strip()
    text = " ".join(text.split("\n\n", 1)[0].split())
    return text if len(text) <= OPENING_CHARS else text[: OPENING_CHARS - 1].rstrip() + "…"


_SPOKEN_ROLES = (Message.USER, Message.ASSISTANT)


def with_last_reply(sessions):
    """`sessions` annotated with `_last_speaker` (role of the newest user/agent
    row) and `_last_reply` (text of the newest agent row) — the supervisor feed's
    "is it my turn, and what did it say?", in the same query as the list."""
    # Only a row a PERSON typed is their turn: a compaction summary, a skill body
    # or a program's prompt is a USER row too, and counting it left a finished
    # session reading as "the agent owes you a reply" — off Home for good.
    spoken = (
        Message.objects.filter(session=OuterRef("pk"))
        .filter(Q(role=Message.ASSISTANT) | Q(role=Message.USER, typed=True))
        .exclude(plaintext="")
        .order_by("-turn_index")
    )
    return sessions.annotate(
        _last_speaker=Subquery(spoken.values("role")[:1]),
        _last_reply=Subquery(spoken.filter(role=Message.ASSISTANT).values("plaintext")[:1]),
    )


def with_driving_turn(sessions):
    """`sessions` annotated with `_turn_mode` / `_turn_origin` / `_turn_by_agent`:
    the mode, origin and starter of the FIRST claimed turn that drove each one
    (`staleness.first_driving_turn`). A session's mode is fixed when it starts
    (apps/harness/turn_mode.py), so the feed's "did it run on its own?"
    (`staleness.ran_on_its_own`) and the list's mode badge read how it started,
    not whoever replied last. `_turn_runner_name` is the runner that claimed its
    newest turn."""
    first = staleness.first_driving_turn()
    return sessions.annotate(
        _turn_mode=Subquery(first.values("turn_mode")[:1]),
        _turn_origin=Subquery(first.values("origin")[:1]),
        _turn_by_agent=Subquery(first.values("_by_agent")[:1]),
        _turn_runner_name=Subquery(
            staleness.driving_turns().exclude(claimed_by=None)
            .order_by("-claimed_at").values("claimed_by__name")[:1]
        ),
    )


def with_seen_by(sessions, viewer):
    """`sessions` annotated `_seen_at`: when `viewer` last opened each (`SessionSeen`)."""
    return sessions.annotate(_seen_at=Subquery(
        SessionSeen.objects.filter(session=OuterRef("pk"), user=viewer).values("seen_at")[:1]))


def _with_turns(sessions, *, reply: bool):
    """`sessions` annotated with WHICH turns say what a list row tells: the first claimed one
    (`_first_turn`, `staleness.first_driving_turn`), the last one a runner claimed (`_claimed_turn`),
    the first that came on mail a team address fanned out (`_mail_turn`) and, for the feed, the newest
    (`_newest_turn`). Ids only, each found once: `prime_page` then reads those turns, where a column
    apiece was a correlated subquery that found the same turn again (fifteen for every row)."""
    turns = staleness.driving_turns()
    # `origin_ref.via`: apps/mail stamps every agent's copy with it, and a later round lands in the
    # same sessions.
    mail = turns.filter(origin=Turn.ORIGIN_EMAIL, origin_ref__has_key="via").order_by("created_at")
    sessions = sessions.annotate(
        _first_turn=Subquery(staleness.first_driving_turn().values("pk")[:1]),
        _claimed_turn=Subquery(turns.exclude(claimed_by=None).order_by("-claimed_at").values("pk")[:1]),
        _mail_turn=Subquery(mail.values("pk")[:1]),
        _team_mail_team=F("workspace__display_name"),
    )
    return sessions.annotate(
        _newest_turn=Subquery(turns.order_by("-created_at").values("pk")[:1])) if reply else sessions


def _turn_facts(ids) -> dict:
    """{turn id: what a list row says of it}, one query for a page's turns."""
    from apps.harness import drills  # noqa: PLC0415 — drills reaches harness services

    rows = Turn.objects.filter(pk__in=ids).annotate(
        by_agent=ExpressionWrapper(staleness.started_by_agent_q(), output_field=BooleanField()),
        drill=ExpressionWrapper(drills.drill_turn_q(), output_field=BooleanField()),
        via=KT("origin_ref__via"), message=KT("origin_ref__message_id"),
    )
    return {r["pk"]: r for r in rows.values(
        "pk", "turn_mode", "origin", "status", "created_at", "finished_at", "claimed_by__name",
        "by_agent", "drill", "via", "message")}


def _turn_marks(ids) -> tuple[set, set]:
    """(collided, stopped) among these turns, one query for a page's newest ones. Collided: the emdash
    session's prompt held unsent text (the runner posts a `collision` status event, then fails the turn
    undelivered). Stopped: somebody pressed stop, `cancel_requested` on a running one, a status event
    naming who (`by`) on a queued one (`harness.services.stopped_by`)."""
    collided, stopped = set(), set()
    events = TurnEvent.objects.filter(turn_id__in=ids).filter(
        Q(kind="cancel_requested") | Q(kind="status", payload__has_key="by")
        | Q(kind="status", payload__status="collision"))
    for turn, kind, payload in events.values_list("turn_id", "kind", "payload"):
        if kind == "cancel_requested" or "by" in payload:
            stopped.add(turn)
        if kind == "status" and payload.get("status") == "collision":
            collided.add(turn)
    return collided, stopped


def prime_page(rows, *, reply: bool, viewer=None) -> list:
    """A ranked, clamped page of sessions given what `session_out` reads beyond its own row: the
    opening (`with_opening`), the first claimed turn's mode, origin and starter and the last claimed
    one's runner (`with_driving_turn`'s names), and the team email it came from (`team_mail.bundle_of`).
    For the feed also `with_last_reply`'s and what `feed.attention` reads of the newest turn, with
    `_prompt_blocked`: that turn FAILED because the session's prompt held unsent text, so the feed
    offers "Discard it and send" (`SendIn.clear_prompt`) on that card only. A few queries for the page,
    asked of the rows the list SHOWS, not of every row it ranked. `viewer`: whose `SessionSeen` the
    rows carry (`_seen_at`)."""
    rows = list(rows)
    if not rows:
        return rows
    names = ["_opening", "_first_turn", "_claimed_turn", "_mail_turn", "_team_mail_team"]
    qs = _with_turns(with_opening(Session.objects.filter(pk__in=[s.pk for s in rows])), reply=reply)
    if reply:
        qs = with_last_reply(qs)
        names += ["_newest_turn", "_last_speaker", "_last_reply"]
        if getattr(viewer, "pk", None) is not None:
            qs = with_seen_by(qs, viewer)
            names.append("_seen_at")
    got = {r["pk"]: r for r in qs.values("pk", *names)}
    pk = Turn._meta.pk.to_python  # the annotation is a raw subquery value: text on SQLite
    roles = ("_first_turn", "_claimed_turn", "_mail_turn", *(("_newest_turn",) if reply else ()))
    turn_of = {(sid, role): pk(row[role]) for sid, row in got.items() for role in roles if row[role] is not None}
    facts = _turn_facts(set(turn_of.values())) if turn_of else {}
    newest = {t for (_, role), t in turn_of.items() if role == "_newest_turn"}
    collided, stopped = _turn_marks(newest) if newest else (set(), set())
    for s in rows:
        row = got.get(s.pk, {})
        for name in names:
            setattr(s, name, row.get(name))
        first, claimed, mail, last = (
            facts.get(turn_of.get((s.pk, role))) or {}
            for role in ("_first_turn", "_claimed_turn", "_mail_turn", "_newest_turn"))
        s._turn_mode, s._turn_origin = first.get("turn_mode"), first.get("origin")
        s._turn_by_agent, s._turn_runner_name = first.get("by_agent"), claimed.get("claimed_by__name")
        s._team_mail_via, s._team_mail_message = mail.get("via"), mail.get("message")
        if reply:
            s._newest_turn_status, s._newest_turn_at = last.get("status"), last.get("created_at")
            s._newest_turn_finished_at = last.get("finished_at")
            s._newest_turn_stopped = last.get("pk") in stopped
            s._newest_turn_drill = bool(last.get("drill"))
            # It answered mail, on its own. In a team email's session that is `feed.ANSWERED_BY_EMAIL`:
            # not asked of `via`, since a reply-all names each agent too, and that copy has none.
            s._newest_turn_auto_mail = (
                last.get("origin"), last.get("turn_mode"), last.get("status")) == (Turn.ORIGIN_EMAIL, "auto", Turn.DONE)
            s._prompt_blocked = last.get("pk") in collided and last.get("status") == Turn.FAILED
    if reply:
        # Who holds a fault on each (`feed.Facts.investigation`): one query for the page.
        from . import faults  # noqa: PLC0415 — faults reads feed, which reads this module

        faults.mark_investigations(rows)
        # Whose a failed newest turn is, and whether canopy picks it up by itself.
        faults.mark_failed(rows)
        # Managed children still running (`feed.Facts.children_working`): one query.
        from . import session_state  # noqa: PLC0415 — session_state reads this module

        session_state.prime_children_working(rows)
        # Managed children whose question their parent has: one query, when there is one.
        session_state.prime_asked_parent(rows)
    return rows


def last_reply_of(session, binding) -> tuple[str, bool]:
    """(the agent's last reply, did the agent have the last word) for one session (needs
    `with_last_reply` for web chats). Tool and system rows are not speech.

    The reply is WHOLE, never trimmed: the feed renders it in place, and a cap
    here (it was 2400 chars) cut off the end of every long answer with no way to
    expand past it. The list sends it only when it is the person's turn
    (`session_row.session_out`), which is what bounds the payload.

    The runner-reported tail wins when there is one: a discovered session holds
    no Message rows until somebody opens it, and the tail is refreshed on every
    report — so an emdash task that finished while nobody watched still shows
    what it said. Read from its end and only as far back as the agent's last words: a
    list asks this of every row, and judging a whole tail's prompts (`_tail_injected`) was
    the most Python any row of it cost.
    """
    last_word, any_row = None, False
    for m in _tail_newest_first(session, binding):
        any_row = True
        if _spoken_in_tail(m):
            last_word = last_word or m.role
            if m.role == Message.ASSISTANT:
                return m.plaintext.strip(), last_word == Message.ASSISTANT
    speaker = getattr(session, "_last_speaker", None)
    if any_row or speaker is None:
        return "", False
    return (getattr(session, "_last_reply", None) or "").strip(), speaker == Message.ASSISTANT


def person_spoke_last(session, binding) -> bool:
    """The newest spoken row is one a person typed — the same reading as
    `last_reply_of` (tail first, else `with_last_reply`), and False when nobody
    has said anything yet."""
    any_row = False
    for m in _tail_newest_first(session, binding):
        any_row = True
        if _spoken_in_tail(m):
            return m.role == Message.USER
    return not any_row and getattr(session, "_last_speaker", None) == Message.USER


def _spoken_in_tail(message) -> bool:
    return (message.role in _SPOKEN_ROLES and bool((message.plaintext or "").strip())
            and not _tail_injected(message))


def _tail_injected(message) -> bool:
    """A tail USER row the harness wrote, not the person: by the record's own
    flags when the runner shipped them, else by its text shape (`with_last_reply`
    asks `typed` for the same question on stored rows)."""
    if message.role != Message.USER:
        return False
    flags = record_flags(message)
    if flags is not None:
        return not typed_by_flags(flags)
    return _harness_shaped(transcript_ingest._squash(_normalized_prompt(message.plaintext)))


def all_messages(session: Session):
    """Every message, chronological — the explicit "load full session" escape
    hatch. Returns (messages, has_more_before=False, oldest_turn_index)."""
    messages = list(view_rows(session, FULL))
    if not messages:
        return [], False, None
    return messages, False, messages[0].turn_index


# --- The core read: one function, named views -------------------------------
# Anything that reads a session's words as a whole (the session page with
# `?view=`, the brain, a preview of the brain) names a view here instead of
# hand-rolling its own walk. Widest first; each is a subset of the one before.

FULL, CONVERSATION, USERINPUT, OPENING = "full", "conversation", "userinput", "opening"
#: Every view, widest first: `full` every stored row, tool calls and results included;
#: `conversation` user and assistant text with harness noise dropped; `userinput` what
#: people typed (`is_human_input`); `opening` the first few typed lines, short.
VIEWS = (FULL, CONVERSATION, USERINPUT, OPENING)
#: How much of a session `opening` shows: enough to say what it was about.
OPENING_LINES, OPENING_LINE_CHARS = 6, 600


def narrower(a: str, b: str) -> str:
    """The narrower of two views."""
    return VIEWS[max(VIEWS.index(a), VIEWS.index(b))]


def view_rows(session: Session, view: str, *, after: int | None = None):
    """The stored rows of `session` in `view`, oldest first, past `after` (an
    exclusive turn_index). Rows as stored: `opening` caps the count here and
    the length in `read`/`view_messages`."""
    if view not in VIEWS:
        raise ValueError(f"no such view {view!r}")
    rows = session.messages.order_by("turn_index")
    if after is not None:
        rows = rows.filter(turn_index__gt=after)
    if view == FULL:
        yield from rows.iterator(chunk_size=200)
        return
    if view == CONVERSATION:
        for m in rows.filter(role__in=_SPOKEN_ROLES).iterator(chunk_size=200):
            text = (m.plaintext or "").strip()
            if text and not (m.role == Message.USER and is_system_noise(text)):
                yield m
        return
    program, injected = program_prompts(session), InjectedPrompts(session)
    served = 0
    for m in rows.filter(role=Message.USER).iterator(chunk_size=200):
        if (view == USERINPUT or (m.plaintext or "").strip()) and is_human_input(m, program, injected):
            yield m
            served += 1
            if view == OPENING and served >= OPENING_LINES:
                return


def scrubbed(message):
    """A copy of `message` with secrets scrubbed from its words and its content
    (`common.redact`): THE scrub every scrubbed read of a transcript row uses."""
    c = _copy.copy(message)
    c.plaintext, c.content, _n = redact.redact_turn(message.plaintext or "", message.content)
    return c


def view_messages(session: Session, view: str) -> list:
    """`session`'s rows in `view` as `Message`s (for a serializer that renders
    rows): `opening`'s lines cut short, on copies."""
    rows = list(view_rows(session, view))
    if view != OPENING:
        return rows
    out = []
    for m in rows:
        c = _copy.copy(m)
        c.plaintext = (m.plaintext or "").strip()[:OPENING_LINE_CHARS]
        out.append(c)
    return out


@dataclass(frozen=True)
class ReadResult:
    """One page of a session in a view. `next_after` is the turn_index to pass
    back as `after` when `truncated`; None when the view is read to its end.
    `through` is the last row the page got past, shown or skipped (None: no row).
    `repeats` is how many second copies it skipped (`read`'s `skip_repeats`)."""

    view: str
    messages: list
    truncated: bool
    chars: int
    next_after: int | None
    through: int | None = None
    repeats: int = 0


def _author(author) -> dict | None:
    if not isinstance(author, dict):
        return None
    for key in ("user_id", "contact_id"):
        if author.get(key) is not None:
            return {key: author[key], "name": author.get("name") or ""}
    if authorship.automatic_name(author):     # an agent's session wrote it (`authorship.author_of`)
        return {k: author[k] for k in ("name", "agent") if author.get(k)}
    return None


def _tool_name(session, call_id, names: dict) -> str:
    if call_id not in names:
        names[call_id] = (session.messages.filter(role=Message.TOOL_USE, content__id=call_id)
                          .values_list("content__name", flat=True).first() or "")
    return names[call_id] or ""


def _row(session, m, view: str, names: dict) -> dict:
    content = m.content if isinstance(m.content, dict) else {}
    text = (m.plaintext or "").strip()
    row = {"index": m.turn_index, "role": m.role, "text": text, "author": _author(m.author)}
    if m.role == Message.TOOL_USE:
        names[content.get("id") or ""] = content.get("name") or ""
        row["tool"] = {"name": content.get("name") or ""}
        if not text and content.get("input") is not None:
            row["text"] = json.dumps(content["input"], ensure_ascii=False, sort_keys=True, default=str)
    elif m.role == Message.TOOL_RESULT:
        call_id = content.get("tool_use_id") or ""
        row["tool"] = {"name": _tool_name(session, call_id, names) if call_id else ""}
    if view == OPENING:
        row["text"] = row["text"][:OPENING_LINE_CHARS]
    return row


def repeated_rows(session: Session) -> set[int]:
    """The `turn_index` of each row that is a second copy of an earlier one, however it got
    there: a file stored again further up the session, a new file that opens with the old
    one's history, or a file that repeats its own records.

    A tool call's id is unique, so one seen again marks a copy and how far it sits from
    each earlier one. A row is a copy only when the row one of those distances back is
    identical (role, words, tool call), so the same words said twice are never one. Every
    earlier one counts, not only the first: two files that share a history and take turns
    each end their own way, and such an ending is found only in that file's own last copy."""
    held: dict[str, list[int]] = {}         # tool call id -> the rows that hold it
    marks: list[tuple[int, str]] = []       # (row, its call), for each call seen before
    for index, call in (session.messages.filter(role=Message.TOOL_USE).order_by("turn_index")
                        .values_list("turn_index", "content__id")):
        if not call:
            continue
        if call in held:
            marks.append((index, call))
        held.setdefault(call, []).append(index)
    if not marks:
        return set()
    rows = {index: key for index, *key in session.messages.order_by().values_list(
        "turn_index", "role", MD5("plaintext"), "content__id", "content__tool_use_id")}
    at = [index for index, _ in marks]
    out = set()
    for index, key in rows.items():
        i = bisect.bisect_left(at, index)
        # The copy's marks on either side of the row: its first and last rows have one.
        if any(rows.get(index - (mark - earlier)) == key for mark, call in marks[max(i - 1, 0):i + 1]
               for earlier in held[call][:bisect.bisect_left(held[call], mark)]):
            out.add(index)
    return out


def read(session: Session, *, view: str = FULL, scrub: bool = False, after: int | None = None,
         max_chars: int | None = None, limit: int | None = None, shape=None, measure=None,
         skip_repeats: bool = False) -> ReadResult:
    """THE read of a session's words, in a named view (`VIEWS`), oldest first.

    Each row is `{index, role, text, author, tool?}`: `author` is
    `{user_id|contact_id, name}` or None, `tool` `{name}` on a tool call or its
    result (a call's text is its input). `scrub` runs `scrubbed` on every row.
    Pages by `after` (an exclusive turn_index) and `max_chars` / `limit`, never
    splitting a row: the first row of a page always comes, however long. `shape(row, message)`, when given, reshapes
    each row (e.g. clips it) before it is counted against `max_chars`; `measure(row)` says what a row counts for
    (default: the length of its text). `skip_repeats` leaves out second copies (`repeated_rows`)."""
    out, chars, names = [], 0, {}
    last = through = None
    skipped = 0
    repeats = repeated_rows(session) if skip_repeats else ()
    for m in view_rows(session, view, after=after):
        if m.turn_index in repeats:
            through = m.turn_index
            skipped += 1
            continue
        row = _row(session, scrubbed(m) if scrub else m, view, names)
        if shape is not None:
            row = shape(row, m)
        size = measure(row) if measure is not None else len(row["text"])
        if out and ((max_chars is not None and chars + size > max_chars)
                    or (limit is not None and len(out) >= limit)):
            return ReadResult(view, out, True, chars, last, last, skipped)
        out.append(row)
        chars += size
        last = through = m.turn_index
    return ReadResult(view, out, False, chars, None, through, skipped)


# FALLBACK signal only: a binding whose runner cannot say what its engine is doing
# is called "running" when it was interacted with this recently — the transcript-tail
# freshness OpenSessions once derived client-side. It infers work from writes, so it
# is wrong in both directions whenever a session is quiet for a reason: a turn inside
# a long tool call writes nothing for minutes and reads as FINISHED, and a turn that
# just stopped keeps reading as RUNNING until the window expires. Preferred, when the
# runner reports it, is the engine's own flag — see `is_session_running`.
RUNNING_WINDOW = _dt.timedelta(seconds=120)

# `RunnerBinding.agent_status` values that mean the engine is mid-turn. Anything else
# non-blank means it is not (emdash says "awaiting-input"); blank means "unknown".
WORKING_STATUSES = frozenset({"working"})


def is_session_running(binding) -> bool:
    """True when a live runner is actively working this session right now.

    Asks the ENGINE first: emdash sets `agent_status` when it starts and stops driving
    a conversation, so a reported value is an observation of the session's actual state
    rather than an inference from writes. Its "not working" answer counts too — that is
    what retires the badge the moment a turn ends instead of two minutes later — EXCEPT
    where the runner has explicitly dissented (`agent_status_stale`). emdash reaches
    "working" only via Claude Code's UserPromptSubmit hook, so nothing short of a human
    typing can ever move the flag back: a turn that ended only to hand off to a
    background subagent leaves it pinned at "completed" while the session churns on.
    The dissent is the runner reporting that the session kept WRITING after the flag
    said it had stopped, which no genuinely finished turn does.

    Only when the runner cannot answer (blank: an older runner, a cloud runner with no
    emdash, a drifted schema) does this fall back to RUNNING_WINDOW, whose false
    negative is the whole reason the engine flag exists: a session sitting in a long
    tool call stops writing, so a list showing it as plain "12m ago" reads as finished
    while it is mid-turn.

    A runner that has gone offline is never running whatever it last reported — its
    answer describes a box that is no longer there to be believed.

    Nor is a session its runner has stopped reporting, however online the box is. The
    engine flag is written only by the report that carries this session, which stamps
    `live_seen_at` in the same write, so the flag is exactly as old as that stamp. Once
    a session drops out of the report (its emdash task deleted, the session archived)
    nothing ever writes the flag again: a "working" it last said stays frozen on the
    binding for good, and read as "running now" it ranks a months-old archived session
    above today's work in every running-first list (the session list, an agent's
    Overview). Only the report-carried flag is gated: the RUNNING_WINDOW fallback is
    already a recency test.
    """
    from apps.harness.models import Runner  # framework->framework; lazy to avoid import cycle

    if binding is None or binding.runner_id is None:
        return False
    if binding.runner.live_status != Runner.ONLINE:
        return False
    if binding.agent_status and not (binding.live_seen_at
                                     and binding.live_seen_at >= staleness.stale_cutoff()):
        return False
    return engine_says_running(binding)


def engine_says_running(binding) -> bool:
    """`is_session_running` without its liveness check: what the binding's last
    report says the engine is doing. For a caller that has already decided the
    runner is there to be believed — a transfer asks it of a PAUSED box too,
    since a pause stops new work, not a turn already under way."""
    if binding.agent_status:
        if binding.agent_status in WORKING_STATUSES:
            # An API error (a usage limit, a 500) ends the turn without a `Stop` hook, so
            # emdash's flag stays "working" over an idle session until someone types: the
            # badge never clears, and Stop and transfer both refuse. The stored transcript
            # says it outright: its last word is the error (`content.api_error`).
            return not ended_in_api_error(binding.session_id)
        # The flag says stopped and the runner disagrees, having watched the session
        # keep writing AFTER it said so. Believe the writes: emdash's flag has no path
        # back to "working" that does not go through a human typing, so a turn that
        # ended only to hand off to a background subagent stays "completed" for the
        # rest of the session. See RunnerBinding.agent_status_stale.
        return bool(binding.agent_status_stale)
    ts = binding.last_interacted_at
    return bool(ts and (timezone.now() - ts) <= RUNNING_WINDOW)


_CONVERSATION_ROLES = (Message.USER, Message.ASSISTANT, Message.TOOL_USE, Message.TOOL_RESULT)


def ended_in_api_error(session_id) -> bool:
    """Whether the last thing `session_id`'s conversation said is Claude Code's API error
    (`content.api_error`, flagged by the runner): the turn is over, whatever a hook-driven
    flag still claims. A prompt sent after it is a newer row, so new work reads as running."""
    if session_id is None:
        return False
    last = (Message.objects.filter(session_id=session_id, role__in=_CONVERSATION_ROLES)
            .order_by("-turn_index").values_list("content", flat=True).first())
    return isinstance(last, dict) and bool(last.get("api_error"))


#: The roles a transcript row may have — the contract's (`canopy_transcript.contract`),
#: which `tests/test_transcript_contract.py` holds equal to `Message.ROLE_CHOICES`.
_BACKFILL_ROLES = contract.ROLES


def last_message_at():
    """Each session's newest message's time, as a correlated subquery.

    "Newest" is by `turn_index`, the order the conversation happened in — the
    same rule every other "latest" read uses (`with_last_reply`, the tail). Not
    the newest INSERT: a backfill writes old history now, and that is not
    activity.

    Not `Max("messages__created_at")`: that joins every message row into the
    query and groups them back down, a sequential scan of the message table on
    every session-list call. This is one probe per session on the
    (session, turn_index) unique index.

    A mail thread's anchor session holds no messages (the work runs in another
    session), so there it is its newest turn's time: the last mail that came in."""
    turns = Turn.objects.filter(chat_session=OuterRef("pk"))
    return Coalesce(
        Subquery(Message.objects.filter(session=OuterRef("pk")).order_by("-turn_index").values("created_at")[:1]),
        Subquery(turns.order_by("-created_at").values("created_at")[:1]),
    )


def with_activity(sessions):
    """Annotate `_last_msg_at` and `_activity`: `last_activity_at`'s rule (binding >
    newest message > created) in SQL, so a list can window, sort or aggregate on it.
    The one SQL spelling, for the session list and the workspace health dashboard."""
    return sessions.annotate(_last_msg_at=last_message_at()).annotate(
        _activity=Coalesce("runner_binding__last_interacted_at", "_last_msg_at", "created_at"))


def prime_last_message(rows) -> list:
    """`rows` (sessions in hand, each with its `runner_binding` read), each given `_last_msg_at` where
    `last_activity_at` needs it: a row whose runner reports its activity never asks. One read for
    the lot, instead of a subquery per row of the list's own query."""
    rows = list(rows)
    ask = [s for s in rows if getattr(getattr(s, "runner_binding", None), "last_interacted_at", None) is None]
    at = dict(Session.objects.filter(pk__in=[s.pk for s in ask]).annotate(_last_msg_at=last_message_at())
              .values_list("pk", "_last_msg_at")) if ask else {}
    for s in ask:
        s._last_msg_at = at.get(s.pk)
    return rows


def last_activity_at(session, binding):
    """When this session last DID something — not when its row was created.

    A runner-discovered session's row is created the moment the report sweep first
    sees it, so `created_at` is "when canopy first noticed you", identical for every
    session in that sweep. Rendering it made a long-dead repo and a live one both
    read "4h ago". The real signal is the binding's `last_interacted_at` (the runner
    reports it every tick); web sessions fall back to their newest message, then to
    creation. Only a box that reports its sessions stamps it, so whatever moves a
    binding to another runner clears it. `_last_msg_at` is annotated by the callers so this stays N+1-free.
    """
    if binding is not None and binding.last_interacted_at:
        return binding.last_interacted_at
    return getattr(session, "_last_msg_at", None) or session.created_at


@dataclass(frozen=True)
class TailMessage:
    """A binding-tail entry shaped like a `Message` row.

    Quacks like the real model on purpose: the REST path serializes it with
    `MessageOut.from_orm` and the WebSocket path with `serializers.message_dto`,
    so BOTH transports render a local session's tail through their normal code
    with no special-casing. (ChatPage's transcript actually arrives over the WS
    snapshot — patching only REST left the panel blank.)
    """

    pk: str
    turn_index: int
    role: str
    plaintext: str
    content: dict
    created_at: object
    author: dict | None = None


def tail_as_messages(session, binding) -> list[TailMessage]:
    """A local runner session's reported tail, as Message-like rows.

    Local sessions hold NO `Message` rows until a backfill lands — the recent
    history lives on `RunnerBinding.tail`. Without this the ChatPanel would open
    blank on every discovered session even though the server has the last N
    messages in hand.

    turn_index is NEGATIVE (-n..-1): it orders the tail before any real row and can
    never collide with backfilled rows (which start at 0) or with a live stream's
    `seq:` ids, so a backfill or a live message layers on cleanly.

    The noise filter runs HERE too, not just on the durable paths. This is the one
    path that renders rows the server never inspected — a local session shows this
    tail until its backfill lands, and the runner filters it in the producer, which
    is exactly the arrangement `transcript_noise` exists to warn against. A runner
    on a lagging checkout can ship a tail containing a skill body, which would
    render in the human's own bubble. Sharing the prefix list fixes new runners; filtering here is what
    fixes every runner already in the field.
    """
    return list(_tail_newest_first(session, binding))[::-1]


def _tail_newest_first(session, binding):
    """`tail_as_messages`, one row at a time from the end: a reader after the last words
    stops there."""
    if binding is None or not binding.tail:
        return
    ts = binding.last_interacted_at or session.created_at
    n = len(binding.tail)
    for i in range(n - 1, -1, -1):
        m = binding.tail[i]
        if not isinstance(m, dict):
            continue
        role = m.get("role") or Message.ASSISTANT
        if role not in _BACKFILL_ROLES:
            role = Message.ASSISTANT
        text = m.get("text") or ""
        # Scoped to USER rows for the same reason persist_transcript_rows scopes
        # it: the rule is about records masquerading as human input, and
        # assistant text quoting a marker is still the agent talking.
        if role == Message.USER and is_system_noise(text):
            continue
        author = None
        if role == Message.USER:
            # Same marker, same parse, as the durable path — a tail row is a
            # message like any other and must not show a person the marker
            # syntax while their conversation is still local-only.
            author, text, _turn = authorship.parse(text)
        # Derived from the ORIGINAL position, never a running counter — a dropped
        # row leaves its slot empty rather than shifting its neighbours, so the
        # tail keeps ordering consistently against itself.
        idx = i - n
        yield TailMessage(
            pk=f"tail:{idx}", turn_index=idx, role=role,
            plaintext=text, created_at=ts, author=author,
            content={"text": text, **({"record": m["record"]} if isinstance(m.get("record"), dict) else {})},
        )


def visible_transcript(session, *, full: bool = False):
    """THE answer to "what transcript rows should a client see?" — used by every
    transport, so REST and the WebSocket can never disagree.

    Both transports previously reimplemented this. When the binding-tail fallback
    was added to the REST detail endpoint only, `GET` correctly returned 8 rows
    while the panel — which reads the `session.state` WS snapshot — stayed blank.
    The shared SESSION_TAIL_DEFAULT constant wasn't enough: the POLICY has to be
    shared too. `tests/test_transcript_parity.py` asserts the two agree.

    Returns (rows, has_more_before, oldest_loaded_turn_index). Rows are `Message`
    instances or `TailMessage`s, which serialize identically on both paths.
    """
    rows, has_more, oldest = (all_messages if full else tail_messages)(session)
    if not rows:
        # No server-side rows yet (a local runner session before backfill) — show
        # the binding's rolling tail rather than an empty panel.
        rows = tail_as_messages(session, getattr(session, "runner_binding", None))
    return rows, has_more, oldest


def readable_window(session, rows, *, user=None, contact=None, chat_surface: bool,
                    widget: bool = False) -> list:
    """A transcript window as this reader receives it — THE read pipeline every
    transport runs (REST detail, REST scroll-back, the socket snapshot):

    1. `sensitivity.readable`: a sensitive conversation's sealed words reach only
       its own people on its chat surfaces; everyone else reads the metadata.
    2. MCP Apps: a tool result whose call has a View carries it (`app`).
    3. A tool result that opened a request for one of the agent's secrets
       carries the card (`secret_request`).
    4. `widget`: an embedded widget's window drops tool rows (`for_widget`).
    5. A reader who has this session only through the brain's project leg (`access.read_through_brain_only`)
       gets the rows with secrets scrubbed (`common.redact`), and the read is recorded.
    """
    rows = sensitivity.readable(rows, session, chat_surface=chat_surface, user=user, contact=contact)
    mcp_apps_views.annotate(session, rows)
    secret_requests.annotate(session, rows)
    rows = for_widget(rows) if widget else rows
    return brain_redacted(session, rows, user=user)


def brain_redacted(session, rows, *, user) -> list:
    """`rows` as the brain's project leg shows them: copies with secrets scrubbed, and one `brain.read`
    recorded. `rows` unchanged for anyone who has the session another way."""
    from apps.brain import readers  # noqa: PLC0415 — brain imports this module

    from . import access  # noqa: PLC0415 — access imports this module's neighbours at load

    if user is None or not access.read_through_brain_only(user, session):
        return rows
    out = [scrubbed(m) for m in rows]
    readers.record_read(reader=user, capability=readers.PROJECT_READERS, purpose=readers.READ, session=session)
    return out


class BackfillRefusedError(Exception):
    """This session's transcript is never asked for: its box is a sensitive-data
    runner (`runner_requirements.is_sensitive_data_box`)."""


SENSITIVE_BOX_BACKFILL_REFUSAL = (
    "This session's runner is a sensitive-data box: it keeps its transcripts to itself "
    "and deletes each turn's when the turn ends, so its history is never asked for.")


def backfill_refused(binding) -> bool:
    """Whether a backfill must never be asked of this binding's box: a
    sensitive-data runner ships no transcript, whatever the session."""
    runner = getattr(binding, "runner", None) if binding is not None else None
    return runner is not None and runner_requirements.is_sensitive_data_box(runner)


def request_backfill(session) -> str:
    """The client asked for full history. 'requested' if a reachable runner is
    bound (signal it, and `backfill_pending` stays true until it ships the last
    chunk); 'unavailable' otherwise (the tail still shows).

    There is deliberately NO 'we already have it' short-circuit (returning `ready`
    when a row exists at turn_index 0): it cannot fire in practice:
    under the composite ordinal scheme (`record * BLOCK_STRIDE
    + block`) index 0 means record 0 / block 0, and record 0 of a Claude
    transcript is a summary or a noise-filtered harness record, both of which are
    DROPPED rather than renumbered. After a complete backfill the oldest index can be well above 0, so
    such a check would still answer `requested`. A condition that is always false is not an
    optimization, it is a claim the code makes and never honours.

    Asking unconditionally is cheap in the way that matters: the write is
    ordinal-keyed, so a re-ship of rows we already hold costs one existence probe
    and zero inserts. `ready` survives in the client's vocabulary
    (`backfillAction`) for old servers.

    Raises BackfillRefusedError when the bound box is a sensitive-data runner."""
    from apps.canopy_sessions.models import RunnerBinding

    binding = RunnerBinding.objects.select_related("runner").filter(session=session).first()
    if backfill_refused(binding):
        raise BackfillRefusedError(SENSITIVE_BOX_BACKFILL_REFUSAL)
    if session.content_deleted_at is not None:
        return "unavailable"  # its person deleted it: nothing is asked of its runner again
    # A runner only has to be REACHABLE to ship a transcript — not ready to run
    # turns (`Runner.is_reachable`). Gating on ONLINE alone made backfill
    # impossible whenever emdash's CDP port was down: the runner marks itself
    # DEGRADED and stops CLAIMING, but its poll loop keeps running and
    # `_drain_backfills` reads the transcript FILE, which never needed CDP.
    # Found on prod — a degraded runner answered "unavailable" for history it
    # was perfectly able to ship. A PAUSED runner drains backfills the same way,
    # every tick before its pause gate.
    if binding is None or binding.runner_id is None or not binding.runner.is_reachable:
        return "unavailable"
    if not binding.backfill_requested:
        binding.backfill_requested = True
        with transaction.atomic():
            binding.save(update_fields=["backfill_requested", "updated_at"])
            runner_sync.bump(binding.runner_id)
    from apps.realtime import groups
    groups.publish(groups.runner_group(binding.runner_id), {
        "type": "runner.stream",  # reuse the control frame; desired=None marks a backfill ask
        "session_id": str(session.id), "session_key": binding.session_key, "desired": None,
    })
    return "requested"
