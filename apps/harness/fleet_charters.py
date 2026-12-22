"""Fleet charters: one approval lets a fleet open every vault of an organisation
(`FleetCharter`).

A fleet's machines share one ECDH key, held in AWS KMS, that only the fleet's role can
use. Before a charter, each agent's vault was given to the fleet by a person, one agent
at a time. A charter is one statement instead, signed in the browser by an admin of the
organisation's root workspace after they compare the key's fingerprint:

    canopy-vault/v1/charter|<tree root>|<fleet id>|<ECDH jkt>|<aws account>|<role arn>|<owner>|scope=tree|<issued at>

The fleet's RSA-4096 key (`fleet_rsa`) is approved by a second signature on the same
charter, made with it or later (`sign_rsa`):

    canopy-vault/v3/charter|<tree root>|<fleet id>|<ECDH jkt>|rsa-oaep-4096|<RSA kid>|es256|<the charter's own signature>

It names the charter's signature, so it cannot be carried to another charter and ends when
that one does; the charter itself is unchanged, so what already holds it (a vault's record,
a connection's statement, a box's AWS broker) goes on reading it. A keeper wraps RSA to the
fleet's machines, and a browser seals RSA to them, on this signature.

The fingerprint (`fingerprint`) is what `fleet.sh up` prints from KMS under the operator's
own AWS login, and what the fleet's page shows, so a person compares the key the fleet
really has with the one they sign for; canopy-web, which serves the page, cannot swap
it unnoticed by someone who compares.

What a charter does: the approving browser writes it into the signed record of every
vault of the organisation it can open (the vault's own, under its key: `vault/record.ts`),
and a keeper (`canopy vault zk keep`) wraps the vault's key to a waiting machine of the
fleet only when a charter IN THAT VAULT'S RECORD names the machine's exact ECDH key and was
signed by an owner or admin the record names. The keeper verifies both signatures itself;
canopy-web's check here only refuses junk, and the copy kept here is for the page and for
withdrawing. So every agent of the organisation reaches the fleet with nobody asked again,
and canopy-web can neither forge a charter nor carry one to a vault it was not written to.

A charter ends when its signer or the fleet's owner withdraws it, or the fleet (or its
place serving the tree) is retired. Keepers then stop granting on it (`withdrawn_sigs`),
and every vault of the tree the fleet holds a copy of is marked for rotation
(`Vault.keeper_rotate`): the next keeper pass gives it a fresh key without the fleet's
machines and marks the charter revoked inside the record, so it cannot come back.

A charter may also be signed into a connection's grant statement (`charters`,
docs/architecture/vault-connections-sealing.md). Ending one tells whoever registered with
`on_ended` (the connections app, which canopy-web's core never imports), which takes the
fleet's machines out of every connection that carried it.
"""
from __future__ import annotations

import datetime as dt

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.common import crypto_registry
from apps.workspaces import permissions as perms

from . import device_keys, machine_names
from .models import FleetCharter, RunnerFleet, RunnerFleetTree

#: Why a charter is replaced when its signer signs again: the same approval, so not an end.
SIGNED_AGAIN = "signed again"

#: How far a signed `issued_at` may be from now when it is stored (clock skew, a slow touch).
ISSUED_SKEW = dt.timedelta(minutes=15)


_ended_listeners: list = []


def on_ended(fn) -> None:
    """Call `fn(sigs)` with the signatures of charters that just ended (withdrawn, or their fleet
    or tree retired). A later app registers itself; this module never imports it."""
    if fn not in _ended_listeners:
        _ended_listeners.append(fn)


def _ended(sigs) -> None:
    sigs = sorted({s for s in sigs if s})
    if sigs:
        for fn in list(_ended_listeners):
            transaction.on_commit(lambda fn=fn: fn(sigs))


class CharterRefused(ValueError):
    """A charter that cannot be stored or withdrawn as asked; the message says why."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def msg(*, tree_root: str, fleet_id, ecdh_jkt: str, aws_account: str, role_arn: str, owner: str,
        issued_at: str) -> str:
    """The statement a charter signs (also built by the browser and by every keeper)."""
    return (f"canopy-vault/v1/charter|{tree_root}|{fleet_id}|{ecdh_jkt}|{aws_account}|{role_arn}|{owner}"
            f"|scope=tree|{issued_at}")


def msg_of(c: FleetCharter) -> str:
    return msg(tree_root=c.tree_root, fleet_id=c.fleet_id, ecdh_jkt=c.ecdh_jkt, aws_account=c.aws_account,
               role_arn=c.role_arn, owner=c.owner_email, issued_at=c.issued_at)


def rsa_msg(*, tree_root: str, fleet_id, ecdh_jkt: str, rsa_kid: str, sig: str) -> str:
    """The second statement of a charter: the fleet's RSA key, bound to the charter by its
    signature `sig` (canopy CLI `vault_zk.charter_rsa_msg`, browser `vault/charterRsa.ts`)."""
    return (f"canopy-vault/v3/charter|{tree_root}|{fleet_id}|{ecdh_jkt}|{crypto_registry.RSA_OAEP_4096}|{rsa_kid}"
            f"|{crypto_registry.ES256}|{sig}")


def _rsa_offer(holder) -> dict:
    """The holder's RSA key, once a person approved it for the fleet's machines; blank otherwise."""
    from . import fleet_rsa  # noqa: PLC0415 — fleet_rsa imports this module

    if not fleet_rsa.approved(holder):
        return {"rsa_kid": "", "rsa_fingerprint": "", "rsa_public_jwk": None}
    return {"rsa_kid": fleet_rsa.kid_of(holder), "rsa_fingerprint": fleet_rsa.fingerprint(holder),
            "rsa_public_jwk": dict(holder.rsa_public_jwk)}


def fingerprint(jkt: str) -> str:
    """A key's thumbprint as a person compares it: 8 groups of four, upper case — the
    browser's `fingerprint` (vault/zk.ts) and `fleet.sh`'s, character for character."""
    flat = "".join(ch for ch in jkt if ch.isalnum()).upper()[:32]
    return " ".join(flat[i:i + 4] for i in range(0, len(flat), 4))


def aws_account_of(role_arn: str) -> str:
    """`arn:aws:iam::<account>:role/…` → the account, or "" for anything else."""
    parts = (role_arn or "").split(":")
    return parts[4] if len(parts) > 5 and parts[0] == "arn" else ""


def _holders(fleet: RunnerFleet) -> list:
    from .fleets import _holders as holders  # noqa: PLC0415 — fleets imports this module

    return holders(fleet)


def tree_root_of(holder) -> str:
    from .fleets import tree_root  # noqa: PLC0415 — as above

    return tree_root(holder.workspace_id)


def _key_jkt(holder) -> str:
    return device_keys.thumbprint(holder.ecdh_public_jwk) if holder.ecdh_public_jwk else ""


def may_sign(user, tree_root: str) -> bool:
    """An admin (`runners.route`) of the organisation's root workspace, a person, with a
    vault key of their own: who decides which machines may open the organisation's vaults."""
    from apps.passkeys.models import UserVaultKeyset  # noqa: PLC0415 — passkeys imports harness

    return (user.is_active and getattr(user, "agent_identity", None) is None
            and perms.can(user, tree_root, perms.RUNNERS_ROUTE)
            and UserVaultKeyset.objects.filter(user=user).exists())


def offer(holder, *, now: dt.datetime | None = None) -> dict:
    """The fields a person signs for `holder` (the fleet's own tree, or a `RunnerFleetTree`),
    with `issued_at` set to now."""
    fleet = holder if isinstance(holder, RunnerFleet) else holder.fleet
    jkt = _key_jkt(holder)
    issued = (now or timezone.now()).astimezone(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    fields = {"tree_root": tree_root_of(holder), "fleet_id": str(fleet.pk), "ecdh_jkt": jkt,
              "aws_account": aws_account_of(fleet.role_arn), "role_arn": fleet.role_arn,
              "owner": getattr(fleet.owner, "email", "") or "", "issued_at": issued}
    return {**fields, "statement": msg(**fields), "fingerprint": fingerprint(jkt),
            "ecdh_public_jwk": dict(holder.ecdh_public_jwk or {}), **_rsa_offer(holder)}


def live(qs=None):
    qs = FleetCharter.objects.all() if qs is None else qs
    return qs.filter(withdrawn_at__isnull=True, fleet__status=RunnerFleet.ACTIVE).exclude(
        fleet_tree__status=RunnerFleetTree.RETIRED)


def of_holder(holder):
    """The live charters of `holder`'s key."""
    if isinstance(holder, RunnerFleet):
        return live(holder.charters.filter(fleet_tree__isnull=True))
    return live(holder.charters.all())


def sign(holder, user, *, issued_at: str, by_jkt: str, sig: str, now: dt.datetime | None = None) -> FleetCharter:
    """Store `user`'s charter for `holder`, signed in their browser with their own vault key.
    One live charter per key, tree and signer: signing again replaces the old one."""
    from apps.agents.credentials import keeper_doorbell, zk_endorse  # noqa: PLC0415 — agents imports harness
    from apps.passkeys.models import UserVaultKeyset  # noqa: PLC0415 — as above

    fleet = holder if isinstance(holder, RunnerFleet) else holder.fleet
    if fleet.status != RunnerFleet.ACTIVE or getattr(holder, "status", "active") != "active":
        raise CharterRefused(409, "only an approved, active fleet can be chartered")
    if not holder.ecdh_public_jwk:
        raise CharterRefused(409, "this fleet has no ECDH key to charter")
    root = tree_root_of(holder)
    if not may_sign(user, root):
        raise CharterRefused(403, f"approving a fleet for {root} needs an admin of {root} with a vault key")
    try:
        when = dt.datetime.fromisoformat(issued_at.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise CharterRefused(422, "issued_at is not a time") from None
    if when.tzinfo is None or abs((now or timezone.now()) - when) > ISSUED_SKEW:
        raise CharterRefused(422, "issued_at is not now: sign the statement the page just showed")
    ks = UserVaultKeyset.objects.filter(user=user).first()
    my_jkt = device_keys.thumbprint(ks.public_jwk)
    if by_jkt != my_jkt:
        raise CharterRefused(422, "sign with your own vault key")
    o = offer(holder)
    fields = {k: o[k] for k in ("tree_root", "fleet_id", "ecdh_jkt", "aws_account", "role_arn", "owner")}
    if not zk_endorse.verify_p1363(msg(**fields, issued_at=issued_at).encode(), sig, ks.public_jwk):
        raise CharterRefused(422, "the signature does not verify")
    tree = None if isinstance(holder, RunnerFleet) else holder
    with transaction.atomic():
        FleetCharter.objects.filter(ecdh_jkt=fields["ecdh_jkt"], tree_root=root, signer=user,
                                    withdrawn_at__isnull=True).update(
            withdrawn_at=timezone.now(), withdrawn_by=user, withdrawn_why=SIGNED_AGAIN)
        try:
            c = FleetCharter.objects.create(
                fleet=fleet, fleet_tree=tree, tree_root=root, ecdh_jkt=fields["ecdh_jkt"],
                aws_account=fields["aws_account"], role_arn=fields["role_arn"], owner_email=fields["owner"],
                issued_at=issued_at, signer=user, signer_jkt=my_jkt, sig=sig)
        except IntegrityError:  # two signs at once: the other one stands
            raise CharterRefused(409, "you just approved this fleet") from None
        keeper_doorbell.ring()
    return c


def check_rsa(holder, user, *, rsa_kid: str, by_jkt: str, sig: str) -> FleetCharter:
    """`user`'s live charter for `holder`, when `sig` is their approval of the fleet's RSA key on
    it; `CharterRefused` otherwise. Changes nothing."""
    from apps.agents.credentials import zk_endorse  # noqa: PLC0415 — agents imports harness
    from apps.passkeys.models import UserVaultKeyset  # noqa: PLC0415 — as above

    root = tree_root_of(holder)
    if not may_sign(user, root):
        raise CharterRefused(403, f"approving a fleet for {root} needs an admin of {root} with a vault key")
    o = _rsa_offer(holder)
    if not rsa_kid or rsa_kid != o["rsa_kid"]:
        raise CharterRefused(409, "that is not this fleet's RSA key now: reload the page and compare it again")
    c = of_holder(holder).filter(signer=user, ecdh_jkt=_key_jkt(holder)).first()
    if c is None:
        raise CharterRefused(409, "approve the fleet first: its RSA key is added to your approval")
    ks = UserVaultKeyset.objects.filter(user=user).first()
    my_jkt = device_keys.thumbprint(ks.public_jwk)
    if by_jkt != my_jkt or c.signer_jkt != my_jkt:
        raise CharterRefused(422, "sign with the vault key your approval was signed with; if you replaced it, "
                                  "withdraw the approval and approve the fleet again")
    statement = rsa_msg(tree_root=c.tree_root, fleet_id=c.fleet_id, ecdh_jkt=c.ecdh_jkt, rsa_kid=rsa_kid, sig=c.sig)
    if not zk_endorse.verify_p1363(statement.encode(), sig, ks.public_jwk):
        raise CharterRefused(422, "the signature does not verify")
    return c


def sign_rsa(holder, user, *, rsa_kid: str, by_jkt: str, sig: str) -> FleetCharter:
    """Add `user`'s approval of the fleet's RSA key to their live charter for `holder`. The
    charter's own signature stays, so nothing that holds it loses the fleet's machines."""
    from apps.agents.credentials import keeper_doorbell  # noqa: PLC0415 — agents imports harness

    c = check_rsa(holder, user, rsa_kid=rsa_kid, by_jkt=by_jkt, sig=sig)
    with transaction.atomic():
        if not FleetCharter.objects.filter(pk=c.pk, withdrawn_at__isnull=True).update(rsa_kid=rsa_kid, rsa_sig=sig):
            raise CharterRefused(409, "that approval was just withdrawn")
        keeper_doorbell.ring()
    c.rsa_kid, c.rsa_sig = rsa_kid, sig
    return c


def withdraw(c: FleetCharter, *, by=None, why: str = "") -> None:
    if c.withdrawn_at is None:
        n = FleetCharter.objects.filter(pk=c.pk, withdrawn_at__isnull=True).update(
            withdrawn_at=timezone.now(), withdrawn_by=by, withdrawn_why=why[:200])
        if n:
            rotate_away(c.tree_root, c.ecdh_jkt)
            _ended([c.sig])


def withdraw_all(*, fleet: RunnerFleet | None = None, tree: RunnerFleetTree | None = None, by=None,
                 why: str = "") -> int:
    """End every live charter of a retired fleet (all its trees) or a retired tree."""
    qs = FleetCharter.objects.filter(withdrawn_at__isnull=True)
    qs = qs.filter(fleet=fleet) if fleet is not None else qs.filter(fleet_tree=tree)
    ending = set(qs.values_list("tree_root", "ecdh_jkt"))
    sigs = list(qs.values_list("sig", flat=True))
    n = qs.update(withdrawn_at=timezone.now(), withdrawn_by=by, withdrawn_why=why[:200])
    for root, jkt in ending:
        rotate_away(root, jkt)
    _ended(sigs)
    return n


def withdrawn_sigs(tree_root: str) -> list[str]:
    """The signatures of every charter for `tree_root` that was withdrawn, or whose fleet
    or tree was retired: a keeper counts none of them, even one still in a vault's record."""
    ended = (FleetCharter.objects.filter(tree_root=tree_root)
             .exclude(pk__in=live(FleetCharter.objects.filter(tree_root=tree_root)).values("pk"))
             .exclude(withdrawn_why=SIGNED_AGAIN))
    return sorted(set(ended.values_list("sig", flat=True)))


def rotate_away(root: str, ecdh_jkt: str) -> int:
    """Mark every vault of the tree whose CURRENT key a machine with `ecdh_jkt` holds for a
    keeper rotation that leaves that key out (`Vault.keeper_rotate`). Returns how many."""
    from apps.agents.credentials import keeper_doorbell, vault_members  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import AgentVaultWrap, Vault, VaultKeyWrap  # noqa: PLC0415 — as above
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — workspaces imports harness

    vaults = []
    for w in (AgentVaultWrap.objects.filter(kind="device", device_key__ecdh_jkt=ecdh_jkt)
              .select_related("agent")):
        if w.kv == w.agent.zk_kv and w.agent.workspace_id:
            vaults.append((w.agent.workspace_id, lambda a=w.agent: vault_members.vault_for_agent(a)))
    for w in (VaultKeyWrap.objects.filter(kind="device", device_key__ecdh_jkt=ecdh_jkt, vault__kind=Vault.WORKSPACE)
              .select_related("vault")):
        if w.kv == w.vault.kv:
            vaults.append((w.vault.workspace_id, lambda v=w.vault: v))
    roots = wsvc.tree_roots({ws for ws, _ in vaults}) if vaults else {}
    marked = 0
    for ws, get in vaults:
        if roots.get(ws, ws) != root:
            continue
        v = get()
        if v is None:
            continue
        with transaction.atomic():
            v = Vault.objects.select_for_update().get(pk=v.pk)
            if ecdh_jkt not in (v.keeper_rotate or []):
                v.keeper_rotate = [*(v.keeper_rotate or []), ecdh_jkt]
                v.save(update_fields=["keeper_rotate"])
                marked += 1
    if marked:
        keeper_doorbell.ring()
    return marked


def may_withdraw(c: FleetCharter, user) -> bool:
    return user.pk in (c.signer_id, c.fleet.owner_id) or (
        user.is_active and perms.can(user, c.tree_root, perms.RUNNERS_ROUTE))


def covering(tree_root: str, jkts) -> list[FleetCharter]:
    """The live charters for `tree_root` naming any of the ECDH keys `jkts`."""
    jkts = {j for j in jkts if j}
    if not jkts:
        return []
    return list(live().filter(tree_root=tree_root, ecdh_jkt__in=jkts).select_related("signer"))


def mine_for_record(user, root: str) -> list[dict]:
    """`user`'s live charters for `root`, in the shape a vault's signed record holds them."""
    return [{"tree_root": c.tree_root, "fleet_id": str(c.fleet_id), "ecdh_jkt": c.ecdh_jkt,
             "aws_account": c.aws_account, "role_arn": c.role_arn, "owner": c.owner_email,
             "issued_at": c.issued_at, "scope": "tree", "sig": c.sig, "by": str(c.signer_id),
             "by_email": "", "by_jkt": c.signer_jkt, "rsa_kid": c.rsa_kid, "rsa_sig": c.rsa_sig}
            for c in live(FleetCharter.objects.filter(tree_root=root, signer=user)).order_by("created_at")]


def vaults_for(user, root: str) -> list[dict]:
    """Every vault of the tree `root` with a key: kind, name, the person's role in it, and
    whether they hold a copy of its current key (so their browser can write the charter
    into its record)."""
    from apps.agents.credentials import vault_members  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import Agent, AgentVaultWrap, Vault, VaultKeyWrap  # noqa: PLC0415 — as above
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — workspaces imports harness

    agents = list(Agent.objects.filter(zk_kv__gt=0, workspace_id__isnull=False))
    spaces = list(Vault.objects.filter(kind=Vault.WORKSPACE, kv__gt=0))
    roots = wsvc.tree_roots({a.workspace_id for a in agents} | {v.workspace_id for v in spaces})
    agents = [a for a in agents if roots.get(a.workspace_id, a.workspace_id) == root]
    spaces = [v for v in spaces if roots.get(v.workspace_id, v.workspace_id) == root]
    held_a = set(AgentVaultWrap.objects.filter(kind="member", user=user, agent__in=agents)
                 .values_list("agent_id", "kv"))
    held_v = set(VaultKeyWrap.objects.filter(kind="member", user=user, vault__in=spaces)
                 .values_list("vault_id", "kv"))
    out = []
    with vault_members.read_once():
        for a in sorted(agents, key=lambda a: a.slug):
            out.append({"kind": "agent", "slug": a.slug, "vault_id": "", "name": a.slug,
                        "role": vault_members.role_of(vault_members.vault_for_agent(a), user) or "",
                        "held": (a.pk, a.zk_kv) in held_a, "workspace": a.workspace_id})
        for v in sorted(spaces, key=lambda v: v.name):
            out.append({"kind": "workspace", "slug": "", "vault_id": str(v.pk), "name": v.name,
                        "role": vault_members.role_of(v, user) or "", "held": (v.pk, v.kv) in held_v,
                        "workspace": v.workspace_id or ""})
    return out


def signer_jwk(c: FleetCharter) -> dict | None:
    """The signer's vault key, while it is still the one that signed `c`."""
    from apps.passkeys.models import UserVaultKeyset  # noqa: PLC0415 — passkeys imports harness

    ks = UserVaultKeyset.objects.filter(user_id=c.signer_id).first()
    if ks is None or not ks.public_jwk or device_keys.thumbprint(ks.public_jwk) != c.signer_jkt:
        return None
    return {k: ks.public_jwk[k] for k in ("kty", "crv", "x", "y")}


def out(c: FleetCharter) -> dict:
    return {"id": str(c.pk), "tree_root": c.tree_root, "ecdh_jkt": c.ecdh_jkt, "fingerprint": fingerprint(c.ecdh_jkt),
            "by_email": c.signer.email, "issued_at": c.issued_at, "created_at": c.created_at,
            "by_jkt": c.signer_jkt, "sig": c.sig, "rsa_kid": c.rsa_kid, "rsa_sig": c.rsa_sig,
            "fleet_id": str(c.fleet_id), "aws_account": c.aws_account, "role_arn": c.role_arn,
            "owner": c.owner_email, "rsa_vouch_kid": c.rsa_vouch_kid, "rsa_vouch": c.rsa_vouch,
            "signer_key_current": signer_jwk(c) is not None}


def holder_for(fleet: RunnerFleet, tree_id) -> object | None:
    """The fleet itself (`tree_id` None) or one of its trees, or None."""
    if tree_id is None:
        return fleet
    return RunnerFleetTree.objects.filter(pk=tree_id, fleet=fleet).select_related("fleet__owner").first()


def offers_for(fleet: RunnerFleet, user) -> list[dict]:
    """For each tree the fleet serves (its own, then each approved other): what the
    caller would sign, who already did, and whether they may."""
    rows = []
    for holder in _holders(fleet):
        if getattr(holder, "status", RunnerFleet.ACTIVE) != "active" or not holder.ecdh_public_jwk:
            continue
        o = offer(holder)
        live_rows = list(of_holder(holder).select_related("signer"))
        rows.append({**o, "tree": None if isinstance(holder, RunnerFleet) else str(holder.pk),
                     "fleet_name": machine_names.holder_name(holder), "can_sign": may_sign(user, o["tree_root"]),
                     "mine": next((out(c) for c in live_rows if c.signer_id == user.pk), None),
                     "charters": [out(c) for c in live_rows]})
    return rows
