"""What learning may fix with nobody asked, earned by how many of its fixes hold.

A fix is judged once it has had `opinions.WATCH_DAYS` to fail (`fixes_judged`): it held when the finding is still done and
nothing says it came back (`opinions.returned`), and did not when it was reopened or came back. Only fixes of `system`
findings seen in two or more sessions count (a one-off that never repeats proves nothing), that name what fixed them, and
only the last `RECENT_DAYS`, so the record is of how learning works now. Pressing Undo is not a fix that failed.

The share that held is read as the lower end of its Wilson interval (`bounds`), never bare: nine of ten is not 90%. That
decides the level (`level`), in both directions, unless a workspace's owners chose one until a date (`pace`, `in_force`).
A level says how readily a finding is worked with nobody asked: how lately it happened, in how many sessions, how sure
learning still is. It is never a number of fixes: an operator works everything its level offers. The bolder levels offer
findings learning is no longer sure of, so an operator checks that the problem is still there before fixing it. Whatever the
level, only a finding that needs nobody's choice, was not held back by its run and has not faded is offered (`may_fix`), and
only a low-stakes one or one whose fix just makes something stricter (`judgment.stricter` says what it then refuses, hides,
narrows or records). Any other high stakes (who
may see or do what, consent, money, messages to people) is a person's at every level, and `STOPPED` stands whatever was
chosen: when more fixes fail than hold, more of them is not the answer. This starts nothing: an operator reads it and works
what it lists.

`started_today` counts the findings an agent already took up with nobody asked. The same record after only `EARLY_DAYS` says
sooner how the newest fixes are doing; it earns nothing."""
from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass

from django.utils import timezone

from apps.events import activity
from apps.events.models import Activity, Event

from . import bounds, budget, facts, findings, happened, judgment, needs, opinions, pace, review, runs
from .knowledge.consolidate import GRACE
from .models import SYSTEM, BrainOutput

RECENT_DAYS = 90
#: How soon a fix is worth a first look: most problems that come back do so within this many days.
EARLY_DAYS = 5
#: The stakes a fix nobody asked for may have; higher ones only when it is just stricter (`_safe`).
LOW_STAKES = "low"
#: Stop when even the upper end of the interval is under this: more fixes fail than hold.
STOP_UNDER = 0.5


@dataclass(frozen=True)
class Level:
    name: str
    #: Fixes judged, and the lower bound on the share that held, to be here.
    judged: int
    held: float
    #: Works findings that last happened, or were last checked, within this many days (None: any still fresh)
    days: int | None
    #: and are this likely when seen in two or more sessions, or back after a fix,
    sure: float
    #: or this likely when seen in one (None: never on one session).
    sure_once: float | None
    #: Whether a record can earn it; one that cannot is only ever chosen (`pace`).
    earned: bool = True


STOPPED = Level("Stopped", 20, 0.0, 0, 1.0, None)
#: Least aggressive first.
LEVELS = (
    Level("Careful", 0, 0.0, 7, needs.SURE, None),
    Level("Steady", 20, 0.6, 14, needs.SURE, None),
    Level("Bold", 40, 0.75, 30, 0.4, 0.7),
    Level(pace.MAXIMUM, 0, 0.0, None, 0.25, 0.25, earned=False),
)


def started_today(slugs, now=None) -> int:
    """How many findings in the workspaces `slugs` an agent took up since midnight UTC with nobody asking for it."""
    return (Event.objects.filter(workspace_id__in=list(slugs), source="brain.output", kind="output.status",
                                 first_seen_at__gte=budget.day_start(now), payload__to=findings.ACCEPTED,
                                 payload__initiative=facts.UNPROMPTED)
            .values("payload__output").distinct().count())


def fixes_judged(slugs, now=None, *, days: int = opinions.WATCH_DAYS) -> tuple[int, int]:
    """(held, judged) over the recent fixes in the workspaces `slugs` that have had `days` to fail."""
    got = judged(slugs, now, days)
    return sum(held for *_, held in got), len(got)


def last_said(out: BrainOutput, at: dt.datetime, held: bool) -> str | None:
    """What the last check made after `at` that agrees with `held` said it was ("" when it said nothing); None when
    there was no such check."""
    checks = [s for s in (out.judgment or {}).get("scored") or [] if isinstance(s, dict) and s.get("at")
              and bool(s.get("held")) == held and dt.datetime.fromisoformat(s["at"]) > at]
    return (checks[-1].get("because") or "") if checks else None


def reasons(slugs, now=None) -> list[dict]:
    """The fixes `fixes_judged` counts, by whether each held and what the last check that agrees said (`judgment.MISSED`,
    `HELD`). It explains the count and is no part of it."""
    said = Counter()
    for out, at, held in judged(slugs, now, opinions.WATCH_DAYS):
        because = last_said(out, at, held)
        said[held, "unchecked" if because is None else because or "not_said"] += 1
    return [{"held": held, "because": why, "fixes": n} for (held, why), n in
            sorted(said.items(), key=lambda x: (x[0][0], -x[1], x[0][1]))]


def judged(slugs, now, days: int) -> list[tuple[BrainOutput, dt.datetime, bool]]:
    """(the finding, when it was marked done, whether that fix held) per judged fix."""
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
    got = []
    for pk, events in history.items():
        if pk not in outs or reach[pk]["sessions"] < 2:
            continue
        for i, (kind, at) in enumerate(events):
            if kind != activity.BRAIN_FINDING_DONE or at > now - dt.timedelta(days=days):
                continue
            undone = next((then for k, then in events[i + 1:] if k == activity.BRAIN_FINDING_REOPENED), None)
            if undone is not None and undone <= at + GRACE:
                continue
            got.append((outs[pk], at, undone is None and outs[pk].status == findings.DONE and pk not in back))
    return got


def level(held: int, judged: int) -> Level:
    """The level a record of `held` of `judged` fixes earns."""
    if judged >= STOPPED.judged and 1 - bounds.wilson_lower(judged - held, judged) < STOP_UNDER:
        return STOPPED
    least = bounds.wilson_lower(held, judged)
    return next(lv for lv in reversed(LEVELS) if lv.earned and judged >= lv.judged and least >= lv.held)


def in_force(earned: Level, setting) -> Level:
    """The level that holds: the one chosen (`pace.chosen`), else the one earned. `STOPPED` stands whatever was chosen."""
    if setting is None or earned is STOPPED:
        return earned
    return next((lv for lv in LEVELS if lv.name == setting.level), earned)


def _safe(out: BrainOutput) -> bool:
    """Whether a wrong fix of `out` could at worst refuse too much: low stakes, or high ones with a fix that is only stricter."""
    j = out.judgment or {}
    return j.get("stakes") == LOW_STAKES or bool(str(j.get("stricter") or "").strip())


def _runs_of(o: BrainOutput) -> set[int]:
    seen = o.sightings if isinstance(o.sightings, list) else []
    return {r for r in (o.run_id, *(s.get("run") for s in seen if isinstance(s, dict))) if isinstance(r, int)}


def may_fix(rows, at: Level, now=None) -> list[BrainOutput]:
    """Of `rows`, the findings an operator at this level may fix with nobody asked, best first (`review.score`)."""
    now = now or timezone.now()
    rows = [o for o in rows if o.kind == findings.FINDING and o.status == findings.OPEN
            and o.state == BrainOutput.ACTIVE and o.capability.purpose_class == SYSTEM
            and _safe(o)]
    # A learning run fixes what it routed `act` before it ends (canopy's brain-learn): until then it is taken, by the run
    # that emitted it or by one that saw it again since.
    taken = {o.pk: _runs_of(o) for o in rows if (o.judgment or {}).get("route") == judgment.ACT}
    at_work = runs.at_work(set().union(*taken.values()), now)
    rows = [o for o in rows if not taken.get(o.pk, set()) & at_work]
    if not rows or at is STOPPED:
        return []
    happened_at, reach, memo = happened.times(rows), findings.breadth(rows), {}
    # one that came back was seen before and after its fix, however few sessions the new finding cites
    roots = {o.recurs_of_id for o in rows if o.recurs_of_id}
    came_back = opinions.returned(list(BrainOutput.objects.filter(pk__in=roots))) if roots else set()
    again = {o.pk for o in rows if o.fix_refs or o.recurs_of_id in came_back}
    since = now - dt.timedelta(days=at.days) if at.days is not None else None

    def ok(o: BrainOutput) -> bool:
        sure = judgment.sure_now(o, happened_at.get(o.pk), now)
        last = max(t for t in (happened_at.get(o.pk) or o.last_seen_at or o.created_at, o.checked_at) if t)
        least = at.sure if reach[o.pk]["sessions"] >= 2 or o.pk in again else at.sure_once
        if sure is None or least is None or sure < least or (since is not None and last < since):
            return False
        # how sure is the level's to ask (above); everything else that makes a finding wait still does
        return needs.of(o, faded=findings.faded(o, findings.fade_days_of(o, memo), now), sure=1.0) == needs.START

    return sorted((o for o in rows if ok(o)), reverse=True,
                  key=lambda o: (review.score(o, reach[o.pk], happened_at.get(o.pk), now), o.pk))
