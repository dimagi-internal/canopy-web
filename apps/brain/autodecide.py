"""The shadow auto-decider: what Brain WOULD decide for an open finding, recorded and never acted on — yet.

Human attention is the loop's bottleneck, so some findings should decide themselves. But a rule earns that right only
by agreeing with people, measured: this module proposes, stores the proposal on the finding (`BrainOutput.shadow`) and
records it (`facts.shadowed`); when a person later decides, the decision fact says whether they agreed
(`facts.decided`). `agreement` turns those into a rate and an exact upper bound on disagreement per rule and type. A
rule may act only once that bound is at most `GATE_DISAGREEMENT` over at least `GATE_MIN_DECISIONS` decisions, and that
switch is a separate, deliberate change; nothing here changes a finding's status.

The rules (`propose`), deterministic, in order:
  accept   `calibrated-low-stakes`: low stakes, a next step that is reversible (an agent's fix or a digest line),
           seen in at least two sessions with at least two different people in them (`findings.breadth`), and stated
           at a confidence whose band this learner has been right in: the Wilson lower bound of people's acceptance in
           that band is at least `MIN_BAND_PRECISION` over at least `MIN_BAND_DECIDED` decided findings.
  dismiss  `stale-single-sighting`: seen once and faded (no run saw it again within its type's window).
"""
from __future__ import annotations

from django.db.models import Q
from django.utils import timezone

from apps.events import activity
from apps.events.models import Activity

from . import bounds, facts, findings, judgment
from .models import BrainOutput

ACCEPT, DISMISS = "accept", "dismiss"
#: A band of confidence is trusted when people accepted at least this share of its decided findings
#: (the Wilson lower bound).
MIN_BAND_PRECISION = 0.85
#: 22, not 20: the Wilson lower bound of a perfect 20 of 20 is 0.839, under `MIN_BAND_PRECISION`, so a smaller
#: floor could never pass; 22 of 22 is the first that can.
MIN_BAND_DECIDED = 22
#: The gate for letting a rule act: the exact upper bound on disagreement, over at least this many decisions.
GATE_DISAGREEMENT = 0.10
GATE_MIN_DECISIONS = 100
#: Stakes and next steps an automatic decision may touch: low, and undoable.
REVERSIBLE_ROUTES = (judgment.ACT, judgment.DIGEST)


def _band(confidence) -> tuple[float, float] | None:
    if not isinstance(confidence, (int, float)):
        return None
    return next(((lo, hi) for lo, hi in judgment.BANDS if lo <= confidence < hi), None)


def band_precision(capability_id: int, band: tuple[float, float], memo: dict | None = None) -> tuple[int, int]:
    """(accepted or done, decided) among this learner's findings stated in `band`: how often people agreed with it."""
    key = (capability_id, band)
    if memo is not None and key in memo:
        return memo[key]
    decided = (BrainOutput.objects.filter(capability_id=capability_id, kind=findings.FINDING)
               .filter(status__in=(findings.ACCEPTED, findings.DONE, findings.DISMISSED))
               .values_list("status", "judgment"))
    k = n = 0
    for status, j in decided:
        if _band((j or {}).get("confidence")) == band:
            n += 1
            k += status in (findings.ACCEPTED, findings.DONE)
    if memo is not None:
        memo[key] = (k, n)
    return k, n


def propose(out: BrainOutput, reach: dict, memo: dict | None = None) -> tuple[str, str]:
    """(`accept` | `dismiss` | "", the rule's name) for one open finding; `reach` is its `findings.breadth` row
    ({sessions, people})."""
    if out.kind != findings.FINDING or out.status != findings.OPEN or out.state != BrainOutput.ACTIVE:
        return "", ""
    j = out.judgment or {}
    if out.seen <= 1 and findings.faded(out, findings.fade_days_of(out, memo)):
        return DISMISS, "stale-single-sighting"
    band = _band(j.get("confidence"))
    if (j.get("stakes") == "low" and j.get("route") in REVERSIBLE_ROUTES and band is not None
            and reach.get("sessions", 0) >= 2 and reach.get("people", 0) >= 2):
        k, n = band_precision(out.capability_id, band, memo)
        if n >= MIN_BAND_DECIDED and bounds.wilson_lower(k, n) >= MIN_BAND_PRECISION:
            return ACCEPT, "calibrated-low-stakes"
    return "", ""


def sweep(now=None) -> int:
    """Propose for every open finding; store a proposal that changed and record a new one. Returns how many changed."""
    now = now or timezone.now()
    memo: dict = {}
    changed = 0
    open_ = list(BrainOutput.objects.filter(kind=findings.FINDING, status=findings.OPEN, state=BrainOutput.ACTIVE)
                 .select_related("capability"))
    reach = findings.breadth(open_)
    for out in open_:
        would, rule = propose(out, reach[out.pk], memo)
        was = (out.shadow or {}).get("would", "")
        if would == was:
            continue
        shadow = {"would": would, "rule": rule, "at": now.isoformat()} if would else {}
        BrainOutput.objects.filter(pk=out.pk).update(shadow=shadow)
        out.shadow = shadow
        if would:
            facts.shadowed(out, would, rule)
        changed += 1
    return changed


def agreement(workspace_slugs=None) -> list[dict]:
    """Per shadow proposal and finding type: how many people decided, how many agreed, and the exact upper bound on
    disagreement — with whether the gate to act would open. From the decision facts alone."""
    facts_ = Activity.objects.filter(kind=activity.BRAIN_FINDING_DECIDED, meta__has_key="shadow")
    if workspace_slugs is not None:
        facts_ = facts_.filter(workspace_id__in=list(workspace_slugs))
    tally: dict[tuple[str, str], list[int]] = {}
    for meta in facts_.values_list("meta", flat=True):
        key = (meta.get("shadow", ""), meta.get("type", ""))
        t = tally.setdefault(key, [0, 0])
        t[0] += 1
        t[1] += bool(meta.get("agreed"))
    out = []
    for (would, kind), (n, agreed) in sorted(tally.items()):
        upper = bounds.clopper_pearson_upper(n - agreed, n)
        out.append({"would": would, "type": kind, "decided": n, "agreed": agreed,
                    "disagreement_upper": round(upper, 3),
                    "gate_open": n >= GATE_MIN_DECISIONS and upper <= GATE_DISAGREEMENT})
    return out


def pending(workspace_slugs) -> Q:
    """Open findings with a shadow proposal, as a filter: the ones a person deciding teaches the auto-decider most."""
    return Q(workspace_id__in=list(workspace_slugs), status=findings.OPEN) & ~Q(shadow={})
