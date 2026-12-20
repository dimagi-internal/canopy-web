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

from apps.workspaces import links as wslinks

from ..models import Vault
from . import keeper_refusals, vault_members, workspace_vaults, zk

NO_COPY = "no_copy"
NOT_AGENT_ADMIN = "not_agent_admin"

#: The page itself: personal, not under a workspace, so one link serves every organisation
#: (the frontend's `VAULT_GRANTS_PATH`).
GRANTS_PATH = "/settings/vault-grants"


def grants_url() -> str:
    """The absolute address of the one-passkey "Grant every pending" page, for a link in mail."""
    return wslinks.public_url(GRANTS_PATH)


def _pending(vault: Vault) -> list[dict]:
    if vault.kind == Vault.AGENT:
        return zk.pending_targets(vault.agent)
    return workspace_vaults.pending_targets(vault)


def my_grants(user, workspace_ids: set[str]) -> list[dict]:
    """Every vault with a key in `workspace_ids` that `user` manages and someone waits in,
    agents' vaults first, then by name."""
    vaults = list(Vault.objects.filter(workspace_id__in=workspace_ids)
                  .filter(Q(kind=Vault.WORKSPACE, kv__gte=1) | Q(kind=Vault.AGENT, agent__zk_kv__gte=1))
                  .select_related("workspace", "agent"))
    out = []
    with vault_members.read_once():
        for v in vaults:
            ms = vault_members.members(v)
            mine = ms.get(user.pk)
            if mine is None or not vault_members.is_admin(mine.role):
                continue
            pending = _pending(v)
            if not pending:
                continue
            agent = v.agent if v.kind == Vault.AGENT else None
            holders = keeper_refusals._holders(v, ms)
            if user.pk not in holders:
                reason = NO_COPY
            elif agent is not None and not agent.is_admin(user):
                reason = NOT_AGENT_ADMIN
            else:
                reason = ""
            out.append({
                "kind": v.kind, "vault_id": str(v.pk), "workspace": v.workspace_id,
                "agent": agent.slug if agent else None,
                "name": agent.slug if agent else v.name,
                "kv": agent.zk_kv if agent else v.kv,
                "can_grant": not reason, "reason": reason,
                "granters": vault_members.granters(ms, holders),
                "pending": pending,
            })
    out.sort(key=lambda r: (r["kind"] != Vault.AGENT, r["name"].lower()))
    return out
