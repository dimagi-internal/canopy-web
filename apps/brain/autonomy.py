"""What learning may fix with nobody asked, earned by how many of its fixes hold.

A fix is judged once it has had `opinions.WATCH_DAYS` to fail (`fixes_judged`): it held when the finding is still done and
nothing says it came back (`opinions.returned`), and did not when it was reopened or came back. Only fixes of `system`
findings seen in two or more sessions count (a one-off that never repeats proves nothing), that name what fixed them, and
only the last `RECENT_DAYS`, so the record is of how learning works now. Pressing Undo is not a fix that failed.

The share that held is read as the lower end of its Wilson interval (`bounds`), never bare: nine of ten is not 90%. That
decides the level (`level`), in both directions. Each says how many fixes a day an operator may start by itself, and of
what. Whatever the level, only a finding that is low stakes, needs nobody's choice, and is still likely true (`needs.START`)
is ever offered (`may_fix`). High stakes (who may see or do what, consent, money, messages to people) is a person's at every
level. This starts nothing: an operator reads it and works what it lists."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass

from django.utils import timezone

from apps.events import activity
from apps.events.models import Activity

from . import bounds, findings, happened, judgment, needs, opinions, review
from .knowledge.consolidate import GRACE
from .models import SYSTEM, BrainOutput

RECENT_DAYS = 90
#: The only stakes a fix nobody asked for may have.
LOW_STAKES = "low"
#: Stop when even the upper end of the interval is under this: more fixes fail than hold.
STOP_UNDER = 0.5


@dataclass(frozen=True)
class Level:
    name: str
    #: Fixes judged, and the lower bound on the share that held, to be here.
    judged: int
    held: float
    #: Fixes started a day, by itself.
    per_day: int
    #: Of findings that last happened, or were last checked, within this many days,
    days: int
    #: in at least this many sessions,
    sessions: int
    #: at least this sure today.
    sure: float


STOPPED = Level("Stopped", 20, 0.0, 0, 0, 0, 1.0)
LEVELS = (
    Level("Starting", 0, 0.0, 5, 7, 2, needs.SURE),
    Level("Proven", 20, 0.6, 10, 14, 2, needs.SURE),
    Level("Trusted", 40, 0.75, 20, 14, 1, 0.7),
)


def fixes_judged(slugs, now=None) -> tuple[int, int]:
    """(held, judged) over the recent fixes in the workspaces `slugs`."""
    now = now or timezone.now()
    history: dict[int, list] = defaultdict(list)
    for kind, at, meta in (Activity.objects.filter(
            workspace_id__in=list(slugs), kind__in=(activity.BRAIN_FINDING_DONE, activity.BRAIN_FINDING_REOPENED),
            at__gte=now - dt.timedelta(days=RECENT_DAYS)).order_by("at", "pk").values_list("kind", "at", "meta")):
        if isinstance(meta.get("output"), int):
            history[meta["output"]].append((kind, at))
    outs = {o.pk: o for o in BrainOutput.objects.filter(
        pk__in=history, kind=findings.FINDING, state=BrainOutput.ACTIVE, capability__purpose_class=SYSTEM)
        if o.fix_refs}
    reach = findings.breadth(outs.values())
    back = opinions.returned([o for o in outs.values() if o.status == findings.DONE])
    held = judged = 0
    for pk, events in history.items():
        if pk not in outs or reach[pk]["sessions"] < 2:
            continue
        for i, (kind, at) in enumerate(events):
            if kind != activity.BRAIN_FINDING_DONE or at > now - dt.timedelta(days=opinions.WATCH_DAYS):
                continue
            undone = next((then for k, then in events[i + 1:] if k == activity.BRAIN_FINDING_REOPENED), None)
            if undone is not None and undone <= at + GRACE:
                continue
            judged += 1
            held += undone is None and outs[pk].status == findings.DONE and pk not in back
    return held, judged


def level(held: int, judged: int) -> Level:
    """The level a record of `held` of `judged` fixes earns."""
    if judged >= STOPPED.judged and 1 - bounds.wilson_lower(judged - held, judged) < STOP_UNDER:
        return STOPPED
    least = bounds.wilson_lower(held, judged)
    return next(lv for lv in reversed(LEVELS) if judged >= lv.judged and least >= lv.held)


def may_fix(rows, at: Level, now=None) -> list[BrainOutput]:
    """Of `rows`, the findings an operator at this level may fix with nobody asked, best first (`review.score`)."""
    now = now or timezone.now()
    rows = [o for o in rows if o.kind == findings.FINDING and o.status == findings.OPEN
            and o.state == BrainOutput.ACTIVE and o.capability.purpose_class == SYSTEM
            and (o.judgment or {}).get("stakes") == LOW_STAKES]
    if not rows or not at.per_day:
        return []
    happened_at, reach, memo = happened.times(rows), findings.breadth(rows), {}
    # one that came back was seen before and after its fix, however few sessions the new finding cites
    roots = {o.recurs_of_id for o in rows if o.recurs_of_id}
    came_back = opinions.returned(list(BrainOutput.objects.filter(pk__in=roots))) if roots else set()
    again = {o.pk for o in rows if o.fix_refs or o.recurs_of_id in came_back}
    since = now - dt.timedelta(days=at.days)

    def ok(o: BrainOutput) -> bool:
        sure = judgment.sure_now(o, happened_at.get(o.pk), now)
        last = max(t for t in (happened_at.get(o.pk) or o.last_seen_at or o.created_at, o.checked_at) if t)
        return (needs.of(o, faded=findings.faded(o, findings.fade_days_of(o, memo), now), sure=sure) == needs.START
                and sure >= at.sure and last >= since and (reach[o.pk]["sessions"] >= at.sessions or o.pk in again))

    return sorted((o for o in rows if ok(o)), reverse=True,
                  key=lambda o: (review.score(o, reach[o.pk], happened_at.get(o.pk), now), o.pk))
