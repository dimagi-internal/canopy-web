"""How ready a project is for learning (`GET /api/brain/workspaces/{slug}/projects/{handle}/learning/`): the one read a
project's people and agents need to set it up, run it and see why a session is not read. Counts and settings only, never
a session, a title or a person."""
from __future__ import annotations

from collections import Counter

from django.db.models import Q
from django.http import HttpRequest
from ninja import Router

from apps.agents import project_members
from apps.agents.models import AgentProject
from apps.agents.services.projects import may_read_project
from apps.api.auth import session_auth
from apps.api.errors import TYPE_FORBIDDEN, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.events import audit
from apps.workspaces.gates import membership_or_404

from . import actor as actor_mod
from . import associate, eligibility, groups, learning_reads, reading, registry, runs, targets
from .api_manage import WHY, may_change_target, may_manage_target, target_out
from .models import PROJECT, BrainCapability, BrainRun, BrainSource, BrainTarget, ProjectSignature, SourceLink
from .schemas import ProjectLearningAudienceIn, ProjectLearningNamesIn, ProjectLearningOut

router = Router(auth=session_auth, tags=["brain"])

#: The learner whose rule `eligible` and `blocked` are judged by, and how many tied sessions are judged.
LEARNER, MAX_JUDGED = "project-learning", 500


def _tied(project: AgentProject, tier: str):
    return BrainSource.objects.filter(session__workspace_id=project.workspace_id, pk__in=SourceLink.objects.filter(
        subject_type=SourceLink.PROJECT_SUBJECT, subject=str(project.pk), tier=tier).values("source_id"))


def _due(target: BrainTarget) -> int:
    subject, scope = targets.subject_of(target)
    cap = target.capability
    kind, key = runs.subject_of(cap, subject, scope)
    return reading.candidates(BrainRun(capability=cap, subject_type=kind, subject=key, purpose=(cap.purposes or [""])[0],
                                       scope=scope, target=target)).count()


def aimed(request: HttpRequest, actor, rows) -> list[dict]:
    """Targets of a project or a learning group the caller reads, with what each would read now."""
    out = []
    for t in rows.select_related("capability", "project", "group", "schedule__agent", "created_by").order_by("pk"):
        last = BrainRun.objects.filter(target=t).order_by("-pk").first()
        out.append({**target_out(t, can_manage=actor is not None and may_change_target(actor, t), last=last),
                    "due": _due(t), "why_not": targets.why_not(t)})
    return out


def readiness(project: AgentProject, *, reasons: bool) -> dict:
    """What the project has to learn from, and what stops the rest, as counts. Why sessions are not read is shown
    only to those who may manage the project's learning (`reasons`): to any reader of a small project "one session:
    someone took it out" names that someone by elimination, as `state` keeps removal counts to those who hold
    `logs.read`."""
    cap = BrainCapability.objects.filter(slug=LEARNER).first()
    purpose = (cap.purposes or [""])[0] if cap is not None else ""
    blocked: Counter = Counter()
    core = list(_tied(project, SourceLink.CORE).order_by("-pk")[:MAX_JUDGED])
    ok = set(eligibility.eligible_sources(cap, purpose, among=Q(pk__in=[s.pk for s in core]))
             .values_list("pk", flat=True)) if cap is not None else set()
    for source in core if reasons else []:             # only the ones stopped are asked why, and only when it is shown
        if source.pk in ok:
            continue
        verdict = eligibility.explain(source, cap, purpose)
        if not verdict.ok:
            blocked[verdict.reason if verdict.reason.startswith("sealed") else verdict.reason.partition(":")[0]] += 1
    shown = [{"reason": code, "sessions": n, "explanation": WHY.get(code, code).format(who="someone in it")}
             for code, n in blocked.most_common()] if reasons else []
    return {"core": _tied(project, SourceLink.CORE).count(), "adjacent": _tied(project, SourceLink.ADJACENT).count(),
            "candidate": _tied(project, SourceLink.CANDIDATE).count(), "eligible": len(ok),
            "blocked": shown}


def _project(request: HttpRequest, slug: str, handle: str) -> AgentProject:
    """A workspace project the caller reads, or 404."""
    m = membership_or_404(request.user, slug)
    project = (AgentProject.objects.filter(workspace=m.workspace, handle=handle.lower(),
                                           visibility=AgentProject.WORKSPACE).select_related("agent").first())
    if project is None or not may_read_project(request.user, project):
        raise ProblemError(404, "No such project", type_=TYPE_NOT_FOUND)
    return project


@router.get("/brain/workspaces/{slug}/projects/{handle}/learning/",
            response={200: ProjectLearningOut, **refusals(403, 404)},
            summary="Whether a project is set up for learning, and what stops a session being read")
@gate("member")  # a project you read; counts and settings only, never a session or a person
def project_learning(request: HttpRequest, slug: str, handle: str) -> dict:
    """For a project you read: whether learning reads are on there, the learners that can run for it and which agents
    may run them, its targets (its own, and those of the learning groups it is in) with what each has due, how many sessions are
    tied to it and how many a run may read, why the rest are not read (counts by reason), and whether you may aim a
    learner at it. Its lead and admins may, and a member agent of it working for one of them."""
    return _out(request, _project(request, slug, handle))


def _out(request: HttpRequest, project: AgentProject) -> dict:
    actor = actor_mod.resolve(request)[0]
    can = actor is not None and may_manage_target(actor, project.workspace_id, project)
    reads = learning_reads.effective(project.workspace_id)
    learners = [{"slug": c.slug, "name": c.name, "enabled": c.enabled,
                 "operators": [a.slug for a in registry.placed(c, project.workspace_id)]}
                for c in BrainCapability.objects.filter(purpose_class=PROJECT).exclude(entry="")
                .prefetch_related("operators").order_by("slug")]
    in_groups = groups.readable(request.user).filter(members__project=project, members__left_at__isnull=True)
    rows = BrainTarget.objects.filter(Q(project=project) | Q(group__in=in_groups.values("pk")))
    sig = ProjectSignature.objects.filter(project=project).first()
    return {"workspace": project.workspace_id, "project": project.handle,
            "people_only": project.learning_people_only, "learning_reads": reads.on,
            "can_manage": can, "names": list(sig.name_terms) if sig is not None else [],
            "learners": learners, "targets": aimed(request, actor, rows),
            "sessions": readiness(project, reasons=can)}


@router.put("/brain/workspaces/{slug}/projects/{handle}/learning/names",
            response={200: ProjectLearningOut, **refusals(403, 404, 422)},
            summary="Name the words that mark a session as this project's (its lead and admins)")
@gate("brain.manage", setting=True)  # a manager of its workspace or above, or the project's (may_manage_target)
def set_project_names(request: HttpRequest, slug: str, handle: str, payload: ProjectLearningNamesIn) -> dict:
    """How a project with no linked sessions yet finds them: the words its work goes by (`MBW`, `mother baby wellness`),
    the whole list each time. A session whose title, branch or working folder has one as whole words becomes a
    candidate of the project within minutes; a run of `project-link-judge` aimed at the project then rules on the ones
    everyone in agreed to for project learning. Nothing a session says is looked at."""
    project = _project(request, slug, handle)
    actor = actor_mod.of(request)
    if not may_manage_target(actor, project.workspace_id, project):
        raise ProblemError(403, f"Only the lead and admins of {project.handle}, or the owners and admins of "
                           f"{project.workspace_id}, name its sessions", type_=TYPE_FORBIDDEN)
    names = sorted({" ".join(n.split()).lower() for n in payload.names} - {""})
    bad = [n for n in names if not 2 <= len(n) <= 60 or n in associate._STOP_TERMS]
    if bad:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                           detail=f"too short, too long or too common to mark one project: {', '.join(bad)}")
    was = ProjectSignature.objects.filter(project=project).first()
    before = list(was.name_terms) if was is not None else []
    associate.set_names(project, names)
    actor_mod.note(request, actor)
    audit.note_change(scope=f"project:{project.pk}/learning_names", before={"names": before}, after={"names": names},
                      workspace=project.workspace, summary=f"{actor.label} named the sessions of {project.address}")
    return _out(request, project)


@router.put("/brain/workspaces/{slug}/projects/{handle}/learning/audience",
            response={200: ProjectLearningOut, **refusals(403, 404, 422)},
            summary="Who reads what is learned about a project: everyone who reads it, or only its people")
@gate("brain.manage", setting=True)  # keeping it in: as naming its sessions; opening it: its lead, admins or an owner
def set_project_learning_audience(request: HttpRequest, slug: str, handle: str,
                                  payload: ProjectLearningAudienceIn) -> dict:
    """`people_only` keeps what learning makes about this project, and the sessions tied to it, to its people: its
    lead, those added to it by name and its agents' logins. Whoever may aim a learner at it may turn that on. Turning
    it off lets everyone who reads the project read them, so only its lead, an admin on it or an owner of its workspace
    may, never an agent."""
    project = _project(request, slug, handle)
    actor = actor_mod.of(request)
    if not may_manage_target(actor, project.workspace_id, project):
        raise ProblemError(403, f"Only the lead and admins of {project.handle}, or the owners and admins of "
                           f"{project.workspace_id}, choose who reads its learning", type_=TYPE_FORBIDDEN)
    if payload.people_only and project.owner_user_id is None:
        raise ProblemError(422, "Give the project a lead first", type_=TYPE_VALIDATION,
                           detail="with no lead, nobody could change who reads its learning from inside the project")
    if (project.learning_people_only and not payload.people_only
            and (actor.is_agent or not project_members.may_manage(project, actor.user))):
        raise ProblemError(403, "Only the project's lead, an admin on it or an owner of its workspace lets everyone "
                           "read its learning", type_=TYPE_FORBIDDEN)
    before = project.learning_people_only
    AgentProject.objects.filter(pk=project.pk).update(learning_people_only=payload.people_only)
    project.learning_people_only = payload.people_only
    actor_mod.note(request, actor)
    audit.note_change(scope=f"project:{project.pk}/learning_audience", before={"people_only": before},
                      after={"people_only": payload.people_only}, workspace=project.workspace,
                      summary=f"{actor.label} set who reads what is learned about {project.address}")
    return _out(request, project)
