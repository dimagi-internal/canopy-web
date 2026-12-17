"""Why a person is still waiting for a vault's key: what keepers refused, and what we infer.

A keeper (`vault_keeper.py`) grants a person only when their vault key is already in the
keepers' record (or its own pin file): it never trusts a key on first sight, since that
key comes from here. Someone with no record waits for an owner or admin to give them
access from their browser once (`not_pinned`), which records the key. A changed key is
also what a swapped one looks like, so only a person who manages the vault may let them
in (their browser grant is the confirmation, and records the new key). The box decides that alone; canopy-web cannot read the record. So the box
REPORTS each refusal (`PUT /api/harness/runners/{id}/vault-keeper/refusals`, `store`),
and the vault's pages, the person's own settings and the holders' email can say plainly
that an admin must confirm the new key, instead of promising a keeper will pass it on.

**Display only.** Nothing here decides who may hold a copy, who is pending, or what a
keeper or a browser grants: `zk.pending_targets` / `workspace_vaults.pending_targets`
still decide that, and a report can only change the words a page shows.

**Stale reports are ignored at read time, never swept:** a refusal stops counting once
the person holds a copy of the vault's current key, or their vault key is no longer the
one the keeper refused (`current_jkt`).

**Inferred when no keeper said so** (`_infer`): a member waiting with a vault key they
started over with (`UserVaultKeyset.replaced_at`) is `key_changed` — their old copies
were dropped with the old key (`zk.forget_member_wraps`), and no keeper grants a new
key, the same rule `zk_notify` mails holders by.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common import ecdh_es
from apps.passkeys.models import UserVaultKeyset

from ..models import AgentVaultWrap, Vault, VaultKeeperRefusal, VaultKeyWrap
from . import vault_keeper, vault_members

KEY_CHANGED, PIN_CONFLICT, NOT_PINNED = (VaultKeeperRefusal.KEY_CHANGED, VaultKeeperRefusal.PIN_CONFLICT,
                                         VaultKeeperRefusal.NOT_PINNED)
#: The reasons a person must CONFIRM a key for (the confirm page, the person's own list).
_CONFIRM = (KEY_CHANGED, PIN_CONFLICT)


# ---- a keeper's report ---------------------------------------------------------------------

def _held_vaults(runner) -> tuple[dict[str, Vault], dict[str, Vault], dict[str, Vault]]:
    """The vaults this box is a keeper of NOW, by the names a keeper's work names them:
    (agent slug or agent id → its vault, `vault:<uuid>` → workspace vault, name → workspace vault)."""
    by_agent: dict[str, Vault] = {}
    for w in vault_keeper._held(runner):
        v = vault_members.vault_for_agent(w.agent)
        if v is not None:
            by_agent[w.agent.slug] = by_agent[str(w.agent.pk)] = v
    by_binding: dict[str, Vault] = {}
    by_name: dict[str, Vault] = {}
    for w in vault_keeper._held_workspace(runner):
        by_binding[f"vault:{w.vault.pk}"] = w.vault
        by_name.setdefault(w.vault.name, w.vault)
    return by_agent, by_binding, by_name


def store(runner, refusals: list[dict]) -> int:
    """Replace this runner's refusals with `refusals` (`{vault, user_id, reason, pinned_jkt,
    current_jkt}` each). `vault` is how the keeper's work names it: an agent's slug (its
    `agent`) or a workspace vault's `vault:<uuid>` (its `agent_id`); a workspace vault's
    name (its `agent`) is accepted too. Only vaults this box keeps now, people that exist
    and the known reasons are kept; the rest is dropped without complaint. Returns how many
    were stored."""
    if not refusals:
        # The common report: nothing refused. Clearing needs none of the vaults this box
        # keeps, which cost a read of every vault's members and machines to work out.
        VaultKeeperRefusal.objects.filter(runner=runner).delete()
        return 0
    by_agent, by_binding, by_name = _held_vaults(runner)
    wanted: dict[tuple, dict] = {}
    ids = set()
    for r in refusals:
        ident = str(r.get("vault") or "").strip()
        v = by_binding.get(ident) or by_agent.get(ident) or by_name.get(ident)
        uid = str(r.get("user_id") or "").strip()
        current = str(r.get("current_jkt") or "").strip()[:100]
        if v is None or not uid.isdecimal() or r.get("reason") not in VaultKeeperRefusal.REASONS or not current:
            continue
        ids.add(int(uid))
        wanted[(v.pk, int(uid))] = {"reason": r["reason"], "pinned_jkt": str(r.get("pinned_jkt") or "")[:100],
                                    "current_jkt": current}
    known = set(get_user_model().objects.filter(pk__in=ids).values_list("pk", flat=True))
    wanted = {k: w for k, w in wanted.items() if k[1] in known}
    now = timezone.now()
    with transaction.atomic():
        had = {(r.vault_id, r.user_id): r for r in
               VaultKeeperRefusal.objects.select_for_update().filter(runner=runner)}
        gone = [r.pk for k, r in had.items() if k not in wanted]
        if gone:
            VaultKeeperRefusal.objects.filter(pk__in=gone).delete()
        for (vault_id, uid), w in wanted.items():
            row = had.get((vault_id, uid))
            if row is None:
                VaultKeeperRefusal.objects.create(runner=runner, vault_id=vault_id, user_id=uid,
                                                  first_seen_at=now, last_seen_at=now, **w)
                continue
            if row.current_jkt != w["current_jkt"] or row.reason != w["reason"]:
                row.first_seen_at = now  # a different refusal: it starts now
            row.reason, row.pinned_jkt, row.current_jkt, row.last_seen_at = (
                w["reason"], w["pinned_jkt"], w["current_jkt"], now)
            row.save(update_fields=["reason", "pinned_jkt", "current_jkt", "last_seen_at", "first_seen_at"])
    return len(wanted)


# ---- reading: why a member waits -----------------------------------------------------------

@dataclass
class Wait:
    """Why one member waits for one vault's key (`reason`), when their current vault key
    was made (`at`), its thumbprint (`jkt`), and the keys keepers had pinned for them."""

    reason: str
    at: object
    jkt: str
    reported: bool = False
    pinned: list[str] = field(default_factory=list)


def _keysets(user_ids) -> dict[int, tuple[str, object, object]]:
    """{user id: (thumbprint, replaced_at, made_at)} of each one's CURRENT vault key."""
    out = {}
    for uid, jwk, replaced, created in (UserVaultKeyset.objects.filter(user_id__in=list(user_ids))
                                        .values_list("user_id", "public_jwk", "replaced_at", "created_at")):
        try:
            out[uid] = (ecdh_es.jkt(jwk or {}), replaced, created)
        except Exception:  # noqa: BLE001 — a malformed key is simply not explained
            continue
    return out


def waits(vault: Vault, waiting_ids, *, keysets=None, first_grant: bool = False) -> dict[int, Wait]:
    """For members of `vault` who wait for its key (a vault key, no copy of the current
    one — the caller says who), the ones a person must let in, and why. Live keeper
    reports win (`key_changed` over `pin_conflict` over `not_pinned`); else `_infer`.
    `not_pinned` (a first grant, no key to confirm) counts only with `first_grant`."""
    ids = set(waiting_ids)
    if not ids:
        return {}
    keys = keysets if keysets is not None else _keysets(ids)
    reported: dict[int, list[VaultKeeperRefusal]] = {}
    for r in VaultKeeperRefusal.objects.filter(vault=vault, user_id__in=list(ids)):
        k = keys.get(r.user_id)
        if k is not None and r.current_jkt == k[0]:  # a refusal of a key they no longer have is stale
            reported.setdefault(r.user_id, []).append(r)
    out: dict[int, Wait] = {}
    for uid in ids:
        k = keys.get(uid)
        if k is None:
            continue
        jkt, replaced, made = k
        rows = [r for r in reported.get(uid, []) if first_grant or r.reason in _CONFIRM]
        if rows:
            reason = next(c for c in (KEY_CHANGED, PIN_CONFLICT, NOT_PINNED) if any(r.reason == c for r in rows))
            out[uid] = Wait(reason, replaced or made, jkt, reported=True,
                            pinned=sorted({r.pinned_jkt for r in rows if r.pinned_jkt}))
        elif replaced is not None:
            out[uid] = Wait(KEY_CHANGED, replaced, jkt)
    return out


def member_fields(vault: Vault, ms: dict, held: set, *, has_key: bool) -> dict[int, dict]:
    """The members payload's `waiting_reason`, `key_changed_at` and `key_jkt`, per member
    (`api_vault_members._vault_out`, `api_vaults._out`). Empty before the vault has a key."""
    if not has_key:
        return {}
    keys = _keysets(set(ms) - set(held))
    found = waits(vault, set(keys), keysets=keys, first_grant=True)
    return {uid: {"waiting_reason": w.reason, "key_changed_at": w.at, "key_jkt": w.jkt}
            for uid, w in found.items()}


# ---- one person, every vault they wait in --------------------------------------------------

def _current_copy(vault: Vault, uid: int) -> bool:
    if vault.kind == Vault.AGENT:
        return AgentVaultWrap.objects.filter(agent_id=vault.agent_id, kv=vault.agent.zk_kv, kind="member",
                                             user_id=uid).exists()
    return VaultKeyWrap.objects.filter(vault=vault, kv=vault.kv, kind="member", user_id=uid).exists()


def _holders(vault: Vault, ms: dict) -> list[int]:
    """Owners and admins of the vault holding a copy of its current key: who can grant."""
    admins = [uid for uid, m in ms.items() if vault_members.is_admin(m.role)]
    if vault.kind == Vault.AGENT:
        rows = AgentVaultWrap.objects.filter(agent_id=vault.agent_id, kv=vault.agent.zk_kv, kind="member",
                                             user_id__in=admins)
    else:
        rows = VaultKeyWrap.objects.filter(vault=vault, kv=vault.kv, kind="member", user_id__in=admins)
    return list(rows.values_list("user_id", flat=True))


def person_waits(person, viewer, workspace_ids: set[str]) -> list[dict]:
    """Every vault with a key, in `workspace_ids`, that `person` is a member of and waits
    in for a reason a person must answer (`waits`), as `viewer` may see it: the person
    sees all of theirs; anyone else only vaults they are a member of themselves. Each
    says whether the viewer can grant it now and, if not, who can."""
    keys = _keysets([person.pk])
    if person.pk not in keys:
        return []
    vaults = list(Vault.objects.filter(workspace_id__in=workspace_ids)
                  .filter(Q(kind=Vault.WORKSPACE, kv__gte=1) | Q(kind=Vault.AGENT, agent__zk_kv__gte=1))
                  .select_related("workspace", "agent"))
    out = []
    users = {}
    with vault_members.read_once():
        for v in vaults:
            ms = vault_members.members(v)
            if person.pk not in ms or (viewer.pk != person.pk and viewer.pk not in ms):
                continue
            if _current_copy(v, person.pk):
                continue
            w = waits(v, [person.pk], keysets=keys).get(person.pk)
            if w is None:
                continue
            holders = _holders(v, ms)
            manages = viewer.pk in ms and vault_members.is_admin(ms[viewer.pk].role)
            for uid in holders:
                users.setdefault(uid, ms[uid].user)
            agent = v.agent if v.kind == Vault.AGENT else None
            out.append({
                "kind": v.kind, "vault_id": str(v.pk), "workspace": v.workspace_id,
                "agent": agent.slug if agent else None,
                "name": agent.slug if agent else v.name,
                "reason": w.reason, "reported": w.reported, "pinned_jkts": w.pinned,
                "manages": manages, "can_grant": manages and viewer.pk in holders,
                "granters": sorted({users[u].email for u in holders if users[u].email}),
            })
    out.sort(key=lambda r: (r["kind"] != Vault.AGENT, r["name"].lower()))
    return out


def person_key(person) -> dict:
    """The person's current vault key, as the confirm page shows it: thumbprint and when made."""
    k = _keysets([person.pk]).get(person.pk)
    if k is None:
        return {"jkt": "", "key_changed_at": None, "replaced": False, "setup": ""}
    jkt, replaced, made = k
    return {"jkt": jkt, "key_changed_at": replaced or made, "replaced": replaced is not None,
            "setup": setup_of(person.pk)}


def setup_of(user_id: int) -> str:
    """How `user_id`'s current vault key was set up, in words (`describe_setup`)."""
    return describe_setup(UserVaultKeyset.objects.filter(user_id=user_id)
                          .values_list("key_setup", flat=True).first() or {})


SETUP_HOW = {"first": "their first vault key", "fresh": "a fresh start (they could not open their old key)",
             "succession": "a new key vouched for by their old one"}


def describe_setup(setup: dict) -> str:
    """How a key was set up, in words an admin confirming it reads: "a fresh start (they
    could not open their old key), sealed with a passkey, in Chrome on macOS, on Dec 9".
    Empty for a key made before canopy-web kept this."""
    if not isinstance(setup, dict) or setup.get("how") not in SETUP_HOW:
        return ""
    parts = [SETUP_HOW[setup["how"]]]
    if setup.get("seal") in ("passkey", "passphrase"):
        parts.append(f"sealed with a {setup['seal']}")
    if setup.get("browser"):
        parts.append(f"in {setup['browser']}")
    try:
        when = timezone.localtime(dt.datetime.fromisoformat(str(setup.get("at"))))
        parts.append(f"on {when:%b %-d, %Y at %H:%M %Z}")
    except (TypeError, ValueError):
        pass
    return ", ".join(parts)


def confirm_path(user_id: int) -> str:
    """The confirm page, under a workspace (`links.scoped_url(ws, confirm_path(uid))`)."""
    return f"/people/{int(user_id)}/confirm-vault-key"
