"""What someone who runs a workspace could do next to move its numbers: the open findings they may decide, best first,
each saying what in the numbers it is about.

The ranking is Brain's own (`brain.review.score`), lifted when the finding is about something the numbers already show:
an agent among those most failed runs came from lately, or a finding that has waited so long it is one of the "waiting
21+ days". `because` says which, as a fact and never as a promise that fixing it moves the number.

It is a read of its own, apart from the pulse, because a finding's words are not for everyone the numbers are for: only
findings the person may decide, as themselves, and never in the dynamic-view catalog, whose authors choose what is shown.
"""
from __future__ import annotations

from collections import Counter

from django.utils import timezone

from apps.brain import findings, happened, review
from apps.brain.api_admin import outputs_out
from apps.brain.models import BrainOutput
from apps.workspaces import permissions as perms
from apps.workspaces.models import Workspace

from . import areas, trends
from .counts import STALE_DAYS
from .weeks import recent

#: Opportunities a page shows, unless it asks for more.
SHOWN = 5
MOST = 20
#: How much a finding rises for being about something the numbers show (`review.score` runs from 0 to about 3.5).
LIFT_AGENT = 0.5
LIFT_STALE = 0.25


def place(out: BrainOutput) -> str:
    """The repository a finding's fix belongs in, "" when it names none."""
    belongs = (out.body or {}).get("fix_belongs")
    return str(belongs.get("repo") or "").strip() if isinstance(belongs, dict) else ""


def about_agents(out: BrainOutput) -> set[str]:
    """The agents a finding is about: where its fix belongs, and every agent its facts say it affects."""
    body = out.body or {}
    belongs, stated = body.get("fix_belongs"), body.get("facts")
    got = {str(belongs.get("agent") or "").strip()} if isinstance(belongs, dict) else set()
    for f in stated if isinstance(stated, list) else []:
        obj = str(f.get("object") or "") if isinstance(f, dict) else ""
        if obj.startswith("agent:"):
            got.add(obj.removeprefix("agent:"))
    return got - {""}


def _failing(slugs: list[str], now) -> dict[str, tuple[str, int, int]]:
    """{agent: (name, its failed runs, everyone's)} over the newest whole weeks, for the agents most of them came
    from."""
    weeks = recent(trends.SPAN + 1, now=now)[:-1]
    keys = [w.key for w in weeks]
    failed = {key: sum(a.failed[k] for k in keys)
              for (_, key), a in areas.count_areas(slugs, weeks, agents_only=True).items()}
    total = sum(failed.values())
    top = [s for s, n in sorted(failed.items(), key=lambda kv: (-kv[1], kv[0])) if n][:trends.DRIVERS]
    names = areas.agent_names(top)
    return {s: (names.get(s, (s, ""))[0], failed[s], total) for s in top}


def _because(out: BrainOutput, failing: dict[str, tuple[str, int, int]], now) -> tuple[str, str, float]:
    """(the measure a finding is about, why in words, how far it lifts the finding); ("", "", 0) when no number shows
    it."""
    hit = [s for s in failing if s in about_agents(out)]
    if hit:
        name, n, total = failing[hit[0]]
        return ("runs_failed", f"About {name}, which had {n} of the {total} failed runs in the last {trends.SPAN} "
                               f"whole weeks.", LIFT_AGENT)
    waited = (now - out.created_at).days
    if waited >= STALE_DAYS:
        return "open_stale", f"Waiting {waited} days for someone to decide.", LIFT_STALE
    return "", "", 0.0


def view(user, root: Workspace, slugs: list[str], *, repo: str | None = None, limit: int = SHOWN, now=None) -> dict:
    """The opportunities of `root` for `user` as the person themselves, over `slugs` (the tree they read): `limit` of
    them, only those whose fix belongs in `repo` when it is given ("" for the ones that name none)."""
    now = now or timezone.now()
    rows = review.decidable(user, slugs)
    places = Counter(place(o) for o in rows)
    run_by_them = perms.slugs_with(user, perms.LOGS_READ)
    runs = [s for s in slugs if s in run_by_them]
    failing = _failing(runs, now) if rows and runs else {}
    wanted = [o for o in rows if repo is None or place(o) == repo]
    reach, at = findings.breadth(wanted), happened.times(wanted)
    why = {o.pk: _because(o, failing, now) for o in wanted}
    wanted.sort(key=lambda o: (-(review.score(o, reach[o.pk], at.get(o.pk), now) + why[o.pk][2]), o.pk))
    best = wanted[:max(1, min(limit, MOST))]
    drawn = outputs_out(user, best, as_person=True)
    return {"workspace": root.slug, "open": len(rows),
            "places": [{"repo": r, "open": n} for r, n in sorted(places.items(), key=lambda kv: (-kv[1], kv[0]))],
            "opportunities": [{"finding": f, "measure": why[o.pk][0], "because": why[o.pk][1]}
                              for o, f in zip(best, drawn, strict=True)]}
