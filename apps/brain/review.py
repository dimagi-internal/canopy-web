"""The weekly review: a short, ranked list of open findings a person should act on — never an open-ended inbox.

A finding waits on whoever may set its status (`findings.acts_for`: the people its audience answers to — a system
finding's workspace owners and admins, a project finding's project people). Each sees at most `CAP` a week: the ones
that need an answer or can be started now (`needs`), ranked by `score`. The rest stays in the Findings tab; the count
says how many. The random audits (`audits`) are what measures the findings nobody is asked about here.
"""
from __future__ import annotations

import datetime as dt
import math

from django.utils import timezone

from . import findings, happened, needs, outputs
from .models import AGGREGATE, BrainOutput

#: How many findings one person is asked to decide in a week.
CAP = 10
#: How much each severity counts; a project's tasks and risks state none and count as medium.
SEVERITY = {"high": 1.5, "medium": 1.0, "low": 0.6}
#: How much high stakes add to it.
HIGH_STAKES = 2.0
HIGH, MEDIUM, LOW = "high", "medium", "low"
IMPACT = {HIGH: 3.0, MEDIUM: 2.0, LOW: 1.0}
#: How sure a finding nobody rated is taken to be.
UNRATED = 0.25
#: What age takes away: half of `1 - OLDEST` every `HALF_LIFE_DAYS`, never below `OLDEST`, since an old problem nobody
#: fixed is still a problem.
OLDEST = 0.4
HALF_LIFE_DAYS = 14


def impact(out: BrainOutput) -> str:
    """How much it matters, in one word: its severity and its stakes together."""
    body = out.body if isinstance(out.body, dict) else {}
    weight = SEVERITY.get(str(body.get("severity") or "").lower(), 1.0)
    if (out.judgment or {}).get("stakes") == "high":
        weight *= HIGH_STAKES
    return HIGH if weight >= 1.5 else MEDIUM if weight >= 1.0 else LOW


def score(out: BrainOutput, reach: dict, happened_at: dt.datetime | None, now: dt.datetime) -> float:
    """Higher first, from 0 to about 3.5: its impact, times how sure learning is, times how recently it happened, the
    three things the page shows beside it, so the order explains itself. Then a little for how many people it reached
    and how often it was seen, which settles ties. `happened_at` is `happened.times`'; without one, when it was last
    read (all an aggregate pattern may ever show, `api_admin._UNTRACEABLE`)."""
    c = (out.judgment or {}).get("confidence")
    sure = c if isinstance(c, (int, float)) else UNRATED
    traceable = out.capability.purpose_class != AGGREGATE
    at = (happened_at if traceable else None) or out.last_seen_at or out.created_at
    days = max((now - at).total_seconds() / 86400, 0)
    fresh = OLDEST + (1 - OLDEST) * 0.5 ** (days / HALF_LIFE_DAYS)
    return (IMPACT[impact(out)] * sure * fresh + 0.03 * math.log1p(max(reach.get("people", 0), 0))
            + 0.02 * math.log1p(out.seen))


def decidable(user, workspace_slugs, *, kinds=(findings.FINDING,)) -> list[BrainOutput]:
    """Every open output of `kinds` (None: any) in `workspace_slugs` that `user`, as the person themselves, may decide."""
    open_ = (outputs.visible_to(user, as_person=True)
             .filter(workspace_id__in=list(workspace_slugs), status=findings.OPEN)
             .select_related("capability", "status_by", "run__session__agent"))
    if kinds is not None:
        open_ = open_.filter(kind__in=kinds)
    memo: dict = {}
    return [o for o in open_ if findings.acts_for(user, o, memo)]


def queue(user, workspace_slugs, *, cap: int = CAP) -> tuple[list[BrainOutput], int]:
    """(what `user` should act on this week, best first, at most `cap`; how many need an answer or can be started)."""
    memo: dict = {}
    mine = [o for o in decidable(user, workspace_slugs, kinds=None)
            if needs.of(o, faded=findings.faded(o, findings.fade_days_of(o, memo))) in (needs.ANSWER, needs.START)]
    reach, at, now = findings.breadth(mine), happened.times(mine), timezone.now()
    ranked = sorted(mine, key=lambda o: (-score(o, reach[o.pk], at.get(o.pk), now), o.pk))
    return ranked[:max(1, cap)], len(mine)
