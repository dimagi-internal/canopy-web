"""What a brain run writes (`brain_emit`): an output that carries the lineage of what it actually read.

An output is about the run's own subject (never one it names), of a kind its feature declares, and cites the
sources it came from. Every cited source must be one THIS run read (`BrainRunRead`) and must still be eligible
now: a source cited but never read, or one whose people withdrew since, is refused whole. The lineage
(`OutputLineage`) is written from the reads, every source the run had read by then and not only the cited ones
(`write_lineage`): all of it was in the run's context, so a later removal of any of them reaches the output.
An output that names a `key` already held by an open finding of the same learner, subject and workspace is a repeat
and folds into it (`findings`); so is one that names that finding outright (`same_as`, its id), which must be an open
finding of the run's own learner, subject and workspace, or one of another learner's it was told of (`alike`), or the
emit is refused. A repeat of one dismissed within its
target's cooldown folds in too and stays dismissed; a repeat of a `done` one is a new output naming it (`recurs_of`),
unless every message it quotes is from before it was done: that is a sighting of the finished one (`findings.fold`).
A session going through findings is not the problem happening again: citing one for the finding it looks at is refused
(`reviewing`); an update or a contributor's page is no problem, and takes the newer words from any session.
A new output spends the run's budget (`budget.run_left`); at the cap it is refused. The words
are scrubbed like every learning read, keys as well as values. Emitting the same thing twice is one output.

Every piece of evidence (`body.evidence`, `{source, index, quote}`) must be a quote of a row this run read
(`grounding.check`): one that is not is refused whole, naming the item and why, so the run fixes it and emits again.
The sources evidence names are cited with the ones in `source_ids`. A finding carries its `judgment` (`judgment`)
and may name what has to change to fix it (`fix_in`, `places`).
A finding's `body.outcome_signal`, the number its fix should move, is one of a closed list, checked here
(`outcomes.check_signal`): one that is not refuses the emit whole. A new finding whose `judgment.link` is a pull request
one of its own sessions opened and merged is refused (`_shipped_there`): that session was the fix."""
from __future__ import annotations

import hashlib
import json
import re

from django.db import transaction
from django.utils import timezone

from apps.agents.models import AgentProject
from apps.attention import plain
from apps.common import redact
from apps.workspaces import services as wsvc

from . import aggregate, alike, associate, budget, facts, findings, grounding, happened, judgment, lanes, learning_reads, outcomes, places, reading, reviewing
from .eligibility import eligible
from .knowledge import project as knowledge
from .models import (
    AGGREGATE,
    BrainOutput,
    BrainRun,
    BrainRunRead,
    BrainSource,
    OutputLineage,
    SourceLink,
    SourceParticipant,
)

MAX_BODY_CHARS, MAX_SOURCES = 20_000, 50


class EmitRefusedError(ValueError):
    """The output asked for may not be written (a 422 at the route), with the reason in words."""


_PR = re.compile(r"^https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P<number>\d+)(?:[/?#]|$)")

#: The output kind of a project judge: not a `BrainOutput` but a `SourceLink` (layer 3 of `associate`).
LINK = "link"
LINK_TIERS = ("core", "adjacent", "candidate", "rejected")
#: Kinds that are one project's own: a learning group has no updates and no contributors.
ONE_PROJECTS = ("update_draft", "contributor_page")


def emit(run: BrainRun, *, kind: str, title: str, body: dict, source_ids, turn_id: str = "", key: str = "",
         same_as: int | None = None, judged: dict | None = None, fix_in: str = ""):
    """Write one output, or fold a repeat into the open one it matches (`findings`). Returns the output; `folded` on
    it says which happened. `run` is the lane it is filed in (`lanes`) when the run asks several learners' questions."""
    cap = run.capability
    reader = lanes.reader_of(run).capability
    if (learning_reads.run_refusal(cap, run.subject, run.scope) or not cap.enabled or not reader.enabled
            or run.state != BrainRun.OPEN):
        raise EmitRefusedError("this run may not emit")
    if kind not in (cap.output_kinds or []):
        raise EmitRefusedError(f"{cap.slug} emits {', '.join(cap.output_kinds) or 'nothing'}, not {kind!r}")
    if run.subject_type == "group" and kind in ONE_PROJECTS:
        raise EmitRefusedError(f"a learning group takes no {kind}: that is one project's own run's to write")
    if kind == LINK:
        return _emit_link(run, body=body, source_ids=source_ids)
    if not isinstance(body, dict) or len(json.dumps(body, default=str)) > MAX_BODY_CHARS:
        raise EmitRefusedError(f"body must be an object of at most {MAX_BODY_CHARS} characters")
    if reviewing.UNCOUNTED in body:
        raise EmitRefusedError(f"body.{reviewing.UNCOUNTED} is written when a session is taken out of a count, not by a run")
    ids = {int(i) for i in source_ids}
    aggregate_class = cap.purpose_class == AGGREGATE
    if aggregate_class and "evidence" in body:
        raise EmitRefusedError("an aggregate pattern carries no evidence: nothing from a session is quoted or cited")
    if aggregate_class and "facts" in body:
        raise EmitRefusedError("an aggregate pattern states no facts: it names no agent, repo or project")
    if aggregate_class and outcomes.FIELD in body:
        raise EmitRefusedError(f"an aggregate pattern names no {outcomes.FIELD}: it names no agent or tool")
    _still_open(run, ids | _evidence_sources(body.get("evidence")))
    if "evidence" in body:
        try:
            evidence, named = grounding.check(run, body["evidence"])
        except grounding.GroundingError as e:
            raise EmitRefusedError(f"{e}. Nothing was written: fix that piece of evidence and emit again") from e
        body, ids = {**body, "evidence": evidence}, ids | named
    ids = sorted(ids)
    if not ids or len(ids) > MAX_SOURCES:
        raise EmitRefusedError(f"cite between 1 and {MAX_SOURCES} sources")
    read = set(BrainRunRead.objects.filter(run=run, source_id__in=ids).values_list("source_id", flat=True))
    if set(ids) - read:
        raise EmitRefusedError(f"cites a source this run did not read: {sorted(set(ids) - read)}")
    if "evidence" in body:
        reading.acknowledge(run, sources=named)          # a grounded quote shows what it quotes arrived
    sources = list(BrainSource.objects.filter(pk__in=ids).select_related("session"))
    subject = run.subject_user_id
    for s in sources:
        if not eligible(s, cap, run.purpose, subject):
            raise EmitRefusedError(f"source {s.pk} is no longer open to this feature")
    workspaces = {s.session.workspace_id if s.session is not None else s.workspace_id for s in sources}
    if run.scope:
        # A run started for a workspace reads only its subtree and what it learns is that workspace's: its owners
        # and their ancestors' see it (`outputs.visible_to`).
        workspaces = {run.scope}
    elif len(workspaces) != 1:
        raise EmitRefusedError("an output cites sources of one workspace; emit one per workspace")
    if aggregate_class:
        try:
            aggregate.check(run, body, sources, title=title or "")
        except aggregate.AggregateRefusedError as e:
            raise EmitRefusedError(f"{e}. Nothing was written") from e
    scrubbed = _scrub(body)
    clean_title = redact.redact_text(title or "")[0][:300]
    clean_key = redact.redact_text((key or "").strip())[0][:200]
    workspace = workspaces.pop()
    if "facts" in body:
        try:
            knowledge.check_stated(body, workspaces={workspace} | wsvc.descendant_slugs({workspace}), sources=ids)
        except ValueError as e:
            raise EmitRefusedError(f"{e}. Nothing was written") from e
    try:
        fix_in = places.checked(fix_in, workspaces={workspace} | wsvc.descendant_slugs({workspace}), sources=ids,
                                subject=(run.subject_type, run.subject)) if not aggregate_class else ""
    except ValueError as e:
        raise EmitRefusedError(f"{e}. Nothing was written") from e
    if outcomes.FIELD in body:
        try:
            scrubbed = {**scrubbed, outcomes.FIELD: outcomes.check_signal(body[outcomes.FIELD])}
        except ValueError as e:
            raise EmitRefusedError(f"{e}. Nothing was written") from e
    fingerprint = hashlib.sha256(json.dumps([kind, clean_title, scrubbed, ids, *([lanes.name(run)] if lanes.is_lane(run) else [])], sort_keys=True,
                                            default=str).encode()).hexdigest()
    try:
        judged = judgment.stated(judged) if judged else None
        if judged and judged.get("route") == judgment.OWNER:
            plain.refuse_jargon(judged.get("question") or "")   # it is put to a person, on their Home (`attention`)
    except judgment.JudgmentError as e:
        raise EmitRefusedError(str(e)) from e
    except ValueError as e:
        raise EmitRefusedError(f"judgment.question: {e}. Nothing was written") from e
    with transaction.atomic():
        existing = BrainOutput.objects.select_for_update().filter(run=run, fingerprint=fingerprint).first()
        if existing is not None:
            if judged:                           # the same words again, with the link of the work now on it
                j = existing.judgment or {}
                # Its question is out of date and this is only that one again, about words the finding no longer has.
                same_old = (judgment.out_of_date(existing) and judgment.asked(judged) == judgment.asked(j)
                            and judgment.words(clean_title, scrubbed) != judgment.words(existing.title, existing.body))
                if same_old or judgment.restated_over(j, judged, run):
                    existing.judgment = {**j, "link": judged.get("link") or j.get("link") or ""}
                else:
                    existing.judgment = judgment.folded(judged, j)
                existing.save(update_fields=["judgment", "updated_at"])
            if fix_in and existing.fix_in != fix_in and existing.fix_in_by_id is None:
                existing.fix_in = fix_in
                existing.save(update_fields=["fix_in", "updated_at"])
                knowledge.after_commit(output_ids=[existing.pk])
            existing.folded = False
            return existing
        if same_as is not None:
            repeat = (findings.match_id(run, int(same_as), kind=kind, workspace=workspace)
                      or alike.named(run, int(same_as), workspace=workspace))
            if repeat is None or not alike.may_add(run, repeat):
                raise EmitRefusedError(f"output {same_as} is not an open (or recently dismissed) {kind} of this "
                                       "learner here, nor another learner's this run may add to: emit it as new (or with its key) instead")
        else:
            repeat = findings.match(run, kind=kind, key=clean_key, workspace=workspace)
            if repeat is not None and not alike.may_add(run, repeat):
                repeat = None                    # merged into another learner's, which may not read what this run did
        came_back_of = (findings.came_back_of(run, kind=kind, key=clean_key, workspace=workspace)
                        if repeat is None else None)
        known = repeat or came_back_of
        if known is not None and (talk := reviewing.about(known, sources, body.get("evidence"))):
            raise EmitRefusedError(f"source(s) {talk} are about finding {known.pk} (they open it, name it or were asked "
                                   "to fix it before the words you cite, or were taken out of its count), so they are not it happening again. Nothing "
                                   "was written: leave them out, and if nothing else shows it, emit nothing for it")
        if came_back_of is not None and happened.all_before(body.get("evidence"),
                                                            came_back_of.status_at or came_back_of.created_at):
            repeat = came_back_of                # read after it was done, but it happened before: it did not come back
        if repeat is not None:                   # a repeat costs no output of the budget
            out = findings.fold(repeat, run, title=clean_title, body=scrubbed, cited=ids, judged=judged, fix_in=fix_in)
            out.folded = True
            knowledge.after_commit(output_ids=[out.pk])
            return out
        if run.subject_type == "group" and len({p for s in sources for p in reading.tied_to(run, s)}) < 2:
            raise EmitRefusedError("a learning group's finding rests on two or more of its projects: cite a session of "
                                   "each, or leave it to that project's own run")
        if came_back_of is None and (judged or {}).get("link") and _shipped_there(judged["link"], sources):
            raise EmitRefusedError(f"already fixed: a session this cites opened and merged {judged['link']} itself, so "
                                   "there is nothing to hand anyone. Drop it. Only if the session shows something that "
                                   "pull request leaves broken, emit that alone, without this link")
        left = budget.run_left(run)["outputs"]
        if left <= 0:
            raise EmitRefusedError("this run's budget of outputs is spent (its target's per run or per day): "
                                   "emit nothing more and end the run")
        now = timezone.now()
        out = BrainOutput.objects.create(
            capability=cap, kind=kind, workspace_id=workspace, subject_type=run.subject_type,
            subject=run.subject, title=clean_title, body=scrubbed, turn_id=turn_id, run=run,
            fingerprint=fingerprint, key=clean_key, judgment=judged or {}, last_seen_at=now, sightings=findings.sighted([], run, now),
            recurs_of=came_back_of, fix_in=fix_in)
        write_lineage(run, out, cited=ids)
        if kind == findings.FINDING:
            facts.raised(out)
        knowledge.after_commit(output_ids=[out.pk])
    out.folded = False
    return out


def write_lineage(run: BrainRun, out: BrainOutput, *, cited) -> None:
    """`out`'s lineage: every source `run` has read so far, `cited` marking the ones it names. Each row carries the
    people whose words were in the source then (its consents). Idempotent."""
    cited = set(cited)
    read = list(BrainRunRead.objects.filter(run=run).values_list("source_id", flat=True))
    people: dict[int, set[int]] = {s: set() for s in read}
    for source, user in SourceParticipant.objects.filter(source_id__in=read, user__isnull=False).values_list(
            "source_id", "user_id"):
        people[source].add(user)
    of_out = {"output_kind": "brain.output", "output_id": str(out.pk)}
    OutputLineage.objects.bulk_create(
        [OutputLineage(**of_out, source_id=s, participant_scope=sorted(people[s]), cited=s in cited) for s in people],
        ignore_conflicts=True)
    # One already there (an earlier emit of this run, or the run it folds into) may gain a cite, and whoever joined
    # before this run read it. Someone who never agreed joined after the read, or it would have been refused: adding
    # them would take the finding away (`cascade.ever_agreed`).
    from .cascade import ever_agreed  # noqa: PLC0415 — cycle: cascade -> to_task -> findings -> emit

    memo: dict = {}
    for row in OutputLineage.objects.filter(**of_out, source_id__in=read):
        joined = people[row.source_id] - set(row.participant_scope or [])
        add_people(row, [u for u in joined if ever_agreed(u, run.capability.purpose_class, memo)])
    OutputLineage.objects.filter(**of_out, source_id__in=cited & set(read), cited=False).update(cited=True)
    if run.capability_id != out.capability_id:
        fed_by(OutputLineage.objects.filter(**of_out, source_id__in=read), [[run.capability.slug, run.purpose]])
    if lanes.is_lane(run):                       # the learner that read for it: a rule stopping that one reaches this too
        reader = lanes.reader_of(run)
        fed_by(OutputLineage.objects.filter(**of_out, source_id__in=read), [[reader.capability.slug, reader.purpose]])


def add_people(row: OutputLineage, people) -> None:
    """Whoever joined the source since: their words may be in the output now, so their choice must reach it too."""
    if more := set(people) - set(row.participant_scope or []):
        OutputLineage.objects.filter(pk=row.pk).update(participant_scope=sorted({*(row.participant_scope or []), *more}))


def fed_by(rows, learners) -> None:
    """Say on these lineage rows that `learners` (`[slug, purpose]` each) read the source for the output too."""
    for row in rows:
        more = [x for x in learners if x not in row.learners]
        if more:
            OutputLineage.objects.filter(pk=row.pk).update(learners=[*row.learners, *more])


def _shipped_there(link: str, sources) -> bool:
    """Whether `link` is a pull request one of `sources`' sessions both opened and merged (`Session.activity`; on a
    merge-queue repository, sent to the queue)."""
    m = _PR.match(link)
    if m is None:
        return False
    return any((pr.get("repo") or "").lower() == m["repo"].lower() and pr.get("number") == int(m["number"])
               and {"created", "merge"} <= set(pr.get("actions") or [])
               for s in sources if s.session is not None for pr in (s.session.activity or {}).get("prs") or [])


def _evidence_sources(evidence) -> set[int]:
    """The source ids a piece of evidence names, as given (whether they parse is grounding's to say)."""
    out: set[int] = set()
    for row in evidence if isinstance(evidence, list) else []:
        try:
            out.add(int(row.get("source")))
        except (AttributeError, TypeError, ValueError):
            continue
    return out


def _still_open(run, ids: set[int]) -> None:
    """Refuse, before any session text is looked at, an emit naming a source this run may no longer learn from:
    consent revoked, the session taken out of learning or sealed, its link to the project rejected, or moved out of
    the run's scope since it was read (`reading.eligible_for`, the same rule that decided what the run was served).
    Checked first so a refusal can never echo the words of a session that is no longer open (grounding quotes the
    message it compared against)."""
    if not ids:
        return
    open_ids = set(reading.eligible_for(run).filter(pk__in=ids).values_list("pk", flat=True))
    if closed := sorted(ids - open_ids):
        raise EmitRefusedError(f"source(s) {closed} are no longer open to this run. Nothing was written")


def _emit_link(run: BrainRun, *, body: dict, source_ids):
    """A judge's ruling: which tier one session belongs to for the run's project, with a confidence and the
    model that judged. It must be a session this run read and one still open to it, and it never overrides
    what outranks a judgment (a person's call, a dispatch): `associate.put` decides."""
    if run.subject_type != "project":
        raise EmitRefusedError("a link is a ruling about one project")
    if not isinstance(body, dict):
        raise EmitRefusedError("a link's body is an object: {tier, confidence, model, evidence}")
    ids = sorted({int(i) for i in source_ids})
    if len(ids) != 1:
        raise EmitRefusedError("a link rules on exactly one source")
    if not BrainRunRead.objects.filter(run=run, source_id=ids[0]).exists():
        raise EmitRefusedError(f"cites a source this run did not read: {ids}")
    tier, confidence, model = body.get("tier"), body.get("confidence"), str(body.get("model") or "")[:64]
    if tier not in LINK_TIERS:
        raise EmitRefusedError(f"tier must be one of {', '.join(LINK_TIERS)}")
    if not isinstance(confidence, int | float) or isinstance(confidence, bool) or not 0 <= confidence <= 1:
        raise EmitRefusedError("confidence is a number from 0 to 1")
    if not model:
        raise EmitRefusedError("name the model that judged")
    source = BrainSource.objects.select_related("session").get(pk=ids[0])
    if not eligible(source, run.capability, run.purpose):
        raise EmitRefusedError(f"source {source.pk} is no longer open to this feature")
    project = AgentProject.objects.filter(pk=run.subject, workspace_id=source.session.workspace_id).first()
    if project is None or project.is_personal:
        raise EmitRefusedError("a link rules on a workspace project of the source's own workspace")
    evidence = body.get("evidence") or []
    if not isinstance(evidence, list):
        raise EmitRefusedError("evidence is a list of short strings")
    evidence = [redact.redact_text(str(e))[0][:200] for e in evidence[:5]]
    return associate.put(source, project, how=SourceLink.JUDGED, tier=tier, evidence=evidence,
                         confidence=float(confidence), model=model)


def _scrub(value):
    """`common.redact` over a JSON value, its object KEYS too: a secret written as a key is still a secret."""
    if isinstance(value, dict):
        return {redact.redact_text(str(k))[0]: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return redact._redact_value(value)[0]
