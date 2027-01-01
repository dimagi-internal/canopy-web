"""A removal reaches everything derived from it.

What was learned is written down with its sources (`OutputLineage`), so when a source goes, the sweep
(`sweep`, a tick job and also run after the act that caused it) finds what came from it:

* an output derived ONLY from removed sources is **withdrawn**: its words are emptied, its lineage kept as
  ids, and it is seen by no one (`outputs.visible_to`);
* one derived from several, some removed, is **stale**: its words are emptied too and nobody sees it, and
  it asks to be derived again from the rest (`RederiveRequest`, which the feature's next run takes);
* the learner is given a `RevocationNotice` (served by its next `brain_read`);
* the evidence on every link of a source removed from shared use is deleted, whether an output cites it or not;
* the conversation of every run that read a removed source is deleted (`content_deletion.delete_content`):
  it holds what the run was served and what it emitted, and outputs are the durable record of a run;
* a personal-memory (HCP) entry derived from a removed session (`EntryRelationship` `derivedFrom`) is
  deleted through HCP's own path, which clears its embedding (`hcp_store`).

A source is removed for an output when its words are gone (deleted, withdrawn, its session gone), when it is
sealed, when the person the output is about took it out, or, for a shared use (`project`, `system`), when ANYONE
ever took it out (as `eligibility.eligible`: whoever they were, still in it or since taken out
of it), or when the person the output is about, or for a shared output any person in the source when it was made,
stopped agreeing to the class or narrowed their consent. About one person: removing X withdraws what was learned
about X; what was learned about Y from Y's own words stays.

Who was in a source "when it was made": an output records it (`OutputLineage.participant_scope`). A run's reads and
a link's evidence do not, so they are judged against who is in it now, less anyone who never agreed to the class:
every use asked `eligible`, which needed everyone's consent, so such a person joined after it. Their joining closes
every later read; it destroys nothing already made. (Someone who once agreed and stopped counts, whenever they
joined: that fails safe.)

It is a tombstone, not a toggle: a withdrawn output stays withdrawn when the person lets the session back in
(`consent.include`), when a replay emits it again (`emit._still_open`) or when a runner ships the rows again. The
one other store that keeps lineage, personal memory, is swept by name (`hcp_store.sweep`). The sweep is idempotent and
skips what is already withdrawn."""
from __future__ import annotations

import logging
from collections import defaultdict

from django.db import IntegrityError, transaction
from django.db.models import CharField, Q
from django.db.models.functions import Cast
from django.utils import timezone

from apps.canopy_sessions import content_deletion
from apps.events.models import Event

from . import hcp_store, lanes, participants
from .eligibility import covers, rule_denies
from .models import (
    ABOUT_A_PERSON,
    PROJECT,
    SHARED,
    BrainCapability,
    BrainOutput,
    BrainRun,
    BrainRunRead,
    BrainSource,
    LearningConsent,
    OutputLineage,
    RederiveRequest,
    RevocationNotice,
    SourceExclusion,
    SourceLink,
    SourceParticipant,
    agrees,
    person_id,
)

logger = logging.getLogger(__name__)

OUTPUT_KIND = "brain.output"


def removed_reason(source: BrainSource | None, output_class: str, subject_user_id, scope, *,
                   capability: str = "", purpose: str = "", scope_is_now: bool = False, memo: dict | None = None) -> str:
    """Why `source` is gone for an output of this class, or "". `scope` is the people whose words were in it
    when the output was made; `scope_is_now` says it is who is in it NOW (a run's read, a link's evidence), so a
    person who never agreed to the class is left out (they joined after: see the module docstring). Any
    exclusion of the source removes it from a shared use, whoever made it. Besides a removal or a dropped class,
    a person NARROWING their consent removes it: its workspace no longer covered (`eligibility.covers`) or a
    standing rule now denying the use (`eligibility.rule_denies`, matched on `capability` and `purpose` when the
    caller knows them; a rule naming a learner or purpose the caller does not know is not taken to match)."""
    if source is None or source.state == BrainSource.WITHDRAWN:
        return "withdrawn"
    if participants.sealed_reason(source.session):
        return "sealed"
    if output_class in SHARED and SourceExclusion.objects.filter(source=source).exists():
        return "excluded"                        # anyone's, permanently, as `eligible`
    if output_class in ABOUT_A_PERSON:
        people = [subject_user_id] if subject_user_id is not None else []
    else:
        people = [u for u in scope if u is not None]
    if not people:
        return ""
    if SourceExclusion.objects.filter(source=source, user_id__in=people).exists():
        return "excluded"
    if scope_is_now:
        memo = {} if memo is None else memo
        people = [u for u in people if ever_agreed(u, output_class, memo)]
        if not people:
            return ""
    agreed = {c.user_id: c for c in LearningConsent.objects.filter(user_id__in=people, revoked_at__isnull=True)}
    for uid in people:
        c = agreed.get(uid)
        if c is None or not agrees(c.classes, output_class):
            return "consent_ended"
    for uid in people:
        c = agreed[uid]
        if not covers(c, source.workspace_id):
            return "outside_workspaces"
        if any(rule_denies(r, capability=capability, purpose=purpose, cls=output_class, workspace=source.workspace_id)
               for r in (c.standing_rules or []) if _readable_rule(r, capability, purpose)):
            return "standing_rule"
    return ""


def ever_agreed(user_id, cls: str, memo: dict | None = None) -> bool:
    """Did this person ever agree to `cls`, or to a class implying it (`agrees`), now or before a class removal or a
    revoke? Their consent rows (a revoked one keeps its classes) and, for a class since dropped, their
    `brain.consent` events. `memo` holds the answers for one sweep, so a person is looked up once per class however
    many rows name them."""
    if user_id is None:
        return False
    memo = {} if memo is None else memo
    key = (user_id, cls)
    if key not in memo:
        from . import consent  # noqa: PLC0415 — cycle: consent -> cascade

        held = LearningConsent.objects.filter(user_id=user_id).values_list("classes", flat=True)
        found = any(agrees(c, cls) for c in held)
        if not found:
            rows = Event.objects.filter(source=consent.SOURCE, payload__user_id=user_id,
                                        kind__in=[consent.CONSENTED, consent.CLASS_ADDED, consent.CLASS_REMOVED])
            found = any(agrees(p.get("classes"), cls) or agrees([p.get("class")], cls)
                        for p in rows.values_list("payload", flat=True))
        memo[key] = found
    return memo[key]


def _readable_rule(rule, capability: str, purpose: str) -> bool:
    """A rule naming a learner or purpose is judged only when the caller knows it. An unreadable rule (not a
    dict) is passed on, and `rule_denies` denies it."""
    if not isinstance(rule, dict):
        return True
    return not ((rule.get("capability") and not capability) or (rule.get("purpose") and not purpose))


def _scrub_links(source: BrainSource) -> None:
    SourceLink.objects.filter(source=source).exclude(evidence=[]).update(evidence=[])


def _people(source: BrainSource) -> list[int]:
    return list(SourceParticipant.objects.filter(source=source, user__isnull=False).values_list("user_id", flat=True))


def scrub_link_evidence(source_ids=None, memo: dict | None = None) -> int:
    """A link's evidence is the judge's quote of a session's lines, a shared (project) use of it: it goes as soon
    as the source is removed from that use, whether or not any output cites the source. Who is in it now is the
    scope, less anyone who joined since (`removed_reason`)."""
    memo = {} if memo is None else memo
    links = SourceLink.objects.exclude(evidence=[])
    if source_ids is not None:
        links = links.filter(source_id__in=list(source_ids))
    ids = set(links.values_list("source_id", flat=True))
    gone = {src.pk for src in BrainSource.objects.filter(pk__in=ids).select_related("session")
            if removed_reason(src, PROJECT, None, _people(src), scope_is_now=True, memo=memo)}
    return SourceLink.objects.filter(source_id__in=gone).exclude(evidence=[]).update(evidence=[]) if gone else 0


def _notify(slug: str, source: BrainSource, reason: str) -> None:
    RevocationNotice.objects.get_or_create(capability_slug=slug, source=source, defaults={"reason": reason[:40]})


def lineage_reason(row: OutputLineage, cap, purpose: str, subject_user_id, seen: dict, memo: dict) -> str:
    """`removed_reason` for what one lineage row fed (an output, an artifact) of learner `cap`, or of another learner whose
    reads fed it too (`OutputLineage.learners`): the first that says it is gone. `seen` answers each distinct (source, learner,
    purpose, subject, scope) once a sweep, `memo` who ever agreed to what."""
    for slug, why in [(cap.slug, purpose), *(tuple(x) for x in row.learners or [])]:
        key = (row.source_id, cap.purpose_class, slug, why, subject_user_id, tuple(row.participant_scope or []))
        if key not in seen:
            seen[key] = removed_reason(row.source, cap.purpose_class, subject_user_id, row.participant_scope or [],
                                       capability=slug, purpose=why, memo=memo)
        if seen[key]:
            return seen[key]
    return ""


def withdraw_sources_whose_words_are_gone() -> int:
    """Sources whose words were deleted, or whose session is gone, become `withdrawn` for good."""
    gone = (BrainSource.objects.filter(state=BrainSource.OPEN)
            .filter(Q(session__isnull=True) | Q(session__content_deleted_at__isnull=False)))
    return gone.update(state=BrainSource.WITHDRAWN)


def _off_their_tasks(ids) -> None:
    from . import to_task  # noqa: PLC0415 — cycle: to_task -> findings -> actor -> lineage -> cascade

    to_task.taken_back(ids)


def withdraw(outputs) -> int:
    """Take every word out of `outputs` (a queryset) for good, and ask for none of them to be derived again. The one
    place an output is withdrawn, so no field that holds words is forgotten."""
    ids = list(outputs.values_list("pk", flat=True))
    now = timezone.now()
    RederiveRequest.objects.filter(output__in=ids, done_at__isnull=True).update(done_at=now)
    with transaction.atomic():
        n = BrainOutput.objects.filter(pk__in=ids).update(state=BrainOutput.WITHDRAWN, body={}, title="", status_why="",
                                                          judgment={}, fix_proof={}, updated_at=now)
        _off_their_tasks(ids)
    return n


@transaction.atomic
def _apply_output(out: BrainOutput, removed: list, total: int) -> str:
    for row, reason in removed:
        if row.source is not None:
            for slug in {out.capability.slug, *(x[0] for x in row.learners or [])}:
                _notify(slug, row.source, reason)
            _scrub_links(row.source)
    if len(removed) >= total:
        withdraw(BrainOutput.objects.filter(pk=out.pk))
        return "withdrawn"
    if out.state == BrainOutput.STALE:
        return "unchanged"
    # Its words came partly from what was removed and cannot be told apart: they go, the ids stay.
    BrainOutput.objects.filter(pk=out.pk).update(state=BrainOutput.STALE, body={}, title="", judgment={})
    _off_their_tasks([out.pk])
    try:
        with transaction.atomic():
            RederiveRequest.objects.get_or_create(output=out, done_at=None,
                                                  defaults={"reason": "a source was removed"})
    except IntegrityError:
        pass                                      # another sweep asked first: one open request is the point
    return "stale"


def sweep(source_ids=None) -> dict:
    """One pass. `source_ids` narrows it to outputs citing those sources (the prompt run after an act); none
    looks at everything not yet withdrawn (the tick). Returns counts."""
    done = {"withdrawn": 0, "stale": 0, "unchanged": 0, "sources": withdraw_sources_whose_words_are_gone()}
    live = (BrainOutput.objects.exclude(state=BrainOutput.WITHDRAWN).annotate(pk_text=Cast("pk", CharField()))
            .values("pk_text"))
    lineage = OutputLineage.objects.filter(output_kind=OUTPUT_KIND, output_id__in=live)
    if source_ids is not None:
        affected = set(lineage.filter(source_id__in=list(source_ids)).values_list("output_id", flat=True))
        lineage = lineage.filter(output_id__in=affected)
    by_output = defaultdict(list)
    for row in lineage.select_related("source__session"):
        by_output[row.output_id].append(row)
    outputs = {str(o.pk): o for o in BrainOutput.objects.filter(pk__in=[int(i) for i in by_output])
               .exclude(state=BrainOutput.WITHDRAWN).select_related("capability", "run")}
    seen: dict = {}
    memo: dict = {}                                # who ever agreed to what, once per sweep
    for oid, rows in by_output.items():
        out = outputs.get(oid)
        if out is None:
            continue
        subject, purpose = out.subject_user_id, lanes.purpose_of(out)
        gone = []
        for r in rows:
            if why := lineage_reason(r, out.capability, purpose, subject, seen, memo):
                gone.append((r, why))
        if gone:
            done[_apply_output(out, gone, len(rows))] += 1
    scrub_link_evidence(source_ids, memo)
    from . import lineage  # noqa: PLC0415 — cycle: lineage -> cascade

    done["artifacts"] = lineage.sweep(source_ids, memo)
    done["runs"] = scrub_runs(source_ids, memo)

    done["memory_entries"] = hcp_store.sweep(source_ids, memo)
    return done


def scrub_runs(source_ids=None, memo: dict | None = None) -> int:
    """Delete the conversation of every run that read a source now removed for its feature and subject: what
    `brain_read` served and `brain_emit` was sent sit in its messages, events and transcripts, which cannot be
    scrubbed source by source. A run that asked several learners' questions is judged by each of them. Who is in the
    source now is the scope, less anyone who joined since (`removed_reason`). Only runs whose conversation is still there are looked at, each distinct (source, feature,
    purpose, subject) once. A run whose turn is still working is left for the next sweep."""
    memo = {} if memo is None else memo
    reads = BrainRunRead.objects.filter(run__session__isnull=False, run__session__content_deleted_at__isnull=True)
    if source_ids is not None:
        reads = reads.filter(source_id__in=list(source_ids))
    rows = list(reads.values_list("run_id", "source_id", "run__capability__purpose_class",
                                  "run__capability__slug", "run__purpose", "run__subject_type", "run__subject", "run__lanes")
                .distinct())
    srcs = {s.pk: s for s in BrainSource.objects.filter(pk__in={r[1] for r in rows}).select_related("session")}
    people: dict[int, list[int]] = {}
    seen: dict = {}
    doomed: set[int] = set()
    classes = dict(BrainCapability.objects.values_list("slug", "purpose_class"))
    uses = [(run_id, source_id, c, s, p, person_id(subject_type, run_subject))
            for run_id, source_id, cls, slug, purpose, subject_type, run_subject, asked in rows
            # A lane's own learner, and the one that read for it: a rule stopping either reaches the run.
            for c, s, p in ([(cls, slug, purpose)] if not asked else
                            [(classes.get(x["learner"], cls), *by) for x in asked
                             for by in ((x["learner"], x["purpose"]), (slug, purpose))])]
    for run_id, source_id, cls, slug, purpose, subject in uses:
        if run_id in doomed:
            continue
        key = (source_id, cls, slug, purpose, subject)
        if key not in seen:
            src = srcs.get(source_id)
            if src is not None and source_id not in people:
                people[source_id] = _people(src)
            seen[key] = removed_reason(src, cls, subject, people.get(source_id, []), capability=slug,
                                       purpose=purpose, scope_is_now=True, memo=memo)
        if seen[key]:
            doomed.add(run_id)
    n = 0
    for run in BrainRun.objects.filter(pk__in=doomed).select_related("session"):
        try:
            content_deletion.delete_content(run.session, by=None)
            n += 1
        except (ValueError, content_deletion.BytesRemain):
            logger.info("brain run %s is still working; its conversation is deleted by a later sweep", run.pk)
        except Exception:  # noqa: BLE001 — one run must not stop the sweep; the next one tries again
            logger.exception("could not delete the conversation of brain run %s", run.pk)
    return n


def after_commit(source_ids=None) -> None:
    """Run the sweep when the act that removed something commits (prompt), narrowed to its sources."""
    ids = None if source_ids is None else list(source_ids)
    transaction.on_commit(lambda: sweep(ids))


def sources_of(user) -> list[int]:
    """The sources a person is in: what their revoke or class removal can have changed."""
    return list(SourceParticipant.objects.filter(user=user).values_list("source_id", flat=True))
