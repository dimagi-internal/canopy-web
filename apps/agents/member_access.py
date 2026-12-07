"""Members inherit agent access: a workspace setting, OFF by default.

On, every member of the workspace reaches every agent in it and below the way their
workspace role says: any member gets `read_only` (read mode), an editor or above gets
`read_write` (drives the whole agent). It is kept as two DEFAULT LINES on the workspace,
marked `AgentGrant.managed = MEMBERS_INHERIT`, so the one resolver (`grants.resolve`) decides
it, the envelope and the access page explain it, and an agent that opts out of its
workspace's defaults (`Agent.inherit_workspace_defaults`) opts out of this too. The lines
change only here: the defaults routes refuse to edit or remove a managed line by hand.

Why off: workspace membership deliberately does not carry `editor` or `viewer` down the tree
(`WorkspaceMembership.INHERITS_DOWN`), because an organisation that auto-approves access
requests from its domain makes everyone at that domain an editor. Turning this on at such a
workspace gives all of them write on every agent below it; the workspace owner decides that
(`api_access_list._require_default_rights`: a default that gives write is the owner's).
"""
from __future__ import annotations

from django.db import transaction

from apps.workspaces import permissions as perms

from . import grants, rolecatalog, roles
from .models import AgentGrant

MEMBERS_INHERIT = "members_inherit"

#: (lowest workspace role that counts, the agent role it gives). "" = any member. Driving an agent
#: follows the workspace capability for directing agent work (`perms.AGENT_WORK`), never a role name.
LINES = (
    ("", roles.READ_ONLY),
    (perms.ROLES.lowest_with(perms.AGENT_WORK), roles.READ_WRITE),
)


def is_on(workspace) -> bool:
    return AgentGrant.objects.filter(workspace=workspace, managed=MEMBERS_INHERIT).exists()


def _key(workspace, at_least: str) -> str:
    return AgentGrant.key_of(AgentGrant.WORKSPACE, subject_workspace=workspace.pk, at_least=at_least)


def turn_on(workspace, actor) -> list[AgentGrant]:
    """Write the two lines. Refuses (`grants.LineError`) when a person already wrote a default
    for the same people: two lines for one subject cannot both live on the workspace, and
    silently taking theirs over would change a line someone chose."""
    keys = [_key(workspace, at_least) for at_least, _ in LINES]
    with transaction.atomic():
        clash = (AgentGrant.objects.select_for_update()
                 .filter(workspace=workspace, subject_key__in=keys).exclude(managed=MEMBERS_INHERIT).first())
        if clash is not None:
            raise grants.LineError(
                f"a default for {grants.describe(clash)} is already on this workspace; remove it first, "
                "then turn this on")
        out = []
        for at_least, role in LINES:
            row = rolecatalog.role_for(workspace.slug, role)
            if row is None:
                raise grants.LineError(f"no role called {role!r} is available in {workspace.slug}")
            line, _ = AgentGrant.objects.get_or_create(
                workspace=workspace, subject_key=_key(workspace, at_least),
                defaults={"kind": AgentGrant.WORKSPACE, "subject_workspace": workspace, "at_least": at_least,
                          "role": role, "role_def": row, "verified": False, "managed": MEMBERS_INHERIT,
                          "granted_by": actor,
                          "note": "members inherit agent access (a workspace setting)"})
            out.append(line)
        return out


def turn_off(workspace) -> int:
    return AgentGrant.objects.filter(workspace=workspace, managed=MEMBERS_INHERIT).delete()[0]
