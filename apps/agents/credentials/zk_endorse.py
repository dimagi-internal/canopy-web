"""Endorsements — who vouches that a key may read an agent (zk-v1 §7).


A `zks1` value is sealed to public keys canopy-web names. A writer who trusts
that list is trusting the server, so a forged key row would read every value
sealed after it. An endorsement closes that: a person signs, in their browser
and with their own vault key, "this key may read this agent" when they wrap the
vault key to it. The writer's browser (or the CLI) seals only to recipients
endorsed by a key it already trusts — its own, or a person it pinned.

canopy-web verifies the signature here so junk is refused, but its check is not
what the design relies on: the WRITER's is. This module never signs anything.
"""
from __future__ import annotations

from django.db import transaction

from apps.common import crypto_registry
from apps.harness import device_keys
from apps.passkeys.models import UserVaultKeyset

from ..models import AgentVaultEndorsement
from . import keeper_doorbell, vault_members, zk
from .zk import ZkError, _shape

MAX_ENDORSEMENTS = 64


def endorse_msg(agent_id, kind: str, target: str, key_jkt: str) -> str:
    return f"canopy-vault/v1/endorse|{agent_id}|{kind}|{target}|{key_jkt}"


def verify_p1363(msg: bytes, sig: str, signer_jwk: dict) -> bool:
    """Is `sig` (b64u IEEE P1363 r||s, as WebCrypto signs) the signer's ECDSA
    P-256/SHA-256 signature over `msg`? Never raises. The registry's "es256"."""
    return crypto_registry.verify(crypto_registry.ES256, msg, sig, signer_jwk)


def endorse_msg_v3(agent_id, kind: str, target: str, key_alg: str, key_kid: str, sig_alg: str) -> str:
    """zk-v3 §7 (docs/vault/zk-v3/zk_v3_reference.py): names the endorsed key's KEM alg and
    the signature's alg, so neither can be swapped for another under the same signature."""
    return f"canopy-vault/v3/endorse|{agent_id}|{kind}|{target}|{key_alg}|{key_kid}|{sig_alg}"


def verify_v3(agent_id, *, kind: str, target: str, key_alg: str, key_kid: str, sig_alg: str, sig: str,
              endorser_jwk: dict) -> bool:
    """Is `sig` the endorser's zk-v3 §7 signature under `sig_alg` ("rsa-pss-4096" or "es256",
    dispatched through the registry)? Reading only: storing v3 endorsements comes with the
    RSA keys (docs/design/crypto-agility.md § Rollout). Never raises."""
    if key_alg not in crypto_registry.KEMS or sig_alg not in crypto_registry.SIGS:
        return False
    msg = endorse_msg_v3(agent_id, kind, target, key_alg, key_kid, sig_alg).encode()
    return crypto_registry.verify(sig_alg, msg, sig, endorser_jwk)


def endorse_msg_v2(agent_id, kind: str, target: str, key_jkt: str, kem_kt: str) -> str:
    """zk-v2 §7 (docs/vault/zk-v2/zk_v2_reference.py): the v1 statement that also names
    the recipient's ML-KEM-1024 key (`kem_kt` = b64u SHA-256 of its encapsulation key), so
    a server cannot swap that key and quietly strip the post-quantum half."""
    return f"canopy-vault/v2/endorse|{agent_id}|{kind}|{target}|{key_jkt}|{kem_kt}"


def verify(agent_id, *, kind: str, target: str, key_jkt: str, sig: str, endorser_jwk: dict,
           kem_kt: str | None = None) -> bool:
    """Is `sig` the endorser's §7 signature over this (agent, kind, target, key)? With
    `kem_kt`, the v2 statement (which also names the ML-KEM key) and only that one: a v1
    signature endorses no ML-KEM key. Storing v2 endorsements comes with the keys."""
    if kem_kt is not None:
        if not isinstance(kem_kt, str) or not kem_kt:
            return False
        return verify_p1363(endorse_msg_v2(agent_id, kind, target, key_jkt, kem_kt).encode(), sig, endorser_jwk)
    return verify_p1363(endorse_msg(agent_id, kind, target, key_jkt).encode(), sig, endorser_jwk)


def recipients(agent, facts=None) -> list[dict]:
    """Every principal a `zks1` value for `agent` may be sealed to, with the
    public key and its thumbprint — `zk_seal.recipients_for`, labelled. `facts`:
    `device_keys.serving_facts`, when asking for several agents."""

    out = [{"kind": "device", "target": k.ecdh_jkt, "label": f"{k.runner.name} · {k.label or k.kind}",
            "public_jwk": k.ecdh_public_jwk, "key_jkt": device_keys.thumbprint(k.ecdh_public_jwk)}
           for k in zk.eligible_device_keys(agent, facts)]
    out += [{"kind": "member", "target": str(ks.user_id), "label": ks.user.email,
             "public_jwk": ks.public_jwk, "key_jkt": device_keys.thumbprint(ks.public_jwk)}
            for ks in zk.eligible_members(agent, facts)]
    return out


def endorsements(agent, facts=None) -> list[dict]:
    """Every endorsement of a CURRENT recipient's CURRENT key, with the
    endorser's public key so a client can verify it without a second read.
    `facts`: `device_keys.serving_facts`, when asking for several agents."""

    live = {(r["kind"], r["target"], r["key_jkt"]) for r in recipients(agent, facts)}
    # Vouched for by someone who is a member NOW: an endorser who left vouches for nobody.
    endorsers = zk.member_ids(agent, facts)
    rows = [e for e in AgentVaultEndorsement.objects.filter(agent=agent, endorser_id__in=endorsers)
            .select_related("endorser")
            if (e.kind, e.target, e.key_jkt) in live]
    keys = _endorser_keys(rows)
    return [_row(e, keys) for e in rows]


def endorsements_of_device(agent_ids, jkt: str) -> list[dict]:
    """Every endorsement of device key `jkt` for the agents `agent_ids`, each with its
    `agent_id` and its endorser's public key: unlike `endorsements`, whether or not the
    device still reads the agent or its endorser is still a member. For a reader
    judging a past write, which is signed for what was true then. One whose endorser no
    longer has a key can be verified by nobody, so it is left out."""

    rows = list(AgentVaultEndorsement.objects.filter(agent_id__in=list(agent_ids), kind="device", target=jkt,
                                                     key_jkt=jkt).select_related("endorser"))
    keys = _endorser_keys(rows)
    return [{**_row(e, keys), "agent_id": str(e.agent_id)} for e in rows if e.endorser_id in keys]


def _endorser_keys(rows) -> dict[int, dict]:
    return {ks.user_id: ks.public_jwk for ks in
            UserVaultKeyset.objects.filter(user_id__in={e.endorser_id for e in rows})}


def _row(e: AgentVaultEndorsement, keys: dict[int, dict]) -> dict:
    return {"kind": e.kind, "target": e.target, "key_jkt": e.key_jkt, "by": str(e.endorser_id),
            "by_email": e.endorser.email, "by_jkt": e.endorser_jkt, "by_public_jwk": keys.get(e.endorser_id),
            "sig": e.sig}


def add(agent, *, user, items: list, own_machines_only: bool = False) -> int:
    """Store the caller's endorsements. Each must be signed by the caller's OWN
    vault key, name a current recipient by its current key, and verify.

    `own_machines_only`: the caller is a member of the vault, not a manager, and may
    vouch only for a machine that works for THEM (a machine is trusted through the
    person who approved it, who must be a member of the vault)."""

    if len(items) > MAX_ENDORSEMENTS:
        raise _shape(f"at most {MAX_ENDORSEMENTS} endorsements")
    # Only a person vouches: an agent login's test vault key (`login_test_key`) never
    # endorses a key to read anything.
    if vault_members.not_a_person([user.pk]):
        raise ZkError(403, "not_a_person",
                      "an agent's login is not a person, and vouches for no key")
    if own_machines_only:
        mine = {k.ecdh_jkt for k in zk.eligible_device_keys(agent) if vault_members.person_of_device(k) == user.pk}
        for i, it in enumerate(items):
            if it.kind != "device" or str(it.target) not in mine:
                raise ZkError(403, "zk_not_your_machine",
                              f"endorsements[{i}]: a member of {agent.slug}'s vault vouches only for their own "
                              "machine; a manager of the vault confirms anyone else")
    ks = UserVaultKeyset.objects.filter(user=user).first()
    if ks is None:
        raise ZkError(409, "zk_no_keyset", "set up your vault key first (Settings → Security)")
    my_jkt = device_keys.thumbprint(ks.public_jwk)
    live = {(r["kind"], r["target"]): r["key_jkt"] for r in recipients(agent)}
    rows = []
    for i, it in enumerate(items):
        what = f"endorsements[{i}]"
        kind, target, key_jkt, sig = it.kind, str(it.target), it.key_jkt, it.sig
        if it.by_jkt != my_jkt:
            raise ZkError(422, "zk_not_your_key", f"{what}: sign with your own vault key")
        if live.get((kind, target)) != key_jkt:
            raise ZkError(422, "zk_invalid_target",
                          f"{what}: {kind} {target} is not a current reader of {agent.slug} with that key")
        if not verify(agent.pk, kind=kind, target=target, key_jkt=key_jkt, sig=sig, endorser_jwk=ks.public_jwk):
            raise ZkError(422, "zk_bad_signature", f"{what}: the signature does not verify")
        rows.append((kind, target, key_jkt, sig))
    with transaction.atomic():
        for kind, target, key_jkt, sig in rows:
            AgentVaultEndorsement.objects.update_or_create(
                agent=agent, kind=kind, target=target, endorser=user,
                defaults={"key_jkt": key_jkt, "endorser_jkt": my_jkt, "sig": sig})
        # A machine a keeper refused for want of an endorsement may now be trusted. Every
        # keeper: a workspace vault checks its machines against its agents' endorsements.
        if rows:
            keeper_doorbell.ring()
    return len(rows)
