"""The weekly review: a short, ranked list of open findings a person should act on — never an open-ended inbox.

A finding waits on whoever may set its status (`findings.acts_for`: the people its audience answers to — a system
finding's workspace owners and admins, a project finding's project people). Each sees at most `CAP` a week: the ones
that need an answer or can be started now (`needs`), ranked by `score`. The rest stays in the Findings tab; the count
says how many. The random audits (`audits`) are what measures the findings nobody is asked about here.
"""
from __future__ import annotations

import math

from . import findings, needs, outputs
from .models import BrainOutput

#: How many findings one person is asked to decide in a week.
CAP = 10
#: How much each severity counts; a project's tasks and risks state none and count as medium.
SEVERITY = {"high": 1.5, "medium": 1.0, "low": 0.6}
#: How sure a finding nobody rated is taken to be.
UNRATED = 0.25


def score(out: BrainOutput, reach: dict) -> float:
    """Higher first, from 0 to about 6.5: how much it matters (stakes and severity) times how sure learning is, then a
    little for how many people it reached and how often it was seen, which mostly settles ties."""
    j = out.judgment or {}
    c = j.get("confidence")
    body = out.body if isinstance(out.body, dict) else {}
    stakes = 2.0 if j.get("stakes") == "high" else 1.0
    severity = SEVERITY.get(str(body.get("severity") or "").lower(), 1.0)
    sure = c if isinstance(c, (int, float)) else UNRATED
    return (2 * stakes * severity * sure + 0.1 * math.log1p(max(reach.get("people", 0), 0))
            + 0.05 * math.log1p(out.seen))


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
    reach = findings.breadth(mine)
    ranked = sorted(mine, key=lambda o: (-score(o, reach[o.pk]), o.pk))
    return ranked[:max(1, cap)], len(mine)
