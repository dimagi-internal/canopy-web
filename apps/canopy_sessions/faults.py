"""Faults the fleet owns on a session — who has each, and the sweep that hands them over.

A session whose newest turn failed, whose engine went silent mid-run, or whose person's
message no turn ever picked up is not the person's move: they cannot fix any of it. So
`feed.move_of` calls such a session `working` with a `delayed` marker
(`{kind, why, handled_by, investigation_id}`), never puts it on the feed and never pushes
about it, and this module sees that someone does have it:

* **failed** — a failed (or lost) turn already opens a failure investigation on its own
  finish (`harness.auto_debug.on_turn_failed`); nothing to do here but find it. If its
  message never reached the transcript (the runner says `landed: no`) it is queued again,
  as itself, once (`RETRIED`): nothing ran, so nothing is repeated.
* **stalled** — the engine says it is running, no turn is in flight, and it has written
  nothing for `feed.STALLED_AFTER`. Nothing finishes, so nothing reports it: `sweep` opens
  the investigation (`auto_debug.on_turn_troubled`, against its newest turn).
* **unpicked** — the person spoke last and no turn picked it up. `sweep` opens the
  investigation; a newest turn of the person's that was dropped unclaimed (`missed`: it
  waited too long for a computer) is offered again, once.

Each investigation is deduplicated per session and incident: its fingerprint names the
session and the turn, and a turn already in an investigation is not reported again. The
debugger agent's brakes (fleet-wide caps, a failed debug turn never starting another)
apply as for any failure.

`handled_by` is who holds that investigation: the debugger agent while it is with the
fleet, the person it was handed to once escalated, and "canopy" when there is none (auto
debug is off, the conversation is sensitive or on a personal project, or it has no turn).
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.harness import sensitivity
from apps.harness.models import FailureInvestigation, RunnerDrill, Turn

from . import feed, staleness
from .models import Session

logger = logging.getLogger(__name__)

#: How far back the sweep looks for sessions with a fault.
LOOK_BACK = feed.IDLE_AFTER
#: Sessions the sweep reads per pass, newest activity first.
PER_PASS = 200
#: Investigations one pass may open. The rest wait for the next pass.
MAX_OPEN_PER_PASS = 3
#: A turn is retried only this soon after it ended: an old failure is history, not a retry.
RETRY_WITHIN = dt.timedelta(minutes=30)
#: `origin_ref` key a retried turn carries — what makes the retry once only.
RETRIED = "fault_retry"


# --- who has it ---------------------------------------------------------------------

def handled_by(inv: FailureInvestigation, debugger_name: str) -> str:
    """Who holds `inv`: the person it was handed to, else the debugger agent."""
    if inv.status == FailureInvestigation.ESCALATED and inv.handler is not None:
        h = inv.handler
        return (h.get_full_name() or h.first_name or h.username or feed.CANOPY).strip()
    return debugger_name or feed.CANOPY


def _debugger_name() -> str:
    from apps.harness import auto_debug  # noqa: PLC0415 — auto_debug reaches harness services, which import this app

    agent = auto_debug.debugger_agent()
    return (agent.name or agent.slug) if agent is not None else ""


def investigations_for(turns) -> dict[str, tuple[int, str]]:
    """`{turn id: (investigation id, handled_by)}` for every turn of `turns` — `(id,
    created_at)` pairs — an investigation names; the newest investigation when several do.

    One query, bounded by time rather than by a JSON lookup (`turn_ids` is a list, and
    no array-membership lookup is portable): an investigation naming a turn was last seen
    no earlier than that turn was created."""
    turns = [(str(pk), at) for pk, at in turns if pk]
    if not turns:
        return {}
    wanted = {pk for pk, _ in turns}
    known = [at for _, at in turns if at is not None]
    invs = FailureInvestigation.objects.select_related("handler").order_by("last_seen")
    if known and len(known) == len(turns):
        invs = invs.filter(last_seen__gte=min(known))
    hits = [inv for inv in invs.only("pk", "status", "handler", "turn_ids", "last_seen")
            if wanted.intersection(str(t) for t in inv.turn_ids or [])]
    if not hits:
        return {}
    name = _debugger_name()
    out: dict[str, tuple[int, str]] = {}
    for inv in hits:   # oldest first, so the newest one wins
        for tid in inv.turn_ids or []:
            if str(tid) in wanted:
                out[str(tid)] = (inv.pk, handled_by(inv, name))
    return out


def mark_investigations(rows) -> list:
    """`rows` (primed with `_newest_turn` / `_newest_turn_at`), each given
    `_investigation`: the investigation holding its newest turn as `(id, handled_by)`, or
    None — once per page, for `feed.Facts.investigation`."""
    rows = list(rows)
    found = investigations_for((getattr(s, "_newest_turn", None), getattr(s, "_newest_turn_at", None))
                               for s in rows)
    for s in rows:
        newest = getattr(s, "_newest_turn", None)
        s._investigation = found.get(str(newest)) if newest else None
    return rows


def count_for(session) -> int:
    """How many of `session`'s turns were faults: they failed or were lost, or a failure
    investigation names them (a stall, a message never picked up, a stop mid-work)."""
    turns = list(staleness.driving_turns_of(session).values_list("pk", "status", "created_at"))
    if not turns:
        return 0
    failed = {str(pk) for pk, status, _ in turns if status in (Turn.FAILED, Turn.LOST)}
    named = set(investigations_for((pk, at) for pk, _, at in turns))
    return len(failed | named)


# --- the sweep ----------------------------------------------------------------------

def sweep(now: dt.datetime | None = None) -> dict:
    """One pass: every recent session with a fault the fleet owns is retried where that is
    safe, else handed to an investigation. Returns `{"retried": n, "opened": n}`. Never
    raises on one session's account."""
    now = now or timezone.now()
    since = now - LOOK_BACK
    candidates = (
        Session.objects.filter(status=Session.ACTIVE, content_deleted_at__isnull=True)
        .filter(Q(runner_binding__last_interacted_at__gte=since) | Q(turns__created_at__gte=since))
        .select_related("runner_binding", "runner_binding__runner")
        .distinct().order_by("-updated_at")[:PER_PASS]
    )
    rows = list(candidates)
    retried = opened = 0
    for session, facts in zip(rows, feed.facts_for_page(rows), strict=True):
        try:
            delayed = feed.move_of(facts, now).get("delayed")
            if not delayed:
                continue
            turn = staleness.driving_turns_of(session).order_by("-created_at").first()
            if retry(session, turn, delayed["kind"], now):
                retried += 1
                continue
            if (delayed["investigation_id"] is None and delayed["kind"] in (feed.STALLED, feed.UNPICKED)
                    and opened < MAX_OPEN_PER_PASS and investigate(session, turn, delayed["kind"])):
                opened += 1
        except Exception:  # noqa: BLE001 — one session must not stop the rest
            logger.exception("faults: could not look at session %s", session.pk)
    return {"retried": retried, "opened": opened}


def retry_plan(session, turn: Turn | None, kind: str, now: dt.datetime) -> str:
    """How `retry` would queue `turn` again — "retried" (a failed turn whose message never
    reached the transcript) or "reoffered" (a person's turn dropped before any box claimed
    it) — or "" when it would not. Reads only: the `stuck_message` alert source asks it so a person is not told
    about a fault canopy is about to retry."""
    from apps.harness import auto_debug  # noqa: PLC0415 — auto_debug reaches harness services, which import this app
    from apps.harness.services import stop_asked  # noqa: PLC0415 — harness services import this app

    if turn is None or turn.job or turn.rides_turn_id or turn.finished_at is None:
        return ""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    if ref.get(RETRIED) or now - turn.finished_at > RETRY_WITHIN:
        return ""
    if kind == feed.FAILED and turn.status == Turn.FAILED:
        if auto_debug.landed(turn) != "no" or getattr(session, "_prompt_blocked", False):
            return ""
        how = "retried"
    elif kind == feed.UNPICKED and turn.status == Turn.MISSED and turn.claimed_at is None:
        if not Turn.objects.filter(pk=turn.pk).filter(staleness.person_turn_q()).exists():
            return ""   # a schedule's missed tick is not re-run: the next one comes
        how = "reoffered"
    else:
        return ""
    if (auto_debug.is_debug_turn(turn) or stop_asked(turn)
            or RunnerDrill.objects.filter(turn=turn).exists()):
        return ""
    return how


def retried_how(turn: Turn) -> str:
    """"retried" / "reoffered" when `retry` already queued `turn` again, else ""."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    return str(ref.get(RETRIED) or "")


def retry(session, turn: Turn | None, kind: str, now: dt.datetime) -> bool:
    """Queue `turn` again, as itself, when nothing of it ran (`retry_plan`). Once only
    (`RETRIED`), soon after it ended, never a job, a debug turn, a drill, a rider or a turn
    somebody asked to stop."""
    from apps.harness.ledger import append_events  # noqa: PLC0415 — ledger imports the services stack

    how = retry_plan(session, turn, kind, now)
    if not how:
        return False
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    with transaction.atomic():
        moved = Turn.objects.filter(pk=turn.pk, status=turn.status, finished_at=turn.finished_at).update(
            status=Turn.QUEUED, attempts=F("attempts") + 1, claimed_by=None, claimed_at=None,
            lease_expires_at=None, started_at=None, finished_at=None, cli="", result_note="",
            origin_ref={**ref, RETRIED: how})
        if not moved:
            return False
        turn.refresh_from_db()
        append_events(turn, [{"kind": "status", "payload": {
            "status": Turn.QUEUED, "requeued_after": f"fault_{kind}", "how": how}}])
    return True


def investigate(session, turn: Turn | None, kind: str):
    """Open the failure investigation of this incident (`session`, its newest turn),
    once. None when there is no turn to hang it on, or auto debug keeps none for it."""
    from apps.harness import auto_debug  # noqa: PLC0415 — auto_debug reaches harness services, which import this app

    if turn is None or sensitivity.is_sensitive(session):
        return None
    with transaction.atomic():
        Session.objects.select_for_update(of=("self",)).get(pk=session.pk)   # two passes, one investigation
        if investigations_for([(turn.pk, turn.created_at)]):
            return None
        return auto_debug.on_turn_troubled(turn, kind=f"session-{kind}:{session.pk}:{turn.pk}",
                                           note=_note(session, turn, kind))


def _note(session, turn: Turn, kind: str) -> str:
    """What the debugger and the alert's readers are told: facts canopy holds, never a
    word the session said."""
    runner = turn.claimed_by.name if turn.claimed_by_id else "no runner"
    if kind == feed.STALLED:
        what = (f"its engine reports the agent running, no turn is in flight, and it has written nothing "
                f"for {int(feed.STALLED_AFTER.total_seconds() // 60)}+ minutes")
        ask = "find out whether the agent process is hung or dead, and get the work moving again"
    else:
        what = "the person's message is the last thing in it and no turn picked it up"
        ask = "find out why the message never reached the agent, and get it delivered"
    return (f"Session {session.pk} is delayed: {what}. Its newest turn is {turn.pk} "
            f"({turn.origin}, {turn.status}, on {runner}). Nobody is told to act on it: the fleet owns this. "
            f"{ask[0].upper()}{ask[1:]}.")


def investigation_path(workspace_slug: str, investigation_id: int) -> str:
    """The page a person opens for an investigation (`/w/<ws>/investigations/<id>`), in the
    workspace of the session it is about: the page's read rule is the session's
    (`harness.api_investigations.investigation_view`), not the debugger's workspace."""
    return f"/w/{workspace_slug}/investigations/{investigation_id}"
