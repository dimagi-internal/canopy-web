"""Random audits: Brain judged on samples nobody chose, the only unbiased way to know if it is right and what it
misses.

Precision on the findings people happened to decide flatters a learner: people decide what looks clear. So each week,
for each learning target, `draw` picks uniformly at random, with a seed it can reproduce:

  `FINDINGS_PER_WEEK` findings from ALL the target raised in the last `FINDING_WINDOW_DAYS` days (open, faded and
  decided alike) — a person says whether each is right (unbiased precision; with its hidden stated confidence, the
  calibration error);
  `SESSIONS_PER_WEEK` sessions the target read in the last week — a person says what went wrong in it, without seeing
  what the learner found (recall: how much of what the person saw the learner also found; incidence: problems per
  session).

The labeller is the person the target's learner acts for (`registry.accountable`). Only what they may already see is
drawn: findings `outputs.visible_to` them as themselves, sessions they may read (`access.readable_sessions`) and that
are open to learning (`participants.sealed_reason`). That narrows the frame, and `frame` records its size so every label
carries its weight (frame / drawn). Labels become `brain.audit.labelled` facts; Pulse's Learning lens estimates from
them (pulse.md). A person's labels never change a finding's status: an audit measures, it does not decide.
"""
from __future__ import annotations

import datetime as dt
import random

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.canopy_sessions import access

from . import budget, facts, findings, outputs, participants, registry
from .knowledge import project as knowledge
from .models import BrainAudit, BrainOutput, BrainRunRead, BrainTarget, OutputLineage

FINDINGS_PER_WEEK = 5
SESSIONS_PER_WEEK = 3
FINDING_WINDOW_DAYS = 28
#: The problem types a person may name in a session: the same closed words findings use.
TYPES = tuple(budget.FADE_BY_TYPE)


class AuditError(ValueError):
    """A label that may not be written, with why."""


def monday(at: dt.datetime) -> dt.date:
    day = at.astimezone(dt.UTC).date()
    return day - dt.timedelta(days=day.weekday())


def _rng(week: dt.date, target: BrainTarget, kind: str) -> random.Random:
    """Reproducible: the same week, target and kind always draw the same items from the same frame."""
    return random.Random(f"{week.isoformat()}:{target.pk}:{kind}")


def _finding_frame(target: BrainTarget, labeller, now) -> list[BrainOutput]:
    since = now - dt.timedelta(days=FINDING_WINDOW_DAYS)
    return list(outputs.visible_to(labeller, as_person=True)
                .filter(run__target=target, kind=findings.FINDING, created_at__gte=since, state=BrainOutput.ACTIVE)
                .exclude(status=findings.DUPLICATE).order_by("pk"))


def _session_frame(target: BrainTarget, labeller, now) -> list:
    since = now - dt.timedelta(days=7)
    reads = list(BrainRunRead.objects.filter(run__target=target, received=True, read_at__gte=since,
                                             source__session__isnull=False)
                 .select_related("source__session").order_by("source_id"))
    readable = access.readable_ids(labeller, {r.source.session_id for r in reads})
    seen, frame = set(), []
    for r in reads:
        s = r.source
        if s.pk in seen or s.session_id not in readable or participants.sealed_reason(s.session):
            continue
        seen.add(s.pk)
        frame.append(s)
    return frame


def learner_types(target: BrainTarget, source) -> list[str]:
    """The finding types the target's learner raised citing `source`: what the labeller must not be shown."""
    cited = OutputLineage.objects.filter(output_kind="brain.output", source=source, cited=True).values_list(
        "output_id", flat=True)
    bodies = BrainOutput.objects.filter(pk__in=[int(i) for i in cited if str(i).isdecimal()],
                                        capability_id=target.capability_id, kind=findings.FINDING).values_list(
        "body", flat=True)
    return sorted(t for t in (budget.finding_type(b) for b in bodies) if t)


def draw(now=None) -> int:
    """Draw this week's audits for every enabled learning target that has none yet. Returns how many were drawn."""
    now = now or timezone.now()
    week = monday(now)
    made = 0
    for target in (BrainTarget.objects.filter(schedule__enabled=True, capability__enabled=True)
                   .select_related("capability")):
        labeller = registry.accountable(target.capability)
        if labeller is None or BrainAudit.objects.filter(target=target, week=week).exists():
            continue
        frame = _unaudited(_finding_frame(target, labeller, now), labeller, BrainAudit.FINDING, target)
        picked = _rng(week, target, BrainAudit.FINDING).sample(frame, min(FINDINGS_PER_WEEK, len(frame)))
        made += _draw(target, labeller, week, BrainAudit.FINDING, len(frame),
                      [{"output": o, "confidence": (o.judgment or {}).get("confidence")} for o in picked])
        frame = _unaudited(_session_frame(target, labeller, now), labeller, BrainAudit.SESSION, target)
        picked = _rng(week, target, BrainAudit.SESSION).sample(frame, min(SESSIONS_PER_WEEK, len(frame)))
        made += _draw(target, labeller, week, BrainAudit.SESSION, len(frame),
                      [{"source": s, "learner_types": learner_types(target, s)} for s in picked])
    return made


def _unaudited(frame: list, labeller, kind: str, target: BrainTarget) -> list:
    """`frame` without what `labeller` was already given to label (each item is audited once): the draw is uniform
    over what is left, so `frame` / `drawn` stays each label's weight."""
    if kind == BrainAudit.FINDING:
        done = set(BrainAudit.objects.filter(kind=kind, labeller=labeller).values_list("output_id", flat=True))
    else:
        done = set(BrainAudit.objects.filter(kind=kind, labeller=labeller, capability=target.capability)
                   .values_list("source_id", flat=True))
    return [x for x in frame if x.pk not in done]


def _draw(target, labeller, week, kind, frame: int, items: list[dict]) -> int:
    """Store one target's draw of `kind`; `drawn` is how many were stored, so the weights hold even if one is lost to a
    concurrent draw."""
    made = []
    for fields in items:
        conf = fields.pop("confidence", None)
        try:
            with transaction.atomic():
                made.append(BrainAudit.objects.create(
                    capability=target.capability, workspace_id=target.workspace_id, target=target, kind=kind,
                    labeller=labeller, week=week, frame=frame, drawn=len(items),
                    confidence=conf if isinstance(conf, (int, float)) else None, **fields).pk)
        except IntegrityError:      # given to this labeller by a concurrent draw
            continue
    if made and len(made) != len(items):
        BrainAudit.objects.filter(pk__in=made).update(drawn=len(made))
    return len(made)


def pending(user):
    return (BrainAudit.objects.filter(labeller=user, labelled_at__isnull=True)
            .select_related("output", "source__session", "capability").order_by("-week", "pk"))


def label(audit: BrainAudit, *, by, verdict: str, issue_types=()) -> BrainAudit:
    """`by` (the labeller, only) says a finding is right, wrong or that they cannot tell; or what went wrong in a
    session (`issues` with its types) or that nothing did (`none`). Once: a label is a measurement, not an opinion to
    revise."""
    if getattr(by, "pk", None) != audit.labeller_id:
        raise AuditError("only the person this audit was drawn for may label it")
    if audit.labelled_at is not None:
        raise AuditError("this audit is labelled already")
    allowed = ((BrainAudit.RIGHT, BrainAudit.WRONG, BrainAudit.UNSURE) if audit.kind == BrainAudit.FINDING
               else (BrainAudit.ISSUES, BrainAudit.NONE))
    if verdict not in allowed:
        raise AuditError(f"a {audit.kind} audit's verdict is one of {', '.join(allowed)}")
    kinds = list(issue_types or ())
    if audit.kind == BrainAudit.SESSION and verdict == BrainAudit.ISSUES:
        if not kinds or any(k not in TYPES for k in kinds):
            raise AuditError(f"name what went wrong with one or more of: {', '.join(TYPES)}")
    else:
        kinds = []
    BrainAudit.objects.filter(pk=audit.pk).update(verdict=verdict, issue_types=kinds, labelled_at=timezone.now())
    audit.refresh_from_db()
    facts.audit_labelled(audit)
    if audit.output_id:                            # a blind label verifies the finding's facts (`knowledge.project`)
        knowledge.after_commit(output_ids=[audit.output_id])
    return audit
