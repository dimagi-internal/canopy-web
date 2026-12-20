"""Pulse weeks: Monday-to-Sunday UTC weeks, the unit every Pulse number is counted in.

A week is `[start, end)` with `end` the next Monday at 00:00 UTC. The week the clock is in is
`partial`: its numbers grow until Sunday ends, and a screen says so beside them.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from django.utils import timezone

#: The most weeks one read covers: a quarter and a half, enough for a trend, bounded for the query.
MAX_WEEKS = 26
DEFAULT_WEEKS = 8


@dataclass(frozen=True)
class Week:
    start: dt.datetime
    end: dt.datetime
    partial: bool

    @property
    def key(self) -> str:
        """The week's Monday, `YYYY-MM-DD` — how a fact is bucketed and how a screen names it."""
        return self.start.date().isoformat()


def monday_of(at: dt.datetime) -> dt.datetime:
    """00:00 UTC on the Monday of the week `at` falls in."""
    day = at.astimezone(dt.UTC).date()
    return dt.datetime.combine(day - dt.timedelta(days=day.weekday()), dt.time.min, tzinfo=dt.UTC)


def recent(n: int = DEFAULT_WEEKS, *, now: dt.datetime | None = None, most: int = MAX_WEEKS) -> list[Week]:
    """The last `n` weeks (1..`most`), OLDEST first, ending with the one `now` is in."""
    now = now or timezone.now()
    n = max(1, min(int(n), most))
    this = monday_of(now)
    out = []
    for back in range(n - 1, -1, -1):
        start = this - dt.timedelta(weeks=back)
        out.append(Week(start=start, end=start + dt.timedelta(weeks=1), partial=back == 0))
    return out


def week_key(at: dt.datetime) -> str:
    return monday_of(at).date().isoformat()
