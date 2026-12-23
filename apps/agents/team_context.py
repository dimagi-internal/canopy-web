"""What an agent in a team is told about that team, on every turn (the envelope's `team`).

A team's agents work together, so each needs to know what the team is for, who else is in it and what
each of them does. That is read here, live, so nobody writes it into each agent's own files and a
change to the team reaches all of them on their next turn. docs/architecture/teams.md.
"""
from __future__ import annotations

from apps.workspaces import services as wsvc

from .models import Agent

#: At most this many of each are named (the counts say when there are more), each agent's
#: description cut to this many characters: it is read at the start of every turn.
NAMED_MAX = 25
DESCRIPTION_MAX = 240


def _no_address(team) -> str:
    return ""


_address_of = _no_address


def register_address(fn) -> None:
    """Mail (a product app, which this may not import) says what a team's own address is, "" for none."""
    global _address_of  # noqa: PLW0603 — one provider, set once at start-up
    _address_of = fn


def _line(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= DESCRIPTION_MAX else text[:DESCRIPTION_MAX - 1].rstrip() + "…"


def for_agent(agent) -> dict | None:
    """`{slug, name, purpose, address, people, agents, people_count, agents_count}` of the team `agent`
    lives in; None for one that lives in a workspace. `agents` leaves out the agent itself."""
    team = agent.workspace if agent is not None and agent.workspace_id else None
    if team is None or not team.is_team:
        return None
    rows = wsvc.effective_memberships(team)
    agent_of = wsvc.agent_slugs_of([r.user_id for r in rows])
    slugs = set(agent_of.values())
    here = {a.slug: a for a in Agent.objects.filter(workspace=team)}
    # An agent of another workspace that was added as a member is in the team too.
    here.update({a.slug: a for a in Agent.objects.filter(slug__in=slugs - set(here))})
    here.pop(agent.slug, None)
    people = sorted(({"name": r.user.get_full_name().strip() or r.user.email, "email": r.user.email, "role": r.role}
                     for r in rows if r.user_id not in agent_of), key=lambda p: p["email"])
    agents = [{"slug": a.slug, "name": a.display_name, "email": a.email or "", "description": _line(a.description)}
              for _, a in sorted(here.items())]
    return {"slug": team.slug, "name": team.display_name, "purpose": team.purpose, "address": _address_of(team),
            "people": people[:NAMED_MAX], "agents": agents[:NAMED_MAX],
            "people_count": len(people), "agents_count": len(agents)}
