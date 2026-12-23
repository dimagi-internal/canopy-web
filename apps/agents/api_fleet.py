"""The workspace's task and project lists — `/api/tasks/` and `/api/projects/` —
and every project's own address, `/api/workspace-projects/<workspace>/<handle>/`.

The same filters as the per-agent routes, across every workspace the caller
can see. "Waiting on you" is `GET /api/tasks/?waiting=me`; "My tasks" is
`?assignee=me`. One task by key is `api_tasks`.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Case, Count, IntegerField, Q, When, prefetch_related_objects
from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import TYPE_VALIDATION, ProblemError, refusals
from apps.api.pagination import DEFAULT_LIMIT_CAP, Page, clamp_limit, paginate
from apps.api.route_gates import gate
from apps.contacts.people import agent_of_login
from apps.events import audit
from apps.harness.models import Turn
from apps.harness.turn_queries import visible_turns_qs
from apps.oauth_server.views import issuer
from apps.passkeys import stepup
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces import teams
from apps.workspaces.links import scoped_path
from apps.workspaces.models import Workspace

from . import kb_store, kb_vectors, kb_versions, project_members, services, specialties, work
from .services import freshness, recurrence
from .api import list_agents
from .api_board import apply_project_patch, project_detail, require_workspace_editor
from .credentials import workspace_vaults
from .gates import (
    agent_for_read,
    agent_for_work,
    agent_in_project_tree,
    listed_agent_workspaces,
    project_ws_or_404,
    require_project_edit,
    require_specialty_define,
    visible_agent_workspaces,
)
from .health import _counts
from .member_roles import MembershipError
from .models import Agent, AgentProject, AgentTask, ProjectService
from .schemas import (
    AgentOut,
    AgentProjectDetailOut,
    AgentProjectOut,
    AgentProjectPatch,
    AgentRosterRowOut,
    AgentTaskOut,
    KbOriginalsIn,
    KbOriginalsOut,
    KbPublishIn,
    KbUploadOut,
    McpServerOut,
    ProjectBoxOwnerOut,
    ProjectMemberIn,
    ProjectMemberOut,
    ProjectPeopleOut,
    ProjectShareIn,
    ProjectShareOut,
    ProjectShareRemovedOut,
    TaskCountOut,
    TaskCreateIn,
    WorkspaceProjectIn,
)

router = Router(auth=session_auth, tags=["tasks"])

#: A decision to make (review) outranks a question the agent is blocked on,
#: which outranks plain work.
_ASK_RANK = Case(When(ask_kind=AgentTask.ASK_REVIEW, then=0),
                 When(ask_kind=AgentTask.ASK_QUESTION, then=1),
                 default=2, output_field=IntegerField())


#: `sort=` values: the column, and its order.
_SORTS = {
    "": None,  # reviews, then questions, then the rest; oldest first in each
    "rank": ("rank", "id"),
    "created": ("-created_at", "-id"),
    "updated": ("-updated_at", "-id"),
    "priority": (Case(When(priority=0, then=9), default="priority", output_field=IntegerField()), "rank"),
    "due": ("due", "rank"),
    "status": (Case(*[When(status=st, then=i) for i, st in enumerate(AgentTask.STATUS_ORDER)],
                    output_field=IntegerField()), "rank"),
    "title": ("title", "id"),
}
#: `?sort=` on the task list: a key of `_SORTS`.
TaskSort = Literal[tuple(_SORTS)]


def task_query(request: HttpRequest, *, agent: str = "", project: str = "", status: str = "",
               waiting: str = "", ask: str = "", batch: str = "", parent: str = "", assignee: str = "",
               created_by: str = "", label: str = "", priority: str = "", milestone: str = "",
               category: str = "", kind: str = "", due_before=None, due_after=None, q: str = "",
               snoozed: str = "", recurring: str = "", template: str = ""):
    """The workspace task list's rows, scoped to what the caller may list."""
    # Scope FIRST: `filter_tasks(waiting="me")` adds unrouted open asks from
    # whatever queryset it is handed, so an unscoped one would leak other
    # tenants' asks into the inbox.
    qs = AgentTask.objects.filter(services.task_read_q(request.user),
                                  workspace_id__in=listed_agent_workspaces(request))
    if agent:
        qs = qs.filter(Q(agent__slug=agent) | Q(created_by_agent__slug=agent, agent__isnull=True))
    return services.filter_tasks(work.task_rows(qs), user=request.user, project=project, status=status,
                                 waiting=waiting, ask=ask, batch=batch, parent=parent, assignee=assignee,
                                 created_by=created_by, label=label, priority=priority,
                                 milestone=milestone, category=category, kind=kind,
                                 due_before=due_before, due_after=due_after, q=q, snoozed=snoozed,
                                 recurring=recurring, template=template)


@router.get("/tasks/", response=list[AgentTaskOut],
            summary="Tasks across every workspace you can see, filtered")
@gate("member")
def list_fleet_tasks(request: HttpRequest, agent: str = "", project: str = "", status: str = "",
                     waiting: str = "", ask: str = "", batch: str = "", parent: str = "",
                     assignee: str = "", created_by: str = "", label: str = "", priority: str = "",
                     milestone: str = "", category: str = "", kind: str = "",
                     due_before: dt.date | None = None, due_after: dt.date | None = None,
                     q: str = "", snoozed: str = "", sort: TaskSort = "",
                     recurring: Literal["", "true", "false"] = "", template: str = "",
                     limit: int = DEFAULT_LIMIT_CAP) -> list[AgentTaskOut]:
    """`waiting=me` is the caller's inbox: open asks nobody owns plus tasks
    parked on the caller. `assignee` / `created_by`: `me`, an email,
    `agent:<slug>` or `none`. `agent`: the tasks that agent's board shows.
    `category`: triage, backlog, unstarted, started, completed, canceled
    (comma list). `label`, `priority` (0-4), `status`: comma lists. `q`
    matches a title, key or next action. `snoozed=hide` leaves out tasks
    snoozed into the future. `sort`: rank, created, updated, priority, due,
    status, title — default reviews first, then questions, then the rest,
    oldest first in each. `recurring=true` keeps the recurring templates,
    `false` everything else; `template` (a key) keeps that template's
    instances. `limit` caps the rows (at most 500)."""
    qs = task_query(request, agent=agent, project=project, status=status, waiting=waiting, ask=ask,
                    batch=batch, parent=parent, assignee=assignee, created_by=created_by, label=label,
                    priority=priority, milestone=milestone, category=category, kind=kind,
                    due_before=due_before, due_after=due_after, q=q, snoozed=snoozed,
                    recurring=recurring, template=template)
    order = _SORTS[sort]
    qs = qs.order_by(*order) if order else qs.order_by(_ASK_RANK, "created_at", "id")
    rows = freshness.annotate_linked_work(recurrence.annotate_last_done(qs[:clamp_limit(limit)]))
    return [AgentTaskOut.model_validate(t) for t in rows]


@router.post("/tasks/", response={201: AgentTaskOut, **refusals(422)}, summary="Create a task in a workspace")
@gate("agent.work", kind="content")
def create_task(request: HttpRequest, payload: TaskCreateIn) -> Status:
    """Filed by you, in `workspace` (default: its project's, else the one you
    are pinned to, else your only one), assigned as `assignee` says. Omitted, an
    agent's own login files it for itself where it can hold work there, and a
    person files it for nobody; `""` is nobody for both. `project` is an address (`<ws>/<handle>`) or a handle there.
    A reference that names nothing there — a `project`, a person, a `raised_by`
    turn — is a 422."""
    data = payload.model_dump(exclude_unset=True)
    ws = (data.pop("workspace", "") or "").strip() or getattr(request, "workspace_slug", None) or ""
    ref = (data.get("project") or "").strip()
    if ref and "/" in ref:
        ws = ws or ref.split("/", 1)[0]
    if not ws:
        found = wsvc.creation_workspace(request)
        if found is None:
            raise HttpError(422, wsvc.creation_refusal(request))
        ws = found.slug
    if ws not in visible_agent_workspaces(request):
        raise HttpError(404, f"workspace '{ws}' not found")
    if not perms.can(request.user, ws, perms.AGENT_WORK):
        raise HttpError(403, "creating a task requires the editor role")
    if data.get("on_approve"):
        raise HttpError(422, "on_approve is set by an agent filing its own work (its route), not here")
    if ref and services._project_ref(None, ref, ws, user=request.user) is None:
        raise HttpError(422, f"no project {ref!r} in {ws}")
    if (data.get("assignee") or "").strip() and "@" not in data["assignee"]:
        agent_for_read(request, data["assignee"].removeprefix("agent:"), honor_pin=False)
    try:
        [task] = services.create_tasks(None, [data], workspace=ws, by_user=request.user,
                                       own_login=agent_of_login(request.user))
    except services.UnknownPersonError as exc:
        raise HttpError(422, str(exc)) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return Status(201, AgentTaskOut.model_validate(task))


@router.get("/tasks/count/", response=TaskCountOut,
            summary="How many tasks match the task list's filters (the badge's number)")
@gate("member")
def count_tasks(request: HttpRequest, agent: str = "", project: str = "", status: str = "",
                waiting: str = "", ask: str = "", assignee: str = "", created_by: str = "",
                label: str = "", priority: str = "", category: str = "", kind: str = "",
                snoozed: str = "", parent: str = "", recurring: Literal["", "true", "false"] = "",
                template: str = "") -> TaskCountOut:
    """The same filters as `GET /api/tasks/`, answered as one number, so a badge
    never downloads the list it counts."""
    qs = task_query(request, agent=agent, project=project, status=status, waiting=waiting, ask=ask,
                    assignee=assignee, created_by=created_by, label=label, priority=priority,
                    category=category, kind=kind, snoozed=snoozed, parent=parent, recurring=recurring,
                    template=template)
    return TaskCountOut(count=qs.order_by().values("pk").distinct().count())


@router.get("/me/tasks/", response=list[AgentTaskOut],
            summary="Tasks across every agent you can see, in every workspace you are in")
@gate("member")  # list_fleet_tasks per organisation
def list_my_tasks(request: HttpRequest, agent: str = "", project: str = "", status: str = "",
                  waiting: str = "", ask: str = "", limit: int = DEFAULT_LIMIT_CAP) -> list[AgentTaskOut]:
    """The fleet task list as a user-level view: each organisation is read on
    its own (`each_organisation`). `waiting=me` is your inbox everywhere. Same
    order: reviews, then questions, then the rest; oldest first within each."""
    rows = wsvc.each_organisation(request, lambda: list_fleet_tasks(
        request, agent=agent, project=project, status=status, waiting=waiting, ask=ask, limit=limit))
    rows.sort(key=lambda t: ({AgentTask.ASK_REVIEW: 0, AgentTask.ASK_QUESTION: 1}.get(t.ask_kind, 2), t.created_at))
    return rows[:clamp_limit(limit)]


@router.get("/me/agents/", response=Page[AgentOut], summary="Every agent you can see, in every workspace you are in")
@gate("member")  # list_agents per organisation
def list_my_agents(request: HttpRequest, limit: int = 100) -> Page[AgentOut]:
    """The agent list as a user-level view: each organisation read on its own,
    every row carrying its workspace. By name."""
    rows = wsvc.each_organisation(request, lambda: list_agents(request, limit=limit).items)
    return paginate(sorted(rows, key=lambda a: a.name.lower()), offset=0, limit=clamp_limit(limit))


@router.get("/projects/", response=list[AgentProjectOut],
            summary="Projects across every agent you can see")
@gate("member")
def list_fleet_projects(request: HttpRequest, status: str = "active",
                        repo_slug: str = "", scope: str = "") -> list[AgentProjectOut]:
    """Active by default; `status=` (a comma list; empty for all, `open` for
    every status still open) and `repo_slug=` narrow it."""
    qs = AgentProject.objects.filter(services.project_read_q(request.user),
                                     workspace_id__in=listed_agent_workspaces(request))
    # `scope` is accepted and ignored: every project is the workspace's now.
    if repo_slug:
        qs = qs.filter(repo_slug=repo_slug)
    return _project_rows(qs, status=status, viewer=request.user)


@router.get("/me/projects/", response=list[AgentProjectOut],
            summary="The projects you own, across every workspace you are in")
# User-level views (`/api/me/…`): the same list once per organisation
# (`wsvc.each_organisation`), each run under that list's own gate.
# the caller's own projects
@gate("self")
def list_my_projects(request: HttpRequest, status: str = "active") -> list[AgentProjectOut]:
    """A user-level view: each organisation is read on its own
    (`each_organisation`) and every row carries its workspace. Active by
    default; `status=` (empty for all)."""
    return wsvc.each_organisation(request, lambda: _project_rows(
        AgentProject.objects.filter(Q(owner_user=request.user) | Q(people__user=request.user),
                                    services.project_read_q(request.user),
                                    workspace_id__in=listed_agent_workspaces(request)).distinct(),
        status=status, viewer=request.user,
    ))


def _project_rows(qs, *, status: str, viewer) -> list[AgentProjectOut]:
    if status == "open":
        qs = qs.filter(status__in=AgentProject.OPEN_STATUSES)
    elif status:
        qs = qs.filter(status__in=[st.strip() for st in status.split(",") if st.strip()])
    projects = list(qs.select_related("agent", "owner_user").prefetch_related("shares").order_by("workspace_id", "-updated_at"))
    work.annotate_projects(projects, viewer=viewer)
    return [AgentProjectOut.model_validate(p) for p in projects]


@router.get("/agent-roster/", response=list[AgentRosterRowOut],
            summary="Every agent you can see, with what it is doing")
@gate("member")  # counts over the same agents list_agents shows; turns through visible_turns_qs
def agent_roster(request: HttpRequest) -> list[AgentRosterRowOut]:
    """One row per agent: open tasks, those waiting on a person and those waiting
    on you, open projects it leads or works on, skills, schedules, and its turns
    — the last one and how it ended, and how many ran and failed in the last 7
    days. Each count is the list its agent page shows at that tab."""
    import datetime as dt

    from django.db.models import Max
    from django.utils import timezone

    visible = listed_agent_workspaces(request)
    agents = list(Agent.objects.filter(workspace_id__in=visible).select_related("owner").order_by("name"))
    counts = _counts(agents, request.user, visible)
    since = timezone.now() - dt.timedelta(days=7)
    failed = [Turn.FAILED, Turn.LOST]
    turns = visible_turns_qs(request).filter(agent__in=agents).order_by()
    stats = {r["agent_id"]: r for r in turns.values("agent_id").annotate(
        last=Max("created_at"),
        n7=Count("id", filter=Q(created_at__gte=since)),
        f7=Count("id", filter=Q(created_at__gte=since, status__in=failed)))}
    last_status = {(r["agent_id"], r["created_at"]): r["status"] for r in turns.filter(
        created_at__in=[r["last"] for r in stats.values()]).values("agent_id", "created_at", "status")}
    rows = []
    for a in agents:
        c, t = counts.get(a.pk, {}), stats.get(a.pk, {})
        rows.append(AgentRosterRowOut(
            slug=a.slug, name=a.name, description=a.description, workspace=a.workspace_id,
            avatar_url=a.avatar_url, email=a.email, turn_mode=a.turn_mode,
            owner_email=a.owner.email if a.owner_id else None,
            url=scoped_path(a.workspace_id, f"/agents/{a.slug}"),
            skills=c.get("skills", 0), schedules=c.get("schedules", 0),
            active_projects=c.get("projects", 0), open_tasks=c.get("open_tasks", 0),
            waiting_tasks=c.get("waiting_tasks", 0), waiting_on_you=c.get("waiting_on_you", 0),
            last_turn_at=t.get("last"), last_turn_status=last_status.get((a.pk, t.get("last")), ""),
            turns_7d=t.get("n7", 0), failed_7d=t.get("f7", 0),
        ))
    return rows


# ---- workspace projects: owned by a workspace, kept current by a steward ----


def _workspace_project_or_404(request: HttpRequest, workspace: str, handle: str) -> AgentProject:
    # Same 404 for "no such project" and "not your workspace": no oracle over names.
    return project_ws_or_404(request, workspace, handle)


@router.get("/workspace-projects/", response=list[AgentProjectOut],
            summary="Workspace projects in every workspace you can see")
@gate("member")
def list_workspace_projects(request: HttpRequest, status: str = "") -> list[AgentProjectOut]:
    """Every project of those workspaces (and those led from them), each
    addressed `<workspace>/<handle>`. `status=` (a comma list) narrows; default
    all."""
    listed = listed_agent_workspaces(request)
    projects = services.workspace_projects(listed, status=status, steward_workspaces=listed, user=request.user)
    work.annotate_projects(projects, viewer=request.user)
    return [AgentProjectOut.model_validate(p) for p in projects]


@router.get("/mcp-servers/", response=list[McpServerOut],
            summary="The MCP servers you can add: what the workspace's projects serve and share")
@gate("member")
def list_mcp_servers(request: HttpRequest) -> list[McpServerOut]:
    """A directory to browse, not a subscription: nothing here is added to anyone's
    sessions. Two kinds of row: a project's own knowledge-base server (`kind: kb`,
    served by canopy), and a remote MCP server a project shares with the workspace
    (`kind: mcp`, its URL as the project declared it — canopy neither proxies nor
    vets it). Pinned to a workspace (`/api/w/<ws>/…`, or the tool's `workspace`), it
    covers that workspace and the ones below it you belong to. Every row is one you
    can call: the readers a project's server admits (its workspace's members and
    its lead agent's) are exactly the ones a list spanning those workspaces reaches."""

    listed = listed_agent_workspaces(request)
    projects = [p for p in services.workspace_projects(listed, steward_workspaces=listed, user=request.user)
                if p.status != AgentProject.ARCHIVED]
    prefetch_related_objects(projects, "served")
    names = dict(Workspace.objects.filter(slug__in={p.workspace_id for p in projects})
                 .values_list("slug", "display_name"))
    base = issuer(request)
    out = []
    for p in projects:
        common = {"address": p.address, "workspace": p.workspace_id,
                  "workspace_name": names.get(p.workspace_id, p.workspace_id),
                  "steward_slug": p.agent_slug or "", "project_url": p.url}
        if p.mcp_path:
            url = f"{base}{p.mcp_path}".rstrip("/")
            out.append(McpServerOut(
                name=p.handle, title=p.name, description=p.outcome, kind=p.mcp_kind, url=url,
                add_command=f"claude mcp add --transport http {p.handle} {url}",
                published_at=p.kb_published_at, bytes=p.knowledge_base.kb_bytes, **common))
        for svc in p.served.all():
            if svc.kind != ProjectService.MCP:
                continue
            out.append(McpServerOut(
                name=svc.name, title=f"{svc.name} · {p.name}", description=svc.description, kind=svc.kind,
                url=svc.url, add_command=f"claude mcp add --transport http {svc.name} {svc.url}",
                published_at=svc.updated_at, bytes=None, **common))
    return out


@router.post("/workspace-projects/", response={201: AgentProjectOut, **refusals(422)},
             summary="Create a project in a workspace, optionally led by an agent")
@gate("agent.work", kind="content")  # an editor of the workspace (and of the lead agent's)
def create_workspace_project(request: HttpRequest, payload: WorkspaceProjectIn):
    """In `workspace` — default the lead agent's, else the one you are pinned to
    or the only one you are in — led by `steward` (an agent's slug) when given,
    with `member_agents` working on it. The handle is free from its name when
    omitted. `visibility: personal` makes it yours and its agents' alone, led by you
    unless `owner_email` names someone else; a workspace admin does not read it.
    A person, agent or handle that cannot be used there is a 422."""
    steward = agent_for_work(request, payload.steward.strip()) if payload.steward.strip() else None
    workspace = payload.workspace.strip() or (steward.workspace_id if steward else "")
    if not workspace:
        ws = wsvc.creation_workspace(request)
        if ws is None:
            raise HttpError(422, wsvc.creation_refusal(request))
        workspace = ws.slug
    require_workspace_editor(request, workspace, steward)
    if steward is None and not perms.can(request.user, workspace, perms.AGENT_WORK):
        raise HttpError(403, "creating a project requires the editor role")
    try:
        with transaction.atomic():
            project = services.create_project(steward, payload, workspace=workspace, by_user=request.user)
            if payload.member_agents:
                services.set_member_agents(project, [agent_in_project_tree(project, m.strip())
                                                     for m in payload.member_agents if m.strip()])
            specialties.settle(request.user, project)
    except services.UnknownPersonError as exc:
        raise HttpError(422, str(exc)) from exc
    except services.ProjectScopeError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    except ValueError as exc:  # a primary screen that is not a page of the workspace
        raise HttpError(422, str(exc)) from exc
    return Status(201, AgentProjectOut.model_validate(project))


@router.get("/workspace-projects/{workspace}/{handle}/", response=AgentProjectDetailOut,
            summary="Get a project: fields, its tasks, progress, recent turns")
@gate("member")
def get_workspace_project(request: HttpRequest, workspace: str, handle: str) -> AgentProjectDetailOut:
    return project_detail(request, _workspace_project_or_404(request, workspace, handle))


@router.patch("/workspace-projects/{workspace}/{handle}/", response=AgentProjectOut,
              summary="Update a project (including its lead agent and its agents)")
# an editor of its workspace or its lead agent's, its lead, or a working agent's own login
@gate("agent.work", "agent-login", "self", "project-member", kind="content")
def patch_workspace_project(request: HttpRequest, workspace: str, handle: str,
                            payload: AgentProjectPatch) -> AgentProjectOut:
    project = _workspace_project_or_404(request, workspace, handle)
    require_project_edit(request, project)
    data = payload.model_dump(exclude_unset=True)
    if "links" in data and data["links"] is not None:
        data["links"] = [link if isinstance(link, dict) else link.model_dump() for link in data["links"]]
    return AgentProjectOut.model_validate(apply_project_patch(request, project, data))


def _project_people(request: HttpRequest, project) -> ProjectPeopleOut:
    people = project_members.members(project)
    rank = {"owner": 0, "admin": 1, "member": 2}
    rows = sorted(people.values(), key=lambda m: (rank[m.role], (m.user.email or "").lower()))
    manages = project_members.may_manage(project, request.user)
    return ProjectPeopleOut(
        members=[ProjectMemberOut(user_id=m.user.pk, email=m.user.email or "", role=m.role, sources=m.sources)
                 for m in rows],
        may_manage=manages,
        box_owners_missing=([ProjectBoxOwnerOut(email=e, agents=a)
                             for e, a in workspace_vaults.project_vault_box_owners(project).items()]
                            if manages else []))


def _people_to_change(request: HttpRequest, workspace: str, handle: str):
    project = _workspace_project_or_404(request, workspace, handle)
    if not project_members.may_manage(project, request.user):
        raise HttpError(403, "changing who is on a project requires its lead, an admin on it, or a workspace owner")
    return project


def _people_emails(project) -> list[str]:
    return sorted(f"{m.user.email}:{m.role}" for m in project_members.members(project).values())


@router.get("/workspace-projects/{workspace}/{handle}/members/", response=ProjectPeopleOut,
            summary="The people on a project: its lead and those added by name")
@gate("member")
def list_project_members(request: HttpRequest, workspace: str, handle: str) -> ProjectPeopleOut:
    """The people on it, with why. They may change the project, and they are members of every
    vault attached to it. Not the people who merely took part (`participants`), who get nothing."""
    return _project_people(request, _workspace_project_or_404(request, workspace, handle))


@router.post("/workspace-projects/{workspace}/{handle}/members/", response=ProjectPeopleOut,
             summary="Add a person to a project by name, or change their role")
@gate("project-admin", "own", setting=True, step_up=True)  # browser: + step-up; token allowed
def add_project_member(request: HttpRequest, workspace: str, handle: str, payload: ProjectMemberIn) -> ProjectPeopleOut:
    """`{email, role}`: `role` is `admin` or `member`. Joining makes them a member of every vault
    attached to the project, so it needs the project's lead, an admin on it, or an owner of its
    workspace, and never an agent's login. They must belong to a workspace that can read it (422)."""
    project = _people_to_change(request, workspace, handle)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    user = get_user_model().objects.filter(email__iexact=payload.email.strip()).first()
    if user is None:
        raise ProblemError(422, "Project", detail=f"nobody here has the address {payload.email}",
                           type_=TYPE_VALIDATION, members={"error": "project_no_such_user"})
    before = _people_emails(project)
    try:
        project_members.add_member(project, user, role=payload.role, by=request.user)
    except MembershipError as exc:
        raise ProblemError(exc.status, "Project", detail=exc.detail, type_=TYPE_VALIDATION,
                           members={"error": exc.code}) from exc
    audit.note_change(scope=f"project-members:{project.address}", before=before, after=_people_emails(project),
                      workspace=project.workspace, summary=f"{user.email} on {project.address} as {payload.role}")
    return _project_people(request, project)


@router.delete("/workspace-projects/{workspace}/{handle}/members/{user_id}/", response=ProjectPeopleOut,
               summary="Take a person off a project")
@gate("project-admin", "own", setting=True, step_up=True)  # browser: + step-up; token allowed
def remove_project_member(request: HttpRequest, workspace: str, handle: str, user_id: int) -> ProjectPeopleOut:
    """Removes their by-name membership and, with it, their place in the project's vaults. A copy
    of a vault's key they already hold still opens what was written before: rotate the vault
    if they have seen something that must stop working. The lead stays the lead until the project's lead changes."""
    project = _people_to_change(request, workspace, handle)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    before = _people_emails(project)
    project_members.remove_member(project, user_id)
    audit.note_change(scope=f"project-members:{project.address}", before=before, after=_people_emails(project),
                      workspace=project.workspace, summary=f"took a person off {project.address}")
    return _project_people(request, project)


def _share_out(share, project, viewer) -> ProjectShareOut:
    """One share as `viewer` may read it: a team they are not in is "a team elsewhere", with nobody named."""
    if share.workspace.is_team:
        if share.workspace_id not in wsvc.user_workspace_slugs(viewer):
            return ProjectShareOut(id=share.pk, workspace=teams.ELSEWHERE, kind="team",
                                   name=f"a team {teams.ELSEWHERE}", created_at=share.created_at)
        # a team's agents never join it (`services.may_join_workspace_project`)
        return ProjectShareOut(id=share.pk, workspace=share.workspace_id, kind="team",
                               name=share.workspace.display_name or share.workspace_id,
                               added_by=share.added_by.email if share.added_by_id else None,
                               created_at=share.created_at)
    return ProjectShareOut(
        id=share.pk, workspace=share.workspace_id, name=share.workspace.display_name or share.workspace_id,
        added_by=share.added_by.email if share.added_by_id else None, created_at=share.created_at,
        member_agents=sorted(a.slug for a in services.members_through_share(project, share.workspace_id)))


def _require_share_editor(request: HttpRequest, project) -> None:
    # Sharing opens a project to other workspaces, so it takes an editor of the
    # project's OWN workspace; its lead or a working agent's login is not enough.
    if not perms.can(request.user, project.workspace_id, perms.AGENT_WORK):
        raise HttpError(403, "sharing a project requires the editor role in its workspace")


@router.get("/workspace-projects/{workspace}/{handle}/shares/", response=list[ProjectShareOut],
            summary="List the workspaces a project is shared with, and the agents that joined through each")
@gate("member")
def list_project_shares(request: HttpRequest, workspace: str, handle: str) -> list[ProjectShareOut]:
    """A share opens the project to a workspace of its own tree and the workspaces below it:
    their members can read it (its page, tasks and the skills and knowledge it serves) and
    their agents can join it as member agents and be assigned its tasks. Never across
    organisations. Each row lists the project's member agents that are members only through it.
    A share with a team (`kind: team`) lets its people and its agents read the project, and its
    agents never join it; to someone not in the team it reads "a team elsewhere"."""
    project = _workspace_project_or_404(request, workspace, handle)
    return [_share_out(sh, project, request.user) for sh in project.shares.select_related("workspace", "added_by")]


@router.post("/workspace-projects/{workspace}/{handle}/shares/", response={201: ProjectShareOut},
             summary="Share a project with another workspace of its tree (and the ones below it)")
@gate("agent.work", setting=True)
def add_project_share(request: HttpRequest, workspace: str, handle: str, payload: ProjectShareIn):
    """Needs the editor role in the project's workspace. `workspace` must be in the project's own
    organisation and neither the project's workspace nor one above it (422); sharing again
    changes nothing. Sharing lets that side read the project and its agents join it; it does not
    let them lead it. `workspace` may name a team you are in (one you are not in is 404): its
    people and its agents may read the project, and its agents never join it. A team's own
    project is never shared out."""
    project = _workspace_project_or_404(request, workspace, handle)
    _require_share_editor(request, project)
    before = project.shared_with
    try:
        share = services.share_project(project, payload.workspace, by=request.user)
    except services.ProjectScopeError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    project.refresh_from_db()
    audit.note_change(scope=f"project-shares:{project.address}", before=before, after=project.shared_with,
                      workspace=project.workspace,
                      summary=f"shared {project.address} with {share.workspace_id}")
    return Status(201, _share_out(share, project, request.user))


@router.delete("/workspace-projects/{workspace}/{handle}/shares/{share_workspace}/",
               response=ProjectShareRemovedOut,
               summary="Stop sharing a project with a workspace; agents that joined only through it are removed")
@gate("agent.work", setting=True)
def remove_project_share(request: HttpRequest, workspace: str, handle: str, share_workspace: str,
                         share_id: int | None = None):
    """Needs the editor role in the project's workspace. Member agents that no longer qualify
    (they belonged to that workspace or below it, with no other share to cover them) are taken
    off the project and listed in `removed_agents`; its lead agent is never removed. A share
    with a team you are not in is named `elsewhere` with its `share_id` (from the list)."""
    project = _workspace_project_or_404(request, workspace, handle)
    _require_share_editor(request, project)
    before = project.shared_with
    try:
        removed = services.unshare_project(project, share_workspace, share_id=share_id)
    except services.ProjectScopeError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    project.refresh_from_db()
    audit.note_change(scope=f"project-shares:{project.address}", before=before, after=project.shared_with,
                      workspace=project.workspace,
                      summary=f"stopped sharing {project.address} with {share_workspace}"
                              + (f"; removed {', '.join(removed)}" if removed else ""))
    return ProjectShareRemovedOut(workspace=share_workspace, removed_agents=removed)


# ---- its own MCP server: the steward publishes a knowledge base it serves ----


def _kb_call(fn):

    try:
        return fn()
    except kb_store.KbNotConfigured as exc:
        raise HttpError(503, str(exc)) from exc
    except kb_store.KbPublishError as exc:
        raise HttpError(422, str(exc)) from exc


@router.post("/workspace-projects/{workspace}/{handle}/kb/upload", response=KbUploadOut,
             summary="Get a presigned upload for a new knowledge base (the steward's curator)")
@gate("agent.work", "project-member", kind="content")  # the steward's write gate: its curator publishes
def kb_upload_target(request: HttpRequest, workspace: str, handle: str) -> KbUploadOut:
    """Step one of publishing: PUT the gzipped kb.sqlite to `url` with `headers`,
    then `POST …/kb/publish`. The bytes never pass through canopy."""

    project = _workspace_project_or_404(request, workspace, handle)
    require_project_edit(request, project)
    require_specialty_define(request, project, "keeping its knowledge base")
    return KbUploadOut(**_kb_call(lambda: kb_store.upload_target(project)))


@router.post("/workspace-projects/{workspace}/{handle}/kb/originals", response=KbOriginalsOut,
             summary="Get presigned uploads for the original files a knowledge base points at")
@gate("agent.work", "project-member", kind="content")
def kb_upload_originals(request: HttpRequest, workspace: str, handle: str, payload: KbOriginalsIn) -> KbOriginalsOut:
    """Before publishing a build: name the originals its items point at (sha256, size,
    type); the answer has a PUT for each one the project's store lacks. Stored by
    sha256 and never deleted, so an unchanged file uploads once and a changed one is
    kept beside its earlier versions. The `original` tool hands readers these files."""

    project = _workspace_project_or_404(request, workspace, handle)
    require_project_edit(request, project)
    require_specialty_define(request, project, "keeping its knowledge base")
    files = [f.model_dump() for f in payload.files]
    return KbOriginalsOut(**_kb_call(lambda: kb_store.originals_upload(project, files)))


@router.post("/workspace-projects/{workspace}/{handle}/kb/publish", response=AgentProjectOut,
             summary="Publish an uploaded knowledge base: the project then serves it as its MCP server")
@gate("agent.work", "project-member", kind="content")
def publish_kb(request: HttpRequest, workspace: str, handle: str, payload: KbPublishIn) -> AgentProjectOut:
    """The project answers its tools at `mcp_path` from this upload from now on
    (every serving instance re-fetches it by its sha256), as a new FULL version of its
    log (`…/kb/versions`) made from version `base`: 409 when another landed since. It
    carries the `curation` state it was built from, which the next refresh starts from.
    Earlier versions' files are kept for rollback (the newest few)."""

    project = _workspace_project_or_404(request, workspace, handle)
    require_project_edit(request, project)
    require_specialty_define(request, project, "keeping its knowledge base")
    try:
        project, _ = _kb_call(lambda: kb_versions.publish_full(project, payload.key, payload.sha256,
                                                               base=payload.base, curation=payload.curation,
                                                               published_by=kb_versions.publisher(request.user),
                                                               changes=payload.changes))
    except kb_versions.KbConflict as exc:
        raise HttpError(409, str(exc)) from exc
    # Dormant: a no-op while KB_VECTORS is off (kb_vectors.py). When on, it brings
    # the vectors in step with the new file off the request.

    kb_vectors.sync_after_publish(project)
    return AgentProjectOut.model_validate(project)
