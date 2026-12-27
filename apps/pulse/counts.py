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

from apps.brain import outcomes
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
    # ---- Brain's own record (`_count_brain`) -----------------------------------------------------------------
    sessions_read: int = 0
    #: person id -> sessions read that had their words in them
    read_by_person: dict[str, int] = field(default_factory=dict)
    predictions_checked: int = 0
    predictions_held: int = 0
    shadow_decided: int = 0
    shadow_agreed: int = 0
    #: findings raised and not yet decided at the end of the week, and of them how many were raised 21+ days before
    open_findings: int = 0
    open_stale: int = 0
    #: findings done in the cohort week 28-35 days before this one began, and how many of them did not come back
    #: within 30 days of being done
    fix_cohort: int = 0
    fix_held: int = 0
    #: findings done this week: how many, how many by an agent no person asked (`initiative` unprompted), how many
    #: carry a reference to what fixed them (given when done, or added since), and each one's days from raised to done
    fixed: int = 0
    fixed_unprompted: int = 0
    fixed_with_refs: int = 0
    #: ... and how many carry a regression test among those references (`brain.evidence.TEST`)
    fixed_with_test: int = 0
    fix_days: list[int] = field(default_factory=list)
    #: findings done that were set back to open or accepted this week: fixes the people said did not do it
    reopened: int = 0
    #: findings done in the cohort week 14-21 days before this one began that have an outcome signal
    #: (`brain.outcomes`), how many of those had enough runs or calls for a verdict, and of them how many improved and
    #: how many got worse
    fix_signal_cohort: int = 0
    fix_signal_judged: int = 0
    fix_signal_improved: int = 0
    # ---- random audits (`apps/brain/audits.py`), each label weighted by frame / drawn ----------------------------
    #: findings judged right and wrong (a "can't tell" counts in neither)
    audit_right: float = 0.0
    audit_wrong: float = 0.0
    #: weighted squared error of the stated confidence against right (1) or wrong (0), and its weight
    audit_brier: float = 0.0
    audit_brier_weight: float = 0.0
    #: sessions audited, problems named in them, those in sessions Brain had read, and how many of these it had found
    audit_sessions: float = 0.0
    audit_issues: float = 0.0
    audit_read_issues: float = 0.0
    audit_caught: float = 0.0


def _day_to_week(weeks: list[Week]):
    keys = {w.key for w in weeks}

    def of(day: dt.date | dt.datetime | None) -> str | None:
        if day is None:
            return None
        at = day if isinstance(day, dt.datetime) else dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)
        k = week_key(at)
        return k if k in keys else None
    return of


def count(workspace_slugs, weeks: list[Week], *, actor_id: int | None = None,
          brain: bool = True) -> dict[str, Counts]:
    """{week key: Counts} for `weeks` over `workspace_slugs`. With `actor_id`, only what that person did
    or had done for them (the facts whose actor they are): the "you" lens. Without `brain`, not the numbers only the
    Learning lens reads (`_count_brain`), whose history is the dearest part."""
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
    if actor_id is None and brain:
        _count_brain(out, list(workspace_slugs), weeks, of)
    return out


#: A finding still undecided this long after it was raised is stale (measure #5 of the brain research
#: project's `docs/metrics.md`).
STALE_DAYS = 21
#: A fix holds when its finding does not come back within this many days of being done.
HOLD_DAYS = 30


def _output_id(ref: str) -> int | None:
    """The finding a brain fact names: its `ref` is `brain-output:<pk>[:...]`."""
    parts = ref.split(":")
    return int(parts[1]) if len(parts) > 1 and parts[0] == "brain-output" and parts[1].isdecimal() else None


def _count_brain(out: dict[str, Counts], slugs: list[str], weeks: list[Week], of) -> None:
    """Brain's own record, for the Learning lens: what it read and from whom, predictions, the shadow auto-decider's
    agreement with people, the open backlog at each week's end, whether fixes held, and the fixes of each week (how
    they were started, whether they say what fixed them, how long they took). Stocks (the backlog) and the fix cohort
    need history before the window, so these read the brain facts of all time for `slugs`: a few hundred rows a
    quarter, in a fixed handful of queries."""
    brain = Activity.objects.filter(workspace_id__in=slugs).order_by()
    window = brain.filter(at__gte=weeks[0].start, at__lt=weeks[-1].end)
    for at, meta in window.filter(kind=activity.BRAIN_RUN_FINISHED).values_list("at", "meta"):
        if (k := of(at)) is not None and meta.get("ok", True):
            c = out[k]
            c.sessions_read += int(meta.get("read") or 0)
            for uid, n in (meta.get("people") or {}).items():
                c.read_by_person[uid] = c.read_by_person.get(uid, 0) + int(n or 0)
    for at, meta in window.filter(kind=activity.BRAIN_PREDICTION_CHECKED).values_list("at", "meta"):
        if (k := of(at)) is not None:
            out[k].predictions_checked += 1
            out[k].predictions_held += bool(meta.get("held"))

    for at, meta in window.filter(kind=activity.BRAIN_AUDIT_LABELLED).values_list("at", "meta"):
        if (k := of(at)) is not None:
            _count_audit(out[k], meta)

    raised: dict[int, dt.datetime] = {}
    came_back: dict[int, list[dt.datetime]] = defaultdict(list)
    for ref, at, meta in (brain.filter(kind=activity.BRAIN_FINDING_RAISED, at__lt=weeks[-1].end)
                          .values_list("ref", "at", "meta")):
        if (pk := _output_id(ref)) is not None:
            raised[pk] = at
        if isinstance(meta.get("recurs_of"), int):
            came_back[meta["recurs_of"]].append(at)
    first_decided: dict[int, dt.datetime] = {}
    for ref, at, meta in (brain.filter(kind=activity.BRAIN_FINDING_DECIDED, at__lt=weeks[-1].end)
                          .values_list("ref", "at", "meta")):
        pk = _output_id(ref)
        if pk is not None and (pk not in first_decided or at < first_decided[pk]):
            first_decided[pk] = at
        if (k := of(at)) is not None and meta.get("shadow"):
            out[k].shadow_decided += 1
            out[k].shadow_agreed += bool(meta.get("agreed"))
    done, evidenced, tested, named = [], set(), set(), {}
    fix_kinds = (activity.BRAIN_FINDING_DONE, activity.BRAIN_FINDING_EVIDENCED, activity.BRAIN_FINDING_REOPENED)
    for kind, meta, at in (brain.filter(kind__in=fix_kinds, at__lt=weeks[-1].end).order_by("at")
                           .values_list("kind", "meta", "at")):
        if kind == activity.BRAIN_FINDING_DONE:
            done.append((meta, at))
            continue
        if kind == activity.BRAIN_FINDING_REOPENED:
            if (k := of(at)) is not None:
                out[k].reopened += 1
            continue
        # a reference, test or signal added after a finding was done counts for the week it was done in, whenever
        # it was added
        if (meta.get("refs") or 0) > 0:
            evidenced.add(meta.get("output"))
        if (meta.get("tests") or 0) > 0:
            tested.add(meta.get("output"))
        if meta.get("signal"):
            named[meta.get("output")] = meta["signal"]
    for meta, at in done:
        if (k := of(at)) is not None:
            c = out[k]
            c.fixed += 1
            c.fixed_unprompted += meta.get("initiative") == "unprompted"
            c.fixed_with_refs += (meta.get("refs") or 0) > 0 or meta.get("output") in evidenced
            c.fixed_with_test += (meta.get("tests") or 0) > 0 or meta.get("output") in tested
            if isinstance(meta.get("age_days"), int):
                c.fix_days.append(meta["age_days"])
    _count_outcomes(out, slugs, weeks, done, named)

    for w in weeks:
        c, end = out[w.key], w.end
        stale_before = end - dt.timedelta(days=STALE_DAYS)
        for pk, at in raised.items():
            decided = first_decided.get(pk)
            if at < end and (decided is None or decided >= end):
                c.open_findings += 1
                c.open_stale += at < stale_before
        cohort_from, cohort_to = w.start - dt.timedelta(days=35), w.start - dt.timedelta(days=28)
        for meta, at in done:
            pk = meta.get("output")
            if isinstance(pk, int) and cohort_from <= at < cohort_to:
                c.fix_cohort += 1
                held_until = at + dt.timedelta(days=HOLD_DAYS)
                c.fix_held += not any(at < back <= held_until for back in came_back.get(pk, ()))


#: An outcome is checked over the fixes done 14-21 days before a week began: their after window
#: (`brain.outcomes.windows`) has ended by then.
OUTCOME_COHORT_DAYS = (21, 14)


def _count_outcomes(out: dict[str, Counts], slugs: list[str], weeks: list[Week], done, named: dict) -> None:
    """Did the numbers move: for each week, the fixes of its cohort that state an outcome signal (on the done fact,
    or added after it; never one derived from the agent a fix belongs to), each checked by `brain.outcomes.check`
    over the workspaces counted. Two grouped reads at most, and none when no fix in any cohort names a signal."""
    cohorts = []
    for w in weeks:
        start, end = (w.start - dt.timedelta(days=d) for d in OUTCOME_COHORT_DAYS)
        for meta, at in done:
            # Only a signal someone stated: one read from `fix_belongs.agent` guesses the fix was about the
            # agent's failed runs, which most fixes were not; it stays on the finding, marked derived, not here.
            signal = named.get(meta.get("output")) or ("" if meta.get("signal_derived") else meta.get("signal"))
            if signal and start <= at < end:
                cohorts.append((w.key, signal, at))
    if not cohorts:
        return
    spans = [outcomes.windows(at) for _, _, at in cohorts]
    got = outcomes.tally(slugs, {s for _, s, _ in cohorts}, min(s[0] for s in spans), max(s[3] for s in spans))
    for (key, signal, at), span in zip(cohorts, spans, strict=True):
        c = out[key]
        word = outcomes.check(signal, at, got.get(signal, {}), now=weeks[-1].end)["verdict"]
        c.fix_signal_cohort += 1
        if word in (outcomes.IMPROVED, outcomes.NO_CHANGE, outcomes.WORSE):
            c.fix_signal_judged += 1
            c.fix_signal_improved += word == outcomes.IMPROVED


def _count_audit(c: Counts, meta: dict) -> None:
    """One finished label into the week it was made, weighted. Those about the weeks before a round's are left out:
    they are there to be compared within the round (`brain.progress`). Recall counts only sessions Brain had read."""
    if meta.get("before"):
        return
    w = float(meta.get("weight") or 1.0)
    if meta.get("kind") == "finding":
        verdict = meta.get("verdict")
        if verdict not in ("right", "wrong"):
            return
        right = verdict == "right"
        c.audit_right += w * right
        c.audit_wrong += w * (not right)
        conf = meta.get("confidence")
        if isinstance(conf, (int, float)):
            c.audit_brier += w * (conf - right) ** 2
            c.audit_brier_weight += w
    elif meta.get("kind") == "session":
        n = int(meta.get("issues") or 0)
        c.audit_sessions += w
        c.audit_issues += w * n
        if meta.get("read"):
            c.audit_read_issues += w * n
            c.audit_caught += w * int(meta.get("caught") or 0)
