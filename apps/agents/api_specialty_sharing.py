"""Use of a specialty over REST: its own side offers it, the other side accepts and adopts.

The rules are `specialty_sharing` and `specialties.adopt`; doc `docs/architecture/specialties.md`.
"""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.events import audit
from apps.workspaces.models import Workspace

from . import access, project_files, services, specialties, specialty_sharing
from .gates import listed_agent_workspaces, project_ws_or_404, visible_agent_workspaces
from .models import Agent, AgentProject, SpecialtyGrant
from .schemas import SharedSpecialtyOut, SpecialtyGrantEndedOut, SpecialtyGrantIn, SpecialtyGrantOut
from .standings import Standings

router = Router(auth=session_auth, tags=["projects"])

_OWN = "/workspace-projects/{workspace}/{handle}/use-grants/"
_THEIRS = "/shared-specialties/"


def _refused(exc: services.ProjectScopeError) -> HttpError:
    return HttpError(exc.status, str(exc))


def _kind(g: SpecialtyGrant) -> str:
    return "workspace" if g.workspace_id else "agent" if g.agent_id else "person"


def _subject(g: SpecialtyGrant) -> str:
    return g.workspace_id or (g.agent.slug if g.agent_id else g.person.email)


def _email(user) -> str | None:
    return user.email if user is not None else None


def _rows():
    return SpecialtyGrant.objects.select_related("project__workspace", "project__agent", "agent__workspace", "person", "offered_by")


# ---- the specialty's own side ----------------------------------------------------------


def _line(g: SpecialtyGrant) -> SpecialtyGrantOut:
    return SpecialtyGrantOut(id=g.pk, kind=_kind(g), subject=_subject(g),
                             status="accepted" if g.accepted_at else "waiting",
                             offered_by=_email(g.offered_by), created_at=g.created_at, accepted_at=g.accepted_at)


def _state(project: AgentProject) -> list[str]:
    return [f"{_kind(g)}:{_subject(g)}" for g in _rows().filter(project=project)]


@router.get(_OWN, response=list[SpecialtyGrantOut], summary="Who has been given use of a specialty")
@gate("member")
def list_specialty_grants(request: HttpRequest, workspace: str, handle: str) -> list[SpecialtyGrantOut]:
    """Use opens a specialty's guide, skills and files, and lets an agent it covers work from
    them. It opens nothing else of the project. Which agents adopted it is the other side's."""
    return [_line(g) for g in _rows().filter(project=project_ws_or_404(request, workspace, handle))]


@router.post(_OWN, response={201: SpecialtyGrantOut, **refusals(403, 404, 422)},
             summary="Offer use of a specialty to a workspace, an agent or a person, in any organisation")
@gate("members.manage", setting=True)
def offer_specialty(request: HttpRequest, workspace: str, handle: str, payload: SpecialtyGrantIn):
    """Takes an admin of the specialty's workspace; an agent's login only in a turn one of them
    started. Name one of `workspace`, `agent`, `email`. Nothing opens until that side accepts
    (`accept_shared_specialty`). Offering again changes nothing."""
    project = project_ws_or_404(request, workspace, handle)
    before = _state(project)
    try:
        grant = specialty_sharing.offer(request.user, project, workspace=payload.workspace, agent=payload.agent,
                                        email=payload.email)
    except services.ProjectScopeError as exc:
        raise _refused(exc) from exc
    audit.note_change(scope=f"specialty-use:{project.address}", before=before, after=_state(project),
                      workspace=project.workspace, summary=f"offered use of {project.address} to {_subject(grant)}")
    return Status(201, _line(grant))


@router.delete(_OWN + "{grant_id}/", response={200: SpecialtyGrantEndedOut, **refusals(403, 404)},
               summary="Withdraw an offer, or stop someone's use of a specialty")
@gate("members.manage", setting=True)
def withdraw_specialty(request: HttpRequest, workspace: str, handle: str, grant_id: int) -> SpecialtyGrantEndedOut:
    """Takes an admin of the specialty's workspace. Agents working from it stop at once; which
    ones is the other side's, so `stopped_agents` is empty here."""
    project = project_ws_or_404(request, workspace, handle)
    grant = _rows().filter(project=project, pk=grant_id).first()
    if grant is None:
        raise HttpError(404, "no such line on this specialty's access list")
    if not specialty_sharing.may_offer(request.user, project):
        raise HttpError(403, f"this takes an admin of '{project.workspace_id}'")
    before, who = _state(project), _subject(grant)
    specialty_sharing.end(request.user, grant)
    audit.note_change(scope=f"specialty-use:{project.address}", before=before, after=_state(project),
                      workspace=project.workspace, summary=f"stopped {who}'s use of {project.address}")
    return SpecialtyGrantEndedOut()


# ---- the side it is given to -------------------------------------------------------------


def _theirs_or_404(request: HttpRequest, grant_id: int) -> SpecialtyGrant:
    grant = _rows().filter(specialty_sharing.offered_q(request.user, visible_agent_workspaces(request)),
                           pk=grant_id).first()
    if grant is None:
        raise HttpError(404, "no specialty offered to you by that id")
    return grant


def _agents_seen(request: HttpRequest) -> list[tuple[Agent, bool]]:
    """The caller's agents, and whether they may change each; read once for a whole list."""
    agents = list(Agent.objects.filter(workspace_id__in=visible_agent_workspaces(request))
                  .select_related("workspace", "owner").order_by("slug"))
    standings = Standings([request.user], agents)
    return [(a, access.may_edit_agent(request.user, a, standing=standings.of(request.user, a),
                                      lines=standings.lines_of(a))) for a in agents]


def _shared(request: HttpRequest, g: SpecialtyGrant, seen: list | None = None) -> SharedSpecialtyOut:
    p = g.project
    live = project_files.live(p)
    guide = (project_files.read(live, "README.md") if live is not None else None) or b""
    adopted = {a.agent_id for a in g.adoptions.all()}
    candidates = [(a, may) for a, may in (_agents_seen(request) if seen is None else seen)
                  if specialty_sharing.covers(g, a)]
    status = ("waiting" if g.accepted_at is None
              else "accepted" if p.is_specialty and p.status == AgentProject.ACTIVE else "paused")
    skills = {s.name: s.description for s in p.served.all() if s.kind == "skill"}
    skills.update({n: e["description"] for n, e in project_files.skills(live).items()})
    return SharedSpecialtyOut(
        id=g.pk, address=p.address, name=p.name, use_when=p.use_when, outcome=p.outcome or "",
        from_name=p.workspace.display_name or p.workspace_id, kind=_kind(g), subject=_subject(g), status=status,
        offered_by=_email(g.offered_by), created_at=g.created_at, accepted_at=g.accepted_at,
        guide=guide.decode("utf-8", errors="replace"),
        skills=[{"name": n, "description": d} for n, d in sorted(skills.items())],
        agents=[a.slug for a, _ in candidates if a.pk in adopted],
        available_agents=[a.slug for a, may in candidates if may and a.pk not in adopted],
        may_decide=specialty_sharing.may_accept(request.user, g))


@router.get(_THEIRS, response=list[SharedSpecialtyOut],
            summary="Specialties other workspaces give this one, its agents or you use of, offers included")
@gate("member")
def list_shared_specialties(request: HttpRequest) -> list[SharedSpecialtyOut]:
    rows = _rows().filter(specialty_sharing.offered_q(request.user, listed_agent_workspaces(request)))
    seen = _agents_seen(request) if rows else []
    return [_shared(request, g, seen) for g in rows]


@router.post(_THEIRS + "{grant_id}/accept/", response={200: SharedSpecialtyOut, **refusals(403, 404)},
             summary="Accept a specialty offered to your workspace, your agent or you")
@gate("members.manage", "agent-admin", "self", setting=True)  # whichever side the offer names
def accept_shared_specialty(request: HttpRequest, grant_id: int) -> SharedSpecialtyOut:
    """Its guide, skills and files open to the side it names, always as last published by its
    own people. Takes an admin of that workspace or agent, or the person; an agent's login only
    in a turn one of them started. No agent works from it until it adopts it."""
    grant = _theirs_or_404(request, grant_id)
    waiting = grant.accepted_at is None
    try:
        specialty_sharing.accept(request.user, grant)
    except services.ProjectScopeError as exc:
        raise _refused(exc) from exc
    audit.note_change(scope=f"shared-specialty:{grant.project.address}", before="waiting" if waiting else "accepted",
                      after="accepted", workspace=_home(grant),
                      summary=f"accepted use of {grant.project.address} for {_subject(grant)}")
    return _shared(request, grant)


@router.delete(_THEIRS + "{grant_id}/", response={200: SpecialtyGrantEndedOut, **refusals(403, 404)},
               summary="Decline an offered specialty, or stop using one")
@gate("members.manage", "agent-admin", "self", setting=True)
def decline_shared_specialty(request: HttpRequest, grant_id: int) -> SpecialtyGrantEndedOut:
    grant = _theirs_or_404(request, grant_id)
    if not specialty_sharing.may_accept(request.user, grant):
        raise HttpError(403, "this takes an admin of the workspace or agent it was offered to, or the person")
    home, address = _home(grant), grant.project.address
    stopped = specialty_sharing.end(request.user, grant)
    audit.note_change(scope=f"shared-specialty:{address}", before="offered", after=None, workspace=home,
                      summary=f"stopped using {address}")
    return SpecialtyGrantEndedOut(stopped_agents=stopped)


def _home(grant: SpecialtyGrant) -> Workspace | None:
    return grant.workspace or (grant.agent.workspace if grant.agent_id else None)


def _agent_or_404(request: HttpRequest, slug: str) -> Agent:
    agent = Agent.objects.filter(slug=slug, workspace_id__in=visible_agent_workspaces(request)).first()
    if agent is None:
        raise HttpError(404, f"agent '{slug}' not found")
    return agent


@router.put(_THEIRS + "{grant_id}/agents/{slug}/", response={200: SharedSpecialtyOut, **refusals(403, 404, 409, 422)},
            summary="Have an agent work from a specialty you were given use of")
@gate("agent-edit", setting=True)
def adopt_shared_specialty(request: HttpRequest, grant_id: int, slug: str) -> SharedSpecialtyOut:
    """Each of its turns then names the specialty and when to use it. Takes someone who may change
    the agent. It does not join the project and can change nothing there."""
    grant, agent = _theirs_or_404(request, grant_id), _agent_or_404(request, slug)
    had = grant.adoptions.filter(agent=agent).exists()
    try:
        specialties.adopt(request.user, grant, agent)
    except services.ProjectScopeError as exc:
        raise _refused(exc) from exc
    audit.note_change(scope=f"shared-specialty:{grant.project.address}:{slug}", before=had, after=True,
                      workspace=agent.workspace, summary=f"{slug} works from {grant.project.address}")
    return _shared(request, _theirs_or_404(request, grant_id))


@router.delete(_THEIRS + "{grant_id}/agents/{slug}/", response={200: SharedSpecialtyOut, **refusals(403, 404)},
               summary="Stop an agent working from a shared specialty")
@gate("agent-edit", setting=True)
def drop_shared_specialty(request: HttpRequest, grant_id: int, slug: str) -> SharedSpecialtyOut:
    grant, agent = _theirs_or_404(request, grant_id), _agent_or_404(request, slug)
    if not access.may_edit_agent(request.user, agent):
        raise HttpError(403, access.edit_refusal(agent))
    gone, _ = grant.adoptions.filter(agent=agent).delete()
    audit.note_change(scope=f"shared-specialty:{grant.project.address}:{slug}", before=bool(gone), after=False,
                      workspace=agent.workspace, summary=f"{slug} stopped working from {grant.project.address}")
    return _shared(request, _theirs_or_404(request, grant_id))
