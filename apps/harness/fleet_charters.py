"""Fleet charters: one approval lets a fleet open every vault of an organisation
(`FleetCharter`).

A fleet's machines share one ECDH key, held in AWS KMS, that only the fleet's role can
use. Before a charter, each agent's vault was given to the fleet by a person, one agent
at a time. A charter is one statement instead, signed in the browser by an admin of the
organisation's root workspace after they compare the key's fingerprint:

    canopy-vault/v1/charter|<tree root>|<fleet id>|<ECDH jkt>|<aws account>|<role arn>|<owner>|scope=tree|<issued at>

The fingerprint (`fingerprint`) is what `fleet.sh up` prints from KMS under the operator's
own AWS login, and what the fleet's page shows, so a person compares the key the fleet
really has with the one they sign for; canopy-web, which serves the page, cannot swap
it unnoticed by someone who compares.

What a charter does: a keeper (`canopy vault zk keep`) that holds the key of a vault in
the tree wraps it to a waiting machine of the fleet when a charter names that machine's
exact ECDH key and its signer is trusted FOR THAT VAULT (in the vault's encrypted record,
or the keeper's own pins). The keeper verifies the signature itself; canopy-web's check
here only refuses junk. So every agent of the organisation, those made later included,
reaches the fleet with nobody asked, and canopy-web can neither forge a charter nor use
one for a vault whose people never trusted its signer.

A charter ends when its signer or the fleet's owner withdraws it, or the fleet (or its
place serving the tree) is retired; keepers then stop granting on it. Copies already
given stay until the vault's key is next rotated.
"""
from __future__ import annotations

import datetime as dt

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.workspaces import permissions as perms

from . import device_keys
from .models import FleetCharter, RunnerFleet, RunnerFleetTree

#: How far a signed `issued_at` may be from now when it is stored (clock skew, a slow touch).
ISSUED_SKEW = dt.timedelta(minutes=15)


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
            "ecdh_public_jwk": dict(holder.ecdh_public_jwk or {})}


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
            withdrawn_at=timezone.now(), withdrawn_by=user, withdrawn_why="signed again")
        try:
            c = FleetCharter.objects.create(
                fleet=fleet, fleet_tree=tree, tree_root=root, ecdh_jkt=fields["ecdh_jkt"],
                aws_account=fields["aws_account"], role_arn=fields["role_arn"], owner_email=fields["owner"],
                issued_at=issued_at, signer=user, signer_jkt=my_jkt, sig=sig)
        except IntegrityError:  # two signs at once: the other one stands
            raise CharterRefused(409, "you just approved this fleet") from None
        keeper_doorbell.ring()
    return c


def withdraw(c: FleetCharter, *, by=None, why: str = "") -> None:
    if c.withdrawn_at is None:
        FleetCharter.objects.filter(pk=c.pk, withdrawn_at__isnull=True).update(
            withdrawn_at=timezone.now(), withdrawn_by=by, withdrawn_why=why[:200])


def withdraw_all(*, fleet: RunnerFleet | None = None, tree: RunnerFleetTree | None = None, by=None,
                 why: str = "") -> int:
    """End every live charter of a retired fleet (all its trees) or a retired tree."""
    qs = FleetCharter.objects.filter(withdrawn_at__isnull=True)
    qs = qs.filter(fleet=fleet) if fleet is not None else qs.filter(fleet_tree=tree)
    return qs.update(withdrawn_at=timezone.now(), withdrawn_by=by, withdrawn_why=why[:200])


def may_withdraw(c: FleetCharter, user) -> bool:
    return user.pk in (c.signer_id, c.fleet.owner_id) or (
        user.is_active and perms.can(user, c.tree_root, perms.RUNNERS_ROUTE))


def covering(tree_root: str, jkts) -> list[FleetCharter]:
    """The live charters for `tree_root` naming any of the ECDH keys `jkts`."""
    jkts = {j for j in jkts if j}
    if not jkts:
        return []
    return list(live().filter(tree_root=tree_root, ecdh_jkt__in=jkts).select_related("signer"))


def for_keeper(tree_root: str, pending: list) -> list[dict]:
    """What a keeper checks a waiting fleet machine against: each live charter of the
    vault's tree naming the ECDH key of a waiting device, with the signer's CURRENT vault
    key (the keeper refuses one whose key changed since it was signed)."""
    from apps.passkeys.models import UserVaultKeyset  # noqa: PLC0415 — passkeys imports harness

    jkts = set()
    for row in pending:
        if isinstance(row, dict) and row.get("kind") == "device":
            jkts.add(str(row.get("ecdh_jkt") or ""))
    rows = covering(tree_root, jkts)
    keys = {ks.user_id: ks.public_jwk for ks in UserVaultKeyset.objects.filter(user_id__in={c.signer_id for c in rows})}
    return [{"tree_root": c.tree_root, "fleet_id": str(c.fleet_id), "ecdh_jkt": c.ecdh_jkt,
             "aws_account": c.aws_account, "role_arn": c.role_arn, "owner": c.owner_email,
             "issued_at": c.issued_at, "scope": "tree", "sig": c.sig, "by": str(c.signer_id),
             "by_email": c.signer.email, "by_jkt": c.signer_jkt, "by_public_jwk": keys.get(c.signer_id)}
            for c in rows if c.signer_id in keys]


def out(c: FleetCharter) -> dict:
    return {"id": str(c.pk), "tree_root": c.tree_root, "ecdh_jkt": c.ecdh_jkt, "fingerprint": fingerprint(c.ecdh_jkt),
            "by_email": c.signer.email, "issued_at": c.issued_at, "created_at": c.created_at}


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
                     "fleet_name": fleet.name, "can_sign": may_sign(user, o["tree_root"]),
                     "mine": next((out(c) for c in live_rows if c.signer_id == user.pk), None),
                     "charters": [out(c) for c in live_rows]})
    return rows
