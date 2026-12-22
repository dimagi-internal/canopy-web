"""A fleet's RSA-4096 key (crypto agility, `docs/architecture/vault-crypto.md` § A machine's keys).

A fleet's machines share its KMS ECDH key; its `-ecdh` stack also makes a KMS `RSA_4096`
`ENCRYPT_DECRYPT` key beside it (and one per other tree, beside that tree's ECDH key), so
the wraps stored for the fleet can be RSA. canopy-web records the RSA key on the holder
(`RunnerFleet` for the fleet's own tree, `RunnerFleetTree` for another) and every member's
device key that carries the holder's ECDH key carries the holder's RSA key too, as its
`rsa_*` fields: `aws-kms` on a member's own instance key, `kms-broker` on a member runner's
key (its machine's broker decrypts with the tree's key for that runner only).

Approval follows the ECDH key's:

* An RSA key that comes with the fleet (`fleet.sh up` on a new fleet) or with a tree's offer
  is approved by that one approval (`approve_with`).
* One added to an approved holder (`add`, `fleet.sh up` after the stack made it) waits for
  one approval by the person who approved the holder's machines — the fleet's owner, or an
  admin of the tree's root — from a browser behind a passkey (`approve`). Meanwhile its
  members go on reading with their approved ECDH key, and each member's RSA key waits
  (`RunnerDeviceKey.rsa_waiting`), exactly as a machine adding an RSA key does.
* A holder without an RSA key (every fleet whose stack predates RSA keys) behaves exactly
  as before: its members' keys carry no RSA key, and nothing here changes them.

Approving it here lets the fleet's machines register it; it is canopy-web's word. What a
keeper and a browser believe is a person's signature: a keeper wraps RSA to a chartered
fleet's member only when the charter's second signature names that RSA key
(`fleet_charters.sign_rsa`), or a trusted person endorsed the key for that agent.
"""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from apps.common import crypto_registry
from apps.events import audit

from . import device_keys
from .fleet_charters import fingerprint as _fingerprint
from .models import RunnerDeviceKey

#: Where a member's RSA key lives, as `RunnerDeviceKey.rsa_store` says it.
STORE_KMS, STORE_BROKER = "aws-kms", "kms-broker"


class RsaRefused(ValueError):
    """An RSA key that cannot be recorded or approved as asked; the message says why."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def checked(jwk) -> dict:
    """A holder's RSA public key, exactly RSA-4096 with e = 65537, as `{kty, n, e}`."""
    try:
        crypto_registry.rsa_public(jwk)
    except crypto_registry.ShapeError as exc:
        raise RsaRefused(422, f"rsa_public_jwk: {exc}") from exc
    return {"kty": "RSA", "n": jwk["n"], "e": jwk["e"]}


def kid_of(holder) -> str:
    return crypto_registry.kid(holder.rsa_public_jwk) if holder.rsa_public_jwk else ""


def approved(holder) -> bool:
    return bool(holder.rsa_public_jwk) and holder.rsa_approved_at is not None


def waiting(holder) -> bool:
    """An RSA key added to an approved holder, waiting for its one approval."""
    return bool(holder.rsa_public_jwk) and holder.rsa_approved_at is None and holder.status == "active"


def offered(holder, jwk) -> None:
    """A pending holder's RSA key, as `fleet.sh up` sent it (or none): approved with the
    holder (`approve_with`). The caller saves."""
    holder.rsa_public_jwk = checked(jwk) if jwk else {}
    holder.rsa_approved_at, holder.rsa_approved_by = None, None


def approve_with(holder, user, now) -> list[str]:
    """The holder was just approved: its RSA key, if it came with it, is approved by that
    same approval. Returns the fields set (the caller saves them in its transaction)."""
    if not holder.rsa_public_jwk or holder.rsa_approved_at is not None:
        return []
    holder.rsa_approved_at, holder.rsa_approved_by = now, user
    return ["rsa_approved_at", "rsa_approved_by"]


def key_fields(holder, store: str) -> dict:
    """The `rsa_*` fields of a NEW member key carrying `holder`'s ECDH key: the holder's
    RSA key, approved when the holder's is; none when it has none."""
    if not holder.rsa_public_jwk:
        return {}
    ok = approved(holder)
    return {"rsa_public_jwk": dict(holder.rsa_public_jwk), "rsa_kid": kid_of(holder), "rsa_store": store,
            "rsa_approved_at": holder.rsa_approved_at if ok else None,
            "rsa_approved_by": holder.rsa_approved_by if ok else None}


def apply(holder, key: RunnerDeviceKey, store: str) -> bool:
    """Bring a live member key carrying `holder`'s ECDH key to the holder's RSA key: the
    same key and approval. A holder without one leaves the key as it is. A different RSA
    key on the member (an earlier one of the holder's) is replaced, and the wraps to it,
    which name its kid, are dropped (`zk.forget_device_wraps`). True when it changed."""
    from apps.agents.credentials import zk  # noqa: PLC0415 — agents imports harness, as in set_rsa

    if not holder.rsa_public_jwk or key.status == RunnerDeviceKey.REVOKED:
        return False
    want = key_fields(holder, store)
    have = {f: getattr(key, f) for f in want}
    if have == want or (have["rsa_kid"] == want["rsa_kid"] and have["rsa_approved_at"] is not None
                        and want["rsa_approved_at"] is None):
        # Already so — or approved on the key itself (a person approved this member's
        # "adding an RSA key" before the holder's was): a key is never un-approved here.
        return False
    with transaction.atomic():
        replaced = key.rsa_kid and key.rsa_kid != want["rsa_kid"]
        for f, v in want.items():
            setattr(key, f, v)
        key.save(update_fields=list(want))
        if replaced:
            zk.forget_device_wraps(key, only=(crypto_registry.RSA_OAEP_4096,))
    return True


def member_keys(holder, members):
    """The live keys of `members` (the holder's runners) carrying the holder's ECDH key,
    with the store their RSA key is in."""
    jkt = device_keys.thumbprint(holder.ecdh_public_jwk) if holder.ecdh_public_jwk else ""
    if not jkt:
        return []
    keys = (RunnerDeviceKey.objects.filter(runner__in=members, status=RunnerDeviceKey.ACTIVE, ecdh_jkt=jkt)
            .exclude(runner__status="retired"))
    return [(k, STORE_KMS if k.kind == RunnerDeviceKey.AWS_IAM else STORE_BROKER) for k in keys]


def propagate(holder, members) -> int:
    """`apply` to every live member key of the holder. Returns how many changed."""
    return sum(apply(holder, key, store) for key, store in member_keys(holder, members))


def add(holder, jwk, *, others, user) -> bool:
    """Record an RSA key for an approved (or pending) holder, as `fleet.sh up` read it from
    KMS. The same key again changes nothing; a new one waits for one approval (`approve`),
    and a pending holder's is approved with the holder. `others`: every RSA key the fleet
    ever used for another holder — a tree's key is never another tree's (as for ECDH keys,
    `fleets._keys_ever_used`). True when it changed."""
    if holder.status == "retired":
        raise RsaRefused(409, "a retired fleet or tree takes no new key")
    jwk = checked(jwk)
    kid = crypto_registry.kid(jwk)
    if kid == kid_of(holder):
        return False
    if kid in others:
        raise RsaRefused(422, "that RSA key is, or was, the fleet's or another tree's; each tree needs its own")
    before = "approved" if approved(holder) else ("waiting" if holder.rsa_public_jwk else "none")
    type(holder).objects.filter(pk=holder.pk).update(rsa_public_jwk=jwk, rsa_approved_at=None,
                                                     rsa_approved_by=None, updated_at=timezone.now())
    holder.rsa_public_jwk, holder.rsa_approved_at, holder.rsa_approved_by = jwk, None, None
    audit.note_change(scope=f"{_scope(holder)}/rsa", before=before, after="waiting")
    return True


def approve(holder, user) -> bool:
    """A person approved the holder's waiting RSA key (the route asked for a passkey and
    checked who). True when it was waiting."""
    if not holder.rsa_public_jwk:
        raise RsaRefused(409, "there is no RSA key to approve")
    if holder.rsa_approved_at is not None:
        return False
    now = timezone.now()
    type(holder).objects.filter(pk=holder.pk).update(rsa_approved_at=now, rsa_approved_by=user, updated_at=now)
    holder.rsa_approved_at, holder.rsa_approved_by = now, user
    audit.note_change(scope=f"{_scope(holder)}/rsa", before="waiting", after="approved")
    # A machine now vouches for the key to whoever approved the fleet (`fleet_vouches`).
    from apps.agents.credentials import keeper_doorbell  # noqa: PLC0415 — agents imports harness, as in apply

    keeper_doorbell.ring()
    return True


def _scope(holder) -> str:
    fleet = getattr(holder, "fleet", None) or holder
    tree = "" if fleet is holder else f"/{holder.workspace_id}"
    return f"runner-fleet:{fleet.name}{tree}"


def fingerprint(holder) -> str:
    """The RSA key's fingerprint as a person compares it with `fleet.sh`'s (from KMS)."""
    kid = kid_of(holder)
    return _fingerprint(kid) if kid else ""
