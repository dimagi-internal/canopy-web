"""One problem found by two learners: told to runs, merged by itself, and taken apart again when somebody says so.

Several learners read the same sessions for the same project (what to do next, how its people work together) and can
each find the same problem. Two findings may be one only where nothing changes for a reader: the same workspace, the
same subject, and learners of the `project` class with the same audience, so whoever reads the one reads the other
(`same_readers`). A project's finding and its learning group's have different readers and are never one.

* **Told to a run** (`for_run`): the open findings of the other learners on its subject, by id, kind and title, so it
  names one (`brain_emit`'s `same_as`) instead of filing it again. Only those resting wholly on sessions the run's own
  learner may read: consent may name a learner (`eligibility.rule_denies`), and a title carries what was read.
* **Merged** (`look`, each tick): two open findings that share at least half the sessions of the one that cites fewer, and
  enough of their words. The kept one names what it took in (`merged_in`), and whoever may set both takes it out again
  (`findings.split`): then the two are never merged again (`never_one`).
* **Offered to people** (`LookAlike`, `offered`): the pairs that may not merge by themselves, both taken up already or
  resting on sessions the other's learner may not read. They merge them or say they are different (`apart`).

* **Named across subjects** (`elsewhere`): findings about different projects whose fix belongs in the same place and whose
  words are alike each name the other, to whoever reads both.

A finding fed by another learner's reads keeps saying so (`OutputLineage.learners`): someone who stops THAT learner
reading their sessions still reaches it (`cascade`)."""
from __future__ import annotations

import re
from collections import defaultdict
from itertools import combinations

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import eligibility, judgment, lanes, needs
from .models import PROJECT, BrainCapability, BrainOutput, BrainRun, BrainRunRead, LookAlike, OutputLineage

#: Of the sessions the finding with fewer cites, how many the other must cite too.
SESSIONS_AT = 0.5
#: How much of the words of the two (title and summary, each word once) must be common. Two learners word one problem
#: differently; two problems of one session share far fewer words than this.
WORDS_AT = 0.25
#: How many of the other learners' findings a run is told of, the most recently seen first.
MAX_TOLD = 20
#: How many findings of one list `elsewhere` compares with, the most recently seen first.
MAX_COMPARED = 200
_LIVE = ("open", "accepted")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an and are as at be by for from in is it its of on or that the this to was when with without "
                  "not no".split())


def same_readers(a: BrainOutput, b: BrainOutput) -> bool:
    """Whether everyone who reads `a` reads `b`, and the other way round, though two learners made them."""
    return ((a.workspace_id, a.subject_type, a.subject) == (b.workspace_id, b.subject_type, b.subject)
            and a.capability.purpose_class == b.capability.purpose_class == PROJECT
            and set(a.capability.audience or []) == set(b.capability.audience or []))


def _peers(cap: BrainCapability) -> list[int]:
    if cap.purpose_class != PROJECT:
        return []
    return [c.pk for c in BrainCapability.objects.filter(purpose_class=PROJECT).exclude(pk=cap.pk)
            if set(c.audience or []) == set(cap.audience or [])]


def _others(run: BrainRun, workspace: str | None):
    qs = BrainOutput.objects.filter(capability_id__in=_peers(run.capability), subject_type=run.subject_type,
                                    subject=run.subject, state=BrainOutput.ACTIVE, status__in=_LIVE)
    return (qs.filter(workspace_id=workspace) if workspace else qs).exclude(kind__in=needs.READING)


def tellable(run: BrainRun, ids) -> set[int]:
    """Those of the outputs `ids` that rest only on sources the run may read now, for what every one of its lanes asks
    (`lanes`; `run` may be one of them): what a run may be told of. One conversation holds all a run is told, so a title
    taken from a session agreed to for one question is not put beside another's; nor one of a list that not everyone who reads what the run makes may read
    (`lanes.read_by_every_lane`). One resting on nothing is not among them."""
    if lanes.is_lane(run) and not lanes.read_by_every_lane(run):
        return set()
    rests = defaultdict(set)
    for oid, src in OutputLineage.objects.filter(output_kind="brain.output", output_id__in=[str(i) for i in ids]
                                                 ).values_list("output_id", "source_id"):
        rests[int(oid)].add(src)
    every = {s for srcs in rests.values() for s in srcs}
    ok = every
    for lane in lanes.of(lanes.reader_of(run)):
        ok = ok & set(eligibility.eligible_sources(lane.capability, lane.purpose, lane.subject_user_id, among=Q(pk__in=ok),
                                                   reader=lanes.reading_for(lane)).values_list("pk", flat=True)) if ok else ok
    return {oid for oid, srcs in rests.items() if srcs <= ok}


def _open_to(run: BrainRun, outs) -> list[BrainOutput]:
    may = tellable(run, [o.pk for o in outs])
    return [o for o in outs if o.pk in may]


def for_run(run: BrainRun, *, workspace: str | None) -> list[dict]:
    outs = list(_others(run, workspace).select_related("capability").order_by("-last_seen_at", "-pk")[:MAX_TOLD * 2])
    return [{"id": o.pk, "learner": o.capability.slug, "kind": o.kind, "title": o.title}
            for o in _open_to(run, outs)[:MAX_TOLD]]


def named(run: BrainRun, output_id: int, *, workspace: str) -> BrainOutput | None:
    """The other learner's finding `output_id` a run says its own is a repeat of, or None if it may not say so."""
    return next(iter(_open_to(run, list(_others(run, workspace).filter(pk=output_id)))), None)


def may_add(run: BrainRun, out: BrainOutput) -> bool:
    """Whether a sighting by `run` may go to `out`. Its lineage takes in all the run has read (`emit.write_lineage`), so
    another learner's finding takes one only when that learner may read all of it too, or the next sweep would take the
    finding away (`cascade.lineage_reason`)."""
    if out.capability_id == run.capability_id:
        return True
    read = set(BrainRunRead.objects.filter(run=run).values_list("source_id", flat=True))
    ok = eligibility.eligible_sources(out.capability, lanes.purpose_of(out), among=Q(pk__in=read))
    return read <= set(ok.values_list("pk", flat=True))


def _words(out: BrainOutput) -> frozenset[str]:
    body = out.body if isinstance(out.body, dict) else {}
    text = f"{out.title} {body.get('summary') or body.get('what_happened') or ''}".lower()
    return frozenset(w for w in _WORD.findall(text) if len(w) > 2 and w not in _STOP)


def _common(a: frozenset[str], b: frozenset[str]) -> float:
    """How much of the words of two are in both."""
    return len(a & b) / len(a | b) if a | b else 0.0


def pairs(outs: list[BrainOutput], cited: dict[int, set[int]]) -> list[tuple[BrainOutput, BrainOutput, float]]:
    """(older, newer, how much of their words is common) for each two that look like one problem."""
    by_subject = defaultdict(list)
    for o in sorted(outs, key=lambda o: o.pk):
        by_subject[o.workspace_id, o.subject_type, o.subject].append(o)
    found = []
    for group in by_subject.values():
        words = {o.pk: _words(o) for o in group}
        for a, b in combinations(group, 2):
            if a.capability_id == b.capability_id or not same_readers(a, b):
                continue
            mine, theirs = cited.get(a.pk, set()), cited.get(b.pk, set())
            if not mine or not theirs or len(mine & theirs) < SESSIONS_AT * min(len(mine), len(theirs)):
                continue
            score = _common(words[a.pk], words[b.pk])
            if score >= WORDS_AT:
                found.append((a, b, round(score, 2)))
    return found


def look() -> int:
    """Merge each pair that looks like one problem and that nobody said is two; offer the ones that cannot merge by
    themselves, and take back an offer that no longer holds. Returns how many merged."""
    outs = list(BrainOutput.objects.filter(capability__purpose_class=PROJECT, state=BrainOutput.ACTIVE, status__in=_LIVE)
                .exclude(kind__in=needs.READING).select_related("capability", "run"))
    cited = defaultdict(set)
    for oid, src in OutputLineage.objects.filter(output_kind="brain.output", cited=True,
                                                 output_id__in=[str(o.pk) for o in outs]).values_list("output_id", "source_id"):
        cited[int(oid)].add(src)
    said, holds = _said_apart(), _holds()
    left, gone = {}, set()
    # The likest first. One that took another in, or went into one, waits for the next look: it is not what was compared.
    for a, b, score in sorted(pairs(outs, cited), key=lambda p: -p[2]):
        if {a.pk, b.pk} & gone or any((min(x, y), max(x, y)) in said for x in holds(a.pk) for y in holds(b.pk)):
            continue
        if _join(a, b):
            gone |= {a.pk, b.pk}
        else:
            left[a.pk, b.pk] = score
    have = {(p.older_id, p.newer_id): p.pk for p in LookAlike.objects.filter(apart_at__isnull=True)}
    LookAlike.objects.filter(pk__in=[pk for k, pk in have.items() if k not in left]).delete()
    LookAlike.objects.bulk_create([LookAlike(older_id=a, newer_id=b, score=score) for (a, b), score in left.items()
                                   if (a, b) not in have], ignore_conflicts=True)
    return len(gone) // 2


def _said_apart() -> set[tuple[int, int]]:
    return set(LookAlike.objects.filter(apart_at__isnull=False).values_list("older_id", "newer_id"))


def _holds():
    """output id -> it and every finding merged into it, however deep: two said to be different never meet in a third."""
    under = defaultdict(list)
    for pk, into in BrainOutput.objects.filter(merged_into__isnull=False).values_list("pk", "merged_into_id"):
        under[into].append(pk)

    def of(pk: int) -> set[int]:
        found, todo = set(), [pk]
        while todo:
            if (one := todo.pop()) not in found:
                found.add(one)
                todo += under[one]
        return found
    return of


def _join(a: BrainOutput, b: BrainOutput) -> bool:
    """Merge two into the one somebody took up, else the one learning is surer of, else the older. False when both were
    taken up (two pieces of work are a person's to join) or neither may take the other in (consent)."""
    from . import findings  # noqa: PLC0415 — cycle: findings -> alike

    taken = [o for o in (a, b) if o.status == findings.ACCEPTED]
    if len(taken) == 2:
        return False
    now = timezone.now()
    ranked = taken or sorted((a, b), key=lambda o: (-(judgment.sure_now(o, o.last_seen_at, now) or 0), o.pk))
    for keep in ranked:
        try:
            with transaction.atomic():
                locked = BrainOutput.objects.select_for_update().filter(pk__in=[a.pk, b.pk]).order_by("pk")
                if [o.status for o in locked] != [o.status for o in sorted((a, b), key=lambda o: o.pk)]:
                    return False                               # somebody decided one of them meanwhile
                findings.merge(keep, b if keep is a else a, by=None, acting={"by_itself": True})
        except findings.MergeRefusedError:
            continue
        return True
    return False


def offered(visible, rows) -> dict[int, list[BrainOutput]]:
    """output id -> the open findings that look like the same problem as it, for `rows`; only those in `visible`, the
    outputs the reader may read."""
    ids = [o.pk for o in rows if o.status in _LIVE]
    if not ids:
        return {}
    twins = defaultdict(set)
    for a, b in LookAlike.objects.filter(Q(older__in=ids) | Q(newer__in=ids), apart_at__isnull=True).values_list(
            "older_id", "newer_id"):
        twins[a].add(b)
        twins[b].add(a)
    if not twins:
        return {}
    others = {o.pk: o for o in visible.filter(pk__in={t for ts in twins.values() for t in ts}, status__in=_LIVE)
              .select_related("capability")}
    return {pk: [others[t] for t in sorted(twins[pk]) if t in others] for pk in ids if pk in twins}


def elsewhere(visible, rows, at: dict) -> dict[int, list[BrainOutput]]:
    """output id -> the live findings about ANOTHER subject that look like the same problem with the same fix, for `rows`;
    only those in `visible`. Only findings whose fix belongs in the same place are compared (`at` is `places.homes(rows)`),
    so the work grows with one list and not with all there is. They have other readers, so they are never merged."""
    from . import places  # noqa: PLC0415 — cycle: places -> concerns

    rows = [o for o in rows if o.fix_in and o.status in _LIVE]
    if not rows:
        return {}
    q = Q(fix_in__in={o.fix_in for o in rows})
    for thing in {h.object for o in rows if (h := at.get(o.pk)) is not None}:
        q |= places.fixed_in(thing)
    others = list(visible.filter(q, status__in=_LIVE).exclude(kind__in=needs.READING).select_related("capability")
                  .order_by("-last_seen_at", "-pk")[:MAX_COMPARED])
    home, words = places.homes(others), {o.pk: _words(o) for o in [*rows, *others]}

    def place(o, homes_) -> object:
        return homes_[o.pk].object if o.pk in homes_ else o.fix_in

    out = {}
    for a in rows:
        got = [b for b in others if (a.workspace_id, a.subject_type, a.subject) != (b.workspace_id, b.subject_type, b.subject)
               and place(a, at) == place(b, home) and _common(words[a.pk], words[b.pk]) >= WORDS_AT]
        if got:
            out[a.pk] = got
    return out


def apart(a: BrainOutput, b: BrainOutput, *, by) -> bool:
    """Say two findings offered as one are different problems, for good. False if they were not offered as one."""
    older, newer = sorted((a.pk, b.pk))
    return bool(LookAlike.objects.filter(older=older, newer=newer).update(apart_at=timezone.now(), apart_by=by))


def never_one(a: BrainOutput, b: BrainOutput, *, by) -> None:
    """Keep two that were merged, and are not one problem, from being merged or offered again."""
    older, newer = sorted((a, b), key=lambda o: o.pk)
    LookAlike.objects.update_or_create(older=older, newer=newer, defaults={"apart_at": timezone.now(), "apart_by": by},
                                       create_defaults={"score": 0, "apart_at": timezone.now(), "apart_by": by})


def merged_in(visible, rows) -> dict[int, list[BrainOutput]]:
    """output id -> the findings merged into it that can be taken out again (`findings.split`), of those in `visible`."""
    got = defaultdict(list)
    for o in (visible.filter(merged_into__in=[o.pk for o in rows], status="duplicate").exclude(merge_took={})
              .select_related("capability").order_by("pk")):
        got[o.merged_into_id].append(o)
    return got
