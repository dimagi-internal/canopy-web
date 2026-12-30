"""Every analytics fact Brain records, in one place — what Pulse counts to say whether Brain is working.

Each is written where its event happens (`emit`, `findings`, `judgment`, `runs`, `autodecide`) by calling one function
here, so the facts name things alike whichever path recorded them, and the backfill (`backfill_activity`) writes the
same shape. A fact carries closed words and ids only (`activity.emit`): a learner, its purpose class, a finding's type
word (`budget.finding_type`), statuses, counts, ages — never a finding's title or body, nor a session's words.

  brain.finding.raised     a new finding (a repeat that folds into an open one is not new); `recurs_of` when it came
                           back after being done
  brain.finding.decided    a finding's FIRST decision, off `open`: accepted, dismissed, done, or merged as a duplicate;
                           with its age, its `initiative`, and the shadow decision (`autodecide`) and whether the
                           person agreed with it
  brain.finding.done       every time a finding becomes done: what a fix's holding is measured from; with its age, its
                           `initiative`, how many references to what fixed it it carried (`refs`), how many of them are
                           regression tests (`tests`), and its outcome signal (`signal`, `outcomes`; `signal_derived`
                           when it is read from `fix_belongs.agent`)
  brain.finding.evidenced  references to what fixed a done finding were added after (`evidence`): how many it has now,
                           its `tests` and its `signal`, as on done
  brain.finding.reopened   a done finding was set back to open or accepted: the fix did not do it
  brain.finding.shadowed   the shadow auto-decider proposed a decision for an open finding (nothing changed)
  brain.prediction.checked a finding's prediction was marked held or not, at the confidence it was made with
  brain.run.finished       a learning run ended: how many sessions it read, and whose words were in them (user ids)
  brain.audit.labelled     an agent labelled a randomly drawn finding or session (`audits`): the verdict, its weight,
                           and what the labeller was not shown (the stated confidence, the types the learner found)
"""
from __future__ import annotations

from django.utils import timezone

from apps.agents.models import Agent
from apps.events import activity
from apps.events.models import Activity
from apps.harness import turn_asker

from . import budget, evidence, outcomes
from .models import BrainAudit, BrainOutput, BrainRun, SourceParticipant

#: The shadow proposals, and the statuses that agree with each.
AGREES = {"accept": ("accepted", "done"), "dismiss": ("dismissed", "duplicate")}

#: How a decision or fix was started (`initiative`, on the decided and done facts): an agent in a turn no person asked
#: for (a schedule, a learning run, its own work), an agent in a turn a person asked for (a chat, their dispatch), a
#: person acting directly, or (only the backfill) not derivable from what was kept.
UNPROMPTED, ASKED, PERSON, UNKNOWN = "unprompted", "asked", "person", "unknown"
INITIATIVES = (UNPROMPTED, ASKED, PERSON, UNKNOWN)


def initiative_of(*, agent: bool, turn=None) -> str:
    """`person` for a person acting as themselves; for an agent, `asked` when a person asked for the turn it acts in
    (`turn_asker.asking_person`, the rule that says who a turn works for), else `unprompted`; `unknown` for an agent
    whose turn is not known."""
    if not agent:
        return PERSON
    if turn is None:
        return UNKNOWN
    return ASKED if turn_asker.asking_person(turn) is not None else UNPROMPTED


def with_initiative(fact_id: int, meta: dict, initiative: str) -> None:
    """Put a derived `initiative` on a decided or done fact recorded without one (the backfill only)."""
    Activity.objects.filter(pk=fact_id).update(meta={**(meta or {}), "initiative": initiative})


def meta_of(out: BrainOutput) -> dict:
    """What a finding's facts say about it: its learner, the learner's purpose class and the finding's type word."""
    meta = {"learner": out.capability.slug, "purpose": out.capability.purpose_class}
    if word := budget.finding_type(out.body):
        meta["type"] = word
    return meta


def _age_days(out: BrainOutput, at) -> int:
    return max(0, (at - out.created_at).days) if out.created_at else 0


def raised(out: BrainOutput):
    return activity.emit(activity.BRAIN_FINDING_RAISED, workspace=out.workspace_id, ref=f"brain-output:{out.pk}",
                         at=out.created_at,
                         meta={**meta_of(out), **({"came_back": True, "recurs_of": out.recurs_of_id}
                                                  if out.recurs_of_id else {})})


def _initiative(initiative: str | None) -> dict:
    return {"initiative": initiative} if initiative in INITIATIVES else {}


def decided(out: BrainOutput, *, by, status: str | None = None, at=None, initiative: str | None = None):
    """`out` left `open` for `status` (default its status now), recorded once per finding: its first decision. The
    shadow proposal it carried, if any, and whether the decision agreed with it, are how the
    auto-decider is compared with people; `initiative` (`initiative_of`) is how it was started."""
    status = status or out.status
    if Activity.objects.filter(kind=activity.BRAIN_FINDING_DECIDED,
                               ref__startswith=f"brain-output:{out.pk}:").exists():
        return None  # its first decision only: reopened and decided again, or seen again by the backfill
    at = at or out.status_at or timezone.now()
    shadow = (out.shadow or {}).get("would", "")
    return activity.emit(activity.BRAIN_FINDING_DECIDED, workspace=out.workspace_id, actor=by,
                         ref=f"brain-output:{out.pk}:{status}", at=at,
                         meta={**meta_of(out), "to": status, "age_days": _age_days(out, at), **_initiative(initiative),
                               **({"shadow": shadow, "agreed": status in AGREES.get(shadow, ())} if shadow else {})})


def fix_meta(out: BrainOutput) -> dict:
    """What a done or evidenced fact says of a fix: how many of its references are regression tests (`tests`, when
    any), how it stops the problem (`how`, `proof`), and the outcome signal it is checked by (`signal`; `signal_derived` when read from `fix_belongs.agent`)."""
    meta: dict = {}
    if tests := evidence.proven(out.fix_refs):
        meta["tests"] = tests
    if how := (out.fix_proof or {}).get("how"):
        meta["how"] = how
    slug = "" if outcomes.stated(out.body) else outcomes.named_agent(out.body)
    agents = set(Agent.objects.filter(slug=slug).values_list("slug", flat=True)) if slug else set()
    signal, derived = outcomes.signal_of(out.body, agents)
    if signal:
        meta["signal"] = signal
        if derived:
            meta["signal_derived"] = True
    return meta


def done(out: BrainOutput, *, by, at=None, initiative: str | None = None):
    """`out` became done: its age, how it was started (`initiative`), how many references to its fix it carried and
    what proves it (`fix_meta`)."""
    at = at or out.status_at or timezone.now()
    return activity.emit(activity.BRAIN_FINDING_DONE, workspace=out.workspace_id, actor=by,
                         ref=f"brain-output:{out.pk}:done:{at:%Y%m%dT%H%M%S}", at=at,
                         meta={**meta_of(out), "output": out.pk, "age_days": _age_days(out, at),
                               "refs": len(out.fix_refs or []), **fix_meta(out), **_initiative(initiative)})


def evidenced(out: BrainOutput, *, by, initiative: str | None = None):
    """References to what fixed `out` were added after it was done: how many it carries now, and `fix_meta`."""
    at = timezone.now()
    return activity.emit(activity.BRAIN_FINDING_EVIDENCED, workspace=out.workspace_id, actor=by,
                         ref=f"brain-output:{out.pk}:refs:{at:%Y%m%dT%H%M%S%f}", at=at,
                         meta={**meta_of(out), "output": out.pk, "refs": len(out.fix_refs or []), **fix_meta(out),
                               **_initiative(initiative)})


def reopened(out: BrainOutput, *, by, was: str = "done", to: str = "", at=None, initiative: str | None = None):
    """`out`, done, was set back to open or accepted (`to`, default its status now): the people saying its fix did not
    do it."""
    at = at or out.status_at or timezone.now()
    return activity.emit(activity.BRAIN_FINDING_REOPENED, workspace=out.workspace_id, actor=by,
                         ref=f"brain-output:{out.pk}:reopened:{at:%Y%m%dT%H%M%S%f}", at=at,
                         meta={**meta_of(out), "output": out.pk, "from": was, "to": to or out.status,
                               **_initiative(initiative)})


def shadowed(out: BrainOutput, would: str, rule: str):
    return activity.emit(activity.BRAIN_FINDING_SHADOWED, workspace=out.workspace_id,
                         ref=f"brain-output:{out.pk}:shadow", meta={**meta_of(out), "would": would, "rule": rule})


def prediction_checked(out: BrainOutput, *, held: bool, confidence, at=None):
    at = at or timezone.now()
    return activity.emit(activity.BRAIN_PREDICTION_CHECKED, workspace=out.workspace_id, at=at,
                         ref=f"brain-output:{out.pk}:prediction:{at:%Y%m%dT%H%M%S}",
                         meta={**meta_of(out), "held": bool(held),
                               **({"confidence": float(confidence)} if isinstance(confidence, (int, float)) else {})})


def run_finished(run: BrainRun, *, ok: bool):
    """How much a run read, and whose words were in it: the coverage Pulse measures. Received reads only."""
    workspace = run.scope or (run.target.workspace_id if run.target_id else "")
    if not workspace:
        return None
    read = list(run.reads.filter(received=True).values_list("source_id", flat=True))
    people: dict[str, int] = {}
    for uid in SourceParticipant.objects.filter(source_id__in=read, user__isnull=False).values_list("user_id",
                                                                                                    flat=True):
        people[str(uid)] = people.get(str(uid), 0) + 1
    return activity.emit(activity.BRAIN_RUN_FINISHED, workspace=workspace, ref=f"brain-run:{run.pk}",
                         at=run.finished_at, meta={"learner": run.capability.slug, "purpose": run.purpose,
                                                   "ok": ok, "read": len(read), "people": people})


def audit_labelled(audit: BrainAudit):
    """What an unbiased estimate needs from one finished label, and nothing of what was said: the verdict, the label's
    weight (frame / drawn), whether it is from the weeks before its round's, the hidden stated confidence of a finding,
    and the counts of `BrainAudit.answers`."""
    return activity.emit(activity.BRAIN_AUDIT_LABELLED, workspace=audit.workspace_id, actor=audit.labeller,
                         ref=f"brain-audit:{audit.pk}", at=audit.labelled_at,
                         meta={"kind": audit.kind, "learner": audit.capability.slug, "verdict": audit.verdict,
                               "before": audit.before, **audit.answers,
                               "weight": round(audit.frame / audit.drawn, 3) if audit.drawn else 1.0,
                               **({"confidence": audit.confidence} if audit.confidence is not None else {}),
                               **({"issue_types": list(audit.issue_types)} if audit.kind == BrainAudit.SESSION else {})})
