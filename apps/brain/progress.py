"""Is Brain getting better? One answer per part of its work, each from counts, never from what Brain says of itself.

The parts, in the order the work happens: it reads the sessions (`read`), finds the problems in them (`caught`), what it
finds is real (`real`), it knows the cause (`cause`), proposes something that would stop it (`fix`), the fix holds
(`held`), its runs go well (`runs`), and there are fewer problems for everyone (`problems`), which is what it is all for.

Each is a share: `now` against `before`, as (how many, of how many), and a `verdict` by the same two-proportion test fixes
are judged by (`outcomes.verdict`): `improved`, `worse`, `no_change` (no clear change) or `too_few`. A small sample says so
rather than moving a number. The first six are from the latest round of random audits (`audits`), whose `now` and `before`
one labeller judged together without knowing which was which, so a change of grader is never read as a change in Brain.
`earlier` is `now` of the rounds before it, oldest first: a look, not a test, for the same reason.

Problems and improvements are told apart (`about`), never pooled: an improvement is a finding about something that works and
could work better (`audits.is_improvement`), asked the same questions as a problem (`imp_caught`, `imp_real`, `imp_fix`), and
in place of holding, whether the number it was meant to move did (`imp_helped`). `found` says what became of everything
raised, project ideas with them, which no audit judges.

`by_driver` splits the audited sessions of every round by whether a person typed in them, because the two fail differently:
with nobody there, no one says that something is wrong.

`caught` counts the problems in sessions Brain had read; what it never read is `read`'s to show. Several problems in one
session are not independent, so its verdict is a little too ready to see a change."""
from __future__ import annotations

import datetime as dt

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.canopy_sessions.models import Message

from . import audits, autonomy, findings, health, opinions, outcomes
from .models import SYSTEM, BrainAudit, BrainOutput, BrainRun, BrainSource

EARLIER = 6
PROBLEMS, IMPROVEMENTS, ALL = "problems", "improvements", "all"
#: How many weeks `found` goes back, this one included.
FOUND_WEEKS = 8
SURE = ("right", "wrong", "weak", "none")


def _sessions(rows):
    return [a.answers for a in rows if a.kind == BrainAudit.SESSION]


def _judged(rows, improvement: bool):
    return [a for a in rows if a.kind == BrainAudit.FINDING and audits.is_improvement(a.output) is improvement]


def _part(name: str, improvement: bool = False):
    """(good, total) of a finding's `cause` or `fix`, over the problems, or improvements, that are real."""
    def of(rows):
        said = [a.answers.get(name) for a in _judged(rows, improvement) if a.verdict == BrainAudit.RIGHT]
        return sum(s == "right" for s in said), sum(s in SURE for s in said)
    return of


def _place(rows):
    """Of the real findings, problems and improvements alike, those that name the right place to change."""
    good, total = zip(_part("place")(rows), _part("place", True)(rows))
    return sum(good), sum(total)


def _real(improvement: bool):
    def of(rows):
        said = [a.verdict for a in _judged(rows, improvement)]
        return said.count(BrainAudit.RIGHT), said.count(BrainAudit.RIGHT) + said.count(BrainAudit.WRONG)
    return of


def _read(rows):
    return sum(bool(s["read"]) for s in _sessions(rows)), len(_sessions(rows))


def _caught(named: str, caught: str):
    def of(rows):
        seen = [s for s in _sessions(rows) if s["read"] and s.get(named)]
        return sum(s[caught] for s in seen), sum(s[named] for s in seen)
    return of


def _problems(rows):
    return sum(bool(s["issues"]) for s in _sessions(rows)), len(_sessions(rows))


#: From a round's labels: (key, what it is about, whether more is better, how it is counted).
AUDITED = (("problems", ALL, False, _problems), ("read", ALL, True, _read), ("place", ALL, True, _place),
           ("caught", PROBLEMS, True, _caught(*audits.MATCHED[0])), ("real", PROBLEMS, True, _real(False)),
           ("cause", PROBLEMS, True, _part("cause")), ("fix", PROBLEMS, True, _part("fix")),
           ("imp_caught", IMPROVEMENTS, True, _caught(*audits.MATCHED[1])), ("imp_real", IMPROVEMENTS, True, _real(True)),
           ("imp_fix", IMPROVEMENTS, True, _part("fix", True)))


def _line(key: str, about: str, up: bool, now: tuple[int, int], before: tuple[int, int], earlier=()) -> dict:
    bad = [(n - k if up else k, n) for k, n in (before, now)]
    return {"key": key, "about": about, "more_is_better": up, "now": {"count": now[0], "of": now[1]},
            "before": {"count": before[0], "of": before[1]}, "verdict": outcomes.verdict(*bad[0], *bad[1]),
            "earlier": [{"week": w, "count": k, "of": n} for w, (k, n) in earlier]}


def _spans(now):
    """(start, mid, end): the latest two weeks whose fixes are old enough to judge, and the four weeks before those."""
    end = now - dt.timedelta(days=opinions.WATCH_DAYS)
    return end - dt.timedelta(days=42), end - dt.timedelta(days=14), end


def _held(slugs, now) -> dict:
    """The fixes of problems marked done in the latest two weeks old enough to judge, against the four weeks before."""
    start, mid, _ = _spans(now)
    got = [g for g in autonomy.judged(slugs, now, opinions.WATCH_DAYS) if not audits.is_improvement(g[0])]
    new, old = [h for _, at, h in got if at >= mid], [h for _, at, h in got if start <= at < mid]
    return {**_line("held", PROBLEMS, True, (sum(new), len(new)), (sum(old), len(old))),
            "less_often": _less_often([(o, at) for o, at, h in got if at >= mid and not h])}


def _helped(slugs, now) -> dict:
    """Of the improvements made in `_held`'s weeks that named the number they were meant to move, and where there was enough
    to tell, those where it moved for the better."""
    start, mid, end = _spans(now)
    made = [o for o in BrainOutput.objects.filter(
        workspace_id__in=list(slugs), kind=findings.FINDING, state=BrainOutput.ACTIVE, status=findings.DONE,
        capability__purpose_class=SYSTEM, status_at__gte=start, status_at__lt=end) if audits.is_improvement(o)]
    said = {pk: c["verdict"] == outcomes.IMPROVED for pk, c in outcomes.checks(made, now=now).items()
            if not c["derived"] and c["verdict"] in (outcomes.IMPROVED, outcomes.NO_CHANGE, outcomes.WORSE)}
    new, old = [said[o.pk] for o in made if o.pk in said and o.status_at >= mid], \
        [said[o.pk] for o in made if o.pk in said and o.status_at < mid]
    return _line("imp_helped", IMPROVEMENTS, True, (sum(new), len(new)), (sum(old), len(old)))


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
    return _line("runs", ALL, True, (sum(new), len(new)), (sum(old), len(old)))


def _by_driver(rows) -> list[dict]:
    """The audited sessions of `rows`, all rounds together, a person's (`Message.typed`) apart from an agent's alone: how
    many had a problem, how many Brain read, and of the problems in those, how many it caught."""
    rows = [a for a in rows if a.kind == BrainAudit.SESSION]
    typed = Message.objects.filter(session=OuterRef("session_id"), role=Message.USER, typed=True)
    persons = set(BrainSource.objects.filter(Exists(typed), pk__in={a.source_id for a in rows}).values_list("pk", flat=True))
    out = []
    for person in (True, False):
        mine = [a for a in rows if (a.source_id in persons) is person]
        out.append({"person": person, **{key: dict(zip(("count", "of"), count(mine))) for key, count in (
            ("problems", _problems), ("read", _read), ("caught", _caught(*audits.MATCHED[0])))}})
    return out


def progress(slugs, now=None) -> dict:
    """`{week, waiting, parts, by_driver}` for the workspaces `slugs`: the week the latest finished round asked about (None before
    the first) and how many of the audits drawn still wait for a label."""
    now = now or timezone.now()
    rounds: dict[dt.date, list] = {}
    for a in audits.labelled(slugs):
        rounds.setdefault(a.week, []).append(a)
    week = max(rounds) if rounds else None
    latest = rounds.get(week, [])
    old = sorted(w for w in rounds if w != week)[-EARLIER:]
    parts = [_line(key, about, up, count([a for a in latest if not a.before]), count([a for a in latest if a.before]),
                   [(w, count([a for a in rounds[w] if not a.before])) for w in old]) for key, about, up, count in AUDITED]
    return {"week": week, "waiting": BrainAudit.objects.filter(workspace_id__in=list(slugs), labelled_at=None).count(),
            "by_driver": _by_driver([a for got in rounds.values() for a in got]),
            "parts": [*parts, _held(slugs, now), _helped(slugs, now), _runs(slugs, week or audits.round_week(now))]}


#: Where a thing learning raised stands, in the words of `found`.
_STANDS = {findings.ACCEPTED: "taken_up", findings.DONE: "taken_up", findings.DISMISSED: "declined", findings.OPEN: "waiting"}


def found(rows, now=None) -> list[dict]:
    """What became of the problems, improvements and project ideas raised in each of the last `FOUND_WEEKS` weeks, as each
    stands now, over `rows`: a queryset of outputs the reader may read. One merged into another is counted once."""
    this = audits.monday(now or timezone.now())
    weeks = [this - dt.timedelta(weeks=i) for i in reversed(range(FOUND_WEEKS))]
    out = {kind: {w: dict.fromkeys(("raised", "taken_up", "declined", "waiting"), 0) for w in weeks}
           for kind in (PROBLEMS, IMPROVEMENTS, "ideas")}
    for o in (rows.filter(Q(kind=findings.FINDING, capability__purpose_class=SYSTEM) | Q(kind="idea"), status__in=_STANDS,
                          created_at__gte=audits.start_of(weeks[0])).only("pk", "kind", "body", "status", "created_at")):
        kind = "ideas" if o.kind == "idea" else IMPROVEMENTS if audits.is_improvement(o) else PROBLEMS
        if (cell := out[kind].get(audits.monday(o.created_at))) is not None:
            cell["raised"] += 1
            cell[_STANDS[o.status]] += 1
    return [{"kind": kind, "weeks": [{"week": w, **n} for w, n in by.items()]} for kind, by in out.items()]
