"""What a schedule's new run does with the sessions of its earlier ones.

* One **still going** is taken over: its turn is ended and its machine told to stop (`schedule_turns.supersede_open_turns`),
  and its session is closed. The new run is told of it, and goes on from what it left (`harness.other_runs`). A
  `finish_first` schedule starts nothing then, so nothing is taken over.
* One that is **over** is left alone, unless the schedule says `close_previous`: different runs can be for different
  things, so only the person who set it up knows that a new one replaces the last.

Left open whatever the setting: a session a person wrote in, which is a conversation by then, and one with a session it
started still at work. `close_previous` also leaves one whose agent asks a person something, or whose words cannot be
read. Closed is archived: it can be read, and a message opens it again.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import transaction

from apps.harness.models import Turn

from . import close_policy, control, judging, ownership, session_state
from .models import PullRequestWatch, Session, SessionHandoff, SessionOwnershipEvent

logger = logging.getLogger(__name__)

#: The earlier runs looked through, newest first.
LOOKED_AT = 50


@dataclass(frozen=True)
class Earlier:
    session: Session
    going: bool


def earlier_runs(runs) -> list[Earlier]:
    """The open sessions of `runs` (a schedule's turns), and whether each is still going. Asked before the new run ends
    the old one's turn, which is what shows it."""
    ids = list(dict.fromkeys(runs.filter(canopy_session__status=Session.ACTIVE).order_by("-created_at")
                             .values_list("canopy_session_id", flat=True)[:LOOKED_AT]))
    return [Earlier(s, _still_going(s))
            for s in Session.objects.filter(pk__in=ids).select_related("runner_binding__runner", "agent")]


def _still_going(session: Session) -> bool:
    """Working, or canopy will start it again: it is being moved, or ended its turn to be woken."""
    return (session_state.turn_open(session) or session_state.is_running(session)
            or SessionHandoff.objects.filter(session=session, settled_at__isnull=True, quiet=False).exists()
            or PullRequestWatch.objects.filter(session=session, ended_at__isnull=True).exists())


def close(earlier: list[Earlier], *, close_previous: bool) -> int:
    """Close those a new run takes over or, with `close_previous`, replaces. Returns how many. Never raises: the new
    run starts whatever becomes of the old ones."""
    closed = 0
    for run in earlier:
        try:
            with transaction.atomic():
                closed += _close_one(run, close_previous)
        except Exception:  # noqa: BLE001 — see above
            logger.exception("could not close the earlier run in session %s", run.session.pk)
    return closed


def _close_one(run: Earlier, close_previous: bool) -> bool:
    session = run.session
    if not (run.going or close_previous):
        return False
    if close_policy._child_at_work(session) or close_policy.person_wrote_since(session, session.created_at):
        return False
    if run.going:
        control.stop_session(session)
        over, why = False, "taken over by the schedule's next run"
    else:
        why_not, last = judging.unsettled(session)
        if why_not and last is None:        # a dialog is up, or its words are not canopy's to judge
            return False
        if last.handback != close_policy.FINISHED and (last.handback == close_policy.ASKS
                                                       or close_policy._asking(session)):
            return False
        over, why = last.status == Turn.DONE, "the schedule's next run started"
    control.archive_session(session, by=ownership.REAPER)
    ownership.log_event(session, SessionOwnershipEvent.CLOSED, before=session.ownership, reason=why,
                        system=ownership.SYS_NEXT_RUN if over else ownership.SYS_TAKEOVER)
    return True
