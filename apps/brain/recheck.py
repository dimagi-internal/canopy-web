"""Which open findings are old enough that somebody should look again: the world moves on, and a finding does not.

A learner says what it saw and never comes back to a finding nobody repeats, so one fixed the next week stays open.
A finding is due (`due`) when it is open or accepted and `DAYS` have passed since the later of when it last happened
(`happened.times`, else when it was read) and when somebody last checked it (`BrainOutput.checked_at`, moved by
`findings.set_status` and `judgment.restate`). Being due closes nothing and hides nothing: an agent or a
person looks, and says what they found. `faded` is another question: whether learning read of it again."""
from __future__ import annotations

import datetime as dt

from django.db.models import Q
from django.utils import timezone

from . import findings, happened
from .models import BrainOutput

#: How long after it happened, or was last checked, a finding is due.
DAYS = 30
#: Kept up to date by their own learner, so there is nothing to check.
NEVER = ("contributor_page",)


def due(out: BrainOutput, happened_at: dt.datetime | None, now: dt.datetime | None = None) -> bool:
    """Whether `out` is due; `happened_at` is its `happened.times`, read once per page."""
    if out.state != BrainOutput.ACTIVE or out.status not in findings.FOLDS_INTO or out.kind in NEVER:
        return False
    at = happened_at or out.last_seen_at or out.created_at
    return max(at, out.checked_at or at) < (now or timezone.now()) - dt.timedelta(days=DAYS)


def due_among(outs, limit: int) -> list[BrainOutput]:
    """The due ones of the queryset `outs`, longest since made first, at most `limit`. When a finding happened is worked
    out and not stored, so every open one not checked lately is read before the limit applies."""
    now = timezone.now()
    rows = list(outs.filter(state=BrainOutput.ACTIVE, status__in=findings.FOLDS_INTO).exclude(kind__in=NEVER)
                .filter(Q(checked_at__isnull=True) | Q(checked_at__lt=now - dt.timedelta(days=DAYS)))
                .order_by("created_at", "pk"))
    at = happened.times(rows)
    return [o for o in rows if due(o, at.get(o.pk), now)][:limit]
