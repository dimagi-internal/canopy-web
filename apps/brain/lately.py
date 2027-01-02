"""How learning went over the last hours (`GET /api/w/<ws>/brain/lately`): what it read, what it fixed, what came
undone, and what that took. One read, so "how was last night" is not pieced together from the runs, the findings and
the events.

Counts what is already kept and writes nothing. Runs are those the caller sees (`state._runs`), findings the `system`
ones they may read (`outputs.visible_to`), each finding once however often it changed.

* **Reading**: the runs that started in the window, how each went (`health`), how long they took and how much of that
  came after the last session was served. A run that goes on long after it has read holds up the next one.
* **Tokens** are what the machines reported for those runs' conversations. `runs_without_tokens` says how many
  finished runs nothing was reported for: their cost is unknown, never nothing.
* **Fixing**: the findings that became done, split by whether they name a regression test and whether they were raised
  in the same window; those taken up and not finished; and the fixes that did not hold, each with what a check saw."""
from __future__ import annotations

import datetime as dt

from django.db.models import Count, F, Max, Sum
from django.utils import timezone

from apps.events import activity
from apps.events.models import Activity, SessionUsage

from . import evidence, findings, health, state
from .knowledge.consolidate import GRACE
from .models import SYSTEM, BrainOutput, BrainRun, BrainRunRead

MAX_HOURS = 14 * 24
#: The slowest runs and the findings named, at most: the counts beside them are of all.
SLOWEST, NAMED = 3, 30


def _minutes(span: dt.timedelta) -> int:
    return max(0, round(span.total_seconds() / 60))


def reading(user, slugs, since: dt.datetime, now: dt.datetime) -> dict:
    slugs = set(slugs)
    runs = list(state._runs(user, slugs, state._admin_slugs(user, slugs)).filter(created_at__gte=since)
                .select_related("capability"))
    ids = [r.pk for r in runs]
    counts = health.reads_of(ids)
    last = dict(BrainRunRead.objects.filter(run_id__in=ids).order_by().values_list("run_id").annotate(at=Max("read_at")))
    raised = dict(BrainOutput.objects.filter(run_id__in=ids).order_by().values_list("run_id").annotate(n=Count("pk")))
    spent = dict(SessionUsage.objects.filter(session_id__in=[r.session_id for r in runs if r.session_id]).order_by()
                 .values_list("session_id").annotate(n=Sum(F("input_tokens") + F("output_tokens"))))
    rows = []
    for r in runs:
        end = r.finished_at or now
        went = health.of_run(r, counts)
        rows.append({"run": r.pk, "learner": r.capability.slug, "scope": r.scope, "health": went["health"],
                     "read": went["served"] - went["unreceived"], "findings": raised.get(r.pk, 0),
                     "minutes": _minutes(end - r.created_at),
                     "minutes_after_reading": _minutes(end - last[r.pk]) if r.pk in last else 0})
    finished = [r for r in runs if r.state != BrainRun.OPEN]
    return {"runs": len(rows), "running": len(runs) - len(finished),
            "unwell": sum(1 for x in rows if x["health"] not in (health.OK, health.RUNNING)),
            "read": sum(x["read"] for x in rows), "findings": sum(x["findings"] for x in rows),
            "minutes": sum(x["minutes"] for x in rows),
            "minutes_after_reading": sum(x["minutes_after_reading"] for x in rows),
            "tokens": sum(int(n or 0) for n in spent.values()),
            "runs_without_tokens": sum(1 for r in finished if not spent.get(r.session_id)),
            "slowest": sorted(rows, key=lambda x: (-x["minutes"], x["run"]))[:SLOWEST]}


def _why(out: BrainOutput, since: dt.datetime) -> str:
    """Why `out`'s fix did not hold, the newest word in the window: what a check that reopened it saw (its last failed
    prediction), or what whoever set it back said. Neither: what its status says."""
    failed = [s for s in (out.judgment or {}).get("scored") or [] if isinstance(s, dict) and s.get("held") is False]
    back = (out.fix_proof or {}).get(findings.REOPENED) or {}
    said = [(str(s.get("at") or ""), str(s.get("why") or "")) for s in (*failed[-1:], back)]
    if back.get("untold"):                                  # set back again and nobody said why: no older word is its reason
        said = [(at, why) for at, why in said if at >= str(back["untold"])]
    _at, why = max((x for x in said if x[0] >= since.isoformat()), default=("", ""))
    return (why or out.status_why or "")[:600]


def _named(rows, since: dt.datetime | None = None) -> list[dict]:
    """`since` for the ones that were reopened: their why is what the check saw. Without it, why it was left."""
    return [{"id": o.pk, "title": o.title, "status": o.status,
             "why": _why(o, since) if since else (o.status_why or "")[:600]}
            for o in sorted(rows, key=lambda o: -o.pk)[:NAMED]]


def fixing(rows, slugs, since: dt.datetime) -> dict:
    """`rows` is the queryset of findings the caller may read."""
    rows = rows.filter(kind=findings.FINDING, capability__purpose_class=SYSTEM, workspace_id__in=list(slugs))
    history: dict[int, list] = {}
    for kind, at, meta in (Activity.objects.filter(
            workspace_id__in=list(slugs), at__gte=since - GRACE,
            kind__in=(activity.BRAIN_FINDING_DONE, activity.BRAIN_FINDING_REOPENED))
            .order_by("at", "pk").values_list("kind", "at", "meta")):
        if isinstance(meta.get("output"), int):
            history.setdefault(meta["output"], []).append((kind, at))

    def failed(events) -> bool:
        """Reopened in the window, and not as an Undo of the change just before it."""
        return any(kind == activity.BRAIN_FINDING_REOPENED and at >= since
                   and not (i and events[i - 1][0] == activity.BRAIN_FINDING_DONE and at - events[i - 1][1] <= GRACE)
                   for i, (kind, at) in enumerate(events))

    done = list(rows.filter(status=findings.DONE, status_at__gte=since))
    unfinished = list(rows.filter(status=findings.ACCEPTED, status_at__gte=since))
    reopened = list(rows.filter(pk__in=[pk for pk, events in history.items() if failed(events)]))
    return {"done": len(done), "done_with_test": sum(1 for o in done if evidence.proven(o.fix_refs)),
            "done_without_link": sum(1 for o in done if not o.fix_refs),
            "done_raised_since": sum(1 for o in done if o.created_at >= since),
            "done_high_stakes": sum(1 for o in done if (o.judgment or {}).get("stakes") == "high"),
            "unfinished": len(unfinished), "unfinished_named": _named(unfinished),
            "reopened": len(reopened), "reopened_named": _named(reopened, since)}


def lately(user, slugs, rows, *, hours: int, now=None) -> dict:
    now = now or timezone.now()
    hours = max(1, min(int(hours), MAX_HOURS))
    since = now - dt.timedelta(hours=hours)
    return {"since": since, "hours": hours, "reading": reading(user, slugs, since, now),
            "fixing": fixing(rows, slugs, since)}
