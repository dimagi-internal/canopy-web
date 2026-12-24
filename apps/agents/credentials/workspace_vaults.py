"""Workspace vaults: shared secrets a workspace keeps for its agents.

A workspace may hold any number of vaults. Each is always
zero-knowledge, in the same formats as an agent's vault (docs/vault/zk-v1/
zk_v1_reference.py), with the vault's `binding_id` ("vault:<uuid>") in the place an
agent's id takes in every AAD and HKDF info — so the browser and the canopy CLI encrypt
for either with the same code, and a copy made for one can never open the other.

* **Who may open it** is its membership (`vault_members`): by default the workspace's
  owners (`owner`), everyone with full access to an agent it is attached to (`member`),
  and the people of a project it is attached to (never the rosters of that project's agents).
* **Which agents it serves** are its attachments: one agent, every agent in a
  workspace and below it, or every current member agent of a project that lie in the
  vault's tree. A turn reads every vault attached to its agent, layered under
  the agent's own vault (`layers_for`).
* **Who may hold its key:** a member with a vault key of their own; a machine whose
  person is a member AND that serves an agent the vault is attached to — or that is a
  RUNNER the vault is attached to, inside one isolation boundary (below).

A vault attached to a cloud runner holds that box's own Claude credentials:
the box opens it with its
own device key, through `GET /api/harness/runners/{id}/credential/resolve`. Several
runners may share one vault only inside one **isolation boundary** (`isolation_boundary`):
the same owner, serving the same tree or agent, the same sensitive-data standing.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import prefetch_related_objects

from apps.harness import device_keys, runner_requirements
from apps.harness.models import Runner, RunnerDeviceKey
from apps.harness.runners import enrolled_roots
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces import services as wsvc

from ..models import Agent, AgentCredentialRead, Vault, VaultAttachment, VaultKeyWrap, VaultLink, VaultSecret
from . import vault_engine as engine
from . import vault_members
from .zk import ZkError, check_value_zk, settle_keeper_rotation


def binding_id(vault: Vault) -> str:
    """What a workspace vault's ciphertext and key copies are bound to."""
    return f"vault:{vault.pk}"


# ---- making one, and what it serves ----------------------------------------------------

def create(workspace, name: str, *, by, approved_jobs_only: bool = False) -> Vault:
    name = (name or "").strip()
    if not name:
        raise ZkError(422, "vault_bad_name", "a vault needs a name")
    if Vault.objects.filter(workspace=workspace, kind=Vault.WORKSPACE, name=name).exists():
        raise ZkError(409, "vault_exists", f"{workspace.slug} already has a vault called {name}")
    with transaction.atomic():
        v = Vault.objects.create(workspace=workspace, kind=Vault.WORKSPACE, name=name, created_by=by,
                                 approved_jobs_only=approved_jobs_only)
        VaultLink.objects.create(vault=v, kind=VaultLink.WORKSPACE_OWNERS, workspace=workspace,
                                 role=vault_members.ADMIN, created_by=by)
        VaultLink.objects.create(vault=v, kind=VaultLink.ATTACHED, role=vault_members.MEMBER, created_by=by)
    return v


def rename(vault: Vault, name: str) -> Vault:
    """Give a workspace vault a new name. Its ciphertext and key copies are bound to its id
    (`binding_id`), never its name, so nothing is re-sealed. The one record keyed by the
    name is an agent's read (`<vault name>/<secret>`, `vault_log`): those of agents in the
    vault's tree move with it, so its Log keeps its history."""
    name = (name or "").strip()
    if not name:
        raise ZkError(422, "vault_bad_name", "a vault needs a name")
    if name == vault.name:
        return vault
    if Vault.objects.filter(workspace=vault.workspace_id, kind=Vault.WORKSPACE, name=name).exclude(
            pk=vault.pk).exists():
        raise ZkError(409, "vault_exists", f"{vault.workspace_id} already has a vault called {name}")
    old = f"{vault.name}/"
    with transaction.atomic():
        for read in AgentCredentialRead.objects.filter(
                name__startswith=old, agent__workspace_id__in=vault_members.vault_tree(vault)).only("pk", "name"):
            read.name = f"{name}/{read.name[len(old):]}"[:120]
            read.save(update_fields=["name"])
        vault.name = name
        vault.save(update_fields=["name"])
    return vault


def attachment(vault: Vault, *, agent: Agent | None = None, workspace=None, runner: Runner | None = None,
               project=None) -> VaultAttachment:
    """The attachment `attach` would make, checked but not saved: one agent, every agent
    in `workspace` and below, every current member agent of `project`, or one cloud runner.
    None may lie outside the vault's own workspace tree below it (a project: its own workspace must lie in it), and a runner must share an
    isolation boundary with every runner the vault already serves."""
    allowed = vault_members.vault_tree(vault)
    if sum(x is not None for x in (agent, workspace, runner, project)) != 1:
        raise ZkError(422, "vault_bad_attachment", "attach to exactly one agent, workspace, project or runner")
    if runner is not None:
        if vault.approved_jobs_only:
            raise ZkError(422, "vault_bad_attachment", "a locked vault opens only for an app's approved job, so it "
                                                       "cannot hold a runner's credentials")
        _check_runner(vault, runner, allowed)
        where = runner.workspace_id
    elif project is not None:
        if project.is_personal:
            raise ZkError(422, "vault_bad_attachment", "a personal project cannot have a vault yet")
        if project.is_specialty:
            raise ZkError(422, "vault_bad_attachment", "a specialty holds no vault: adopting one never gives an agent "
                                                       "a secret. Attach the vault to the agent or to a project")
        where = project.workspace_id
    else:
        where = agent.workspace_id if agent is not None else workspace.slug
    if where not in allowed:
        raise ZkError(422, "vault_bad_attachment",
                      f"{where} is not {vault.workspace_id} or a workspace below it")
    return VaultAttachment(vault=vault, agent=agent, workspace=workspace, runner=runner, project=project)


def attach(vault: Vault, *, agent: Agent | None = None, workspace=None, runner: Runner | None = None,
           project=None, by=None) -> VaultAttachment:
    """Serve one agent, workspace, project or runner from the vault (`attachment` is the rule)."""
    target = {"agent": agent, "workspace": workspace, "runner": runner, "project": project}
    attachment(vault, **target)
    row, _ = VaultAttachment.objects.get_or_create(vault=vault, **target, defaults={"created_by": by})
    return row


def _check_runner_itself(runner: Runner) -> None:
    if (runner.kind != Runner.CLOUD or runner.status == Runner.RETIRED or not runner.owner_id
            or not runner.workspace_id):
        raise ZkError(422, "vault_bad_attachment",
                      f"{runner.name} is not a live cloud runner with an owner and a workspace; only "
                      "those keep their Claude credentials in a vault")


def _check_runner(vault: Vault, runner: Runner, allowed: set) -> None:
    _check_runner_itself(runner)
    if runner.workspace_id not in allowed:
        raise ZkError(422, "vault_bad_attachment",
                      f"{runner.name} lives in {runner.workspace_id}, not {vault.workspace_id} or below")
    mine = isolation_boundary(runner)
    for other in attached_runners(vault):
        if other.pk != runner.pk and isolation_boundary(other) != mine:
            raise ZkError(422, "vault_crosses_isolation",
                          f"{runner.name} and {other.name} are not in one isolation boundary (same "
                          "owner, same tree or agent served, same sensitive-data standing), so they cannot share a vault")


def detach(vault: Vault, attachment_id: int) -> bool:
    deleted, _ = VaultAttachment.objects.filter(vault=vault, pk=attachment_id).delete()
    return bool(deleted)


def attached_agents(vault: Vault) -> list[Agent]:
    """Every agent this vault serves (`vault_members.attached_agents`)."""
    return vault_members.attached_agents(vault)


# ---- serving a runner -------------------------------------------------------------------

def isolation_boundary(runner: Runner) -> tuple:
    """What a runner may share a vault only inside: its owner, what it serves (the
    agent of a runner that runs one agent, the root of a runner that serves a tree, or —
    a runner that declares neither — the trees it is enrolled in, kept apart from
    declared ones), and whether it is a sensitive-data
    box. A box holds every value in every vault it opens, so two boxes share one only
    when either could already have held the other's work."""
    serves = runner.serves()
    if serves.get("kind") == "agent":
        where: tuple = ("agent", str(serves.get("slug") or ""))
    elif serves.get("kind") == "tree":
        where = ("tree", str(serves.get("root") or ""))
    else:
        where = ("box", tuple(enrolled_roots(runner)))
    return (runner.owner_id, where, runner_requirements.is_sensitive_data_box(runner))


def attached_runners(vault: Vault) -> list[Runner]:
    """Every live runner this vault serves, oldest attachment first."""
    rows = sorted((a for a in vault_members.attachments(vault)
                   if a.runner_id and a.runner.status != Runner.RETIRED), key=lambda a: (a.created_at, a.pk))
    return [a.runner for a in rows]


def serving_runners(vault: Vault) -> list[Runner]:
    """The attached runners the vault actually serves: those still inside the boundary
    of its FIRST attached runner. A runner whose tree or agent, owner or standing changed after it
    was attached falls out until it is
    detached or put back: its copy of the key is then handed out to nobody."""
    runners = attached_runners(vault)
    if not runners:
        return []
    # Each runner's flags and enrollments (its boundary) in one read for all of them, kept
    # on the runner objects `attachments` hands out for the rest of the request: one
    # query per runner per vault before (prod: 8-9 `runnerflag` reads a keeper poll).
    bare = [r for r in runners if "declared_flags" not in getattr(r, "_prefetched_objects_cache", {})]
    if bare:
        prefetch_related_objects(bare, "declared_flags", "enrollments")
    first = isolation_boundary(runners[0])
    return [r for r in runners if isolation_boundary(r) == first]


def runner_vaults(runner: Runner) -> list[Vault]:
    """The vaults that hold this runner's credentials and still serve it, oldest first."""
    out = []
    for a in (VaultAttachment.objects.filter(runner=runner, vault__kind=Vault.WORKSPACE)
              .select_related("vault").order_by("created_at", "pk")):
        if any(r.pk == runner.pk for r in serving_runners(a.vault)):
            out.append(a.vault)
    return out


def runner_vault_name(runner: Runner) -> str:
    return f"{runner.name} Claude credentials"


def create_for_runner(runner: Runner, *, by) -> Vault:
    """The runner's OWN vault (the default; sharing is a later, explicit attach): made in
    the runner's workspace with the standard links, its owner a direct `manage` member,
    and attached to it. Returns the vault it already has, if any."""
    have = runner_vaults(runner)
    if have:
        return have[0]
    _check_runner_itself(runner)
    with transaction.atomic():
        v = create(runner.workspace, runner_vault_name(runner), by=by)
        vault_members.add_member(v, runner.owner, role=vault_members.ADMIN, by=by)
        VaultAttachment.objects.create(vault=v, runner=runner, created_by=by)
    return v


def layers_for(agent: Agent) -> list[Vault]:
    """The workspace vaults a turn of `agent` reads, in layering order (a later layer
    wins a name clash): vaults attached to a workspace above-or-at the agent's, root
    first; then vaults attached to a project the agent is a member of, oldest first;
    then vaults attached to the agent itself, oldest first. The agent's own
    vault is the top layer, outside this list.

    A team's agents read only the team's own vaults: nothing is attached down into it.

    A project's vault counts only while the agent is a member NOW, and only when both the
    agent and the project lie in the vault's tree (`vault_members.project_agents`).

    A LOCKED vault (`Vault.approved_jobs_only`) is never among them: its machines may hold its
    key like any other's, but it is handed out only by `job_layers`."""
    if not agent.workspace_id:
        return []
    chain = [agent.workspace_id] + list(agent.workspace.role_ancestor_slugs())  # nearest first
    depth = {slug: i for i, slug in enumerate(chain)}
    by_tree = (VaultAttachment.objects.filter(workspace_id__in=chain, vault__kind=Vault.WORKSPACE,
                                              vault__approved_jobs_only=False)
               .select_related("vault"))
    by_project = (VaultAttachment.objects.filter(project__member_agents=agent, vault__kind=Vault.WORKSPACE,
                                                 vault__approved_jobs_only=False)
                  .select_related("vault", "project").order_by("created_at", "pk"))
    direct = (VaultAttachment.objects.filter(agent=agent, vault__kind=Vault.WORKSPACE,
                                             vault__approved_jobs_only=False)
              .select_related("vault").order_by("created_at"))
    out, seen = [], set()
    for a in sorted(by_tree, key=lambda a: (-depth[a.workspace_id], a.created_at)):
        if a.vault_id not in seen:
            seen.add(a.vault_id)
            out.append(a.vault)
    trees: dict[str, set[str]] = {}
    for a in by_project:
        tree = trees.setdefault(a.vault.workspace_id, vault_members.vault_tree(a.vault))
        if a.vault_id not in seen and agent.workspace_id in tree and a.project.workspace_id in tree:
            seen.add(a.vault_id)
            out.append(a.vault)
    for a in direct:
        if a.vault_id not in seen:
            seen.add(a.vault_id)
            out.append(a.vault)
    return out


def shared_vaults_for(agent: Agent, user) -> list[dict]:
    """`layers_for(agent)` as the agent's page shows it to `user`: each vault, the names it
    holds, and WHY the agent gets it (the first reason in layering order: workspace, project,
    agent). A project `user` may not read is not named (`via_name` ""), as the vault's own page
    leaves it out: a personal project reaches nobody but its lead and its agents."""
    from .. import services  # noqa: PLC0415 - services imports this module
    vaults = layers_for(agent)
    if not vaults:
        return []
    chain = {agent.workspace_id, *agent.workspace.role_ancestor_slugs()}
    why: dict = {}
    for a in (VaultAttachment.objects.filter(vault__in=vaults).select_related("project")
              .order_by("created_at", "pk")):
        if a.workspace_id and a.workspace_id in chain and a.agent_id is None and a.project_id is None:
            reason = ("workspace", a.workspace_id)
        elif a.project_id and a.project.member_agents.filter(pk=agent.pk).exists():
            reason = ("project", a.project.address if services.may_read_project(user, a.project) else "")
        elif a.agent_id == agent.pk:
            reason = ("agent", "")
        else:
            continue
        rank = {"workspace": 0, "project": 1, "agent": 2}
        if a.vault_id not in why or rank[reason[0]] < rank[why[a.vault_id][0]]:
            why[a.vault_id] = reason
    names: dict = {}
    for vault_id, name in VaultSecret.objects.filter(vault__in=vaults).order_by("name").values_list("vault_id", "name"):
        names.setdefault(vault_id, []).append(name)
    return [{"vault_id": str(v.pk), "name": v.name, "workspace": v.workspace_id,
             "secrets": names.get(v.pk, []), "via": why.get(v.pk, ("agent", ""))[0],
             "via_name": why.get(v.pk, ("agent", ""))[1]} for v in vaults]


def project_vaults(project, user) -> list[dict]:
    """The workspace vaults attached to `project` that `user` may know exist (they belong
    to the vault's workspace), as `ProjectVaultOut` rows: names only, never a value."""
    out = []
    for a in (VaultAttachment.objects.filter(project=project, vault__kind=Vault.WORKSPACE)
              .select_related("vault__workspace").order_by("created_at", "pk")):
        v = a.vault
        if not getattr(user, "is_authenticated", False) or not (
                wsvc.membership(user, v.workspace) is not None or user.pk in vault_members.member_ids(v)):
            continue
        served, unserved = vault_members.project_agents(v, project)
        out.append({"vault_id": str(v.pk), "workspace": v.workspace_id, "name": v.name,
                    "secrets": sorted(VaultSecret.objects.filter(vault=v).values_list("name", flat=True)),
                    "served": [x.slug for x in served], "not_served": [x.slug for x in unserved],
                    "project_outside_tree": project.workspace_id not in vault_members.vault_tree(v)})
    return out


def project_vault_box_owners(project) -> dict[str, list[str]]:
    """`{email: [agent slugs]}`: the people whose machines run a member agent a vault of this
    project serves, and who are not members of that vault. Such a machine gets no copy of the
    key (`device_may_hold`), so the agent's turn there runs without the secret until they join."""
    out: dict[str, set[str]] = {}
    for a in VaultAttachment.objects.filter(project=project, vault__kind=Vault.WORKSPACE).select_related("vault"):
        ids = vault_members.member_ids(a.vault)
        served, _ = vault_members.project_agents(a.vault, project)
        for agent in served:
            keys = device_keys.keys_for_agent(agent).filter(status=RunnerDeviceKey.ACTIVE)
            people = {vault_members.person_of_device(k) for k in keys} - ids - {None}
            for user in get_user_model().objects.filter(pk__in=people - vault_members.not_a_person(people)):
                out.setdefault(user.email or "", set()).add(agent.slug)
    return {email: sorted(slugs) for email, slugs in sorted(out.items())}


def layered_names(agent: Agent) -> set[str]:
    """Every secret name a workspace vault layered under `agent` holds. A turn asking for
    one of these is asking for a value the WORKSPACE supplies to all its agents (the fleet's
    gog OAuth clients in dimagi/Shared), so the agent's own declaration need not repeat it."""
    vaults = [v.pk for v in layers_for(agent)]
    return set(VaultSecret.objects.filter(vault_id__in=vaults).values_list("name", flat=True))


# ---- who may hold its key --------------------------------------------------------------

def eligible_members(vault: Vault) -> list:
    return list(UserVaultKeyset.objects.filter(user_id__in=vault_members.member_ids(vault))
                .select_related("user"))


#: `_Facts._live_item` not read yet (None is an answer: no live rotation item).
_UNREAD = object()


class _Facts:
    """What one read of a workspace vault asks about it again and again, read once: its
    members, the agents and runners it serves, and the fleet's serving facts. Without it
    every machine holding a copy re-read all of these and asked "does this box serve this
    agent" with a fresh read of the fleet per pair — Shared's page took 19-45 s on labs,
    thousands of queries growing with machines x agents. Built per call and
    dropped with it: not a cache, nothing to invalidate."""

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self._members: set | None = None
        self._agents: list | None = None
        self._runners: list | None = None
        self._serving = None
        self._serves: dict = {}
        #: Filled by `prime_facts` for many vaults at once; None = read on first use.
        self._eligible_devices: list | None = None
        self._keysets: list | None = None
        self._current: list | None = None
        self._live_item = _UNREAD

    @property
    def members(self) -> set:
        if self._members is None:
            self._members = vault_members.member_ids(self.vault)
        return self._members

    @property
    def agents(self) -> list:
        if self._agents is None:
            self._agents = attached_agents(self.vault)
        return self._agents

    @property
    def runners(self) -> list:
        if self._runners is None:
            self._runners = serving_runners(self.vault)
        return self._runners

    @property
    def serving(self):
        """One read of every live runner, for every agent the vault serves."""
        if self._serving is None:
            self._serving = device_keys.serving_facts(self.agents)
        return self._serving

    def serves_an_agent(self, runner) -> bool:
        if runner.pk not in self._serves:
            self._serves[runner.pk] = any(device_keys.runner_serves_agent(runner, a, self.serving)
                                          for a in self.agents)
        return self._serves[runner.pk]

    def may_hold(self, device_key) -> bool:
        if vault_members.person_of_device(device_key) not in self.members:
            return False
        if any(r.pk == device_key.runner_id for r in self.runners):
            return True
        return self.serves_an_agent(device_key.runner)


def facts_of(vault: Vault) -> _Facts:
    """The vault's `_Facts`: inside `vault_members.read_once`, one for the whole block (made by
    `prime_facts` for every vault a keeper holds, sharing one read of the fleet); otherwise
    a fresh one, as before."""
    memo = vault_members.read_once_memo()
    if memo is None:
        return _Facts(vault)
    key = ("workspace-vault-facts", vault.pk)
    if key not in memo:
        memo[key] = _Facts(vault)
    return memo[key]


def prime_facts(vaults) -> None:
    """Inside `vault_members.read_once`, make every one of `vaults`' `_Facts` at once: their
    members and attached agents read together (`vault_members.prime`), and ONE read of the
    fleet for every agent any of them serves, where each vault read the whole fleet again."""
    memo = vault_members.read_once_memo()
    vaults = [v for v in {v.pk: v for v in vaults}.values() if ("workspace-vault-facts", v.pk) not in (memo or {})]
    if memo is None or not vaults:
        return
    vault_members.prime(vaults)
    # Every attached runner's flags and enrollments (`serving_runners`' boundary) in one
    # read for all the vaults, on the runner objects their memoized attachments hold.
    attached = [a.runner for v in vaults for a in vault_members.attachments(v)
                if a.runner_id and "declared_flags" not in getattr(a.runner, "_prefetched_objects_cache", {})]
    if attached:
        prefetch_related_objects(attached, "declared_flags", "enrollments")
    agents = {a.pk: a for v in vaults for a in attached_agents(v)}
    serving = device_keys.serving_facts(list(agents.values())) if agents else None
    every_facts = []
    for v in vaults:
        facts = facts_of(v)
        if serving is not None:
            facts._serving = serving
        every_facts.append(facts)
    # Who may hold each one's key (machines and people with a vault key) and its copies at
    # the current kv: one read of each for every vault.
    # Every key that could hold a copy, in one read; then "does this runner serve an agent
    # of the vault" asked only of the runners holding one (of every runner in the fleet,
    # it was runners x agents x vaults checks).
    keys = list(RunnerDeviceKey.objects.filter(status=RunnerDeviceKey.ACTIVE, ecdh_approved_at__isnull=False)
                .exclude(ecdh_jkt="").exclude(runner__status=Runner.RETIRED).select_related("runner"))
    with_keys = {k.runner_id for k in keys}
    served = {f.vault.pk: ({r.pk for r in f.serving.runners if r.pk in with_keys and f.serves_an_agent(r)}
                           if f.agents else set())
              | {r.pk for r in f.runners} for f in every_facts}
    runners = set().union(*served.values())
    keys = [k for k in keys if k.runner_id in runners]
    people = set().union(*(f.members for f in every_facts))
    keysets = list(UserVaultKeyset.objects.filter(user_id__in=people).select_related("user")) if people else []
    current: dict = {f.vault.pk: [] for f in every_facts}
    kv = {f.vault.pk: f.vault.kv for f in every_facts}
    items = engine.rotation_campaigns.live_items([f.vault for f in every_facts])
    for w in VaultKeyWrap.objects.filter(vault_id__in=list(kv), kv__in=set(kv.values())):
        if w.kv == kv[w.vault_id]:
            current[w.vault_id].append(w)
    for f in every_facts:
        mine = served[f.vault.pk]
        f._eligible_devices = [k for k in keys if k.runner_id in mine and _works_for(k, f.members)]
        f._keysets = [ks for ks in keysets if ks.user_id in f.members]
        f._current = current[f.vault.pk]
        f._live_item = items.get(f.vault.pk)


def _works_for(key, person_ids) -> bool:
    """`vault_members.devices_working_for`, of one key already read."""
    owner = key.runner.owner_id
    return owner in person_ids if owner is not None else key.approved_by_id in person_ids


def read_facts(vault: Vault, *, members: set | None = None) -> _Facts:
    """One read's `_Facts` for `vault`; `members`: its member ids, when already read."""
    facts = _Facts(vault)
    if members is not None:
        facts._members = members
    return facts


def eligible_device_keys(vault: Vault, facts: _Facts | None = None) -> list:
    """Active keys with an approved ECDH key, on a runner that serves an agent this
    vault is attached to, whose person is a member of the vault. An app vault: none, ever
    (its key opens only in a person's browser)."""
    if vault.kind == Vault.APP:
        return []
    facts = facts or _Facts(vault)
    if facts._eligible_devices is not None:
        return list(facts._eligible_devices)
    served = {r.pk for r in facts.serving.runners if facts.serves_an_agent(r)}
    served |= {r.pk for r in facts.runners}
    return list(vault_members.devices_working_for(
        RunnerDeviceKey.objects.filter(runner_id__in=served, status=RunnerDeviceKey.ACTIVE,
                                       ecdh_approved_at__isnull=False).exclude(ecdh_jkt=""), facts.members)
                .select_related("runner"))


def device_may_hold(vault: Vault, device_key, facts: _Facts | None = None) -> bool:
    """May this ONE machine hold the vault's key now? Its person is a member and its
    runner serves an agent the vault is attached to, or is a runner the vault serves —
    `eligible_device_keys`, asked of one key instead of listing every runner."""
    return (facts or facts_of(vault)).may_hold(device_key)


def copies(vault: Vault, facts: _Facts | None = None) -> tuple[set[int], list[str]]:
    """`zk.copies`, for a workspace vault."""
    if not vault.kv:
        return set(), []
    facts = facts or _Facts(vault)
    rows = list(VaultKeyWrap.objects.filter(vault=vault, kv=vault.kv, kind__in=["member", "device"])
                .select_related("device_key__runner__owner", "device_key__approved_by"))
    people = {w.user_id for w in rows if w.kind == "member" and w.user_id in facts.members}
    machines = sorted({w.device_key.runner.name for w in rows
                       if w.kind == "device" and w.device_key.status == RunnerDeviceKey.ACTIVE
                       and facts.may_hold(w.device_key)})
    return people, machines


def pending_targets(vault: Vault, facts: _Facts | None = None) -> list[dict]:
    facts = facts or facts_of(vault)
    store = _store(vault, facts)
    if facts._live_item is not _UNREAD:
        store._live_item = facts._live_item
    return engine.pending_targets(store, has_key=bool(vault.kv), current=facts._current)


def state(vault: Vault, *, include_values: bool = False, facts: _Facts | None = None) -> dict:
    """The agent-vault `ZkStateOut` shape, so the browser and the CLI drive either:
    `agent` is the vault's name and `agent_id` its binding id."""
    store = _store(vault, facts)
    if facts is not None and facts._live_item is not _UNREAD:
        store._live_item = facts._live_item
    wraps = engine.wrap_rows(store)
    current = facts._current if facts is not None else None
    out = {"agent": vault.name, "agent_id": binding_id(vault), "enabled": vault.kv > 0, "kv": vault.kv,
           "wraps": wraps, "pending": engine.pending_targets(store, has_key=bool(vault.kv), current=current),
           "rotation_recommended": engine.rotation_recommended(wraps),
           "rotation": engine.rotation_campaigns.rotation_out(store),
           "values": None, "sealed": []}
    if include_values:
        out["values"] = dict(VaultSecret.objects.filter(vault=vault).values_list("name", "value_zk"))
    return out


# ---- the writes (the agent vault's rules — `vault_engine` — for a workspace vault) ------

def _locked(vault: Vault) -> Vault:
    return engine.lock_row(Vault, vault.pk)


def _store(vault: Vault, facts: _Facts | None = None) -> "engine.Store":
    """A workspace vault, for the rules in `vault_engine`: its rows live on the vault.
    Who is eligible is read once per store (one operation), however often it is asked."""
    facts = facts or _Facts(vault)
    eligible: dict = {}

    def devices() -> list:
        if "devices" not in eligible:
            eligible["devices"] = eligible_device_keys(vault, facts)
        return eligible["devices"]

    def members() -> list:
        if "members" not in eligible:
            eligible["members"] = (list(facts._keysets) if facts._keysets is not None else
                                   list(UserVaultKeyset.objects.filter(user_id__in=facts.members)
                                        .select_related("user")))
        return eligible["members"]

    def save_kv(kv: int) -> None:
        vault.kv = kv
        vault.save(update_fields=["kv"])

    return engine.Store(
        label=vault.name, kv=vault.kv,
        wrap_model=VaultKeyWrap, secret_model=VaultSecret, owner_kw={"vault": vault},
        eligible_devices=devices,
        eligible_members=members,
        lock=lambda: _store(_locked(vault)), save_kv=save_kv,
        device_scope=f"on a runner serving an agent {vault.name} is attached to, working for a member",
        role_of=lambda uid: vault_members.role_in(vault, uid),
        vault_row=lambda: vault,
        member_scope=vault.name,
    )


def store_of(vault: Vault) -> "engine.Store":
    """`vault` as `vault_engine` reads it."""
    return _store(vault)


def enable(vault: Vault, *, kv: int, wraps: list, values: list, user) -> None:
    """Make the vault's first key (kv 1): its copies and any first values. Needs a copy
    the caller can open, and a way back (a recovery wrap, or a member whose own key has
    a recovery code)."""
    with transaction.atomic():
        engine.enable(_store(vault), kv=kv, wraps=wraps, values=values, user=user,
                      already=f"{vault.name} already has a vault key")


def set_values(vault: Vault, *, kv: int, values: list, user, copied_from: Vault | None = None) -> list[str]:
    """`copied_from`: the values are copies of that vault's, and keep when it set them
    (`VaultSecret.value_set_at`). 422 `zk_copy_source` when it lacks one of the names."""
    set_at = None
    if copied_from is not None:
        names = {(v.name or "").strip() for v in values}
        src = {s.name: s.value_set_at or s.updated_at
               for s in VaultSecret.objects.filter(vault=copied_from, name__in=names)}
        if set(src) != names:
            raise ZkError(422, "zk_copy_source", f"{copied_from.name} holds no value for: "
                          + ", ".join(sorted(names - set(src))))
        set_at = src
    return engine.set_values(_store(vault), kv=kv, values=values, user=user, set_at=set_at)


def drop_values(vault: Vault, names) -> None:
    """Delete stored values by name (an app vault's data keys nothing is sealed under any more)."""
    VaultSecret.objects.filter(vault=vault, name__in=list(names)).delete()


def set_runner_values(vault: Vault, *, kv: int, values: dict[str, str], user) -> list[str]:
    """`set_values` for a box writing its own credentials (`runners.store_vault_values`
    decides which names it may): the same lock, key-version check and `zk1:` shape."""
    with transaction.atomic():
        store = _store(vault).lock()
        if not store.kv:
            raise ZkError(409, "zk_no_vault_key", f"{vault.name} has no vault key yet")
        if kv != store.kv:
            raise ZkError(409, "zk_kv_mismatch", f"the vault key is at kv {store.kv}, not {kv}")
        engine.rotation_campaigns.refuse_writes(store, "a new value")
        vals = {name: check_value_zk(value, name) for name, value in values.items()}
        engine.write_values(store, vals, kv, user)
    return sorted(vals)


def add_wraps(vault: Vault, *, kv: int, wraps: list, user, only_new: bool = False) -> int:
    """`zk.add_wraps` for a workspace vault, `only_new` included."""
    return engine.add_wraps(_store(vault), kv=kv, wraps=wraps, user=user, only_new=only_new)


def my_wrap(vault: Vault, user):
    """The caller's OWN member wrap at the current kv (their copy of the vault key), or None."""
    if not vault.kv:
        return None
    return VaultKeyWrap.objects.filter(vault=vault, kv=vault.kv, kind="member", user=user).first()


def _my_devices(store: engine.Store, user) -> set[str]:
    """The eligible machines that work for `user` (their own), by device key id."""
    return {str(k.pk) for k in store.eligible_devices() if vault_members.person_of_device(k) == user.pk}


def my_state(vault: Vault, user) -> dict:
    """What a member needs to hand the key to their OWN machines, in the `ZkStateOut` shape
    the browser's grant already speaks: their own copy (`wraps`, at most one) and their own
    machines waiting for one (`pending`). Nobody else's copy, machine or person."""
    store = _store(vault)
    mine = _my_devices(store, user)
    wraps = [w for w in engine.wrap_rows(store)
             if w["kind"] == "member" and w["kv"] == vault.kv and w["target"] == str(user.pk)] if vault.kv else []
    pending = [t for t in engine.pending_targets(store, has_key=bool(vault.kv))
               if t["kind"] == "device" and str(t["target"]) in mine] if vault.kv else []
    return {"agent": vault.name, "agent_id": binding_id(vault), "enabled": vault.kv > 0, "kv": vault.kv,
            "wraps": wraps, "pending": pending, "rotation_recommended": False, "values": None, "sealed": []}


def add_own_device_wraps(vault: Vault, *, kv: int, wraps: list, user) -> int:
    """A member of a workspace vault hands its key to their OWN machine, from their own
    copy (`zk.add_own_device_wraps`, for a workspace vault): no admin in the way of a
    teammate whose machine runs an agent the vault serves.

    As narrow: the caller holds a member wrap at the current kv (so the machine gets
    nothing they cannot already read), every wrap is a `device` wrap to an eligible machine
    that works for THEM, and a machine that already holds a copy is never replaced."""
    if vault_members.not_a_person([user.pk]):
        raise ZkError(403, "not_a_person", "an agent's login is not a person, and grants no machine")
    if my_wrap(vault, user) is None:
        raise ZkError(409, "zk_no_copy",
                      f"you hold no copy of the {vault.name} vault's current key, so you cannot pass it on; "
                      "an admin of the vault, or a keeper, grants your machine")
    mine = _my_devices(_store(vault), user)
    for i, item in enumerate(wraps):
        if item.kind != "device" or str(item.target) not in mine:
            raise ZkError(403, "zk_not_your_machine",
                          f"wraps[{i}]: a member of the {vault.name} vault grants only their own approved "
                          "machine; an admin of the vault grants anyone else")
    return add_wraps(vault, kv=kv, wraps=wraps, user=user, only_new=True)


def rotate(vault: Vault, *, new_kv: int, wraps: list, values: list, user, keeper: bool = False,
           executed_by: str = "") -> None:
    """A fresh key for the vault, as an agent's vault rotates: every copy and every value
    replaced at once, and every current holder who still qualifies re-wrapped — so a
    member or machine removed since keeps a copy that opens nothing written after.
    `keeper`, `executed_by`: as `vault_engine.rotate`."""
    with transaction.atomic():
        engine.rotate(_store(vault), new_kv=new_kv, wraps=wraps, values=values, user=user, keeper=keeper,
                      executed_by=executed_by)
        settle_keeper_rotation(Vault.objects.get(pk=vault.pk))


def remove_secret(vault: Vault, name: str) -> bool:
    deleted, _ = VaultSecret.objects.filter(vault=vault, name=name).delete()
    return bool(deleted)


# ---- reads by a machine, and removal ------------------------------------------------------

def _layers(vaults, device_key, wanted: set[str] | None) -> list[dict]:
    """The wire shape of each vault in `vaults` that has a key, as one device reads it:
    its binding id, kv, this device's copy of its key, and its ciphertext (only the
    names in `wanted`, when given)."""
    keyed = [v for v in vaults if v.kv]
    # Every layer's members, this device's copies and the values, each read once for all
    # the layers (an agent reads several; each one alone cost its members, a copy and a
    # values read).
    held: set = set()
    if device_key is not None and keyed:
        vault_members.prime(keyed)
        person = vault_members.person_of_device(device_key)
        member_of = [v for v in keyed if person in vault_members.member_ids(v)]
        wraps = {}
        if member_of:
            for w in VaultKeyWrap.objects.filter(vault__in=member_of, kind="device", device_key=device_key):
                wraps[(w.vault_id, w.kv)] = w
        held = {v.pk: wraps[(v.pk, v.kv)] for v in member_of if (v.pk, v.kv) in wraps}
    values: dict = {}
    if held:
        qs = VaultSecret.objects.filter(vault_id__in=list(held))
        if wanted is not None:
            qs = qs.filter(name__in=sorted(wanted))
        for vault_id, name, value in qs.values_list("vault_id", "name", "value_zk"):
            values.setdefault(vault_id, {})[name] = value
    out = []
    for v in keyed:
        # Checked on every read: a copy this device still holds opens nothing once
        # its person has left the vault.
        mine = held.get(v.pk) if held else None
        out.append({"vault_id": str(v.pk), "name": v.name, "workspace": v.workspace_id,
                    "binding_id": binding_id(v), "kv": v.kv, "wrap": mine.wrap if mine else None,
                    "values": values.get(v.pk, {}) if mine else {}})
    return out


def layers_payload(agent: Agent, device_key, wanted: set[str] | None) -> list[dict]:
    """For a resolve by `device_key`: each workspace vault layered under `agent`'s own,
    in order. A vault this device cannot open (no copy, or its person is not a member) is
    listed with `wrap: null` and no values, so the client can say which layer it is missing."""
    return _layers(layers_for(agent), device_key, wanted)


#: (turn id, runner) -> the locked vaults that turn's approved job may open. An app above this one
#: registers it (`on_job_vaults`); with none registered, a locked vault opens for nothing.
_JOB_VAULTS = None


def on_job_vaults(fn) -> None:
    global _JOB_VAULTS
    _JOB_VAULTS = fn


def job_layers(turn_id: str, device_key, wanted: set[str] | None) -> list[dict]:
    """The locked vaults an approved job opens, as `layers_payload` gives an agent's: only for the turn
    running it, on the machine that holds that turn. Every other check on a layer (this device's copy,
    its person's membership) stands."""
    if not turn_id or device_key is None or _JOB_VAULTS is None:
        return []
    return _layers(_JOB_VAULTS(turn_id, device_key.runner), device_key, wanted)


def runner_layers_payload(runner: Runner, device_key, wanted: set[str] | None) -> list[dict]:
    """`layers_payload` for a runner's own read: each vault that holds `runner`'s
    credentials, oldest first. The same shape, so `canopy` opens it with the code that
    opens an agent's layers."""
    return _layers(runner_vaults(runner), device_key, wanted)


def runner_secret_names(runner: Runner) -> set[str]:
    """Every secret name a vault serving `runner` holds."""
    vaults = [v.pk for v in runner_vaults(runner)]
    return set(VaultSecret.objects.filter(vault_id__in=vaults).values_list("name", flat=True))

