"""A project's files over REST: read them, draft a change, publish, discard, roll back.

The rules are `project_files` (module docstring): the people and agents the project's vault
opens to draft, publish and roll back, because what is published runs in its member agents'
turns with that vault. Doc: `docs/architecture/project-files.md`.
"""
from __future__ import annotations

import logging

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, TYPE_FORBIDDEN, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.events import audit
from apps.events import services as events
from apps.harness import act_as, acting_person
from apps.passkeys import stepup
from apps.tokens import kinds
from apps.workspaces import links

from . import project_files as pf
from . import project_members, specialty_upkeep
from .gates import project_ws_or_404
from .models import Agent, ProjectFilesRevision
from .schemas import (
    ProjectFileOut,
    ProjectFilesDraftIn,
    ProjectFilesOut,
    ProjectFilesPublishIn,
    ProjectFilesRevisionOut,
    ProjectFilesRevisionSummaryOut,
    ProjectFilesRollbackIn,
    ProjectFilesSettingsIn,
)

router = Router(auth=session_auth, tags=["projects"])
logger = logging.getLogger(__name__)

_TYPES = {404: TYPE_NOT_FOUND, 403: TYPE_FORBIDDEN, 409: TYPE_CONFLICT, 422: TYPE_VALIDATION}
_BASE = "/workspace-projects/{workspace}/{handle}/files"


def _problem(exc: pf.Refused) -> ProblemError:
    members = {"error": exc.code} if exc.code else {}
    if exc.problems:
        members["problems"] = exc.problems
    return ProblemError(exc.status, str(exc), type_=_TYPES.get(exc.status, TYPE_CONFLICT), members=members)


# --- who writes a project's files: the people and agents its vault already opens to ----------------
#
# Drafting and publishing are both open to exactly the set the project's vault opens to: its people
# (lead, members, admins, an owner of its workspace), acting as themselves or through an act-as-you
# permission, and the logins of its lead agent and member agents, whose turns already receive the
# vault. Nobody outside that set can write code that runs with secrets they could not already read.
# Within it, `project_files.person_publishes` decides whether an agent may publish too.

PERSON, AGENT = "person", "agent"


def _writer(request: HttpRequest, project):
    """`(PERSON, grant)`, `(AGENT, agent)`, or why the caller may not write the project's files (a str)."""
    got = acting_person.person_or_act_as(request)
    if not isinstance(got, str):
        user, grant = got
        if project_members.is_member(project, user) or project_members.may_manage(project, user):
            return PERSON, grant
        return "not_on_project"
    cred = getattr(request, "auth_credential", None) or {}
    user = request.user
    if (got in ("agent_login", "turn_login", "turn", "on_behalf") and getattr(user, "is_authenticated", False)
            and kinds.kind_of(cred) in (kinds.KINDS[kinds.PAT], kinds.KINDS[kinds.OAUTH])):
        agent = Agent.objects.filter(user_id=user.pk).first()
        if agent is not None:
            return (AGENT, agent) if pf.is_working_agent(project, agent) else "agent_not_on_project"
    return got


def _may_write(request: HttpRequest, project) -> bool:
    return not isinstance(_writer(request, project), str)


def _may_publish(request: HttpRequest, project) -> bool:
    w = _writer(request, project)
    return not isinstance(w, str) and (w[0] == PERSON or pf.agent_may_publish(project, w[1], request.user))


def _publisher(request: HttpRequest, workspace: str, handle: str):
    """`(project, kind, who)` when the caller may publish (or roll back) the project's files; else 403.

    One of the project's people (as themselves, or an agent acting as them under an act-as-you
    permission), or its lead or a member agent's own login unless only a person publishes here
    (`project_files.person_publishes`). Never a conversation's caller token, a runner, or anyone
    outside the set the project's vault opens to."""
    project = project_ws_or_404(request, workspace, handle)
    w = _writer(request, project)
    if isinstance(w, str):
        raise ProblemError(403, "publishing a project's files takes one of the people or agents its vault opens to: "
                           "its lead, members and admins, an owner of its workspace, or its lead and member agents",
                           type_=TYPE_FORBIDDEN, members={"error": "not_a_publisher", "reason": w})
    kind, who = w
    if kind == AGENT and pf.person_publishes(project):
        raise ProblemError(403, f"only a person publishes {project.address}'s files: its people chose to review "
                           "each change (they can change that on the project page)",
                           type_=TYPE_FORBIDDEN, members={"error": "not_a_publisher", "reason": "person_publishes"})
    if kind == AGENT and not pf.agent_may_publish(project, who, request.user):
        raise ProblemError(403, f"{project.address} is a specialty other agents work from, so its lead agent or its "
                           "people publish its files; your draft waits for them",
                           type_=TYPE_FORBIDDEN, members={"error": "not_a_publisher", "reason": "lead_publishes"})
    if kind == PERSON and who is not None:
        audit.note_acting(request, {"agent": act_as.actor(who), "act_as_grant": str(who.pk),
                                    "for_id": who.person_id, "for": who.person.email})
    return project, kind, who


def _record_agent_publish(project, rev, agent, *, what: str) -> None:
    """An agent changed the code that runs with the project's vault: record it as an event on
    the workspace, with the change a click away. No email: a mail per publish tells the project's
    people nothing the files tab (every revision, to review or roll back) does not. Never raises."""
    url = links.scoped_url(project.workspace, f"/projects/{project.handle}") + "#files"
    summary = f"{agent.display_name} {what} revision {rev.number} of {project.address}'s files"
    try:
        events.record([{"source": "agents.project_files", "kind": "project.files.published_by_agent",
                        "level": "info", "key": f"{project.pk}:{rev.number}", "summary": summary,
                        "payload": {"project": project.address, "revision": rev.number, "agent": agent.slug,
                                    "message": rev.message[:500], "url": url}}], workspace=project.workspace)
    except Exception:  # noqa: BLE001 — the record must not undo the publish
        logger.exception("project files: could not record %s", summary)


def _who(user) -> str:
    return getattr(user, "email", "") or ""


def _revision_out(rev: ProjectFilesRevision) -> ProjectFilesRevisionOut:
    base = rev.parent if rev.parent_id else None
    return ProjectFilesRevisionOut(
        number=rev.number, status=rev.status, message=rev.message, root_sha256=rev.root_sha256,
        commit=rev.commit, author=_who(rev.author_user),
        author_agent=rev.author_agent.slug if rev.author_agent_id else None,
        published_by=_who(rev.published_by) or None,
        published_at=rev.published_at.isoformat() if rev.published_at else None,
        created_at=rev.created_at.isoformat(),
        files=[{"path": p, "size": int(e.get("size") or 0), "sha256": e.get("sha256") or ""}
               for p, e in sorted((rev.tree or {}).items())],
        changes=pf.changes_between(base, rev))


@router.get(f"{_BASE}/", response=ProjectFilesOut,
            summary="A project's files: the live revision, the draft waiting to be published, and its skills")
@gate("member")
def get_project_files(request: HttpRequest, workspace: str, handle: str) -> ProjectFilesOut:
    """The draft is shown to those who may change the project; everyone who reads the
    project sees the live files."""
    project = project_ws_or_404(request, workspace, handle)
    live_rev = pf.live(project)
    editor = _may_write(request, project)
    pending = pf.draft(project) if editor else None
    return ProjectFilesOut(
        project=project.address, live=_revision_out(live_rev) if live_rev else None,
        draft=_revision_out(pending) if pending else None,
        skills=[{"name": n, **e} for n, e in sorted(pf.skills(live_rev).items())],
        may_draft=editor, may_publish=_may_publish(request, project), policy=list(pf.EDITABLE_GLOBS),
        person_publishes=pf.person_publishes(project), person_publishes_set=project.files_person_publishes,
        may_set_person_publishes=_may_set(request, project),
        use=specialty_upkeep.use(project) if project.is_specialty else None)


@router.get(f"{_BASE}/revisions/", response=list[ProjectFilesRevisionSummaryOut],
            summary="Every revision of a project's files, newest first")
@gate("member")
def list_project_file_revisions(request: HttpRequest, workspace: str, handle: str
                                ) -> list[ProjectFilesRevisionSummaryOut]:
    project = project_ws_or_404(request, workspace, handle)
    rows = ProjectFilesRevision.objects.filter(project=project).select_related("author_user", "published_by")
    if not _may_write(request, project):
        rows = rows.exclude(status__in=(pf.DRAFT, pf.DISCARDED))
    return [ProjectFilesRevisionSummaryOut(
        number=r.number, status=r.status, message=r.message, author=_who(r.author_user),
        published_by=_who(r.published_by) or None,
        published_at=r.published_at.isoformat() if r.published_at else None,
        created_at=r.created_at.isoformat()) for r in rows]


@router.get(f"{_BASE}/content", response={200: ProjectFileOut, **refusals(404)},
            summary="One file of a project, from its live files or a given revision")
@gate("member")
def get_project_file(request: HttpRequest, workspace: str, handle: str, path: str,
                     revision: int | None = None) -> ProjectFileOut:
    """`revision` omitted reads the live files. A draft or discarded revision is read only
    by those who may change the project."""
    project = project_ws_or_404(request, workspace, handle)
    rev = pf.revision(project, revision) if revision is not None else pf.live(project)
    if rev is not None and rev.status in (pf.DRAFT, pf.DISCARDED) and not _may_write(request, project):
        rev = None
    data = pf.read(rev, path) if rev is not None else None
    if data is None:
        raise HttpError(404, f"{project.address} has no file {path!r}"
                        + (f" in revision {revision}" if revision is not None else " live"))
    return ProjectFileOut(path=path, revision=rev.number, content=data.decode("utf-8", errors="replace"))


@router.put(f"{_BASE}/draft", response={200: ProjectFilesRevisionOut, **refusals(403, 409, 422)},
            summary="Make a project's draft of its files, or add to the one waiting")
# the people and agents its vault opens to (`_writer`): a person on it, or its lead or a member agent's login
@gate("agent-login", "self", "project-member", kind="content")
def put_project_files_draft(request: HttpRequest, workspace: str, handle: str,
                            payload: ProjectFilesDraftIn) -> ProjectFilesRevisionOut:
    """`{base, changes: [{path, content | null}], message, onto?}`: the changes are made on the
    live revision `base` (0 while nothing is live). One draft waits at a time: when there is
    one already, name it in `onto` to add your changes to it, or discard it first (409
    `draft_waiting` says whose it is). A specialty's draft that you may not publish becomes a
    task for its lead agent. Written by the people and agents the project's vault opens to:
    its lead, members and admins, an owner of its workspace, and its lead and member agents.
    Nothing runs until it is published. Every file is held to the policy
    (`policy` on `GET …/files/`): text only, no executable, nothing shaped like a secret."""
    project = project_ws_or_404(request, workspace, handle)
    why = _writer(request, project)
    if isinstance(why, str):
        raise ProblemError(403, "a project's files are written by the people and agents its vault opens to: its lead, "
                           "members and admins, an owner of its workspace, and its lead and member agents",
                           type_=TYPE_FORBIDDEN, members={"error": "not_a_writer", "reason": why})
    try:
        rev = pf.create_draft(project, base=payload.base, message=payload.message, by=request.user,
                              changes=[c.model_dump() for c in payload.changes], onto=payload.onto)
    except pf.Refused as exc:
        raise _problem(exc) from None
    if not _may_publish(request, project):
        specialty_upkeep.draft_waits(project, rev, request.user)
    return _revision_out(rev)


@router.post(f"{_BASE}/draft/{{number}}/publish", response={200: ProjectFilesRevisionOut,
                                                             **refusals(403, 404, 409)},
             summary="Publish a project's draft of its files")
# the people and agents its vault opens to; an agent only where a person does not publish (`_publisher`)
@gate("project-member", "agent-login", setting=True, step_up=True)  # browser: + step-up; a PAT allowed
def publish_project_files(request: HttpRequest, workspace: str, handle: str, number: int,
                          payload: ProjectFilesPublishIn) -> ProjectFilesRevisionOut:
    """What is published runs in the project's member agents' turns, with every vault
    attached to the project, so it is published only by the people and agents those vaults
    already open to: a person on it, or its lead or a member agent unless the project has
    only a person publish when its people turn that on
    (`person_publishes`, off by default). An agent's publish is recorded as a workspace event."""
    project, kind, who = _publisher(request, workspace, handle)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    before = pf.live(project)
    try:
        rev = pf.publish(project, number, by=request.user, expect_root=payload.expect_root)
    except pf.Refused as exc:
        raise _problem(exc) from None
    audit.note_change(scope=f"project:{project.address}/files",
                      before={"revision": before.number, "root_sha256": before.root_sha256} if before else None,
                      after={"revision": rev.number, "root_sha256": rev.root_sha256}, workspace=project.workspace,
                      summary=f"published revision {rev.number} of {project.address}'s files")
    if kind == AGENT:
        _record_agent_publish(project, rev, who, what="published")
    specialty_upkeep.draft_settled(project, request.user, published=True)
    return _revision_out(rev)


@router.delete(f"{_BASE}/draft/{{number}}", response={200: ProjectFilesRevisionOut, **refusals(403, 404, 409)},
               summary="Discard a project's draft of its files")
# its author, or whoever may publish it
@gate("agent-login", "self", "project-member", kind="content")
def discard_project_files_draft(request: HttpRequest, workspace: str, handle: str,
                                number: int) -> ProjectFilesRevisionOut:
    project = project_ws_or_404(request, workspace, handle)
    rev = pf.revision(project, number)
    if rev is None or not _may_write(request, project):
        raise HttpError(404, f"{project.address} has no draft {number}")
    if rev.author_user_id != getattr(request.user, "pk", None) and not _may_publish(request, project):
        raise HttpError(403, "a draft is discarded by whoever wrote it, or by someone who may publish it")
    try:
        rev = pf.discard(project, number)
    except pf.Refused as exc:
        raise _problem(exc) from None
    specialty_upkeep.draft_settled(project, request.user, published=False)
    return _revision_out(rev)


@router.post(f"{_BASE}/revisions/{{number}}/rollback", response={200: ProjectFilesRevisionOut,
                                                                  **refusals(403, 409)},
             summary="Publish an earlier revision of a project's files again, as a new revision")
# as publishing (`_publisher`): a rollback publishes an earlier revision again
@gate("project-member", "agent-login", setting=True, step_up=True)  # browser: + step-up; a PAT allowed
def rollback_project_files(request: HttpRequest, workspace: str, handle: str, number: int,
                           payload: ProjectFilesRollbackIn) -> ProjectFilesRevisionOut:
    project, kind, who = _publisher(request, workspace, handle)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    before = pf.live(project)
    try:
        rev = pf.rollback(project, number, by=request.user, message=payload.message)
    except pf.Refused as exc:
        raise _problem(exc) from None
    audit.note_change(scope=f"project:{project.address}/files",
                      before={"revision": before.number, "root_sha256": before.root_sha256} if before else None,
                      after={"revision": rev.number, "root_sha256": rev.root_sha256}, workspace=project.workspace,
                      summary=f"rolled {project.address}'s files back to revision {number} (now {rev.number})")
    if kind == AGENT:
        _record_agent_publish(project, rev, who, what=f"rolled back to revision {number}, as")
    specialty_upkeep.draft_settled(project, request.user, published=False)  # a rollback discards a waiting draft
    return _revision_out(rev)


def _may_set(request: HttpRequest, project) -> bool:
    """Who decides whether an agent may publish here: the people who decide who is on it."""
    return acting_person.is_person(request) and project_members.may_manage(project, request.user)


@router.put(f"{_BASE}/settings", response={200: ProjectFilesOut, **refusals(403)},
            summary="Choose whether only a person may publish a project's files")
# its lead, an admin on it or a workspace owner, as themselves: who may publish is theirs to decide
@gate("project-admin", "own", setting=True, step_up=True)  # browser: + step-up
def set_project_files_settings(request: HttpRequest, workspace: str, handle: str,
                               payload: ProjectFilesSettingsIn) -> ProjectFilesOut:
    """`person_publishes`: true has only a person publish this project's files; false lets its
    lead and member agents publish too (each such publish is told to its people); null returns
    it to the default, off."""
    project = project_ws_or_404(request, workspace, handle)
    if not _may_set(request, project):
        raise ProblemError(403, "who may publish a project's files is decided by its lead, an admin on it or an owner "
                           "of its workspace, as themselves", type_=TYPE_FORBIDDEN,
                           members={"error": "not_project_admin"})
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    before = {"person_publishes": pf.person_publishes(project), "set": project.files_person_publishes}
    project.files_person_publishes = payload.person_publishes
    project.save(update_fields=["files_person_publishes"])
    audit.note_change(scope=f"project:{project.address}/files", before=before,
                      after={"person_publishes": pf.person_publishes(project), "set": project.files_person_publishes},
                      workspace=project.workspace,
                      summary=f"{project.address}: only a person publishes its files = {pf.person_publishes(project)}")
    return get_project_files(request, workspace, handle)
