"""Learning groups (`groups.py`): several projects of a workspace learned from together. A group is read by whoever reads
every project it has held, and a project is put in one only by someone who may aim a learner at that project."""
from __future__ import annotations

from django.http import HttpRequest
from django.utils.text import slugify
from ninja import Router, Status

from apps.agents.models import AgentProject
from apps.api.auth import session_auth
from apps.api.errors import TYPE_FORBIDDEN, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.events import audit
from apps.workspaces.gates import membership_or_404

from . import actor as actor_mod
from . import groups
from .api_manage import manages_group, may_manage_target
from .api_project import aimed
from .models import LearningGroup
from .schemas import LearningGroupIn, LearningGroupOut, LearningGroupPatch

router = Router(auth=session_auth, tags=["brain"])


def _invalid(detail: str) -> ProblemError:
    return ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=detail)


def _may_manage(actor, group: LearningGroup) -> bool:
    return actor is not None and (actor.may_manage(group.workspace_id) or manages_group(actor, group))


def _out(request: HttpRequest, group: LearningGroup) -> dict:
    actor = actor_mod.resolve(request)[0]
    read = {p.pk for p in groups.projects_of(group)}
    return {"workspace": group.workspace_id, "handle": group.handle, "name": group.name, "about": group.about,
            "projects": [{"handle": p.handle, "name": p.name, "read": p.pk in read} for p in groups.current(group)],
            "can_manage": _may_manage(actor, group), "targets": aimed(request, actor, group.targets.all())}


def _shown(group: LearningGroup) -> dict:
    """What its audit records: its own settings."""
    return {"name": group.name, "about": group.about, "projects": [p.handle for p in groups.current(group)]}


def _managed(request: HttpRequest, slug: str, handle: str) -> tuple[LearningGroup, actor_mod.Actor]:
    """A group the caller may change. The workspace's managers find one they cannot read too (a project of it was
    deleted), so it can still be put right."""
    actor = actor_mod.of(request)
    workspace = membership_or_404(request.user, slug).workspace
    group = LearningGroup.objects.filter(workspace=workspace, handle=handle.lower()).first()
    if group is None or not (actor.may_manage(workspace.slug)
                             or groups.readable(request.user).filter(pk=group.pk).exists()):
        raise ProblemError(404, "No such learning group", type_=TYPE_NOT_FOUND)
    if not _may_manage(actor, group):
        raise ProblemError(403, f"Only the lead and admins of a project in {group.handle}, or the owners and admins of "
                           f"{group.workspace_id}, change it", type_=TYPE_FORBIDDEN)
    return group, actor


def _projects(actor, workspace: str, handles, *, already=()) -> list[AgentProject]:
    """The workspace projects named. One not in the group yet (`already`) must be one `actor` may aim a learner at."""
    names = sorted({h.strip().lower() for h in handles if h.strip()})
    found = {p.handle: p for p in AgentProject.objects.filter(workspace_id=workspace, handle__in=names,
                                                              visibility=AgentProject.WORKSPACE)}
    missing = [n for n in names if n not in found]
    if missing:
        raise _invalid(f"no workspace project {', '.join(missing)} in {workspace}")
    held = {p.pk for p in already}
    refused = [p.handle for p in found.values() if p.pk not in held and not may_manage_target(actor, workspace, p)]
    if refused:
        raise ProblemError(403, f"Only the lead and admins of {', '.join(sorted(refused))}, or the owners and admins of "
                           f"{workspace}, put it in a learning group", type_=TYPE_FORBIDDEN)
    return [found[n] for n in names]


@router.get("/brain/workspaces/{slug}/groups/", response={200: list[LearningGroupOut], **refusals(404)},
            summary="The learning groups of a workspace")
@gate("member")  # those all of whose projects you read (groups.readable)
def list_learning_groups(request: HttpRequest, slug: str) -> list[dict]:
    """Groups of projects learned from together, to find what spans them, each with its projects and the learners aimed at
    it. Those you read: you read every project in them."""
    m = membership_or_404(request.user, slug)
    return [_out(request, g) for g in groups.readable(request.user).filter(workspace=m.workspace).order_by("handle")]


@router.post("/brain/workspaces/{slug}/groups/", response={200: LearningGroupOut, **refusals(403, 404, 422)},
             summary="Group projects to learn from them together")
@gate("brain.manage", setting=True)  # a manager of its workspace or above, or of every project named
def create_learning_group(request: HttpRequest, slug: str, payload: LearningGroupIn) -> dict:
    """A learning group is a name, what to look for, and two or more workspace projects: no board, people or files, and
    each project keeps its own learning. Nothing runs until a learner is aimed at it (`add_learning_target` with `group`).
    You must be able to aim a learner at each project: its lead or admins, a member agent of it working for one, or the
    workspace's owners and admins."""
    workspace = membership_or_404(request.user, slug).workspace
    actor = actor_mod.of(request)
    handle = slugify(payload.handle or payload.name)[:60].strip("-")
    if not handle:
        raise _invalid("give it a handle of letters, digits and dashes")
    try:
        group = groups.create(workspace=workspace, handle=handle, name=payload.name.strip(), about=payload.about.strip(),
                              projects=_projects(actor, workspace.slug, payload.projects), by=actor.user)
    except groups.GroupRefusedError as e:
        raise _invalid(str(e)) from e
    actor_mod.note(request, actor)
    audit.note_change(scope=f"learning-group:{group.pk}", before=None, after=_shown(group), workspace=workspace,
                      summary=f"{actor.label} made the learning group {workspace.slug}/{group.handle}")
    return _out(request, group)


@router.patch("/brain/workspaces/{slug}/groups/{handle}/", response={200: LearningGroupOut, **refusals(403, 404, 422)},
              summary="Change a learning group's name, what it looks for or its projects")
@gate("brain.manage", setting=True)  # a manager of its workspace or above, or of a project in it (manages_group)
def update_learning_group(request: HttpRequest, slug: str, handle: str, payload: LearningGroupPatch) -> dict:
    """The lead and admins of any project in it may change it; a project put in must be one you may aim a learner at.
    What was found while a project was in it stays readable only to people who read that project."""
    group, actor = _managed(request, slug, handle)
    before = _shown(group)
    try:
        if payload.projects is not None:
            groups.set_projects(group, _projects(actor, group.workspace_id, payload.projects,
                                                 already=groups.current(group)), by=actor.user)
    except groups.GroupRefusedError as e:
        raise _invalid(str(e)) from e
    if payload.name is not None:
        group.name = payload.name.strip() or group.name
    if payload.about is not None:
        group.about = payload.about.strip()
    group.save(update_fields=["name", "about"])
    actor_mod.note(request, actor)
    audit.note_change(scope=f"learning-group:{group.pk}", before=before, after=_shown(group), workspace=group.workspace,
                      summary=f"{actor.label} changed the learning group {group.workspace_id}/{group.handle}")
    return _out(request, group)


@router.delete("/brain/workspaces/{slug}/groups/{handle}/", response={204: None, **refusals(403, 404)},
               summary="Delete a learning group, its targets and what it found")
@gate("brain.manage", setting=True)  # a manager of its workspace or above, or of a project in it (manages_group)
def delete_learning_group(request: HttpRequest, slug: str, handle: str):
    """Its projects and their own learning are untouched. Its targets stop, and its findings are withdrawn."""
    group, actor = _managed(request, slug, handle)
    actor_mod.note(request, actor)
    audit.note_change(scope=f"learning-group:{group.pk}", before=_shown(group), after=None, workspace=group.workspace,
                      summary=f"{actor.label} deleted the learning group {group.workspace_id}/{group.handle}")
    groups.delete(group)
    return Status(204, None)
