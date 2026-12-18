"""What the database says about people and agents — the facts `turn_context.resolve_turn_context` reads.

A leaf under `access`: it reads roles (`wsvc`), access lists (`grants`) and `AgentAdmin`
and decides nothing, so `apps/harness` can ask it without importing the rule.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from apps.workspaces import services as wsvc

from . import grants
from .models import AgentAdmin


@dataclass(frozen=True)
class Membership:
    """What the database says about one person and one agent — all the rule reads
    about them: their role in the agent's workspace (`wsvc.member_role`, None =
    not a member) and whether they hold an explicit `AgentAdmin` grant (None =
    not read; `Agent.is_admin` reads it if it needs it)."""

    role: str | None
    granted: bool | None = None
    #: Their effective role in EVERY workspace, when the caller read them in bulk
    #: (`wsvc.member_roles_of`) — what an access-list line naming another workspace asks.
    roles: Mapping[str, str] | None = None
    #: The agent's access list, when the caller read it in bulk (`Standings`).
    lines: list | None = None
    #: {workspace: every workspace below it} for the subtree lines of the lists read in bulk.
    descendants: Mapping[str, frozenset[str]] | None = None


def standing_of(user, agent) -> Membership:
    return Membership(wsvc.member_role(user, agent.workspace_id))


def _agent_facts(agents) -> tuple[dict, dict]:
    """Each agent's grant lines and its admins, {agent id: ...}. Inside a `read_once` block
    (a keeper's poll builds a `Standings` for each set of agents it asks about) each agent's
    are read once for the block; outside one, read now. Read-only: callers do not mutate."""
    from .credentials.vault_members import read_once_memo  # noqa: PLC0415 — vault_members imports this module

    memo = read_once_memo()
    lines = memo.setdefault("standing-lines", {}) if memo is not None else {}
    admins = memo.setdefault("standing-admins", {}) if memo is not None else {}
    missing = [a for a in agents if a.pk not in lines]
    if missing:
        lines.update(grants.lines_for_many(missing))
        fresh: dict[int, dict[int, AgentAdmin]] = {a.pk: {} for a in missing}
        for g in AgentAdmin.objects.filter(agent__in=fresh).select_related("granted_by"):
            fresh[g.agent_id][g.user_id] = g
        admins.update(fresh)
    return {a.pk: lines[a.pk] for a in agents}, {a.pk: admins[a.pk] for a in agents}


class Standings:
    """`standing_of` for many people and many agents, read at once: every role of
    every person (`wsvc.member_roles_of`) and every agent's grants, in a fixed
    number of queries however many pairs are then asked. For a view that judges
    many (person, agent) pairs — the agent topology, the roster — so it asks
    the rule per pair without a membership read per pair.

    Read per request and dropped with it: not a cache, nothing to invalidate.
    Asking about a person it was not given raises, rather than reading them as
    a non-member."""

    def __init__(self, users, agents, *, roles: dict | None = None) -> None:
        # `roles`: `wsvc.member_roles_of(users)`, when the caller already read it for them.
        self._roles = wsvc.member_roles_of(users) if roles is None else roles
        agents = list(agents)
        lines, admins = _agent_facts(agents)
        self._lines = lines
        subtree = {ln.subject_workspace_id for lines in self._lines.values() for ln in lines
                   if ln.kind == grants.AgentGrant.WORKSPACE and ln.include_below}
        self._below = ({s: frozenset(v) for s, v in wsvc.descendant_map(subtree).items()}
                       if subtree else {})
        self.grants: dict[int, dict[int, AgentAdmin]] = admins

    def lines_of(self, agent) -> list:
        """The agent's access list (its own lines and the workspace defaults it inherits)."""
        return self._lines[agent.pk]

    def of(self, user, agent) -> Membership:
        mine = self._roles[user.pk]
        return Membership(mine.get(agent.workspace_id), user.pk in self.grants[agent.pk], mine,
                        self._lines[agent.pk], self._below)

    def role(self, user_id: int, workspace_id) -> str | None:
        """The person's role in the workspace (direct or inherited), from what was read."""
        return self._roles[user_id].get(workspace_id)

    def is_admin(self, user, agent) -> bool:
        """`agent.is_admin(user)`, from what was read."""
        if self.role(user.pk, agent.workspace_id) is None:
            # Not a member of the agent's workspace: never its admin (`Agent.is_admin` fails
            # closed on a missing role). Most pairs a fleet asks are this one, answered
            # without building their standing.
            return False
        st = self.of(user, agent)
        return agent.is_admin(user, role=st.role, granted=st.granted)
