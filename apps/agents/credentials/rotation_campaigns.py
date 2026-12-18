"""Rotation campaigns: one engine that gives many vaults (and sensitive conversations) a
fresh key, in one of two modes (docs/architecture/vault-crypto.md § Rotation campaigns).

canopy-web cannot rotate a zero-knowledge vault itself: only a holder of its current key
can make the next one, and the new key can only be wrapped to a holder with an endorsed
key of an allowed algorithm. So a campaign decides and records; holders' clients rotate:

* an online **keeper** (a machine that holds the key, canopy CLI) picks a due vault up on
  its keeper pass (`vault_keeper.work` serves it as `rotate`, with the campaign's algs on
  every row);
* otherwise the next **holder who opens the vault in a browser** rotates it (the zk state
  carries `rotation`; `AgentZkSection` / `VaultTabs` start it), or a person's CLI
  (`canopy vault zk rotate --campaign`);
* a **conversation** is rotated by the next of its people to open it in a browser
  (`key_rotation`, `sealed_key.campaign_rotation`).

Two modes:

* `when_ready`: an item is due once every current holder has a usable key of an allowed
  alg; until then it is `waiting`, listing who and why. At the campaign's deadline every
  item not done yet turns `immediate` (`escalated`).
* `immediate`: every item is `required` at once. canopy-web refuses new values and new
  copies at the old key (`refuse_writes`), and nothing is posted to a required
  conversation until its key is rotated (`conversation_keys.require_key`). The rotation
  leaves out (drops) every holder with no allowed key — never a downgrade — and records
  each with the way back (`dropped`): get an RSA key, then someone gives them a copy.

Never a downgrade: while an item is due, every copy a rotation writes must be an alg the
campaign's target policy allows for its holder (`VaultPlan.check`), and once a vault is
rotated by a campaign its `Vault.kem_floor` holds that policy for every copy made after.

Idempotent and resumable: an item is re-assessed from what is stored (`assess`); a vault
rotation is one transaction whose kv compare-and-swap (`vault_engine.rotate`: new kv =
kv + 1, under the row lock) lets exactly one of two racing clients win; a conversation's
rotation resumes page by page (`key_rotation`); the post-rotation steps (`settle`) run
once per item, retried by the tick (`tick`) until they have.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.canopy_sessions import conversation_keys, key_rotation
from apps.canopy_sessions.models import Session, SessionKey, SessionKeyWrap
from apps.common import crypto_policy, crypto_registry
from apps.harness import canopy_release
from apps.harness.models import Runner, RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces import links as wslinks

from ..models import (
    AgentCredential,
    AwsSealedKey,
    RotationCampaign,
    RotationItem,
    Vault,
    VaultSecret,
)
# A module reference, not names: `zk` imports vault_engine, which imports this module.
from . import vault_members, zk

logger = logging.getLogger(__name__)

RSA, ECDH = crypto_registry.RSA_OAEP_4096, crypto_registry.ECDH_ES
#: The algs a campaign's target policy may name: the dormant hybrid is allowed nowhere.
TARGET_ALGS = (RSA, ECDH)
#: A claim older than this no longer counts as "rotating": the client went away.
CLAIM_TTL = timezone.timedelta(minutes=15)
#: The CLI that writes RSA-4096 (keepers, `canopy vault`): the turn-on condition of
#: `CRYPTO_REFUSE_DOWNGRADE` (`downgrade_readiness`).
RSA_WRITER_MIN_CLI = "0.2.989"
#: A runner that has not reported in this long is not "active" for the guard's condition:
#: when it comes back it updates its CLI before it keeps anything (the bundled updater).
ACTIVE_RUNNER_DAYS = 14
# A health report older than this is a stale snapshot (laptops re-report on every beat).
STALE_REPORT_DAYS = 2

#: How a dropped holder gets back in, by why they were dropped.
RESTORE = {
    "no_rsa_key": "they get an RSA-4096 key (a person: unlock canopy-web once; a machine: canopy CLI "
                  "0.2.989 or later), then an owner or admin of the vault gives them access again",
    "rsa_key_not_approved": "a person approves the machine's RSA key (its device-key page: adding an RSA "
                            "key), then an owner or admin of the vault gives it access again",
    "kms_without_rsa": "its stack gets its RSA_4096 KMS key and the runner registers it, then an owner or "
                       "admin of the vault gives it access again",
    "downgrade": "the campaign's policy allows no algorithm this holder's key takes; start a campaign "
                 "with a policy that does, or replace the key",
}


class CampaignError(ValueError):
    def __init__(self, message: str, status: int = 422, code: str = "rotation_campaign_invalid"):
        super().__init__(message)
        self.status = status
        self.code = code


# ---- the target policy ---------------------------------------------------------------------

def default_target() -> dict:
    """The end state: `TARGET_POLICY`'s KEM lists."""
    return {"kem": {p: list(algs) for p, algs in crypto_policy.TARGET_POLICY["kem"].items()}}


def current_target() -> dict:
    """The policy in force now: for a rotation that is not an algorithm move (a compromise,
    someone who left)."""
    return {"kem": {p: list(algs) for p, algs in crypto_policy.policy()["kem"].items()}}


def check_target(policy) -> dict:
    """A campaign's target policy, checked: `{"kem": {principal: [alg, …]}}`, every principal
    named (a missing one takes `TARGET_POLICY`'s list), each list non-empty and of known algs."""
    if policy in (None, "", "target"):
        return default_target()
    if policy == "current":
        return current_target()
    kem = policy.get("kem") if isinstance(policy, dict) else None
    if not isinstance(kem, dict):
        raise CampaignError('target_policy is {"kem": {principal: [alg, …]}}, "target" or "current"')
    out = {}
    for principal in crypto_policy.PRINCIPALS:
        algs = kem.get(principal, crypto_policy.TARGET_POLICY["kem"][principal])
        if not isinstance(algs, list) or not algs or not all(a in TARGET_ALGS for a in algs):
            raise CampaignError(f"target_policy.kem.{principal}: a non-empty list of {', '.join(TARGET_ALGS)}")
        out[principal] = list(dict.fromkeys(algs))
    unknown = set(kem) - set(crypto_policy.PRINCIPALS)
    if unknown:
        raise CampaignError(f"target_policy.kem: unknown principal(s) {', '.join(sorted(unknown))}")
    return {"kem": out}


def effective(target_kem: dict, principal: str) -> list[str]:
    """What a copy to `principal` may be written with under a campaign: its target list, in
    the order the policy in force prefers, and only what that policy also allows (a write
    gate refuses the rest anyway)."""
    allowed = crypto_policy.policy()["kem"].get(principal, [])
    want = target_kem.get(principal) or []
    return [a for a in allowed if a in want]


def usable_alg(algs: list[str], has_rsa: bool) -> str | None:
    """The alg a writer would use for a holder (the browser's `kemFor`, the CLI's `kem_for`):
    RSA to one with a usable RSA key, ecdh-es only to one with none. None: nothing allowed."""
    for alg in algs:
        if alg == RSA and has_rsa:
            return RSA
        if alg == ECDH:
            return None if has_rsa else ECDH
    return None


# ---- holders and why they wait ----------------------------------------------------------

def _person_lack(ks, algs: list[str]) -> tuple[str, str] | None:
    has_rsa = bool(ks is not None and ks.rsa_kid)
    if usable_alg(algs, has_rsa):
        return None
    if ks is None:
        return "no_rsa_key", "has no vault key"
    if has_rsa:
        return "downgrade", f"has an RSA key, and the policy allows only {', '.join(algs)} for a person"
    return "no_rsa_key", "has not unlocked their vault since RSA keys arrived (they unlock canopy-web once)"


def _device_lack(k, algs: list[str]) -> tuple[str, str] | None:

    if usable_alg(algs, k.rsa_ready):
        return None
    if k.rsa_ready:
        return "downgrade", f"has an RSA key, and the policy allows only {', '.join(algs)} for this machine"
    if k.rsa_waiting:
        return "rsa_key_not_approved", "its RSA key waits for a person's approval (adding an RSA key)"
    if crypto_policy.device_principal(k) == crypto_policy.DEVICE_KMS:
        return "kms_without_rsa", "a KMS runner with no RSA key yet (its stack's RSA_4096 key)"
    version = canopy_release.reported(k.runner.health) or "unknown"
    return "no_rsa_key", (f"has no RSA key: canopy CLI {version} (0.2.989 or later registers one at its "
                          "next keeper pass)")


def _lack_row(kind: str, target, label: str, why: tuple[str, str]) -> dict:
    return {"kind": kind, "target": str(target), "label": label, "reason": why[0], "detail": why[1]}


# ---- a vault --------------------------------------------------------------------------------

def store_of(vault: Vault):
    """The `vault_engine.Store` of a vault, of either kind."""
    from . import workspace_vaults  # noqa: PLC0415 — it imports vault_engine, which imports this

    return zk._store(vault.agent) if vault.kind == Vault.AGENT else workspace_vaults._store(vault)


def vault_label(vault: Vault) -> str:
    return vault.agent.slug if vault.kind == Vault.AGENT else f"the {vault.name} vault"


def vault_link(vault: Vault) -> str:
    if vault.kind == Vault.AGENT:
        return wslinks.scoped_url(vault.workspace, f"/agents/{vault.agent.slug}/settings/security#cred-zk")
    return wslinks.scoped_url(vault.workspace, f"/vaults/{vault.pk}")


def holders(store) -> list[tuple]:
    """`(kind, key, label, principal, row)` for every current holder of the vault's
    key who still qualifies: what a rotation must re-wrap (or, immediate, may drop)."""
    devices = {k.pk: k for k in store.eligible_devices()}
    members = {ks.user_id: ks for ks in store.eligible_members()}
    out = []
    for w in store.wraps().filter(kv=store.kv).exclude(kind="recovery").select_related("device_key__runner", "user"):
        if w.kind == "device" and w.device_key_id in devices:
            k = devices[w.device_key_id]
            out.append(("device", k.pk, f"{k.runner.name} · {k.label or k.kind}",
                        crypto_policy.device_principal(k), k))
        elif w.kind == "member" and w.user_id in members:
            out.append(("member", w.user_id, w.user.email, crypto_policy.PERSON, members[w.user_id]))
    return out


def vault_lacking(store, target_kem: dict) -> list[dict]:
    """Every current holder with no usable key of an allowed alg, and why."""
    out = []
    for kind, key, label, principal, row in holders(store):
        algs = effective(target_kem, principal)
        why = _device_lack(row, algs) if kind == "device" else _person_lack(row, algs)
        if why is not None:
            out.append(_lack_row(kind, key, label, why))
    return out


def live_item(*, vault: Vault | None = None, session=None, lock: bool = False) -> RotationItem | None:
    """The item of an ACTIVE campaign for this vault or conversation that is not done yet. A
    vault names its item (`Vault.rotation_item`), so a vault with none costs no query."""
    if vault is not None and not vault.rotation_item_id:
        return None
    qs = RotationItem.objects.filter(campaign__status=RotationCampaign.ACTIVE).exclude(state=RotationItem.DONE)
    qs = qs.filter(vault=vault) if vault is not None else qs.filter(session=session)
    if lock:
        qs = qs.select_for_update(of=("self",))
    return qs.select_related("campaign").order_by("created_at").first()


def live_items(vaults) -> dict:
    """{vault pk: `live_item(vault=v)`} for many vaults in one read (a keeper's poll asks
    it of every vault it keeps). Vaults naming no item are left out, as `live_item`
    answers None for them without a query."""
    ids = {v.pk for v in vaults if v is not None and v.rotation_item_id}
    if not ids:
        return {}
    out: dict = {}
    for item in (RotationItem.objects.filter(campaign__status=RotationCampaign.ACTIVE, vault_id__in=ids)
                 .exclude(state=RotationItem.DONE).select_related("campaign").order_by("created_at")):
        out.setdefault(item.vault_id, item)
    return out


def is_due(item: RotationItem | None) -> bool:
    """Should a holder rotate it now: required (immediate, or past the deadline), or every
    holder ready."""
    return bool(item is not None and item.state != RotationItem.DONE
                and item.campaign.status == RotationCampaign.ACTIVE
                and (item.required or not item.lacking))


def _state_after(item: RotationItem) -> str:
    """WAITING / READY / ROTATING from what is stored, for an item that is not done."""
    if item.claimed_at and timezone.now() - item.claimed_at < CLAIM_TTL and item.state == RotationItem.ROTATING:
        return RotationItem.ROTATING
    if item.state == RotationItem.FAILED and item.error:
        return RotationItem.FAILED
    return RotationItem.READY if (item.required or not item.lacking) else RotationItem.WAITING


def _complies(store, target_kem: dict) -> bool:
    """Every copy of the vault's current key is one the target policy allows its holder."""

    for w in store.wraps().filter(kv=store.kv).exclude(kind="recovery").select_related("device_key"):
        principal = (crypto_policy.device_principal(w.device_key) if w.kind == "device"
                     and isinstance(w.device_key, RunnerDeviceKey) else crypto_policy.PERSON)
        if (w.wrap or {}).get("alg") not in (target_kem.get(principal) or []):
            return False
    return True


def assess_vault(item: RotationItem) -> RotationItem:
    """Re-read where one vault stands and store it: done (rotated since the campaign began
    and every copy complies), else waiting / ready with who lacks what."""
    vault = Vault.objects.select_related("agent", "workspace").get(pk=item.vault_id)
    store = store_of(vault)
    target = item.campaign.target_policy.get("kem") or {}
    now = timezone.now()
    fields = ["lacking", "state", "checked_at", "note"]
    if store.kv == 0:
        item.state, item.lacking, item.note = RotationItem.DONE, [], "no vault key yet: its first key follows the policy"
        item.done_at = item.done_at or now
        fields.append("done_at")
    elif store.kv > item.start_version and _complies(store, target):
        item.state, item.lacking = RotationItem.DONE, []
        item.done_version = item.done_version or store.kv
        item.done_at = item.done_at or now
        fields += ["done_version", "done_at"]
    else:
        item.lacking = vault_lacking(store, target)
        item.state = _state_after(item)
    item.checked_at = now
    item.save(update_fields=fields)
    if item.state == RotationItem.DONE:
        Vault.objects.filter(pk=vault.pk, rotation_item=item).update(rotation_item=None)
    return item


@dataclass
class VaultPlan:
    """What a rotation of a vault must obey while its campaign item is due
    (`vault_engine.rotate`)."""

    item: RotationItem
    target_kem: dict
    #: Holders the rotation may leave out (required only): {(kind, key): lack row}.
    droppable: dict = field(default_factory=dict)

    def algs_for(self, principal: str) -> list[str]:
        return effective(self.target_kem, principal)

    def check(self, rows: list) -> None:
        """Every copy the rotation writes is one the target policy allows (never a downgrade)."""

        for w in rows:
            if w.kind == "recovery":
                continue
            principal = (crypto_policy.device_principal(w.device_key) if w.kind == "device"
                         else crypto_policy.PERSON)
            if w.wrap.get("alg") not in self.algs_for(principal):
                raise zk.ZkError(422, crypto_policy.AlgRefused.code,
                                 f"a rotation for the campaign '{self.item.campaign.reason}' makes "
                                 f"{', '.join(self.algs_for(principal)) or 'no'} copies to a {principal} key, "
                                 f"not {w.wrap.get('alg')}")


def vault_plan(store, *, lock: bool = True) -> VaultPlan | None:
    """The plan a rotation of this vault follows now, or None (no campaign due: an ordinary
    rotation). Re-assessed here, under the caller's lock, so it is never stale."""
    vault = vault_of(store)
    if vault is None:
        return None
    item = live_item(vault=vault, lock=lock)
    if item is None:
        return None
    target = item.campaign.target_policy.get("kem") or {}
    lacking = vault_lacking(store, target)
    if lacking and not item.required:
        return None  # when_ready and not ready: an ordinary rotation, the item still waits
    drop = {(r["kind"], str(r["target"])): r for r in lacking} if item.required else {}
    return VaultPlan(item=item, target_kem=target, droppable=drop)


def finish_vault(plan: VaultPlan, store, *, new_kv: int, missing: set, executed_by: str) -> None:
    """Inside the rotation's transaction: the item is done, whom it dropped is recorded, the
    vault keeps the campaign's policy as its floor; the rest runs once it commits (`settle`)."""
    item = plan.item
    now = timezone.now()
    item.dropped = [{**plan.droppable[k], "restore": RESTORE.get(plan.droppable[k]["reason"], "")}
                    for k in sorted(missing) if k in plan.droppable]
    item.state, item.done_version, item.done_at = RotationItem.DONE, new_kv, now
    item.executed_by, item.error, item.lacking = executed_by[:200], "", []
    item.save(update_fields=["dropped", "state", "done_version", "done_at", "executed_by", "error", "lacking"])
    Vault.objects.filter(pk=item.vault_id).update(kem_floor=plan.target_kem, rotation_item=None)
    pk = item.pk
    transaction.on_commit(lambda: settle(pk))


def vault_of(store) -> Vault | None:
    """The store's `Vault` row, read once per store (a locked store reads it afresh)."""
    if not hasattr(store, "_vault_row"):
        store._vault_row = store.vault_row() if store.vault_row else None
    return store._vault_row


def live_item_of(store) -> RotationItem | None:
    """`live_item` of the store's vault, read once per store. A caller that read it for many
    vaults at once (`live_items`, a keeper's poll) sets `store._live_item` first."""
    if not hasattr(store, "_live_item"):
        vault = vault_of(store)
        store._live_item = live_item(vault=vault) if vault is not None else None
    return store._live_item


def floor_of(store) -> dict:
    """The vault's `kem_floor` (`{}`: none), read once per store."""
    cached = getattr(store, "_kem_floor", None)
    if cached is None:
        vault = vault_of(store)
        cached = dict(vault.kem_floor or {}) if vault is not None else {}
        store._kem_floor = cached
    return cached


def kem_lists(store) -> dict[str, list[str]]:
    """What a writer may wrap to each principal of this vault now, preferred first: the
    policy in force, under the vault's floor, and — while a campaign rotation is due — under
    the campaign's target, so every client that rotates writes what the campaign allows."""
    out = {p: list(algs) for p, algs in crypto_policy.policy()["kem"].items()}
    floor = floor_of(store)
    item = live_item_of(store)
    target = (item.campaign.target_policy.get("kem") or {}) if is_due(item) else {}
    for p in out:
        if floor.get(p):
            out[p] = [a for a in out[p] if a in floor[p]]
        if target.get(p):
            out[p] = [a for a in out[p] if a in target[p]]
    return out


def check_floor(store, alg: str, principal: str, what: str) -> None:
    """Refuse a new copy (or sealed entry) the vault's floor leaves out."""

    floor = floor_of(store).get(principal)
    if floor and alg not in floor:
        raise zk.ZkError(422, crypto_policy.AlgRefused.code,
                         f"{what}: {store.label}'s key was rotated by a rotation campaign; a new copy to a "
                         f"{principal} key is {', '.join(floor)} only, not {alg}")


def refuse_writes(store, what: str) -> None:
    """While the vault's rotation is required, nothing new is written under its old key."""

    vault = vault_of(store)
    item = live_item(vault=vault) if vault is not None else None
    if item is not None and item.required:
        raise zk.ZkError(409, "vault_rotation_required",
                         f"{store.label}'s key must be rotated first (rotation campaign: {item.campaign.reason}); "
                         f"{what} waits until a holder rotates it")


def rotation_out(store) -> dict | None:
    """What a client reading the vault is told (`ZkStateOut.rotation`), or None."""
    item = live_item_of(store)
    if item is None:
        return None
    return {"campaign": str(item.campaign_id), "entry": str(item.pk), "reason": item.campaign.reason,
            "mode": item.campaign.mode, "required": item.required, "due": is_due(item),
            "state": item.state, "lacking": item.lacking,
            "deadline": item.campaign.deadline}


def claim(item_pk, by: str) -> None:
    """A client says it is rotating the item now (informational: the kv check decides)."""
    RotationItem.objects.filter(pk=item_pk).exclude(state=RotationItem.DONE).update(
        state=RotationItem.ROTATING, claimed_by=by[:200], claimed_at=timezone.now(), error="")


def report_failure(item_pk, by: str, detail: str) -> None:
    RotationItem.objects.filter(pk=item_pk).exclude(state=RotationItem.DONE).update(
        state=RotationItem.FAILED, error=f"{by}: {detail}"[:500], claimed_at=None)


# ---- after a rotation --------------------------------------------------------------------

def settle(item_pk) -> None:
    """Once per done item: announce whom it dropped, reissue what predates it, mark what to
    re-seal, and finish the campaign when it was the last. Never raises: the tick retries."""
    try:
        with transaction.atomic():
            item = (RotationItem.objects.select_for_update(of=("self",)).select_related("campaign")
                    .filter(pk=item_pk, state=RotationItem.DONE, settled=False).first())
            if item is None:
                return
            if item.kind == RotationItem.VAULT and item.done_version:
                vault = Vault.objects.select_related("agent", "workspace").get(pk=item.vault_id)
                item.reissue = reissue(item, vault)
                item.reseal = reseal_names(vault, item.campaign.target_policy.get("kem") or {})
            item.settled = True
            item.save(update_fields=["reissue", "reseal", "settled"])
        announce_drops(item)
        finish_campaign_if_done(item.campaign_id)
    except Exception:  # noqa: BLE001 — a post-rotation step must not fail the rotation; the tick retries
        logger.exception("rotation campaign: settling item %s failed", item_pk)


def _admins(vault: Vault) -> list:
    return [m.user for m in vault_members.members(vault).values() if vault_members.is_admin(m.role)]


def announce_drops(item: RotationItem) -> None:
    """Email the vault's owners and admins (and each dropped person) whom the rotation left out
    and how they get back in. Best effort."""
    if not item.dropped or item.kind != RotationItem.VAULT:
        return
    try:
        vault = Vault.objects.select_related("agent", "workspace").get(pk=item.vault_id)
        what = vault_label(vault)
        lines = [f"- {d['label']} ({'machine' if d['kind'] == 'device' else 'person'}): {d['detail']}. "
                 f"To restore: {d['restore']}." for d in item.dropped]
        body = (f"{what}'s vault key was changed for the rotation campaign '{item.campaign.reason}'. "
                f"The new key could not be given to:\n\n" + "\n".join(lines)
                + f"\n\nThey can no longer read anything written from now on. The vault: {vault_link(vault)}\n\n"
                "You are getting this because you are an owner or admin of the vault, or one of the above.\n")
        people = {u.email for u in _admins(vault) if u.email}
        people |= {d["label"] for d in item.dropped if d["kind"] == "member" and "@" in d["label"]}
        if people:
            send_mail(f"Canopy vault · {what}: {len(item.dropped)} left out of the new key", body, None,
                      sorted(people), fail_silently=True)
    except Exception:  # noqa: BLE001 — a failed notice must not fail the rotation
        logger.exception("rotation campaign: announcing drops failed")


def _entries(vault: Vault) -> list:
    if vault.kind == Vault.AGENT:
        return list(AgentCredential.objects.filter(agent=vault.agent).exclude(value_zk="")
                    .select_related("delegated_by"))
    return list(VaultSecret.objects.filter(vault=vault).select_related("delegated_by"))


def classify(name: str, *, account: str, provider: str, agent_vault: bool) -> tuple[str, str]:
    """`(kind, what to do)` for a secret whose plaintext predates a rotation."""
    from . import pat_rotation  # noqa: PLC0415 — pat_rotation imports agents.services

    low = name.lower()
    if agent_vault and account == "agent" and name == pat_rotation.CANOPY_PAT_REF:
        return "agent_pat", "canopy-web mints a new token for the agent's login (the old one is revoked after a day)"
    if account == "delegated":
        return "delegated", "the person who delegated it gives the agent a new token and revokes the old one"
    if provider == "google" or any(w in low for w in ("gmail", "google", "oauth", "refresh")):
        return "sign_in", "its owner signs in again (a new refresh token) and revokes the old grant"
    if "aws" in low and any(w in low for w in ("secret", "access", "key")):
        return "aws_key", "an approver makes a new IAM access key, stores it, and deletes the old one"
    return "secret", "replace it with a newly issued value and revoke the old one at its provider"


def reissue(item: RotationItem, vault: Vault) -> list[dict]:
    """The reissue list of a rotated vault: every secret it held, since a copy of the old key
    harvested before (and the old ciphertext) opens all of them. Agent PATs are rotated here;
    everything else becomes a task for the person who can replace it."""
    from . import pat_rotation  # noqa: PLC0415 — pat_rotation imports agents.services

    out = []
    agent = vault.agent if vault.kind == Vault.AGENT else None
    for e in _entries(vault):
        kind, action = classify(e.name, account=e.account, provider=e.provider, agent_vault=agent is not None)
        row = {"kind": kind, "name": e.name, "action": action, "status": "todo", "detail": "", "task": ""}
        if kind == "agent_pat":
            try:
                pat_rotation.rotate(agent, trigger="campaign", actor=item.campaign.created_by)
                row.update(status="done", detail="rotated")
            except pat_rotation.RotationRefused as exc:
                row.update(status="todo", detail=f"not rotated automatically: {exc}")
            except Exception as exc:  # noqa: BLE001 — one failed reissue must not stop the list
                logger.exception("rotation campaign: rotating %s's PAT failed", agent.slug)
                row.update(status="todo", detail=f"not rotated automatically: {type(exc).__name__}")
        if row["status"] != "done":
            owner = (e.delegated_by.email if kind == "delegated" and e.delegated_by_id else None)
            row["task"] = _task(item, vault, row, owner)
        out.append(row)
    if agent is not None:
        for k in AwsSealedKey.objects.filter(agent=agent).select_related("created_by"):
            row = {"kind": "aws_iam_key", "name": f"{k.role} ({k.access_key_id})",
                   "action": "an approver makes a new IAM access key for the role, seals it for the agent, and "
                             "deletes the old one", "status": "todo", "detail": "", "task": ""}
            row["task"] = _task(item, vault, row, k.created_by.email if k.created_by_id else None)
            out.append(row)
    return out


def _task(item: RotationItem, vault: Vault, row: dict, assignee_email: str | None) -> str:
    """A board task in the vault's workspace for one reissue, assigned to `assignee_email` when
    they are a member there, else to the vault's first owner or admin. Returns its key, or ""."""
    from apps.agents.services import tasks as task_services  # noqa: PLC0415 — services import credentials

    what = vault_label(vault)
    candidates = [assignee_email] if assignee_email else []
    candidates += sorted(u.email for u in _admins(vault) if u.email)
    payload = {
        "title": f"Reissue {row['name']} for {what}: it predates the vault's new key"[:200],
        "description": (f"The rotation campaign '{item.campaign.reason}' gave {what}'s vault a new key. "
                        f"A copy of the old key harvested before then still opens the old value of "
                        f"{row['name']}, so the value itself must be replaced: {row['action']}.\n\n"
                        f"Vault: {vault_link(vault)}"),
        "status": "todo",
        "idempotency_key": f"rotation-reissue:{item.pk}:{row['kind']}:{row['name']}"[:200],
    }
    for who in [*candidates, ""]:
        try:
            with transaction.atomic():
                made = task_services.create_tasks(None, [{**payload, "assignee": who}], workspace=vault.workspace_id,
                                                  by_user=item.campaign.created_by)
            return made[0].key if made else ""
        except Exception:  # noqa: BLE001 — not a member there: try the next person, then nobody
            continue
    return ""


def reseal_names(vault: Vault, target_kem: dict) -> list[str]:
    """Values still sealed (`zks*`) under an alg the target leaves out: a vault's delegated
    credentials, which are sealed to machines and not under the vault key. A keeper re-seals
    them (`accounts.keeper_work` offers each while the vault has a floor)."""
    from . import zk_seal  # noqa: PLC0415 — zk_seal imports zk

    out = []
    for e in _entries(vault):
        if not zk_seal.is_sealed(e.value_zk):
            continue
        for kind, _target, alg in zk_seal.sealed_entries(e.value_zk):
            principals = crypto_policy.sealed_entry_principals(kind)
            if not any(alg in (target_kem.get(p) or []) for p in principals):
                out.append(e.name)
                break
    return sorted(set(out))


def finish_campaign_if_done(campaign_id) -> bool:
    with transaction.atomic():
        c = RotationCampaign.objects.select_for_update().filter(pk=campaign_id, status=RotationCampaign.ACTIVE).first()
        if c is None or c.items.exclude(state=RotationItem.DONE).exists():
            return False
        c.status, c.finished_at = RotationCampaign.FINISHED, timezone.now()
        c.save(update_fields=["status", "finished_at"])
    return True


# ---- conversations ------------------------------------------------------------------------

def conversation_lacking(session, target_kem: dict) -> list[dict]:

    ids = key_rotation.must_receive(session, campaign=False)
    keysets = {ks.user_id: ks for ks in UserVaultKeyset.objects.filter(user_id__in=ids).select_related("user")}
    algs = effective(target_kem, crypto_policy.PERSON)
    out = []
    for uid in ids:
        ks = keysets.get(uid)
        why = _person_lack(ks, algs)
        if why is not None:
            out.append(_lack_row("member", uid, ks.user.email if ks is not None else str(uid), why))
    return out


def assess_conversation(item: RotationItem) -> RotationItem:

    session = item.session
    target = item.campaign.target_policy.get("kem") or {}
    key = conversation_keys.key_of(session, fresh=True)
    now = timezone.now()
    fields = ["lacking", "state", "checked_at", "note"]
    if key is None:
        item.state, item.lacking, item.note = RotationItem.DONE, [], "no conversation key"
        item.done_at = item.done_at or now
        fields.append("done_at")
    elif (key.version > item.start_version and not key_rotation.pending(session)
          and crypto_registry.kem_for_key(key.public_jwk) in (target.get(crypto_policy.CONVERSATION) or [])
          and all((w or {}).get("alg") in (target.get(crypto_policy.PERSON) or [])
                  for w in SessionKeyWrap.objects.filter(session=session, version=key.version)
                  .values_list("wrap", flat=True))):
        item.state, item.lacking = RotationItem.DONE, []
        item.done_version = item.done_version or key.version
        item.done_at = item.done_at or now
        fields += ["done_version", "done_at"]
    elif key.version > item.start_version:
        item.state, item.lacking = RotationItem.ROTATING, []  # the new key exists; the re-seal is under way
    else:
        item.lacking = conversation_lacking(session, target)
        item.state = _state_after(item)
    item.checked_at = now
    item.save(update_fields=fields)
    return item


def conversation_plan(session) -> tuple[RotationItem | None, dict[int, dict]]:
    """`(item, {user id: why} of the people a rotation may leave out)` while a campaign's
    rotation of the conversation is due; `(None, {})` otherwise."""
    item = live_item(session=session)
    if item is None:
        return None, {}
    lacking = conversation_lacking(session, item.campaign.target_policy.get("kem") or {})
    if lacking and not item.required:
        return None, {}
    return item, ({int(r["target"]): r for r in lacking} if item.required else {})


def conversation_rotation_required(session) -> RotationItem | None:
    """The required item that blocks new words in this conversation until its key is rotated:
    only while the newest key is still the one the campaign started at."""
    item = live_item(session=session)
    if item is None or not item.required:
        return None

    key = conversation_keys.key_of(session, fresh=True)
    return item if key is not None and key.version <= item.start_version else None


def conversation_rotated(session, *, version: int, dropped: list[dict], by: str) -> None:
    """A rotation of the conversation started (`key_rotation.rotate`): record whom it left out."""
    item = live_item(session=session)
    if item is None:
        return
    item.dropped = [{**d, "restore": RESTORE.get(d["reason"], "")} for d in dropped]
    item.executed_by, item.state, item.claimed_at = by[:200], RotationItem.ROTATING, timezone.now()
    item.save(update_fields=["dropped", "executed_by", "state", "claimed_at"])


def conversation_finished(session) -> None:
    """The conversation's rotation finished (`key_rotation.finish_if_done`): re-assess."""
    item = live_item(session=session)
    if item is not None:
        assess_conversation(item)
        if item.state == RotationItem.DONE:
            transaction.on_commit(lambda: settle(item.pk))


def campaign_rotation_out(session) -> dict | None:
    """What a reader's browser is told about the conversation (`SealedKeyOut.campaign_rotation`)."""
    item = live_item(session=session)
    if item is None or not is_due(item):
        return None

    return {"campaign": str(item.campaign_id), "reason": item.campaign.reason, "required": item.required,
            "pending": key_rotation.pending(session)}


# ---- starting, checking, finishing a campaign -------------------------------------------

def _vaults_in(scope) -> list[Vault]:
    qs = Vault.objects.select_related("agent", "workspace").filter(Q(kind=Vault.WORKSPACE) | Q(agent__isnull=False))
    if scope in (None, "", "none"):
        return []
    if scope == "all":
        return list(qs.order_by("created_at"))
    if not isinstance(scope, list) or not scope:
        raise CampaignError('scope.vaults is "all", "none" or a list of vault ids')
    found = list(qs.filter(pk__in=[str(v) for v in scope]))
    missing = sorted({str(v) for v in scope} - {str(v.pk) for v in found})
    if missing:
        raise CampaignError(f"no such vault: {', '.join(missing)}", 404, "no_such_vault")
    return found


def _sessions_in(scope) -> list:

    keyed = SessionKey.objects.values("session_id")
    if scope in (None, "", "none"):
        return []
    if scope == "all":
        return list(Session.objects.filter(pk__in=keyed).order_by("created_at"))
    if not isinstance(scope, list) or not scope:
        raise CampaignError('scope.conversations is "all", "none" or a list of session ids')
    found = list(Session.objects.filter(pk__in=[str(s) for s in scope]).filter(pk__in=keyed))
    missing = sorted({str(s) for s in scope} - {str(s.pk) for s in found})
    if missing:
        raise CampaignError(f"no sensitive conversation with a key: {', '.join(missing)}", 404, "no_such_conversation")
    return found


def start(*, reason: str, mode: str, scope: dict, target_policy=None, deadline=None, by=None) -> RotationCampaign:
    """Start a campaign: one item per vault and conversation in scope, each assessed at once.
    Refused (409) when one of them is already in another active campaign."""

    reason = (reason or "").strip()
    if not reason:
        raise CampaignError("a campaign needs a reason")
    if mode not in (RotationCampaign.WHEN_READY, RotationCampaign.IMMEDIATE):
        raise CampaignError("mode is when_ready or immediate")
    if deadline is not None and mode != RotationCampaign.WHEN_READY:
        raise CampaignError("only a when_ready campaign has a deadline (an immediate one is required at once)")
    if deadline is not None and deadline <= timezone.now():
        raise CampaignError("the deadline is in the past")
    scope = scope if isinstance(scope, dict) else {}
    target = check_target(target_policy)
    vaults, sessions = _vaults_in(scope.get("vaults", "all")), _sessions_in(scope.get("conversations", "none"))
    if not vaults and not sessions:
        raise CampaignError("the scope names nothing to rotate")
    busy = RotationItem.objects.filter(campaign__status=RotationCampaign.ACTIVE).exclude(state=RotationItem.DONE)
    clash = busy.filter(Q(vault__in=vaults) | Q(session__in=sessions)).select_related("campaign").first()
    if clash is not None:
        raise CampaignError(f"{clash.kind} {clash.vault_id or clash.session_id} is already in the active campaign "
                            f"{clash.campaign_id} ('{clash.campaign.reason}'): cancel it first", 409,
                            "rotation_campaign_overlap")
    required = mode == RotationCampaign.IMMEDIATE
    with transaction.atomic():
        c = RotationCampaign.objects.create(
            reason=reason[:300], mode=mode, target_policy=target, deadline=deadline,
            scope={"vaults": scope.get("vaults", "all"), "conversations": scope.get("conversations", "none")},
            created_by=by if getattr(by, "is_authenticated", False) else None)
        rows = [RotationItem(campaign=c, kind=RotationItem.VAULT, vault=v, required=required,
                             start_version=(v.agent.zk_kv if v.kind == Vault.AGENT else v.kv)) for v in vaults]
        for s in sessions:
            key = conversation_keys.key_of(s, fresh=True)
            rows.append(RotationItem(campaign=c, kind=RotationItem.CONVERSATION, session=s, required=required,
                                     start_version=key.version if key is not None else 0))
        RotationItem.objects.bulk_create(rows)
        for row in rows:
            if row.vault_id:
                Vault.objects.filter(pk=row.vault_id).update(rotation_item=row)
    check(c)
    logger.info("rotation campaign %s started (%s, %d items) by %s", c.pk, mode, len(rows),
                getattr(by, "email", "a command"))
    return c


def check(campaign: RotationCampaign, now=None) -> RotationCampaign:
    """Re-assess every item not done yet; escalate at the deadline; settle what is done; finish
    the campaign when nothing is left. Idempotent: the tick and every status read may run it."""
    now = now or timezone.now()
    if campaign.status != RotationCampaign.ACTIVE:
        return campaign
    if (campaign.mode == RotationCampaign.WHEN_READY and campaign.deadline and campaign.deadline <= now
            and campaign.escalated_at is None):
        with transaction.atomic():
            RotationCampaign.objects.filter(pk=campaign.pk).update(escalated_at=now)
            campaign.items.exclude(state=RotationItem.DONE).update(required=True, escalated=True)
        campaign.escalated_at = now
        logger.info("rotation campaign %s reached its deadline: every item left is now immediate", campaign.pk)
    for item in campaign.items.exclude(state=RotationItem.DONE).select_related("campaign", "session").iterator():
        try:
            (assess_vault if item.kind == RotationItem.VAULT else assess_conversation)(item)
        except Exception:  # noqa: BLE001 — one item must not stop the rest
            logger.exception("rotation campaign: assessing item %s failed", item.pk)
    for pk in campaign.items.filter(state=RotationItem.DONE, settled=False).values_list("pk", flat=True):
        settle(pk)
    finish_campaign_if_done(campaign.pk)
    campaign.refresh_from_db()
    return campaign


def cancel(campaign: RotationCampaign) -> RotationCampaign:
    """Stop a campaign: nothing it required is required any more; what it rotated stays rotated."""
    if campaign.status == RotationCampaign.ACTIVE:
        with transaction.atomic():
            campaign.status, campaign.finished_at = RotationCampaign.CANCELLED, timezone.now()
            campaign.save(update_fields=["status", "finished_at"])
            Vault.objects.filter(rotation_item__campaign=campaign).update(rotation_item=None)
    return campaign


def tick(now=None) -> int:
    n = 0
    for c in RotationCampaign.objects.filter(status=RotationCampaign.ACTIVE):
        check(c, now)
        n += 1
    return n


def interval_s() -> float:
    return float(getattr(settings, "ROTATION_CAMPAIGN_TICK_S", 120))


# ---- what a status read shows ---------------------------------------------------------------

def item_out(item: RotationItem) -> dict:
    target = ""
    if item.kind == RotationItem.VAULT and item.vault_id:
        v = item.vault
        target = vault_label(v)
    elif item.session_id:
        target = item.session.title or str(item.session_id)
    return {"id": str(item.pk), "kind": item.kind, "vault": str(item.vault_id or ""),
            "session": str(item.session_id or ""), "label": target, "state": item.state,
            "required": item.required, "escalated": item.escalated, "start_version": item.start_version,
            "done_version": item.done_version, "lacking": item.lacking, "dropped": item.dropped,
            "reissue": item.reissue, "reseal": item.reseal, "claimed_by": item.claimed_by,
            "claimed_at": item.claimed_at, "executed_by": item.executed_by, "error": item.error,
            "note": item.note, "checked_at": item.checked_at, "done_at": item.done_at}


def progress(campaign: RotationCampaign) -> dict:
    counts = {s: 0 for s, _ in RotationItem.STATE_CHOICES}
    for state in campaign.items.values_list("state", flat=True):
        counts[state] = counts.get(state, 0) + 1
    dropped = reissue_todo = 0
    for d, r in campaign.items.values_list("dropped", "reissue"):
        dropped += len(d or [])
        reissue_todo += sum(1 for x in (r or []) if x.get("status") != "done")
    return {"total": sum(counts.values()), **counts, "dropped": dropped, "reissue_open": reissue_todo}


def campaign_out(campaign: RotationCampaign, *, items: bool = False, state: str = "") -> dict:
    out = {"id": str(campaign.pk), "reason": campaign.reason, "mode": campaign.mode, "status": campaign.status,
           "target_policy": campaign.target_policy, "scope": campaign.scope, "deadline": campaign.deadline,
           "escalated_at": campaign.escalated_at, "created_by": getattr(campaign.created_by, "email", "") or "",
           "created_at": campaign.created_at, "finished_at": campaign.finished_at, "progress": progress(campaign),
           "entries": None}
    if items:
        qs = campaign.items.select_related("vault__agent", "vault__workspace", "session")
        if state:
            qs = qs.filter(state=state)
        out["entries"] = [item_out(i) for i in qs]
    return out


def coverage() -> dict:
    """For the crypto coverage report: active campaigns and their progress."""
    return {"active": [{"id": str(c.pk), "reason": c.reason, "mode": c.mode, "progress": progress(c)}
                       for c in RotationCampaign.objects.filter(status=RotationCampaign.ACTIVE)]}


# ---- the downgrade guard's turn-on condition ------------------------------------------------

def _behind_note(have: str, reported_at: str, now) -> str:
    """Why a runner counts as behind, in words. The version comes from the box's health report,
    which is NOT its heartbeat: a box can beat every minute while its report is weeks old (its
    updater stopped), and then the version shown is a stale snapshot, not what it runs now."""
    try:
        age = (now - timezone.datetime.fromisoformat(reported_at)).days if reported_at else None
    except ValueError:
        age = None
    if age is not None and age >= STALE_REPORT_DAYS:
        return (f"version unknown: its health report is {age} days old (last said {have or 'nothing'}). "
                "The box still checks in, but has not re-reported its canopy version since, so it may "
                "already be current. Run `canopy update` on it to refresh the report.")
    if not have:
        return "reports no canopy version: update canopy on it"
    return f"runs canopy {have}, needs {RSA_WRITER_MIN_CLI}: update canopy on it"


def downgrade_readiness() -> dict:
    """Whether `CRYPTO_REFUSE_DOWNGRADE` is safe to turn on: every active runner reports a canopy
    CLI that writes RSA (`RSA_WRITER_MIN_CLI`). A box that reports none counts as behind: with
    the guard on, a keeper that cannot write RSA has every P-256 copy it makes for an RSA holder
    refused (the copy waits, nothing breaks, but nothing is granted either)."""

    want = canopy_release.parse(RSA_WRITER_MIN_CLI)
    since = timezone.now() - timezone.timedelta(days=ACTIVE_RUNNER_DAYS)
    behind = []
    total = 0
    now = timezone.now()
    for r in (Runner.objects.exclude(status=Runner.RETIRED).filter(last_heartbeat_at__gte=since)
              .only("pk", "name", "status", "health").iterator()):
        total += 1
        have = canopy_release.reported(r.health)
        if not have or canopy_release.parse(have) < want:
            reported_at = str((r.health or {}).get("received_at") or "")
            behind.append({"runner": str(r.pk), "name": r.name, "status": r.status, "canopy_version": have or "",
                           "reported_at": reported_at, "note": _behind_note(have, reported_at, now)})
    return {"min_cli": RSA_WRITER_MIN_CLI, "on": bool(getattr(settings, "CRYPTO_REFUSE_DOWNGRADE", False)),
            "runners": total, "behind": behind, "ready": not behind}

