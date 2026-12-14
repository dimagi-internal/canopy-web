"""An agent accepts members from across its workspace tree: an AGENT setting, OFF by default.

An agent lives in one workspace (Hal in `connect`), but the people who should reach it are often
members of another workspace in the same tree (the parent `dimagi`, or a sibling division). With
this on, every member of any workspace in the agent's tree reaches it by their role there: any
member gets `read_only` (read mode), a member who may direct agent work there (`perms.AGENT_WORK`,
editor and up) gets `read_write` (drives the whole agent).

It is kept as two lines on the agent's OWN access list, each naming "everyone in the tree's root,
or any workspace below it" (`AgentGrant.include_below`) and marked `AgentGrant.managed =
TREE_MEMBERS`, so the one resolver (`grants.resolve`) decides it and the envelope and the access
page explain it. The lines change only here: the access-list routes refuse to edit or remove a
managed line by hand. An agent admin turns it on, as they may add any line to the agent's list.

Why off: workspace membership deliberately does not carry `editor` or `viewer` down the tree
(`WorkspaceMembership.INHERITS_DOWN`), because an organisation that auto-approves access requests
from its domain makes everyone at that domain an editor of it. Turning this on for an agent gives
all of them write on it.
"""
from __future__ import annotations

from django.db import transaction

from apps.workspaces import permissions as perms

from . import grants, rolecatalog, roles
from .models import AgentGrant

TREE_MEMBERS = "tree_members"

#: (lowest workspace role that counts, the agent role it gives). "" = any member. Driving the agent
#: follows the workspace capability for directing agent work, never a role name.
LINES = (
    ("", roles.READ_ONLY),
    (perms.ROLES.lowest_with(perms.AGENT_WORK), roles.READ_WRITE),
)


def tree_root(agent) -> str:
    """The slug of the root of the agent's workspace tree (its own workspace when it has no parent)."""
    return ([agent.workspace_id, *agent.workspace.ancestor_slugs()])[-1]


def is_on(agent) -> bool:
    return AgentGrant.objects.filter(agent=agent, managed=TREE_MEMBERS).exists()


def _key(root: str, at_least: str) -> str:
    return AgentGrant.key_of(AgentGrant.WORKSPACE, subject_workspace=root, at_least=at_least,
                             include_below=True)


def turn_on(agent, actor) -> list[AgentGrant]:
    """Write the two lines. Refuses (`grants.LineError`) when a person already wrote a line for the
    same people on this agent: two lines for one subject cannot both live on its list, and silently
    taking theirs over would change a line someone chose."""
    if agent.workspace.is_team:
        raise grants.LineError("a team's agents answer only the team; add the people to the team instead")
    root = tree_root(agent)
    keys = [_key(root, at_least) for at_least, _ in LINES]
    with transaction.atomic():
        clash = (AgentGrant.objects.select_for_update()
                 .filter(agent=agent, subject_key__in=keys).exclude(managed=TREE_MEMBERS).first())
        if clash is not None:
            raise grants.LineError(
                f"{grants.describe(clash)} is already on {agent.slug}'s list; remove that line first, "
                "then turn this on")
        out = []
        for at_least, role in LINES:
            row = rolecatalog.role_for(agent.workspace_id, role)
            if row is None:
                raise grants.LineError(f"no role called {role!r} is available to {agent.slug}")
            line, _ = AgentGrant.objects.get_or_create(
                agent=agent, subject_key=_key(root, at_least),
                defaults={"kind": AgentGrant.WORKSPACE, "subject_workspace_id": root, "at_least": at_least,
                          "include_below": True, "role": role, "role_def": row, "verified": False,
                          "managed": TREE_MEMBERS, "granted_by": actor,
                          "note": "accepts members from across its workspace tree (an agent setting)"})
            out.append(line)
        return out


def open_to_team(team, by) -> None:
    """A new team's people use its agents: the same two lines, as the team's own defaults (`workspaces.teams.on_made`)."""
    for at_least, role in LINES:
        AgentGrant.objects.create(
            workspace=team, kind=AgentGrant.WORKSPACE, subject_workspace=team, at_least=at_least, role=role,
            role_def=rolecatalog.role_for(team.slug, role), verified=False, granted_by=by,
            note="the team's people use the team's agents")


def turn_off(agent) -> int:
    return AgentGrant.objects.filter(agent=agent, managed=TREE_MEMBERS).delete()[0]
