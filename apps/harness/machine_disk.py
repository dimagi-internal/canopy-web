"""Where a cloud machine's disk goes, by agent and session: `MachineSample.disk_use`, which each
runner measures about every half hour (`runner/ec2/cloud_runner.py --measure-disk`).

Who sees what: the machine's totals are for whoever sees the machine; an agent is named to a
member of its workspace, and a session to whoever may read it. The rest is counted under
"other agents" and "private", so the numbers add up for every reader.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from django.db.models import OuterRef, Subquery

from apps.agents.models import Agent
from apps.canopy_sessions import access
from apps.canopy_sessions.models import Session
from apps.workspaces import services as wsvc

from .models import MachineSample

#: The chart draws a line for each of this many agents, the largest now.
LINES = 5
SESSIONS_LISTED = 25
#: A measurement is about half an hour from the next: no finer step is drawn.
STEP = 3600


def _measured(**which):
    return MachineSample.objects.filter(disk_use__isnull=False, **which)


def newest(runner_ids) -> dict:
    """{runner id: its newest sample that carries a measurement}."""
    last = _measured(runner_id=OuterRef("runner_id")).order_by("-at").values("at")[:1]
    return {s.runner_id: s for s in _measured(runner_id__in=runner_ids).filter(at=Subquery(last))}


def visible_agents(request) -> set[str]:
    return set(Agent.objects.filter(workspace_id__in=wsvc.request_workspace_slugs(request))
               .values_list("slug", flat=True))


def _agents(uses, seen: set[str]) -> dict[str, dict[str, int]]:
    """{agent, "" for those the caller can't see: {sessions, caches, temp, other}} over runners' measurements."""
    out: dict[str, dict[str, int]] = defaultdict(lambda: {"sessions": 0, "caches": 0, "temp": 0, "other": 0})
    for use in uses:
        for a in use.get("agents") or ():
            row = out[a["agent"] if a["agent"] in seen else ""]
            for kind in row:
                row[kind] += a.get(f"{kind}_mb") or 0
    return out


def _held(use: dict) -> int:
    """All one runner's measurement says it holds: its agents' folders and what they share."""
    return (use.get("shared_mb") or 0) + sum(
        a.get(f"{kind}_mb") or 0 for a in use.get("agents") or () for kind in ("sessions", "caches", "temp", "other"))


def unseen_mb(uses: list[dict]) -> int:
    """What the machine's runners not among `uses` hold: each says what all the others do."""
    everyone = max((_held(use) + use["other_runners_mb"] for use in uses
                    if use.get("other_runners_mb") is not None), default=0)
    return max(0, everyone - sum(map(_held, uses)))


def largest(samples, seen: set[str], n: int = 3) -> list[dict]:
    """The agents that hold the most on a machine, as its row in the list says them."""
    held = {slug: sum(row.values()) for slug, row in _agents([s.disk_use for s in samples], seen).items() if slug}
    return [{"name": slug, "mb": mb} for slug, mb in sorted(held.items(), key=lambda kv: (-kv[1], kv[0]))[:n] if mb]


def _sessions(use_of) -> dict[str, tuple[str, int]]:
    return {s["session"]: (s["agent"], s["mb"]) for use in use_of for s in use.get("sessions") or ()}


def detail(request, runner_ids, since, until, step: int) -> dict | None:
    """One machine's newest measurement in the range, how each part changed since the first, and
    the largest agents over time. None when nothing was measured."""
    history = list(_measured(runner_id__in=runner_ids, at__gte=since, at__lt=until).order_by("at")
                   .only("runner_id", "at", "disk_use", "disk_total_mb", "disk_free_mb"))
    if not history:
        return None
    first, last = {}, {}
    for s in history:
        first.setdefault(s.runner_id, s)
        last[s.runner_id] = s
    # A runner that left the machine long before is no part of how it is now.
    end = max(s.at for s in last.values())
    now = [s for s in last.values() if end - s.at <= dt.timedelta(hours=3)]
    then = [first[s.runner_id] for s in now]
    compared = max(s.at for s in then) < end

    seen = visible_agents(request)
    agents, before = _agents([s.disk_use for s in now], seen), _agents([s.disk_use for s in then], seen)
    total = {slug: sum(row.values()) for slug, row in agents.items()}
    rows = [{"agent": slug, "mb": total[slug], **{f"{k}_mb": v for k, v in row.items()},
             "change_mb": total[slug] - sum(before[slug].values()) if compared else None}
            for slug, row in sorted(agents.items(), key=lambda kv: (-total[kv[0]], kv[0]))]

    held, held_before = _sessions([s.disk_use for s in now]), _sessions([s.disk_use for s in then])
    top = sorted(held.items(), key=lambda kv: -kv[1][1])[:SESSIONS_LISTED]
    readable = access.readable_ids(request.user, [sid for sid, _ in top])
    known = {str(s.pk): s for s in Session.objects.filter(pk__in=readable).select_related("agent")}
    sessions = []
    for sid, (slug, mb) in top:
        s = known.get(sid)
        slug = slug or (s.agent.slug if s and s.agent_id else "")
        sessions.append({
            "session_id": s.pk if s else None, "workspace": (s.workspace_id or "") if s else "",
            "title": s.title if s else "", "agent": slug if slug in seen else "", "mb": mb,
            # Not among the largest then: it was small or not here, which is not a number.
            "change_mb": mb - held_before[sid][1] if compared and sid in held_before else None})

    shared = sum(s.disk_use.get("shared_mb") or 0 for s in now)
    folders = max((s.disk_use.get("folders") or [] for s in now), key=len)   # the machine's, read by each
    used = max((s.disk_total_mb or 0) - (s.disk_free_mb or 0) for s in now)
    unseen = unseen_mb([s.disk_use for s in now])
    drawn = [r["agent"] for r in rows if r["agent"]][:LINES]
    step = max(STEP, step)
    points: dict[int, dict[int, MachineSample]] = defaultdict(dict)
    for s in history:
        points[int(s.at.timestamp()) // step * step][s.runner_id] = s      # the step's last
    series = []
    for at, by_runner in sorted(points.items()):
        sums = _agents([s.disk_use for s in by_runner.values()], seen)
        series.append({"at": dt.datetime.fromtimestamp(at, dt.UTC),
                       "mb": [sum(sums[slug].values()) if slug in sums else 0 for slug in drawn]})
    return {
        "measured_at": end, "compared_to": max(s.at for s in then) if compared else None,
        "partial": any(s.disk_use.get("partial") for s in now),
        "used_mb": used, "agents": rows, "sessions": sessions,
        "session_count": sum(s.disk_use.get("session_count") or 0 for s in now),
        "shared_mb": shared, "folders": folders,
        "other_runners_mb": unseen,
        "rest_mb": max(0, used - sum(total.values()) - shared - unseen - sum(f["mb"] for f in folders)),
        "step_seconds": step, "lines": drawn, "points": series,
    }

