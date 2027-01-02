"""Random audits: Brain judged on samples nobody chose, by an agent that does not know what it is looking at. The only
unbiased way to know whether Brain is right, what it misses, and whether there are fewer problems than before.

Once a week, `LAG_DAYS` after a week ends, each workspace whose whole tree a system learner covers gets one ROUND
(`draw`), uniformly at random with a seed it can reproduce:

  `SESSIONS` sessions started in that week, and as many started in the `BEFORE_WEEKS` weeks before it, from every session
  the learner may read, read or not — what went wrong in it? Then, only once that is saved, how much of it had Brain found?
  Half are ones a person typed in and half ran with nobody in them, in both spans: when automatic runs double, a plain
  sample would show the mix changing, not Brain. One of fewer than `MIN_ROWS` rows had no chance of a problem and is left out;
  `FINDINGS` findings of a problem raised in that week, and as many from the weeks before — is the problem real, the cause
  right, and would the fix stop it? Only ones with a session behind them the labeller may open (`_finding_frame`);
  `IMPROVEMENTS` findings of an improvement (`is_improvement`), the same way: was the need real, and would the suggestion
  meet it? Drawn apart, because they are so few that a draw over all findings would hold none.

A session is asked two things: the problems in it, and the improvements it clearly showed a need for though nothing broke.

**Now and before are judged in the same round, mixed together.** A model that grades more strictly next month would look
like Brain getting worse; comparing only labels one round made (`progress`) takes that away.

**Blind.** The labeller is never told the week, how sure the learner was, nor, before it has answered, what the learner
found in a session. It is the learner's operator agent, whose skill hands the cases to a fresh agent that knows none of it.
What Brain found in a session, or had read, counts only up to `LAG_DAYS` after that session's week, so an older session has
not had longer to be found.

A label is a measurement: it changes no finding, earns learning no level (`autonomy`) and confirms no knowledge
(`knowledge.project`). Only sessions open to learning are drawn (`eligibility.eligible_sources`), and of them only what
the labeller may read. No word of a session is kept, only counts and types."""
from __future__ import annotations

import datetime as dt
import random

from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from apps.canopy_sessions import access
from apps.canopy_sessions.models import Message
from apps.workspaces import services as wsvc

from . import budget, eligibility, facts, findings
from .models import SYSTEM, BrainAudit, BrainOutput, BrainRunRead, BrainTarget, OutputLineage

SESSIONS = 40
MIN_ROWS = 10
FINDINGS = 25
IMPROVEMENTS = 10
BEFORE_WEEKS = 4
LAG_DAYS = 2
#: The most problems one session may be said to have.
MAX_ISSUES = 20
#: The `signal` of a finding about something that works and could work better.
IMPROVEMENT = "improvement"
#: The problem types a session's problems are named by: the words findings use, but for the one that is no problem.
TYPES = tuple(t for t in budget.FADE_BY_TYPE if t != IMPROVEMENT)
#: What a finding's cause and fix may be said to be.
CAUSES = ("right", "wrong", "none", "unsure")
FIXES = ("right", "weak", "wrong", "none", "unsure")
#: Does a real finding name the right place to change (its `fix_belongs`); `none`: it names no place.
PLACES = ("right", "wrong", "none", "unsure")


class AuditError(ValueError):
    """A label that may not be written, with why."""


def is_improvement(out: BrainOutput) -> bool:
    """Is this finding an improvement to something that works, rather than a problem."""
    return isinstance(out.body, dict) and out.body.get("signal") == IMPROVEMENT


def monday(at: dt.datetime) -> dt.date:
    day = at.astimezone(dt.UTC).date()
    return day - dt.timedelta(days=day.weekday())


def start_of(week: dt.date) -> dt.datetime:
    return dt.datetime.combine(week, dt.time.min, tzinfo=dt.UTC)


def round_week(now: dt.datetime) -> dt.date:
    """The Monday of the last week that ended at least `LAG_DAYS` ago: the one a round asks about."""
    return monday(now - dt.timedelta(days=LAG_DAYS)) - dt.timedelta(weeks=1)


def counted_until(at: dt.datetime) -> dt.datetime:
    """Until when what Brain did about a session started `at` counts."""
    return start_of(monday(at) + dt.timedelta(weeks=1)) + dt.timedelta(days=LAG_DAYS)


def _whole_workspaces() -> list[BrainTarget]:
    """The targets that cover a whole workspace with a system learner, one per learner and workspace."""
    found = {}
    for t in (BrainTarget.objects.filter(schedule__enabled=True, capability__enabled=True, capability__purpose_class=SYSTEM,
                                         project=None, group=None, person=None, agent=None)
              .select_related("capability", "schedule__agent__user").order_by("pk")):
        found.setdefault((t.capability_id, t.workspace_id), t)
    return list(found.values())


def _finding_frame(target: BrainTarget, labeller, start, end, *, improvement: bool) -> list[int]:
    """The findings to draw from, improvements or problems: those with a session behind them the labeller may open. Without one it can only be
    `unsure`, which measures its access and not the finding."""
    pks = [o.pk for o in BrainOutput.objects.filter(
        capability=target.capability, kind=findings.FINDING, state=BrainOutput.ACTIVE, created_at__gte=start,
        created_at__lt=end, workspace_id__in=wsvc.descendant_slugs({target.workspace_id}) | {target.workspace_id})
        .exclude(status=findings.DUPLICATE).order_by("pk").only("pk", "body") if is_improvement(o) is improvement]
    cited = list(OutputLineage.objects.filter(output_kind="brain.output", output_id__in=[str(pk) for pk in pks], cited=True,
                                              source__session__isnull=False).values_list("output_id", "source__session_id"))
    readable = access.readable_ids(labeller, {sid for _, sid in cited})
    seen = {int(out) for out, sid in cited if sid in readable}
    return [pk for pk in pks if pk in seen]


def _session_frame(target: BrainTarget, labeller, start, end, *, person: bool) -> list[int]:
    """The sessions to draw from: with a person's own words in them, or with none."""
    cap, words = target.capability, Message.objects.filter(session=OuterRef("session_id"))
    rows = list(eligibility.eligible_sources(cap, (cap.purposes or [""])[0], among=Q(
        session__workspace_id__in=wsvc.descendant_slugs({target.workspace_id}) | {target.workspace_id},
        session__created_at__gte=start, session__created_at__lt=end)).filter(
        Exists(words.filter(turn_index__gte=MIN_ROWS - 1)), Exists(words.filter(typed=True)) if person
        else ~Exists(words.filter(typed=True))).order_by("pk").values_list("pk", "session_id"))
    readable = access.readable_ids(labeller, {sid for _, sid in rows})
    return [pk for pk, sid in rows if sid in readable]


def draw(now=None) -> int:
    """Draw the round of the last complete week for every workspace that has none yet. Returns how many were drawn."""
    now = now or timezone.now()
    week, made = round_week(now), 0
    start, end = start_of(week), start_of(week + dt.timedelta(weeks=1))
    spans = ((False, start, end), (True, start - dt.timedelta(weeks=BEFORE_WEEKS), start))
    for target in _whole_workspaces():
        labeller = target.schedule.agent.user
        if labeller is None or BrainAudit.objects.filter(capability=target.capability, workspace=target.workspace_id,
                                                         week=week).exists():
            continue
        rng = random.Random(f"{week.isoformat()}:{target.capability_id}:{target.workspace_id}")
        items = []
        for before, a, b in spans:
            for kind, field, frame, size in (
                    (BrainAudit.SESSION, "source_id", _session_frame(target, labeller, a, b, person=True), SESSIONS // 2),
                    (BrainAudit.SESSION, "source_id", _session_frame(target, labeller, a, b, person=False), SESSIONS // 2),
                    (BrainAudit.FINDING, "output_id", _finding_frame(target, labeller, a, b, improvement=False), FINDINGS),
                    (BrainAudit.FINDING, "output_id", _finding_frame(target, labeller, a, b, improvement=True), IMPROVEMENTS)):
                done = set(BrainAudit.objects.filter(kind=kind, labeller=labeller, capability=target.capability)
                           .values_list(field, flat=True))                     # each is judged once by one labeller
                frame = [pk for pk in frame if pk not in done]
                picked = rng.sample(frame, min(size, len(frame)))
                items += [{"kind": kind, field: pk, "before": before, "frame": len(frame), "drawn": len(picked)}
                          for pk in picked]
        rng.shuffle(items)                                 # the order they are shown in says nothing of the week
        sure = dict(BrainOutput.objects.filter(pk__in=[i["output_id"] for i in items if "output_id" in i])
                    .values_list("pk", "judgment"))
        for item in items:
            conf = (sure.get(item.get("output_id")) or {}).get("confidence")
            try:
                with transaction.atomic():
                    BrainAudit.objects.create(
                        capability=target.capability, workspace_id=target.workspace_id, target=target, labeller=labeller,
                        week=week, confidence=conf if isinstance(conf, (int, float)) else None, **item)
                made += 1
            except IntegrityError:                         # a concurrent draw made the same pick
                continue
    return made


def pending(user):
    return (BrainAudit.objects.filter(labeller=user, labelled_at__isnull=True)
            .select_related("output", "source__session", "capability").order_by("pk"))


def cited_sessions(audit: BrainAudit) -> list[str]:
    """The sessions a drawn finding came from that its labeller may read, oldest first."""
    ids = list(OutputLineage.objects.filter(output_kind="brain.output", output_id=str(audit.output_id), cited=True,
                                            source__session__isnull=False)
               .order_by("source__session__created_at").values_list("source__session_id", flat=True))
    ok = access.readable_ids(audit.labeller, ids)
    return list(dict.fromkeys(str(i) for i in ids if i in ok))


def readable_sources(audit: BrainAudit) -> set[str]:
    """The ids of the cited sources whose session its labeller may read: only their words are shown to them."""
    return {str(pk) for pk in OutputLineage.objects.filter(
        output_kind="brain.output", output_id=str(audit.output_id), cited=True,
        source__session_id__in=cited_sessions(audit)).values_list("source_id", flat=True)}


def was_read(audit: BrainAudit) -> bool:
    """Had a run of the learner read this session in time."""
    return BrainRunRead.objects.filter(source_id=audit.source_id, run__capability=audit.capability_id, received=True,
                                       read_at__lt=counted_until(audit.source.session.created_at)).exists()


def found_in(audit: BrainAudit) -> list[BrainOutput]:
    """The findings the learner had made from a drawn session in time: raised, or seen again there."""
    until = counted_until(audit.source.session.created_at)
    ids = [int(i) for i in OutputLineage.objects.filter(output_kind="brain.output", source_id=audit.source_id, cited=True,
                                                         created_at__lt=until).values_list("output_id", flat=True) if str(i).isdecimal()]
    return list(BrainOutput.objects.filter(pk__in=ids, capability_id=audit.capability_id, kind=findings.FINDING)
                .order_by("pk"))


def _claim(audit: BrainAudit, by) -> None:
    if getattr(by, "pk", None) != audit.labeller_id:
        raise AuditError("only the one this audit was drawn for may label it")


def label(audit: BrainAudit, *, by, verdict: str, issue_types=(), issues: int = 0, cause: str = "",
          fix: str = "", improvements: int | None = None, place: str = "") -> BrainAudit:
    """`by` (the labeller, only) judges a finding (`right`, `wrong` or `unsure`, and when it is right its `cause` and
    `fix`, and whether it names the right `place` to change, where "" was not asked and is counted nowhere), or says how many `issues` a session had, and of which types, or that it had `none`; and either way
    how many `improvements` it showed a need for (None: not asked, and counted nowhere). Once: a label is a
    measurement, not an opinion to revise."""
    _claim(audit, by)
    if audit.kind == BrainAudit.FINDING:
        if verdict not in (BrainAudit.RIGHT, BrainAudit.WRONG, BrainAudit.UNSURE):
            raise AuditError("a finding audit's verdict is one of right, wrong, unsure")
        if verdict == BrainAudit.RIGHT and (cause not in CAUSES or fix not in FIXES):
            raise AuditError(f"a real problem also takes cause ({', '.join(CAUSES)}) and fix ({', '.join(FIXES)})")
        if place and place not in PLACES:
            raise AuditError(f"place is one of {', '.join(PLACES)}")
        if improvements is not None:
            raise AuditError("`improvements` is said of a session, not of a finding")
        kinds, answers = [], {"cause": cause, "fix": fix, **({"place": place} if place else {})} if verdict == BrainAudit.RIGHT else {}
    else:
        if verdict not in (BrainAudit.ISSUES, BrainAudit.NONE):
            raise AuditError("a session audit's verdict is one of issues, none")
        if place:
            raise AuditError("`place` is said of a finding, not of a session")
        kinds = sorted(set(issue_types or ())) if verdict == BrainAudit.ISSUES else []
        if verdict == BrainAudit.ISSUES and (not kinds or any(k not in TYPES for k in kinds)
                                             or not len(kinds) <= issues <= MAX_ISSUES):
            raise AuditError(f"say how many problems (`issues`, up to {MAX_ISSUES}) and name each kind there was: "
                             f"{', '.join(TYPES)}")
        if improvements is not None and not 0 <= improvements <= MAX_ISSUES:
            raise AuditError(f"improvements is 0 to {MAX_ISSUES}")
        n, read = issues if verdict == BrainAudit.ISSUES else 0, was_read(audit)
        answers = {"issues": n, "read": read}
        if improvements is not None:
            answers["improvements"] = improvements
        if read and (n or improvements) and not found_in(audit):       # nothing to compare them with
            answers |= {caught: 0 for named, caught in MATCHED if answers.get(named)}
    if not BrainAudit.objects.filter(pk=audit.pk, labelled_at__isnull=True).update(
            verdict=verdict, issue_types=kinds, answers=answers, labelled_at=timezone.now()):
        raise AuditError("this audit is labelled already")
    audit.refresh_from_db()
    if not waits_for_match(audit):
        facts.audit_labelled(audit)
    return audit


#: What a session's label counts, and the answer that says how many of them the learner had found too.
MATCHED = (("issues", "caught"), ("improvements", "improvements_caught"))


def waits_for_match(audit: BrainAudit) -> bool:
    """Is it still to be said how many of what this session's label named the learner had found."""
    said = audit.answers
    return bool(audit.kind == BrainAudit.SESSION and said.get("read")
                and any(said.get(named) and caught not in said for named, caught in MATCHED))


def match(audit: BrainAudit, *, by, caught: int = 0, improvements_caught: int = 0) -> BrainAudit:
    """How many of the problems, and of the improvements, `by` named the learner had found too, once `label` has shown what it found. Once."""
    _claim(audit, by)
    with transaction.atomic():
        audit = BrainAudit.objects.select_for_update().get(pk=audit.pk)
        if not waits_for_match(audit):
            raise AuditError("this audit has nothing to match: it is not labelled yet, or it is finished")
        got, said = {"caught": caught, "improvements_caught": improvements_caught}, {}
        for named, key in MATCHED:
            most = audit.answers.get(named) or 0
            if not 0 <= got[key] <= most:
                raise AuditError(f"{key} is 0 to {most}, the {'problems' if named == 'issues' else named} you named")
            if most:
                said[key] = got[key]
        audit.answers = {**audit.answers, **said}
        audit.save(update_fields=["answers"])
    facts.audit_labelled(audit)
    return audit


def labelled(slugs):
    """Every finished label about the workspaces `slugs`, oldest round first."""
    rows = (BrainAudit.objects.filter(workspace_id__in=list(slugs), labelled_at__isnull=False)
            .select_related("output").order_by(F("week"), "pk"))
    return [a for a in rows if not waits_for_match(a)]
