"""Which agent looks into an organisation's failures (`auto_debug`), and who may be named.

Each organisation names its own, on its Health page, and none is named until a person who runs it
does. The agent reads what failed work left behind, so it is one of the organisation's top
workspace, where the failures' investigations are kept: naming it lets nobody outside that
workspace read them. One that has since moved out counts as none."""
from __future__ import annotations

from apps.agents.models import Agent
from apps.workspaces import services as wsvc

from .models import RepairAgent


class Refused(ValueError):
    """Why this agent cannot be named, for the person naming it."""


def organisation_of(workspace_slug: str) -> str:
    return wsvc.tree_roots({workspace_slug})[workspace_slug]


def for_workspace(workspace_slug: str | None) -> Agent | None:
    """The agent named by the organisation `workspace_slug` is in, None when it named none."""
    if not workspace_slug:
        return None
    root = organisation_of(workspace_slug)
    return (Agent.objects.filter(pk__in=RepairAgent.objects.filter(workspace_id=root).values("agent"), workspace_id=root)
            .select_related("workspace", "owner", "user").first())


def candidates(organisation: str) -> list[Agent]:
    """Who may be named: an agent of the top workspace with its own login there, which it needs to
    record what it found."""
    agents = Agent.objects.filter(workspace_id=organisation, user__isnull=False).select_related("user")
    return sorted((a for a in agents if wsvc.member_role(a.user, organisation) is not None),
                  key=lambda a: (a.display_name or a.slug).lower())


def name(workspace, agent_slug: str, *, by) -> Agent | None:
    """Name the agent (`""`: nobody) for `workspace`, an organisation's top workspace."""
    if not agent_slug:
        RepairAgent.objects.filter(workspace=workspace).delete()
        return None
    agent = next((a for a in candidates(workspace.slug) if a.slug == agent_slug), None)
    if agent is None:
        raise Refused(f"{agent_slug} cannot look into failures here: name an agent of {workspace.slug} that has its "
                      "own canopy login")
    RepairAgent.objects.update_or_create(workspace=workspace, defaults={"agent": agent, "set_by": by})
    return agent
