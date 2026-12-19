"""What happened in a set of workspaces, week by week — read from the analytics fact log alone.

`count` turns `Activity` rows into one `Counts` per week. It is the only place Pulse touches a table,
and it reads only `Activity`: append-only and never purged (`docs/architecture/analytics.md`), so a
past week's counts never change once the week is over. That is why Pulse stores nothing: any week
can be counted again and comes out the same.

The cost is a fixed handful of grouped queries, however many weeks, workspaces or people
(`tests` pin it). Facts are grouped by UTC day in the database and folded into weeks here.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

from django.db.models import Count, Min
from django.db.models.functions import TruncDate

from apps.events import activity
from apps.events.models import Activity

from .weeks import Week, week_key

#: Who starts a turn that no person started: a schedule or trigger (system) or another agent.
_UNATTENDED = (Activity.SYSTEM, Activity.AGENT)


@dataclass
class Counts:
    """One week of one scope. Plain numbers and small maps; every measure is a formula over these."""

    turns: int = 0
    turns_unattended: int = 0
    turns_done: int = 0
    turns_failed: int = 0  # failed or lost: a stop (cancelled) is never a failure
    messages: int = 0
    tasks_done: int = 0
    findings_raised: int = 0
    findings_came_back: int = 0
    findings_decided: int = 0
    decision_days: list[int] = field(default_factory=list)
    #: person id -> distinct days they did anything
    people_days: dict[int, int] = field(default_factory=dict)
    #: people whose first fact ever, in this scope, is in this week
    first_seen: set[int] = field(default_factory=set)
    #: agent slug -> distinct people who worked with it
    agent_people: dict[str, int] = field(default_factory=dict)
    #: person id -> turns they started
    turns_by_person: dict[int, int] = field(default_factory=dict)


def _day_to_week(weeks: list[Week]):
    keys = {w.key for w in weeks}

    def of(day: dt.date | dt.datetime | None) -> str | None:
        if day is None:
            return None
        at = day if isinstance(day, dt.datetime) else dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)
        k = week_key(at)
        return k if k in keys else None
    return of


def count(workspace_slugs, weeks: list[Week], *, actor_id: int | None = None) -> dict[str, Counts]:
    """{week key: Counts} for `weeks` over `workspace_slugs`. With `actor_id`, only what that person did
    or had done for them (the facts whose actor they are): the "you" lens."""
    out = {w.key: Counts() for w in weeks}
    if not weeks or not workspace_slugs:
        return out
    of = _day_to_week(weeks)
    facts = Activity.objects.filter(workspace_id__in=list(workspace_slugs), at__gte=weeks[0].start,
                                    at__lt=weeks[-1].end).order_by()
    if actor_id is not None:
        facts = facts.filter(actor_id=actor_id)
    dated = facts.annotate(day=TruncDate("at", tzinfo=dt.UTC))

    kinds = (activity.TURN_ENQUEUED, activity.TURN_FINISHED, activity.CHAT_MESSAGE, activity.TASK_DONE,
             activity.BRAIN_FINDING_RAISED, activity.BRAIN_FINDING_DECIDED)
    for row in (dated.filter(kind__in=kinds)
                .values("day", "kind", "actor_kind", "meta__status", "meta__came_back").annotate(n=Count("id"))):
        k = of(row["day"])
        if k is None:
            continue
        c, n, kind = out[k], row["n"], row["kind"]
        if kind == activity.TURN_ENQUEUED:
            c.turns += n
            if row["actor_kind"] in _UNATTENDED:
                c.turns_unattended += n
        elif kind == activity.TURN_FINISHED:
            if row["meta__status"] == "done":
                c.turns_done += n
            elif row["meta__status"] in ("failed", "lost"):
                c.turns_failed += n
        elif kind == activity.CHAT_MESSAGE:
            c.messages += n
        elif kind == activity.TASK_DONE:
            c.tasks_done += n
        elif kind == activity.BRAIN_FINDING_RAISED:
            c.findings_raised += n
            if row["meta__came_back"]:
                c.findings_came_back += n
        else:
            c.findings_decided += n

    for day, age in dated.filter(kind=activity.BRAIN_FINDING_DECIDED).values_list("day", "meta__age_days"):
        if (k := of(day)) is not None and isinstance(age, int):
            out[k].decision_days.append(age)

    people = dated.filter(actor_kind=Activity.USER, actor__isnull=False)
    days_of: dict[str, dict[int, set]] = defaultdict(lambda: defaultdict(set))
    for uid, day in people.values_list("actor_id", "day").distinct():
        if (k := of(day)) is not None:
            days_of[k][uid].add(day)
    for k, by_person in days_of.items():
        out[k].people_days = {uid: len(d) for uid, d in by_person.items()}

    seen_now = {uid for c in out.values() for uid in c.people_days}
    if seen_now and actor_id is None:
        for uid, first in (Activity.objects.filter(workspace_id__in=list(workspace_slugs), actor_kind=Activity.USER,
                                                   actor_id__in=seen_now).order_by()
                           .values("actor_id").annotate(first=Min("at")).values_list("actor_id", "first")):
            if (k := of(first)) is not None:
                out[k].first_seen.add(uid)

    with_agent: dict[str, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for slug, uid, day in people.exclude(agent_slug="").values_list("agent_slug", "actor_id", "day").distinct():
        if (k := of(day)) is not None:
            with_agent[k][slug].add(uid)
    for k, by_agent in with_agent.items():
        out[k].agent_people = {slug: len(uids) for slug, uids in by_agent.items()}

    for day, uid, n in (people.filter(kind=activity.TURN_ENQUEUED).values("day", "actor_id")
                        .annotate(n=Count("id")).values_list("day", "actor_id", "n")):
        if (k := of(day)) is not None:
            out[k].turns_by_person[uid] = out[k].turns_by_person.get(uid, 0) + n
    return out
