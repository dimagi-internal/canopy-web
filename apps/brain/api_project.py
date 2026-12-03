"""How ready a project is for learning (`GET /api/brain/workspaces/{slug}/projects/{handle}/learning/`): the one read a
project's people and agents need to set it up, run it and see why a session is not read. Counts and settings only, never
a session, a title or a person."""
from __future__ import annotations

from collections import Counter

from django.http import HttpRequest
from ninja import Router

from apps.agents.models import AgentProject
from apps.agents.services.projects import may_read_project
from apps.api.auth import session_auth
from apps.api.errors import TYPE_NOT_FOUND, ProblemError, refusals
from apps.api.route_gates import gate
from apps.workspaces.gates import membership_or_404

from . import actor as actor_mod
from . import eligibility, learning_reads, reading, registry, targets
from .api_manage import WHY, may_manage_target, target_out
from .models import PROJECT, BrainCapability, BrainRun, BrainSource, BrainTarget, SourceLink
from .schemas import ProjectLearningOut

router = Router(auth=session_auth, tags=["brain"])

#: The learner whose rule `eligible` and `blocked` are judged by, and how many tied sessions are judged.
LEARNER, MAX_JUDGED = "project-learning", 500


def _tied(project: AgentProject, tier: str):
    return BrainSource.objects.filter(session__workspace_id=project.workspace_id, pk__in=SourceLink.objects.filter(
        subject_type=SourceLink.PROJECT_SUBJECT, subject=str(project.pk), tier=tier).values("source_id"))


def _due(target: BrainTarget) -> int:
    subject, scope = targets.subject_of(target)
    cap = target.capability
    return reading.candidates(BrainRun(
        capability=cap, subject_type="project", subject=str(subject.pk), purpose=(cap.purposes or [""])[0], scope=scope,
        target=target)).count()


def readiness(project: AgentProject) -> dict:
    """What the project has to learn from, and what stops the rest, as counts."""
    cap = BrainCapability.objects.filter(slug=LEARNER).first()
    purpose = (cap.purposes or [""])[0] if cap is not None else ""
    blocked: Counter = Counter()
    ok = 0
    for source in _tied(project, SourceLink.CORE).order_by("-pk")[:MAX_JUDGED]:
        verdict = eligibility.explain(source, cap, purpose)
        if verdict.ok:
            ok += 1
        else:
            blocked[verdict.reason if verdict.reason.startswith("sealed") else verdict.reason.partition(":")[0]] += 1
    return {"core": _tied(project, SourceLink.CORE).count(), "adjacent": _tied(project, SourceLink.ADJACENT).count(),
            "candidate": _tied(project, SourceLink.CANDIDATE).count(), "eligible": ok,
            "blocked": [{"reason": code, "sessions": n, "explanation": WHY.get(code, code).format(who="someone in it")}
                        for code, n in blocked.most_common()]}


@router.get("/brain/workspaces/{slug}/projects/{handle}/learning/",
            response={200: ProjectLearningOut, **refusals(403, 404)},
            summary="Whether a project is set up for learning, and what stops a session being read")
@gate("member")  # a project you read; counts and settings only, never a session or a person
def project_learning(request: HttpRequest, slug: str, handle: str) -> dict:
    """For a project you read: whether learning reads are on there, the learners that can run for it and which agents
    may run them, its targets (its own, and joint ones that include it) with what each has due, how many sessions are
    tied to it and how many a run may read, why the rest are not read (counts by reason), and whether you may aim a
    learner at it. Its lead and admins may, and a member agent of it working for one of them."""
    m = membership_or_404(request.user, slug)
    project = (AgentProject.objects.filter(workspace=m.workspace, handle=handle.lower(),
                                           visibility=AgentProject.WORKSPACE).select_related("agent").first())
    if project is None or not may_read_project(request.user, project):
        raise ProblemError(404, "No such project", type_=TYPE_NOT_FOUND)
    actor = actor_mod.resolve(request)[0]
    can = actor is not None and may_manage_target(actor, project.workspace_id, project)
    reads = learning_reads.effective(project.workspace_id)
    learners = [{"slug": c.slug, "name": c.name, "enabled": c.enabled,
                 "operators": [a.slug for a in registry.placed(c, project.workspace_id)]}
                for c in BrainCapability.objects.filter(purpose_class=PROJECT).exclude(entry="")
                .prefetch_related("operators").order_by("slug")]
    rows = (BrainTarget.objects.filter(project=project) | BrainTarget.objects.filter(includes=project)).distinct()
    aimed = []
    for t in rows.select_related("capability", "project", "schedule__agent", "created_by").order_by("pk"):
        if t.project_id != project.pk and not may_read_project(request.user, t.project):
            continue
        last = BrainRun.objects.filter(target=t).order_by("-pk").first()
        manages = actor is not None and may_manage_target(actor, t.workspace_id, t.project)
        aimed.append({**target_out(t, can_manage=manages, last=last), "due": _due(t), "why_not": targets.why_not(t)})
    return {"workspace": project.workspace_id, "project": project.handle, "learning_reads": reads.on,
            "can_manage": can, "learners": learners, "targets": aimed, "sessions": readiness(project)}
