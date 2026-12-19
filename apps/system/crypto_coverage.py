"""The crypto coverage report: how many keys, wraps and sealed values each algorithm
protects, per vault, and how many sit on an algorithm the policy no longer allows.

This is what tells a rotation run what is left to do (docs/architecture/vault-crypto.md
§ Coverage): switching algorithm is a `CRYPTO_POLICY` change, then rotations until the
report's `disallowed` count is zero, then (and only then) enforcement of the new policy
on reads' neighbours — writers and key registration.

Counts only. It reads what canopy-web stores — public keys, wraps, the headers of
sealed values — never a plaintext (it holds none), and names a vault by its id.
`manage.py crypto_coverage` prints it as JSON.

What it counts, by the algorithm each stored object NAMES (or, for the formats that
name none, the one their format fixes):

  keys      people's vault keys (`UserVaultKeyset.public_jwk`), machines' ECDH keys
            (`RunnerDeviceKey.ecdh_public_jwk`, by policy principal), conversation keys
            (`SessionKey.public_jwk`): EC → "ecdh-es", RSA → "rsa-oaep-4096"
  wraps     every wrap of an agent's or workspace vault's key at its CURRENT kv
            (`AgentVaultWrap`, `VaultKeyWrap`) and of a conversation key
            (`SessionKeyWrap`), by its `alg` (recovery wraps are symmetric and left out)
  sealed    every recipient entry of a sealed value (`zks1` → ecdh-es, `zks2` → the
            hybrid, `zks3` → each entry's own alg) in an agent's credentials (delegated
            ones included, under their vault), sealed AWS keys and the AWS sessions sealed
            to a grant, chat secrets and connection envelopes
  conversations
            sensitive conversations: their keys by version and alg, rotations unfinished
            (more than one version kept, `key_rotation`), conversation-key wraps by alg
            (per version), messages by format (`cc1` → ecdh-es, `cc2` → hybrid, `cc3` → its
            alg), and files' sealed names (`cf1` / `cf2` / `cf3` → their alg) and blobs (by
            the format their stored object key's row names: the name's)
  rsa       who holds an RSA-4096 key yet (phase 2's gate): people with and without one,
            and with one still reachable through their P-256 scalar (`rsa_stash`, kept
            only while a seal made before it is not v3); active machines with an approved
            RSA key, one waiting for approval, and none, by where they say it lives; online
            runners whose canopy CLI reads zk-v3 (`canopy_release.VAULT_V3_MIN_CLI`)
  connections  connections v1 against v3 (docs/vault/connections-v3/): envelopes by format
            (`zks1` = v1, `zks3` = v3) with their entries by alg, statements by version, and
            writer authentication by kind (v1's static-static ECDH MAC, v3's signature alg).
            Their entries are also in `sealed_elsewhere.connections`, which the totals count.
  campaigns  active rotation campaigns and their progress (`rotation_campaigns.coverage`)
  downgrade_guard  whether every active runner's canopy CLI writes RSA, which
            `CRYPTO_REFUSE_DOWNGRADE` requires of every keeper while it is on
            (`rotation_campaigns.downgrade_readiness`)
"""
from __future__ import annotations

from collections import Counter, defaultdict

from apps.agents.credentials import rotation_campaigns, zk_seal
from apps.agents.models import (
    Agent,
    AgentAwsRoleRequest,
    AgentCredential,
    AgentVaultWrap,
    AwsSealedKey,
    Vault,
    VaultKeyWrap,
)
from apps.canopy_sessions import conversation_keys, key_rotation, private_attachments
from apps.canopy_sessions.models import Attachment, SessionKey, SessionKeyWrap, SessionSecret
from apps.common import crypto_policy, crypto_registry
from apps.connections.models import Connection
from apps.harness import canopy_release
from apps.harness.models import Runner, RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset

_LEGACY_SEALED_ALG = {zk_seal.SEALED_PREFIX: crypto_registry.ECDH_ES,
                      zk_seal.SEALED_V2_PREFIX: crypto_registry.ECDH_ES_MLKEM1024}


def _key_alg(jwk) -> str:
    kty = crypto_registry.declared_kty(jwk)
    return {"RSA": crypto_registry.RSA_OAEP_4096, "EC": crypto_registry.ECDH_ES}.get(kty, "unknown")


def sealed_entry_algs(value: str) -> list[tuple[str, str]]:
    """`[(kind, alg)]` for each recipient entry of a sealed value; [] for anything else."""
    if not zk_seal.is_sealed(value):
        return []
    try:
        body = zk_seal._body(value)
        legacy = _LEGACY_SEALED_ALG.get(value[:5])
        return [(r.get("kind", "?"), legacy or r.get("alg", "unknown")) for r in body["r"]]
    except (ValueError, KeyError, TypeError, zk_seal.ZkError):
        return [("?", "unreadable")]


class _Tally:
    """Counts by alg, and how many of them policy would refuse to write today."""

    def __init__(self):
        self.by_alg: Counter = Counter()
        self.disallowed = 0

    def add(self, alg: str, principals, n: int = 1) -> None:
        self.by_alg[alg] += n
        if not any(crypto_policy.allowed("kem", alg, p) for p in principals):
            self.disallowed += n

    def out(self) -> dict:
        return {"by_alg": dict(sorted(self.by_alg.items())), "disallowed": self.disallowed}


_CONNECTION_FORMATS = {zk_seal.SEALED_PREFIX: "v1", zk_seal.SEALED_V3_PREFIX: "v3"}
#: v1's writer authentication: a MAC per entry under a static-static P-256 ECDH secret.
V1_WRITER_MAC = "ecdh-es-hmac"


def connection_versions() -> dict:
    """Connections by wire version: what owners still have to re-share (v1 is P-256 throughout:
    canopy-web's KMS key, the statement's es256 signature, the writer MACs)."""
    envelopes, entries = Counter(), defaultdict(Counter)
    statements, writers = Counter(), Counter()
    rows = Connection.objects.values_list("sealed", "access_sealed", "sealed_sig", "access_sig", "statement")
    for sealed, access_sealed, sealed_sig, access_sig, statement in rows.iterator():
        for value in (sealed, access_sealed):
            if not value:
                continue
            version = _CONNECTION_FORMATS.get(value[:5], "other")
            envelopes[version] += 1
            for _kind, alg in sealed_entry_algs(value):
                entries[version][alg] += 1
        for sig in (sealed_sig, access_sig):
            if isinstance(sig, dict):
                writers[sig.get("sig_alg", "unknown") if sig.get("v") == 3 else V1_WRITER_MAC] += 1
        if isinstance(statement, dict):
            statements[f"v{statement.get('v', '?')}"] += 1
    return {"envelopes": dict(sorted(envelopes.items())),
            "entries": {v: dict(sorted(c.items())) for v, c in sorted(entries.items())},
            "statements": dict(sorted(statements.items())), "writers": dict(sorted(writers.items()))}


def _wrap_principal(w) -> tuple[str, ...]:
    if w.kind == "member":
        return (crypto_policy.PERSON,)
    return (crypto_policy.device_principal(w.device_key),) if w.device_key_id else crypto_policy.DEVICES


def rsa_holders() -> dict:
    """Who holds an RSA-4096 key: `people` {with, without, p256_reachable} and `machines`
    {approved, waiting, none, by_store}. Active machines with an ECDH key only (the ones a
    vault key can be wrapped to today)."""
    people = Counter()
    for kid, stash in UserVaultKeyset.objects.values_list("rsa_kid", "rsa_stash").iterator():
        people["with" if kid else "without"] += 1
        if kid and stash:
            people["p256_reachable"] += 1
    machines, by_store = Counter(), Counter()
    for dk in (RunnerDeviceKey.objects.filter(status=RunnerDeviceKey.ACTIVE).exclude(ecdh_jkt="")
               .only("status", "rsa_kid", "rsa_approved_at", "rsa_store", "ecdh_store").iterator()):
        state = "approved" if dk.rsa_ready else "waiting" if dk.rsa_waiting else "none"
        machines[state] += 1
        by_store[f"{dk.ecdh_store or '?'}/{dk.rsa_store or '-'}"] += 1
    # A stash is the RSA key under a P-256-derived key: what the end-state policy cannot keep.
    stash_disallowed = 0 if crypto_policy.allowed("kem", crypto_registry.ECDH_ES, crypto_policy.PERSON) \
        else people["p256_reachable"]
    # Online runners, by whether their canopy CLI reads zk-v3: a value is sealed zks3 only
    # when every machine among its readers does (`canopy_release.VAULT_V3_MIN_CLI`).
    runners = Counter()
    for health in Runner.objects.filter(status=Runner.ONLINE).values_list("health", flat=True).iterator():
        runners["reads_v3" if canopy_release.reads_vault_v3(health)
                else "unknown" if not canopy_release.reported(health) else "older"] += 1
    return {"runners": {k: runners[k] for k in ("reads_v3", "older", "unknown")},
            "people": {**{k: people[k] for k in ("with", "without", "p256_reachable")},
                       "disallowed": stash_disallowed},
            "machines": {**{k: machines[k] for k in ("approved", "waiting", "none")},
                         "by_store": dict(sorted(by_store.items()))}}


def attachment_algs():
    """`(prefix, alg)` for every sensitive file's people's copy: from its sealed name's
    header, never opened (`cf1` → ecdh-es, `cf2` → the hybrid, `cf3` → the alg it names)."""
    for value in (Attachment.objects.filter(sensitive=True).exclude(sealed_name__isnull=True)
                  .exclude(sealed_blob_key="").values_list("sealed_name", flat=True).iterator()):
        head = private_attachments.name_header(value)
        fixed = {private_attachments.NAME_PREFIX: crypto_registry.ECDH_ES,
                 private_attachments.NAME_PREFIX_V2: crypto_registry.ECDH_ES_MLKEM1024}.get(value[:4])
        yield value[:4], fixed or (str(head.get("alg", "unknown")) if head else "unreadable")


def conversation_key_versions() -> dict:
    """Conversation keys per version and alg: `{"1": {"ecdh-es": n, …}, "2": {…}}`."""
    out: dict[str, Counter] = defaultdict(Counter)
    for version, jwk in SessionKey.objects.values_list("version", "public_jwk").iterator():
        out[str(version)][_key_alg(jwk)] += 1
    return {v: dict(sorted(c.items())) for v, c in sorted(out.items(), key=lambda kv: int(kv[0]))}


def report() -> dict:
    """The whole report: `keys`, `vaults` (one row per vault with anything public-key in
    it), `conversations` and `connections`, each a `{"by_alg", "disallowed"}` tally, and
    `totals.disallowed`."""
    keys = {name: _Tally() for name in ("people", "machines", "conversations")}
    for jwk in UserVaultKeyset.objects.values_list("public_jwk", flat=True).iterator():
        keys["people"].add(_key_alg(jwk), (crypto_policy.PERSON,))
    for dk in RunnerDeviceKey.objects.filter(status=RunnerDeviceKey.ACTIVE).exclude(ecdh_jkt="").iterator():
        keys["machines"].add(_key_alg(dk.ecdh_public_jwk), (crypto_policy.device_principal(dk),))
    for jwk in SessionKey.objects.values_list("public_jwk", flat=True).iterator():
        keys["conversations"].add(_key_alg(jwk), (crypto_policy.CONVERSATION,))

    vaults: dict[str, dict[str, _Tally]] = defaultdict(lambda: {"wraps": _Tally(), "sealed": _Tally()})
    agent_vault = dict(Vault.objects.filter(kind=Vault.AGENT).values_list("agent_id", "id"))

    def vault_of_agent(agent_id) -> str:
        return f"vault:{agent_vault[agent_id]}" if agent_id in agent_vault else f"agent:{agent_id}"

    current_kv = dict(Agent.objects.filter(zk_kv__gt=0).values_list("pk", "zk_kv"))
    for w in (AgentVaultWrap.objects.exclude(kind="recovery").select_related("device_key").iterator()):
        if current_kv.get(w.agent_id) == w.kv:
            vaults[vault_of_agent(w.agent_id)]["wraps"].add(w.wrap.get("alg", "unknown"), _wrap_principal(w))
    ws_kv = dict(Vault.objects.filter(kind=Vault.WORKSPACE).values_list("pk", "kv"))
    for w in VaultKeyWrap.objects.exclude(kind="recovery").select_related("device_key").iterator():
        if ws_kv.get(w.vault_id) == w.kv:
            vaults[f"vault:{w.vault_id}"]["wraps"].add(w.wrap.get("alg", "unknown"), _wrap_principal(w))
    for agent_id, value in AgentCredential.objects.filter(value_zk__startswith="zks").values_list(
            "agent_id", "value_zk").iterator():
        for kind, alg in sealed_entry_algs(value):
            vaults[vault_of_agent(agent_id)]["sealed"].add(alg, crypto_policy.sealed_entry_principals(kind))

    other = {name: _Tally() for name in ("aws_sealed_keys", "aws_sessions", "chat_secrets", "connections")}
    sources = (("aws_sealed_keys", AwsSealedKey.objects.values_list("value_zk", flat=True)),
               ("aws_sessions", AgentAwsRoleRequest.objects.exclude(sealed_session="")
                .values_list("sealed_session", flat=True)),
               ("chat_secrets", SessionSecret.objects.values_list("value_zk", flat=True)),
               ("connections", Connection.objects.exclude(sealed="").values_list("sealed", flat=True)),
               ("connections", Connection.objects.exclude(access_sealed="").values_list("access_sealed", flat=True)))
    for name, qs in sources:
        for value in qs.iterator():
            for kind, alg in sealed_entry_algs(value):
                other[name].add(alg, crypto_policy.sealed_entry_principals(kind))

    conv = {"wraps": _Tally(), "messages": _Tally(), "attachment_names": _Tally(), "attachment_blobs": _Tally()}
    for wrap in SessionKeyWrap.objects.values_list("wrap", flat=True).iterator():
        conv["wraps"].add((wrap or {}).get("alg", "unknown"), (crypto_policy.PERSON,))
    for alg, n in conversation_keys.message_algs().items():
        conv["messages"].add(alg, (crypto_policy.CONVERSATION,), n)
    for _prefix, alg in attachment_algs():
        conv["attachment_names"].add(alg, (crypto_policy.CONVERSATION,))
        # A file's two copies are sealed together, to the same key, and swapped together.
        conv["attachment_blobs"].add(alg, (crypto_policy.CONVERSATION,))

    out = {
        "policy": crypto_policy.policy(),
        # Rotation campaigns under way, and whether the downgrade guard may be turned on.
        "campaigns": rotation_campaigns.coverage(),
        "downgrade_guard": rotation_campaigns.downgrade_readiness(),
        "rsa": rsa_holders(),
        "keys": {k: t.out() for k, t in keys.items()},
        "vaults": {v: {k: t.out() for k, t in parts.items()} for v, parts in sorted(vaults.items())},
        "sealed_elsewhere": {k: t.out() for k, t in other.items()},
        "connections": connection_versions(),
        "conversations": {**{k: t.out() for k, t in conv.items()},
                          "key_versions": conversation_key_versions(), **key_rotation.coverage()},
    }
    out["totals"] = {"disallowed": (
        sum(t.disallowed for t in keys.values()) + sum(t.disallowed for t in other.values())
        + sum(t.disallowed for t in conv.values()) + out["rsa"]["people"]["disallowed"]
        + sum(t.disallowed for parts in vaults.values() for t in parts.values()))}
    return out
