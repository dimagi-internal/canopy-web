"""Values sealed to an agent's readers — `zks1:` / `zks3:` "sealed to recipients" (§6 of
docs/vault/zk-v1/zk_v1_reference.py).

canopy-web never holds an agent's vault key, so a value it must hand to readers without that
key is sealed directly to each of them — each eligible device's key and each member's vault
key — and it keeps no copy of the plaintext. A sealed value opens only for the readers of the
moment it was sealed: a machine approved later cannot read it. So it is used only where that is
the point, or where there is no vault key yet:

- before an agent has a vault key (kv 0): every value (`seal_for_agent`); making the key
  re-encrypts them all under it (`vault_engine.enable`);
- a secret request answered by someone with no copy of the key (`secret_requests.fulfil`);
- what canopy-web makes at an agent's own request, locked to the one machine that asked, which
  stores it under the key at once (`agent_mints`);
- the keepers' own kinds, re-sealed for each new machine: delegated credentials (`accounts`),
  connections, capability slot data and sealed AWS sessions.

Everything else enters the vault as `zk1` under its key, written by a holder of it
(docs/architecture/vault.md § How a value enters a vault). Values sealed before that rule held
are listed for their vault's admins (`grant_waits.my_locked`), whose browser re-encrypts them.

This is the ONE place canopy-web encrypts for a zero-knowledge agent; `zk.py`
still only shape-checks.

`zks3:` is the algorithm-agile form (docs/vault/zk-v3/zk_v3_reference.py §6): each
recipient ENTRY names its own alg from the registry (`apps/common/crypto_registry.py`) —
"rsa-oaep-4096" for a person or a software / KMS machine, "ecdh-es" for a key in a
Secure Enclave or TPM — so one value can be sealed to both. `zks2:` is the dormant hybrid
post-quantum form (docs/vault/zk-v2/zk_v2_reference.py §6), one alg per value. Every form
is READ wherever a `zks1` value is (`is_sealed`, `sealed_targets`, `sealed_kv`,
`keep_only`); `check_sealed_value`, the gate every write passes, also refuses an entry
whose alg `crypto_policy` does not allow (by default the hybrid, everywhere). canopy-web
writes zks1 (`seal_to`) and zks3 (`seal_to_v3`): `seal_for_agent` picks zks3, with an alg
per recipient (`crypto_policy.preferred` among the keys it holds), when any recipient has
an RSA key and every machine among them runs a CLI that reads zk-v3
(`canopy_release.reads_vault_v3`). `open_for` opens zks1 and zks3 entries to a key it holds,
never zks2 (its keys have no ML-KEM half).
"""
from __future__ import annotations

import functools
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from apps.common import crypto_policy, crypto_registry
from apps.passkeys.models import UserVaultKeyset

from ..models import Vault
from . import vault_members, zk
from .zk import MAX_VALUE_ZK_LEN, NONCE_LEN, TAG_LEN, ZkError, _keys, _shape, b64u_bytes

SEALED_PREFIX = "zks1:"
#: zk-v2 §6: sealed with the hybrid KEM. Read and shape-checked; never written here yet.
SEALED_V2_PREFIX = "zks2:"
#: zk-v3 §6: an alg per recipient entry, from the registry.
SEALED_V3_PREFIX = "zks3:"
SEALED_PREFIXES = (SEALED_PREFIX, SEALED_V2_PREFIX, SEALED_V3_PREFIX)
ALG_HYBRID = crypto_registry.ECDH_ES_MLKEM1024
KCT_LEN = crypto_registry.KCT_LEN
#: A zks2 entry is ~2.3 KB (kct alone is 1568 bytes), a zks3 RSA entry ~0.8 KB (wk is
#: 512 bytes): room for MAX_RECIPIENTS of either.
MAX_SEALED_V2_LEN = 256 * 1024
#: A value is sealed to at most this many principals (devices + members).
MAX_RECIPIENTS = 64


def _b64u(b: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def is_sealed(value) -> bool:
    """A value sealed to recipients, `zks1:`, `zks2:` or `zks3:`."""
    return isinstance(value, str) and value.startswith(SEALED_PREFIXES)


def max_len(value: str) -> int:
    """The longest a stored sealed value may be: zks2 carries a 1568-byte kct per entry,
    zks3 a 512-byte RSA wk."""
    long = isinstance(value, str) and value.startswith((SEALED_V2_PREFIX, SEALED_V3_PREFIX))
    return MAX_SEALED_V2_LEN if long else MAX_VALUE_ZK_LEN


def _prefix(value: str) -> str:
    return next(p for p in (SEALED_V3_PREFIX, SEALED_V2_PREFIX, SEALED_PREFIX) if value.startswith(p))


def _body(value: str, what: str = "value_zk") -> dict:
    return json.loads(b64u_bytes(value[len(_prefix(value)):], what))


def seal_info(agent_id, name: str, kv: int, kind: str, target: str) -> str:
    return f"canopy-vault/v1/seal-value|{agent_id}|{name}|{kv}|{kind}:{target}"


def value_aad(agent_id, name: str, kv: int) -> bytes:
    return f"canopy-vault/v1/value|{agent_id}|{name}|{kv}".encode()


def _point(pub: ec.EllipticCurvePublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def seal_to(plaintext: str, *, agent_id, name: str, kv: int, recipients: list[tuple[str, str, dict]],
            _ephemeral=None, _nonce: bytes | None = None) -> str:
    """`zks1:` value sealed to each `(kind, target, public_jwk)`. `_ephemeral` /
    `_nonce` exist only so the vector test can pin the randomness."""
    if not recipients:
        raise ZkError(409, "zk_no_recipients",
                      "nobody can read this agent's secrets yet: approve a device or set up a vault key")
    if len(recipients) > MAX_RECIPIENTS:
        raise ZkError(422, "zk_too_many_recipients", f"at most {MAX_RECIPIENTS} recipients")
    aad = value_aad(agent_id, name, kv)
    out = []
    for kind, target, jwk in recipients:
        q = zk.public_key(jwk)
        e = _ephemeral or ec.generate_private_key(ec.SECP256R1())
        nonce = _nonce or os.urandom(NONCE_LEN)
        epk = _point(e.public_key())
        info = seal_info(agent_id, name, kv, kind, target)
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"",
                   info=info.encode()).derive(e.exchange(ec.ECDH(), q))
        epk_jwk = {"kty": "EC", "crv": "P-256", "x": _b64u(epk[1:33]), "y": _b64u(epk[33:])}
        out.append({"kind": kind, "target": target, "epk": epk_jwk,
                    "ct": _b64u(nonce + AESGCM(key).encrypt(nonce, plaintext.encode(), aad))})
    body = json.dumps({"kv": kv, "r": out}, separators=(",", ":"))
    return SEALED_PREFIX + _b64u(body.encode())


def open_for(value: str, *, agent_id, name: str, kv: int, kind: str, target: str, derive=None,
             decrypt=None, own_jwk: dict | None = None) -> str:
    """The plaintext of a `zks1:` or `zks3:` value, for the recipient `(kind, target)`.
    `derive(epk_jwk)` returns the raw ECDH secret between that recipient's P-256 private key
    and the entry's ephemeral key (KMS does it for canopy-web's own key); `decrypt(wk)` the
    RSA-OAEP plaintext for an RSA key. A zks3 entry also needs `own_jwk`, the recipient's
    public key, which its KEK names. The reverse of the writers: the same HKDF info and AAD,
    so an entry moved to another agent, name, key version or recipient does not open. Raises
    ZkError for a missing entry, an alg the given key cannot open, a binding that does not
    match, or any tampering."""
    if isinstance(value, str) and value.startswith(SEALED_V2_PREFIX):
        raise ZkError(422, "zk_not_sealed", "a zks2 value is sealed to keys canopy-web does not hold")
    if isinstance(value, str) and value.startswith(SEALED_V3_PREFIX):
        return _open_v3(value, agent_id=agent_id, name=name, kv=kv, kind=kind, target=target,
                        keys=crypto_registry.KeyOps(jwk=own_jwk or {}, derive=derive, decrypt=decrypt))
    if derive is None:
        raise ZkError(422, "zk_not_a_recipient", "a zks1 value opens only with a P-256 key")
    if not isinstance(value, str) or not value.startswith(SEALED_PREFIX):
        raise ZkError(422, "zk_not_sealed", "not a sealed value")
    try:
        body = json.loads(b64u_bytes(value[len(SEALED_PREFIX):], "value_zk"))
        entry = next((r for r in body["r"] if r["kind"] == kind and r["target"] == target), None)
        if entry is None or int(body["kv"]) != kv:
            raise ZkError(422, "zk_not_a_recipient", "this value is not sealed to that recipient")
        blob = b64u_bytes(entry["ct"], "ct")
        info = seal_info(agent_id, name, kv, kind, target)
        epk = entry["epk"]
        if not isinstance(epk, dict):
            raise ZkError(422, "zk_bad_seal", "this sealed value could not be opened")
        zk.public_key(epk)  # on the curve, right length: before anything is asked to derive with it
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=b"", info=info.encode()).derive(derive(epk))
        return AESGCM(key).decrypt(blob[:NONCE_LEN], blob[NONCE_LEN:], value_aad(agent_id, name, kv)).decode()
    except ZkError:
        raise
    except (ValueError, KeyError, TypeError, InvalidTag, UnicodeDecodeError):
        # `from None`: a chained UnicodeDecodeError keeps the decrypted bytes in `.object`.
        raise ZkError(422, "zk_bad_seal", "this sealed value could not be opened") from None


def seal_info_v3(agent_id, name: str, kv: int, kind: str, target: str, alg: str) -> str:
    """zk-v3 §6: the entry's info, which names its alg."""
    return crypto_registry.v3_info(seal_info(agent_id, name, kv, kind, target), alg)


def _open_v3(value: str, *, agent_id, name: str, kv: int, kind: str, target: str,
             keys: crypto_registry.KeyOps) -> str:
    """One zks3 entry, opened through the registry by its own alg."""
    try:
        body = _body(value)
        entry = next((r for r in body["r"] if r.get("kind") == kind and r.get("target") == target), None)
        if entry is None or body.get("v") != 3 or int(body["kv"]) != kv:
            raise ZkError(422, "zk_not_a_recipient", "this value is not sealed to that recipient")
        env = {k: v for k, v in entry.items() if k not in ("kind", "target")}
        info = seal_info_v3(agent_id, name, kv, kind, target, env.get("alg"))
        return crypto_registry.open_envelope(env, info=info, aad=value_aad(agent_id, name, kv),
                                             keys=keys).decode()
    except ZkError:
        raise
    except crypto_registry.ShapeError as exc:
        raise ZkError(422, "zk_bad_seal", f"this sealed value could not be opened: {exc}") from None
    except (ValueError, KeyError, TypeError, InvalidTag, UnicodeDecodeError, StopIteration):
        raise ZkError(422, "zk_bad_seal", "this sealed value could not be opened") from None


def seal_to_v3(plaintext: str, *, agent_id, name: str, kv: int, recipients: list[tuple[str, str, dict, str]]) -> str:
    """`zks3:` value (zk-v3 §6) sealed to each `(kind, target, public_jwk, alg)`: one registry
    envelope per entry, `info` naming its alg, `aad` zk-v1's value aad. A machine's `target` is
    the kid of the key the entry is sealed to."""
    if not recipients:
        raise ZkError(409, "zk_no_recipients",
                      "nobody can read this agent's secrets yet: approve a device or set up a vault key")
    if len(recipients) > MAX_RECIPIENTS:
        raise ZkError(422, "zk_too_many_recipients", f"at most {MAX_RECIPIENTS} recipients")
    aad = value_aad(agent_id, name, kv)
    out = []
    for kind, target, jwk, alg in recipients:
        env = crypto_registry.seal_envelope(alg, plaintext.encode(), jwk, aad=aad,
                                            info=seal_info_v3(agent_id, name, kv, kind, target, alg))
        out.append({"kind": kind, "target": target, **env})
    body = json.dumps({"v": 3, "kv": kv, "r": out}, separators=(",", ":"))
    return SEALED_V3_PREFIX + _b64u(body.encode())


def recipients_v3(agent) -> tuple[list[tuple[str, str, dict, str]], bool]:
    """`(recipients, readable)` for everyone who may read `agent` (`entries_for`)."""
    return entries_for(zk.eligible_device_keys(agent), zk.eligible_members(agent))


def entries_for(devices, keysets) -> tuple[list[tuple[str, str, dict, str]], bool]:
    """`(recipients, readable)`: each of `devices` (RunnerDeviceKey) and `keysets`
    (UserVaultKeyset) with the key and alg a zks3 entry to it uses — the first alg of its
    policy list it holds a key for (an approved RSA key for a machine, the RSA key for a
    person) — and whether every machine among them reads zk-v3. canopy-web seals to the keys
    it names; it is the server, so the endorsement check a browser writer makes (`trust.ts`)
    has nothing to add here."""
    from apps.harness import canopy_release  # noqa: PLC0415 — harness imports agents

    out, readable = [], True
    for k in devices:
        alg = _pick(crypto_policy.device_principal(k), rsa=k.rsa_ready)
        out.append(("device", k.rsa_kid, k.rsa_public_jwk, alg) if alg == crypto_registry.RSA_OAEP_4096
                   else ("device", k.ecdh_jkt, k.ecdh_public_jwk, alg))
        readable = readable and canopy_release.reads_vault_v3(k.runner.health)
    for ks in keysets:
        alg = _pick(crypto_policy.PERSON, rsa=bool(ks.rsa_kid))
        out.append(("member", str(ks.user_id), ks.rsa_public_jwk if alg == crypto_registry.RSA_OAEP_4096
                    else ks.public_jwk, alg))
    return out, readable


def seal_for_readers(plaintext: str, *, agent_id, name: str, kv: int, devices, keysets) -> str:
    """Seal one value canopy-web made to exactly `devices` and `keysets`: zks3, an alg per
    entry, when any of them has an RSA key it may be sealed to and every machine reads
    zk-v3; else zks1 (P-256 to each)."""
    v3, readable = entries_for(devices, keysets)
    if readable and any(alg == crypto_registry.RSA_OAEP_4096 for *_, alg in v3):
        return seal_to_v3(plaintext, agent_id=agent_id, name=name, kv=kv, recipients=v3)
    return seal_to(plaintext, agent_id=agent_id, name=name, kv=kv,
                   recipients=[("device", k.ecdh_jkt, k.ecdh_public_jwk) for k in devices]
                   + [("member", str(ks.user_id), ks.public_jwk) for ks in keysets])


def _pick(principal: str, *, rsa: bool) -> str:
    for alg in crypto_policy.policy()["kem"][principal]:
        if alg == crypto_registry.RSA_OAEP_4096 and rsa:
            return alg
        if alg == crypto_registry.ECDH_ES:
            return alg
    raise ZkError(422, crypto_policy.AlgRefused.code, f"no algorithm the policy allows can be written to a {principal}")


def recipients_for(agent) -> list[tuple[str, str, dict]]:
    """Every principal that may read `agent` now: each eligible device (target =
    its ECDH key's thumbprint) and each member with a vault key (target = user id)."""

    out = [("device", k.ecdh_jkt, k.ecdh_public_jwk) for k in zk.eligible_device_keys(agent)]
    out += [("member", str(ks.user_id), ks.public_jwk) for ks in zk.eligible_members(agent)]
    return out


def has_recipients(agent, facts=None) -> bool:
    """Would `recipients_for(agent)` name anyone? Asked per agent by the setup checklist
    (and so by the workspace health page, for every agent in a tree), so it never loads
    every vault keyset in the system: one exists() for the devices, then one for the
    keysets of the members of the agent's vault (`vault_members.agent_member_ids`)."""

    if zk.eligible_device_keys_qs(agent, facts).exists():
        return True
    ids = (facts.once(("vault-members", agent.pk), lambda: vault_members.agent_member_ids(agent)) if facts
           else vault_members.agent_member_ids(agent))
    return UserVaultKeyset.objects.filter(user_id__in=ids).exists()


def sealed_targets(value: str) -> set[tuple[str, str]]:
    """The `(kind, target)` pairs a `zks1:` / `zks2:` value was sealed to; empty for
    anything else (or a value too malformed to read — it was checked on write)."""
    if not is_sealed(value):
        return set()
    return set(_sealed_targets(value))


@functools.lru_cache(maxsize=256)
def _sealed_targets(value: str) -> frozenset[tuple[str, str]]:
    """`sealed_targets` of one sealed value, parsed once: a keeper's poll asks it of
    every delegated entry for every machine (base64 and JSON of a whole envelope, each
    time). A value is immutable text, so its answer never changes."""
    try:
        body = _body(value)
        return frozenset((r["kind"], r["target"]) for r in body["r"])
    except (ValueError, KeyError, TypeError, ZkError):
        return frozenset()


def sealed_kv(value: str) -> int | None:
    """The key version a `zks1:` / `zks2:` value says it was sealed at; None for anything else."""
    if not is_sealed(value):
        return None
    try:
        return int(_body(value)["kv"])
    except (ValueError, KeyError, TypeError, ZkError):
        return None


def keep_only(value: str, allowed: set[tuple[str, str]]) -> tuple[str, set[tuple[str, str]]]:
    """`(value with only the recipients in allowed, the (kind, target) pairs dropped)`.
    Each recipient carries its own ciphertext, so dropping one decrypts nothing; the
    value is returned unchanged when nothing is dropped (or it is not a sealed value).
    A `zks2:` or `zks3:` value keeps its prefix."""
    if not is_sealed(value):
        return value, set()
    prefix = _prefix(value)
    body = _body(value)
    dropped = {(r["kind"], r["target"]) for r in body["r"]} - allowed
    if not dropped:
        return value, set()
    body["r"] = [r for r in body["r"] if (r["kind"], r["target"]) in allowed]
    return prefix + _b64u(json.dumps(body, separators=(",", ":")).encode()), dropped


def seal_for_agent(agent, name: str, plaintext: str) -> str:
    """Seal one server-minted value to everyone who may read `agent`, at its kv: zks3 when
    any of them has an RSA key it may be sealed to and every machine reads zk-v3, else zks1.
    Once a rotation campaign gave the vault a floor (`Vault.kem_floor`), a reader no alg of
    it reaches (a holder the campaign dropped) is left out, as a copy of the key would be."""
    devices, keysets = zk.eligible_device_keys(agent), zk.eligible_members(agent)
    floor = Vault.objects.filter(agent=agent).values_list("kem_floor", flat=True).first() or {}
    if floor:
        devices = [k for k in devices if _reaches(floor, crypto_policy.device_principal(k), k.rsa_ready)]
        keysets = [ks for ks in keysets if _reaches(floor, crypto_policy.PERSON, bool(ks.rsa_kid))]
    return seal_for_readers(plaintext, agent_id=str(agent.pk), name=name, kv=agent.zk_kv,
                            devices=devices, keysets=keysets)


def _reaches(floor: dict, principal: str, has_rsa: bool) -> bool:
    """Does an alg of the floor reach a recipient with (or without) an RSA key? No floor for
    its kind: yes."""
    algs = floor.get(principal)
    if not algs:
        return True
    return (crypto_registry.RSA_OAEP_4096 in algs and has_rsa) or (crypto_registry.ECDH_ES in algs and not has_rsa)


def sealed_entries(value: str) -> list[tuple[str, str, str]]:
    """`[(kind, target, alg)]` of a sealed value's entries (zks1: ecdh-es; zks2: the hybrid)."""
    if not is_sealed(value):
        return []
    try:
        body = _body(value)
        legacy = {SEALED_PREFIX: crypto_registry.ECDH_ES, SEALED_V2_PREFIX: ALG_HYBRID}.get(_prefix(value))
        return [(r["kind"], r["target"], legacy or r.get("alg", "")) for r in body["r"]]
    except (ValueError, KeyError, TypeError, ZkError):
        return []


def check_sealed_value(value, name: str = "value", *, policy: bool = True) -> str:
    """Shape: `zks1:` + b64u(JSON {"kv", "r": [{kind, target, epk (P-256 JWK),
    ct (b64u nonce12 || ciphertext+tag)}]}); `zks2:` + b64u(JSON {"v": 2,
    "alg": "ecdh-es+mlkem1024", "kv", "r": [{kind, target, kem_kt, epk, kct (1568 bytes),
    ct}]}) (zk-v2 §6); or `zks3:` + b64u(JSON {"v": 3, "kv", "r": [{kind, target,
    **registry envelope}]}) (zk-v3 §6). With `policy` (every write), each entry's alg must
    also be one `crypto_policy` allows for its kind of recipient: a zks1 entry is ecdh-es,
    a zks2 entry the hybrid."""

    if not is_sealed(value):
        raise _shape(f"{name}: a sealed value must start with one of {', '.join(SEALED_PREFIXES)}")
    prefix = _prefix(value)
    v2, v3 = prefix == SEALED_V2_PREFIX, prefix == SEALED_V3_PREFIX
    if len(value) > max_len(value):
        raise _shape(f"{name}: value_zk is too long")
    try:
        body = _body(value, f"{name}: value_zk")
    except ValueError as exc:
        raise _shape(f"{name}: a sealed value's body must be JSON") from exc
    if v3:
        _keys(body, {"v", "kv", "r"}, f"{name}: sealed value")
        if body["v"] != 3:
            raise _shape(f"{name}: a zks3 value is v 3")
    elif v2:
        _keys(body, {"v", "alg", "kv", "r"}, f"{name}: sealed value")
        if body["v"] != 2 or body["alg"] != ALG_HYBRID:
            raise _shape(f"{name}: a zks2 value is v 2, alg {ALG_HYBRID!r}")
    else:
        _keys(body, {"kv", "r"}, f"{name}: sealed value")
    if type(body["kv"]) is not int or body["kv"] < 0:
        raise _shape(f"{name}: sealed value kv must be a non-negative integer")
    if not isinstance(body["r"], list) or not 0 < len(body["r"]) <= MAX_RECIPIENTS:
        raise _shape(f"{name}: a sealed value needs 1..{MAX_RECIPIENTS} recipients")
    for i, r in enumerate(body["r"]):
        what = f"{name}: r[{i}]"
        if v3:
            alg = _check_v3_entry(r, what)
        else:
            alg = ALG_HYBRID if v2 else crypto_registry.ECDH_ES
            _check_legacy_entry(r, what, v2)
        if policy:
            try:
                crypto_policy.require_any("kem", alg, crypto_policy.sealed_entry_principals(r["kind"]), what)
            except crypto_policy.AlgRefused as exc:
                raise ZkError(422, crypto_policy.AlgRefused.code, str(exc)) from None
    return value


def _check_kind_target(r, what: str) -> None:
    if not isinstance(r, dict) or r.get("kind") not in ("device", "member") \
            or not isinstance(r.get("target"), str) or not r["target"]:
        raise _shape(f"{what}: kind must be device or member, with a target")


def _check_v3_entry(r, what: str) -> str:
    """A zks3 entry: kind, target and one registry envelope. Returns its alg."""
    _check_kind_target(r, what)
    try:
        crypto_registry.check_envelope(r, what=what, extra=frozenset({"kind", "target"}))
    except crypto_registry.ShapeError as exc:
        raise _shape(str(exc)) from None
    return r["alg"]


def _check_legacy_entry(r, what: str, v2: bool) -> None:
    _keys(r, {"kind", "target", "kem_kt", "epk", "kct", "ct"} if v2 else {"kind", "target", "epk", "ct"}, what)
    _check_kind_target(r, what)
    epk = r["epk"]
    if (not isinstance(epk, dict) or epk.get("kty") != "EC" or epk.get("crv") != "P-256"
            or len(b64u_bytes(epk.get("x", ""), f"{what}.epk.x")) != 32
            or len(b64u_bytes(epk.get("y", ""), f"{what}.epk.y")) != 32):
        raise _shape(f"{what}.epk must be a P-256 public JWK")
    if v2:
        if len(b64u_bytes(r["kem_kt"], f"{what}.kem_kt")) != 32:
            raise _shape(f"{what}.kem_kt must be a SHA-256 thumbprint")
        if len(b64u_bytes(r["kct"], f"{what}.kct")) != KCT_LEN:
            raise _shape(f"{what}.kct must be a {KCT_LEN}-byte ML-KEM-1024 ciphertext")
    if len(b64u_bytes(r["ct"], f"{what}.ct")) < NONCE_LEN + TAG_LEN:
        raise _shape(f"{what}.ct is shorter than a nonce and a tag")
