"""`/api/brain/…`: who learns (capabilities, registered by a canopy admin), who manages whom (set by a
workspace owner), and what was produced (read by the audience its class allows)."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import asdict

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Status

from apps.agents.models import Agent, AgentProject
from apps.agents.services.projects import may_read_project, project_read_q
from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, TYPE_FORBIDDEN, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.canopy_sessions import access
from apps.canopy_sessions.models import Session
from apps.common import redact
from apps.harness import initiator as who
from apps.products.models import Product
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.gates import membership_or_404
from apps.workspaces.gates import require as require_role
from apps.workspaces.links import scoped_url

from . import actor as actor_mod
from . import fixer as fixer_mod
from . import (
    alike,
    audits,
    autonomy,
    cascade,
    concerns,
    evidence,
    findings,
    fixes,
    happened,
    judgment,
    needs,
    opened,
    opinions,
    outcomes,
    outputs,
    pace,
    person,
    places,
    progress,
    proof,
    recheck,
    registry,
    reporting,
    review,
    scope,
    targets,
    to_task,
    uncount,
)
from .models import (
    AGGREGATE,
    PROJECT,
    SUBJECT_TYPES,
    BrainAudit,
    BrainCapability,
    BrainOutput,
    LearningGroupMember,
    OutputLineage,
    SourceLink,
    SourceParticipant,
)
from .schemas import (
    BrainAuditLabelIn,
    BrainAuditLabelOut,
    BrainAuditMatchIn,
    BrainAuditsOut,
    BrainAutonomyOut,
    BrainOutputApartIn,
    BrainOutputFixIn,
    BrainOutputFixOut,
    BrainOutputFixPlanOut,
    BrainOutputHomeIn,
    BrainOutputMergeIn,
    BrainOutputOut,
    BrainOutputRefsIn,
    BrainOutputStatusIn,
    BrainOutputTaskOut,
    BrainProgressOut,
    BrainRestateIn,
    BrainReviewOut,
    BrainUncountIn,
    BrainUncountOut,
    CapabilityIn,
    CapabilityOut,
    CapabilityPatch,
    ProjectSessionOut,
    ReportingLineIn,
    ReportingLineOut,
)

router = Router(auth=session_auth, tags=["brain"])


def _cap_out(c: BrainCapability, user, *, shown: bool = True) -> dict:
    """A learner as the API shows it to `user`: only the operators of their own organisations
    (`registry.operators_shown`). `shown` False (`registry.shown_to`: another tenant's) also leaves out the command its
    runs start with."""
    return {"slug": c.slug, "name": c.name, "description": c.description, "purpose_class": c.purpose_class,
            "subject_type": c.subject_type, "purposes": c.purposes, "source_kinds": c.source_kinds,
            "output_kinds": c.output_kinds, "audience": c.audience,
            "operators": registry.operators_shown(user, c) if shown else [], "entry": c.entry if shown else "",
            "enabled": c.enabled, "scope": c.scope}


def _superuser(request: HttpRequest) -> None:
    if not getattr(request.user, "is_superuser", False):
        raise ProblemError(403, "Only a canopy admin may register what learns", type_=TYPE_FORBIDDEN)


def _operators(slugs) -> list:
    names = sorted({s.strip() for s in slugs or [] if s.strip()})
    agents = {a.slug: a for a in Agent.objects.filter(slug__in=names)}
    missing = [n for n in names if n not in agents]
    if missing:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=f"no agent {', '.join(missing)}")
    return [agents[n] for n in names]


@router.get("/brain/capabilities/", response=list[CapabilityOut], summary="What learns from canopy's sessions")
@gate("authenticated")
def list_capabilities(request: HttpRequest) -> list[dict]:
    """Every registered capability: its class, the purposes it reads for and who sees what it produces.
    What a person agrees to when they agree to a class. Which agent operates one, and the command its runs start
    with, only inside the operator's own organisation (`registry.shown_to`)."""
    caps = list(BrainCapability.objects.prefetch_related("operators").order_by("slug"))
    shown = registry.shown_to(request.user, caps)
    return [_cap_out(c, request.user, shown=c.pk in shown) for c in caps]


@router.post("/brain/capabilities/", response={200: CapabilityOut, **refusals(403, 422)},
             summary="Register a learner (canopy admin)")
@gate("superuser", setting=True)
def register_capability(request: HttpRequest, payload: CapabilityIn) -> dict:
    """A canopy admin registers something that learns: one class, the purposes it declares and an audience
    no wider than the class allows (a wider one is a 422). It reads nothing until it is enabled, and then
    only what people agreed to."""
    _superuser(request)
    try:
        cap = registry.register(**{**payload.model_dump(), "operators": _operators(payload.operators),
                                   "registered_by": request.user})
    except registry.RefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    return _cap_out(cap, request.user)


@router.patch("/brain/capabilities/{slug}/", response={200: CapabilityOut, **refusals(403, 404, 422)},
              summary="Change a learner (canopy admin)")
@gate("superuser", setting=True)
def patch_capability(request: HttpRequest, slug: str, payload: CapabilityPatch) -> dict:
    """Narrow its audience or its scope, change its purposes, enable or disable it. Its class never changes. Enabling one that
    nobody active is accountable for (a seeded learner) makes you its accountable admin: its runs act for you."""
    _superuser(request)
    cap = BrainCapability.objects.filter(slug=slug).first()
    if cap is None:
        raise ProblemError(404, "No such learner", type_=TYPE_NOT_FOUND)
    # A null is "not sent", as on `configure_learner`: a null audience would otherwise widen it to its class's.
    changes = {k: v for k, v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if "operators" in changes:
        changes["operators"] = _operators(changes["operators"])
        why = targets.operator_refusal(cap, changes["operators"])
        if why:
            raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=why)
    try:
        cap = registry.update(cap, by=request.user, **changes)
    except registry.RefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    targets.follow(cap)
    return _cap_out(cap, request.user)


# ---- who manages whom -----------------------------------------------------------------------------
# PERSON-ONLY, like `/api/me/learning/`: who manages whom decides who reads a person's learning outputs, so
# only a person as themselves sets, ends or lists it (`person.refusal`), and none is an MCP tool
# (`apps/mcp/api_tools.py` EXCLUDED).

def _person_only(request: HttpRequest) -> None:
    person.the_person(request)


def _line_out(line) -> dict:
    name = lambda u: u.get_full_name() or u.email or u.username  # noqa: E731
    return {"person_id": line.person_id, "person": name(line.person), "manager_id": line.manager_id,
            "manager": name(line.manager), "since": line.created_at}


@router.get("/brain/workspaces/{slug}/reporting/", response={200: list[ReportingLineOut], **refusals(403, 404)},
            summary="Who manages whom in this workspace")
@gate("member")
def list_reporting(request: HttpRequest, slug: str) -> list[dict]:
    """A workspace's owners see every line; anyone else sees the lines they are in, as the person or as
    the manager: so everyone knows who sees their learning outputs."""
    _person_only(request)
    m = membership_or_404(request.user, slug)
    lines = reporting.live(m.workspace)
    if not perms.role_allows(m.role, perms.OWN):
        lines = [x for x in lines if request.user.pk in (x.person_id, x.manager_id)]
    return [_line_out(x) for x in lines]


@router.put("/brain/workspaces/{slug}/reporting/", response={200: ReportingLineOut, **refusals(403, 404, 422)},
            summary="Set who manages someone (workspace owner)")
@gate("own", setting=True)
def set_reporting(request: HttpRequest, slug: str, payload: ReportingLineIn) -> dict:
    """Owner-only, by hand. The manager then reads the person's `individual` learning outputs (never their
    transcripts). Both must be members; anyone else, with an account or without, is the same "no such member"."""
    _person_only(request)
    m = require_role(request.user, slug, perms.OWN)
    users = get_user_model().objects
    person, manager = (users.filter(email__iexact=payload.person.strip()).first(),
                       users.filter(email__iexact=payload.manager.strip()).first())
    if any(u is None or not wsvc.is_member(u, m.workspace.slug) for u in (person, manager)):
        raise ProblemError(404, "No such member", type_=TYPE_NOT_FOUND)
    try:
        line = reporting.set_manager(m.workspace, person=person, manager=manager, by=request.user)
    except reporting.RefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    return _line_out(line)


@router.delete("/brain/workspaces/{slug}/reporting/{person_id}/", response={204: None, **refusals(403, 404)},
               summary="End someone's manager line (workspace owner)")
@gate("own", setting=True)
def end_reporting(request: HttpRequest, slug: str, person_id: int):
    _person_only(request)
    m = require_role(request.user, slug, perms.OWN)
    person = get_user_model().objects.filter(pk=person_id).first()
    if person is None or not reporting.end(m.workspace, person=person, by=request.user):
        raise ProblemError(404, "No such line", type_=TYPE_NOT_FOUND)
    return Status(204, None)


# ---- the sessions a project is tied to --------------------------------------------------------------

@router.get("/brain/workspaces/{slug}/projects/{handle}/sessions/",
            response={200: list[ProjectSessionOut], **refusals(404)},
            summary="The sessions tied to a project that you may read")
@gate("member")
def list_project_sessions(request: HttpRequest, slug: str, handle: str, tiers: str = "core,adjacent",
                          limit: int = 200) -> list[dict]:
    """Which sessions a project's history is made of: the ones tied to it (`tiers`: core, adjacent, candidate,
    comma separated) that YOU may read, by the same rule as every session read: your own, and a teammate's through
    the project leg once everyone in it agreed. Ids, titles and how each tie was made, never a word of a transcript.
    A project you may not read is not found."""
    m = membership_or_404(request.user, slug)
    project = AgentProject.objects.filter(workspace=m.workspace, handle=handle.lower()).first()
    if project is None or not may_read_project(request.user, project):
        raise ProblemError(404, "No such project", type_=TYPE_NOT_FOUND)
    wanted = [t for t in tiers.split(",") if t in ("core", "adjacent", "candidate")] or ["core", "adjacent"]
    links = (SourceLink.objects.filter(subject_type=SourceLink.PROJECT_SUBJECT, subject=str(project.pk),
                                       tier__in=wanted, source__session__isnull=False)
             .select_related("source__session").order_by("-source__session__created_at"))[:2000]
    readable = access.readable_ids(request.user, [lnk.source.session_id for lnk in links], brain=True)
    # Whose words are in it, as the declaring route asks (`api._my_session`): a box's owner alone is not in it.
    yours = set(SourceParticipant.objects.filter(source__in=[lnk.source_id for lnk in links], user=request.user)
                .exclude(how=SourceParticipant.BOX_OWNER).values_list("source_id", flat=True))
    out = []
    for link in links:
        s = link.source.session
        if s.pk in readable:
            out.append({"session_id": s.pk, "title": redact.redact_text(s.title or "")[0], "workspace": s.workspace_id,
                        "tier": link.tier, "how": link.how, "confidence": link.confidence, "started_at": s.created_at,
                        "yours": link.source_id in yours})
        if len(out) >= max(1, min(limit, 500)):
            break
    return out


# ---- what was produced ----------------------------------------------------------------------------

def manager_leg_open(request: HttpRequest) -> bool:
    """Is this request the manager themselves, so `outputs.visible_to` may open the manager leg? The one person
    question (`person.is_person`): their browser session or a PAT they minted by hand, never an MCP call, an OAuth
    client, a site's token, an agent or a turn. Every other leg is unchanged."""
    return person.is_person(request)


#: `status` words of the outputs list that stand for more than one status.
_STATUS_SETS = {"live": findings.FOLDS_INTO, "closed": (findings.DONE, findings.DISMISSED)}
#: ... and the one that is worked out (`recheck`), not a status.
_RECHECK = "recheck"
_STATUS_WORDS = (*findings.STATUSES, findings.DUPLICATE, *_STATUS_SETS, _RECHECK)


def _refuse_if_closed_to_it(request: HttpRequest, readable, acting, why: str) -> None:
    """An agent that may read no output at all here is told why: an empty list (or "no such output") would read as
    "there are none". Said whatever was asked for and whether or not there are any, so it tells of none. An agent
    that manages learning here is not refused: for it, none means none."""
    if readable.exists():
        return
    slugs = scope.of_request(request)
    if (refusal := actor_mod.reading_refusal(request.user, acting, why, slugs)) is not None:
        raise refusal


def _about_project(request: HttpRequest, address: str) -> Q:
    """What is about the project at `address`, about a learning group it is in now, or names it or a skill of it. One you do
    not read is a 422 that says no more than that."""
    ws, _, handle = address.strip().lower().partition("/")
    found = (AgentProject.objects.filter(workspace_id=ws, handle=handle).first()
             if handle and ws in scope.of_request(request) else None)
    if found is None or not may_read_project(request.user, found):
        raise ProblemError(422, "No such project", type_=TYPE_VALIDATION,
                           detail=f"`project` is the address of one you read, `<workspace>/<handle>`: {address[:99]!r}")
    in_groups = LearningGroupMember.objects.filter(
        project=found, left_at__isnull=True).values_list("group_id", flat=True)
    return (places.about(f"project:{found.pk}") | Q(subject_type="group", subject__in=[str(pk) for pk in in_groups]))


def _about_thing(request: HttpRequest, thing: str) -> Q:
    """What has to do with `thing`, one the caller may be told of. Anything else is a 422 that says no more than that."""
    typ, _, key = thing.strip().partition(":")
    slugs = wsvc.user_workspace_slugs(request.user)
    if typ == "project" and key.isdecimal():
        p = AgentProject.objects.filter(project_read_q(request.user), pk=int(key)).first()
        return _about_project(request, p.address if p is not None else "")
    held = (Product.objects.filter(slug=key.partition("/")[0].lower(), workspace_id__in=slugs).exists()
            if typ in ("product", "area") else Agent.objects.filter(slug=key, workspace_id__in=slugs).exists()
            if typ == "agent" else typ == "repo" and bool(key.strip()))
    if not held:
        raise ProblemError(422, "No such thing", type_=TYPE_VALIDATION,
                           detail="`on` is one you may open: `product:<slug>`, `area:<product>/<area>`, `repo:<name>`, "
                                  "`agent:<slug>` or `project:<id>`")
    return places.about(thing)


@router.get("/brain/outputs/", response={200: list[BrainOutputOut], **refusals(403, 422)},
            summary="What learning produced, for you")
@gate("authenticated")  # visible_to: its class's audience, never wider
def list_outputs(request: HttpRequest, subject_type: str = "", subject: str = "", status: str = "",
                 limit: int = 100, project: str = "", on: str = "") -> list[dict]:
    """The learning outputs you may read: about you, about people you coach or manage (outputs, never
    transcripts; the manager's only as yourself, never through an agent or a turn), about projects you may read, and
    canopy's system findings where you own or administer the workspace a run was started for (or one above it),
    as yourself only. Pinned to a workspace (`/api/w/<ws>/…`), only that workspace's and the ones below it;
    unpinned, your one organisation's (the read rule every list follows). Never a withdrawn or stale one. `status`
    narrows to open, accepted, dismissed, done or duplicate (one merged into another, left out unless asked for), or
    to `live` (open or accepted), `closed` (done or dismissed) or `recheck` (live, and a month since it happened or was
    last checked: look whether it still holds; the longest open first); any other word is refused (422), as is
    a `subject_type` that is not person, project, group, agent or system. `project` (`<workspace>/<handle>`) narrows to
    what is about that project, with what spans it and others (the learning groups it is in) and what names
    it or, for a specialty, one of its skills. `on` does the same for anything that can have to change: `product:<slug>`
    (with its areas and repositories), `area:<product>/<area>`, `repo:<name>`, `agent:<slug>` or `project:<id>`. It lists
    what is about that thing, what has to change in it and what names it, whoever owns it or nobody. Of a project's update drafts only the newest is listed: an open one that a
    newer one replaced is read by its id (`get_output`). An agent that could see nothing here is
    refused with the reason (403), never an empty list: a learning run's own turn, a stored token, a turn no person
    answers for, or one where it or that person is no owner or admin.
    Newest first, a faded finding (no run re-saw it within its fade window) below the fresh ones."""
    if status and status not in _STATUS_WORDS:
        raise ProblemError(422, "No such status", type_=TYPE_VALIDATION,
                           detail=f"`status` is one of {', '.join(_STATUS_WORDS)}, or left out for all but duplicates")
    if subject_type and subject_type not in SUBJECT_TYPES:
        raise ProblemError(422, "No such subject type", type_=TYPE_VALIDATION,
                           detail=f"`subject_type` is one of {', '.join(SUBJECT_TYPES)}, or left out for all")
    as_person = manager_leg_open(request)
    acting, why = (None, "") if as_person else actor_mod.resolve(request)
    acting = acting if acting is not None and acting.is_agent else None
    qs = (outputs.visible_to(request.user, as_person=as_person, acting=acting)
          .select_related("capability", "status_by", "run__session__agent")
          .filter(workspace_id__in=scope.of_request(request)).order_by("-created_at", "-pk"))
    _refuse_if_closed_to_it(request, qs, acting, why)
    qs = findings.current(qs)
    if subject_type:
        qs = qs.filter(subject_type=subject_type)
    if subject:
        qs = qs.filter(subject=subject)
    if project:
        qs = qs.filter(_about_project(request, project))
    if on:
        qs = qs.filter(_about_thing(request, on))
    if status == _RECHECK:
        return outputs_out(request.user, recheck.due_among(qs, max(1, min(limit, 500))), as_person=as_person, acting=acting)
    qs = qs.filter(status__in=_STATUS_SETS.get(status, (status,))) if status else qs.exclude(status=findings.DUPLICATE)
    rows = outputs_out(request.user, list(qs[:max(1, min(limit, 500))]), as_person=as_person, acting=acting)
    return sorted(rows, key=lambda o: o["faded"])                   # stable: newest first within fresh and faded


@router.get("/brain/outputs/{output_id}", response={200: BrainOutputOut, **refusals(403, 404)},
            summary="One thing learning produced, whole")
@gate("authenticated")  # visible_to: its class's audience; or the agent sent to fix it, in that turn (fixer.sent)
def get_output(request: HttpRequest, output_id: int) -> dict:
    """One learning output you may read, evidence included, by the rule of the list (`list_outputs`). Not for a
    learning run's own turn, which works from what its context gives of each finding (403), nor for an agent that
    could see nothing, which is told why (403), as in the list. An agent sent to fix this one finding (`enqueue_turn`'s
    `fixes`, or a person's `ask_output_fix`), or to check its fix (a schedule's `checks`), reads it inside that turn
    (`sent_to_fix`), with only the quotes from sessions it may read."""
    as_person = manager_leg_open(request)
    acting, why = (None, "") if as_person else actor_mod.resolve(request)
    acting = acting if acting is not None and acting.is_agent else None
    readable = outputs.visible_to(request.user, as_person=as_person, acting=acting).filter(
        workspace_id__in=scope.of_request(request))
    out = readable.select_related("capability", "status_by", "run__session__agent").filter(pk=output_id).first()
    if out is None and why == "brain_run":     # said whether or not there is such an output, so it tells nothing of one
        raise ProblemError(403, "A learning run does not read findings whole", type_=TYPE_FORBIDDEN,
                           detail="a run learns from the sessions it is given, never from what other runs concluded: "
                                  "use the id, key, title and `why` of its `open_findings` (who_is_asking, "
                                  "`brain_run`), and fold a repeat with that key or `same_as`")
    if out is None and (sent := fixer_mod.sent(request, output_id)) is not None:
        return fixer_mod.shown(outputs_out(request.user, [sent.out], as_person=False, acting=sent.actor)[0])
    if out is None:
        _refuse_if_closed_to_it(request, readable, acting, why)
        raise ProblemError(404, "No such output", type_=TYPE_NOT_FOUND)
    return outputs_out(request.user, [out], as_person=as_person, acting=acting)[0]


@router.post("/brain/outputs/{output_id}/opened", response={204: None, **refusals(404)},
             summary="Record that you opened a finding")
# visible_to, as for reading it; only a person's own open is kept, and it changes nothing on the finding
@gate("authenticated", kind="telemetry")
def record_output_opened(request: HttpRequest, output_id: int) -> Status:
    """Sent by the page when you open one, so that agents can tell a finding people look at from one nobody has seen
    (`opened`). Others see that somebody opened it, never who or when. From an agent or any other tool it records nothing."""
    as_person = manager_leg_open(request)
    acting = None if as_person else actor_mod.resolve(request)[0]
    out = (outputs.visible_to(request.user, as_person=as_person,
                              acting=acting if acting is not None and acting.is_agent else None)
           .filter(workspace_id__in=wsvc.request_member_slugs(request), pk=output_id).first())
    if out is None:
        raise ProblemError(404, "No such output", type_=TYPE_NOT_FOUND)
    if as_person:
        opened.record(out, request.user)
    return Status(204, None)


@router.get("/brain/review", response=BrainReviewOut, summary="The findings you should decide this week")
@gate("authenticated")  # visible_to as yourself, then only the ones you may decide (findings.acts_for)
def review_queue(request: HttpRequest, cap: int = review.CAP) -> dict:
    """At most `cap` (1-50) open findings that need your answer or can be started now, best first: how much each
    matters times how sure learning is. `open` is how many there are in all. As yourself
    only: a turn's or agent's token reads nothing here. Pinned to a workspace, only that workspace's and the ones below
    it."""
    if not manager_leg_open(request):
        return {"open": 0, "cap": cap, "findings": []}
    slugs = scope.of_request(request)
    rows, total = review.queue(request.user, slugs, cap=max(1, min(cap, 50)))
    return {"open": total, "cap": cap, "findings": outputs_out(request.user, rows, as_person=True)}


@router.get("/brain/autonomy", response=BrainAutonomyOut, summary="What learning may fix with nobody asked")
@gate("authenticated")  # visible_to, then only the ones you may decide; the counts carry no words
def get_autonomy(request: HttpRequest) -> dict:
    """How many of learning's recent fixes stopped their problem, how hard learning works for it (the level its owners chose
    until a date, else the one that record earns), and what an operator agent may fix with nobody asked: every open finding
    the level offers now (`may_fix`, best first, only the ones you may decide), with no number a day. High stakes and
    anything that needs a person's choice are never among them. Pinned to a workspace, that workspace's and the ones below
    it."""
    return autonomy_out(request)


def autonomy_out(request: HttpRequest) -> dict:
    as_person = manager_leg_open(request)
    actor = actor_mod.resolve(request)[0]
    acting = actor if not as_person and actor is not None and actor.is_agent else None
    slugs, memo = scope.of_request(request), {}
    held, judged = autonomy.fixes_judged(slugs)
    early_held, early_judged = autonomy.fixes_judged(slugs, days=autonomy.EARLY_DAYS)
    earned, ws = autonomy.level(held, judged), getattr(request, "workspace_slug", None) or ""
    setting = pace.chosen(ws)
    at = autonomy.in_force(earned, setting)
    rows = [o for o in outputs.visible_to(request.user, as_person=as_person, acting=acting)
            .select_related("capability", "status_by", "run__session__agent")
            .filter(workspace_id__in=slugs, status=findings.OPEN)
            if (findings.actor_may_set(acting, o) if acting is not None
                else as_person and findings.acts_for(request.user, o, memo))]
    return {"held": held, "judged": judged, "level": at.name, "earned": earned.name,
            "chosen": setting.level if setting else "", "chosen_until": setting.until if setting else None,
            "chosen_by": (u.get_full_name() or u.email) if setting and (u := setting.updated_by) else "",
            "can_choose": bool(ws) and actor is not None and actor.may_manage(ws),
            "started_today": autonomy.started_today(slugs),
            "early_days": autonomy.EARLY_DAYS, "early_held": early_held, "early_judged": early_judged,
            "reasons": autonomy.reasons(slugs),
            "levels": [{**asdict(lv), "now": lv is at} for lv in (autonomy.STOPPED, *autonomy.LEVELS)],
            "may_fix": outputs_out(request.user, autonomy.may_fix(rows, at)[:200], as_person=as_person, acting=acting)}


def _audit_out(a) -> dict:
    if a.kind == a.SESSION:
        return {"id": a.pk, "kind": a.kind, "title": "", "session_ids": [str(a.source.session_id)]}
    body = a.output.body or {}
    belongs, readable = body.get("fix_belongs"), audits.readable_sources(a)
    return {"id": a.pk, "kind": a.kind, "title": a.output.title, "session_ids": audits.cited_sessions(a),
            "what_happened": str(body.get("what_happened") or "")[:2000],
            "evidence": [str(e.get("quote") or "")[:500] for e in body.get("evidence") or []
                         if isinstance(e, dict) and str(e.get("source")) in readable][:5],
            "suggested_fix": str(body.get("suggested_fix") or "")[:2000],
            "belongs_to": belongs if isinstance(belongs, dict) else {}}


def _auditor(request: HttpRequest):
    """The agent whose own turn this is, as the labeller of what was drawn for it, or None."""
    actor = actor_mod.resolve(request)[0]
    return actor.user if actor is not None and actor.is_agent else None


@router.get("/brain/audits", response=BrainAuditsOut, summary="Randomly drawn findings and sessions for you to judge")
@gate("self")  # only the audits drawn for the calling agent, in its own turn
def my_audits(request: HttpRequest, limit: int = 200) -> dict:
    """For the agent that operates a workspace's learner, in its own turn: the findings and sessions drawn at random and
    not judged yet. Judge blind: no week, no stated confidence and nothing of what the learner found in a session is
    here, and that is what makes the result worth anything. Anyone else gets none."""
    me = _auditor(request)
    rows = [] if me is None else [a for a in audits.pending(me)[:max(1, min(limit, 500))]
                                  if a.output_id or a.source.session_id]
    return {"pending": [_audit_out(a) for a in rows], "types": list(audits.TYPES), "causes": list(audits.CAUSES), "places": list(audits.PLACES),
            "fixes": list(audits.FIXES)}


def _my_audit(request: HttpRequest, audit_id: int) -> BrainAudit:
    me = _auditor(request)
    a = (BrainAudit.objects.filter(pk=audit_id, labeller=me).select_related("output", "source__session", "capability")
         .first() if me is not None else None)
    if a is None or (a.kind == a.SESSION and a.source.session_id is None):
        raise ProblemError(404, "No such audit", type_=TYPE_NOT_FOUND, detail="No audit with that id was drawn for you.")
    return a


@router.post("/brain/audits/{audit_id}/label", response={200: BrainAuditLabelOut, **refusals(404, 422)},
             summary="Judge an audit drawn for you")
@gate("self", kind="telemetry")  # the labeller only (audits.label); a measurement, never a finding's status
def label_audit(request: HttpRequest, audit_id: int, payload: BrainAuditLabelIn):
    """Say whether a drawn finding is `right`, `wrong` or `unsure`, and when it is right its `cause` and `fix` and
    whether it names the right `place`; or how many `issues` a drawn session had and their `issue_types`, or `none`; and either way how many `improvements` it showed a need
    for. Once. When a session had any, the answer then shows what the learner had `found` there: say how many of yours are
    among them (`match_audit`). It changes no finding: it is how Brain is measured."""
    a = _my_audit(request, audit_id)
    try:
        a = audits.label(a, by=a.labeller, verdict=payload.verdict, issue_types=payload.issue_types,
                         issues=payload.issues, cause=payload.cause, fix=payload.fix,
                         improvements=payload.improvements, place=payload.place)
    except audits.AuditError as e:
        raise ProblemError(422, "Not a label this audit takes", type_=TYPE_VALIDATION, detail=str(e)) from e
    wait = audits.waits_for_match(a)
    return {"id": a.pk, "match": wait, "found": [
        {"id": o.pk, "title": o.title, "what_happened": str((o.body or {}).get("what_happened") or "")[:1000]}
        for o in (audits.found_in(a) if wait else [])]}


@router.post("/brain/audits/{audit_id}/match", response={200: BrainAuditLabelOut, **refusals(404, 422)},
             summary="Say how many of a session's problems learning had found")
@gate("self", kind="telemetry")  # the labeller only (audits.match); a measurement
def match_audit(request: HttpRequest, audit_id: int, payload: BrainAuditMatchIn):
    """After `label_audit` answered with `match`: how many of the problems, and of the improvements, you named are among
    what the learner had found. The same one, in whatever words; not one of the same kind. Once."""
    a = _my_audit(request, audit_id)
    try:
        a = audits.match(a, by=a.labeller, caught=payload.caught, improvements_caught=payload.improvements_caught)
    except audits.AuditError as e:
        raise ProblemError(422, "Nothing to match", type_=TYPE_VALIDATION, detail=str(e)) from e
    return {"id": a.pk, "match": False, "found": []}


@router.get("/brain/progress", response=BrainProgressOut, summary="Is Brain getting better, part by part")
@gate("authenticated")  # counts only, in workspaces whose learning you manage (actor.managed)
def get_progress(request: HttpRequest) -> dict:
    """Each part of Brain's work as a share now against before, with whether the difference is more than chance: fewer
    problems, sessions read, problems caught, findings that are real, causes and fixes that are right, fixes that held,
    runs that went well; and for improvements to things that work, those caught, real, worth making and that helped. `found`
    is what became of the problems, improvements and project ideas raised, of those you may read. Most come from random audits judged blind (`week` is the latest). Pinned to a workspace, that
    workspace's and the ones below it, where you manage learning."""
    actor = actor_mod.of(request)
    slugs = scope.of_request(request)
    as_person = manager_leg_open(request)
    acting = None if as_person else actor_mod.resolve(request)[0]
    mine = outputs.visible_to(request.user, as_person=as_person, acting=acting if acting is not None and acting.is_agent else None)
    return {**progress.progress(actor.managed(slugs)), "found": progress.found(mine.filter(workspace_id__in=slugs))}


def outputs_out(user, rows, *, as_person: bool, acting=None) -> list[dict]:
    """`rows` (already visible to `user`) as `BrainOutputOut`s: what each cites that they may open, its reach, who
    would fix it, and what they may do with it."""
    cited, named, by_source = _cited(user, rows)
    memo: dict = {}
    fades: dict = {}
    reach = findings.breadth(rows)
    moved = outcomes.checks(rows)
    asked = fixes.sessions_of(user, rows)
    happened_at = happened.times(rows)
    about = needs.about(rows)
    also = concerns.shown(user, rows)
    at_home = places.homes(rows)
    fixed_in = places.shown(user, rows, at_home)
    again = alike.elsewhere(outputs.visible_to(user, as_person=as_person, acting=acting), rows, at_home)
    twins = alike.offered(outputs.visible_to(user, as_person=as_person, acting=acting), rows)
    again_about = needs.about(list({t.pk: t for ts in again.values() for t in ts}.values()))
    took_in = alike.merged_in(outputs.visible_to(user, as_person=as_person, acting=acting), rows)
    now = timezone.now()
    faded = {o.pk: findings.faded(o, findings.fade_days_of(o, fades)) for o in rows}
    sure = {o.pk: judgment.sure_now(o, happened_at.get(o.pk), now) for o in rows}
    after, tried = opinions.after(rows, now), opinions.tried(rows)
    filed, lists = to_task.tasks_of(user, rows), to_task.lists_of(rows)
    looked = opened.shown(rows)
    record = opinions.records(user, rows, as_person=as_person, acting=acting)
    memo_fixer: dict = {}
    fixer = {}
    for o in rows:                       # one placement per learner, workspace and finding run's agent, not per row
        key = (o.capability_id, o.workspace_id, o.run.session.agent_id if o.run_id and o.run.session_id else None)
        if key not in memo_fixer:
            memo_fixer[key] = fixes.fixer(o)
        fixer[o.pk] = memo_fixer[key]

    def may_set(o) -> bool:
        if acting is not None:
            return findings.actor_may_set(acting, o)
        return as_person and findings.acts_for(user, o, memo)

    writes: dict = {}                    # may they do task work, once per workspace
    def may_file(o) -> bool:
        if o.task_id or o.pk not in lists or o.status not in findings.FOLDS_INTO or not may_set(o):
            return False
        if o.workspace_id not in writes:
            writes[o.workspace_id] = perms.can(user, o.workspace_id, perms.AGENT_WORK)
        return writes[o.workspace_id]

    return [{"id": o.pk, "learner": o.capability.slug, "kind": o.kind, "workspace": o.workspace_id,
             "subject_type": o.subject_type, "subject": o.subject, "title": o.title,
             "body": concerns.without_facts(o.body), "state": o.state, "status": o.status, "status_at": o.status_at,
             "status_by": getattr(o.status_by, "email", "") or "", "status_why": o.status_why, "key": o.key, "seen": o.seen,
             "last_seen_at": o.last_seen_at, "happened_at": happened_at.get(o.pk), "created_at": o.created_at,
             "person_said_at": None if opened.about_a_person(o) else o.person_said_at, "opened": looked[o.pk],
             "checked_at": o.checked_at, "recheck_due": recheck.due(o, happened_at.get(o.pk), now),
             "faded": faded[o.pk], "merged_into": o.merged_into_id,
             "recurs_of": o.recurs_of_id, "came_back": o.recurs_of_id is not None,
             "sessions_seen": reach[o.pk]["sessions"], "people_seen": reach[o.pk]["people"],
             "breadth": findings.breadth_label(o, reach[o.pk]["sessions"]),
             "sightings": findings.sighting_times(o),
             "judgment": judgment.shown(o.judgment), "question_out_of_date": bool(needs.outdated_question(o)),
             "sure_now": round(sure[o.pk], 3) if sure[o.pk] is not None and o.status in findings.FOLDS_INTO else None,
             "needs": needs.of(o, faded=faded[o.pk], sure=sure[o.pk], after=after.get(o.pk, "")), "impact": review.impact(o),
             "rank": round(review.score(o, reach[o.pk], happened_at.get(o.pk), now), 3),
             "about": about[o.pk], "concerns": also[o.pk],
             "fix_in": fixed_in.get(o.pk),
             "also_found": [{"id": t.pk, "title": t.title, "about": again_about.get(t.pk, "")} for t in again.get(o.pk, [])],
             "looks_like": [{"id": t.pk, "learner": t.capability.slug, "title": t.title,
                             "may_merge": may_set(o) and may_set(t)} for t in twins.get(o.pk, [])],
             "took_in": [{"id": t.pk, "learner": t.capability.slug, "title": t.title, "by_itself": bool(t.merge_took.get("by_itself")),
                          "may_split": may_set(o) and may_set(t)} for t in took_in.get(o.pk, [])],
             "may_set_status": may_set(o),
             "fixer": ({"slug": f.slug, "name": f.display_name} if (f := fixer[o.pk]) is not None else None),
             "fix_session": asked.get(o.pk, {}).get("url"), "fix_agent": asked.get(o.pk, {}).get("agent"),
             "fix_refs": [r for r in (o.fix_refs or []) if isinstance(r, dict)],
             "fix_proof": ({"how": o.fix_proof["how"], "checked": o.fix_proof.get("checked", "")}
                           if (o.fix_proof or {}).get("how") else None),
             "reason_before": (o.fix_proof or {}).get(findings.REASON_BEFORE, ""),
             "reopened_why": findings.reopened_why(o),
             "task": filed.get(o.pk), "may_add_task": may_file(o),
             "tried": tried.get(o.pk, []),
             "outcome": moved.get(o.pk),
             "after": after.get(o.pk, ""), "record": record.get(o.pk),
             "may_request_fix": as_person and acting is None and may_set(o),
             "sessions": [named[s] for s in cited.get(str(o.pk), []) if s in named],
             "hidden_sessions": sum(1 for s in cited.get(str(o.pk), []) if s not in named),
             "source_sessions": [{"source": src, **named[s]} for src, s in by_source.get(str(o.pk), []) if s in named]}
            | (_UNTRACEABLE if o.capability.purpose_class == AGGREGATE else {})
            for o in rows]


#: What an `aggregate` pattern never shows, whoever reads it: which sessions it came from, when each sighting was (a
#: time can name the session), and how many of the sessions the reader may not open (`apps/brain/aggregate.py`).
_UNTRACEABLE = {"sessions": [], "hidden_sessions": 0, "source_sessions": [], "sightings": [], "happened_at": None}


def _settable_or_refuse(request: HttpRequest, actor, output_id: int) -> BrainOutput:
    return settable_or_refuse(actor, output_id, wsvc.request_member_slugs(request))


def settable_or_refuse(actor, output_id: int, slugs) -> BrainOutput:
    """An output in `slugs` that `actor` sees and acts for: a 404 for one they do not see, a 403 for one that is not
    theirs to set."""
    out = (BrainOutput.objects.select_related("capability", "status_by")
           .filter(pk=output_id, state=BrainOutput.ACTIVE, workspace_id__in=slugs)
           .first())
    if out is None or not outputs.visible_to(actor.user, as_person=not actor.is_agent,
                                             acting=actor if actor.is_agent else None).filter(pk=out.pk).exists():
        raise ProblemError(404, "No such output", type_=TYPE_NOT_FOUND)
    if not findings.actor_may_set(actor, out):
        raise ProblemError(403, "Only the people who act for its audience set its status", type_=TYPE_FORBIDDEN)
    return out


def _not_sent_for(sent: fixer_mod.Sent, why: str) -> ProblemError:
    return ProblemError(403, f"You were sent to {'check' if sent.to_check else 'fix'} this finding, nothing else",
                        type_=TYPE_FORBIDDEN, detail=why)


@router.post("/brain/outputs/{output_id}/status", response={200: BrainOutputOut, **refusals(403, 404, 422)},
             summary="Say where a finding stands: open, accepted, dismissed or done")
# its audience's actors (findings.actor_may_set, actor.of), or the agent sent to fix it, in that turn (fixer.sent)
@gate("brain.manage", "self", kind="action")
def set_output_status(request: HttpRequest, output_id: int, payload: BrainOutputStatusIn) -> dict:
    """Your call on something learning produced: `accepted` (someone takes it up), `dismissed` (not worth acting on),
    `done` (acted on) or back to `open`. Yours only if you see it and act for its audience: a system finding's
    workspace owners and admins (or an ancestor's), a project output's members who may read the project, an output
    about you; an admin agent in its own turn, a system or project finding where it and its person manage learning.
    A repeat later folds into it while it is open or accepted. Every change is in its workspace's log. An agent's `done`
    says what fixed it (`refs`), how that stops the problem (`how`) and what it repeated to see it stopped (`checked`):
    merged is not fixed, and a written rule that only asks agents to do better leaves it `accepted`. With `done`, an
    `outcome_signal` names the number the fix should move (checked after it, `outcome` on the finding); a finding set
    back from `done` to open or accepted is reopened: its fix did not do it, and an agent says `why`, which stays on
    the finding for its next fixer (`reopened_why`). `why` is the person's reason: kept on the
    finding and told to its learner's next runs. Send it with the status it already has to add only the reason.
    Sending an open finding's own status says you checked it and it still holds (`checked_at`, `recheck_due`).
    An agent sent to fix this one finding (`enqueue_turn`'s `fixes`, or a person's `ask_output_fix`) may set it `done`
    from open or accepted, inside that turn, with the same proof; any other status is refused (403). In a turn of a
    schedule that `checks` this finding, the agent may set it `done` with that proof, or `open` again with `why`, from
    open, accepted or done: once for each check, and not after a person set its status since the check started (403)."""
    sent = fixer_mod.sent(request, output_id)
    if sent is not None:
        actor, out = sent.actor, sent.out
        if (why := sent.refusal(payload.status)) is not None:
            raise _not_sent_for(sent, why)
    else:
        actor = actor_mod.of(request)
        out = _settable_or_refuse(request, actor, output_id)
    user = actor.user
    acting = actor if actor.is_agent else None
    said_by = sent.record() if sent is not None else actor.record() if actor.is_agent else None
    try:
        refs = evidence.normalize(payload.refs, user=user)
        signal = outcomes.check_signal(payload.outcome_signal) if payload.outcome_signal else ""
        if actor.is_agent and payload.status == findings.DONE and not refs and not out.fix_refs:
            raise evidence.RefRefusedError(evidence.AGENT_NEEDS_A_REF)
        shown = None
        checking = sent is not None and sent.to_check
        if checking and payload.status == findings.OPEN and not (payload.why or "").strip():
            raise ValueError("a check that sets a finding open again says `why`: what you repeated and what happened")
        if (actor.is_agent and out.status == findings.DONE and payload.status in findings.FOLDS_INTO
                and not (payload.why or "").strip()):
            raise ValueError("an agent that sets a finished finding back says `why`: what it saw that shows the fix did "
                             "not hold. The next fixer reads it")
        fixing = payload.status == findings.DONE and (checking or out.status != findings.DONE)
        if payload.how or payload.checked or (actor.is_agent and fixing):
            if payload.status != findings.DONE:
                raise ValueError("`how` and `checked` go with `done`")
            shown = proof.check(payload.how or "", payload.checked or "", refs or out.fix_refs)
        with transaction.atomic() if checking else nullcontext():
            if checking and (why := sent.take_result(payload.status)) is not None:
                raise _not_sent_for(sent, why)
            out = findings.set_status(out, payload.status, by=user, acting=said_by,
                                      refs=refs, initiative=actor.initiative, signal=signal, proof=shown,
                                      worth_knowing=" ".join((payload.worth_knowing or "").split()),
                                      why=" ".join((payload.why or "").split()))
    except ValueError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    row = outputs_out(user, [out], as_person=not actor.is_agent, acting=acting)[0]
    return fixer_mod.shown(row) if sent is not None else row


@router.post("/brain/outputs/{output_id}/refs", response={200: BrainOutputOut, **refusals(403, 404, 422)},
             summary="Add references to what fixed a finding already done")
@gate("brain.manage", "self", kind="action")  # its audience's actors, as for its status (findings.actor_may_set)
def add_output_fix_refs(request: HttpRequest, output_id: int, payload: BrainOutputRefsIn) -> dict:
    """For a finding already `done`: say what fixed it, each reference a pull request or commit URL, another https
    link, a canopy task key, or a regression test (`test:<owner>/<repo>:<path>[::<test id>]`), and optionally the
    `outcome_signal` its fix should move. They are added to the ones it has (none is taken away, a repeat is not added
    twice). Yours by the rule that sets its status (`set_output_status`); recorded in its workspace's log."""
    actor = actor_mod.of(request)
    out = _settable_or_refuse(request, actor, output_id)
    try:
        if not payload.refs and not payload.outcome_signal:
            raise ValueError("give at least one reference, or an outcome_signal")
        signal = outcomes.check_signal(payload.outcome_signal) if payload.outcome_signal else ""
        out = findings.add_refs(out, evidence.normalize(payload.refs, user=actor.user), by=actor.user,
                                acting=actor.record() if actor.is_agent else None, initiative=actor.initiative,
                                signal=signal)
    except ValueError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    return outputs_out(actor.user, [out], as_person=not actor.is_agent, acting=actor if actor.is_agent else None)[0]


@router.post("/brain/outputs/{output_id}/task", response={200: BrainOutputTaskOut, **refusals(403, 404, 422)},
             summary="Put something learned about a project on that project's task list")
# its audience's actors, as for its status (findings.actor_may_set), who may do task work there (perms.AGENT_WORK)
@gate("brain.manage", "self", kind="action")
def add_output_task(request: HttpRequest, output_id: int) -> dict:
    """A next step, a risk or an idea about one project becomes a task there: its title and the way back to it, no more
    of what learning saw. Asked again, the same task is returned. The finding is then `accepted`; when the task ends,
    say so on the finding too (`set_output_status`). Yours by the rule that sets its status, where you may also add
    tasks. Refused (422) for an update or a page, for a closed one, and where the project keeps what is learned to its
    people, since everyone who sees a project sees its tasks."""
    actor = actor_mod.of(request)
    out = _settable_or_refuse(request, actor, output_id)
    try:
        task = to_task.file(out, by=actor.user, acting=actor.record() if actor.is_agent else None)
    except PermissionError as e:
        raise ProblemError(403, "You may not add tasks there", type_=TYPE_FORBIDDEN, detail=str(e)) from e
    except ValueError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    out.refresh_from_db()
    row = outputs_out(actor.user, [out], as_person=not actor.is_agent, acting=actor if actor.is_agent else None)[0]
    return {"task": row["task"] or to_task.shown(task), "output": row}


@router.post("/brain/outputs/{output_id}/home", response={200: BrainOutputOut, **refusals(403, 404, 422)},
             summary="Say where a finding is to be fixed")
@gate("brain.manage", "self", kind="action")  # its audience's actors, as for its status (findings.actor_may_set)
def set_output_home(request: HttpRequest, output_id: int, payload: BrainOutputHomeIn) -> dict:
    """The one thing that has to change to fix it, when that is not what the finding is about: a product's area, a
    repository, a project, an agent or a specialty's skill. The finding is then on that thing's list
    (`fix_in.list`), whether or not anybody owns it, and whoever it is about sees that it is handled there. "" says they fix it themselves. No later run
    changes it. Who may read the finding stays the same. Yours by the rule that sets its status (`set_output_status`), and
    recorded in its workspace's log."""
    actor = actor_mod.of(request)
    out = _settable_or_refuse(request, actor, output_id)
    if out.capability.purpose_class != PROJECT:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                           detail="only a finding about a project or a learning group is on another thing's list")
    try:
        out = places.put(out, payload.fix_in, by=actor.user, acting=actor.record() if actor.is_agent else None,
                         why=" ".join(payload.why.split()))
    except ValueError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    return outputs_out(actor.user, [out], as_person=not actor.is_agent, acting=actor if actor.is_agent else None)[0]


def _fixable_or_404(request: HttpRequest, output_id: int) -> BrainOutput:
    """A finding the person themselves reads and acts for; anything else is the same 404 or a 403."""
    user = person.the_person(request)
    out = (BrainOutput.objects.select_related("capability", "status_by", "run__session__agent")
           .filter(pk=output_id, state=BrainOutput.ACTIVE, workspace_id__in=wsvc.request_member_slugs(request))
           .first())
    if out is None or not outputs.visible_to(user, as_person=True).filter(pk=out.pk).exists():
        raise ProblemError(404, "No such output", type_=TYPE_NOT_FOUND)
    if not findings.acts_for(user, out):
        raise ProblemError(403, "Only the people who act for its audience ask for a fix", type_=TYPE_FORBIDDEN)
    return out


@router.get("/brain/outputs/{output_id}/fix", response={200: BrainOutputFixPlanOut, **refusals(403, 404, 422)},
            summary="What asking an agent about a finding would do")
@gate("brain.manage", "self")  # the person themselves, who acts for its audience (findings.acts_for)
def get_output_fix_plan(request: HttpRequest, output_id: int, agent: str = "") -> dict:
    """Before the button is pressed: the agents you may ask, the one this is about (`agent`, else the operator whose
    run found it, or the learner's operator placed nearest the finding's workspace), for a fix, for a check
    (`check`) and for talking it over (`talk`) the words on the button, exactly what happens, and the brief it sends word for word. Changes nothing."""
    out = _fixable_or_404(request, output_id)
    try:
        return fixes.plan(out, request.user, agent)
    except fixes.FixRefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e


@router.post("/brain/outputs/{output_id}/fix", response={200: BrainOutputFixOut, **refusals(403, 404, 409, 422)},
             summary="Ask an agent to fix a finding, check whether it is fixed, or talk it over")
@gate("brain.manage", "self", kind="action")  # the person themselves, who acts for its audience (findings.acts_for)
def ask_output_fix(request: HttpRequest, output_id: int, payload: BrainOutputFixIn | None = None) -> dict:
    """Starts your conversation about this finding with `agent` (one of the plan's `agents`; left out, its learner's
    operator), or continues the one you have with it, with the brief `GET …/fix` shows. To `fix`: the agent fixes it
    and opens a pull request, and the finding becomes `accepted` (Being fixed). To `check`: it looks whether it is already
    fixed and changes nothing, and the finding stays as it is. To `talk`: the agent answers you about it and starts
    nothing you did not ask for there. For a finding that asks a question, `answers` is your
    yes to it; `note` is anything else you want to say to the agent. An agent that manages learning there sets the finding
    done itself; any other tells you, and you do. Only a person asks: an agent would be starting itself."""
    payload = payload or BrainOutputFixIn()
    out = _fixable_or_404(request, output_id)
    try:
        session, turn = fixes.start(out, user=request.user, slug=payload.agent, purpose=payload.purpose,
                                    answers=payload.answers, note=payload.note,
                                    initiator=who.for_request(request, via="brain-fix"))
    except fixes.FixRefusedError as e:
        kind = {403: TYPE_FORBIDDEN, 409: TYPE_CONFLICT}.get(e.status, TYPE_VALIDATION)
        title = {403: "Refused", 409: "It changed"}.get(e.status, "Invalid request")
        raise ProblemError(e.status, title, type_=kind,
                           detail=str(e)) from e
    out.refresh_from_db()
    return {"output": outputs_out(request.user, [out], as_person=True)[0], "session_id": str(session.pk),
            "session_url": scoped_url(session.workspace_id, f"/sessions/{session.pk}"),
            "turn_id": str(turn.pk) if turn else None}


@router.post("/brain/outputs/{output_id}/merge", response={200: BrainOutputOut, **refusals(403, 404, 422)},
             summary="Merge a duplicate finding into this one")
@gate("brain.manage", "self", kind="action")  # both outputs' audience's actors (findings.actor_may_set, actor.of)
def merge_outputs(request: HttpRequest, output_id: int, payload: BrainOutputMergeIn) -> dict:
    """Two findings that are one problem: fold `duplicate` into this one. This one takes its sightings (`seen` adds up),
    the sessions it came from and a note of it (`merged_from`); the duplicate's status becomes `duplicate`
    (`merged_into` this one), and a later repeat of its key folds here. Both must be of the same learner, workspace and
    subject, or of two project learners about one subject (`looks_like`), or a system learner's finding about one agent
    folded into its finding about the workspace; and yours to set by the rule that sets a status (`set_output_status`). Recorded in the workspace's log."""
    actor = actor_mod.of(request)
    user = actor.user
    acting = actor if actor.is_agent else None
    visible = outputs.visible_to(user, as_person=not actor.is_agent, acting=acting)
    found = {o.pk: o for o in BrainOutput.objects.select_related("capability", "status_by", "run")
             .filter(pk__in=[output_id, payload.duplicate], state=BrainOutput.ACTIVE,
                     workspace_id__in=wsvc.request_member_slugs(request))
             .filter(pk__in=visible.values("pk"))}
    keep, dup = found.get(output_id), found.get(payload.duplicate)
    if keep is None or dup is None:
        raise ProblemError(404, "No such output", type_=TYPE_NOT_FOUND)
    if not (findings.actor_may_set(actor, keep) and findings.actor_may_set(actor, dup)):
        raise ProblemError(403, "Only the people who act for its audience merge findings", type_=TYPE_FORBIDDEN)
    try:
        out = findings.merge(keep, dup, by=user, acting=actor.record() if actor.is_agent else None,
                             initiative=actor.initiative)
    except findings.MergeRefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    out.refresh_from_db()
    return outputs_out(user, [out], as_person=not actor.is_agent, acting=acting)[0]


@router.post("/brain/outputs/{output_id}/apart", response={200: BrainOutputOut, **refusals(403, 404, 422)},
             summary="Say two findings that look alike are different problems")
@gate("brain.manage", "self", kind="action")  # both outputs' audience's actors (findings.actor_may_set, actor.of)
def keep_outputs_apart(request: HttpRequest, output_id: int, payload: BrainOutputApartIn) -> dict:
    """For a pair offered as one problem (`looks_like`), or a finding merged into this one (`took_in`), which is taken
    out again with the status it had: they are two problems, and are never merged or offered again. Yours when you may
    set the status of both (`set_output_status`)."""
    actor = actor_mod.of(request)
    out, other = (_settable_or_refuse(request, actor, pk) for pk in (output_id, payload.other))
    if other.merged_into_id == out.pk:
        try:
            out = findings.split(out, other, by=actor.user, acting=actor.record() if actor.is_agent else None)
        except findings.MergeRefusedError as e:
            raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    elif not alike.apart(out, other, by=actor.user):
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail="those two were not offered as one problem")
    return outputs_out(actor.user, [out], as_person=not actor.is_agent, acting=actor if actor.is_agent else None)[0]


@router.post("/brain/outputs/{output_id}/restate", response={200: BrainOutputOut, **refusals(403, 404, 422)},
             summary="Correct an open finding: its judgment and its words")
@gate("brain.manage", "self", kind="action")  # its audience's actors (findings.actor_may_set, actor.of)
def restate_output(request: HttpRequest, output_id: int, payload: BrainRestateIn) -> dict:
    """Say an open finding again after checking it: how sure, the stakes, the next step and its prediction, and any of its
    words that were wrong. Its evidence, sightings and what was already marked are kept. Yours by the rule that sets a
    status (`set_output_status`), and recorded in its workspace's log."""
    actor = actor_mod.of(request)
    user = actor.user
    acting = actor if actor.is_agent else None
    out = _settable_or_refuse(request, actor, output_id)
    try:
        was = out.judgment or {}
        out = judgment.restate(out, payload.judgment.model_dump(mode="json"), title=payload.title, body=payload.body)
    except judgment.JudgmentError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    findings.record_restated(out, was, by=user, acting=actor.record() if actor.is_agent else None,
                             fields=sorted(payload.body), titled=bool(payload.title.strip()))
    return outputs_out(user, [out], as_person=not actor.is_agent, acting=acting)[0]


@router.post("/brain/outputs/{output_id}/uncount", response={200: BrainUncountOut, **refusals(403, 404, 422)},
             summary="Take a session out of a finding's count")
@gate("brain.manage", "self", kind="action")  # its audience's actors (findings.actor_may_set, actor.of)
def uncount_output(request: HttpRequest, output_id: int, payload: BrainUncountIn) -> dict:
    """A session was counted as this finding's problem happening and it was not (it only went through the finding, say):
    stop counting it. It leaves the finding's sessions and people, and its quotes leave the evidence. A sighting (`seen`,
    `sightings`, `last_seen_at`) goes only when nothing else is behind it; one that stays is named in `left` with why. A
    removal of that session still reaches the finding. Any status; not a merged one, nor its only session (dismiss it
    instead). Its title and words stay: correct those with `restate_output`. Yours by the rule that sets a status
    (`set_output_status`), and recorded in its workspace's log."""
    actor = actor_mod.of(request)
    acting = actor if actor.is_agent else None
    out = _settable_or_refuse(request, actor, output_id)
    try:
        did = uncount.uncount(out, payload.session_id, why=payload.why, by=actor.user,
                              acting=actor.record() if actor.is_agent else None)
    except uncount.UncountRefusedError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    return {"output": outputs_out(actor.user, [did.output], as_person=not actor.is_agent, acting=acting)[0],
            "changed": did.changed, "dropped": did.dropped, "left": did.left}


def _cited(user, rows) -> tuple[dict, dict, dict]:
    """Each output's cited sessions (`OutputLineage`), of those the ones `user` reads through legs 1 to 6, by id
    with a scrubbed title, and each output's (source id, session id) pairs, so its evidence can name a session only
    where `named` already does. Three reads for a whole page."""
    cited: dict[str, list] = {}
    by_source: dict[str, list] = {}
    for oid, src, sid in (OutputLineage.objects.filter(output_kind=cascade.OUTPUT_KIND,
                                                       output_id__in=[str(o.pk) for o in rows],
                                                       source__session_id__isnull=False, cited=True)
                          .values_list("output_id", "source_id", "source__session_id")):
        cited.setdefault(oid, []).append(sid)
        by_source.setdefault(oid, []).append((src, sid))
    every = {s for ids in cited.values() for s in ids}
    readable = access.readable_ids(user, every)
    named = {s.pk: {"session_id": s.pk, "workspace": s.workspace_id, "title": redact.redact_text(s.title or "")[0]}
             for s in Session.objects.filter(pk__in=readable).only("pk", "workspace_id", "title")}
    return cited, named, by_source
