"""The vaults a person manages where someone or some machine waits for a copy of the key.

What one "Grant every pending" page lists (`GET /api/vault-grants/mine`): each vault with a
key, in the workspaces asked about, that the person owns or administers and whose pending
targets (`zk.pending_targets` / `workspace_vaults.pending_targets`, exactly what the vault's
own Grant pending wraps to) are not empty. Each says whether the person can grant it now —
they hold a copy of its current key and may write it — and, if not, why and who can.
Display only: granting is each vault's own zero-knowledge routes, from the browser.
"""
from __future__ import annotations

from django.db.models import Q

from apps.harness import device_keys
from apps.workspaces import links as wslinks
from apps.workspaces import services as wsvc

from ..models import AgentAdmin, AgentCredential, AgentVaultWrap, Vault, VaultKeyWrap
from . import vault_members, workspace_vaults, zk, zk_seal

NO_COPY = "no_copy"
NOT_AGENT_ADMIN = "not_agent_admin"

#: The page itself: personal, not under a workspace, so one link serves every organisation
#: (the frontend's `VAULT_GRANTS_PATH`).
GRANTS_PATH = "/settings/vault-grants"


def grants_url() -> str:
    """The absolute address of the one-passkey "Grant every pending" page, for a link in mail."""
    return wslinks.public_url(GRANTS_PATH)


def _holders(vaults: list[Vault], ms_of: dict) -> dict[int, set[int]]:
    """For each of `vaults`, the owners and admins holding a copy of its current key (who can
    grant), from one read of agent wraps and one of workspace-vault wraps for the lot."""
    admins = {v.pk: {uid for uid, m in ms_of[v.pk].items() if vault_members.is_admin(m.role)} for v in vaults}
    out: dict[int, set[int]] = {v.pk: set() for v in vaults}
    by_agent = {v.agent_id: v for v in vaults if v.kind == Vault.AGENT}
    if by_agent:
        rows = (AgentVaultWrap.objects.filter(agent_id__in=by_agent, kind="member",
                                              user_id__in=set().union(*(admins[v.pk] for v in by_agent.values())))
                .values_list("agent_id", "kv", "user_id"))
        for agent_id, kv, uid in rows:
            v = by_agent[agent_id]
            if kv == v.agent.zk_kv and uid in admins[v.pk]:
                out[v.pk].add(uid)
    spaces = {v.pk: v for v in vaults if v.kind == Vault.WORKSPACE}
    if spaces:
        rows = (VaultKeyWrap.objects.filter(vault_id__in=spaces, kind="member",
                                            user_id__in=set().union(*(admins[pk] for pk in spaces)))
                .values_list("vault_id", "kv", "user_id"))
        for vault_id, kv, uid in rows:
            if kv == spaces[vault_id].kv and uid in admins[vault_id]:
                out[vault_id].add(uid)
    return out


def my_grants(user, workspace_ids: set[str]) -> list[dict]:
    """Every vault with a key in `workspace_ids` that `user` manages and someone waits in,
    agents' vaults first, then by name. A fixed number of reads for any number of vaults:
    the members of every vault, the fleet that serves their agents, and who holds each key
    are read once for all of them (`vault_members.prime`, `zk.prime`, `_holders`)."""
    vaults = list(Vault.objects.filter(workspace_id__in=workspace_ids)
                  .filter(Q(kind=Vault.WORKSPACE, kv__gte=1) | Q(kind=Vault.AGENT, agent__zk_kv__gte=1))
                  .select_related("workspace", "agent"))
    out = []
    with vault_members.read_once():
        vault_members.prime(vaults)
        ms_of = {v.pk: vault_members.members(v) for v in vaults}
        mine = [v for v in vaults
                if (m := ms_of[v.pk].get(user.pk)) is not None and vault_members.is_admin(m.role)]
        agents = [v.agent for v in mine if v.kind == Vault.AGENT]
        facts = device_keys.serving_facts(agents) if agents else None
        if agents:
            zk.prime(agents, facts)
        pending_of = {v.pk: (zk.pending_targets(v.agent, facts) if v.kind == Vault.AGENT
                             else workspace_vaults.pending_targets(v)) for v in mine}
        waiting = [v for v in mine if pending_of[v.pk]]
        holders_of = _holders(waiting, ms_of)
        admin_of = _agent_admin(user, [v.agent for v in waiting if v.kind == Vault.AGENT])
        for v in waiting:
            agent = v.agent if v.kind == Vault.AGENT else None
            holders = holders_of[v.pk]
            if user.pk not in holders:
                reason = NO_COPY
            elif agent is not None and not admin_of[agent.pk]:
                reason = NOT_AGENT_ADMIN
            else:
                reason = ""
            out.append({
                "kind": v.kind, "vault_id": str(v.pk), "workspace": v.workspace_id,
                "agent": agent.slug if agent else None,
                "name": agent.slug if agent else v.name,
                "kv": agent.zk_kv if agent else v.kv,
                "can_grant": not reason, "reason": reason,
                "granters": vault_members.granters(ms_of[v.pk], holders),
                "pending": pending_of[v.pk],
            })
    out.sort(key=lambda r: (r["kind"] != Vault.AGENT, r["name"].lower()))
    return out


def _agent_admin(user, agents) -> dict:
    """`agent.is_admin(user)` for each of `agents`: their explicit grants in one read, their
    role once per workspace."""
    granted = set(AgentAdmin.objects.filter(user=user, agent__in=agents).values_list("agent_id", flat=True))
    roles: dict = {}
    out = {}
    for a in agents:
        if a.workspace_id not in roles:
            roles[a.workspace_id] = wsvc.member_role(user, a.workspace_id)
        out[a.pk] = a.is_admin(user, role=roles[a.workspace_id], granted=a.pk in granted)
    return out


# ---- values still locked to the readers of the moment they were made ----------------------

def my_locked(user, workspace_ids: set[str]) -> list[dict]:
    """Every agent vault with a key in `workspace_ids` that `user` manages and that still holds
    a value sealed to its readers of the moment (`zks1`/`zks3`) instead of `zk1` under the key:
    made before canopy-web filed what it makes through the vault key (#3540), or a secret request
    answered by someone with no copy. A machine approved since cannot open such a value.

    Per vault, by name: `yours` (sealed to `user`, so their browser can re-encrypt it under the
    key, if `can_convert`), `others` (sealed to other people, each of whom can), `machines_only`
    (sealed to no person: nobody's browser opens it; set it again, or for the agent's canopy
    login rotate it). Delegated credentials are sealed per machine on purpose and never listed.
    Display only: converting is the browser's, through the vault's own `PUT …/vault/zk/values`."""
    vaults = list(Vault.objects.filter(workspace_id__in=workspace_ids, kind=Vault.AGENT, agent__zk_kv__gte=1)
                  .select_related("workspace", "agent"))
    locked_q = zk._sealed_q()
    rows = (AgentCredential.objects.filter(locked_q, agent_id__in=[v.agent_id for v in vaults])
            .exclude(account="delegated").values_list("agent_id", "name", "value_zk"))
    by_agent: dict[int, list[tuple[str, str]]] = {}
    for agent_id, name, value in rows:
        by_agent.setdefault(agent_id, []).append((name, value))
    vaults = [v for v in vaults if v.agent_id in by_agent]
    if not vaults:
        return []
    out = []
    me = str(user.pk)
    with vault_members.read_once():
        vault_members.prime(vaults)
        ms_of = {v.pk: vault_members.members(v) for v in vaults}
        mine = [v for v in vaults
                if (m := ms_of[v.pk].get(user.pk)) is not None and vault_members.is_admin(m.role)]
        holders_of = _holders(mine, ms_of)
        admin_of = _agent_admin(user, [v.agent for v in mine])
        for v in mine:
            agent, ms = v.agent, ms_of[v.pk]
            yours, others, machines_only, who = [], [], [], set()
            for name, value in sorted(by_agent[agent.pk]):
                people = {t for kind, t in zk_seal.sealed_targets(value) if kind == "member"}
                if me in people:
                    yours.append(name)
                elif people:
                    others.append(name)
                    who |= {ms[int(t)].user.email or "" for t in people if t.isdigit() and int(t) in ms}
                else:
                    machines_only.append(name)
            reason = NO_COPY if user.pk not in holders_of[v.pk] else ("" if admin_of[agent.pk] else NOT_AGENT_ADMIN)
            out.append({
                "vault_id": str(v.pk), "workspace": v.workspace_id, "agent": agent.slug, "kv": agent.zk_kv,
                "yours": yours, "others": others, "machines_only": machines_only,
                "others_can": sorted(e for e in who if e),
                "can_convert": bool(yours) and not reason, "reason": reason,
            })
    out.sort(key=lambda r: r["agent"].lower())
    return out
