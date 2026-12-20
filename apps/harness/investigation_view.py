"""A failure investigation as a person reads it — the page the /ide marker, the session page,
the supervisor and a stuck-message notice link to (`/w/<ws>/investigations/<id>`).

`get_failure_investigation` is the debugger's view: the raw note, the fingerprint, the
failing runner's evidence, for the people who handle failures (`auto_debug.can_handle`).
This is the other reader's: someone whose message went wrong, who wants to know what
happened, who has it and what came of it.

WHO SEES IT. Whoever can read one of the sessions it names (`access.readable_ids`, the
session read rule itself), the people who handle investigations in its workspace, and the
person it was handed to. A session reader sees only the sessions they can read; the rest
are a count. Anyone else gets the same 404 as an investigation that does not exist, so the
page cannot be used to learn which investigations exist.

WHAT A READER SEES. Facts canopy holds and the investigator's own words: its kind, when it
started and how often it happened, how many times the investigator ran, who holds it, its
status and resolution note, and the one-line ask when it was handed to a person. The raw
failure note is shown only where it is the reader's own: the error their session's message
ended with. The investigation's own note (another session's error, or canopy's sentence for
its debugger) stays with the people who handle it (`get_failure_investigation`).
"""
from __future__ import annotations

import uuid

from .models import FailureInvestigation, Turn

#: `normalized_note` prefixes of the faults canopy opens itself (`auto_debug.on_turn_troubled`):
#: their `sample_note` is canopy's own sentence about one session, never what it said.
_TROUBLED = {
    "session-stalled:": ("stalled", "The agent's session said it was working, but it wrote nothing for 30+ "
                                    "minutes and nothing was running."),
    "session-unpicked:": ("unpicked", "A message was sent, but no computer ever started on it."),
    "unattended-session-stopped:": ("stopped", "A session running on its own stopped part-way through its work."),
    "learning-run:": ("other", "A learning run ended without doing its job."),
}

_OUTCOME = {
    Turn.FAILED: "failed",
    Turn.LOST: "its computer stopped responding",
    Turn.MISSED: "no computer took it in time",
    Turn.CANCELLED: "it was cut off part-way",
    Turn.DONE: "finished",
}

PRIVATE = "a private conversation"
RECORDED_MAX = 600


def _clip(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= RECORDED_MAX else text[:RECORDED_MAX - 1].rstrip() + "…"


def _name(user) -> str:
    if user is None:
        return ""
    return (user.get_full_name() or user.first_name or user.username or "").strip()


def _turns(inv: FailureInvestigation) -> list[Turn]:
    ids = []
    for raw in inv.turn_ids or []:
        try:
            ids.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    by_id = {t.pk: t for t in Turn.objects.filter(pk__in=ids).select_related(
        "agent", "chat_session", "chat_session__agent")}
    return [by_id[i] for i in ids if i in by_id]


def _kind(inv: FailureInvestigation, turns: list[Turn]) -> tuple[str, str]:
    for prefix, (kind, words) in _TROUBLED.items():
        if (inv.normalized_note or "").startswith(prefix):
            return kind, words
    if any(t.status == Turn.LOST for t in turns):
        return "lost", "The computer a message was running on stopped responding before it finished."
    return "failed", "A message failed: it ended with an error before the agent answered."


def status_words(inv: FailureInvestigation, debugger: str, waiting_for: list[str]) -> str:
    who = debugger or "Canopy's investigator"
    return {
        FailureInvestigation.OPEN: f"{who} is investigating it.",
        FailureInvestigation.HELD: f"Waiting: {who} is busy with other failures and picks this one up next.",
        FailureInvestigation.DEBUGGER_FAILED: "The investigation itself failed, so no one is on it yet.",
        FailureInvestigation.PENDING_DEPLOY: "Fixed. The fix is not live everywhere yet"
                                             + (f" (waiting on {', '.join(waiting_for)})." if waiting_for else "."),
        FailureInvestigation.RESOLVED: "Fixed.",
        FailureInvestigation.ESCALATED: f"With {_name(inv.handler) or 'a person'}"
                                        + (f": {inv.ask}" if inv.ask else "."),
    }.get(inv.status, inv.status)


def may_handle(user, inv: FailureInvestigation) -> bool:
    """`auto_debug.can_handle` in its workspace, or the person it was handed to."""
    from . import auto_debug  # noqa: PLC0415 — auto_debug reaches harness services, which import this module's app

    if not getattr(user, "is_authenticated", False):
        return False
    return (inv.handler_id is not None and inv.handler_id == user.pk) or auto_debug.can_handle(user, inv.workspace_id)


def view(user, inv: FailureInvestigation) -> dict | None:
    """The page's payload for `user`, or None when they may not see it (the caller's 404)."""
    from apps.canopy_sessions import access, faults  # noqa: PLC0415 — canopy_sessions imports harness models
    from apps.harness import auto_debug, sensitivity  # noqa: PLC0415 — see above

    turns = _turns(inv)
    session_ids = {t.chat_session_id for t in turns if t.chat_session_id}
    readable = access.readable_ids(user, session_ids)
    handles = may_handle(user, inv)
    if not handles and not readable:
        return None
    debugger = faults._debugger_name()
    kind, what = _kind(inv, turns)
    troubled = kind in ("stalled", "unpicked", "stopped")   # nothing failed: no error to show
    seen: dict = {}
    for t in turns:   # newest last, so the latest message of each session wins
        if t.chat_session_id in readable:
            seen[t.chat_session_id] = t
    sessions = []
    for t in seen.values():
        s = t.chat_session
        private = sensitivity.is_sensitive(s) or sensitivity.is_sensitive(t)
        agent = t.acting_agent
        sessions.append({
            "id": s.pk, "workspace": s.workspace_id, "title": PRIVATE if private else (s.title or "Untitled"),
            "agent": agent.name if agent is not None else "", "agent_slug": agent.slug if agent is not None else "",
            "sent_at": t.created_at, "ended_at": t.finished_at, "outcome": _OUTCOME.get(t.status, t.status),
            "recorded": "" if private or troubled else _clip(t.result_note),
            "retried": faults.retried_how(t), "attempts": t.attempts,
        })
    waiting_for = auto_debug.runners_without_fix(inv) if inv.status == FailureInvestigation.PENDING_DEPLOY else []
    holder = faults.handled_by(inv, debugger) if inv.status not in (
        FailureInvestigation.RESOLVED, FailureInvestigation.DEBUGGER_FAILED) else ""
    return {
        "id": inv.pk, "status": inv.status, "status_words": status_words(inv, debugger, waiting_for),
        "handled_by": "" if holder == "canopy" else holder, "kind": kind, "what_went_wrong": what,
        "first_seen": inv.first_seen, "last_seen": inv.last_seen, "occurrences": inv.occurrences,
        "investigator_runs": inv.triggers,
        "with_person": _name(inv.handler) if inv.status == FailureInvestigation.ESCALATED else "",
        "asked_for": inv.ask if inv.status == FailureInvestigation.ESCALATED else "",
        "resolution_note": inv.resolution_note, "resolved_at": inv.resolved_at,
        "resolved_by": _name(inv.resolved_by), "fix_pr": inv.fix_pr, "waiting_for_fix_on": waiting_for,
        "can_handle": handles, "sessions": sessions, "other_sessions": len(session_ids - readable),
    }
