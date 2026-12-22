"""The weekly review: a short, ranked list of open findings a person should decide — never an open-ended inbox.

A finding waits on whoever may set its status (`findings.acts_for`: the people its audience answers to — a system
finding's workspace owners and admins, a project finding's project people). Each sees at most `CAP` a week, ranked by
`score`: what is at stake, how unsure the learner is (a decision teaches most where it was least sure), whether the
shadow auto-decider proposed something (deciding those is what earns automation its gate), how long it has waited
and how often it was seen. The rest stays in the Findings tab; the count says how many.
"""
from __future__ import annotations

import math

from django.utils import timezone

from . import findings, outputs
from .models import BrainOutput

#: How many findings one person is asked to decide in a week.
CAP = 10


def score(out: BrainOutput, reach: dict, now=None) -> float:
    """Higher first. High stakes double the weight; uncertainty (confidence near 0.5) adds up to one; a shadow proposal
    adds half; each week waited adds a third, up to a month; repeated sightings add a little, logarithmically."""
    now = now or timezone.now()
    j = out.judgment or {}
    c = j.get("confidence")
    unsure = 1 - abs(2 * c - 1) if isinstance(c, (int, float)) else 0.5
    stakes = 2.0 if j.get("stakes") == "high" else 1.0
    weeks = min(4.0, (now - out.created_at).days / 7) if out.created_at else 0.0
    return (stakes * (1 + unsure) + (0.5 if (out.shadow or {}).get("would") else 0.0) + weeks / 3
            + 0.2 * math.log1p(max(reach.get("people", 0), 1)) + 0.1 * math.log1p(out.seen))


def decidable(user, workspace_slugs) -> list[BrainOutput]:
    """Every open finding in `workspace_slugs` that `user`, as the person themselves, may decide."""
    open_ = list(outputs.visible_to(user, as_person=True)
                 .filter(workspace_id__in=list(workspace_slugs), kind=findings.FINDING, status=findings.OPEN)
                 .select_related("capability", "status_by", "run__session__agent"))
    memo: dict = {}
    return [o for o in open_ if findings.acts_for(user, o, memo)]


def queue(user, workspace_slugs, *, cap: int = CAP, now=None) -> tuple[list[BrainOutput], int]:
    """(the findings `user` should decide this week, best first, at most `cap`; how many open ones they may decide)."""
    mine = decidable(user, workspace_slugs)
    reach = findings.breadth(mine)
    ranked = sorted(mine, key=lambda o: (-score(o, reach[o.pk], now), o.pk))
    return ranked[:max(1, cap)], len(mine)
