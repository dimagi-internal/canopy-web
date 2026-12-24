"""A specialty: a project whose toolbox several agents ADOPT.

An ordinary project is a piece of work with an end. A specialty (`AgentProject.kind`) is
a way of working with none: how to program, how to manage a product, how to design a
screen. It is the same row with the same toolbox (its files, skills, listed servers), and
an agent adopts it by being one of its member agents. Nothing about the agent changes:
not its name, voice, access or repo.

What adopting does is one line in every full-profile turn of the agent
(`held_by`, the envelope's `specialties`): which specialties it holds, when to use each,
and how to open one. The guide and the skills load only when the work asks
(`apps/mcp/project_gateway.py`).

That line, and the skills behind it, are instructions to somebody else's agent, so:

* `require_adoptable`: an agent is made to adopt only by someone who may change that
  agent (`access.may_edit_agent`), not by any editor of the project;
* `require_define`: what the line says, what its services and knowledge base say and who
  leads are changed only by the specialty's own people, a workspace owner or its lead
  agent's login. A route that writes any of it asks `gates.require_specialty_define`;
* the lead agent speaks for whoever its turn acts for: for a person who may change neither
  that agent nor the specialty, its login defines and publishes nothing;
* `project_files.agent_may_publish`: its files are published by its lead agent or its
  people; another member agent drafts;
* `specialty_sharing`: another organisation gets USE of one, accepted by its own admin,
  and its agents adopt it without joining the project (`adopt`);
* it holds no vault, so adopting never carries a secret, and it is never personal.

Doc: `docs/architecture/specialties.md`.
"""
from __future__ import annotations

from django.db import transaction
from django.db.models import Q

from apps.harness import turn_asker

from . import access, project_members, specialty_sharing
from .models import Agent, AgentProject, SpecialtyAdoption, SpecialtyGrant
from .services import ProjectScopeError, project_read_q

USE_WHEN_MAX = 300
#: Adopters read these every turn, so one agent adopts at most this many.
HELD_MAX = 8

#: What a patch may change on a specialty only for `may_define`: what its adopters are
#: told, and who may publish to them.
_DEFINING = frozenset({"kind", "use_when", "name", "outcome", "handle", "workspace", "steward",
                       "owner_email", "lead_email", "visibility"})


def may_define(user, project: AgentProject) -> bool:
    """Its people, an owner of its workspace, or its lead agent's own login."""
    if project.agent_id is not None and project.agent.is_own_login(user):
        asker = turn_asker.of(user)
        return asker is None or _one_of_its_people(asker.user, project) or access.may_edit_agent(user, project.agent)
    return _one_of_its_people(user, project)


def _one_of_its_people(user, project: AgentProject) -> bool:
    return project_members.is_member(project, user) or project_members.may_manage(project, user)


def require_define(user, project: AgentProject, what: str = "changing it") -> None:
    """Raise unless `project` is ordinary, or `user` may say what this specialty tells its adopters."""
    if project.is_specialty and not may_define(user, project):
        raise ProjectScopeError(f"{project.address} is a specialty other agents work from: {what} is for its "
                                "people, an owner of its workspace or its lead agent. Another agent on it drafts "
                                "a change to its files instead", 403)


def _differs(project: AgentProject, key: str, value) -> bool:
    """A null counts as empty: on `owner_email` it clears the lead."""
    now = {"steward": project.agent_slug or "", "workspace": project.workspace_id,
           "owner_email": (project.owner_user.email if project.owner_user_id else ""),
           "lead_email": (project.owner_user.email if project.owner_user_id else "")}.get(
               key, getattr(project, key, None))
    return str(value or "").strip() != str(now or "").strip()


def before_patch(user, project: AgentProject, data: dict) -> set[int]:
    """Check a PATCH body against `project` as it stands, and return the agents that already
    adopted it (none, while it is an ordinary project)."""
    becoming = data.get("kind") == AgentProject.SPECIALTY and not project.is_specialty
    if becoming and not may_define(user, project):
        raise ProjectScopeError("making a project a specialty is for its people, an owner of its workspace or its "
                                "lead agent", 403)
    if (project.is_specialty and data.get("kind") not in (None, AgentProject.SPECIALTY)
            and project.use_grants.exists()):
        raise ProjectScopeError("others have been given use of this specialty: remove them from its access list "
                                "before making it an ordinary project", 409)
    if project.is_specialty and any(_differs(project, k, v) for k, v in data.items() if k in _DEFINING):
        require_define(user, project)
    if (project.is_specialty and project.status != AgentProject.ACTIVE
            and str(data.get("status") or "").strip().lower() == AgentProject.ACTIVE):
        # Its agents may have adopted others while it was off.
        for agent in project.member_agents.all():
            _refuse_past_cap(agent, _held(agent))
    return set(project.member_agents.values_list("pk", flat=True)) if project.is_specialty else set()


def settle(user, project: AgentProject, adopted_before: set[int] = frozenset()) -> None:
    """After a create or a patch, inside its transaction: a specialty keeps its rules, and
    every agent that has just come to adopt it may be changed by `user`."""
    if not project.is_specialty:
        return
    if not project.use_when:
        raise ProjectScopeError("a specialty says when to use it (`use_when`): its agents read that line every turn")
    if project.is_personal:
        raise ProjectScopeError("a personal project cannot be a specialty: make it a workspace project first")
    if project.status == AgentProject.PROPOSED:
        raise ProjectScopeError("a proposed project cannot be a specialty until it is started", 409)
    if project.pk and project.vault_attachments.exists():
        raise ProjectScopeError("a vault serves this project, and a specialty holds none (adopting one never gives an "
                                "agent a secret): detach the vault, or keep it an ordinary project", 409)
    require_adoptable(user, project.member_agents.exclude(pk__in=adopted_before).select_related("workspace", "owner"))


def _held_by_q(agent: Agent) -> Q:
    """The active specialties `agent` works from: as a member agent, or by use it was given."""
    return Q(kind=AgentProject.SPECIALTY, status=AgentProject.ACTIVE) & (
        Q(pk__in=AgentProject.member_agents.through.objects.filter(agent=agent).values("agentproject_id"))
        | Q(pk__in=specialty_sharing.adopted_project_ids(agent)))


def _held(agent: Agent) -> int:
    return AgentProject.objects.filter(project_read_q(None)).filter(_held_by_q(agent)).count()


def _refuse_past_cap(agent: Agent, others: int) -> None:
    """`others`: how many specialties `agent` holds beside the one it is getting."""
    if others >= HELD_MAX:
        raise ProjectScopeError(f"{agent.slug} already works from {others} specialties, the most one agent may: "
                                "take it off one first", 409)


def require_adoptable(user, agents) -> None:
    """`agents` have just been put on a specialty by `user`."""
    for agent in agents:
        _refuse_past_cap(agent, _held(agent) - 1)
        if not access.may_edit_agent(user, agent):
            raise ProjectScopeError(f"adopting a specialty changes how {agent.slug} works: "
                                    f"{access.edit_refusal(agent)}", 403)


def adopt(user, grant: SpecialtyGrant, agent: Agent) -> SpecialtyAdoption:
    """`agent` works from the specialty `grant` gives use of. Asks what adopting always asks
    (`require_adoptable`), and that the grant is accepted and covers the agent."""
    project = grant.project
    if grant.accepted_at is None:
        raise ProjectScopeError("this offer has not been accepted yet", 409)
    if not project.is_specialty or project.status != AgentProject.ACTIVE:
        raise ProjectScopeError(f"{project.address} is not in use right now", 409)
    if not specialty_sharing.covers(grant, agent):
        raise ProjectScopeError(f"use of {project.address} was not given to {agent.slug}")
    if project.member_agents.filter(pk=agent.pk).exists():
        raise ProjectScopeError(f"{agent.slug} is already on {project.address}", 409)
    with transaction.atomic():
        row, made = SpecialtyAdoption.objects.get_or_create(
            grant=grant, agent=agent, defaults={"adopted_by": specialty_sharing.principal(user)})
        if made:
            require_adoptable(user, [agent])
    return row


def held_by(agent: Agent | None) -> list[dict]:
    """The specialties `agent` holds, for its turn: `[{address, name, use_when}]`. Only one
    that is active and carries something, since the line says to open it."""
    if agent is None:
        return []
    rows = (AgentProject.objects.filter(project_read_q(None)).filter(_held_by_q(agent))
            .filter(Q(served__isnull=False) | Q(file_revisions__status="published"))
            .distinct().order_by("workspace_id", "handle")[:HELD_MAX])
    return [{"address": p.address, "name": p.name, "use_when": p.use_when} for p in rows]
