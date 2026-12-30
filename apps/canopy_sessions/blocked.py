"""A managed child that told its parent it is blocked, until somebody answers.

`report_back(kind="blocked")` stamps `Session.blocked_at`. From then the work waits for a decision,
whatever is said after it: the agent closing its turn with a summary is not an answer, so that
summary (canopy relays it, `lineage_api._relay_closeout`, or the agent sends it as `final`) does not
count as finished work, and nothing canopy runs by itself closes the session (`reaper.reap`,
`runner_leave`). It ends when somebody writes in the session, when the person approves what
it asked them for and canopy says so there (`_spoken`), when the agent reports
the decision (`decided`), or when a person or the agent managing it closes it.

It cannot wait unseen: the parent hears it at once, and it is on the list of the person behind the
work (`attention_blocked.py`) until it ends.
"""
from __future__ import annotations

from django.db.models import Exists, OuterRef, Q

from apps.harness import act_as
from apps.harness import initiator as who
from apps.harness.models import Turn

from . import staleness

#: Turns canopy starts in a session to move it or bring its files: nobody spoke.
_MOVES = ("transfer:", "handoff-restore:", "late-clones:")


def moves_q() -> Q:
    """For a Turn queryset: canopy's own turn that only moves the session or brings its files."""
    moves = Q()
    for key in _MOVES:
        moves |= Q(idempotency_key__startswith=key)
    return moves


def _spoken(turns):
    """Of `turns`, those somebody sent: not canopy's own news, an agent's report, nor the turns of a move. The
    message that a person approved what the session asked them for (`act_as.NEWS_OF`) is their answer, unless it was
    called off before it ran."""
    approved = Q(origin_ref__has_key=act_as.NEWS_OF)
    called_off = approved & Q(status=Turn.CANCELLED, claimed_at__isnull=True)
    return (turns.exclude(initiator_kind=who.SYSTEM).exclude(Q(origin_ref__has_key=who.WRITTEN_BY) & ~approved)
            .exclude(called_off).exclude(moves_q()))


def unanswered_q() -> Q:
    """For a Session queryset: it reported itself blocked, and nobody has written in it since."""
    return Q(blocked_at__isnull=False) & ~Exists(
        _spoken(staleness.driving_turns()).filter(created_at__gt=OuterRef("blocked_at")))


def is_unanswered(session) -> bool:
    """`unanswered_q` for one session in hand."""
    return session.blocked_at is not None and not _spoken(
        staleness.driving_turns_of(session)).filter(created_at__gt=session.blocked_at).exists()
