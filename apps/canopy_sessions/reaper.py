"""The orphan reaper, and the queries for what it and the nudges look for.

A managed child is judged by its progress, never by its parent turn having ended: one with a
turn in flight or recent activity is working and is left alone; one that finished, reported
back and is clearly inert is archived; one that went quiet for `SESSION_ORPHAN_TTL` without
reporting back is an orphan (`orphans`), marked `needs_judgment` for a person or a conducting
agent. Doubt never closes. Its clock is `harness.sweeps`; who may run it by hand, its kill
switch and the other sweeps are `housekeeping.py`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from apps.harness.models import Turn

from . import blocked, control, judging, reopened, staleness, transcript_read
from .models import PullRequestWatch, Session, SessionOwnershipEvent
from .ownership import (
    BORN_REASON,
    HANDOFF,
    MANAGED,
    NEEDS_JUDGMENT,
    REAPED,
    REAPER,
    SYS_REAPER,
    log_event,
)

logger = logging.getLogger(__name__)

REAP_BATCH = 200


def orphan_ttl() -> timedelta:
    return timedelta(seconds=int(getattr(settings, "SESSION_ORPHAN_TTL", 24 * 3600)))


def handoff_stale() -> timedelta:
    return timedelta(seconds=int(getattr(settings, "SESSION_HANDOFF_STALE", 48 * 3600)))


# -- what is an orphan --------------------------------------------------------

def unparented_q() -> Q:
    """An open managed child its parent turn no longer drives (that turn is over, or gone).
    Only a reaper candidate: a managed child outlives its parent turn by design. Not one somebody
    else took up after it was closed: that is theirs (`reopened.py`)."""

    return (~reopened.taken_up_q() & Q(ownership=MANAGED) & ~Q(status=Session.ARCHIVED)
            & (Q(parent_turn__isnull=True) | Q(parent_turn__status__in=list(Turn.TERMINAL))))


def _in_flight():
    """Under a Session queryset: a turn driving it that is queued, running or waiting."""
    return staleness.driving_turns().filter(status__in=list(Turn.NON_TERMINAL))


def with_last_turn(rows):
    """Annotate `_last_turn`: when the newest turn driving each session was created."""
    return rows.annotate(_last_turn=Subquery(
        staleness.driving_turns().order_by("-created_at").values("created_at")[:1]))


def reported_q() -> Q:
    """Under `with_last_turn`: it reported back as finished after its last turn started."""
    return Q(reported_back_at__isnull=False) & (
        Q(_last_turn__isnull=True) | Q(reported_back_at__gte=F("_last_turn")))


def orphans(rows, now=None):
    """Of `rows`: the managed children that went inert without reporting back — open, their
    parent turn over (or gone), no turn on them in flight, quiet at least `SESSION_ORPHAN_TTL`,
    and no report back since their last turn started. A child still working (a turn in
    flight, recent activity) or one that finished and reported back is not an orphan,
    however long ago its parent turn ended; nor is one waiting for an answer to its blocked
    report, which is on its person's list instead (`attention_blocked`). The list's `orphaned=true` and lineage-stats."""
    now = now or timezone.now()
    rows = with_last_turn(transcript_read.with_activity(rows.filter(unparented_q())))
    return (rows.exclude(Exists(_in_flight())).filter(_activity__lt=now - orphan_ttl())
            .exclude(reported_q()).exclude(blocked.unanswered_q()))


def has_reported(session: Session) -> bool:
    """Whether `session` reported back as finished after its last turn started."""
    if session.reported_back_at is None:
        return False
    last = staleness.driving_turns_of(session).order_by("-created_at").values_list("created_at", flat=True).first()
    return last is None or session.reported_back_at >= last


# -- the reaper ----------------------------------------------------------------

@dataclass
class Row:
    """One session a sweep looked at, and what it did or (in a dry run) would do."""

    session: Session
    action: str
    why: str


#: Why the reaper did what it did, as its rows and events say.
WHY_REPORTED = "finished and reported back: closed"
WHY_SILENT = "went quiet without reporting back to its parent: close it, hand it off, or report back"
WHY_UNSURE = "reported back, but not clearly done after SESSION_ORPHAN_TTL: close it or hand it off"


def reap(now=None, *, dry_run: bool = False, session_ids=None, ignore_ttl: bool = False,
         workspace_slugs=None, actor=None) -> list[Row]:
    """The managed-child reaper, judging each by its progress — never by its parent turn
    having ended. A candidate is managed, open, not yet decided, its parent turn over (or
    gone), with no turn in flight, not waiting for a pull request (`pr_watches`) nor for an answer
    to its blocked report (`blocked.py`); a child still working is never one.

    * reported back as finished since its last turn started, and clearly inert → archived,
      `reaped`, at once (no idle window: it said it is done);
    * reported back but not clearly inert, quiet `SESSION_ORPHAN_TTL` → `needs_judgment`
      (before that, left alone);
    * quiet `SESSION_ORPHAN_TTL` without reporting back (an orphan, `orphans`) →
      `needs_judgment`, however inert it looks: work nobody heard the end of is a decision.

    Never closes on doubt (an error while reading is a judgment). `ignore_ttl` drops the
    idle window. The clock (`harness.sweeps`) and the manual trigger
    (`housekeeping.run_reaper`) both call this; `dry_run` decides and writes nothing;
    `session_ids` / `workspace_slugs` narrow it; `actor` is who ran it by hand (None: the
    reaper's own clock). Returns a row per session it decided."""

    now = now or timezone.now()
    cutoff = now - orphan_ttl()
    rows = with_last_turn(transcript_read.with_activity(
        Session.objects.filter(unparented_q(), staleness.worked_in_since_decided_q(), reap_state="").exclude(Exists(_in_flight()))
        .exclude(PullRequestWatch.live_in_session()).exclude(blocked.unanswered_q())))
    if not ignore_ttl:
        rows = rows.filter(Q(_activity__lt=cutoff) | reported_q())
    if session_ids is not None:
        rows = rows.filter(pk__in=list(session_ids))
    if workspace_slugs is not None:
        rows = rows.filter(workspace_id__in=list(workspace_slugs))
    rows = rows.select_related("owner_agent", "agent", "runner_binding__runner").order_by("_activity")[:REAP_BATCH]
    out: list[Row] = []
    for session in rows:
        quiet = ignore_ttl or session._activity < cutoff
        reported = session.reported_back_at is not None and (
            session._last_turn is None or session.reported_back_at >= session._last_turn)
        done = False
        if reported:
            try:
                done = judging.inert(session)
            except Exception:  # noqa: BLE001 — doubt is a judgment, never a close
                logger.exception("reaper could not classify %s", session.pk)
        if not done and not quiet:
            continue  # reported back, not clearly done yet: give it the window
        state = REAPED if done else NEEDS_JUDGMENT
        why = WHY_REPORTED if done else (WHY_UNSURE if reported else WHY_SILENT)
        if dry_run:
            out.append(Row(session, state, why))
            continue
        try:
            with transaction.atomic():
                if done:
                    control.archive_session(session, by=REAPER, user=actor)
                session.reap_state, session.reaped_at = state, now
                Session.objects.filter(pk=session.pk).update(reap_state=state, reaped_at=now)
                log_event(session, SessionOwnershipEvent.REAPED if done else SessionOwnershipEvent.NEEDS_JUDGMENT,
                     before=session.ownership, actor=actor, reason=why, system=SYS_REAPER)
            out.append(Row(session, state, why))
        except Exception:  # noqa: BLE001 — one row must not stop the sweep
            logger.exception("reaper could not settle %s", session.pk)
    return out


def counts(rows: list[Row], keys=(REAPED, NEEDS_JUDGMENT)) -> dict[str, int]:
    """How many rows took each action (`keys` always present)."""
    out: dict[str, int] = dict.fromkeys(keys, 0)
    for r in rows:
        out[r.action] = out.get(r.action, 0) + 1
    return out


# -- stale handoffs ------------------------------------------------------------

#: A turn this soon after a handoff is still its birth's (the work it was handed with).
HANDED_GRACE = timedelta(minutes=5)


def with_handed_at(rows):
    """Annotate `_handed`: when the session was last handed to its person."""
    E = SessionOwnershipEvent
    return rows.annotate(_handed=Subquery(
        E.objects.filter(session=OuterRef("pk"), kind__in=[E.CREATED, E.HAND_OFF, E.TAKE_OVER])
        .order_by("-at").values("at")[:1]))


def own_handoff_q() -> Q:
    """A handoff someone made to THEMSELVES when they started the session (a person's own
    `canopy agent dispatch --handoff`): nobody else asked them for anything, so nothing waits
    on them. Not one a board card made: its approver starts it, but an agent asked. Nor one
    handed over again since."""
    E = SessionOwnershipEvent
    log = E.objects.filter(session=OuterRef("pk"))
    return (Q(ownership=HANDOFF)
            & Exists(log.filter(kind=E.CREATED, actor=OuterRef("handoff_to")))
            & ~Exists(log.filter(kind__in=[E.HAND_OFF, E.TAKE_OVER]))
            & ~Exists(staleness.driving_turns().filter(raised_from_task__isnull=False)))


def stale_handoffs(rows, now=None):
    """Of `rows`: open handoffs (not a person's own branch or fork) handed more than
    `SESSION_HANDOFF_STALE` ago and untouched since: no turn on them after the handoff
    (past `HANDED_GRACE`), and idle the whole window."""
    now = now or timezone.now()
    cutoff = now - handoff_stale()
    touched = staleness.driving_turns().filter(created_at__gt=OuterRef("_handed") + HANDED_GRACE)
    return (transcript_read.with_activity(with_handed_at(
        rows.filter(ownership=HANDOFF).exclude(status=Session.ARCHIVED)
        .exclude(relation__in=list(BORN_REASON), created_by=F("handoff_to"))))
        .filter(_handed__lt=cutoff, _activity__lt=cutoff).exclude(Exists(touched)))
