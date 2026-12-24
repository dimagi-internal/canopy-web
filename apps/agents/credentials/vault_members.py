"""Who may open a vault: its members.

A vault's membership is first-class and is the union of two sources, each kept
with the member so a page can always say WHY someone can open it:

* **direct** — a `VaultMember` row: a person added by name;
* **linked** — a `VaultLink` rule, re-read on every question so it follows the
  set it names: everyone with full access to an agent (`access.roster`; the
  agent's owner comes in as `owner`, its admins as `admin`) and everyone holding an active
  license to use it directly, or the owners / admins of a workspace (inherited
  down the tree as those roles are), or what a workspace vault is attached to.

**A project gives its PEOPLE, never its agents' rosters.** A vault attached to a project
is read in the turns of the project's member agents, but who may open it is the project's
own members (`project_members`). An agent's full-access list is about that agent: being
able to use Eva does not put you on every project Eva works on.

A person's role is the highest any source gives them, in the agent's words:
`owner` and `admin` (see and edit values, change membership) above `member` (open
the values from their own browser and machines).

The machine layer asks the same question of a device's PERSON
(`person_of_device`): a machine may hold a vault's key only while the person it
works for is a member, so approving a machine never grants by itself.
"""
from __future__ import annotations

import contextvars
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from django.db import transaction
from django.db.models import Q

from apps.workspaces import services as wsvc

from .. import access, project_members
from ..member_roles import (
    ADMIN,
    ASSIGNABLE,
    MEMBER,
    OWNER,
    Membership,
    MembershipError,
    is_admin,
    not_a_person,
    role_named,
)
from ..member_roles import add as _add
from ..models import (
    Agent,
    AgentLicense,
    Vault,
    VaultAttachment,
    VaultLink,
    VaultMember,
)
from ..standings import Standings

logger = logging.getLogger(__name__)

def vault_for_agent(agent: Agent) -> Vault | None:
    """The agent's vault, made (linked to the agent) the first time it is asked
    for. None for an agent with no workspace: it has no members to give one."""

    if not agent.workspace_id:
        return None
    memo = _vault_of.get()
    if memo is not None and agent.pk in memo:
        return memo[agent.pk]
    v = Vault.objects.filter(agent=agent).first()
    if v is not None:
        if memo is not None:
            memo[agent.pk] = v
        return v
    with transaction.atomic():
        v, made = Vault.objects.get_or_create(
            agent=agent, defaults={"workspace_id": agent.workspace_id, "kind": Vault.AGENT, "name": agent.slug})
        if made:
            VaultLink.objects.create(vault=v, kind=VaultLink.AGENT, agent=agent, role=MEMBER)
    return v


def prime_vaults(agents) -> None:
    """Inside `read_once`, read the vaults of all of `agents` at once for `vault_for_agent`
    (one read, not one an agent). An agent with no vault yet is left to make its own."""
    memo = _vault_of.get()
    if memo is None:
        return
    ids = {a.pk for a in agents if a.workspace_id and a.pk not in memo}
    if ids:
        memo.update((v.agent_id, v) for v in Vault.objects.filter(agent_id__in=ids))


def _people(ws: str) -> tuple[list, dict]:
    """A workspace's members and each one's roles in every workspace. Inside `read_once`
    read once per workspace: a keeper's poll asks the roster of every agent it keeps, and
    most of them share a workspace."""
    memo = _read_once.get()
    key = ("workspace_members", ws)
    if memo is not None and key in memo:
        return memo[key]
    members = wsvc.effective_memberships(ws)
    out = (members, wsvc.member_roles_of([m.user for m in members]))
    if memo is not None:
        memo[key] = out
    return out


def _prime_people(slugs) -> None:
    """Inside `read_once`, `_people` of all of `slugs` at once: one read of their members
    (`wsvc.effective_memberships_of`) and one of everyone's roles, not a few per workspace."""
    memo = _read_once.get()
    if memo is None:
        return
    todo = {s for s in slugs if s and ("workspace_members", s) not in memo}
    if not todo:
        return
    members = wsvc.effective_memberships_of(todo)
    roles = wsvc.member_roles_of({m.user.pk: m.user for ms in members.values() for m in ms}.values())
    for slug, ms in members.items():
        memo[("workspace_members", slug)] = (ms, roles)


def _rosters(agents) -> dict[int, list[dict]]:
    """`access.roster(agent)` for each of `agents`, by agent id: each workspace's members
    and every agent's access list are read once for all of them, not once per agent.
    Inside `read_once` each agent's roster is worked out once for the block."""
    memo = _read_once.get()
    kept = {a.pk: memo[("roster", a.pk)] for a in agents if memo is not None and ("roster", a.pk) in memo}
    by_ws: dict[str, list] = {}
    for agent in {a.pk: a for a in agents if a.pk not in kept}.values():
        by_ws.setdefault(agent.workspace_id, []).append(agent)
    if not by_ws:
        return kept
    _prime_people(by_ws)
    people = {ws: _people(ws) for ws in by_ws}
    users = {m.user.pk: m.user for members, _ in people.values() for m in members}
    roles = {uid: r for _, ws_roles in people.values() for uid, r in ws_roles.items()}
    # One standing of everyone with every agent: an agent's access list and admins are
    # read once for all of them, whatever workspace each is in.
    standings = Standings(list(users.values()), [a for ws_agents in by_ws.values() for a in ws_agents], roles=roles)
    out = dict(kept)
    for ws, ws_agents in by_ws.items():
        for agent in ws_agents:
            out[agent.pk] = access.roster(agent, people[ws][0], standings)
            if memo is not None:
                memo[("roster", agent.pk)] = out[agent.pk]
    return out


#: An app vault -> the people who may hold its key. The app layer above registers it
#: (`on_app_members`); with none registered, an app vault has no members.
_APP_MEMBERS = None


def on_app_members(fn) -> None:
    global _APP_MEMBERS
    _APP_MEMBERS = fn


def _linked(link: VaultLink, out: dict[int, Membership], rosters: dict, licenses: dict,
            attached: dict) -> None:
    """`rosters` and `licenses`: by agent id, for every agent being read; `attached`: by vault
    id, each vault's attachments and the agents they name (`_members_of`)."""
    if link.kind == VaultLink.AGENT:
        source = f"agent:{link.agent.slug}"
        for row in rosters[link.agent_id]:
            if row["access"] != access.FULL:
                continue
            role = {access.OWNER: OWNER, access.ADMIN: ADMIN}.get(row["agent_role"], link.role)
            _add(out, _UserRef(row["user_id"], row["email"]), role, source)
        # A person licensed to use the agent directly (`AgentLicense`)
        # runs its tools on their own machine, so the link counts them too — an
        # admin may approve a license for someone the caller list alone would not.
        for lic in licenses.get(link.agent_id, ()):
            _add(out, lic.user, link.role, f"license:{link.agent.slug}")
        return
    if link.kind == VaultLink.ATTACHED:
        rows, agents = attached[link.vault_id]
        _attached(link, rows, out, agents=agents, rosters=rosters)
        return
    wanted = {"owner"} if link.kind == VaultLink.WORKSPACE_OWNERS else {"owner", "admin"}
    source = f"{link.kind}:{link.workspace.slug}"
    for m in _people(link.workspace_id)[0]:
        if m.role in wanted:
            # A workspace's owners own its vault, as an agent's owner owns the agent's.
            _add(out, m.user, OWNER if m.role == "owner" else link.role, source)


def _attached(link: VaultLink, rows: list[VaultAttachment], out: dict[int, Membership], *,
              agents: list | None = None, rosters: dict | None = None) -> None:
    """Everyone with full access to an agent attached by itself or through a workspace, as
    the link's role: an agent's admins run that agent, they do not manage the workspace's
    vault (its owners do, through their own link). `agents` and `rosters`: what
    `_members_of` read for every vault at once."""
    agents = _agents_by_name(rows) if agents is None else agents
    # One read of each workspace's members and of everyone's standing, for every agent:
    # a vault attached to a whole workspace serves dozens, and a roster each re-read
    # them per agent.
    rosters = _rosters(agents) if rosters is None and agents else (rosters or {})
    for agent in agents:
        for row in rosters[agent.pk]:
            if row["access"] == access.FULL:
                _add(out, _UserRef(row["user_id"], row["email"]), link.role, f"attached:{agent.slug}")
    _project_people(link, [r.project for r in rows if r.project_id], out)


def joining(vault: Vault, row: VaultAttachment) -> list[str]:
    """The emails of the people who are not members of `vault` and would be once `row` (an
    attachment, saved or not) is attached."""
    out: dict[int, Membership] = {}
    for link in VaultLink.objects.filter(vault=vault, kind=VaultLink.ATTACHED).select_related("vault"):
        _attached(link, [row], out)
    new = set(out) - not_a_person(out) - member_ids(vault)
    return sorted(out[uid].user.email or "" for uid in new)


def _project_people(link: VaultLink, projects: list, out: dict[int, Membership]) -> None:
    """The people of the attached projects in the vault's tree, who must themselves belong
    to that tree (a share can reach a sibling workspace; a vault cannot reach past its own).
    The project's lead and admins are the vault's admins, as an agent's admins are its
    vault's; only a workspace or an agent gives `owner`."""
    tree = vault_tree(link.vault)
    for project in projects:
        if project.workspace_id not in tree:
            continue
        people = project_members.members(project)
        roles = wsvc.member_roles_of(m.user for m in people.values())
        for m in people.values():
            if tree & set(roles.get(m.user.pk, {})):
                role = ADMIN if is_admin(m.role) else link.role
                _add(out, m.user, role, f"project:{project.address}")


def vault_tree(vault: Vault) -> set[str]:
    """The workspaces a workspace vault may serve: its own and every one below it."""
    return {vault.workspace_id} | wsvc.descendant_slugs({vault.workspace_id})


def project_agents(vault: Vault, project, tree: set[str] | None = None) -> tuple[list[Agent], list[Agent]]:
    """`(served, not served)` among the project's CURRENT member agents, asked fresh on
    every call (nothing is stored, so leaving the project, or a share that ends, stops
    the service at the next question). An agent is served only if its workspace lies in
    the vault's tree; and nobody is, while the project itself has left that tree."""
    tree = vault_tree(vault) if tree is None else tree
    members = list(project.member_agents.select_related("workspace").order_by("slug"))
    if project.workspace_id not in tree:
        return [], members
    return ([a for a in members if a.workspace_id in tree],
            [a for a in members if a.workspace_id not in tree])


def _agents_by_name(rows: list[VaultAttachment]) -> list[Agent]:
    """The agents attachments name by themselves or through a workspace (and below it): the
    ones whose full-access people the attached link counts. Not a project's member agents."""
    ids = {r.agent_id for r in rows if r.agent_id}
    roots = {r.workspace_id for r in rows if r.workspace_id}
    tree = roots | wsvc.descendant_slugs(roots) if roots else set()
    return list(Agent.objects.filter(Q(pk__in=ids) | Q(workspace_id__in=tree)).select_related("workspace", "owner"))


def attachments(vault: Vault) -> list[VaultAttachment]:
    """The vault's attachments (project and runner read with them); inside `read_once`
    read once, for every vault `prime` was given at once."""
    memo = _read_once.get()
    key = ("attachments", vault.pk)
    if memo is not None and key in memo:
        return memo[key]
    rows = list(VaultAttachment.objects.filter(vault=vault).select_related("project", "runner"))
    if memo is not None:
        memo[key] = rows
    return rows


def _attachments_of(vaults: list[Vault]) -> dict[int, tuple[list, list[Agent]]]:
    """{vault id: (its attachments, the agents they name by themselves or through a
    workspace)} — `_agents_by_name` for many vaults in one read of the agents, and the
    attachments kept for `attachments`."""
    memo = _read_once.get()
    rows: dict[int, list] = {v.pk: [] for v in vaults}
    want = [v for v in vaults if memo is None or ("attachments", v.pk) not in memo]
    for row in (VaultAttachment.objects.filter(vault__in=want).select_related("project", "runner")
                if want else ()):
        rows[row.vault_id].append(row)
    for v in vaults:
        if memo is not None:
            if v in want:
                memo[("attachments", v.pk)] = rows[v.pk]
            rows[v.pk] = memo[("attachments", v.pk)]
    roots = {r.workspace_id for rs in rows.values() for r in rs if r.workspace_id}
    below = wsvc.descendant_map(roots) if roots else {}
    trees = {v.pk: {ws for r in rows[v.pk] if r.workspace_id for ws in {r.workspace_id} | set(below.get(r.workspace_id, ()))}
             for v in vaults}
    ids = {v.pk: {r.agent_id for r in rows[v.pk] if r.agent_id} for v in vaults}
    every_id = set().union(*ids.values()) if ids else set()
    every_ws = set().union(*trees.values()) if trees else set()
    found = (list(Agent.objects.filter(Q(pk__in=every_id) | Q(workspace_id__in=every_ws)).select_related("workspace", "owner"))
             if every_id or every_ws else [])
    return {v.pk: (rows[v.pk], [a for a in found if a.pk in ids[v.pk] or a.workspace_id in trees[v.pk]])
            for v in vaults}


def attached_agents(vault: Vault) -> list[Agent]:
    """Every agent a WORKSPACE vault serves: its direct attachments, every agent in
    an attached workspace or below it, and the member agents of an attached project
    that lie in the vault's tree (`project_agents`). Inside `read_once`, read once (for
    every vault `prime` was given at once)."""
    memo = _read_once.get()
    key = ("attached_agents", vault.pk)
    if memo is not None and key in memo:
        return list(memo[key])
    rows = attachments(vault)
    found = _attached_agents(vault, rows, _agents_by_name(rows))
    if memo is not None:
        memo[key] = found
    return list(found)


def _attached_agents(vault: Vault, rows: list, named: list[Agent]) -> list[Agent]:
    agents = {a.pk: a for a in named}
    projects = [r.project for r in rows if r.project_id]
    if projects:
        vtree = vault_tree(vault)
        for project in projects:
            agents.update((a.pk, a) for a in project_agents(vault, project, vtree)[0])
    return list(agents.values())


@dataclass(frozen=True)
class _UserRef:
    """What a roster row gives: enough to key and show a member without a query."""
    pk: int
    email: str


_read_once: contextvars.ContextVar[dict | None] = contextvars.ContextVar("vault_members_read_once", default=None)
#: Inside `read_once`, each agent's vault (`vault_for_agent`) is read once.
_vault_of: contextvars.ContextVar[dict | None] = contextvars.ContextVar("vault_members_vault_of", default=None)


def read_once_memo() -> dict | None:
    """What the current `read_once` block keeps (None outside one), for another module to
    keep its own per-block answers beside the members (`workspace_vaults.facts_of`)."""
    return _read_once.get()


@contextmanager
def read_once() -> Iterator[None]:
    """Inside the block, `members` works out each vault's members once. For a read-only
    request that asks about the same vaults from several rules (a keeper's
    `GET /vault-keeper`: who may keep, who is pending, whose endorsements count); a
    change still applies from the next request. `vault_for_agent` likewise reads each
    agent's vault once (the keeper asked it three times an agent)."""
    token = _read_once.set({})
    vtoken = _vault_of.set({})
    try:
        yield
    finally:
        _vault_of.reset(vtoken)
        _read_once.reset(token)


def members(vault: Vault | None) -> dict[int, Membership]:
    """Every member of `vault`, by user id, with their role and every source. People
    only (`not_a_person`): an agent's login is never one."""

    if vault is None:
        return {}
    memo = _read_once.get()
    if memo is None:
        return _members_of([vault])[vault.pk]
    if vault.pk not in memo:
        memo[vault.pk] = _members_of([vault])[vault.pk]
    return dict(memo[vault.pk])


def prime(vaults) -> None:
    """Inside `read_once`, work out the members of all of `vaults` at once: a fixed number
    of reads for the lot (plus one roster read per workspace), where asking `members` of
    each in turn reads every vault's rows, links, rosters and licenses again. A keeper's
    poll asks about every vault it holds. Outside `read_once` it does nothing."""
    memo = _read_once.get()
    if memo is None:
        return
    todo = [v for v in {v.pk: v for v in vaults if v is not None}.values() if v.pk not in memo]
    if todo:
        memo.update(_members_of(todo))


def _members_of(vaults: list[Vault]) -> dict[int, dict[int, Membership]]:
    """`members` of each of `vaults`, by vault id, from one read of each kind of row."""
    direct: dict[int, list] = {v.pk: [] for v in vaults}
    for row in VaultMember.objects.filter(vault__in=vaults).select_related("user"):
        direct[row.vault_id].append(row)
    # A direct member counts only while they are still in the vault's workspace
    # (directly or inherited): leaving it, or the vault moving, ends it.
    everyone = [row.user for rows in direct.values() for row in rows]
    roles = wsvc.member_roles_of(everyone) if everyone else {}
    links: dict[int, list] = {v.pk: [] for v in vaults}
    for link in VaultLink.objects.filter(vault__in=vaults).select_related("agent__workspace", "agent__owner", "workspace", "vault"):
        links[link.vault_id].append(link)
    agents = [link.agent for rows in links.values() for link in rows if link.kind == VaultLink.AGENT]
    # The vaults with an attached link: their attachments and the agents those name, for
    # all of them at once (`attached_agents` answers from the same read after).
    with_attached = [v for v in vaults if any(link.kind == VaultLink.ATTACHED for link in links[v.pk])]
    attached = _attachments_of(with_attached) if with_attached else {}
    memo = _read_once.get()
    if memo is not None:
        for v in with_attached:
            memo.setdefault(("attached_agents", v.pk), _attached_agents(v, *attached[v.pk]))
    every = agents + [a for _, named in attached.values() for a in named]
    _prime_people({a.workspace_id for a in every}
                  | {link.workspace_id for rows in links.values() for link in rows
                     if link.kind in (VaultLink.WORKSPACE_OWNERS, VaultLink.WORKSPACE_ADMINS)})
    rosters = _rosters(every) if every else {}
    licenses: dict[int, list] = {}
    if agents:
        for lic in AgentLicense.objects.filter(agent__in=agents, status=AgentLicense.ACTIVE).select_related("user"):
            licenses.setdefault(lic.agent_id, []).append(lic)
    found: dict[int, dict[int, Membership]] = {}
    for vault in vaults:
        out: dict[int, Membership] = {}
        for row in direct[vault.pk]:
            # A workspace's primary key is its slug.
            if vault.workspace_id in roles.get(row.user_id, {}):
                _add(out, row.user, row.role, "direct")
        for link in links[vault.pk]:
            _linked(link, out, rosters, licenses, attached)
        if vault.kind == Vault.APP and _APP_MEMBERS is not None:
            for user in _APP_MEMBERS(vault):
                _add(out, user, MEMBER, "app")
        found[vault.pk] = out
    agents_logins = not_a_person({uid for out in found.values() for uid in out})
    for out in found.values():
        for uid in agents_logins & set(out):
            out.pop(uid, None)
    return found


def member_ids(vault: Vault | None) -> set[int]:
    return set(members(vault))


def role_in(vault: Vault | None, user_id: int) -> str:
    """`role_of` by user id: `owner`, `admin`, `member`, or "" (not a member)."""
    m = members(vault).get(int(user_id))
    return m.role if m is not None else ""


def role_of(vault: Vault | None, user) -> str | None:
    """`owner`, `admin`, `member`, or None (not a member)."""

    if user is None or not getattr(user, "is_authenticated", False):
        return None
    m = members(vault).get(user.pk)
    return m.role if m is not None else None


def manages(vault: Vault | None, user) -> bool:
    """An owner or admin of `vault`: who may read its values' ciphertext and seal new
    ones (`api_vaults._vault(manage=True)`, `api_vaults.get_workspace_vault_zk`)."""
    return is_admin(role_of(vault, user))


def granters(ms: dict[int, Membership], held) -> list[str]:
    """The emails of the people in `held` (holding a copy of the key) who can grant it:
    the vault's owners and admins — a member's copy opens the vault but lets nobody in."""
    return sorted(ms[u].user.email or "" for u in held if u in ms and is_admin(ms[u].role))


def agent_member_ids(agent: Agent) -> set[int]:
    """The members of the agent's own vault — who the agent's wraps may go to."""

    return member_ids(vault_for_agent(agent))


def person_of_device(device_key) -> int | None:
    """The user a machine works for: its runner's owner, else whoever approved
    its key. None when neither is known — such a machine works for nobody."""

    runner = device_key.runner
    return runner.owner_id or device_key.approved_by_id


def devices_working_for(keys, person_ids):
    """`keys` (a RunnerDeviceKey queryset) narrowed to the machines that work for one of
    `person_ids`: the queryset form of `person_of_device`."""
    return keys.filter(Q(runner__owner_id__in=person_ids)
                       | Q(runner__owner__isnull=True, approved_by_id__in=person_ids))


# ---- changing membership ----------------------------------------------------------------

VaultMembershipError = MembershipError


def _check_role(role: str) -> str:
    role = role_named(role)
    if role not in ASSIGNABLE:
        raise VaultMembershipError(422, "vault_bad_role",
                                   "role must be admin or member (owner comes from owning the agent or workspace)")
    return role


def _lock(vault: Vault) -> Vault:
    """Hold the vault's row for this transaction, so two membership writes
    cannot each see the other's admin and together leave none."""
    return Vault.objects.select_for_update().get(pk=vault.pk)


def _require_an_admin(vault: Vault) -> None:
    """Every change keeps an owner or admin, or nobody could ever change the vault
    again — checked inside the change's transaction, after it."""

    if not any(is_admin(m.role) for m in members(vault).values()):
        raise VaultMembershipError(409, "vault_needs_an_admin",
                                   "this would leave the vault with no owner or admin")


def add_member(vault: Vault, user, *, role: str, by) -> VaultMember:
    """Add `user` by name (or change their direct role). They must be a member
    of the vault's workspace: a vault cannot reach past its tenant."""
    role = _check_role(role)
    if not_a_person([user.pk]):
        raise VaultMembershipError(422, "vault_not_a_person",
                                   f"{user.email} is an agent's login, not a person")
    if wsvc.membership(user, vault.workspace) is None:
        raise VaultMembershipError(422, "vault_not_in_workspace",
                                   f"{user.email} is not a member of {vault.workspace.slug}")
    with transaction.atomic():
        _lock(vault)
        row, _ = VaultMember.objects.update_or_create(vault=vault, user=user,
                                                      defaults={"role": role, "added_by": by})
        _require_an_admin(vault)
    return row


def remove_member(vault: Vault, user_id: int) -> bool:
    """Remove a DIRECT membership. Membership a link gives is not touched: it
    goes when the person leaves the linked set, or the link is removed."""

    with transaction.atomic():
        _lock(vault)
        deleted, _ = VaultMember.objects.filter(vault=vault, user_id=user_id).delete()
        _require_an_admin(vault)
    return bool(deleted)


def set_agent_link(vault: Vault, agent: Agent, *, linked: bool, role: str = MEMBER, by=None) -> VaultLink | None:
    """Link the vault to `agent` (everyone with full access to it becomes a
    member; its owner as owner, its admins as admin, everyone else as `role`), or unlink."""

    role = _check_role(role)
    with transaction.atomic():
        _lock(vault)
        if not linked:
            VaultLink.objects.filter(vault=vault, kind=VaultLink.AGENT, agent=agent).delete()
            _require_an_admin(vault)
            return None
        link, _ = VaultLink.objects.update_or_create(vault=vault, kind=VaultLink.AGENT, agent=agent,
                                                     defaults={"role": role, "created_by": by})
        # Changing a link's role can demote people it brought in: the vault must still keep an admin.
        _require_an_admin(vault)
    return link


# ---- the machine layer, asked on every read --------------------------------------------------

def device_works_for_an_admin(vault: Vault | None, device_key) -> bool:
    """Does `device_key` work for an owner or admin of `vault`? Only such a machine is
    a keeper: the people who may change who is in a vault are the ones whose boxes
    pass its key on (an admin's client, or the bridge they run)."""
    m = members(vault).get(person_of_device(device_key))
    return m is not None and is_admin(m.role)


def device_works_for_a_member(agent: Agent, device_key) -> bool:
    """Does `device_key` work for a member of the agent's vault?"""
    return person_of_device(device_key) in agent_member_ids(agent)
