"""The keeper: a runner that holds an agent's vault key passes it on, with nobody asked.

Under zero-knowledge only a holder of the vault key can give a copy to someone new.
A runner that holds one (its device wrap at the current kv) is a holder, and it is
online, so it can do what the "Give access" email asked a person to do. The box does
the crypto and the TRUST CHECK (canopy `vault zk keep`: a member only when their key is
already in the keepers' record or the box's own pins, never on first sight; a machine
needs an endorsement, for this vault, by such a person); canopy-web only says who is
waiting and stores what comes back.

What canopy-web enforces here, so a keeper adds no authority of its own:

* it lists, and accepts wraps for, only agents whose CURRENT vault key this box holds;
* a wrap is accepted only for a target that is pending — eligible now
  (`zk.pending_targets`: a vault member, or a machine whose person is one) and holding
  no copy yet — so a keeper can never replace a working copy with a bad one;
* everything else is `zk.add_wraps`, the same check a person's grant goes through.

**The keepers' record** (`Vault.keeper_pins_zk`). Which key a keeper trusted for each
person is kept in the vault itself, encrypted under the vault key (`zk1`, bound to
the name `~keeper-pins` and the vault's kv), so every keeper — a brand-new cloud box
included — refuses a person whose key has changed, and canopy-web, which cannot read
or forge it, cannot swap a key unseen. A keeper reads it with its work and writes it
back with `put_pins` (compare-and-swap on `keeper_pins_version`). A record made under
an older vault key is unreadable after a rotation; keepers start a new one.

**Who keeps.** Only a machine whose person is an OWNER or ADMIN of the vault is a keeper
(`vault_members.device_works_for_an_admin`) — the people who may change who is in it.

**Announced.** A keeper's grant to a PERSON is emailed to the vault's owners and admins
(`_announce`), so nobody gets a vault without someone who manages it hearing of it.
"""
from __future__ import annotations

import logging

from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.db import transaction

from apps.harness import device_keys, fleet_charters
from apps.harness.fleets import tree_root
from apps.harness.models import RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset

from ..models import Agent, AgentVaultEndorsement, AgentVaultWrap, RotationItem, Vault, VaultKeyWrap
from . import keeper_doorbell, rotation_campaigns, vault_members, workspace_vaults, zk, zk_endorse

logger = logging.getLogger(__name__)


def _held(runner, facts=None) -> list[AgentVaultWrap]:
    """This box's device wraps at each zero-knowledge agent's current kv — only while
    the box may pass that key on NOW: it serves the agent and its person is an owner
    or admin of the vault. Holding a copy is never itself permission to pass one on;
    a member's machine reads the vault but is no keeper. `facts`: `_facts_for`."""
    current = [w for w in (AgentVaultWrap.objects
                           .filter(kind=AgentVaultWrap.DEVICE, device_key__runner=runner,
                                   device_key__status=RunnerDeviceKey.ACTIVE)
                           .select_related("agent", "device_key__runner"))
               if w.kv == w.agent.zk_kv]
    if current and facts is None:
        facts = device_keys.serving_facts([w.agent for w in current])
    # Each agent's vault and its members, read for all of them at once (inside the
    # route's `read_once`): asked one agent at a time, a member list was ~10 reads.
    vault_members.prime_vaults([w.agent for w in current])
    vault_members.prime([vault_members.vault_for_agent(w.agent) for w in current])
    return [w for w in current
            if vault_members.device_works_for_an_admin(vault_members.vault_for_agent(w.agent), w.device_key)
            and device_keys.runner_serves_agent(runner, w.agent, facts)]


def work(runner) -> list[dict]:
    """For each agent this box holds the current vault key of AND someone is waiting
    for: what a keeper needs to grant — its own wrap, the pending targets, and the
    endorsements it checks them against."""
    out = []
    # Runners poll this: the fleet is read once for every agent the box holds a key of,
    # not once per agent per question.
    agents = list(Agent.objects.filter(
        pk__in=AgentVaultWrap.objects.filter(kind=AgentVaultWrap.DEVICE, device_key__runner=runner,
                                             device_key__status=RunnerDeviceKey.ACTIVE).values("agent_id")))
    facts = device_keys.serving_facts(agents) if agents else None
    # Who has key successions at all: one read a pass (few people ever replace a key).
    succ = all_successions()
    held = _held(runner, facts)
    held_ws = _held_workspace(runner)
    if held:
        zk.prime([w.agent for w in held], facts)
    # Withdrawn charters, read once per fleet tree rather than once per vault.
    withdrawn: dict[str, list[str]] = {}

    def withdrawn_of(workspace_id) -> list[str]:
        root = tree_root(workspace_id)
        if root not in withdrawn:
            withdrawn[root] = fleet_charters.withdrawn_sigs(root)
        return withdrawn[root]

    # Each vault's live rotation item, one read for all of them (a vault that ever had a
    # campaign keeps naming its item, so this was a query per vault per poll).
    items = rotation_campaigns.live_items(
        [vault_members.vault_for_agent(w.agent) for w in held] + [w.vault for w in held_ws])
    for w in held:
        agent = w.agent
        vault = vault_members.vault_for_agent(agent)
        pending = zk.pending_targets(agent, facts)
        campaign = items.get(vault.pk) if vault is not None else None
        campaign = campaign if rotation_campaigns.is_due(campaign) else None
        due = bool(vault is not None and (vault.keeper_rotate or campaign is not None))
        if not pending and not due:
            continue
        base = f"/api/harness/runners/{runner.pk}/vault-keeper/{agent.slug}"
        out.append({"agent": agent.slug, "agent_id": str(agent.pk), "kv": agent.zk_kv,
                    "device_key": str(w.device_key_id), "wrap": w.wrap, "pending": pending,
                    "endorsements": [{**e, "agent_id": str(agent.pk)} for e in zk_endorse.endorsements(agent, facts)],
                    "pins": pins_of(vault), "pins_path": f"{base}/pins",
                    "grant_path": f"{base}/wraps", "withdrawn": withdrawn_of(agent.workspace_id),
                    "successions": successions_of(vault, succ),
                    "rotate": (_rotation(vault, zk.state(agent, include_values=True, facts=facts), f"{base}/rotate", campaign,
                                         runner) if due else None)})
    # The agents any held workspace vault serves that anyone signed an endorsement under
    # (one read for all of them; most have none, and each one asked costs its members and
    # its machines), and their keys and endorsements read once, on one read of the fleet.
    served_by = {w.vault.pk: vault_members.attached_agents(w.vault) for w in held_ws}
    every = {a.pk: a for agents_of in served_by.values() for a in agents_of}
    signed = (set(AgentVaultEndorsement.objects.filter(agent_id__in=every).values_list("agent_id", flat=True)
                  .distinct()) if every else set())
    ws_facts = None
    if signed:
        ws_facts = device_keys.serving_facts([every[pk] for pk in signed])
        zk.prime([every[pk] for pk in signed], ws_facts)
    for w in held_ws:
        v = w.vault
        facts_v = workspace_vaults.facts_of(v)
        pending = workspace_vaults.pending_targets(v, facts_v)
        campaign = items.get(v.pk)
        campaign = campaign if rotation_campaigns.is_due(campaign) else None
        if not pending and not v.keeper_rotate and campaign is None:
            continue
        # A workspace vault has no endorsements of its own: a machine is vouched for by
        # the endorsement its approver made for an agent this vault serves, verified
        # against THAT agent's id (each row carries it).
        agents =[a for a in served_by[v.pk] if a.pk in signed]
        ends = [{**e, "agent_id": str(a.pk)} for a in agents for e in zk_endorse.endorsements(a, ws_facts)]
        base = f"/api/harness/runners/{runner.pk}/vault-keeper/vaults/{v.pk}"
        out.append({"agent": v.name, "agent_id": workspace_vaults.binding_id(v), "kv": v.kv,
                    "device_key": str(w.device_key_id), "wrap": w.wrap, "pending": pending,
                    "endorsements": ends, "vault_id": str(v.pk),
                    "pins": pins_of(v), "pins_path": f"{base}/pins", "grant_path": f"{base}/wraps",
                    "withdrawn": withdrawn_of(v.workspace_id),
                    "successions": successions_of(v, succ),
                    "rotate": (_rotation(v, workspace_vaults.state(v, include_values=True, facts=facts_v),
                                         f"{base}/rotate",
                                         campaign, runner)
                               if v.keeper_rotate or campaign is not None else None)})
    return out


def all_successions() -> dict[int, list]:
    """{user id: key successions} of everyone who has any."""
    return {uid: list(links) for uid, links in
            UserVaultKeyset.objects.exclude(successions=[]).values_list("user_id", "successions") if links}


def successions_of(vault: Vault | None, succ: dict[int, list] | None = None) -> dict[str, list]:
    """{user id: their key successions}, for the vault's members who have any: each link
    signed by the key it replaced (`zk.succession_msg`). A keeper follows them from the
    key it pinned for a person to their current one, and trusts that key with no admin.
    `succ`: `all_successions()`, read once for many vaults."""
    succ = all_successions() if succ is None else succ
    if not succ:
        return {}
    return {str(uid): succ[uid] for uid in vault_members.member_ids(vault) if uid in succ}


def _rotation(vault: Vault, state: dict, path: str, campaign=None, runner=None) -> dict:
    """What a keeper needs to give a marked vault a fresh key (`rotate`): the machines to
    leave out, every current copy's holder with the key it is to (the keeper decides whom
    it can vouch for), and every value's ciphertext to re-encrypt. For a rotation campaign
    (`campaign`, a due `RotationItem`) each row's `kem_algs` is already the campaign's, so a
    holder with no allowed key fails its wrap and is left out — never downgraded — and the
    item is marked as being rotated by this box."""
    out = {"leave_out": list(vault.keeper_rotate or []), "path": path,
           "wraps": [w for w in state["wraps"] if w["kv"] == state["kv"] and w["kind"] != "recovery"],
           "values": state.get("values") or {}}
    if campaign is not None:
        out.update(campaign=str(campaign.campaign_id), entry=str(campaign.pk), reason=campaign.campaign.reason,
                   required=campaign.required, report_path=f"/api/harness/runners/{runner.pk}/vault-keeper/"
                                                           f"rotation-entries/{campaign.pk}/report" if runner else "")
        if runner is not None:
            rotation_campaigns.claim(campaign.pk, f"keeper:{runner.name}")
    return out


def _held_workspace(runner) -> list[VaultKeyWrap]:
    """This box's device wraps at each workspace vault's current kv — only while it
    may hold that key now (`workspace_vaults.device_may_hold`) and its person is an
    owner or admin of the vault."""
    current = [w for w in (VaultKeyWrap.objects
                           .filter(kind="device", device_key__runner=runner,
                                   device_key__status=RunnerDeviceKey.ACTIVE, vault__kv__gt=0)
                           .select_related("vault", "device_key__runner"))
               if w.kv == w.vault.kv]
    # Every vault's members, attachments and agents, and one read of the fleet for all of
    # them (inside the route's `read_once`): one vault at a time each re-read all of it.
    workspace_vaults.prime_facts([w.vault for w in current])
    return [w for w in current
            if workspace_vaults.device_may_hold(w.vault, w.device_key)
            and vault_members.device_works_for_an_admin(w.vault, w.device_key)]


def grant_workspace(runner, vault_id, *, kv: int, wraps: list) -> int:
    """`grant`, for a workspace vault this box holds the current key of."""
    v = Vault.objects.filter(pk=vault_id, kind=Vault.WORKSPACE).first()
    if v is None or not any(w.vault_id == v.pk for w in _held_workspace(runner)):
        raise zk.ZkError(403, "zk_not_a_holder", "this runner holds no copy of that vault's current key")
    pending = {(t["kind"], t["target"]) for t in workspace_vaults.pending_targets(v)}
    for i, item in enumerate(wraps):
        if (item.kind, str(item.target)) not in pending:
            raise zk.ZkError(409, "zk_not_pending",
                             f"wraps[{i}]: {item.kind} {item.target} is not waiting for a copy — a "
                             "keeper only adds copies, never replaces one")
    n = workspace_vaults.add_wraps(v, kv=kv, wraps=wraps, user=runner.owner, only_new=True)
    _announce(v, wraps, runner)
    return n


def grant(runner, slug: str, *, kv: int, wraps: list) -> int:
    """Store a keeper's wraps for `slug`. Refused unless this box holds the current
    vault key and every target is pending (eligible, with no copy yet)."""
    agent = Agent.objects.filter(slug=slug).first()
    if agent is None or not any(w.agent_id == agent.pk for w in _held(runner)):
        raise zk.ZkError(403, "zk_not_a_holder",
                         f"this runner holds no copy of {slug}'s current vault key")
    pending = {(t["kind"], t["target"]) for t in zk.pending_targets(agent)}
    for i, item in enumerate(wraps):
        if (item.kind, str(item.target)) not in pending:
            raise zk.ZkError(409, "zk_not_pending",
                             f"wraps[{i}]: {item.kind} {item.target} is not waiting for a copy — a "
                             "keeper only adds copies, never replaces one")
    n = zk.add_wraps(agent, kv=kv, wraps=wraps, user=runner.owner, only_new=True)
    _announce(vault_members.vault_for_agent(agent), wraps, runner)
    return n


# ---- a keeper's rotation ---------------------------------------------------------------------

def rotate(runner, vault: Vault, *, new_kv: int, wraps: list, values: list, pins: str) -> None:
    """A keeper gives a vault marked for rotation (`Vault.keeper_rotate`: a fleet's approval
    was withdrawn) a fresh key: its copies (only to holders the box vouches for itself;
    anyone it leaves out shows as pending), every value re-encrypted, and the vault's
    record carried to the new key (with the withdrawn charters revoked inside it). Only a
    box that holds the current key may (403), and only while the mark is set (409)."""
    held = ({w.agent_id for w in _held(runner)} if vault.kind == Vault.AGENT
            else {w.vault_id for w in _held_workspace(runner)})
    if (vault.agent_id if vault.kind == Vault.AGENT else vault.pk) not in held:
        raise zk.ZkError(403, "zk_not_a_holder", "this runner holds no copy of that vault's current key")
    vault = Vault.objects.select_related("agent").get(pk=vault.pk)
    if not vault.keeper_rotate and not rotation_campaigns.is_due(rotation_campaigns.live_item(vault=vault)):
        raise zk.ZkError(409, "zk_no_rotation_due", "this vault is not waiting for a keeper to rotate it")
    if pins:
        zk.check_value_zk(pins, PINS_NAME)
    with transaction.atomic():
        by = f"keeper:{runner.name}"
        if vault.kind == Vault.AGENT:
            zk.rotate(vault.agent, new_kv=new_kv, wraps=wraps, values=values, user=runner.owner, keeper=True,
                      executed_by=by)
        else:
            workspace_vaults.rotate(vault, new_kv=new_kv, wraps=wraps, values=values, user=runner.owner,
                                    keeper=True, executed_by=by)
        v = Vault.objects.select_for_update(of=("self",)).get(pk=vault.pk)
        v.keeper_pins_zk, v.keeper_pins_kv = (pins, new_kv) if pins else ("", 0)
        v.keeper_pins_version += 1
        v.keeper_rotate = []
        v.save(update_fields=["keeper_pins_zk", "keeper_pins_kv", "keeper_pins_version", "keeper_rotate"])
    keeper_doorbell.ring(vault=v)


# ---- the keepers' record ---------------------------------------------------------------------

PINS_NAME = "~keeper-pins"


def pins_of(vault: Vault | None) -> dict:
    """What a keeper needs to read the record: its ciphertext, the kv it was made
    under, and the version to write back against."""
    if vault is None:
        return {"value": "", "kv": 0, "version": 0}
    return {"value": vault.keeper_pins_zk, "kv": vault.keeper_pins_kv, "version": vault.keeper_pins_version}


def _current_kv(vault: Vault) -> int:
    return vault.agent.zk_kv if vault.kind == Vault.AGENT else vault.kv


#: The first canopy whose keeper reads a signed record (v2) as one and never writes over it.
#: An earlier keeper reads a signed record as an empty v1 one and writes v1 back over it, so
#: every keeper then refuses the vault's record until an owner or admin signs it again.
SIGNED_RECORD_KEEPER = (0, 2, 976)


def keeper_too_old(client: str) -> str:
    """Why a keeper record write from ``client`` (the X-Canopy-Client header, e.g.
    ``canopy-cli/0.2.961``) is refused, or "" when it is not. A client that names no canopy
    version is let through: only a canopy keeper writes the record, and every canopy
    that has one sends its version."""
    tool, _, version = (client or "").strip().partition("/")
    if tool != "canopy-cli":
        return ""
    try:
        parts = tuple(int(p) for p in version.split(".")[:3])
    except ValueError:
        return ""
    if parts >= SIGNED_RECORD_KEEPER:
        return ""
    want = ".".join(str(p) for p in SIGNED_RECORD_KEEPER)
    return (f"this keeper runs canopy {version}, which does not know the signed vault record and "
            f"would replace it: update canopy to {want} or later on this machine")


def put_pins(runner, vault: Vault, *, kv: int, expected_version: int, value: str, client: str = "") -> dict:
    """Store a keeper's new record. Only a box that holds the vault's current key may,
    at that kv, and only over the version it read (409 `keeper_pins_stale` otherwise:
    read again, merge, retry), and only from a canopy that knows the signed record
    (409 `keeper_too_old`)."""
    why = keeper_too_old(client)
    if why:
        raise zk.ZkError(409, "keeper_too_old", why)
    held = ({w.agent_id for w in _held(runner)} if vault.kind == Vault.AGENT
            else {w.vault_id for w in _held_workspace(runner)})
    if (vault.agent_id if vault.kind == Vault.AGENT else vault.pk) not in held:
        raise zk.ZkError(403, "zk_not_a_holder", "this runner holds no copy of that vault's current key")
    return store_pins(vault, kv=kv, expected_version=expected_version, value=value)


def store_pins(vault: Vault, *, kv: int, expected_version: int, value: str) -> dict:
    """Store a new record at the vault's current kv, over the version the writer read.
    A keeper writes it (`put_pins`), and so does an owner's or admin's browser when it
    grants someone: that grant is the confirmation of the key it granted to."""
    zk.check_value_zk(value, PINS_NAME)
    with transaction.atomic():
        v = Vault.objects.select_for_update(of=("self",)).select_related("agent").get(pk=vault.pk)
        item = rotation_campaigns.live_item(vault=v)
        if item is not None and item.required:
            raise zk.ZkError(409, "vault_rotation_required",
                             f"the vault's key must be rotated first (rotation campaign: {item.campaign.reason})")
        if kv != _current_kv(v):
            raise zk.ZkError(409, "zk_kv_mismatch", f"the vault key is at kv {_current_kv(v)}, not {kv}")
        if expected_version != v.keeper_pins_version:
            raise zk.ZkError(409, "keeper_pins_stale",
                             f"the record is at version {v.keeper_pins_version}, not {expected_version}: "
                             "read it again and merge")
        v.keeper_pins_zk, v.keeper_pins_kv = value, kv
        v.keeper_pins_version += 1
        v.save(update_fields=["keeper_pins_zk", "keeper_pins_kv", "keeper_pins_version"])
        keeper_doorbell.ring(vault=v)
    return pins_of(v)


# ---- announcing a keeper's grant -------------------------------------------------------------

def _announce(vault: Vault | None, wraps: list, runner) -> None:
    """Email the vault's owners and admins who a keeper just gave the key to. Never raises:
    the copies are stored either way."""
    try:
        people = [str(w.target) for w in wraps if w.kind == "member"]
        if vault is None or not people:
            return
        users = {str(u.pk): u for u in get_user_model().objects.filter(pk__in=people)}
        names = ", ".join(users[p].email for p in people if p in users)
        admins = [m.user for m in vault_members.members(vault).values()
                    if vault_members.is_admin(m.role) and str(m.user.pk) not in people]
        to = sorted({getattr(u, "email", "") for u in admins} - {""})
        if not to:
            return
        what = vault.agent.slug if vault.kind == Vault.AGENT else f"the {vault.name} vault"
        subject = f"Canopy vault · {names} now has {what}'s key"
        body = (f"The keeper on {runner.name} gave {names} a copy of {what}'s vault key, because "
                f"they are now a member of the vault.\n\nIf that is not right, remove them from the "
                f"vault and change its key.\n\nYou are getting this because you are an owner or admin "
                f"of {what}'s vault.\n")
        send_mail(subject, body, None, to, fail_silently=True)
    except Exception:  # noqa: BLE001 — a failed notice must not fail the grant
        logger.exception("vault keeper: announcing a grant failed")



# ---- a keeper reporting on a campaign's rotation -------------------------------------------

def report_rotation(runner, item_id, *, ok: bool, detail: str) -> None:
    """A keeper that was handed a campaign's rotation (`_rotation`) says it could not do it
    (`ok` False: the item shows `failed` with why, and is offered again) — or that it is
    leaving it (`ok` True with nothing done changes nothing: the rotation itself is the
    report of success). Only for an item this box was handed (403 otherwise)."""
    item = RotationItem.objects.filter(pk=item_id).select_related("vault").first()
    if item is None or item.claimed_by != f"keeper:{runner.name}":
        raise zk.ZkError(403, "zk_not_a_holder", "this runner was not handed that rotation")
    if not ok:
        rotation_campaigns.report_failure(item.pk, f"keeper:{runner.name}", detail or "no reason given")
