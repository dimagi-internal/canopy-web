"""Is Brain getting better? One answer per part of its work, each from counts, never from what Brain says of itself.

The parts, in the order the work happens: it reads the sessions (`read`), finds the problems in them (`caught`), what it
finds is real (`real`), it knows the cause (`cause`), proposes something that would stop it (`fix`), the fix holds
(`held`), its runs go well (`runs`), and there are fewer problems for everyone (`problems`), which is what it is all for.

Each is a share: `now` against `before`, as (how many, of how many), and a `verdict` by the same two-proportion test fixes
are judged by (`outcomes.verdict`): `improved`, `worse`, `no_change` (no clear change) or `too_few`. A small sample says so
rather than moving a number. The first six are from the latest round of random audits (`audits`), whose `now` and `before`
one labeller judged together without knowing which was which, so a change of grader is never read as a change in Brain.
`earlier` is `now` of the rounds before it, oldest first: a look, not a test, for the same reason.

`caught` counts the problems in sessions Brain had read; what it never read is `read`'s to show. Several problems in one
session are not independent, so its verdict is a little too ready to see a change."""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from . import audits, autonomy, health, opinions, outcomes
from .models import BrainAudit, BrainRun

EARLIER = 6
SURE = ("right", "wrong", "weak", "none")


def _sessions(rows):
    return [a.answers for a in rows if a.kind == BrainAudit.SESSION]


def _part(name: str):
    """(good, total) of a finding's `cause` or `fix`, over the problems that are real."""
    def of(rows):
        said = [a.answers.get(name) for a in rows if a.kind == BrainAudit.FINDING and a.verdict == BrainAudit.RIGHT]
        return sum(s == "right" for s in said), sum(s in SURE for s in said)
    return of


def _real(rows):
    said = [a.verdict for a in rows if a.kind == BrainAudit.FINDING]
    return said.count(BrainAudit.RIGHT), said.count(BrainAudit.RIGHT) + said.count(BrainAudit.WRONG)


def _read(rows):
    return sum(bool(s["read"]) for s in _sessions(rows)), len(_sessions(rows))


def _caught(rows):
    seen = [s for s in _sessions(rows) if s["read"] and s["issues"]]
    return sum(s["caught"] for s in seen), sum(s["issues"] for s in seen)


def _problems(rows):
    return sum(bool(s["issues"]) for s in _sessions(rows)), len(_sessions(rows))


#: From a round's labels: (key, whether more is better, how it is counted).
AUDITED = (("problems", False, _problems), ("read", True, _read), ("caught", True, _caught), ("real", True, _real),
           ("cause", True, _part("cause")), ("fix", True, _part("fix")))


def _line(key: str, up: bool, now: tuple[int, int], before: tuple[int, int], earlier=()) -> dict:
    bad = [(n - k if up else k, n) for k, n in (before, now)]
    return {"key": key, "more_is_better": up, "now": {"count": now[0], "of": now[1]},
            "before": {"count": before[0], "of": before[1]}, "verdict": outcomes.verdict(*bad[0], *bad[1]),
            "earlier": [{"week": w, "count": k, "of": n} for w, (k, n) in earlier]}


def _held(slugs, now) -> dict:
    """The fixes marked done in the latest two weeks old enough to judge, against the four weeks before those."""
    end = now - dt.timedelta(days=opinions.WATCH_DAYS)
    mid, start = end - dt.timedelta(days=14), end - dt.timedelta(days=42)
    got = autonomy.judged(slugs, now, opinions.WATCH_DAYS)
    new, old = [h for _, at, h in got if at >= mid], [h for _, at, h in got if start <= at < mid]
    return {**_line("held", True, (sum(new), len(new)), (sum(old), len(old))),
            "less_often": _less_often([(o, at) for o, at, h in got if at >= mid and not h])}


def _less_often(failed) -> int:
    """How many of `failed` (finding, when it was fixed) did help without stopping it: the check that saw it again said
    so, or its own outcome signal fell. They still count as not held."""
    fell = {pk for pk, c in outcomes.checks([o for o, _ in failed]).items()
            if c["verdict"] == outcomes.IMPROVED and not c["derived"]}
    return sum(o.pk in fell or autonomy.last_said(o, at, False) == "less_often" for o, at in failed)


def _runs(slugs, week: dt.date) -> dict:
    """The runs of the round's week that read what they were served and reported no trouble, against the weeks before."""
    start, end = audits.start_of(week), audits.start_of(week + dt.timedelta(weeks=1))
    rows = list(BrainRun.objects.filter(scope__in=list(slugs), created_at__lt=end,
                                        created_at__gte=start - dt.timedelta(weeks=audits.BEFORE_WEEKS))
                .exclude(state=BrainRun.OPEN))
    reads = health.reads_of([r.pk for r in rows])
    well = [(r.created_at >= start, health.verdict(r, *reads.get(r.pk, (0, 0, {}))[:2]) == health.OK) for r in rows]
    new, old = [ok for is_new, ok in well if is_new], [ok for is_new, ok in well if not is_new]
    return _line("runs", True, (sum(new), len(new)), (sum(old), len(old)))


def progress(slugs, now=None) -> dict:
    """`{week, waiting, parts}` for the workspaces `slugs`: the week the latest finished round asked about (None before
    the first) and how many of the audits drawn still wait for a label."""
    now = now or timezone.now()
    rounds: dict[dt.date, list] = {}
    for a in audits.labelled(slugs):
        rounds.setdefault(a.week, []).append(a)
    week = max(rounds) if rounds else None
    latest = rounds.get(week, [])
    old = sorted(w for w in rounds if w != week)[-EARLIER:]
    parts = [_line(key, up, count([a for a in latest if not a.before]), count([a for a in latest if a.before]),
                   [(w, count([a for a in rounds[w] if not a.before])) for w in old]) for key, up, count in AUDITED]
    return {"week": week, "waiting": BrainAudit.objects.filter(workspace_id__in=list(slugs), labelled_at=None).count(),
            "parts": [*parts, _held(slugs, now), _runs(slugs, week or audits.round_week(now))]}
