"""Zero-knowledge vault for an agent (Canopy Vault Phase 2).

canopy-web stores only ciphertext and wrapped keys for an agent: its vault has
no other mode. Every byte format is defined by `docs/vault/zk-v1/zk_v1_reference.py`
(with test vectors beside it); this module never encrypts, decrypts or unwraps
anything. It checks SHAPES — the algorithm tag, base64url lengths, the `zk1:`
prefix — and enforces WHO may hold a wrap:

* a `device` wrap goes to an ACTIVE RunnerDeviceKey that has an ECDH key, on a
  runner this agent's resolve accepts proofs from (`runner_serves_agent`), whose
  PERSON (`vault_members.person_of_device`) is a member of the agent's vault —
  the machine layer never grants on its own;
* a `member` wrap goes to a member of the agent's vault (`vault_members`: direct,
  or linked — by default everyone with full access to the agent) who has a
  UserVaultKeyset;
* exactly one `recovery` wrap per vault-key version, set at enable/rotate.

A write that leaves the caller unable to open the result is refused: enable
and rotate need a wrap the CALLER can open — a member wrap to their own keyset,
or a device wrap to a device key on a runner they own or administer (the
`canopy` CLI acts as its device).
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import re

from cryptography.hazmat.primitives.asymmetric import ec
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common import crypto_registry, ecdh_es
from apps.harness import device_keys, machine_names
from apps.harness.models import RunnerDeviceKey
from apps.passkeys.models import Passkey, UserVaultKeyset

from ..models import Agent, AgentCredential, AgentVaultEndorsement, AgentVaultWrap, VaultKeyWrap
from . import vault_alerts, vault_members
from . import vault_engine as engine

ZK_PREFIX = "zk1:"
NONCE_LEN, TAG_LEN, KEY_LEN, SALT_LEN, POINT_LEN = 12, 16, 32, 16, 65
#: A wrapped 32-byte key (VK, or a person's private scalar) plus its GCM tag.
WRAPPED_LEN = KEY_LEN + TAG_LEN
#: Generous: a value is a secret, not a file.
MAX_VALUE_ZK_LEN = 64 * 1024
_B64U = re.compile(r"^[A-Za-z0-9_-]*$")


class ZkError(Exception):
    """A refused zero-knowledge write. `code` is the machine-readable `error`."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _shape(message: str) -> ZkError:
    return ZkError(422, "zk_invalid_shape", message)


# ---- shape checks (never decryption) ------------------------------------------

def b64u_bytes(value, what: str) -> bytes:
    """Decode unpadded base64url, refusing padding or any other alphabet."""
    if not isinstance(value, str) or not _B64U.match(value) or len(value) % 4 == 1:
        raise _shape(f"{what} must be base64url without padding")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError) as exc:
        raise _shape(f"{what} must be base64url without padding") from exc


def public_key(jwk: dict) -> ec.EllipticCurvePublicKey:
    """The P-256 public key a `{x, y}` JWK names (the one reading, for sealing and endorsing)."""
    x, y = b64u_bytes(jwk.get("x", ""), "x"), b64u_bytes(jwk.get("y", ""), "y")
    return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b"\x04" + x + y)


def _exact(value, n: int, what: str) -> None:
    if len(b64u_bytes(value, what)) != n:
        raise _shape(f"{what} must decode to {n} bytes")


def _keys(obj, expected: set[str], what: str) -> dict:
    if not isinstance(obj, dict) or set(obj) != expected:
        raise _shape(f"{what} must be an object with exactly {sorted(expected)}")
    return obj


def check_value_zk(value, name: str = "value") -> str:
    """`zk1:` + b64u(nonce12 || ciphertext || tag16)."""
    if not isinstance(value, str) or not value.startswith(ZK_PREFIX):
        raise _shape(f"{name}: value_zk must start with {ZK_PREFIX!r}")
    if len(value) > MAX_VALUE_ZK_LEN:
        raise _shape(f"{name}: value_zk is too long")
    if len(b64u_bytes(value[len(ZK_PREFIX):], f"{name}: value_zk")) < NONCE_LEN + TAG_LEN:
        raise _shape(f"{name}: value_zk is shorter than a nonce and a tag")
    return value


def check_key_wrap(wrap, what: str = "wrap") -> dict:
    """A wrap of a 32-byte key (VK) to a device or member, by its registry alg
    (`apps/common/crypto_registry.py`): {"alg": "rsa-oaep-4096", "kid", "wk": 512 bytes,
    "n", "ct": 48} (zk-v3 §3), {"alg": "ecdh-es", "epk": 65-byte uncompressed point, "n": 12,
    "ct": 48} (zk-v1 §3), or the dormant hybrid {"alg": "ecdh-es+mlkem1024", "epk", "kct":
    1568 bytes, "n", "ct"} (zk-v2 §3). Shape only: whether policy lets this alg be WRITTEN
    for its recipient is `vault_engine.parse_wraps`'s question."""
    try:
        return crypto_registry.check_envelope(wrap, what=what, plaintext_len=KEY_LEN, on_curve=False)
    except crypto_registry.ShapeError as exc:
        raise _shape(str(exc)) from None


#: The name callers have used since zk-v1, when every wrap was ECDH-ES.
check_ecdh_wrap = check_key_wrap


def check_recovery_wrap(wrap, what: str = "wrap") -> dict:
    """{"alg": "recovery", "s": 16, "n": 12, "ct": 48}."""
    _keys(wrap, {"alg", "s", "n", "ct"}, what)
    if wrap["alg"] != "recovery":
        raise _shape(f"{what}: alg must be 'recovery'")
    _exact(wrap["s"], SALT_LEN, f"{what}.s")
    _exact(wrap["n"], NONCE_LEN, f"{what}.n")
    _exact(wrap["ct"], WRAPPED_LEN, f"{what}.ct")
    return dict(wrap)


PBKDF2_ITERATIONS = 650000
MAX_SEALS = 20
#: A v3 seal's plaintext is the 32-byte P-256 scalar followed by the person's RSA-4096 key as
#: PKCS#8 DER (about 2.37 KB; docs/architecture/vault-crypto.md § A person's keys).
SEAL_V3_PKCS8 = range(2200, 2600)


def seal_version(seal) -> int:
    """1 (the scalar alone) or 3 (the scalar and the RSA key's PKCS#8)."""
    return 3 if isinstance(seal, dict) and seal.get("v") == 3 else 1


def check_seal(seal, what: str = "seal") -> dict:
    """A passkey seal — {"alg": "prf", "cred": <b64u credential id>,
    "s": 16, "n": 12, "ct": 48} —, a passphrase + Secret Key seal (§4b) —
    {"alg": "2skd", "kdf": "pbkdf2-sha256", "i": 650000, "s", "n", "ct"} — or the
    person's recovery-code seal (§4c) — {"alg": "recovery", "s", "n", "ct"}.
    canopy-web never receives a passphrase, a Secret Key or a PRF output.

    A v3 seal is the same object plus `"v": 3`, its `ct` the scalar AND the person's RSA
    PKCS#8 (`SEAL_V3_PKCS8`), under the same KEK and with the v3 aad (vault-crypto.md
    § A person's keys)."""
    v3 = seal_version(seal) == 3
    if v3:
        seal = {k: v for k, v in seal.items() if k != "v"}
    alg = seal.get("alg") if isinstance(seal, dict) else None
    if alg == "prf":
        _keys(seal, {"alg", "cred", "s", "n", "ct"}, what)
        if not b64u_bytes(seal["cred"], f"{what}.cred"):
            raise _shape(f"{what}.cred must name a passkey credential id")
    elif alg == "2skd":
        _keys(seal, {"alg", "kdf", "i", "s", "n", "ct"}, what)
        if seal["kdf"] != "pbkdf2-sha256":
            raise _shape(f"{what}: kdf must be 'pbkdf2-sha256'")
        if type(seal["i"]) is not int or seal["i"] != PBKDF2_ITERATIONS:
            raise _shape(f"{what}: i must be {PBKDF2_ITERATIONS}")
    elif alg == "recovery":
        # §4c: the person's ONE recovery code opens their key (and so every
        # agent they hold) — instead of a recovery code per agent.
        _keys(seal, {"alg", "s", "n", "ct"}, what)
    else:
        raise _shape(f"{what}: alg must be 'prf', '2skd' or 'recovery'")
    _exact(seal["s"], SALT_LEN, f"{what}.s")
    _exact(seal["n"], NONCE_LEN, f"{what}.n")
    if not v3:
        _exact(seal["ct"], WRAPPED_LEN, f"{what}.ct")
        return dict(seal)
    if len(b64u_bytes(seal["ct"], f"{what}.ct")) - WRAPPED_LEN not in SEAL_V3_PKCS8:
        raise _shape(f"{what}.ct: a v3 seal holds the 32-byte scalar and an RSA-4096 PKCS#8 key")
    return {**seal, "v": 3}


def rsa_binding_msg(user_id, ec_jkt: str, rsa_kid: str) -> str:
    """What a person's P-256 vault key signs (es256) to make their RSA key theirs: a writer
    that trusts the P-256 key trusts the RSA key through it (browser `vault/keyset.ts
    rsaBindingMsg`, canopy `vault_record.rsa_binding_msg`)."""
    return f"canopy-vault/v3/rsa-key|{user_id}|{ec_jkt}|{crypto_registry.RSA_OAEP_4096}|{rsa_kid}"


def check_rsa_stash(stash, what: str = "rsa_stash") -> dict:
    """{"alg": "scalar-hkdf", "n": 12, "ct": PKCS#8 + 16}: the RSA key sealed under a key the
    P-256 scalar derives, for the seals made before it (transitional; see the model)."""
    _keys(stash, {"alg", "n", "ct"}, what)
    if stash["alg"] != "scalar-hkdf":
        raise _shape(f"{what}: alg must be 'scalar-hkdf'")
    _exact(stash["n"], NONCE_LEN, f"{what}.n")
    if len(b64u_bytes(stash["ct"], f"{what}.ct")) - TAG_LEN not in SEAL_V3_PKCS8:
        raise _shape(f"{what}.ct must hold an RSA-4096 PKCS#8 key")
    return dict(stash)


def checked_rsa(user, ec_jwk: dict, rsa: dict) -> dict:
    """The person's RSA key, as `put_keyset` / `add_rsa_key` take it — {public_jwk, binding:
    {sig_alg: "es256", by_kid, sig}, stash?} — checked: exactly RSA-4096 with e = 65537, and
    bound by the P-256 key `ec_jwk` (its es256 signature over `rsa_binding_msg`). Returns the
    model's fields."""
    from . import zk_endorse  # noqa: PLC0415 — zk_endorse imports zk

    if not isinstance(rsa, dict):
        raise _shape("rsa must be an object")
    try:
        crypto_registry.rsa_public(rsa.get("public_jwk"))
    except crypto_registry.ShapeError as exc:
        raise _shape(f"rsa.public_jwk: {exc}") from None
    jwk = {"kty": "RSA", "n": rsa["public_jwk"]["n"], "e": rsa["public_jwk"]["e"]}
    kid = crypto_registry.kid(jwk)
    ec_jkt = device_keys.thumbprint(ec_jwk)
    binding = rsa.get("binding")
    if (not isinstance(binding, dict) or set(binding) != {"sig_alg", "by_kid", "sig"}
            or binding["sig_alg"] != crypto_registry.ES256 or binding["by_kid"] != ec_jkt):
        raise _shape("rsa.binding must be {sig_alg: 'es256', by_kid: <your vault key's thumbprint>, sig}")
    if not zk_endorse.verify_p1363(rsa_binding_msg(user.pk, ec_jkt, kid).encode(), binding["sig"], ec_jwk):
        raise ZkError(422, "zk_bad_signature", "rsa.binding: your vault key's signature does not verify")
    stash = rsa.get("stash")
    return {"rsa_public_jwk": jwk, "rsa_kid": kid, "rsa_binding": dict(binding),
            "rsa_stash": check_rsa_stash(stash) if stash else {}}


def _settle_rsa(ks, rsa_fields: dict | None) -> None:
    """Apply `rsa_fields` (from `checked_rsa`) to a keyset whose P-256 key is final, and hold
    the invariant: a keyset with an RSA key has a v3 seal or a stash for every seal (else
    some seal would open the scalar but never the RSA key), and keeps the stash only while a
    v1 seal needs it. A v3 seal on a keyset with no RSA key is refused."""
    if rsa_fields is not None:
        if ks.rsa_kid and ks.rsa_kid != rsa_fields["rsa_kid"]:
            raise ZkError(409, "zk_rsa_key_exists",
                          "you already have an RSA key; it changes only with a new vault key (replace)")
        stash = rsa_fields["rsa_stash"] or ks.rsa_stash or {}
        if not ks.rsa_kid:
            ks.rsa_added_at = timezone.now()
        ks.rsa_public_jwk, ks.rsa_kid, ks.rsa_binding = (rsa_fields["rsa_public_jwk"], rsa_fields["rsa_kid"],
                                                         rsa_fields["rsa_binding"])
        ks.rsa_stash = stash
    versions = {seal_version(s) for s in ks.seals}
    if not ks.rsa_kid:
        if 3 in versions:
            raise _shape("a v3 seal carries your RSA key: send the RSA key with it")
        return
    if 1 not in versions:
        ks.rsa_stash = {}
    elif not ks.rsa_stash:
        raise ZkError(422, "zk_rsa_seal_required",
                      "every seal of a vault key with an RSA key must carry it (a v3 seal)")


def rsa_fields_cleared() -> dict:
    return {"rsa_public_jwk": {}, "rsa_kid": "", "rsa_binding": {}, "rsa_stash": {}, "rsa_added_at": None}


_RSA_FIELDS = ["rsa_public_jwk", "rsa_kid", "rsa_binding", "rsa_stash", "rsa_added_at"]


def add_rsa_key(user, *, rsa: dict) -> UserVaultKeyset:
    """Register the person's RSA key beside their P-256 one, with no passkey step-up: the
    binding (their P-256 key's signature) is what proves it theirs, so a stolen session can
    neither add nor change one. Once: a second, different RSA key is 409. The seals are not
    touched; the stash keeps the key reachable from every seal until each is v3."""
    with transaction.atomic():
        ks = UserVaultKeyset.objects.select_for_update().filter(user=user).first()
        if ks is None:
            raise ZkError(409, "zk_no_keyset", "set up your vault key first (Settings → Security)")
        _settle_rsa(ks, checked_rsa(user, ks.public_jwk, rsa))
        ks.save(update_fields=[*_RSA_FIELDS, "updated_at"])
    return ks


def device_targets(k) -> set[tuple[str, str]]:
    """The names a sealed entry for machine `k` may carry (zk-v3 §6: a device's target is the
    kid of the key the entry is sealed to): its ECDH thumbprint, and its RSA kid once a person
    approved that key."""
    out = {("device", k.ecdh_jkt)} if k.ecdh_jkt else set()
    if k.rsa_ready:
        out.add(("device", k.rsa_kid))
    return out


# ---- who may hold a wrap ---------------------------------------------------------

def eligible_device_keys(agent, facts=None) -> list:
    """ACTIVE device keys with an APPROVED ECDH key, on runners whose proof this
    agent's resolve accepts — the devices that can be (and, at the current kv,
    should be) wrapped to. A new ECDH key a person has not approved yet gets
    nothing, though its signing key stays active. `facts`: `device_keys.serving_facts`,
    which also keeps the answer (the keeper asks it for the pending targets and again for
    the endorsements)."""
    if facts is None:
        return list(eligible_device_keys_qs(agent))

    def read() -> list:
        ids = member_ids(agent, facts)
        return [k for k in serving_keys(agent, facts) if _works_for(k, ids)]

    return list(facts.once(("eligible-devices", agent.pk), read))


def _works_for(key, person_ids) -> bool:
    """`vault_members.devices_working_for`, of one key already read."""
    owner = key.runner.owner_id
    return owner in person_ids if owner is not None else key.approved_by_id in person_ids


def _serving_keys_qs(runners):
    return (RunnerDeviceKey.objects.filter(runner__in=runners, status=RunnerDeviceKey.ACTIVE,
                                           ecdh_approved_at__isnull=False)
            .exclude(ecdh_jkt="").select_related("runner__fleet", "runner__owner", "approved_by")
            .order_by("-created_at"))


def serving_keys(agent, facts) -> list:
    """The ACTIVE device keys with an approved ECDH key on the runners that serve `agent`
    (`device_keys.keys_for_agent`), read once per `facts`: who may hold the agent's vault
    key and its delegated entries are both narrowed from these. `prime` reads them for
    many agents at once."""
    def read() -> list:
        # Only a runner with a key can be one: asked of those, not of the whole fleet.
        keys = list(_serving_keys_qs(facts.runners))
        with_keys = {k.runner_id for k in keys}
        serving = {r.pk for r in facts.runners
                   if r.pk in with_keys and device_keys.runner_serves_agent(r, agent, facts)}
        return [k for k in keys if k.runner_id in serving]

    return facts.once(("serving-keys", agent.pk), read)


def prime(agents, facts) -> None:
    """Read, for all of `agents` at once, what a keeper asks of each (`serving_keys`,
    `eligible_members`, the endorsement rows and the wraps at the current kv), into
    `facts`: a fixed number of reads where one agent at a time cost a handful each.
    The answers are the same as asking each agent in turn."""
    agents = [a for a in {a.pk: a for a in agents}.values()]
    if not agents:
        return
    # Every key of the fleet in one read, then "does this runner serve this agent" asked
    # only of the runners that hold one: of every runner, it was runners x agents checks.
    keys = list(_serving_keys_qs(facts.runners))
    keyed = {k.runner_id for k in keys}
    with_keys = [r for r in facts.runners if r.pk in keyed]
    # Keys grouped by runner, people's keysets by person: matching each agent against
    # every key (or keyset) of the fleet was agents x keys, the poll's largest own cost.
    # (Each list keeps the read's order, as the one-agent `serving_keys` does.)
    at = {k.pk: i for i, k in enumerate(keys)}
    by_runner: dict = {}
    for k in keys:
        by_runner.setdefault(k.runner_id, []).append(k)
    for a in agents:
        mine = sorted((k for r in with_keys if device_keys.runner_serves_agent(r, a, facts) for k in by_runner[r.pk]),
                      key=lambda k: at[k.pk])
        facts.once(("serving-keys", a.pk), lambda mine=mine: mine)
    # Every agent's vault and its members in one go (inside `read_once`): the agents a
    # workspace vault serves are not the box's own, so nothing primed them before.
    vault_members.prime_vaults(agents)
    vault_members.prime([v for v in (vault_members.vault_for_agent(a) for a in agents) if v is not None])
    ids = {a.pk: member_ids(a, facts) for a in agents}
    keysets = list(UserVaultKeyset.objects.filter(user_id__in=set().union(*ids.values())).select_related("user"))
    order = {ks.pk: i for i, ks in enumerate(keysets)}
    by_user: dict = {}
    for ks in keysets:
        by_user.setdefault(ks.user_id, []).append(ks)
    for a in agents:
        rows = sorted((ks for uid in ids[a.pk] for ks in by_user.get(uid, ())), key=lambda ks: order[ks.pk])
        facts.once(("eligible-members", a.pk), lambda rows=rows: rows)
    ends: dict = {a.pk: [] for a in agents}
    for e in AgentVaultEndorsement.objects.filter(agent__in=agents).select_related("endorser"):
        ends[e.agent_id].append(e)
    for a in agents:
        facts.once(("endorsement-rows", a.pk), lambda rows=ends[a.pk]: rows)
    endorsers = {e.endorser_id for rows in ends.values() for e in rows}
    found = {ks.user_id: ks for ks in UserVaultKeyset.objects.filter(user_id__in=endorsers)} if endorsers else {}
    facts.once(("endorser-keys",), lambda: (frozenset(endorsers), found))
    wraps: dict = {a.pk: [] for a in agents}
    kv = {a.pk: a.zk_kv for a in agents}
    for w in AgentVaultWrap.objects.filter(agent__in=agents, kv__in=set(kv.values())):
        if w.kv == kv[w.agent_id]:
            wraps[w.agent_id].append(w)
    for a in agents:
        facts.once(("current-wraps", a.pk), lambda rows=wraps[a.pk]: rows)
    vaults = {a.pk: vault_members.vault_for_agent(a) for a in agents}
    items = engine.rotation_campaigns.live_items(vaults.values())
    for a in agents:
        v = vaults[a.pk]
        facts.once(("live-item", a.pk), lambda item=items.get(v.pk) if v is not None else None: item)


def member_ids(agent, facts=None) -> set[int]:
    """The members of the agent's vault, read once per `facts` when given."""
    return (facts.once(("vault-members", agent.pk), lambda: vault_members.agent_member_ids(agent)) if facts
            else vault_members.agent_member_ids(agent))


def eligible_device_keys_qs(agent, facts=None):
    """`eligible_device_keys` as a queryset, for a caller that only asks whether any exist."""

    ids = member_ids(agent, facts)
    return vault_members.devices_working_for(
        device_keys.keys_for_agent(agent, facts)
        .filter(status=RunnerDeviceKey.ACTIVE, ecdh_approved_at__isnull=False)
        .exclude(ecdh_jkt=""), ids)


def device_waits(agent, key) -> bool:
    """Is this active device key unable to read `agent`'s zero-knowledge values?

    kv 0 (born zero-knowledge, no vault key yet): when any stored value was not
    sealed to it. kv > 0: when it holds no wrap at the current kv. The one
    predicate behind "Give access" on the approve flow
    (`device_key_out.zk_agents_waiting_on`) and the vault health of an agent
    (`vault_health.machines_waiting`)."""
    return key.pk in devices_waiting(agent, [key])


def devices_waiting(agent, keys) -> set:
    """The pks of those of `keys` that `device_waits` — asked of many keys in one
    query, for a screen listing every machine."""
    from .zk_seal import sealed_targets  # cycle: agents.zk_seal -> agents.zk  # noqa: PLC0415

    keys = [k for k in keys if k.ecdh_jkt]
    if not keys:
        return set()
    if agent.zk_kv == 0:
        stored = [sealed_targets(v) for v in AgentCredential.objects.filter(agent=agent)
                  .exclude(value_zk="").exclude(account="delegated").values_list("value_zk", flat=True)]
        return {k.pk for k in keys if any(not (device_targets(k) & t) for t in stored)}
    wrapped = set(AgentVaultWrap.objects.filter(agent=agent, kv=agent.zk_kv, kind="device",
                                                device_key__in=keys).values_list("device_key_id", flat=True))
    return {k.pk for k in keys if k.pk not in wrapped}


def eligible_members(agent, facts=None) -> list:
    """Every member of the agent's vault with a vault keyset, as UserVaultKeyset rows
    (kept by `facts` when given, as `eligible_device_keys`)."""

    def read() -> list:
        return list(UserVaultKeyset.objects.filter(user_id__in=member_ids(agent, facts)).select_related("user"))

    return list(facts.once(("eligible-members", agent.pk), read)) if facts else read()


def has_recovery_seal(user_id) -> bool:
    """The person keeps ONE recovery code for their vault key (§4c)."""

    ks = UserVaultKeyset.objects.filter(user_id=user_id).first()
    return bool(ks) and any(s.get("alg") == "recovery" for s in ks.seals)


def _locked(agent):
    return engine.lock_row(Agent, agent.pk)


def _store(agent, facts=None) -> engine.Store:
    """The agent's vault, for the rules in `vault_engine`: its rows live on the agent.
    `facts`: `device_keys.serving_facts`, when asking about several agents."""

    def save_kv(kv: int) -> None:
        agent.zk_kv = kv
        agent.save(update_fields=["zk_kv", "updated_at"])

    return engine.Store(
        label=agent.slug, kv=agent.zk_kv,
        wrap_model=AgentVaultWrap, secret_model=AgentCredential, owner_kw={"agent": agent},
        eligible_devices=lambda: eligible_device_keys(agent, facts),
        eligible_members=lambda: eligible_members(agent, facts),
        role_of=lambda uid: vault_members.role_in(vault_members.vault_for_agent(agent), uid),
        vault_row=lambda: vault_members.vault_for_agent(agent),
        lock=lambda: _store(_locked(agent)), save_kv=save_kv,
        # A value may be sealed to its readers before the vault key exists, and by a secret
        # request's answerer who holds no copy of it (`set_values(take_sealed=True)`).
        accepts_sealed=True,
        device_scope=f"on a runner {agent.slug} routes to, working for a member of {agent.slug}'s vault",
        member_scope=f"{agent.slug}'s vault",
    )


# ---- the writes (the rules are vault_engine's, shared with a workspace vault) ----------

def enable(agent, *, kv: int, wraps: list, values: list, user) -> None:
    """Create the agent's first vault key, atomically: the wraps, every stored
    value re-encrypted under it, then the flag. An agent is zero-knowledge from
    birth at kv 0, "no vault key yet" (`born_zk`); this moves it to kv 1. The CLI may enable as its device before the owner has a
    keyset; the owner's member wrap is then granted later (decision)."""
    with transaction.atomic():
        engine.enable(_store(agent), kv=kv, wraps=wraps, values=values, user=user,
                      already=f"{agent.slug} is already zero-knowledge")


def set_values(agent, *, kv: int, values: list, user, take_sealed: bool = False) -> list[str]:
    """Upsert ciphertext values at the current kv (non-clobbering): `zk1` under the vault key.
    A value sealed to the agent's readers (`zks1`/`zks3`) is taken before the vault has a key
    (kv 0), and after only with `sealed` (`vault_engine.set_values`)."""
    return engine.set_values(_store(agent), kv=kv, values=values, user=user, take_sealed=take_sealed)


def add_wraps(agent, *, kv: int, wraps: list, user, only_new: bool = False) -> int:
    """Grant: add (or replace) device/member wraps at the current kv (`only_new`: a keeper)."""
    return engine.add_wraps(_store(agent), kv=kv, wraps=wraps, user=user, only_new=only_new)


def my_wrap(agent, user):
    """The caller's OWN member wrap at the current kv (their copy of the vault key), or None."""
    if not agent.zk_kv:
        return None
    return AgentVaultWrap.objects.filter(agent=agent, kv=agent.zk_kv, kind="member", user=user).first()


def current_member_wrap(agent, user):
    """The caller's member wrap at the current kv, while they are still a member of the
    agent's vault: who holds this may write a value as `zk1` under the vault key. None
    for anyone else (an old copy left with someone removed from the vault counts for
    nothing)."""
    wrap = my_wrap(agent, user)
    if wrap is None or getattr(user, "pk", None) not in member_ids(agent):
        return None
    return wrap


def add_own_device_wraps(agent, *, kv: int, wraps: list, user) -> int:
    """A member of the agent's vault hands the vault key to their OWN machine, from their
    own copy: no manager, keeper or owner in the way of a teammate's new laptop.

    Narrow on purpose, since the managers' grant (`add_wraps`) is the general path: the
    caller holds a member wrap at the current kv (so they already read everything this
    gives the machine), every wrap is a `device` wrap to an eligible machine that works for
    THEM, and a machine that already holds a copy is never replaced (`only_new`)."""
    if vault_members.not_a_person([user.pk]):
        raise ZkError(403, "not_a_person", "an agent's login is not a person, and grants no machine")
    if my_wrap(agent, user) is None:
        raise ZkError(409, "zk_no_copy",
                      f"you hold no copy of {agent.slug}'s current vault key, so you cannot pass it on; "
                      "a manager of the vault, or a keeper, grants your machine")
    mine = {str(k.pk) for k in eligible_device_keys(agent) if vault_members.person_of_device(k) == user.pk}
    for i, item in enumerate(wraps):
        if item.kind != "device" or str(item.target) not in mine:
            raise ZkError(403, "zk_not_your_machine",
                          f"wraps[{i}]: a member of {agent.slug}'s vault grants only their own approved "
                          "machine; a manager of the vault grants anyone else")
    return add_wraps(agent, kv=kv, wraps=wraps, user=user, only_new=True)


def rotate(agent, *, new_kv: int, wraps: list, values: list, user, keeper: bool = False,
           executed_by: str = "") -> None:
    """A fresh vault key: replace every wrap and every value atomically. `keeper`: a
    keeper's rotation (`vault_engine.rotate`); `executed_by`: who ran it, for a rotation
    campaign's record."""
    with transaction.atomic():
        engine.rotate(_store(agent), new_kv=new_kv, wraps=wraps, values=values, user=user, keeper=keeper,
                      executed_by=executed_by)
        vault = vault_members.vault_for_agent(agent)
        if vault is not None:
            settle_keeper_rotation(vault)


def settle_keeper_rotation(vault) -> None:
    """After any rotation: a vault marked for a keeper rotation (`Vault.keeper_rotate`) is
    done once no copy of its new key is to a machine the mark leaves out. A person's
    rotation that wrapped to one again leaves the mark, so a keeper still rotates."""
    if not vault.keeper_rotate:
        return
    kv = vault.agent.zk_kv if vault.agent_id else vault.kv
    rows = (AgentVaultWrap.objects.filter(agent_id=vault.agent_id) if vault.agent_id
            else VaultKeyWrap.objects.filter(vault=vault))
    still = set(rows.filter(kind="device", kv=kv, device_key__ecdh_jkt__in=vault.keeper_rotate)
                .values_list("device_key__ecdh_jkt", flat=True))
    left = [j for j in vault.keeper_rotate if j in still]
    if left != vault.keeper_rotate:
        vault.keeper_rotate = left
        vault.save(update_fields=["keeper_rotate"])


def forget_device_wraps(device_key, *, only: tuple[str, ...] | None = None, keep: tuple[str, ...] = ()) -> int:
    """A device's ECDH (or RSA) key changed: its wraps to the old key (bound to the old
    thumbprint) are useless — drop them; it shows as pending. `only`: drop just the wraps
    of those algs (an RSA key changed); `keep`: drop all but those (an ECDH key changed,
    and its RSA wraps still open)."""

    agent_rows = AgentVaultWrap.objects.filter(device_key=device_key)
    vault_rows = VaultKeyWrap.objects.filter(device_key=device_key)
    if only is not None:
        agent_rows, vault_rows = agent_rows.filter(wrap__alg__in=only), vault_rows.filter(wrap__alg__in=only)
    if keep:
        agent_rows, vault_rows = agent_rows.exclude(wrap__alg__in=keep), vault_rows.exclude(wrap__alg__in=keep)
    deleted, _ = agent_rows.delete()
    more, _ = vault_rows.delete()
    return deleted + more


def forget_member_wraps(user) -> int:
    """A person replaced their vault key: wraps to the old one are useless — in
    agent vaults and workspace vaults alike, so each shows them as pending again."""
    deleted, _ = AgentVaultWrap.objects.filter(kind="member", user=user).delete()
    more, _ = VaultKeyWrap.objects.filter(kind="member", user=user).delete()
    return deleted + more


# ---- reads ----------------------------------------------------------------------------

def pending_targets(agent, facts=None) -> list[dict]:
    """Eligible principals with no wrap at the current kv: who a member should
    grant to next. Before enable, every eligible principal (what enable wraps to).
    `facts`: `device_keys.serving_facts`, when asking about several agents."""
    store = _store(agent, facts)
    if facts is None:
        return engine.pending_targets(store, has_key=True)
    current = facts.once(("current-wraps", agent.pk), lambda: list(store.wraps().filter(kv=store.kv)))
    # The vault's live rotation item, read for every agent at once by `prime`.
    store._live_item = facts.once(("live-item", agent.pk), lambda: engine.rotation_campaigns.live_item_of(store))
    return engine.pending_targets(store, has_key=True, current=current)


def copies(agent) -> tuple[set[int], list[str]]:
    """Who holds the agent's CURRENT vault key and may pass it on now: the members with
    a copy, and the names of the machines (keepers) that hold one, serve the agent and
    work for a member. Empty before the vault has a key."""
    if not agent.zk_kv:
        return set(), []
    members = vault_members.agent_member_ids(agent)
    rows = list(AgentVaultWrap.objects.filter(agent=agent, kv=agent.zk_kv, kind__in=["member", "device"])
                .select_related("device_key__runner"))
    people = {w.user_id for w in rows if w.kind == "member" and w.user_id in members}
    machines = sorted({w.device_key.runner.name for w in rows
                       if w.kind == "device" and w.device_key.status == w.device_key.ACTIVE
                       and vault_members.person_of_device(w.device_key) in members
                       and device_keys.runner_serves_agent(w.device_key.runner, agent)})
    return people, machines


def state(agent, *, include_values: bool = False, facts=None) -> dict:
    """Everything a member's client needs to grant, rotate or recover. Wraps
    are public data; values are ciphertext and only included on request.
    `facts`: `device_keys.serving_facts`, when a keeper's poll asks it of several agents."""

    store = _store(agent, facts)
    if facts is not None:
        store._live_item = facts.once(("live-item", agent.pk), lambda: engine.rotation_campaigns.live_item_of(store))
    wraps = engine.wrap_rows(store)
    out = {
        "agent": agent.slug, "agent_id": str(agent.pk), "enabled": True,  # every agent is; kept for older clients
        "kv": agent.zk_kv, "wraps": wraps, "pending": pending_targets(agent, facts),
        "rotation_recommended": engine.rotation_recommended(wraps),
        # A rotation campaign's instruction to whoever holds the key (`rotation_campaigns`).
        "rotation": engine.rotation_campaigns.rotation_out(store),
        "values": None,
        # Server-minted values sealed to recipients (`zks1`), waiting for a
        # vault-key holder to re-encrypt them as `zk1` — names only.
        "sealed": sorted(AgentCredential.objects.filter(_sealed_q(), agent=agent)
                         .exclude(account="delegated").values_list("name", flat=True)),
        # Credentials a person delegated: names only, never ciphertext — no member may
        # read one, and none is under the vault key to settle or rotate (`accounts`).
        "delegated": sorted(AgentCredential.objects.filter(agent=agent, account="delegated")
                            .values_list("name", flat=True)),
    }
    if include_values:
        out["values"] = {c.name: c.value_zk for c in AgentCredential.objects.filter(agent=agent)
                         .exclude(account="delegated")}
    return out


def _sealed_q() -> Q:
    """A value sealed to recipients, in any of its forms (`zk_seal.is_sealed`)."""
    from .zk_seal import SEALED_PREFIXES  # noqa: PLC0415 — cycle: zk_seal imports zk

    q = Q()
    for prefix in SEALED_PREFIXES:
        q |= Q(value_zk__startswith=prefix)
    return q


def needs_wrap(values: dict) -> bool:
    """A device can read `zks1` values with its own key; only `zk1` values need
    the vault key, so only they make a missing wrap fatal."""
    return any(v.startswith(ZK_PREFIX) for v in values.values())


def resolve_payload(agent, device_key, wanted: set[str] | None) -> tuple[dict, dict | None]:
    """`(values, wrap)` for a resolve by `device_key`: the ciphertexts (`zk1`
    under the vault key, or `zks1` sealed to recipients — scoped by `?refs=` to
    the names asked for) and that device's wrap at the current kv, or None
    when it has none."""

    # A delegated entry never rides `values`: it goes only to a machine that runs the
    # agent, in the resolve's own `delegated` field (`accounts.resolve_payload`).
    qs = AgentCredential.objects.filter(agent=agent).exclude(value_zk="").exclude(account="delegated")
    if wanted is not None:
        qs = qs.filter(name__in=sorted(wanted))
    values = {c.name: c.value_zk for c in qs}
    w = (AgentVaultWrap.objects.filter(agent=agent, kv=agent.zk_kv, kind="device",
                                       device_key=device_key).first() if agent.zk_kv else None)
    if w is None and agent.zk_kv:
        w = fleet_copy(agent, device_key)
    return values, (w.wrap if w is not None else None)


def fleet_copy(agent, device_key):
    """A fleet member's copy of `agent`'s vault key, made from a sibling's: the wrap, or None.

    Every member of one fleet tree holds the same ECDH key (the tree's KMS key, which only
    the fleet's role can use), and a device wrap is bound to the ECDH key's thumbprint, not
    to the device row. So once a person has given the agent's key to ANY member, it opens
    on every other: the ciphertext is copied to this member's row, never opened, exactly as
    `fleets._give_wraps` copies a workspace vault's. Only from an ACTIVE key of a live runner
    of the SAME tree (fleet and tree) and owner, with the same ECDH thumbprint, at the
    agent's current kv. Without it every new or replacement member was a new machine to
    confirm, for every zero-knowledge agent (`vault_key_missing`)."""
    sibling = _fleet_sibling_wrap(agent, device_key)
    if sibling is None:
        return None
    wrap, _ = AgentVaultWrap.objects.get_or_create(
        agent=agent, kv=agent.zk_kv, kind=AgentVaultWrap.DEVICE, device_key=device_key,
        defaults={"wrap": sibling.wrap, "created_by": sibling.created_by})
    return wrap


def _fleet_sibling_wrap(agent, device_key):
    """The wrap `fleet_copy` would copy to `device_key`, or None. Reads only."""
    runner = device_key.runner
    if not device_key.ecdh_jkt or runner.fleet_id is None or device_key.status != RunnerDeviceKey.ACTIVE:
        return None
    return (AgentVaultWrap.objects
            .filter(agent=agent, kv=agent.zk_kv, kind=AgentVaultWrap.DEVICE,
                    device_key__ecdh_jkt=device_key.ecdh_jkt,
                    device_key__status=RunnerDeviceKey.ACTIVE,
                    device_key__runner__fleet_id=runner.fleet_id,
                    device_key__runner__fleet_tree_id=runner.fleet_tree_id,
                    device_key__runner__owner_id=runner.owner_id)
            .exclude(device_key=device_key).exclude(device_key__runner__status="retired")
            .order_by("-created_at").first())


def runner_can_open(agent, runner) -> bool:
    """Can `runner` open `agent`'s vault key now, or within minutes without a person?

    True for an agent with no vault key yet (kv 0: its values are sealed to readers, and a
    box skips one sealed to another reader rather than failing). Otherwise True when an
    active device key of the runner holds a wrap at the current kv, a fleet sibling holds
    one `fleet_copy` copies at resolve, or a keeper is about to grant it (`wrap_route` ==
    ``keeper``). False otherwise: its resolve is refused and a turn it runs fails without a
    session. Reads only; a routing error reads True, so this never blocks work the resolve
    itself would allow."""
    if not agent.zk_kv:
        return True
    keys = [k for k in RunnerDeviceKey.objects.filter(runner=runner, status=RunnerDeviceKey.ACTIVE)
            .select_related("runner") if k.ecdh_jkt]
    if not keys:
        return False
    if len(devices_waiting(agent, keys)) < len(keys):
        return True
    for key in keys:
        if _fleet_sibling_wrap(agent, key) is not None:
            return True
        try:
            if wrap_route(agent, key) == "keeper":
                return True
        except Exception:  # noqa: BLE001 - a routing hiccup must not refuse work
            return True
    return False


def _who(request) -> str:
    user = getattr(request, "user", None)
    return (getattr(user, "email", "") or "someone") if getattr(user, "is_authenticated", False) else "someone"


#: How long a keeper has to pass the key on after a machine is endorsed before the
#: agent's owner hears of it: keepers run every few minutes, so an hour of waiting means
#: none of them will (offline, or it does not trust the endorser).
KEEPER_GRACE = dt.timedelta(hours=1)


def chartered(agent, device_key) -> bool:
    """Has a person of the agent's organisation approved this machine's fleet for its
    vaults (a live `FleetCharter` naming its exact ECDH key)? Then a keeper that trusts
    them passes it the key (`canopy vault zk keep`), with nobody asked."""
    from apps.harness import fleet_charters  # noqa: PLC0415 — harness imports agents lazily
    from apps.harness.fleets import tree_root  # noqa: PLC0415 — as above

    if not device_key.ecdh_jkt or not device_key.runner.fleet_id:
        return False
    return bool(fleet_charters.covering(tree_root(agent.workspace_id), [device_key.ecdh_jkt]))


def wrap_route(agent, device_key) -> str:
    """Who can end a machine's wait for the vault key, i.e. who a refusal is for:

    * ``keeper`` — its exact key is endorsed (recently), or its fleet is chartered for
      the agent's organisation: a keeper grants it within minutes, with nobody asked.
      Nobody is told.
    * ``person`` — the person it works for holds a vault key, so they can endorse it
      themselves (Confirm access, passkey) and a keeper then grants it. Told: them.
    * ``admin`` — only an admin's grant reaches it (no ECDH key, its person holds no
      vault key, or an endorsement a keeper has sat on past `KEEPER_GRACE`). Told: the
      owner, as before.
    """
    from . import zk_endorse  # cycle: zk_endorse -> zk  # noqa: PLC0415

    if not device_key.ecdh_jkt:
        return "admin"
    if chartered(agent, device_key):
        return "keeper"
    if zk_endorse.endorsements_of_device([agent.pk], device_key.ecdh_jkt):
        newest = (AgentVaultEndorsement.objects
                  .filter(agent=agent, kind="device", target=device_key.ecdh_jkt, key_jkt=device_key.ecdh_jkt,
                          key_alg="")
                  .order_by("-created_at").values_list("created_at", flat=True).first())
        if newest is not None and timezone.now() - newest < KEEPER_GRACE:
            return "keeper"
        return "admin"
    person = vault_members.person_of_device(device_key)
    if person and UserVaultKeyset.objects.filter(user_id=person).exists():
        return "person"
    return "admin"


def device_wrap_missing(agent, request, device_key) -> str:
    """A box that should read this agent holds no wrap (409). Tells whoever can end
    the wait (`wrap_route`) — never the owner for a wait they cannot shorten — and
    returns the refusal's detail, written for the person in the failing session."""
    import logging

    machine = device_key.runner.name
    try:
        route = wrap_route(agent, device_key)
    except Exception:  # noqa: BLE001 - routing must not turn a 409 into a 500
        logging.getLogger(__name__).exception("zk wrap route failed for %s", agent.slug)
        route = "admin"
    turn_id = request.META.get("HTTP_X_CANOPY_TURN_ID", "")[:120]
    try:
        if route == "keeper":
            vault_alerts.wrap_waiting_for_keeper(agent, request, device_key=device_key)
        else:
            vault_alerts.raise_alert(
                agent, "zk-wrap-missing", user=request.user, runner=device_key.runner,
                request=request, turn_id=turn_id, route=route,
                device_key=device_key.pk,
                detail=(f"{_who(request)}'s machine {machine} "
                        f"({device_key.label or device_key.kind}) is approved, but it was never given "
                        f"{agent.slug}'s vault key (kv {agent.zk_kv}), so it cannot read {agent.slug}'s "
                        "secrets and that turn failed"
                        + ("" if device_key.ecdh_jkt else "; it has no ECDH key, so it must be re-enrolled first")
                        + ".")[:500])
    except Exception:  # noqa: BLE001 - an alert hiccup must not turn a 409 into a 500
        logging.getLogger(__name__).exception("zk wrap-missing alert failed for %s", agent.slug)
    if route != "keeper":
        try:
            # The unified alert, now: the person is told by its blocking notice (one per
            # machine, with the Confirm access button), not by a vault-alert email.
            from apps.attention.alerts import raise_now  # noqa: PLC0415 — zk loads before the app registry

            from .. import alerts_vault_key  # cycle: alerts_vault_key -> zk (wrap_route)  # noqa: PLC0415

            raised = alerts_vault_key.raise_for(device_key, timezone.now())
            if raised is not None:
                raise_now(alerts_vault_key.KIND, raised)
        except Exception:  # noqa: BLE001 - as above: the refusal stands whatever the alert does
            logging.getLogger(__name__).exception("vault_key_missing alert failed for %s", agent.slug)
    if route == "keeper":
        return (f"this machine ({machine}) is confirmed for {agent.slug} and a keeper passes it the "
                f"vault key (kv {agent.zk_kv}) within minutes; nothing to do, try again shortly")
    fleet_page = _fleet_page(device_key)
    if fleet_page:
        # A fleet's machines are let in together, once, on the fleet's page — never one by one.
        fleet = machine_names.fleet_name(device_key.runner)
        return (f"this machine ({machine}) is one of the {fleet} fleet, which has not "
                f"been given {agent.slug}'s vault key yet (kv {agent.zk_kv}). A manager of {agent.slug}'s vault "
                f"gives the whole fleet access once, with a passkey: {fleet_page} (Agents → Give access)")
    if route == "person":
        return (f"this machine ({machine}) has not been given {agent.slug}'s vault key yet (kv "
                f"{agent.zk_kv}). Its owner confirms it once: canopy-web Settings \u2192 Your runners "
                f"\u2192 {machine} \u2192 Give access or Confirm access, whichever its row shows (passkey). "
                "Nobody else needs to act")
    return (f"this device holds no vault-key wrap at kv {agent.zk_kv}; an admin of {agent.slug} "
            "must grant it (its owner has been emailed)")


def _fleet_page(device_key) -> str:
    """The Agents section of the fleet page when the key's runner is a fleet member, else ""."""
    from apps.harness import fleets  # noqa: PLC0415 — harness imports this module

    try:
        return fleets.agents_page_url(device_key.runner)
    except Exception:  # noqa: BLE001 — a link must not turn a 409 into a 500
        return ""


# ---- the person's own keyset ------------------------------------------------------------

MAX_SUCCESSIONS = 20
#: How far a succession's `issued_at` may be from now when it is stored.
SUCCESSION_SKEW = dt.timedelta(minutes=15)


def succession_msg(user_id, old_jkt: str, new_jkt: str, issued_at: str) -> str:
    """What a person's OLD vault key signs to vouch for their new one (browser `vault/zk.ts
    successionMsg`, canopy `vault_record.succession_msg`)."""
    return f"canopy-vault/v1/succession|{user_id}|{old_jkt}|{new_jkt}|{issued_at}"


def _succession(user, old_jwk: dict, new_jwk: dict, succession: dict | None) -> dict | None:
    """The stored link for `succession` ({issued_at, sig}) when the old key really signed
    it, for this person, now; else None (the change is then a fresh start)."""
    from . import zk_endorse  # noqa: PLC0415 — zk_endorse imports zk

    if not isinstance(succession, dict):
        return None
    issued_at, sig = str(succession.get("issued_at") or ""), str(succession.get("sig") or "")
    try:
        when = dt.datetime.fromisoformat(issued_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None or abs(timezone.now() - when) > SUCCESSION_SKEW:
        return None
    old_jkt, new_jkt = ecdh_es.jkt(old_jwk), ecdh_es.jkt(new_jwk)
    if not zk_endorse.verify_p1363(succession_msg(user.pk, old_jkt, new_jkt, issued_at).encode(), sig, old_jwk):
        return None
    return {"user_id": str(user.pk), "old_jkt": old_jkt, "new_jkt": new_jkt, "old_jwk": dict(old_jwk),
            "issued_at": issued_at, "sig": sig}


def _setup(how: str, seals: list, browser: str) -> dict:
    algs = {s.get("alg") for s in seals if isinstance(s, dict)}
    seal = "passkey" if "prf" in algs else "passphrase" if "2skd" in algs else ""
    return {"how": how, "seal": seal, "at": timezone.now().isoformat(), "browser": browser[:120]}


def put_keyset(user, *, public_jwk: dict, seals: list, replace: bool = False,
               succession: dict | None = None, browser: str = "", rsa: dict | None = None,
               app_copies: list[dict] | None = None, leave_app_data: bool = False):
    """Create or extend the caller's keyset. Changing the PUBLIC key is a new
    identity: it needs `replace`, and drops every member wrap to the old one
    (those agents then list the person as pending). With `succession` ({issued_at,
    sig}: the OLD key's signature over `succession_msg`), the change is recorded as
    vouched for: keepers then give the new key every vault the old one had, and no
    admin is asked. Without one it is a fresh start (`replaced_at`), which an admin
    must confirm. `browser` (a short description of the browser) is kept with how the
    key was set up, for that admin.

    `rsa` ({public_jwk, binding, stash?}, `checked_rsa`): the person's RSA key, bound by
    `public_jwk`. Kept when omitted; dropped with the P-256 key it was bound to, unless a
    new one comes with the new key (`_settle_rsa` holds the seal invariant).

    `app_copies` ([{vault_id, kv, wrap}]): with `replace`, the person's copies of apps' keys, wrapped to
    the new key and stored with it (`app_keys`); `leave_app_data` accepts losing data only they can open.

    A login that is not a person writes one only as an agent's TEST vault key
    (`login_test_key.check_keyset_write`): passphrase seals only, and a second one only
    as a `replace`, which drops everything the old key held (`login_test_key.drop_held`)."""
    from . import app_keys, login_test_key  # cycle: login_test_key -> zk (disable)  # noqa: PLC0415

    def _test_key_check(exists: bool) -> None:
        try:
            login_test_key.check_keyset_write(user, seals=seals or [], exists=exists, replace=replace)
        except login_test_key.NotAPerson as exc:
            raise ZkError(exc.status, exc.code, str(exc)) from exc

    _test_key_check(UserVaultKeyset.objects.filter(user=user).exists())
    try:
        jwk = device_keys.normalize_public_jwk(public_jwk)
    except device_keys.KeyError_ as exc:
        raise _shape(f"public_jwk: {exc}") from exc
    if not seals:
        raise _shape("at least one seal is required")
    if len(seals) > MAX_SEALS:
        raise _shape(f"at most {MAX_SEALS} seals")
    mine = set(Passkey.objects.filter(user=user).values_list("credential_id", flat=True))
    checked, creds = [], set()
    algs = [s.get("alg") if isinstance(s, dict) else None for s in seals]
    if algs.count("recovery") > 1:
        raise _shape("at most one recovery seal")
    if all(a == "recovery" for a in algs):
        raise _shape("a recovery seal needs a passkey or passphrase seal beside it")
    for i, s in enumerate(seals):
        seal = check_seal(s, f"seals[{i}]")
        if seal["alg"] != "prf":
            checked.append(seal)
            continue
        if seal["cred"] not in mine:
            raise ZkError(422, "zk_unknown_passkey", f"seals[{i}]: not one of your passkeys")
        if seal["cred"] in creds:
            raise _shape(f"seals[{i}]: a second seal for the same passkey")
        creds.add(seal["cred"])
        checked.append(seal)
    rsa_fields = checked_rsa(user, jwk, rsa) if rsa is not None else None
    with transaction.atomic():
        ks = UserVaultKeyset.objects.select_for_update().filter(user=user).first()
        _test_key_check(ks is not None)  # again under the lock: two first writes make one key
        if ks is not None and ks.public_jwk != jwk:
            if not replace:
                raise ZkError(409, "zk_keyset_exists",
                              "you already have a vault key; send replace: true to start a new one "
                              "(every agent must then grant you again)")
            app_keys.before_replace(user, app_copies or [], leave=leave_app_data)
            forget_member_wraps(user)
            if not login_test_key.is_person(user):
                # A test key's new key starts with nothing the old one was given.
                login_test_key.drop_held(user)
        if ks is None:
            ks = UserVaultKeyset(user=user, public_jwk=jwk, seals=checked,
                                 key_setup=_setup("first", checked, browser))
            _settle_rsa(ks, rsa_fields)
            ks.save()
        else:
            changed = ks.public_jwk != jwk
            if changed:
                link = _succession(user, ks.public_jwk, jwk, succession)
                if link is not None:
                    # Vouched for by the key it replaces: nothing for an admin to confirm.
                    ks.successions = [*(ks.successions or []), link][-MAX_SUCCESSIONS:]
                    ks.replaced_at = None
                    ks.key_setup = _setup("succession", checked, browser)
                else:
                    ks.replaced_at = timezone.now()
                    ks.key_setup = _setup("fresh", checked, browser)
                # The RSA key was bound to the old P-256 key: it goes with it.
                for field, value in rsa_fields_cleared().items():
                    setattr(ks, field, value)
            ks.public_jwk, ks.seals = jwk, checked
            _settle_rsa(ks, rsa_fields)
            ks.save(update_fields=["public_jwk", "seals", "replaced_at", "successions", "key_setup",
                                   *_RSA_FIELDS, "updated_at"])
            if changed:
                app_keys.after_replace(user, app_copies or [])
    return ks
