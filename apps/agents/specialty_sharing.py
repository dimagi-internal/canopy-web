"""Giving USE of a specialty to someone else, another organisation included.

A project is never shared across organisations (`services.share_project`). A specialty is a
way of working rather than work, so its guide, skills and files may be: `SpecialtyGrant`
names a workspace (and those below it), one agent or one person. Use is not reading the
project: it opens no page, task, person, turn, knowledge base or edit, and `usable_q` is
asked only by the projects connection (`apps/mcp/project_gateway.py`).

Two sides decide, each for itself:

* **The specialty's workspace offers** (`may_offer`): an admin of it. Either side ends it.
* **The side named accepts** (`may_accept`): an admin of the workspace, an admin of the
  agent, or the person. Nothing opens before that, inside one organisation too, so no later
  move of a workspace can turn an unaccepted line into an open one.

An agent's login decides neither for itself. In a turn acting for a person, both the agent
and that person must hold the right (`principal`); on its own schedule it is refused.

Adopting is a third decision, about the agent (`specialties.adopt`), and is not joining: a
member agent may edit the project. Whether a grant still covers an agent is asked again at
every read, since agents and workspaces move.

Doc: `docs/architecture/specialties.md`.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone

from apps.contacts.people import agent_of_login
from apps.harness import turn_asker
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from .models import Agent, AgentProject, SpecialtyAdoption, SpecialtyGrant
from .services import ProjectScopeError, project_reader_slugs

# ---- who decides ----------------------------------------------------------------------


def principal(user):
    """The person a decision is made by: the caller, or whoever an agent's turn acts for.
    None for an agent acting for nobody."""
    asker = turn_asker.asked_by(user)
    if asker is not None:
        return asker.user
    return None if agent_of_login(user) is not None else user


def _both(user, holds) -> bool:
    person = principal(user)
    return person is not None and holds(person) and (person.pk == user.pk or holds(user))


def may_offer(user, project: AgentProject) -> bool:
    return _both(user, lambda u: perms.can(u, project.workspace_id, perms.MEMBERS_MANAGE))


def may_accept(user, grant: SpecialtyGrant) -> bool:
    if grant.person_id is not None:
        # Theirs alone: an agent accepts it only in a turn they started.
        person = principal(user)
        return person is not None and person.pk == grant.person_id
    if grant.agent_id is not None:
        return _both(user, grant.agent.is_admin)
    return _both(user, lambda u: perms.can(u, grant.workspace_id, perms.MEMBERS_MANAGE))


# ---- what a grant reaches ---------------------------------------------------------------


def _reaching_q(user) -> Q:
    """The grants naming `user`, their agent login, or a workspace they are in or below."""
    slugs = wsvc.with_ancestors(wsvc.user_workspace_slugs(user))
    return Q(workspace_id__in=slugs) | Q(agent__user=user) | Q(person=user)


def offered_q(user, slugs) -> Q:
    """The grants the receiving side sees, waiting ones included: those naming a workspace of
    `slugs` or above one, an agent of them, or the person deciding."""
    person = principal(user)
    q = Q(workspace_id__in=wsvc.with_ancestors(slugs)) | Q(agent__workspace_id__in=slugs) | Q(agent__user=user)
    return q if person is None else q | Q(person=person)


def usable_q(user) -> Q:
    """The active specialties `user` may use through an accepted grant."""
    if not getattr(user, "is_authenticated", False):
        return Q(pk__in=[])
    grants = SpecialtyGrant.objects.filter(_reaching_q(user), accepted_at__isnull=False)
    return Q(kind=AgentProject.SPECIALTY, status=AgentProject.ACTIVE, pk__in=grants.values("project_id"))


def only_use_of(user, project: AgentProject) -> SpecialtyGrant | None:
    """The grant `user` opens `project` by, or None when they read the project itself."""
    if project_reader_slugs(project) & wsvc.user_workspace_slugs(user):
        return None
    return project.use_grants.filter(_reaching_q(user), accepted_at__isnull=False).select_related("agent").first()


def home_of(grant: SpecialtyGrant) -> str:
    """The workspace on the receiving side ("" for a person's own)."""
    return grant.workspace_id or (grant.agent.workspace_id if grant.agent_id else "")


def covers(grant: SpecialtyGrant, agent: Agent) -> bool:
    """May `agent` work from the specialty by this grant? One given to a person never covers one."""
    if grant.agent_id is not None:
        return grant.agent_id == agent.pk
    return grant.workspace_id is not None and grant.workspace_id in wsvc.with_ancestors({agent.workspace_id})


def adopted_project_ids(agent: Agent) -> list[int]:
    rows = SpecialtyAdoption.objects.filter(agent=agent, grant__accepted_at__isnull=False).select_related("grant")
    return [a.grant.project_id for a in rows if covers(a.grant, agent)]


# ---- offering, accepting, ending ----------------------------------------------------------


def _subject(project: AgentProject, person, workspace: str, agent: str, email: str) -> dict:
    """The one side an offer names. An agent or a person is found only among those the person
    offering already shares a workspace with; anyone else is the 404 of nobody."""
    named = [v for v in (workspace, agent, email) if v]
    if len(named) != 1:
        raise ProjectScopeError("name one of a workspace, an agent or a person's email")
    mine = wsvc.user_workspace_slugs(person)
    if workspace:
        ws = Workspace.objects.filter(slug=workspace).first()
        if ws is None or ws.is_team:
            raise ProjectScopeError(f"no workspace '{workspace}'", 404)
        if ws.slug == project.workspace_id or ws.slug in project.workspace.ancestor_slugs():
            raise ProjectScopeError(f"'{workspace}' already reaches '{project.address}': it is the project's "
                                    "workspace or above it")
        return {"workspace": ws}
    if agent:
        row = Agent.objects.filter(slug=agent, workspace_id__in=mine).select_related("workspace").first()
        if row is None or row.workspace.is_team:
            raise ProjectScopeError(f"no agent '{agent}'", 404)
        return {"agent": row}
    who = get_user_model().objects.filter(email__iexact=email, is_active=True).first()
    if who is None or not (wsvc.user_workspace_slugs(who) & mine) or agent_of_login(who) is not None:
        raise ProjectScopeError(f"nobody with the address '{email}' is in a workspace of yours", 404)
    return {"person": who}


def offer(user, project: AgentProject, *, workspace: str = "", agent: str = "", email: str = "") -> SpecialtyGrant:
    """Offer use of `project`. Offering again returns the line there is."""
    if not may_offer(user, project):
        raise ProjectScopeError(f"giving use of {project.address} takes an admin of '{project.workspace_id}', "
                                "and an agent only in a turn one of them started", 403)
    if not project.is_specialty:
        raise ProjectScopeError(f"{project.address} is not a specialty: only a specialty's use is given to others")
    if project.workspace.is_team:
        raise ProjectScopeError("a team's project stays in the team")
    person = principal(user)
    subject = _subject(project, person, workspace.strip(), agent.strip(), email.strip())
    row, _ = SpecialtyGrant.objects.get_or_create(project=project, **subject, defaults={"offered_by": person})
    return row


def accept(user, grant: SpecialtyGrant) -> SpecialtyGrant:
    if not may_accept(user, grant):
        raise ProjectScopeError("accepting takes an admin of the workspace or agent it was offered to, or the person "
                                "it names; an agent only in a turn one of them started", 403)
    if grant.accepted_at is None:
        grant.accepted_at, grant.accepted_by = timezone.now(), principal(user)
        grant.save(update_fields=["accepted_at", "accepted_by"])
    return grant


def end(user, grant: SpecialtyGrant) -> list[str]:
    """Withdraw, decline or stop it, from either side. Returns the agents that stop working from it."""
    if not (may_offer(user, grant.project) or may_accept(user, grant)):
        raise ProjectScopeError("ending this takes an admin of either side", 403)
    slugs = sorted(grant.adoptions.values_list("agent__slug", flat=True))
    grant.delete()
    return slugs
