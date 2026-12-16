"""Canopy connections v3 (algorithm-agile, RSA-4096) — REFERENCE implementation + test-vector
generator.

Normative definition of the bytes a v3 connection's envelopes, grant statement and writer
signatures carry. Every implementation (canopy-web's checks and reader in
apps/connections/wire_v3.py and server_tokens.py, the canopy CLI, the browser) must agree with
`connections_v3_vectors.json`. It is connections v1 (docs/vault/zk-v1/connections_v1_reference.py)
with zk-v3's registry (docs/vault/zk-v3/zk_v3_reference.py, imported by path below) in place of
fixed P-256. What this file does not mention is v1's. Design: docs/architecture/vault-crypto.md
§ Connections.

1. BINDING, as v1: "connection:{uuid}", the agent-id slot of every derivation.

2. ENVELOPES. Two zk-v3 §6 "zks3" values per connection, both at kv = 0, names "refresh"
   (`sealed`) and "access" (`access_sealed`). The PLAINTEXTS are v1's exactly, "v": 1 included:
   only the container changed. Each entry's info is zk-v3's
     v3_info("canopy-vault/v1/seal-value|{binding}|{name}|0|{kind}:{target}", alg)
   and its aad zk-v1's "canopy-vault/v1/value|{binding}|{name}|0".
   Recipients:
     kind "device", target = kid of the key the entry is sealed to: a machine's RSA key, or
                    canopy-web's RSA recipient key (§3's canopy_web). A machine with no RSA
                    key yet takes an "ecdh-es" entry to its P-256 key (target = its jkt) while
                    the migration policy allows it.
     kind "member", target = the owner's user id, sealed to the owner's RSA key (zk-v3 §4).
   owner_key in the plaintext is unchanged: the jkt of the owner's P-256 person key, which
   names their keyset; zk-v3 §4's binding makes the RSA key theirs.
   sealed_digest = sha256_hex(utf8(stored value)), the compare-and-swap token, as v1.

3. GRANT STATEMENT v3, signed by the owner's RSA person key:
     st  = {"account_id", "agents", "connection", "endorsers", "my_computers", "version"  as v1,
            "v": 3,
            "sig_alg": "rsa-pss-4096"        the registry signature the statement is signed with,
            "by_kid":  kid of the owner's RSA key that signs (a reader takes the key from the
                       owner's keyset, whose P-256 key owner_key names, through zk-v3 §4's
                       binding — never from the statement),
            "my_computers": kids of the machines' keys (their RSA kid, or a P-256 jkt for a
                       machine still on ecdh-es), sorted, unique,
            "endorsers": jkts of person P-256 keys, as v1 (a person's identity; their RSA key
                       follows by binding), sorted, unique, at most 64,
            OPTIONAL, both or neither:
            "canopy_web":        kid of canopy-web's RSA recipient key (KMS RSA_4096
                                 ENCRYPT_DECRYPT) that may be served this connection's secrets,
            "canopy_web_signer": kid of canopy-web's RSA signing key (KMS RSA_4096 SIGN_VERIFY)
                                 that signs what canopy-web writes (§4)}
           Each kid is a 43-char b64u RFC 7638 thumbprint; "", null or any other form is refused.
     msg = "canopy-connections/v3/grant|" + json.dumps(st, sort_keys=True, separators=(",", ":"),
           ensure_ascii=True), UTF-8
     sig = b64u(RSASSA-PSS-SHA256, MGF1-SHA-256, salt 32 (zk-v3 §7's "rsa-pss-4096")), 512 bytes
   sig_alg and by_kid are inside the signed bytes, so neither can be swapped. A v1 statement
   ("v": 1) keeps v1's message and its es256 signature; a reader dispatches on "v".
   Who may vouch, as v1, with zk-v3 §7 endorsements: a device outside my_computers is allowed
   only by a valid endorsement v3 of its exact key (kind=device, target=key_kid=its kid,
   key_alg = what the key receives) for an agent in st.agents, by a person whose P-256 jkt is
   owner_key or in st.endorsers (an rsa-pss-4096 endorsement through that person's binding).

4. WRITER SIGNATURE (replaces v1's writer MACs). Beside each envelope, a writer stores
     sig = {"v": 3, "by": {"kind", "target", "public_jwk"}, "sig_alg", "expect", "entries", "sig"}
       by.kind "member": target = the owner's user id, public_jwk = the owner's RSA key
       by.kind "device": a machine: target = kid(public_jwk), its own key
                         canopy-web: target = st.canopy_web, public_jwk = the key st.canopy_web_signer
                         names (kid(public_jwk) == canopy_web_signer)
       expect  = sealed_digest this write replaces, or ""
       entries = [{"kind", "target", "digest"}] — one per entry of the zks3 body AS WRITTEN,
                 sorted by (kind, target); digest = sha256_hex(json.dumps(entry, sort_keys=True,
                 separators=(",", ":"))) (v1's entry_digest)
       msg = "canopy-connections/v3/envelope|" + json.dumps({"binding", "by", "entries",
             "expect", "name", "sig_alg", "v": 3}, sort_keys=True, separators=(",", ":"),
             ensure_ascii=True)
       sig = b64u(signature under sig_alg by the writer's key): "rsa-pss-4096" for an RSA key,
             "es256" (P1363 r||s) only for a machine that has no RSA key yet
   A reader: finds its own entry, recomputes its digest, requires (kind, target, digest) to be
   in `entries`, decides from the statement whether `by` may write (the owner; canopy-web when
   the statement names both its kids; a machine in my_computers or vouched for, §3), checks
   kid(by.public_jwk) against what it trusts, and verifies `sig`. Dropping a recipient (zk-v1
   keep_only) leaves the signature valid: `entries` lists every entry written, and a reader only
   needs its own. canopy-web, which holds no envelope key, can check every v3 writer signature
   when it is stored (it could check no v1 MAC).

   WHY A SIGNATURE. v1's MAC is static-static ECDH between the writer's and each recipient's
   P-256 key. RSA has no key agreement, so with RSA recipients there is no shared secret to MAC
   with; a signature is the RSA form of "this writer wrote this", made once per write instead of
   once per recipient. A KMS RSA key either decrypts or signs, never both, so canopy-web holds
   two keys: the recipient (ENCRYPT_DECRYPT, RSAES_OAEP_SHA_256) and the signer (SIGN_VERIFY,
   RSASSA_PSS_SHA_256, which is "rsa-pss-4096"). A person's and a machine's one RSA key does
   both (zk-v3 §0).

THE VECTORS: RSA keys come from zk-v3's `rsa_key_from_label` and are carried in full; OAEP
seeds and PSS salts are pinned here only (zk-v3 § THE VECTORS). Other implementations check the
decrypt / verify side: open each entry to the plaintext, accept each signature, and refuse it
once a signed field changes.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path


def _load_zk_v3():
    path = Path(__file__).resolve().parent.parent / "zk-v3" / "zk_v3_reference.py"
    spec = importlib.util.spec_from_file_location("zk_v3_reference", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


zk3 = _load_zk_v3()
b64u, unb64u, kid = zk3.b64u, zk3.unb64u, zk3.kid
ALG_RSA_OAEP, ALG_ECDH_ES, SIG_RSA_PSS, SIG_ES256 = zk3.ALG_RSA_OAEP, zk3.ALG_ECDH_ES, zk3.SIG_RSA_PSS, zk3.SIG_ES256

STATEMENT_PREFIX = "canopy-connections/v3/grant|"
ENVELOPE_PREFIX = "canopy-connections/v3/envelope|"
KV = 0
STATEMENT_VERSION = 4
_KID = re.compile(r"[A-Za-z0-9_-]{43}")


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


def binding_id(connection_uuid: str) -> str:
    return f"connection:{connection_uuid.lower()}"


def sealed_digest(stored: str) -> str:
    return hashlib.sha256(stored.encode()).hexdigest()


# --- 3. grant statement ----------------------------------------------------------------------
def kid_ok(value) -> bool:
    return isinstance(value, str) and _KID.fullmatch(value) is not None


def statement_msg(st: dict) -> bytes:
    return (STATEMENT_PREFIX + canonical(st)).encode()


def sign_statement(st: dict, owner_priv, *, pss_salt: bytes | None = None) -> str:
    if st["sig_alg"] != SIG_RSA_PSS or st["by_kid"] != kid(zk3.rsa_jwk(owner_priv.public_key())):
        raise ValueError("a v3 statement is signed rsa-pss-4096 by the key by_kid names")
    return b64u(zk3.sign(SIG_RSA_PSS, owner_priv, statement_msg(st).decode(), pss_salt=pss_salt))


def verify_statement(st: dict, sig: str, owner_rsa_jwk: dict) -> bool:
    """`owner_rsa_jwk` is the key the READER holds for the owner, never one from `st`."""
    if st.get("v") != 3 or st.get("sig_alg") != SIG_RSA_PSS or st.get("by_kid") != kid(owner_rsa_jwk):
        return False
    if ("canopy_web" in st) != ("canopy_web_signer" in st):
        return False
    if "canopy_web" in st and not (kid_ok(st["canopy_web"]) and kid_ok(st["canopy_web_signer"])):
        return False
    return zk3.verify(SIG_RSA_PSS, owner_rsa_jwk, statement_msg(st).decode(), unb64u(sig))


# --- 2. envelopes ----------------------------------------------------------------------------
def sealed_entries(stored: str) -> list[dict]:
    if not stored.startswith(zk3.SEALED_V3_PREFIX):
        raise ValueError("not a zks3 value")
    return json.loads(unb64u(stored[len(zk3.SEALED_V3_PREFIX):]))["r"]


# --- 4. writer signature ---------------------------------------------------------------------
def entry_digest(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def signed_entries(stored: str) -> list[dict]:
    return sorted(({"kind": e["kind"], "target": e["target"], "digest": entry_digest(e)}
                   for e in sealed_entries(stored)), key=lambda e: (e["kind"], e["target"]))


def envelope_msg(binding: str, name: str, by: dict, sig_alg: str, expect: str, entries: list[dict]) -> str:
    return ENVELOPE_PREFIX + canonical({"binding": binding, "by": by, "entries": entries, "expect": expect,
                                        "name": name, "sig_alg": sig_alg, "v": 3})


def writer_sig(binding, name, expect, stored, writer_priv, by_kind, by_target, *, pss_salt=None) -> dict:
    """The sig stored beside an envelope, by the writer's RSA key."""
    by = {"kind": by_kind, "target": by_target, "public_jwk": zk3.rsa_jwk(writer_priv.public_key())}
    entries = signed_entries(stored)
    msg = envelope_msg(binding, name, by, SIG_RSA_PSS, expect, entries)
    return {"v": 3, "by": by, "sig_alg": SIG_RSA_PSS, "expect": expect, "entries": entries,
            "sig": b64u(zk3.sign(SIG_RSA_PSS, writer_priv, msg, pss_salt=pss_salt))}


def verify_writer_sig(binding, name, stored, sig: dict, kind: str, target: str, trusted_writer_kid: str) -> bool:
    """The recipient `(kind, target)`'s check: its own entry is listed, the writer's key is the
    one the reader trusts (`trusted_writer_kid`, from the statement), and the signature verifies."""
    if sig.get("v") != 3 or kid(sig["by"]["public_jwk"]) != trusted_writer_kid:
        return False
    mine = next(e for e in sealed_entries(stored) if (e["kind"], e["target"]) == (kind, target))
    if {"kind": kind, "target": target, "digest": entry_digest(mine)} not in sig["entries"]:
        return False
    msg = envelope_msg(binding, name, sig["by"], sig["sig_alg"], sig["expect"], sig["entries"])
    return zk3.verify(sig["sig_alg"], sig["by"]["public_jwk"], msg, unb64u(sig["sig"]))


def keep_only(stored: str, allowed: set) -> str:
    body = json.loads(unb64u(stored[len(zk3.SEALED_V3_PREFIX):]))
    body["r"] = [r for r in body["r"] if (r["kind"], r["target"]) in allowed]
    return zk3.SEALED_V3_PREFIX + b64u(compact(body).encode())


# --- vectors ---------------------------------------------------------------------------------
def _must_fail(*checks) -> None:
    for check in checks:
        try:
            ok = check()
        except Exception:  # noqa: BLE001 — any failure is the point
            continue
        if ok is False:
            continue
        raise AssertionError("binding not enforced")


def vectors() -> dict:
    connection = "0f8e3c2a-5b1d-4e7f-9a60-3c2b1d0e9f87"
    binding = binding_id(connection)
    owner_user_id = "7"
    account_id = "00D000000000001AAA/005000000000001AAA"
    h = zk3._h

    # The owner's RSA person key and a software machine's RSA key are zk-v3's own test keys;
    # canopy-web's two KMS keys are made here. A Secure Enclave machine still on P-256 (zk-v1's
    # device key) shows a mixed set.
    labels = {"owner": "test-rsa-user", "machine": "test-rsa-device",
              "canopy_web": "test-rsa-canopy-web-connections", "canopy_web_signer": "test-rsa-canopy-web-signer"}
    keys = {k: zk3.rsa_key_from_label(v) for k, v in labels.items()}
    jwks = {k: zk3.rsa_jwk(p.public_key()) for k, p in keys.items()}
    kids = {k: kid(j) for k, j in jwks.items()}
    owner_ec = zk3._ec("3c" * 32)  # the owner's P-256 person key (zk-v3's ec_user): owner_key names it
    owner_key = kid(zk3.ec_jwk(owner_ec.public_key()))
    se = zk3._ec("1f" * 32)
    se_jwk = zk3.ec_jwk(se.public_key())
    se_kid = kid(se_jwk)
    endorsers = sorted(kid(zk3.ec_jwk(zk3._ec(x * 32).public_key())) for x in ("ad", "be"))

    plaintext = compact({
        "v": 1, "provider": "salesforce", "refresh_token": "5Aep861-test-refresh-token",
        "client_id": "3MVG9-test-client-id", "login_host": "login.salesforce.com",
        "instance_url": "https://acme.my.salesforce.com", "account_id": account_id,
        "owner_key": owner_key, "issued_at": 1793500000, "scopes": "api refresh_token id",
        "statement_floor": STATEMENT_VERSION})
    access_plaintext = compact({
        "v": 1, "access_token": "00D-test-access-token", "expires_at": 1793501800,
        "instance_url": "https://acme.my.salesforce.com", "account_id": account_id, "scope": "api refresh_token id",
        "owner_key": owner_key, "statement_floor": STATEMENT_VERSION})

    # 2. the refresh envelope: the machine, canopy-web and the owner by RSA, the Enclave box by ecdh-es.
    recipients = [
        (ALG_RSA_OAEP, "device", kids["machine"], jwks["machine"], keys["machine"]),
        (ALG_RSA_OAEP, "device", kids["canopy_web"], jwks["canopy_web"], keys["canopy_web"]),
        (ALG_ECDH_ES, "device", se_kid, se_jwk, se),
        (ALG_RSA_OAEP, "member", owner_user_id, jwks["owner"], keys["owner"]),
    ]
    pins = []
    for i, (alg, kind, target, _, _) in enumerate(recipients):
        nonce = h(f"test-connections-v3-nonce-{i}", 12)
        if alg == ALG_RSA_OAEP:
            pins.append({"nonce": nonce, "secret": h(f"test-connections-v3-oaep-secret-{i}"),
                         "oaep_seed": h(f"test-connections-v3-oaep-seed-{i}")})
        else:
            pins.append({"nonce": nonce, "ephemeral": zk3._ec("e5" * 32)})
    sealed = zk3.seal_value(plaintext, binding, "refresh", KV, [r[:4] for r in recipients], pins)
    for _, kind, target, _, priv in recipients:
        assert zk3.open_sealed_value(sealed, binding, "refresh", kind, target, priv) == plaintext
    _must_fail(lambda: zk3.open_sealed_value(sealed, binding_id("00000000-0000-4000-8000-000000000000"),
                                             "refresh", "device", kids["canopy_web"], keys["canopy_web"]),
               lambda: zk3.open_sealed_value(sealed, binding, "access", "device", kids["canopy_web"],
                                             keys["canopy_web"]),
               lambda: zk3.open_sealed_value(sealed, binding, "refresh", "device", kids["canopy_web"],
                                             keys["canopy_web_signer"]))
    entries = sealed_entries(sealed)
    cw_entry = next(e for e in entries if e["target"] == kids["canopy_web"])
    cw_info = zk3.seal_info(binding, "refresh", KV, "device", kids["canopy_web"], ALG_RSA_OAEP)
    cw_secret = keys["canopy_web"].decrypt(unb64u(cw_entry["wk"]), zk3._oaep())
    cw_kek = zk3.rsa_kek(cw_secret, unb64u(cw_entry["wk"]), kids["canopy_web"], cw_info)

    # 4. writer signatures: a machine's write-back, the owner's browser at share, and canopy-web's
    # refresh (signed by its signing key, while its entry is sealed to its recipient key).
    device_expect = sealed_digest("zks3:the-envelope-this-write-replaces")
    member_expect = sealed_digest("zks1:canopy-web-first-seal")
    cw_expect = sealed_digest("zks3:the-access-envelope-before-this-refresh")
    device_sig = writer_sig(binding, "refresh", device_expect, sealed, keys["machine"], "device", kids["machine"],
                            pss_salt=h("test-connections-v3-pss-device"))
    member_sig = writer_sig(binding, "refresh", member_expect, sealed, keys["owner"], "member", owner_user_id,
                            pss_salt=h("test-connections-v3-pss-member"))
    cw_sig = writer_sig(binding, "refresh", cw_expect, sealed, keys["canopy_web_signer"], "device",
                        kids["canopy_web"], pss_salt=h("test-connections-v3-pss-canopy-web"))
    trusted = {"device": kids["machine"], "member": kids["owner"], "canopy_web": kids["canopy_web_signer"]}
    for sig, who in ((device_sig, "device"), (member_sig, "member"), (cw_sig, "canopy_web")):
        for _, kind, target, _, _ in recipients:
            assert verify_writer_sig(binding, "refresh", sealed, sig, kind, target, trusted[who])
        e = sig["entries"][0]
        _must_fail(
            lambda: verify_writer_sig(binding, "access", sealed, sig, "member", owner_user_id, trusted[who]),
            lambda: verify_writer_sig(binding_id("00000000-0000-4000-8000-000000000000"), "refresh", sealed, sig,
                                      "member", owner_user_id, trusted[who]),
            lambda: verify_writer_sig(binding, "refresh", sealed, {**sig, "expect": ""}, "member", owner_user_id,
                                      trusted[who]),
            lambda: verify_writer_sig(binding, "refresh", sealed, {**sig, "entries": sig["entries"][1:]},
                                      e["kind"], e["target"], trusted[who]),
            lambda: verify_writer_sig(binding, "refresh", sealed, {**sig, "by": {**sig["by"], "target": "x"}},
                                      "member", owner_user_id, trusted[who]),
            lambda: verify_writer_sig(binding, "refresh", sealed, {**sig, "sig_alg": SIG_ES256}, "member",
                                      owner_user_id, trusted[who]),
            lambda: verify_writer_sig(binding, "refresh", sealed, sig, "member", owner_user_id, kids["owner"]
                                      if who != "member" else kids["machine"]))
    # keep_only: dropping recipients leaves every kept reader's check valid.
    kept = keep_only(sealed, {("device", kids["canopy_web"]), ("member", owner_user_id)})
    assert verify_writer_sig(binding, "refresh", kept, device_sig, "device", kids["canopy_web"], kids["machine"])
    assert verify_writer_sig(binding, "refresh", kept, member_sig, "member", owner_user_id, kids["owner"])

    # 3. the grant statement, signed by the owner's RSA key; then the same naming canopy-web's two keys.
    statement = {"account_id": account_id, "agents": ["12", "40"], "by_kid": kids["owner"],
                 "connection": connection, "endorsers": endorsers, "my_computers": sorted([kids["machine"], se_kid]),
                 "sig_alg": SIG_RSA_PSS, "v": 3, "version": STATEMENT_VERSION}
    statement_sig = sign_statement(statement, keys["owner"], pss_salt=h("test-connections-v3-pss-statement"))
    assert verify_statement(statement, statement_sig, jwks["owner"])
    for bad in ({**statement, "agents": ["12"]}, {**statement, "version": 5}, {**statement, "my_computers": []},
                {**statement, "connection": "x"}, {**statement, "endorsers": []}, {**statement, "v": 1},
                {**statement, "sig_alg": SIG_ES256}, {**statement, "by_kid": kids["machine"]}):
        assert not verify_statement(bad, statement_sig, jwks["owner"]), "statement binding not enforced"
    assert not verify_statement(statement, statement_sig, jwks["machine"])
    cw_statement = {**statement, "canopy_web": kids["canopy_web"], "canopy_web_signer": kids["canopy_web_signer"]}
    cw_statement_sig = sign_statement(cw_statement, keys["owner"], pss_salt=h("test-connections-v3-pss-statement-cw"))
    assert verify_statement(cw_statement, cw_statement_sig, jwks["owner"])
    assert not verify_statement(cw_statement, statement_sig, jwks["owner"]), "canopy_web not signed"
    cw_must_fail = {"empty": {**cw_statement, "canopy_web": ""},
                    "malformed": {**cw_statement, "canopy_web": kids["canopy_web"][:-1] + "="},
                    "null": {**cw_statement, "canopy_web_signer": None},
                    "only_recipient": {k: v for k, v in cw_statement.items() if k != "canopy_web_signer"},
                    "only_signer": {k: v for k, v in cw_statement.items() if k != "canopy_web"}}
    for bad in cw_must_fail.values():
        assert not verify_statement(bad, sign_statement(bad, keys["owner"], pss_salt=h("x")), jwks["owner"])

    def key_out(name):
        return {"label": labels[name], "kid": kids[name], "public_jwk": jwks[name],
                "private_jwk": zk3.rsa_private_jwk(keys[name]), "pkcs8_b64u": zk3._pkcs8(keys[name])}

    return {
        "format": "canopy-connections/v3",
        "keys": {name: key_out(name) for name in labels} | {
            "owner_ec": {"priv_scalar_hex": "3c" * 32, "public_jwk": zk3.ec_jwk(owner_ec.public_key()),
                         "jkt": owner_key},
            "secure_enclave": {"priv_scalar_hex": "1f" * 32, "public_jwk": se_jwk, "kid": se_kid}},
        "statement": {
            "statement": statement,
            "msg": statement_msg(statement).decode(),
            "sig": statement_sig,
        },
        "statement_canopy_web": {
            "statement": cw_statement,
            "msg": statement_msg(cw_statement).decode(),
            "sig": cw_statement_sig,
            "must_fail": cw_must_fail,
        },
        "envelope": {
            "binding": binding,
            "name": "refresh",
            "kv": KV,
            "plaintext": plaintext,
            "access_plaintext": access_plaintext,
            "pins": [{"alg": r[0], "kind": r[1], "target": r[2], "nonce_hex": p["nonce"].hex(),
                      **({"oaep_secret_hex": p["secret"].hex(), "oaep_seed_hex": p["oaep_seed"].hex()}
                         if "secret" in p else {"ephemeral_scalar_hex": "e5" * 32})}
                     for r, p in zip(recipients, pins)],
            "sealed": sealed,
            "sealed_digest": sealed_digest(sealed),
            "canopy_web_entry": {"info": cw_info, "oaep_secret_hex": cw_secret.hex(), "kek_hex": cw_kek.hex()},
            "entries": [{"kind": e["kind"], "target": e["target"], "alg": e["alg"], "digest": entry_digest(e)}
                        for e in entries],
            "device_writer": {"sig": device_sig, "msg": envelope_msg(
                binding, "refresh", device_sig["by"], SIG_RSA_PSS, device_expect, device_sig["entries"])},
            "member_writer": {"sig": member_sig},
            "canopy_web_writer": {"sig": cw_sig},
            "kept_for_canopy_web_and_owner": kept,
        },
    }


if __name__ == "__main__":
    json.dump(vectors(), sys.stdout, indent=2)
    print()
