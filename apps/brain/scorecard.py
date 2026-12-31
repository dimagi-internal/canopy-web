"""How well each learner target's findings land (`GET /api/brain/scorecard`, the brain page's Setup tab).

Per target at the pinned workspace and below (`api_manage.targets_out`), over the findings its runs made that the viewer
may read (`outputs.visible_to`, the same legs as the Findings tab, never wider; a merged duplicate is not counted):

* **weeks**: the last `WEEKS` weeks (UTC, Monday first), the findings made each week by where each stands now;
* **done** and **fixed**: a fix went out for both; `done` when its problem stopped, `fixed` when it is too soon to say or it
  came back (`opinions.after`);
* **precision**: of those, the share the people took up, accepted, fixed or done over those and the dismissed; null while
  nothing has been decided;
* **by people**: of those decided, how many a person decided: an operator deciding its own learner's findings proves
  little;
* **quiet**: why a target that is on has never run;
* **open** and **faded**: the open or accepted findings now, split by whether a run re-saw them within the window of
  their type (`findings.faded`);
* **came back**: findings made in the weeks that repeat one already done (`recurs_of`): a fix that did not hold;
* **bands**: per band of confidence, how many predictions held, missed or still wait (`judgment.bands`, over all its
  findings): whether a learner that says it is sure is right.
* **runs** and **health**: its latest runs and how each went at reading what it was served (`health`).

Counts only, never a finding's words."""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from apps.agents.models import Agent

from . import findings, health, judgment, opinions, outputs, targets
from .api_manage import targets_out
from .models import BrainOutput, BrainTarget

#: How many weeks the scorecard covers.
WEEKS = 8
#: A finding whose fix went out and whose problem is not known to have stopped.
FIXED = "fixed"
STATUSES = (findings.OPEN, findings.ACCEPTED, FIXED, findings.DONE, findings.DISMISSED)


def week_starts(now=None, weeks: int = WEEKS) -> list[dt.date]:
    """The Mondays (UTC) of the last `weeks` weeks, oldest first, this week's last."""
    today = (now or timezone.now()).astimezone(dt.UTC).date()
    monday = today - dt.timedelta(days=today.weekday())
    return [monday - dt.timedelta(weeks=n) for n in range(weeks - 1, -1, -1)]


def precision(accepted: int, done: int, dismissed: int) -> float | None:
    decided = accepted + done + dismissed
    return round((accepted + done) / decided, 3) if decided else None


def of_target(rows: list[BrainOutput], starts: list[dt.date], now=None, after: dict[int, str] | None = None) -> dict:
    """One target's figures from its findings (`rows`, already the viewer's); `after` is `opinions.after` of them."""
    now = now or timezone.now()
    after = opinions.after(rows, now) if after is None else after
    first = dt.datetime.combine(starts[0], dt.time.min, tzinfo=dt.UTC)
    weeks = {d: dict.fromkeys(STATUSES, 0) for d in starts}
    totals = dict.fromkeys(STATUSES, 0)
    came_back = open_now = faded_now = by_people = 0
    memo: dict = {}
    agents = set(Agent.objects.filter(user_id__in={o.status_by_id for o in rows if o.status_by_id})
                 .values_list("user_id", flat=True)) if any(o.status_by_id for o in rows) else set()
    for o in rows:
        if o.status in findings.FOLDS_INTO and o.state == BrainOutput.ACTIVE:
            if findings.faded(o, findings.fade_days_of(o, memo), now):
                faded_now += 1
            else:
                open_now += 1
        if o.created_at < first or o.status not in totals:
            continue
        day = o.created_at.astimezone(dt.UTC).date()
        week = day - dt.timedelta(days=day.weekday())
        stands = FIXED if o.status == findings.DONE and after.get(o.pk) != opinions.QUIET else o.status
        if week in weeks:
            weeks[week][stands] += 1
        totals[stands] += 1
        came_back += o.recurs_of_id is not None
        by_people += (o.status != findings.OPEN and o.status_by_id is not None
                      and o.status_by_id not in agents)
    return {"weeks": [{"week": d, **weeks[d]} for d in starts], **totals,
            "precision": precision(totals[findings.ACCEPTED], totals[FIXED] + totals[findings.DONE], totals[findings.DISMISSED]),
            "by_people": by_people, "open_now": open_now, "faded_now": faded_now, "came_back": came_back,
            "bands": judgment.bands(rows)}


def why_never_ran(ids) -> dict[int, str]:
    """Per target that has never run: what stops it, or that nothing it may read has come yet."""
    rows = BrainTarget.objects.filter(pk__in=ids).select_related("capability", "project", "group", "agent", "person",
                                                                 "schedule__agent", "schedule__created_by")
    return {t.pk: targets.why_not(t, accountable=t.schedule.created_by)
            or ("Waiting for its next scheduled time" if targets.has_new(t) else "No session it may read yet")
            for t in rows}


def scorecard(user, pin: str, slugs, *, as_person: bool, acting=None, now=None) -> dict:
    """Every target at `pin` and below in `slugs`, with its figures over the findings `user` may read."""
    slugs = set(slugs)
    aimed = [t for t in targets_out(acting if acting is not None else user, pin) if t["workspace"] in slugs]
    starts = week_starts(now)
    visible = (findings.current(outputs.visible_to(user, as_person=as_person, acting=acting))
               .filter(workspace_id__in=slugs, run__target_id__in=[t["id"] for t in aimed])
               .exclude(status=findings.DUPLICATE)
               .select_related("capability", "run"))
    by_target: dict[int, list] = {}
    for o in visible:
        by_target.setdefault(o.run.target_id, []).append(o)
    after = opinions.after([o for rows in by_target.values() for o in rows], now)
    runs = health.of_targets([t["id"] for t in aimed])
    never = why_never_ran([t["id"] for t in aimed if t["enabled"] and t["last_run"] is None])
    return {"weeks": starts, "targets": [
        {"target": t["id"], "learner": t["learner"], "label": t["label"], "workspace": t["workspace"],
         "project": t["project"], **of_target(by_target.get(t["id"], []), starts, now, after),
         "quiet": never.get(t["id"], ""),
         **runs.get(t["id"], {"runs": [], "health": {}})} for t in aimed]}
