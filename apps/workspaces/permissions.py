"""What each workspace role may DO — the one table, and the only way to it.

The roles and permissions are defined, beside the agent roles they are often
confused with, in `docs/architecture/access.md`.

`services` answers "what is this person's role here?" (`membership`,
`member_role`), and `models.WorkspaceMembership.ROLE_RANK` orders the roles.
This module answers the question every gate actually asks: **may this person
do X in this workspace?** Code outside `apps/workspaces/` asks it here, by
permission, and never names a role — `tests/test_roles_named_only_in_workspaces.py`
fails the build on a role constant, a `member_role(...)` comparison, or a role
set anywhere else.

Why a table rather than `has_role_at_least(..., EDITOR)` at each call site: the
same tier was found spelled five ways (`role in {editor,
owner}`, `!= OWNER`, `filter(role=OWNER)`, `_require_role(OWNER)`, rank), and
two of them silently changed meaning the moment a role was inserted between
editor and owner. With the table, adding or moving a role is one edit here,
and every gate follows.

Permissions are named for what they PROTECT, not for a page, so one is
reused across surfaces that share a trust decision (every product surface's
writes are `CONTENT_WRITE`).
"""
from __future__ import annotations

from apps.common.rolesets import RoleSet

from .models import WorkspaceMembership as _M

# --- membership -----------------------------------------------------------------

#: Read anything the workspace owns that is not a log: the board, agents, chats
#: you are in, product content. Talking to an agent and deciding its asks.
READ = "read"

# --- editor: making things --------------------------------------------------------

#: Create, change or delete product content: projects, walkthroughs,
#: shareouts, reviews, DDD runs and narratives, storyboards, issues, feedback
#: dispositions, contacts.
CONTENT_WRITE = "content.write"

#: Reshape an agent and direct its work: edit it, its skills, schedules, tasks
#: and routing; run turns; raise asks that dispatch work. NOT its keys — those
#: are the agent's admins' (`Agent.is_admin`) — and not `auto`: setting `auto` on a
#: dispatch, a routing rule or the agent's switch is an admin's, and a turn an editor
#: starts runs manual when their access-list line says so (docs/architecture/access.md).
AGENT_WORK = "agent.work"

#: Type into a runner-discovered emdash session (someone's live box).
SESSION_DRIVE = "session.drive"

#: Write to the workspace's event log (runners report alarms as their owner).
EVENTS_WRITE = "events.write"

# --- admin: running the workspace -----------------------------------------------

#: Read the workspace's LOGS: the event log, every turn's prompt, ledger, raw
#: transcript and caller context, stuck turns, runner drills, host-site
#: health. Below admin you read the turns you started, and the chats you are in.
LOGS_READ = "logs.read"

#: Invite people, reissue and revoke invites, see invite links, and change or
#: remove members — always strictly BELOW your own role (`may_manage_member`).
MEMBERS_MANAGE = "members.manage"

#: The workspace's integrations: inbound mailboxes and push config, host
#: sites (list, test, read health and what a site publishes; connecting or
#: changing one is OWN), Slack history and sync.
INTEGRATIONS = "integrations"

#: The workspace's default runner order: which box takes repo turns, and every
#: agent here (and in workspaces below) that has no order of its own. Routing
#: work to boxes the workspace can already use — not a key.
RUNNERS_ROUTE = "runners.route"

#: How long the CONTENT of this workspace's chats and turns is kept
#: (apps/retention). Admin, not owner: it is
#: running the workspace, the same tier that already reads every turn's
#: content. Every change is written to the event log.
RETENTION_MANAGE = "retention.manage"

#: Which turns this workspace refuses before they run (apps/admission): add,
#: change, disable and delete admission rules. Admin, beside retention: it is
#: running the workspace, and every change is written to the event log.
ADMISSION_MANAGE = "admission.manage"

#: Start or decline a PROPOSED project (its decision card, `apps/agents/
#: proposals.py`) — the workspace's call, beside the project's own
#: `owner_user`, who may too. Backing it is any
#: member's; deciding it is not.
PROJECTS_DECIDE = "projects.decide"

#: Canopy learning in this workspace and below it (apps/brain): whether learners may
#: read its sessions at all ("Learning reads"), its system findings, starting a
#: learner's run and configuring a learner whose operator agent lives here. Admin,
#: beside retention: it is running the workspace. A person's own consent is never
#: this; only they set it.
BRAIN_MANAGE = "brain.manage"

#: Read the sessions of a member who is in LEARNING MODE (their own act, or an owner's for
#: them), in this workspace and below: read-only, never a sensitive one, never a pull
#: (`canopy_sessions.access._learning_mode_q`). Admin, beside `logs.read`: the same tier
#: already reads every turn's content here. Nobody's sessions are read without learning mode.
LEARNING_READ = "learning.read"

#: Run the session housekeeping by hand and switch it off or on: the orphan reaper, the
#: turn-end settle and the stale-handoff nudges, each with a dry run
#: (`canopy_sessions.housekeeping`). Admin: it is running the workspace. Whoever may start a
#: runner's readiness drill (`can_administer_runner`) may too, for the workspaces that box serves.
SESSIONS_OPERATE = "sessions.operate"

# --- owner: the keys --------------------------------------------------------------

#: Delete the workspace, nest or detach it, the shared vault, the Slack app
#: itself (config token, install, declare-an-agent), agents' credentials by
#: virtue of being every agent's admin, and transferring an agent's ownership.
#: A workspace ADMIN holds none of this: running a workspace is not holding its
#: agents' keys.
OWN = "own"

#: Hold this workspace's work (and every workspace's below it) and stop what is
#: running there — the workspace kill switch. Owner and superuser: it cuts
#: everyone's work off, so it sits with the keys.
CONTROL = "control"

MINIMUM_ROLE: dict[str, str] = {
    READ: _M.VIEWER,
    CONTENT_WRITE: _M.EDITOR,
    AGENT_WORK: _M.EDITOR,
    SESSION_DRIVE: _M.EDITOR,
    EVENTS_WRITE: _M.EDITOR,
    LOGS_READ: _M.ADMIN,
    MEMBERS_MANAGE: _M.ADMIN,
    INTEGRATIONS: _M.ADMIN,
    RUNNERS_ROUTE: _M.ADMIN,
    RETENTION_MANAGE: _M.ADMIN,
    ADMISSION_MANAGE: _M.ADMIN,
    PROJECTS_DECIDE: _M.ADMIN,
    BRAIN_MANAGE: _M.ADMIN,
    LEARNING_READ: _M.ADMIN,
    SESSIONS_OPERATE: _M.ADMIN,
    OWN: _M.OWNER,
    CONTROL: _M.OWNER,
}


#: The one role -> permission-set engine (`apps/common/rolesets.py`, shared with the agent's
#: roles), built from `MINIMUM_ROLE` and the ladder `models.WorkspaceMembership.ROLE_RANK`:
#: each role holds every permission whose minimum is at or below it. Nothing here is a second
#: table; `MINIMUM_ROLE` stays the one place a permission's tier is set.
#:
#: A GUEST is not on the ladder: it holds no workspace permission, is no role an access-list
#: line can name (`is_role`), and meets no floor, not even "any member" (`role_meets(_, "")`).
#: `MINIMUM_ROLE` must never name it (`tests/test_app_members_never_leak.py`).
ROLES = RoleSet.ladder(
    "workspace", MINIMUM_ROLE,
    [(role, [c for c, minimum in MINIMUM_ROLE.items() if minimum == role])
     for role in sorted(_M.ROLE_RANK, key=_M.ROLE_RANK.__getitem__) if role != _M.GUEST])


def _rank(role: str | None) -> int:
    return ROLES.rank(role)


def role_allows(role: str | None, permission: str) -> bool:
    """Does `role` hold `permission`? For a caller that already has the role in
    hand (a listing that read every membership once). An unknown permission raises."""
    return ROLES.allows(role, permission)


def role_meets(role: str | None, floor: str) -> bool:
    """Is `role` the workspace role named `floor`, or stronger? For data that stores a
    workspace role by name (an access-list line "editors of connect"); `floor` must be
    a workspace role, `""` meaning any member. A non-member (`role` None) meets nothing,
    and neither does a guest: a guest is not "any member"."""
    if not floor:
        return ROLES.is_role(role)
    return ROLES.at_least(role, floor)


def is_role(name: str) -> bool:
    """Is `name` a workspace role someone can hold (not a superuser cap)?"""
    return ROLES.is_role(name) and name != _M.SUPERUSER


def can(user, workspace, permission: str) -> bool:
    """May `user` exercise `permission` in `workspace` (a `Workspace` or slug)?
    False for a non-member, an anonymous user, or an unknown permission's
    KeyError — which is raised, not swallowed: a typo must not read as "no"."""
    from . import services

    if not getattr(user, "is_authenticated", False):
        return False
    minimum = MINIMUM_ROLE[permission]
    return services.has_role_at_least(user, workspace, minimum)


def slugs_with(user, permission: str, within: set[str] | None = None) -> set[str]:
    """The workspaces (of `within`, default all of the user's) where `user`
    holds `permission`. For listings and bulk writes that span tenants."""
    from . import services

    if not getattr(user, "is_authenticated", False):
        return set()
    # Every role in one read (`services.member_roles`), not a membership walk per
    # workspace — this runs on every runner's claim poll.
    roles = services.member_roles(user)
    candidates = within if within is not None else set(roles)
    return {s for s in candidates if role_allows(roles.get(s), permission)}


def user_ids_with(workspace, permission: str) -> set[int]:
    """Everyone who holds `permission` in `workspace` (a `Workspace` or slug), inherited roles
    included (`services.effective_memberships`): the listing counterpart of `can`."""
    from . import services  # noqa: PLC0415 — services imports this module

    return {m.user_id for m in services.effective_memberships(workspace) if role_allows(m.role, permission)}


def request_slugs_with(request, permission: str) -> set[str]:
    """`slugs_with`, scoped like a BULK write: a pinned `/api/w/{ws}/` call
    considers exactly that workspace — never the ones below it, which a pinned
    READ covers — and an unpinned one by a caller in more than one tenant tree is
    refused (`services.write_scope`). For a LIST gated by a permission use
    `request_read_slugs_with`."""
    from . import services

    return slugs_with(request.user, permission, within=services.request_write_slugs(request))


def request_read_slugs_with(request, permission: str) -> set[str]:
    """`slugs_with` over a LIST's scope (`services.request_workspace_slugs`: a
    pinned read covers the caller's workspaces below the pin) — for a read gated
    by a permission, e.g. the event log (`LOGS_READ`)."""
    from . import services

    return slugs_with(request.user, permission, within=services.request_workspace_slugs(request))


def request_member_slugs_with(request, permission: str) -> set[str]:
    """`request_slugs_with` for a BY-ID gate: never refused, because acting on
    one object you are a member of mixes no tenants (`services.member_scope`)."""
    from . import services

    return slugs_with(request.user, permission, within=services.request_member_slugs(request))


def is_owner(user, workspace) -> bool:
    """Shorthand for `can(user, workspace, OWN)` — the question listings of
    "who holds the keys" ask, e.g. `Agent.is_admin`."""
    return can(user, workspace, OWN)


def may_manage_member(actor_role: str | None, target_role: str | None,
                      new_role: str | None = None) -> bool:
    """May someone holding `actor_role` change a member holding `target_role`
    (to `new_role`, or remove them when `new_role` is None), or invite at
    `target_role`?

    An owner or a superuser may do anything to anyone (the last-owner guard is
    separate, in `services`) — so an owner can make or remove a superuser, and a
    superuser an owner. Anyone else with MEMBERS_MANAGE acts only STRICTLY below
    themselves, and may only grant a role strictly below themselves — so an
    admin can invite, promote and remove viewers and editors, but can neither
    make another admin nor touch one, and nothing short of an owner can mint an
    owner.
    """
    if actor_role in (_M.OWNER, _M.SUPERUSER):
        return True
    if not role_allows(actor_role, MEMBERS_MANAGE):
        return False
    mine = _rank(actor_role)
    if target_role is not None and _rank(target_role) >= mine:
        return False
    if new_role is not None and _rank(new_role) >= mine:
        return False
    return True
