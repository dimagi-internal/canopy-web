"""An unattended session whose agent stopped in the middle of its work.

A laptop turn ends `done` once its session is created, so a session that dies later (its
process killed during a tool call, say) leaves a finished turn and work nobody did. The
settle (`housekeeping.settle`) asks `judge` about each of its candidates, which are already
top-level, open, unattended and in no Slack thread. A stopped one is never archived as done,
and once it has been quiet for `QUIET_AFTER` it opens a failure investigation
(`auto_debug.on_turn_troubled`), once per session.

`judge` says stopped only on positive evidence, never on silence alone:

* the engine's own word that no agent process is running there. emdash writes `idle` when the
  process exits; a turn that ended by itself reads `completed` or `awaiting-input`, a running
  tool `working`, an Escape `interrupted`. A box that reports no such word (the cloud runner,
  whose turn fails with its process) is never judged here;
* a transcript that has arrived and ends in a tool call or its result. One that holds only the
  prompt, or that is behind what the box last reported, has not arrived yet.

Anything in doubt is not stopped: a missed case stays as open as it was.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction

from apps.harness import sensitivity
from apps.harness.models import FailureInvestigation, Runner, RunnerDrill, Turn

from . import judging, ownership, serializers, session_state, staleness
from .models import Message, Session, SessionOwnershipEvent, SessionParticipant

logger = logging.getLogger(__name__)

#: How long such a session must have been quiet before it is investigated.
QUIET_AFTER = timedelta(minutes=15)
#: Investigations one settle run may open. The rest wait for the next run.
MAX_PER_RUN = 3
#: emdash's `agent_status` once the agent's process has exited.
EXITED = "idle"
#: How far the box's last activity may be ahead of the newest stored row and still be the same moment.
SYNC_SLACK = timedelta(seconds=60)
_TOOL_ROLES = (Message.TOOL_USE, Message.TOOL_RESULT)
#: A turn that came in this way is a person talking in the conversation.
_PERSON_ORIGINS = (Turn.ORIGIN_CANOPY_WEB_CHAT, Turn.ORIGIN_SLACK, Turn.ORIGIN_LOCAL, Turn.ORIGIN_SITE_MESSAGE)

#: `judge`'s verdicts.
STOPPED, QUIETING = "stopped", "quieting"


def judge(session: Session, now) -> tuple[str, Turn | None]:
    """`(STOPPED, its last turn)`; `(QUIETING, …)` when it stopped but has not been quiet for
    `QUIET_AFTER`; `("", None)` for every other session, doubt included."""
    binding = getattr(session, "runner_binding", None)
    if binding is None or not _box_says_exited(session, binding):
        return "", None
    if sensitivity.is_sensitive(session) or session.content_deleted_at is not None:
        return "", None
    turns = staleness.driving_turns_of(session)
    last = turns.order_by("-created_at").first()
    if last is None or last.status != Turn.DONE or turns.filter(status__in=list(Turn.NON_TERMINAL)).exists():
        return "", None
    if (task := judging.task_held_by(last)) is not None and task.status in (task.DONE, task.CANCELLED):
        return "", None  # submitting the result IS the end of an agent task's turn: no closing words are owed
    newest = _unanswered_tool_row(session, binding)
    if newest is None or _person_in(session, turns) or RunnerDrill.objects.filter(turn__in=turns).exists():
        return "", None
    times = [newest.created_at, last.finished_at or last.created_at, binding.last_interacted_at]
    quiet_since = max(t for t in times if t is not None)
    return (STOPPED if now - quiet_since >= QUIET_AFTER else QUIETING), last


def _box_says_exited(session: Session, binding) -> bool:
    """Its box is online, reports this very session now, and says its agent is not running
    and nothing on it is pending."""
    runner = binding.runner
    if runner is None or runner.live_status != Runner.ONLINE or not binding.session_key:
        return False
    if binding.reported_at is None or binding.reported_at < staleness.stale_cutoff():
        return False
    if binding.agent_status != EXITED or session_state.is_running(session, binding):
        return False
    if serializers.pending_menu(session) is not None or staleness.is_transferring(binding):
        return False
    if (binding.pending_answer or binding.pending_interrupt or binding.close_requested or binding.close_error
            or binding.backfill_requested):
        return False
    return not any(isinstance(s, dict) and s.get("state") == "running" for s in binding.subagents or [])


def _unanswered_tool_row(session: Session, binding) -> Message | None:
    """The session's newest transcript row, when it is a tool call or result with no agent text
    after it and the stored transcript is as new as what the box last reported; else None."""
    rows = session.messages.filter(turn_index__gte=binding.index_offset)
    newest = rows.order_by("-turn_index").first()
    if newest is None or newest.role not in _TOOL_ROLES:
        return None
    if binding.last_interacted_at and binding.last_interacted_at > newest.created_at + SYNC_SLACK:
        return None
    # The box reads its tail from the transcript on every report: text there that no stored row
    # holds is a reply still on its way.
    tail = [m for m in binding.tail or [] if isinstance(m, dict) and (m.get("text") or "").strip()]
    if tail and tail[-1].get("role") == Message.ASSISTANT:
        said = (rows.filter(role=Message.ASSISTANT).exclude(plaintext="").order_by("-turn_index")
                .values_list("plaintext", flat=True).first() or "").strip()
        if not said or said not in tail[-1]["text"]:
            return None
    return newest


def _person_in(session: Session, turns) -> bool:
    """Anyone in this conversation: a person among its participants, a message of theirs that
    came as a turn, or more typed lines than turns (someone typed at the box)."""
    people = SessionParticipant.objects.filter(session=session).select_related("user")
    if any(ownership.agent_of_login(p.user) is None for p in people):
        return True
    rows = list(turns)
    for t in rows:
        from_person = t.origin in _PERSON_ORIGINS or (t.origin == Turn.ORIGIN_EMAIL and t.initiator_kind == "user")
        if from_person and not staleness.turn_started_by_agent(t):
            return True
    return session.messages.filter(role=Message.USER, typed=True).count() > len(rows)


def investigated(session: Session, turn: Turn) -> bool:
    """Already investigated for this, or its turn is in an investigation still open."""
    if SessionOwnershipEvent.objects.filter(session=session, kind=SessionOwnershipEvent.INVESTIGATED).exists():
        return True
    open_ones = FailureInvestigation.objects.exclude(status=FailureInvestigation.RESOLVED)
    return any(str(turn.pk) in (ids or []) for ids in open_ones.values_list("turn_ids", flat=True))


def investigate(session: Session, turn: Turn, *, actor=None) -> bool:
    """Open the failure investigation of `session`, once. False when there is one already, or
    when auto-debug takes none for this turn (off, another tenant tree, a personal project)."""
    from apps.harness import auto_debug  # noqa: PLC0415 — auto_debug reaches harness services, which import this app

    with transaction.atomic():
        Session.objects.select_for_update(of=("self",)).get(pk=session.pk)   # two runs, one investigation
        if investigated(session, turn):
            return False
        # Its own class of trouble per session: the work each one left undone is its own.
        inv = auto_debug.on_turn_troubled(turn, kind=f"unattended-session-stopped:{session.pk}",
                                          note=_note(session, turn))
        if inv is None:
            return False
        ownership.log_event(session, SessionOwnershipEvent.INVESTIGATED, before=session.ownership, actor=actor,
                       reason=f"stopped mid-work: failure investigation {inv.pk}", system=ownership.SYS_SETTLE)
    return True


def _note(session: Session, turn: Turn) -> str:
    """What the debugger and the alert's readers are told: facts canopy holds, never a word the
    session said."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    started = next((f"{kind} {ref[key]}" for kind, key in (("trigger", "trigger_id"), ("schedule", "schedule_id"))
                    if ref.get(key)), f"a {turn.origin} turn")
    return (f"An unattended session stopped in the middle of its work and nobody took it over. "
            f"Session {session.pk} was started by {started}. Its turn is done because the session was created, "
            f"but its agent process then exited and its transcript ends in a tool call with no reply after it. "
            f"Treat the work as not done: find out why the process ended (killed, out of memory, the box restarted), "
            f"then see that the work is picked up, by resuming the session or dispatching it again.")
