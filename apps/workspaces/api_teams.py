"""`/api/workspaces/{slug}/teams`: the closed spaces inside a workspace (`teams.py`).

Making and listing them is here. Everything else about a team (its people and their roles, its
agents, deleting it) is the route a workspace already has, named by the team's slug."""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.events import audit

from . import login_gate, services, teams
from . import permissions as perms
from .gates import membership_or_404, require
from .models import WorkspaceMembership
from .schemas import TeamCandidateOut, TeamCreateIn, TeamOut

router = Router(auth=session_auth, tags=["workspaces"])


def _out(m: WorkspaceMembership) -> TeamOut:
    rows = services.effective_memberships(m.workspace)
    agents = set(services.agent_slugs_of([r.user_id for r in rows]))
    return TeamOut(slug=m.workspace_id, name=m.workspace.display_name, workspace=m.workspace.parent_id,
                   role=m.role, people=sum(r.user_id not in agents for r in rows),
                   agents=m.workspace.agents.count(), created_at=m.workspace.created_at)


@router.get("/{slug}/teams", response=list[TeamOut], summary="The teams in this workspace that you are in")
@gate("member")  # the caller's own team memberships, nothing about any other team
def list_teams(request: HttpRequest, slug: str) -> list[TeamOut]:
    """A team is a closed space inside a workspace: its people and agents are named one by one, and
    nobody else sees into it, the workspace's owners and admins included. Only teams you are in are
    listed; one you are not in is never counted or hinted at."""
    membership_or_404(request.user, slug)
    return [_out(m) for m in teams.teams_in(request.user, slug)]


@router.post("/{slug}/teams", response={201: TeamOut}, summary="Make a team in this workspace (admin or owner)")
@gate("members.manage", setting=True)
def create_team(request: HttpRequest, slug: str, payload: TeamCreateIn) -> Status:
    """You are its owner and its only member. Add people and agents with
    `POST /api/workspaces/{team}/members/`, and move an agent in with
    `POST /api/agents/{slug}/move`. Its people may use its agents; nobody outside it can."""
    parent = require(request.user, slug, perms.MEMBERS_MANAGE).workspace
    if parent.is_team:
        raise HttpError(422, "a team cannot hold another team")
    if not login_gate.can_create_workspace(request.user):
        raise HttpError(403, "not eligible to make a team")
    made = teams.create(parent, payload.name, by=request.user)
    # Filed in the team: the parent's settings log is read by its admins, who may not be told of it.
    audit.note_change(scope=f"team:{made.workspace_id}", before=None, after={"name": made.workspace.display_name},
                      workspace=made.workspace, summary=f"{request.user.email} made the team")
    return Status(201, _out(made))


@router.get("/{slug}/team-candidates", response=list[TeamCandidateOut], summary="Who you could add to this team")
@gate("members.manage")
def list_team_candidates(request: HttpRequest, slug: str) -> list[TeamCandidateOut]:
    """People and agents in the organisation's workspaces you are in, and not in the team yet.
    Nobody else can be added: someone new joins the organisation first."""
    team = require(request.user, slug, perms.MEMBERS_MANAGE).workspace
    if not team.is_team:
        raise HttpError(422, "this is a workspace, not a team")
    users = teams.candidates(request.user, team)
    agents = services.agent_slugs_of([u.pk for u in users])
    return [TeamCandidateOut(user_id=u.pk, email=u.email, display_name=u.get_full_name().strip(),
                             agent_slug=agents.get(u.pk, "")) for u in users]
