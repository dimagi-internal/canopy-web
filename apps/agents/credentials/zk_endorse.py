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

from apps.common import crypto_policy, crypto_registry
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
    RSA keys (docs/architecture/vault-crypto.md § Policy). Never raises."""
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


def _v3_signer(ks: UserVaultKeyset, by_kid: str, sig_alg: str, what: str) -> dict:
    """The caller's own key an endorsement v3 says it is signed with (`by_kid`): their P-256
    key for es256, their RSA key for rsa-pss-4096 — and a sig alg the policy lets a person
    write."""
    try:
        crypto_policy.require("sig", sig_alg, crypto_policy.PERSON, what)
    except crypto_policy.AlgRefused as exc:
        raise ZkError(422, crypto_policy.AlgRefused.code, str(exc)) from None
    if sig_alg == crypto_registry.ES256 and by_kid == device_keys.thumbprint(ks.public_jwk):
        return ks.public_jwk
    if sig_alg == crypto_registry.RSA_PSS_4096 and ks.rsa_kid and by_kid == ks.rsa_kid:
        return ks.rsa_public_jwk
    raise ZkError(422, "zk_not_your_key", f"{what}: sign with your own vault key ({sig_alg})")


def recipients(agent, facts=None) -> list[dict]:
    """Every principal a `zks1` value for `agent` may be sealed to, with the
    public key and its thumbprint — `zk_seal.recipients_for`, labelled. `facts`:
    `device_keys.serving_facts`, when asking for several agents.

    Each also carries its RSA-4096 key when it has one a writer may use: a machine's
    APPROVED RSA key (`rsa_kid` is its target in a zks3 entry, and what an endorsement v3
    of it names), a person's with its `rsa_binding` (their P-256 key's signature over it,
    `zk.rsa_binding_msg`). A writer seals RSA to it only once that key is endorsed by a
    key it trusts (docs/architecture/vault-crypto.md § Writers)."""

    from apps.harness import canopy_release  # noqa: PLC0415 — harness imports agents

    kem = crypto_policy.policy()["kem"]

    def device(k) -> dict:
        return {"kind": "device", "target": k.ecdh_jkt, "label": f"{k.runner.name} · {k.label or k.kind}",
                "public_jwk": k.ecdh_public_jwk, "key_jkt": device_keys.thumbprint(k.ecdh_public_jwk),
                **({"rsa_public_jwk": k.rsa_public_jwk, "rsa_kid": k.rsa_kid} if k.rsa_ready else {}),
                "kem_algs": kem[crypto_policy.device_principal(k)],
                "reads_v3": canopy_release.reads_vault_v3(k.runner.health)}

    def member(ks) -> dict:
        return {"kind": "member", "target": str(ks.user_id), "label": ks.user.email,
                "public_jwk": ks.public_jwk, "key_jkt": device_keys.thumbprint(ks.public_jwk),
                **({"rsa_public_jwk": ks.rsa_public_jwk, "rsa_kid": ks.rsa_kid, "rsa_binding": ks.rsa_binding}
                   if ks.rsa_kid else {}), "kem_algs": kem[crypto_policy.PERSON]}

    if facts is None:
        return ([device(k) for k in zk.eligible_device_keys(agent)]
                + [member(ks) for ks in zk.eligible_members(agent)])
    # A key's entry is the key's, whichever agent it is a recipient of: with `facts` (a
    # keeper's poll, every agent x every eligible key) each is built once, and each
    # agent's list gets its own copy.
    return ([dict(facts.once(("recipient", "device", k.pk), lambda k=k: device(k)))
             for k in zk.eligible_device_keys(agent, facts)]
            + [dict(facts.once(("recipient", "member", ks.pk), lambda ks=ks: member(ks)))
               for ks in zk.eligible_members(agent, facts)])


def _live(recips: list[dict]) -> set[tuple[str, str, str, str]]:
    """(kind, target, key, key_alg) of every current recipient's current keys: its P-256 key
    (key_alg "", a v1 endorsement's) and its RSA key (a v3 one's; a machine's RSA target
    is its kid)."""
    out = set()
    for r in recips:
        out.add((r["kind"], r["target"], r["key_jkt"], ""))
        if r.get("rsa_kid"):
            target = r["rsa_kid"] if r["kind"] == "device" else r["target"]
            out.add((r["kind"], target, r["rsa_kid"], crypto_registry.RSA_OAEP_4096))
    return out


def endorsements(agent, facts=None) -> list[dict]:
    """Every endorsement of a CURRENT recipient's CURRENT key (v1 of its P-256 key, v3 of
    its RSA key), with the endorser's public key so a client can verify it without a
    second read. `facts`: `device_keys.serving_facts`, when asking for several agents."""

    live = _live(recipients(agent, facts))
    # Vouched for by someone who is a member NOW: an endorser who left vouches for nobody.
    endorsers = zk.member_ids(agent, facts)
    if facts is None:
        rows = [e for e in AgentVaultEndorsement.objects.filter(agent=agent, endorser_id__in=endorsers)
                .select_related("endorser")
                if (e.kind, e.target, e.key_jkt, e.key_alg) in live]
        keys = _endorser_keys(rows)
    else:
        # Read once per `facts` (for many agents at once by `zk.prime`), narrowed here.
        every = facts.once(("endorsement-rows", agent.pk), lambda: list(
            AgentVaultEndorsement.objects.filter(agent=agent).select_related("endorser")))
        rows = [e for e in every if e.endorser_id in endorsers and (e.kind, e.target, e.key_jkt, e.key_alg) in live]
        # `zk.prime` read every endorser's keyset; anyone it did not read is asked here.
        read_for, found = facts.once(("endorser-keys",), lambda: (frozenset(), {}))
        wanted = {e.endorser_id for e in rows}
        keys = {uid: found[uid] for uid in wanted if uid in found} if wanted <= read_for else _endorser_keys(rows)
    return [r for r in (_row(e, keys) for e in rows) if r is not None]


def endorsements_of_device(agent_ids, jkt: str) -> list[dict]:
    """Every endorsement of device key `jkt` for the agents `agent_ids`, each with its
    `agent_id` and its endorser's public key: unlike `endorsements`, whether or not the
    device still reads the agent or its endorser is still a member. For a reader
    judging a past write, which is signed for what was true then. One whose endorser no
    longer has a key can be verified by nobody, so it is left out."""

    rows = list(AgentVaultEndorsement.objects.filter(agent_id__in=list(agent_ids), kind="device", target=jkt,
                                                     key_jkt=jkt, key_alg="").select_related("endorser"))
    keys = _endorser_keys(rows)
    return [{**_row(e, keys), "agent_id": str(e.agent_id)} for e in rows if e.endorser_id in keys]


def _endorser_keys(rows) -> dict[int, UserVaultKeyset]:
    return {ks.user_id: ks for ks in UserVaultKeyset.objects.filter(user_id__in={e.endorser_id for e in rows})}


def _row(e: AgentVaultEndorsement, keys: dict[int, UserVaultKeyset]) -> dict | None:
    """The endorsement as a client verifies it, with the key that signed it. A v3 one
    signed by the endorser's RSA key also carries their P-256 key and its binding of the
    RSA key, so a client that knows them by their P-256 key can follow it. None for a v3
    row whose signing key the endorser no longer holds."""
    ks = keys.get(e.endorser_id)
    out = {"kind": e.kind, "target": e.target, "key_jkt": e.key_jkt, "by": str(e.endorser_id),
           "by_email": e.endorser.email, "by_jkt": e.endorser_jkt, "by_public_jwk": ks.public_jwk if ks else None,
           "sig": e.sig}
    if not e.key_alg:
        return out
    out.update(v=3, key_alg=e.key_alg, sig_alg=e.sig_alg)
    if e.sig_alg == crypto_registry.RSA_PSS_4096:
        if ks is None or ks.rsa_kid != e.endorser_jkt:
            return None
        out.update(by_public_jwk=ks.rsa_public_jwk, by_ec_public_jwk=ks.public_jwk, by_rsa_binding=ks.rsa_binding)
    elif ks is None or device_keys.thumbprint(ks.public_jwk) != e.endorser_jkt:
        return None
    return out


def add_with_approval(agent, *, user, items: list) -> int:
    """`add`, for endorsements that came with a passkey approval about `agent` (a sealed AWS
    grant: `approvals/kinds/agent_aws_role.py`), so confirming a machine's key costs no second
    touch: the approval's own, made for that request, stands for the route's step-up. The same
    rule as the route (`api_secret_requests.add_agent_zk_endorsements`): a manager of the vault
    vouches for any current reader, a member for their own machine, anyone else for nothing.
    Never raises for a refused one: the approval stands without it, and the person is asked again."""
    role = vault_members.role_of(vault_members.vault_for_agent(agent), user)
    if not items or role is None:
        return 0
    manager = agent.is_admin(user) and vault_members.is_admin(role)
    try:
        with transaction.atomic():
            return add(agent, user=user, items=items, own_machines_only=not manager)
    except ZkError:
        return 0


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
        own = [k for k in zk.eligible_device_keys(agent) if vault_members.person_of_device(k) == user.pk]
        # A machine is named by its ECDH thumbprint, or (an endorsement v3) by its RSA kid.
        mine = {k.ecdh_jkt for k in own} | {k.rsa_kid for k in own if k.rsa_ready}
        for i, it in enumerate(items):
            if it.kind != "device" or str(it.target) not in mine:
                raise ZkError(403, "zk_not_your_machine",
                              f"endorsements[{i}]: a member of {agent.slug}'s vault vouches only for their own "
                              "machine; a manager of the vault confirms anyone else")
    ks = UserVaultKeyset.objects.filter(user=user).first()
    if ks is None:
        raise ZkError(409, "zk_no_keyset", "set up your vault key first (Settings → Security)")
    my_jkt = device_keys.thumbprint(ks.public_jwk)
    live = _live(recipients(agent))
    rows = []
    for i, it in enumerate(items):
        what = f"endorsements[{i}]"
        kind, target, key_jkt, sig = it.kind, str(it.target), it.key_jkt, it.sig
        v3 = getattr(it, "v", None) == 3
        key_alg = (it.key_alg or "") if v3 else ""
        sig_alg = (it.sig_alg or "") if v3 else ""
        if v3:
            signer = _v3_signer(ks, it.by_jkt, sig_alg, what)
            if (kind, target, key_jkt, key_alg) not in live:
                raise ZkError(422, "zk_invalid_target",
                              f"{what}: {kind} {target} is not a current reader of {agent.slug} with that "
                              f"{key_alg or '?'} key")
            if not verify_v3(agent.pk, kind=kind, target=target, key_alg=key_alg, key_kid=key_jkt,
                             sig_alg=sig_alg, sig=sig, endorser_jwk=signer):
                raise ZkError(422, "zk_bad_signature", f"{what}: the signature does not verify")
        else:
            if it.by_jkt != my_jkt:
                raise ZkError(422, "zk_not_your_key", f"{what}: sign with your own vault key")
            if (kind, target, key_jkt, "") not in live:
                raise ZkError(422, "zk_invalid_target",
                              f"{what}: {kind} {target} is not a current reader of {agent.slug} with that key")
            if not verify(agent.pk, kind=kind, target=target, key_jkt=key_jkt, sig=sig, endorser_jwk=ks.public_jwk):
                raise ZkError(422, "zk_bad_signature", f"{what}: the signature does not verify")
        rows.append((kind, target, key_jkt, sig, key_alg, sig_alg, it.by_jkt))
    with transaction.atomic():
        for kind, target, key_jkt, sig, key_alg, sig_alg, by in rows:
            AgentVaultEndorsement.objects.update_or_create(
                agent=agent, kind=kind, target=target, endorser=user, key_alg=key_alg,
                defaults={"key_jkt": key_jkt, "endorser_jkt": by, "sig": sig, "sig_alg": sig_alg})
        # A machine a keeper refused for want of an endorsement may now be trusted. Every
        # keeper: a workspace vault checks its machines against its agents' endorsements.
        if rows:
            keeper_doorbell.ring()
    return len(rows)
