"""Consolidation: what a person should decide about the graph, proposed and never acted on by itself.

Two kinds (`KnowledgeProposal`):

* **merge**: two open findings that look like one problem. Only findings the existing merge could fold (same learner,
  workspace and subject: `findings.merge`), that affect the same agent or repo and say the same issue type, and whose
  titles share most of their words (token Jaccard at least `MERGE_AT`). The newer is the subject, the older the other.
* **contradiction**: two facts that cannot both hold. A problem marked done whose recurrence was raised after the fix
  (`fix_did_not_hold`); a lesson an agent took up whose problem came back after it did (`lesson_did_not_hold`).

Deterministic: the reason is closed words, ids and a score, never a title, so a proposal is checkable and repeatable.
A model judge, if one is ever added, is logged the same way (its model, prompt version and verdict in `reason`) and
the losing fact is kept: a merge folds, it never deletes. A rejected proposal is never proposed again (the unique
`kind, subject, other`). Who sees one, and who decides it, is the rule of the outputs it names (`visible` here,
`findings.actor_may_set` at the route)."""
from __future__ import annotations

import datetime as dt
import re
from collections import defaultdict

from django.db.models import Max, Q

from ..models import BrainOutput, KnowledgeAssertion, KnowledgeEntity, KnowledgeProposal, OutputLineage
from . import vocabulary as v
from .project import STORE, output_ref
from .store import Ref

MERGE_AT = 0.5
#: A fix reaches agents through deploys and plugin updates, and a session already running keeps the old code: a
#: recurrence counts only from a session that began at least this long after the fix (or the lesson).
GRACE = dt.timedelta(days=1)
_OPEN = ("open", "accepted")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an and are as at be by for from in is it its of on or that the this to was when with without "
                  "not no".split())


def _tokens(title: str) -> frozenset[str]:
    return frozenset(w for w in _WORD.findall((title or "").lower()) if w not in _STOP and len(w) > 2)


def _jaccard(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _targets(o: BrainOutput) -> frozenset[str]:
    body = o.body if isinstance(o.body, dict) else {}
    fb = body.get("fix_belongs") if isinstance(body.get("fix_belongs"), dict) else {}
    got = {f"agent:{str(fb.get('agent') or '').strip().lower()}"} if fb.get("agent") else set()
    if repo := v.normal_repo(str(fb.get("repo") or "")):
        got.add(f"repo:{repo}")
    return frozenset(got)


def _type(o: BrainOutput) -> str:
    body = o.body if isinstance(o.body, dict) else {}
    return str(body.get("type") or "").strip().lower()[:40]


def merge_candidates(outs: list[BrainOutput]) -> list[tuple[BrainOutput, BrainOutput, dict]]:
    """(newer, older, reason) for each pair worth a person's look."""
    groups: dict[tuple, list[BrainOutput]] = defaultdict(list)
    for o in outs:
        groups[(o.capability_id, o.workspace_id, o.subject_type, o.subject, _type(o))].append(o)
    found = []
    for group in groups.values():
        group.sort(key=lambda o: (o.created_at, o.pk))
        toks = {o.pk: _tokens(o.title) for o in group}
        for i, older in enumerate(group):
            for newer in group[i + 1:]:
                shared = _targets(older) & _targets(newer)
                if not shared:
                    continue
                score = _jaccard(toks[older.pk], toks[newer.pk])
                if score >= MERGE_AT:
                    found.append((newer, older, {"what": "same_problem", "score": round(score, 2),
                                                 "shared": sorted(shared), "issue_type": _type(older) or None}))
    return found


def sessions_began(output_ids) -> dict[int, dt.datetime]:
    """For each output, when the latest-begun session it cites began: when the problem it saw was last seen to start."""
    rows = (OutputLineage.objects.filter(output_kind="brain.output", cited=True,
                                         output_id__in=[str(i) for i in output_ids],
                                         source__session__isnull=False)
            .values("output_id").annotate(began=Max("source__session__created_at")))
    return {int(r["output_id"]): r["began"] for r in rows if r["began"] is not None}


def _after(again: list[BrainOutput], began: dict, since: dt.datetime) -> list[BrainOutput]:
    """The recurrences seen in a session that began after `since` plus `GRACE`: the problem happened with the fix (or
    the lesson) in place. One whose sessions all began before is the problem's last sighting before it, not its
    return; one citing no session is not counted."""
    return [o for o in again if o.pk in began and began[o.pk] > since + GRACE]


def contradiction_candidates(outs: list[BrainOutput], began: dict | None = None
                             ) -> list[tuple[int, str, int, str, dict]]:
    """(recurrence pk, its kind, fixed problem pk, its kind, reason) for a problem marked done that came back in a
    session begun after the fix."""
    found = []
    by_id = {o.pk: o for o in outs}
    recurrences = defaultdict(list)
    for o in outs:
        if o.recurs_of_id:
            recurrences[o.recurs_of_id].append(o)
    began = began if began is not None else sessions_began([o.pk for v in recurrences.values() for o in v])
    for root_id, again in recurrences.items():
        root = by_id.get(root_id)
        if root is None or root.status != "done" or root.status_at is None:
            continue
        later = _after(again, began, root.status_at)
        if later:
            first = min(later, key=lambda o: began[o.pk])
            found.append((first.pk, first.kind, root.pk, root.kind,
                          {"what": "fix_did_not_hold", "fixed_at": root.status_at.isoformat(),
                           "came_back_at": began[first.pk].isoformat(), "recurrences": len(later),
                           "by": "session_began"}))
    return found


def lessons_that_did_not_hold(outs: list[BrainOutput], began: dict | None = None
                              ) -> list[tuple[str, int, str, dict]]:
    """(agent slug, output pk, kind, reason): an agent `learned` a problem, and it recurred in a session begun after."""
    recurs = defaultdict(list)
    for o in outs:
        if o.recurs_of_id:
            recurs[o.recurs_of_id].append(o)
    if not recurs:
        return []
    began = began if began is not None else sessions_began([o.pk for v in recurs.values() for o in v])
    found = []
    learned = (KnowledgeAssertion.objects.filter(predicate="learned", superseded_at__isnull=True,
                                                 state=KnowledgeAssertion.ACTIVE, origin__startswith="learned:")
               .values_list("origin", "valid_from"))
    by_id = {o.pk: o for o in outs}
    for origin, at in learned:
        _, slug, pk = origin.split(":", 2)
        if not pk.isdecimal() or int(pk) not in recurs or int(pk) not in by_id:
            continue
        later = _after(recurs[int(pk)], began, at)
        if later:
            found.append((slug, int(pk), by_id[int(pk)].kind,
                          {"what": "lesson_did_not_hold", "learned_at": at.isoformat(),
                           "came_back_at": min(began[o.pk] for o in later).isoformat(),
                           "recurrences": len(later), "by": "session_began"}))
    return found


def _propose(kind: str, workspace: str, subject: int | None, other: int | None, reason: dict) -> int:
    if subject is None:
        return False
    _, made = KnowledgeProposal.objects.get_or_create(kind=kind, subject_id=subject, other_id=other,
                                                      defaults={"workspace_id": workspace, "reason": reason})
    return int(made)


def run(workspaces=None) -> dict:
    """One pass: propose what is new. Returns counts. Cheap when nothing changed (one read of open findings)."""
    outs = BrainOutput.objects.filter(kind="finding", state=BrainOutput.ACTIVE, merged_into__isnull=True)
    if workspaces is not None:
        outs = outs.filter(workspace_id__in=sorted(set(workspaces)))
    outs = list(outs.filter(Q(status__in=_OPEN) | Q(status="done") | Q(recurs_of__isnull=False))
                .only("pk", "kind", "title", "body", "workspace_id", "capability_id", "subject_type", "subject",
                      "status", "status_at", "created_at", "recurs_of_id"))
    done = {"merge": 0, "contradiction": 0}
    open_ = [o for o in outs if o.status in _OPEN]
    for newer, older, reason in merge_candidates(open_):
        a, b = STORE.resolve(output_ref(newer.pk, newer.kind)), STORE.resolve(output_ref(older.pk, older.kind))
        if a is not None and a != b:
            done["merge"] += _propose(KnowledgeProposal.MERGE, newer.workspace_id, a, b, reason)
    ws = {o.pk: o.workspace_id for o in outs}
    began = sessions_began([o.pk for o in outs if o.recurs_of_id])
    standing = set()
    for spk, skind, opk, okind, reason in contradiction_candidates(outs, began):
        pair = (STORE.resolve(output_ref(opk, okind)), STORE.resolve(output_ref(spk, skind)))
        standing.add(pair)
        done["contradiction"] += _propose(KnowledgeProposal.CONTRADICTION, ws[opk], *pair, reason)
    for slug, pk, kind, reason in lessons_that_did_not_hold(outs, began):
        pair = (STORE.resolve(output_ref(pk, kind)), STORE.resolve(Ref(v.AGENT, slug, name=slug)))
        standing.add(pair)
        done["contradiction"] += _propose(KnowledgeProposal.CONTRADICTION, ws[pk], *pair, reason)
    # An undecided contradiction whose ground is gone (a rule made stricter, a finding withdrawn) is no longer asked.
    stale = KnowledgeProposal.objects.filter(kind=KnowledgeProposal.CONTRADICTION, state=KnowledgeProposal.OPEN)
    if workspaces is not None:
        stale = stale.filter(workspace_id__in=sorted(set(workspaces)))
    done["withdrawn"] = sum(1 for _ in [p.delete() for p in stale if (p.subject_id, p.other_id) not in standing])
    return done


def output_of(entity: KnowledgeEntity | None) -> int | None:
    """The Brain output a derived entity is (key `output:<pk>`), or None."""
    key = getattr(entity, "key", "") or ""
    pk = key.removeprefix("output:")
    return int(pk) if key.startswith("output:") and pk.isdecimal() else None
