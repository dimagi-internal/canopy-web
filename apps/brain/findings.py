"""An output's lifecycle with the people who act on it, and folding a repeat into the one already open.

`BrainOutput.state` is the cascade's (active, withdrawn, stale) and nobody sets it by hand. `status` is the people's:
`open` when made, then `accepted` (someone took it up), `dismissed` (not worth acting on) or `done` (acted on). Who may
set it (`may_set`) is someone who sees the output (`outputs.visible_to`, as the person) AND acts for its audience: a
`system` finding's workspace's owners and admins (or an ancestor's, `perms.BRAIN_MANAGE`) or a canopy admin; a
`project` output's project readers who are members of its workspace; an `individual` or `memory` output's own person.
An admin agent in its own turn (`actor.Actor`, `actor_may_set`) sets a `system` finding's where it and the person its
turn answers to manage learning, and a `project` output's where it reads the project and they manage learning there or
lead or administer the project; never an output about a person. Each change is an event in the output's workspace
naming who made it (and for an agent, its turn and its person).

A run names what an output IS with a `key` (`brain_emit`). An emit whose kind and key match an output of the same
learner, subject and workspace that is still active and open or accepted is a repeat (`match`): it folds in (`fold`),
counting `seen`, taking the newer words, adding a sighting (`sightings`) and adding this run's reads to the lineage, so a
removal of any session either run read still reaches it. A DISMISSED one takes a repeat the same way while it is within
its target's cooldown (`budget.dismiss_cooldown_days`, from when it was dismissed) and stays dismissed: the people said
it is not worth acting on, so seeing it again is a sighting, not news; after the cooldown a repeat is a new output. A
DONE one takes only a repeat that quotes nothing written since it was done (a sighting: the fixer's words and the status
stay). Any other repeat of it is a new output that names it (`recurs_of`, `came_back_of`), the finding
came back after it was acted on, which is how a learner's fixes are measured (`scorecard`). Done says a fix went out, not
that the problem stopped (`opinions.after`); a later check that finds it still happening opens it again (`reopen`). A run is shown the open
findings of its learner, subject and workspace (`open_for`, in its context) so it reuses their keys, and the ones
dismissed within the cooldown (`dismissed_for`) so it does not raise them again unless something changed; it may name
the one a finding repeats outright (`brain_emit`'s `same_as`, `match_id`).

How far a finding reaches (`breadth`): the distinct sessions and people across everything it cites, every fold
included (its cited `OutputLineage`, each row carrying the people in that session). A `system` finding seen in one
session is a `single session`, in two or more a `pattern`; a one-off is kept and labelled, never refused.

Two outputs that turn out to be one problem are merged (`merge`, by the same people who set a status): the second's
sightings and lineage move to the first, the second's status becomes `duplicate` with `merged_into` naming the first,
and a later repeat of either key folds into the first. An event in the workspace records it.

An open or accepted finding no run re-saw within the fade window of its type at its target (`budget.fade_days_for`:
friction fades in weeks, design in a quarter) is faded (`faded`): a computed state, nothing is deleted. It is not shown to runs as an existing finding, the page lists it below the fresh
ones, a repeat that folds into it makes it fresh again, and setting its status to open or accepted keeps it (`set_status`
moves its `last_seen_at` to now).

Of a project's update drafts only the newest is current (`current`, read by every list and count): a newer one replaces
the open ones before it, worked out when read. A replaced one keeps its status, words and sources and is read by its id."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging

from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Q, When
from django.db.models.functions import Coalesce, Least
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.agents.models import Agent, AgentProject
from apps.agents.services.projects import may_read_project, project_read_q
from apps.canopy_sessions import close_policy
from apps.common import redact
from apps.events import services as events
from apps.workspaces import services as wsvc

from . import actor as actor_mod
from . import alike, budget, concerns, evidence, facts, groups, judgment, lanes, outcomes, outputs
from .knowledge import project as knowledge
from .models import ABOUT_A_PERSON, CANOPY_WIDE, PROJECT, SYSTEM, BrainOutput, BrainRun, BrainRunRead, BrainTarget, OutputLineage

logger = logging.getLogger(__name__)

#: The output kind a finding is (`BrainOutput.kind`): the one the status, fading and the scorecard are about.
FINDING = "finding"
#: The output kind that is a project's status update, not posted yet. Each run may write one, and only the newest stands.
UPDATE_DRAFT = "update_draft"
OPEN, ACCEPTED, DISMISSED, DONE = "open", "accepted", "dismissed", "done"
STATUSES = (OPEN, ACCEPTED, DISMISSED, DONE)
#: Set only by `merge`, never through `set_status`.
DUPLICATE = "duplicate"
#: A repeat folds only into one still being worked on.
FOLDS_INTO = (OPEN, ACCEPTED)
#: How many open findings a run's context names at most (most recently seen first); `open_findings_total` counts all.
MAX_OPEN_IN_CONTEXT = 40
#: How many recently dismissed findings a run's context names at most (most recently dismissed first).
MAX_DISMISSED_IN_CONTEXT = 20
#: How many sightings an output keeps (the newest).
SIGHTINGS_KEPT = 200
#: How a `system` finding's breadth reads (`breadth_label`).
SINGLE_SESSION, PATTERN = "single session", "pattern"


def _ours(run: BrainRun, workspace: str | None):
    qs = BrainOutput.objects.filter(capability_id=run.capability_id, subject_type=run.subject_type,
                                    subject=run.subject, state=BrainOutput.ACTIVE)
    return qs.filter(workspace_id=workspace) if workspace else qs


def current(outs):
    """`outs` (a queryset) without the update drafts a newer one replaced: what every list and count reads. Never who may
    read one, which is `outputs.visible_to` alone: a replaced draft is still read by its id.

    An OPEN draft is replaced by a newer one of its learner, workspace and subject, which are what decide who reads it, so
    whoever could read the one reads the other. Newer is by what it covers: when a run last wrote it, and for one that was
    dismissed or done, no later than that. A newer one replaces whatever became of it, so letting it go or posting it does
    not bring the older ones back; but one taken back by a removal (`cascade`) that nobody had decided on replaces nothing
    any more, and one merged into another (`duplicate`) stands for that one."""
    seen = Coalesce("last_seen_at", "created_at")
    covers = Case(When(status__in=(DISMISSED, DONE), status_at__isnull=False, then=Least(seen, "status_at")), default=seen)
    drafts = BrainOutput.objects.filter(kind=UPDATE_DRAFT).alias(covers=covers)
    newer = (drafts.filter(Q(state=BrainOutput.ACTIVE) | Q(status__in=(DISMISSED, DONE))).exclude(status=DUPLICATE)
             .filter(capability=OuterRef("capability"), workspace=OuterRef("workspace"),
                     subject_type=OuterRef("subject_type"), subject=OuterRef("subject"))
             .filter(Q(covers__gt=OuterRef("covers")) | Q(covers=OuterRef("covers"), pk__gt=OuterRef("pk"))))
    return outs.exclude(pk__in=drafts.filter(Exists(newer), status=OPEN).values("pk"))


def _cooldown_since(run: BrainRun, now=None):
    """The oldest dismissal that still takes repeats in, for `run`'s target."""
    return (now or timezone.now()) - dt.timedelta(days=budget.dismiss_cooldown_days(
        run.target if run.target_id else None))


def dismissed_at(out: BrainOutput):
    return out.status_at or out.created_at


def _takes_repeat(out: BrainOutput, since) -> bool:
    """Whether a repeat folds into `out`: open or accepted, or dismissed since `since` (the cooldown)."""
    if out.state != BrainOutput.ACTIVE:
        return False
    return out.status in FOLDS_INTO or (out.status == DISMISSED and dismissed_at(out) is not None
                                        and dismissed_at(out) >= since)


def _resolve(out: BrainOutput | None, since=None) -> BrainOutput | None:
    """A duplicate stands for what it was merged into (followed a few steps); None if that takes no repeat."""
    for _ in range(5):
        if out is None or out.status != DUPLICATE:
            break
        out = out.merged_into
    if out is None or not _takes_repeat(out, since if since is not None else timezone.now()):
        return None
    return out


def match(run: BrainRun, *, kind: str, key: str, workspace: str) -> BrainOutput | None:
    """The output a repeat of (`kind`, `key`) folds into, or None: an open one with that key, else one dismissed
    within the cooldown, else the one a duplicate with that key was merged into."""
    if not key:
        return None
    since = _cooldown_since(run)
    rows = _ours(run, workspace).filter(kind=kind, key=key)
    found = rows.filter(status__in=FOLDS_INTO).order_by("-pk").first()
    if found is None:
        found = (rows.filter(status=DISMISSED).filter(Q(status_at__gte=since)
                                                      | Q(status_at__isnull=True, created_at__gte=since))
                 .order_by("-pk").first())
    if found is None:
        found = _resolve(rows.filter(status=DUPLICATE).select_related("merged_into").order_by("-pk").first(), since)
    return found


def match_id(run: BrainRun, output_id: int, *, kind: str, workspace: str) -> BrainOutput | None:
    """The output a run names as the one its finding repeats (`same_as`): one of its learner, subject and workspace
    and kind, still open or accepted or dismissed within the cooldown (a duplicate stands for what it was merged
    into). None if it is not."""
    out = _ours(run, workspace).filter(pk=output_id, kind=kind).select_related("merged_into").first()
    return _resolve(out, _cooldown_since(run))


def came_back_of(run: BrainRun, *, kind: str, key: str, workspace: str) -> BrainOutput | None:
    """The `done` finding a new output of (`kind`, `key`) is a repeat of, the latest done, or None."""
    if not key:
        return None
    return (_ours(run, workspace).filter(kind=kind, key=key, status=DONE)
            .order_by(F("status_at").desc(nulls_last=True), "-pk").first())


def sighted(sightings, run: BrainRun | None, at=None) -> list[dict]:
    """`sightings` with one more: when, and by which run; the newest `SIGHTINGS_KEPT`."""
    rows = [s for s in (sightings if isinstance(sightings, list) else []) if isinstance(s, dict)]
    rows.append({"at": (at or timezone.now()).isoformat(), "run": getattr(run, "pk", None)})
    return rows[-SIGHTINGS_KEPT:]


def sighting_times(out: BrainOutput) -> list[str]:
    """When `out` was seen, oldest first: its sightings, or (one made before they were kept) when it was made and when
    it was last seen."""
    got = sorted(str(s["at"]) for s in (out.sightings or []) if isinstance(s, dict) and s.get("at"))
    if got:
        return got
    first = out.created_at.isoformat() if out.created_at else ""
    last = out.last_seen_at.isoformat() if out.last_seen_at else ""
    return [t for t in dict.fromkeys([first, last]) if t]


def faded(out: BrainOutput, days: int, now=None) -> bool:
    """An open or accepted finding no run re-saw in `days`."""
    if out.state != BrainOutput.ACTIVE or out.status not in FOLDS_INTO:
        return False
    seen = out.last_seen_at or out.created_at
    return seen is not None and seen < (now or timezone.now()) - dt.timedelta(days=days)


def _placed(out: BrainOutput, memo: dict) -> tuple[BrainTarget | None, dict[str, int]]:
    """(the target `out` belongs to, its fade windows): its run's target, else its learner's in its workspace (a
    workspace target), else None."""
    key = ("target", out.capability_id, out.workspace_id, getattr(out.run, "target_id", None) if out.run_id else None)
    if key not in memo:
        target = None
        if key[3] is not None:
            target = BrainTarget.objects.filter(pk=key[3]).first()
        if target is None:
            target = BrainTarget.objects.filter(
                capability_id=out.capability_id, workspace_id=out.workspace_id, project__isnull=True,
                group__isnull=True, person__isnull=True, agent__isnull=True).first()
        memo[key] = (target, budget.fade_windows(target))
    return memo[key]


def fade_days_of(out: BrainOutput, memo: dict | None = None) -> int:
    """The fade window of `out`: the window of its type (`budget.fade_days_for`) at its target (`_placed`)."""
    target, windows = _placed(out, {} if memo is None else memo)
    return budget.fade_days_for(target, out.body, windows)


def _fresh(rows, target, now=None):
    """The rows (`values` of open findings) not faded at `target`, by the window of each one's type."""
    now, windows = now or timezone.now(), budget.fade_windows(target)
    return [r for r in rows if (r["last_seen_at"] or r["created_at"])
            >= now - dt.timedelta(days=budget.fade_days_for(target, r["body"], windows))]


def open_for(run: BrainRun, *, workspace: str | None, limit: int = MAX_OPEN_IN_CONTEXT) -> tuple[int, list[dict]]:
    """The open and accepted findings of this run's learner, subject and workspace that have not faded (by the window
    of each one's type), most recently seen first: how many, and the first `limit` by id, key, title and sightings.
    What the run is told, so it reuses a key for the same problem."""
    target = run.target if run.target_id else None
    since = timezone.now() - dt.timedelta(days=budget.longest_fade(target))
    qs = (current(_ours(run, workspace)).filter(status__in=FOLDS_INTO)
          .filter(Q(last_seen_at__gte=since) | Q(last_seen_at__isnull=True, created_at__gte=since)))
    rows = _fresh(qs.order_by(F("last_seen_at").desc(nulls_last=True), "-pk").values(
        "pk", "kind", "key", "title", "seen", "last_seen_at", "created_at", "body", "status_why", "judgment"), target)
    return len(rows), [{"id": r["pk"], "kind": r["kind"], "key": r["key"], "title": r["title"], "seen": r["seen"], "why": r["status_why"],
                        "asks": judgment.asked(r["judgment"]),
                        "question_out_of_date": judgment.older(r["judgment"], r["title"], r["body"]),
                        "last_seen_at": (r["last_seen_at"] or r["created_at"]).isoformat()} for r in rows[:limit]]


def dismissed_for(run: BrainRun, *, workspace: str | None, limit: int | None = None) -> tuple[int, list[dict]]:
    """The findings of this run's learner, subject and workspace dismissed within the cooldown, with a key, most
    recently dismissed first: how many, and the first `limit` by id, key and title. What the run is told not to raise
    again unless something changed (a repeat folds into the dismissed one and stays dismissed)."""
    since, limit = _cooldown_since(run), MAX_DISMISSED_IN_CONTEXT if limit is None else limit
    qs = (_ours(run, workspace).filter(status=DISMISSED).exclude(key="")
          .filter(Q(status_at__gte=since) | Q(status_at__isnull=True, created_at__gte=since)))
    rows = qs.order_by(F("status_at").desc(nulls_last=True), "-pk").values(
        "pk", "kind", "key", "title", "status_why", "status_at", "created_at")[:limit]
    return qs.count(), [{"id": r["pk"], "kind": r["kind"], "key": r["key"], "title": r["title"], "why": r["status_why"],
                         "dismissed_at": (r["status_at"] or r["created_at"]).isoformat()} for r in rows]


def breadth(rows) -> dict[int, dict]:
    """Each output's reach across everything it cites, every fold included: distinct sessions and distinct people
    (the people in each cited session when it was cited, `OutputLineage.participant_scope`). One read for a page."""
    out: dict[int, dict] = {o.pk: {"sources": set(), "people": set()} for o in rows}
    for oid, src, people in (OutputLineage.objects.filter(output_kind="brain.output", cited=True,
                                                          output_id__in=[str(o.pk) for o in rows])
                             .values_list("output_id", "source_id", "participant_scope")):
        got = out.get(int(oid))
        if got is not None:
            got["sources"].add(src)
            got["people"].update(p for p in (people or []) if isinstance(p, int))
    return {k: {"sessions": len(v["sources"]), "people": len(v["people"])} for k, v in out.items()}


def breadth_label(out: BrainOutput, sessions: int) -> str:
    """A `system` finding's breadth in a word: `single session` or `pattern` (two or more); "" for any other."""
    if out.capability.purpose_class != SYSTEM:
        return ""
    return PATTERN if sessions >= 2 else SINGLE_SESSION


def fold(out: BrainOutput, run: BrainRun, *, title: str, body: dict, cited, judged: dict | None = None,
         fix_in: str = "") -> BrainOutput:
    """Take a repeat into `out`: one more sighting, the newer words, and lineage to what this run read. Its status is
    left as it is (a dismissed one stays dismissed), and so is a prediction still waiting to be marked. The run that
    saw it last sending a new `link` only adds the link: no sighting, and the words stay. A `done` one keeps its words
    and judgment whoever sends the repeat, and takes only the link and, from another run, the sighting; so does one about another subject (the
    workspace's, which took in this run's agent's) and one of another learner's (`alike`): a run rewrites only its own.
    What it says it concerns only grows. Where its fix belongs is the newest run's word, until a person or an agent
    acting for its audience says it (`places.put`)."""
    from . import reviewing  # noqa: PLC0415 — cycle: reviewing -> findings
    from .emit import write_lineage  # noqa: PLC0415 — cycle: emit -> findings

    with transaction.atomic():
        locked = BrainOutput.objects.select_for_update().get(pk=out.pk)
        if locked.state != BrainOutput.ACTIVE:
            return locked                                        # withdrawn meanwhile: nothing to fold into
        last = locked.sightings[-1] if locked.sightings else {}
        link = (judged or {}).get("link")
        finished = (locked.status == DONE or locked.capability_id != run.capability_id
                    or (locked.subject_type, locked.subject) != (run.subject_type, run.subject))
        own_link = (bool(link) or finished) and last.get("run") == run.pk
        was = judgment.words(locked.title, locked.body)
        # ... nor does a run undo a restatement by sending again the judgment that replaced: the words said since stay too
        kept = finished or judgment.restated_over(locked.judgment, judged, run)
        if not own_link:
            # this run saying it again with the link of its own fix is not another sighting
            locked.seen += 1
            locked.last_seen_at = timezone.now()
            locked.sightings = sighted(locked.sightings, run, locked.last_seen_at)
        if not kept and not (own_link and link != (locked.judgment or {}).get("link")):
            # ... and a link that is new adds only itself: the finding keeps the words it has, however short the repeat
            if "merged_from" in (locked.body or {}) and isinstance(body, dict) and "merged_from" not in body:
                body = {**body, "merged_from": locked.body["merged_from"]}
            if notes := [n for n in reviewing.notes(locked.body) if n["source"] not in cited]:
                body = {**body, reviewing.UNCOUNTED: notes}
            if concerned := concerns.together(body, locked.body):
                body = {**body, "facts": concerned}
            locked.title, locked.body = title or locked.title, body
        elif kept and any(n["source"] in cited for n in reviewing.notes(locked.body)):
            # a session taken out of its count that is cited again counts again: its note goes, the words stay
            rest = [n for n in reviewing.notes(locked.body) if n["source"] not in cited]
            locked.body = {k: v for k, v in locked.body.items() if k != reviewing.UNCOUNTED} | (
                {reviewing.UNCOUNTED: rest} if rest else {})
        if kept and link:
            locked.judgment = {**(locked.judgment or {}), "link": link}
        elif judged and not kept:
            locked.judgment = judgment.folded(judged, locked.judgment)
        elif not kept:
            locked.judgment = judgment.repeated(locked.judgment, was)
        if fix_in and locked.fix_in_by_id is None and (not finished or not locked.fix_in) and locked.status != DONE:
            locked.fix_in = fix_in
        locked.save(update_fields=["judgment", "seen", "last_seen_at", "sightings", "title", "body", "fix_in", "updated_at"])
        write_lineage(run, locked, cited=cited)
    return locked


def add_link(run: BrainRun, output_id: int, link: str) -> BrainOutput | None:
    """Put `link`, the work on it, on a finding `run` itself was the last to see: what `fold` does with a repeat that
    brings only a link, by id alone, so a run whose client compacted its conversation needs neither its words nor its
    sources. One marked done since is still that finding. Nothing else of it changes. None when it is not one of those."""
    from .emit import write_lineage  # noqa: PLC0415 — cycle: emit -> findings

    with transaction.atomic():
        found = (match_id(run, output_id, kind=FINDING, workspace=run.scope or None)
                 or _ours(run, run.scope or None).filter(pk=output_id, kind=FINDING, status=DONE).first()
                 # the workspace's finding this run's own repeat went into (`_may_be_one`): `last` below proves it
                 or BrainOutput.objects.filter(pk=output_id, kind=FINDING, capability_id=run.capability_id,
                                               subject_type="system", workspace_id=run.scope).first())
        out = BrainOutput.objects.select_for_update().get(pk=found.pk) if found is not None else None
        last = out.sightings[-1] if out is not None and out.sightings else {}
        if out is None or out.state != BrainOutput.ACTIVE or last.get("run") != run.pk:
            return None
        out.judgment = {**(out.judgment or {}), "link": redact.redact_text(link)[0]}
        out.save(update_fields=["judgment", "updated_at"])
        write_lineage(run, out, cited=())
    knowledge.after_commit(output_ids=[out.pk])
    return out


def may_set(user, out: BrainOutput) -> bool:
    """May `user` (as themselves) change `out`'s status: they see it and act for its audience."""
    if not getattr(user, "is_authenticated", False) or out.state != BrainOutput.ACTIVE:
        return False

    if not outputs.visible_to(user, as_person=True).filter(pk=out.pk).exists():
        return False
    return acts_for(user, out)


def actor_may_set(actor, out: BrainOutput) -> bool:
    """`may_set` for a management `actor.Actor`: the person as `may_set`; an admin agent only for a `system` or
    `project` output, by the management rule."""
    if not actor.is_agent:
        return may_set(actor.user, out)
    if out.state != BrainOutput.ACTIVE:
        return False
    cls = out.capability.purpose_class
    if cls in CANOPY_WIDE:
        return actor.may_manage(out.workspace_id)
    if cls == PROJECT:
        from .api_manage import may_manage_target  # noqa: PLC0415 — cycle: api_manage -> api_admin -> findings

        if out.subject_type == "group":
            from .api_manage import manages_group  # noqa: PLC0415 — cycle, as below

            group = groups.readable(actor.user).filter(pk=out.subject_group_id).first()
            return group is not None and acts_for(actor.user, out) and (
                actor.may_manage(out.workspace_id) or manages_group(actor, group))
        pk = out.subject_project_id
        project = AgentProject.objects.filter(project_read_q(actor.user), pk=pk).first() if pk is not None else None
        return (project is not None and acts_for(actor.user, out)
                and may_manage_target(actor, out.workspace_id, project))
    return False


def acts_for(user, out: BrainOutput, memo: dict | None = None) -> bool:
    """`may_set` for an output already known to be visible to `user` as the person (a list's rows): whether they act
    for its audience. `memo` keeps the per-workspace and per-project answers across a page."""
    memo = {} if memo is None else memo
    cls = out.capability.purpose_class
    if cls in CANOPY_WIDE:
        key = ("manage", out.workspace_id)
        if key not in memo:
            memo[key] = actor_mod.may_manage(user, out.workspace_id)
        return memo[key]
    if cls == PROJECT:
        key = (out.subject_type, out.workspace_id, out.subject)
        if key not in memo and out.subject_type == "group":
            memo[key] = (wsvc.is_member(user, out.workspace_id)
                         and groups.readable(user).filter(pk=out.subject_group_id).exists())
        elif key not in memo:
            pk = out.subject_project_id
            project = AgentProject.objects.filter(pk=pk).first() if pk is not None else None
            memo[key] = (project is not None and wsvc.is_member(user, out.workspace_id)
                         and may_read_project(user, project))
        return memo[key]
    if cls in ABOUT_A_PERSON:
        return out.subject == str(user.pk)
    return False


def _locked(out: BrainOutput) -> BrainOutput:
    """`out` as it is now, held until the transaction ends: a write computed from a row read earlier would put back
    words a removal took out since, or lose a sighting or a reference added since. ValueError once it was removed."""
    row = BrainOutput.objects.select_for_update().get(pk=out.pk)
    if row.state == BrainOutput.WITHDRAWN:
        raise ValueError(f"output {out.pk} was withdrawn: a session it came from was removed")
    return row


#: Where `set_status` keeps the fixer's one line on a finding's body.
WORTH_KNOWING = "worth_knowing"
#: Where it keeps, on `fix_proof` (which no run writes), the reason that stood before a finding was set done: often the
#: only record of a person's yes.
REASON_BEFORE = "reason_before"
#: Where it keeps, on `fix_proof` too, why a fix did not hold: `{"why", "at"}` of its last reopening that
#: said so. A later reason or a later fix never writes over it, so the next fixer reads what an earlier fix missed (`reopened_why`).
#: `untold` is when it was set back after that with no reason: a person's next words are then the reason, an agent's are not.
REOPENED = "reopened"
#: The work kind of a session asked to fix a finding (`fix_done`, which reads this module).
FIX_WORK = "brain_finding"
#: The metadata key naming the finding a conversation was opened about (`fixes.start`), to fix, check or talk about.
ASKED_ABOUT = "brain_fix"


def _with_signal(out: BrainOutput, signal: str) -> dict:
    """The update that names `signal` (`outcomes.check_signal`, already checked) as `out`'s outcome signal, or {} when
    it names that one already."""
    if not signal or (out.body or {}).get(outcomes.FIELD) == signal:
        return {}
    return {"body": {**(out.body if isinstance(out.body, dict) else {}), outcomes.FIELD: signal}}


def set_status(out: BrainOutput, status: str, *, by, acting: dict | None = None, refs: list[dict] | None = None,
               initiative: str | None = None, signal: str = "", worth_knowing: str = "",
               why: str = "", proof: dict | None = None) -> BrainOutput:
    """Set `out`'s status as `by`; `acting` (`Actor.record`) names an agent, its turn and its person in the event.
    `refs` (`evidence.normalize`) are what fixed it, added to the ones it has, and `signal` (`outcomes.check_signal`)
    the number that should move, put on its body, only with `done`; so is `proof` (`proof.check`), how it stops the problem; `initiative` (`facts.initiative_of`) is how the
    change was started, on its decided and done facts. A done finding set back to open or accepted is reopened
    (`facts.reopened`): the people saying a fix did not do it. `worth_knowing` is the fixer's one line for the people who
    read it, put on its body (`WORTH_KNOWING`); a new one replaces it, on a finding
    already done too. `why` is the reason in the person's words (`status_why`): the next status replaces it (what `done` replaces
    is kept beside the proof, `REASON_BEFORE`), and given with the status it already has it only adds the reason. Any call says somebody looked
    (`checked_at`, `recheck`), so an open finding set open again is one found still true."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    if (refs or signal or worth_knowing or proof) and status != DONE:
        raise ValueError("references to what fixed it, `how`, `checked`, its outcome signal and `worth_knowing` go with `done`")
    with transaction.atomic():
        row = _locked(out)
        if row.status == DUPLICATE:
            raise ValueError(f"output {out.pk} was merged into {row.merged_into_id}; set that one's status")
        # An update draft is not kept: that would make it the newest (`current`) with no newer words in it.
        keep = status in FOLDS_INTO and row.kind != UPDATE_DRAFT and faded(row, fade_days_of(row))
        was, now = row.status, timezone.now()
        said = {} if acting else {"person_said_at": now}       # `acting` names an agent
        same = status == was and not keep
        if same:
            body = row.body if isinstance(row.body, dict) else {}
            before = {k: v for k, v in (row.fix_proof or {}).items() if k in (REASON_BEFORE, REOPENED)}
            kept = (row.fix_proof or {}).get(REOPENED) or {}
            if why and not acting and kept.get("untold") and row.status in FOLDS_INTO:
                before[REOPENED] = {"why": why, "at": kept["untold"]}
            told = before.get(REOPENED) != (row.fix_proof or {}).get(REOPENED)
            noted = bool(worth_knowing) and body.get(WORTH_KNOWING) != worth_knowing
            BrainOutput.objects.filter(pk=out.pk).update(
                checked_at=now, **said, **({"status_why": why} if why else {}), **({"fix_proof": {**before, **proof}} if proof
                   else {"fix_proof": {**(row.fix_proof or {}), **before}} if told else {}),
                **({"body": {**body, WORTH_KNOWING: worth_knowing}} if noted else {}))
        if not same:
            why = why or (row.status_why if status == was else "")     # a faded one kept: the reason still stands
            extra = {"fix_refs": evidence.merged(row.fix_refs, refs)} if refs else {}
            extra |= _with_signal(row, signal)
            failed = (row.fix_proof or {}).get(REOPENED)
            if was == DONE and status in FOLDS_INTO:            # an Undo gives no reason, and takes none away
                failed = {"why": why, "at": now.isoformat()} if why else {**(failed or {}), "untold": now.isoformat()}
                extra["fix_proof"] = {**(row.fix_proof or {}), REOPENED: failed}
            if status == DONE:
                # an earlier fix's proof says nothing of this one; why it failed does
                extra["fix_proof"] = {**(proof or {}), **({REOPENED: failed} if (failed or {}).get("why") else {})}
                if row.status_why and row.status_why != why:
                    extra["fix_proof"] = {**extra["fix_proof"], REASON_BEFORE: row.status_why}
            if worth_knowing:
                body = extra.get("body") or (row.body if isinstance(row.body, dict) else {})
                extra["body"] = {**body, WORTH_KNOWING: worth_knowing}
            BrainOutput.objects.filter(pk=out.pk).update(status=status, status_at=now, status_by=by, status_why=why,
                                                         checked_at=now, **said,
                                                         **({"last_seen_at": now} if keep else {}), **extra)
    if same:
        out.refresh_from_db()
    if same and noted:
        _record(out, was, by, acting or {}, kind="output.noted",
                summary=f"{out.capability.slug} output {out.pk}: its note to readers changed")
        knowledge.after_commit(output_ids=[out.pk])
    if same and not (why or refs or signal or noted):
        _record(out, was, by, acting or {}, kind="output.checked",
                summary=f"{out.capability.slug} output {out.pk}: checked, still {was}")
    if same and why:
        _record(out, was, by, {**(acting or {}), "why": True}, summary=f"{out.capability.slug} output {out.pk}: a reason given")
        knowledge.after_commit(output_ids=[out.pk])
    if same:
        return add_refs(out, refs or [], by=by, acting=acting, initiative=initiative,
                        signal=signal) if refs or signal else out
    out.refresh_from_db()
    _record(out, was, by, {**(acting or {}), **({"initiative": initiative} if initiative else {}),
                           **({"refs": len(refs)} if refs else {}),
                           **({"signal": signal} if signal else {})})
    if was == OPEN and status != OPEN:
        facts.decided(out, by=by, initiative=initiative)
    if status == DONE and was != DONE:
        facts.done(out, by=by, initiative=initiative)
    if was == DONE and status in FOLDS_INTO:
        facts.reopened(out, by=by, was=was, initiative=initiative)
    knowledge.after_commit(output_ids=[out.pk])
    if status == DONE:
        close_policy.work_changed(FIX_WORK, str(out.pk))
    return out


def reopened_why(out: BrainOutput) -> str:
    """Why a fix of `out` did not hold, as whoever set it back last said it; "" when nobody ever said."""
    return str(((out.fix_proof or {}).get(REOPENED) or {}).get("why") or "")


def reopen(out: BrainOutput, run: BrainRun, *, why: str) -> BrainOutput:
    """Open `out` again when a check by `run` found its problem still there after its fix was in place; `out` as it is
    when it is not done or was done too recently to tell (`opinions.missed_since`). What fixed it stays on it, so the
    next fix is a different one (`opinions.tried`). The check saw it, so it is as fresh as a finding a run just re-saw:
    by its last session alone an old fix that failed would open already faded, and nobody would work it."""
    from . import opinions  # noqa: PLC0415 — cycle: opinions -> findings

    if out.status != DONE or not opinions.missed_since(out, out.status_at or out.created_at):
        return out
    agent = run.session.agent if run.session_id else None
    out = set_status(out, OPEN, by=getattr(agent, "user", None), acting={"run": run.pk}, initiative=facts.UNPROMPTED,
                     why=f"A later check found it still happening: {why}")
    BrainOutput.objects.filter(pk=out.pk).update(last_seen_at=timezone.now())
    out.refresh_from_db()
    return out


def add_refs(out: BrainOutput, refs: list[dict], *, by, acting: dict | None = None,
             initiative: str | None = None, signal: str = "") -> BrainOutput:
    """Add references to what fixed `out`, a finding already done (`evidence`): only new ones, none taken away; and
    name its outcome signal (`signal`, `outcomes.check_signal`) if given."""
    with transaction.atomic():
        row = _locked(out)
        if row.status != DONE:
            raise ValueError("references are added to a finding that is done; mark it done with them instead")
        have = list(row.fix_refs or [])
        rows = evidence.merged(have, refs)
        extra = _with_signal(row, signal)
        if rows == have and not extra:
            return out
        BrainOutput.objects.filter(pk=out.pk).update(fix_refs=rows, **extra)
    out.refresh_from_db()
    _record(out, out.status, by, {**(acting or {}), "refs": len(rows) - len(have),
                                  **({"signal": signal} if extra else {})}, kind="output.refs",
            summary=f"{out.capability.slug} output {out.pk}: {len(rows) - len(have)} reference(s) to its fix added"
            + (", its outcome signal named" if extra else ""))
    facts.evidenced(out, by=by, initiative=initiative)
    knowledge.after_commit(output_ids=[out.pk])
    return out


def _record(out: BrainOutput, was: str, by, acting: dict, *, kind: str = "output.status", summary: str = "") -> None:
    try:
        events.record([{"source": "brain.output", "kind": kind,
                        "summary": summary or f"{out.capability.slug} output {out.pk}: {was} -> {out.status}",
                        "payload": {"output": out.pk, "from": was, "to": out.status, "by_id": getattr(by, "pk", None),
                                    **acting}}],
                      workspace=out.workspace)
    except Exception:  # noqa: BLE001 — a log line never fails the act
        logger.exception("could not record the status change of output %s", out.pk)


def record_restated(out: BrainOutput, was: dict, *, by, acting: dict | None, fields: list[str], titled: bool) -> None:
    """The log line of a restatement (`judgment.restate`): which words changed and how the judgment moved, never them."""
    def short(j: dict) -> dict:
        return {k: j.get(k) for k in ("confidence", "stakes", "route")}

    _record(out, out.status, by, {**(acting or {}), "fields": fields, "title": titled, "judgment_from": short(was),
                                  "judgment_to": short(out.judgment)},
            kind="output.restated", summary=f"{out.capability.slug} output {out.pk} restated")


def record_moved(out: BrainOutput, was: str, *, by, acting: dict | None, why: str) -> None:
    """The log line of saying where its fix belongs (`places.put`)."""
    _record(out, out.status, by, {**(acting or {}), "fix_in_from": was, "fix_in_to": out.fix_in, "why": why},
            kind="output.moved", summary=f"{out.capability.slug} output {out.pk}: its fix belongs in {out.fix_in or 'nowhere else'}")


class MergeRefusedError(ValueError):
    """These two outputs cannot be merged (a 422 at the route), with why."""


def _may_be_one(keep: BrainOutput, dup: BrainOutput) -> bool:
    """Whether `dup` can be folded into `keep`: one learner, one workspace, and one subject. Or a system learner's
    finding about one agent into its finding about the workspace, never the other way or between two agents: the same
    people read and set both (`outputs.visible_to`, `actor_may_set`: class, learner and workspace, never the subject),
    and a run about the workspace can read every session the agent's came from. A person's, project's or group's
    finding is read by its subject, so it never crosses that; two project learners' findings about ONE subject have the
    same readers and may be one (`alike.same_readers`)."""
    if keep.capability_id != dup.capability_id:
        return alike.same_readers(keep, dup)
    if keep.workspace_id != dup.workspace_id:
        return False
    return ((keep.subject_type, keep.subject) == (dup.subject_type, dup.subject)
            or (keep.capability.purpose_class == SYSTEM and (keep.subject_type, dup.subject_type) == ("system", "agent")))


def _subject_fact(out: BrainOutput) -> list[dict]:
    """That a finding folded into one about something wider is still about its agent."""
    agent = Agent.objects.filter(pk=out.subject_agent_id).first() if out.subject_agent_id is not None else None
    return [{"predicate": "about", "object": f"agent:{agent.slug}"}] if agent is not None else []


def merge(keep: BrainOutput, dup: BrainOutput, *, by, acting: dict | None = None,
          initiative: str | None = None) -> BrainOutput:
    """Fold `dup` into `keep` as the same problem: `keep` takes its sightings (`seen` adds up, `last_seen_at` the later),
    its lineage (so a removal of a session either came from still reaches `keep`) and a note of it in its body
    (`merged_from`), and its question when `keep`'s own is out of date; `dup` becomes `duplicate`, `merged_into` `keep`, and a repeat of its key folds into `keep`. The
    caller has checked `by` may set both (`may_set` / `actor_may_set`)."""
    if keep.pk == dup.pk:
        raise MergeRefusedError("an output is not merged into itself")
    if not _may_be_one(keep, dup):
        raise MergeRefusedError("only outputs of the same learner, workspace and subject merge, or two project learners' "
                                "about one subject, or a system learner's finding about one agent into its finding "
                                "about the workspace")
    from . import reviewing  # noqa: PLC0415 — cycle: reviewing -> findings
    from .cascade import removed_reason  # noqa: PLC0415 — cycle: cascade -> to_task -> findings
    from .eligibility import eligible  # noqa: PLC0415 — with the two above
    from .emit import add_people, fed_by  # noqa: PLC0415 — cycle: emit -> findings

    with transaction.atomic():
        a = BrainOutput.objects.select_for_update().get(pk=keep.pk)
        b = BrainOutput.objects.select_for_update().get(pk=dup.pk)
        for o in (a, b):
            if o.state != BrainOutput.ACTIVE or o.status == DUPLICATE:
                raise MergeRefusedError(f"output {o.pk} is not one to merge (withdrawn, stale or merged already)")
        took = {"by_itself": by is None, "status": b.status, "seen": b.seen, "cited": []}
        crosses, purpose = a.capability_id != b.capability_id, lanes.purpose_of(a)
        for row in OutputLineage.objects.filter(output_kind="brain.output", output_id=str(b.pk)).select_related(
                "source__session"):
            # Both: who was in it when it was read, and who answers for it now (an unattended one has only its owner).
            if crosses and (not eligible(row.source, a.capability, purpose) or removed_reason(
                    row.source, a.capability.purpose_class, None, row.participant_scope or [],
                    capability=a.capability.slug, purpose=purpose)):
                raise MergeRefusedError(f"output {b.pk} rests on a session that {a.capability.name} may not learn from")
            got, made = OutputLineage.objects.get_or_create(
                output_kind="brain.output", output_id=str(a.pk), source_id=row.source_id,
                defaults={"participant_scope": row.participant_scope, "cited": row.cited})
            if row.cited and (made or not got.cited):
                took["cited"].append(row.source_id)
            if not made and row.cited and not got.cited:
                OutputLineage.objects.filter(pk=got.pk).update(cited=True)
            add_people(got, row.participant_scope or [])
            own = [[b.capability.slug, lanes.purpose_of(b)]] if crosses else []
            fed_by([got], [*own, *(x for x in row.learners if x[0] != a.capability.slug)])
        body = dict(a.body or {})
        note = {"id": b.pk, "key": b.key, "title": b.title, "seen": b.seen}
        if isinstance(b.body, dict):
            for k in ("evidence", "examples"):
                if isinstance(b.body.get(k), list) and isinstance(body.get(k, []), list):
                    more = [x for x in b.body[k] if x not in body.get(k, [])]
                    took[k] = [_mark(x) for x in more]
                    body[k] = [*body.get(k, []), *more]
        if concerned := concerns.together(a.body, b.body, also=_subject_fact(b) if b.subject != a.subject else ()):
            had = body.get("facts") if isinstance(body.get("facts"), list) else []
            took["facts"] = [_mark(x) for x in concerned if x not in had]
            body["facts"] = concerned
        body["merged_from"] = [*body.get("merged_from", []), note] if isinstance(body.get("merged_from"), list) else [note]
        cited = set(OutputLineage.objects.filter(output_kind="brain.output", output_id=str(a.pk), cited=True)
                    .values_list("source_id", flat=True))
        if notes := {n["source"]: n for o in (b, a) for n in reviewing.notes(o.body) if n["source"] not in cited}:
            body[reviewing.UNCOUNTED] = list(notes.values())
        else:
            body.pop(reviewing.UNCOUNTED, None)
        own = reviewing.notes(a.body)
        took["notes"] = [n for n in own if n["source"] in cited]                    # it counts again, for `b` cites it
        took["notes_added"] = [_mark(n) for n in notes.values() if n not in own]
        seen_at = max([t for t in (a.last_seen_at or a.created_at, b.last_seen_at or b.created_at) if t])
        both = [s for o in (a, b) for s in _sightings(o)]
        a.seen, a.last_seen_at, a.body = a.seen + b.seen, seen_at, body
        a.sightings = sorted(both, key=lambda x: x["at"])[-SIGHTINGS_KEPT:]
        if b.fix_in and not a.fix_in and a.fix_in_by_id is None:
            a.fix_in = took["fix_in"] = b.fix_in
        if b.status in FOLDS_INTO:
            judgment.take_question(a, b)
        a.save(update_fields=["judgment", "seen", "last_seen_at", "sightings", "body", "fix_in", "updated_at"])
        was = b.status
        BrainOutput.objects.filter(pk=b.pk).update(status=DUPLICATE, merged_into=a, status_at=timezone.now(),
                                                   status_by=by, merge_took=took)
        b.refresh_from_db()
    _record(b, was, by, {**(acting or {}), "merged_into": a.pk}, kind="output.merged",
            summary=f"{b.capability.slug} output {b.pk} merged into {a.pk} as the same problem")
    if was == OPEN and by is not None:
        # merging an open finding is its decision: the same problem as another. One merged by itself nobody decided.
        facts.decided(b, by=by, initiative=initiative)
    knowledge.after_commit(output_ids=[a.pk, b.pk])
    return a


def _mark(x) -> str:
    """What names one item of a body without its words."""
    return hashlib.sha256(json.dumps(x, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _sightings(out: BrainOutput) -> list[dict]:
    return ([s for s in (out.sightings or []) if isinstance(s, dict) and s.get("at")]
            or [{"at": t} for t in sighting_times(out)])


def split(keep: BrainOutput, dup: BrainOutput, *, by, acting: dict | None = None) -> BrainOutput:
    """Undo `merge`: `dup` is a finding of its own again, with the status it had, and `keep` gives back what it took
    (`merge_took`): its sightings, quotes and what it is about, and the sessions only it cited stop counting. They still
    bound `keep` (consent): words written while the two were one may have come from them. What `keep` came to say and
    cite since stays. The caller has checked `by` may set both."""
    from . import reviewing  # noqa: PLC0415 — cycle: reviewing -> findings

    with transaction.atomic():
        a = BrainOutput.objects.select_for_update().get(pk=keep.pk)
        b = BrainOutput.objects.select_for_update().get(pk=dup.pk)
        took = b.merge_took
        if (b.status != DUPLICATE or b.merged_into_id != a.pk or not took or a.status == DUPLICATE
                or {a.state, b.state} != {BrainOutput.ACTIVE}):
            raise MergeRefusedError(f"output {b.pk} is not merged into {a.pk} in a way that can be undone")
        others = list(BrainOutput.objects.filter(merged_into=a).exclude(pk=b.pk))
        rows, gone = _sightings(a), _sightings(b)
        removed = [s for s in gone if s in rows]
        for s in removed:
            rows.remove(s)
        merged_at = b.status_at.isoformat() if b.status_at else ""
        brought = [s for o in others for s in _sightings(o)]
        since = {s.get("run") for s in rows if s["at"] > merged_at and s not in brought} - {None}
        # A run of its own learner writes a finding's words again: what it says now is that run's.
        rewritten = BrainRun.objects.filter(pk__in=since, capability=a.capability_id).exists()
        still = set(BrainRunRead.objects.filter(run__in=since).values_list("source_id", flat=True)) | set(
            OutputLineage.objects.filter(output_kind="brain.output", output_id__in=[str(o.pk) for o in others], cited=True)
            .values_list("source_id", flat=True))
        of_a = OutputLineage.objects.filter(output_kind="brain.output", output_id=str(a.pk))
        of_a.filter(source__in=set(took.get("cited") or []) - still).update(cited=False)

        body = dict(a.body or {})
        for k in ("evidence", "examples", "facts"):
            if rewritten or not isinstance(body.get(k), list):
                continue
            held = {_mark(x) for o in others if isinstance(o.body, dict) and isinstance(o.body.get(k), list) for x in o.body[k]}
            back = set(took.get(k) or []) - held
            body[k] = [x for x in body[k] if _mark(x) not in back]
        if not body.get("facts"):
            body.pop("facts", None)
        body["merged_from"] = [n for n in body.get("merged_from") or [] if not (isinstance(n, dict) and n.get("id") == b.pk)]
        if not body["merged_from"]:
            body.pop("merged_from")
        counted = set(of_a.filter(cited=True).values_list("source_id", flat=True))
        notes = {n["source"]: n for n in [*(took.get("notes") or []), *reviewing.notes(a.body)]
                 if n["source"] not in counted and _mark(n) not in (took.get("notes_added") or [])}
        if notes:
            body[reviewing.UNCOUNTED] = list(notes.values())
        else:
            body.pop(reviewing.UNCOUNTED, None)
        # A sighting of `dup` already taken out of the count (`uncount`) is not taken out twice.
        a.seen = max(1, len(rows), a.seen - (took.get("seen") or 0) + len(gone) - len(removed))
        a.sightings, a.body = rows, body
        a.last_seen_at = parse_datetime(rows[-1]["at"]) if rows else a.created_at
        if took.get("fix_in") and a.fix_in == took["fix_in"] and a.fix_in_by_id is None and not rewritten:
            a.fix_in = ""
        judgment.give_question_back(a, b)
        a.save(update_fields=["judgment", "seen", "last_seen_at", "sightings", "body", "fix_in", "updated_at"])
        BrainOutput.objects.filter(pk=b.pk).update(status=took.get("status") or OPEN, merged_into=None, merge_took={},
                                                   status_at=timezone.now(), status_by=by)
        b.refresh_from_db()
        alike.never_one(a, b, by=by)
        knowledge.unmerged(b)
    _record(b, DUPLICATE, by, {**(acting or {}), "split_from": a.pk}, kind="output.split",
            summary=f"{b.capability.slug} output {b.pk} taken out of {a.pk}: a different problem")
    knowledge.after_commit(output_ids=[a.pk, b.pk])
    return a
