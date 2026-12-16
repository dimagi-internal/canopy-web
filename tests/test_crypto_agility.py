"""Crypto agility: one algorithm registry, RSA-4096, and a policy (docs/architecture/vault-crypto.md).

The NORMATIVE definitions are docs/vault/zk-v3/zk_v3_reference.py (the registry envelope,
`rsa-oaep-4096` wraps, `zks3` with an alg per recipient, endorsement v3 with
`rsa-pss-4096` / `es256`) and docs/vault/chat-v3/chat_v3_reference.py (`cc3`, the RSA
conversation-key wrap, `cf3` / `cfb3`). Their vectors are checked here byte for byte,
then from the DECRYPT / VERIFY side through canopy-web's own registry (RSA-OAEP and
RSA-PSS are randomized: only the reference pins their randomness), and every write gate
is shown to dispatch through the registry and to refuse what the policy does not allow.
"""
from __future__ import annotations

import importlib.util
import json
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding

from apps.agents.credentials import vault_engine, zk, zk_endorse, zk_seal
from apps.agents.credentials.zk import ZkError
from apps.canopy_sessions import conversation_keys, private_attachments
from apps.common import crypto_policy, crypto_registry as reg, ecdh_es

ROOT = Path(__file__).resolve().parent.parent
ZK3_DIR, CHAT3_DIR = ROOT / "docs" / "vault" / "zk-v3", ROOT / "docs" / "vault" / "chat-v3"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ref = _load(ZK3_DIR / "zk_v3_reference.py", "zk_v3_reference")
chat_ref = _load(CHAT3_DIR / "chat_v3_reference.py", "chat_v3_reference")
V = json.loads((ZK3_DIR / "zk_v3_vectors.json").read_text())
C = json.loads((CHAT3_DIR / "chat_v3_vectors.json").read_text())
I, O = V["inputs"], V["outputs"]
V1 = json.loads((ROOT / "docs/vault/zk-v1/zk_v1_vectors.json").read_text())


def _rsa(pkcs8_b64u: str):
    return serialization.load_der_private_key(reg.unb64u(pkcs8_b64u), None)


def _ec(hex32: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int(hex32, 16), ec.SECP256R1())


RSA_DEVICE, RSA_USER = _rsa(I["rsa_device_pkcs8_b64u"]), _rsa(I["rsa_user_pkcs8_b64u"])
SE_DEVICE = _ec(I["se_device_priv_scalar_hex"])
RSA_DEVICE_JWK = {k: I["rsa_device_private_jwk"][k] for k in ("kty", "n", "e")}
RSA_USER_JWK = {k: I["rsa_user_private_jwk"][k] for k in ("kty", "n", "e")}
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def _rsa_ops(priv, jwk) -> reg.KeyOps:
    return reg.KeyOps(jwk=jwk, decrypt=lambda wk: priv.decrypt(wk, OAEP))


def _ec_ops(priv) -> reg.KeyOps:
    return reg.KeyOps(jwk=ecdh_es.jwk_of(priv.public_key()),
                      derive=lambda epk: priv.exchange(ec.ECDH(), reg.ec_public(epk)))


# ── the vectors ─────────────────────────────────────────────────────────────────────


def test_the_committed_vectors_are_what_the_references_make():
    assert ref.vectors() == V
    assert chat_ref.vectors() == C


def test_the_rsa_test_keys_are_what_the_vectors_carry():
    """The vectors carry each private key in full; an implementation imports it."""
    for label, jwk_name in (("test-rsa-device", "rsa_device_private_jwk"), ("test-rsa-user", "rsa_user_private_jwk")):
        assert ref.rsa_private_jwk(ref.rsa_key_from_label(label)) == I[jwk_name]
    assert reg.kid(RSA_DEVICE_JWK) == I["rsa_device_kid"] and reg.kid(RSA_USER_JWK) == I["rsa_user_kid"]
    assert reg.kid(I["se_device_pub_jwk"]) == I["se_device_kid"] == V1["inputs"]["device_jkt"]
    assert reg.key_type(RSA_DEVICE_JWK) == "RSA" and RSA_DEVICE.key_size == 4096


def test_the_decrypt_side_reproduces_the_wrap_byte_for_byte():
    """What a reader without deterministic OAEP checks: s from wk, the KEK, then VK."""
    w = O["device_wrap"]
    s = RSA_DEVICE.decrypt(reg.unb64u(w["wk"]), OAEP)
    assert s.hex() == O["device_wrap_oaep_secret_hex"]
    assert reg.kem(w["alg"]).kek(w, O["device_wrap_info"], _rsa_ops(RSA_DEVICE, RSA_DEVICE_JWK)).hex() == \
        O["device_wrap_kek_hex"]
    vk = reg.open_envelope(w, info=O["device_wrap_info"], aad=O["device_wrap_info"].encode(),
                           keys=_rsa_ops(RSA_DEVICE, RSA_DEVICE_JWK))
    assert vk.hex() == I["vk_hex"]
    m = O["member_wrap"]
    assert reg.open_envelope(m, info=O["member_wrap_info"], aad=O["member_wrap_info"].encode(),
                             keys=_rsa_ops(RSA_USER, RSA_USER_JWK)).hex() == I["vk_hex"]


def test_info_strings():
    assert O["device_wrap_info"] == f"canopy-vault/v3/wrap-device|42|1|{I['rsa_device_kid']}|rsa-oaep-4096"
    assert reg.v3_info("canopy-chat/v1/wrap|c|7", "es") == "canopy-chat/v3/wrap|c|7|es"
    assert reg.bare_info("ecdh-es", "canopy-vault/v1/wrap-member|42|1|7") == "canopy-vault/v1/wrap-member|42|1|7"
    assert reg.bare_info("ecdh-es+mlkem1024", "canopy-vault/v1/wrap-member|42|1|7") == \
        "canopy-vault/v2/wrap-member|42|1|7"
    assert reg.bare_info("rsa-oaep-4096", "canopy-vault/v1/wrap-member|42|1|7") == O["member_wrap_info"]
    with pytest.raises(reg.ShapeError):
        reg.v3_info("canopy-vault/v2/x", "rsa-oaep-4096")


def test_an_rsa_wrap_opens_only_for_its_key_and_binding():
    w, info = O["device_wrap"], O["device_wrap_info"]
    with pytest.raises(reg.ShapeError, match="another RSA key"):
        reg.open_envelope(w, info=info, aad=info.encode(), keys=_rsa_ops(RSA_USER, RSA_USER_JWK))
    with pytest.raises(reg.ShapeError, match="RSA key"):
        reg.open_envelope(w, info=info, aad=info.encode(), keys=_ec_ops(SE_DEVICE))
    other = reg.v3_info("canopy-vault/v1/wrap-device|42|2|" + I["rsa_device_kid"], "rsa-oaep-4096")
    with pytest.raises(InvalidTag):
        reg.open_envelope(w, info=other, aad=other.encode(), keys=_rsa_ops(RSA_DEVICE, RSA_DEVICE_JWK))
    # Another wrap's ciphertext under this wrap's wk does not open: the KEK names wk and the key.
    with pytest.raises(InvalidTag):
        reg.open_envelope({**w, "ct": O["member_wrap"]["ct"]}, info=info, aad=info.encode(),
                          keys=_rsa_ops(RSA_DEVICE, RSA_DEVICE_JWK))
    # The same secret s, salted for another key, is another KEK.
    s = RSA_DEVICE.decrypt(reg.unb64u(w["wk"]), OAEP)
    assert ref.rsa_kek(s, reg.unb64u(w["wk"]), I["rsa_user_kid"], info).hex() != O["device_wrap_kek_hex"]


# ── shapes: wraps of VK ─────────────────────────────────────────────────────────────


def test_the_vault_reads_an_rsa_wrap_of_vk_and_still_every_v1_one():
    assert zk.check_key_wrap(O["device_wrap"]) == O["device_wrap"]
    assert zk.check_ecdh_wrap is zk.check_key_wrap
    assert zk.check_key_wrap(V1["outputs"]["device_wrap"]) == V1["outputs"]["device_wrap"]
    w = O["device_wrap"]
    for bad in ({**w, "wk": reg.b64u(bytes(256))},                     # an RSA-2048 ciphertext
                {**w, "kid": "short"},
                {k: v for k, v in w.items() if k != "kid"},
                {**w, "epk": V1["outputs"]["device_wrap"]["epk"]},      # stray field
                {**w, "alg": "rsa-oaep-2048"},
                {**w, "alg": "RSA-OAEP-256"},
                {**w, "ct": reg.b64u(bytes(64))}):                       # not a wrapped 32-byte key
        with pytest.raises(ZkError):
            zk.check_key_wrap(bad)
    # ecdh_es.check_wrap reads the P-256 algs only.
    with pytest.raises(ecdh_es.ShapeError):
        ecdh_es.check_wrap(w)


def test_a_wrap_is_written_only_in_an_alg_its_recipient_key_takes_and_policy_allows():
    ec_jwk = V1["inputs"]["user_pub_jwk"]
    assert vault_engine.check_wrap_for(O["member_wrap"], RSA_USER_JWK, crypto_policy.PERSON, "w")
    assert vault_engine.check_wrap_for(V1["outputs"]["member_wrap"], ec_jwk, crypto_policy.PERSON, "w")
    with pytest.raises(ZkError) as e:
        vault_engine.check_wrap_for(O["member_wrap"], ec_jwk, crypto_policy.PERSON, "w")
    assert e.value.code == "zk_wrong_key_alg"
    with pytest.raises(ZkError) as e:
        vault_engine.check_wrap_for(V1["outputs"]["member_wrap"], RSA_USER_JWK, crypto_policy.PERSON, "w")
    assert e.value.code == "zk_wrong_key_alg"
    hybrid = json.loads((ROOT / "docs/vault/zk-v2/zk_v2_vectors.json").read_text())["outputs"]["member_wrap"]
    with pytest.raises(ZkError) as e:
        vault_engine.check_wrap_for(hybrid, ec_jwk, crypto_policy.PERSON, "w")
    assert e.value.code == "crypto_alg_not_allowed"


def test_the_target_policy_stores_no_p256_wrap_for_anyone(settings):
    """A vault is only as strong as its weakest stored wrap: under the end state even a
    Secure Enclave / TPM machine takes RSA (its hardware key protects its RSA key locally)."""
    settings.CRYPTO_POLICY = crypto_policy.TARGET_POLICY
    ec_jwk = V1["inputs"]["device_pub_jwk"]
    se = SimpleNamespace(ecdh_store="secure-enclave", kind="secure-enclave")
    tpm = SimpleNamespace(ecdh_store="tpm", kind="tpm")
    soft = SimpleNamespace(ecdh_store="software", kind="software")
    kms = SimpleNamespace(ecdh_store="aws-kms", kind="aws-iam")
    unsaid = SimpleNamespace(ecdh_store="", kind="secure-enclave")
    w = V1["outputs"]["device_wrap"]
    for dk in (se, tpm, unsaid, soft, kms):
        with pytest.raises(ZkError, match="not allowed"):
            vault_engine.check_wrap_for(w, ec_jwk, crypto_policy.device_principal(dk), "w")
    for dk in (se, tpm, soft, kms):
        assert vault_engine.check_wrap_for(O["device_wrap"], RSA_DEVICE_JWK, crypto_policy.device_principal(dk), "w")
    with pytest.raises(ZkError, match="not allowed"):
        vault_engine.check_wrap_for(V1["outputs"]["member_wrap"], V1["inputs"]["user_pub_jwk"],
                                    crypto_policy.PERSON, "w")
    assert vault_engine.check_wrap_for(O["device_wrap"], RSA_DEVICE_JWK, crypto_policy.device_principal(soft), "w")
    assert crypto_policy.preferred("kem", crypto_policy.PERSON) == "rsa-oaep-4096"
    assert crypto_policy.preferred("kem", crypto_policy.DEVICE_HARDWARE) == "rsa-oaep-4096"
    assert crypto_policy.policy()["kem"]["device-hardware"] == ["rsa-oaep-4096"]
    # Signatures are not stored ciphertext: a hardware key still signs (DPoP stays ES256).
    assert "es256" in crypto_policy.policy()["sig"]["device-hardware"]


def test_the_default_policy_is_the_decision_in_its_migration_form(settings):
    settings.CRYPTO_POLICY = None  # the test settings narrow a conversation key to P-256 first
    p = crypto_policy.policy()
    for principal in crypto_policy.PRINCIPALS:
        assert "ecdh-es+mlkem1024" not in p["kem"][principal]  # dormant
    assert all(p["kem"][x][0] == "rsa-oaep-4096" for x in crypto_policy.PRINCIPALS)  # hardware-bound too
    assert all("ecdh-es" in p["kem"][x] for x in crypto_policy.PRINCIPALS)  # every stored key still works


# ── zks3: an alg per recipient entry ─────────────────────────────────────────────────


def test_a_mixed_zks3_opens_for_each_recipient_kind_through_the_registry():
    s = O["sealed_value"]
    assert zk_seal.is_sealed(s) and zk_seal.check_sealed_value(s, "gog-token") == s
    member = zk_seal.open_for(s, agent_id="42", name="gog-token", kv=1, kind="member", target="7",
                              decrypt=lambda wk: RSA_USER.decrypt(wk, OAEP), own_jwk=RSA_USER_JWK)
    device = zk_seal.open_for(s, agent_id="42", name="gog-token", kv=1, kind="device", target=I["se_device_kid"],
                              derive=lambda epk: SE_DEVICE.exchange(ec.ECDH(), reg.ec_public(epk)),
                              own_jwk=I["se_device_pub_jwk"])
    assert member == device == "minted-token"
    # The decrypt side of each entry, as a CLI checks it.
    entries = json.loads(reg.unb64u(s[5:]))["r"]
    assert [e["alg"] for e in entries] == ["rsa-oaep-4096", "ecdh-es"]
    assert reg.kem("rsa-oaep-4096").kek(entries[0], O["sealed_member_info"],
                                        _rsa_ops(RSA_USER, RSA_USER_JWK)).hex() == O["sealed_member_kek_hex"]
    epk = reg.unb64u(entries[1]["epk"])
    z = SE_DEVICE.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), epk))
    assert z.hex() == O["sealed_device_ecdh_z_hex"]


def test_a_zks3_entry_does_not_open_for_another_key_or_binding():
    s = O["sealed_value"]
    kw = {"agent_id": "42", "name": "gog-token", "kv": 1}
    for call in (
        lambda: zk_seal.open_for(s, **kw, kind="member", target="7", decrypt=lambda wk: RSA_DEVICE.decrypt(wk, OAEP),
                                 own_jwk=RSA_DEVICE_JWK),
        lambda: zk_seal.open_for(s, **kw, kind="member", target="7",
                                 derive=lambda epk: SE_DEVICE.exchange(ec.ECDH(), reg.ec_public(epk)),
                                 own_jwk=I["se_device_pub_jwk"]),
        lambda: zk_seal.open_for(s, **{**kw, "agent_id": "43"}, kind="member", target="7",
                                 decrypt=lambda wk: RSA_USER.decrypt(wk, OAEP), own_jwk=RSA_USER_JWK),
        lambda: zk_seal.open_for(s, **{**kw, "kv": 2}, kind="member", target="7",
                                 decrypt=lambda wk: RSA_USER.decrypt(wk, OAEP), own_jwk=RSA_USER_JWK),
        lambda: zk_seal.open_for(s, **kw, kind="member", target="8", decrypt=lambda wk: b"", own_jwk=RSA_USER_JWK),
    ):
        with pytest.raises(ZkError):
            call()


def _rebody(value: str, change) -> str:
    body = json.loads(reg.unb64u(value[5:]))
    change(body)
    return value[:5] + reg.b64u(json.dumps(body, separators=(",", ":")).encode())


def test_zks3_is_a_sealed_value_everywhere_zks1_is():
    s = O["sealed_value"]
    assert zk_seal.sealed_targets(s) == {("member", "7"), ("device", I["se_device_kid"])}
    assert zk_seal.sealed_kv(s) == 1
    assert zk_seal.max_len(s) == zk_seal.MAX_SEALED_V2_LEN
    kept, dropped = zk_seal.keep_only(s, {("member", "7")})
    assert kept.startswith("zks3:") and dropped == {("device", I["se_device_kid"])}
    assert zk_seal.check_sealed_value(kept) == kept
    assert ref.open_sealed_value(kept, "42", "gog-token", "member", "7", RSA_USER) == "minted-token"


@pytest.mark.parametrize("change", [
    lambda b: b.update(v=2),
    lambda b: b.pop("v"),
    lambda b: b.update(alg="rsa-oaep-4096"),                    # alg belongs to each entry, not the value
    lambda b: b["r"][0].pop("alg"),
    lambda b: b["r"][0].update(alg="rsa-oaep-2048"),
    lambda b: b["r"][0].update(wk=reg.b64u(bytes(511))),
    lambda b: b["r"][0].pop("kid"),
    lambda b: b["r"][0].update(kind="robot"),
    lambda b: b["r"][1].update(alg="rsa-oaep-4096"),            # an ecdh-es entry's fields under another alg
    lambda b: b["r"][1].update(epk=reg.b64u(bytes(65))),
    lambda b: b["r"][1].update(n=reg.b64u(bytes(8))),
    lambda b: b.update(r=[]),
])
def test_a_malformed_zks3_is_refused(change):
    with pytest.raises(ZkError):
        zk_seal.check_sealed_value(_rebody(O["sealed_value"], change))


def test_zks3_bodies_and_prefixes_do_not_mix():
    v1 = V1["outputs"]["sealed_value"]
    with pytest.raises(ZkError):
        zk_seal.check_sealed_value("zks3:" + v1[5:])
    with pytest.raises(ZkError):
        zk_seal.check_sealed_value("zks1:" + O["sealed_value"][5:])
    with pytest.raises(ZkError):
        zk_seal.check_sealed_value("zks2:" + O["sealed_value"][5:], policy=False)


def test_a_zks3_entry_is_refused_by_policy_per_recipient_kind(settings):
    hybrid = _rebody(O["sealed_value"], lambda b: b["r"][1].update(alg="ecdh-es+mlkem1024", kct=reg.b64u(
        bytes(1568))))
    assert zk_seal.check_sealed_value(hybrid, policy=False) == hybrid
    with pytest.raises(ZkError) as e:
        zk_seal.check_sealed_value(hybrid)
    assert e.value.code == "crypto_alg_not_allowed"
    assert zk_seal.check_sealed_value(O["sealed_value"]) == O["sealed_value"]  # the migration policy
    settings.CRYPTO_POLICY = crypto_policy.TARGET_POLICY
    # No P-256 entry is stored under the end state, a Secure Enclave machine's included.
    with pytest.raises(ZkError, match="not allowed"):
        zk_seal.check_sealed_value(O["sealed_value"])
    rsa_only = _rebody(O["sealed_value"], lambda b: b["r"].pop(1))
    assert zk_seal.check_sealed_value(rsa_only) == rsa_only
    with pytest.raises(ZkError, match="not allowed"):
        zk_seal.check_sealed_value(V1["outputs"]["sealed_value"])  # zks1 has a member entry


def test_64_rsa_recipients_fit():
    entry = json.loads(reg.unb64u(O["sealed_value"][5:]))["r"][0]
    body = {"v": 3, "kv": 1, "r": [{**entry, "target": f"t{i}"} for i in range(zk_seal.MAX_RECIPIENTS)]}
    value = "zks3:" + reg.b64u(json.dumps(body, separators=(",", ":")).encode())
    assert len(value) > zk.MAX_VALUE_ZK_LEN
    assert zk_seal.check_sealed_value(value) == value


# ── endorsements ─────────────────────────────────────────────────────────────────────


def _kw(e):
    return {k: e[k] for k in ("kind", "target", "key_alg", "key_kid", "sig_alg", "sig")}


def test_endorsement_v3_verifies_through_the_registry_for_each_signature_alg():
    e_rsa, e_es = O["endorsement_rsa"], O["endorsement_es256"]
    assert zk_endorse.endorse_msg_v3("42", "device", I["rsa_device_kid"], "rsa-oaep-4096", I["rsa_device_kid"],
                                     "rsa-pss-4096") == O["endorse_msg_rsa"]
    assert zk_endorse.verify_v3("42", **_kw(e_rsa), endorser_jwk=RSA_USER_JWK)
    assert zk_endorse.verify_v3("42", **_kw(e_es), endorser_jwk=I["ec_user_pub_jwk"])
    # A signature from the library (random PSS salt) verifies the same way.
    fresh = RSA_USER.sign(O["endorse_msg_rsa"].encode(),
                          padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32), hashes.SHA256())
    assert zk_endorse.verify_v3("42", **{**_kw(e_rsa), "sig": reg.b64u(fresh)}, endorser_jwk=RSA_USER_JWK)


@pytest.mark.parametrize("change", [
    {"key_kid": "x"}, {"target": "x"}, {"key_alg": "ecdh-es"}, {"sig_alg": "es256"}, {"sig_alg": "rsa-pss-2048"},
    {"kind": "member"}, {"key_alg": "rsa-oaep-2048"},
])
def test_a_tampered_endorsement_v3_does_not_verify(change):
    e = {**_kw(O["endorsement_rsa"]), **change}
    assert not zk_endorse.verify_v3("42", **e, endorser_jwk=RSA_USER_JWK)


def test_an_endorsement_needs_the_right_key_type_and_agent():
    e = _kw(O["endorsement_rsa"])
    assert not zk_endorse.verify_v3("43", **e, endorser_jwk=RSA_USER_JWK)
    assert not zk_endorse.verify_v3("42", **e, endorser_jwk=RSA_DEVICE_JWK)
    assert not zk_endorse.verify_v3("42", **e, endorser_jwk=I["ec_user_pub_jwk"])
    es = _kw(O["endorsement_es256"])
    assert not zk_endorse.verify_v3("42", **es, endorser_jwk=RSA_USER_JWK)
    # v1's es256 check goes through the registry too, unchanged.
    v1 = V1["outputs"]["endorsement"]
    assert zk_endorse.verify("42", kind=v1["kind"], target=v1["target"], key_jkt=v1["key_jkt"], sig=v1["sig"],
                             endorser_jwk=V1["inputs"]["user_pub_jwk"])
    assert not reg.verify("rsa-pss-4096", b"x", v1["sig"], V1["inputs"]["user_pub_jwk"])


def test_an_rsa_key_is_4096_bits_with_e_65537():
    small = {**RSA_USER_JWK, "n": RSA_USER_JWK["n"][:-200]}
    with pytest.raises(reg.ShapeError, match="4096"):
        reg.rsa_public(small)
    with pytest.raises(reg.ShapeError, match="65537"):
        reg.rsa_public({**RSA_USER_JWK, "e": "Aw"})
    assert reg.kem_for_key(RSA_USER_JWK) == "rsa-oaep-4096" and reg.sig_for_key(RSA_USER_JWK) == "rsa-pss-4096"
    assert reg.kem_for_key(V1["inputs"]["user_pub_jwk"]) == "ecdh-es"
    with pytest.raises(reg.ShapeError):
        reg.kem("ecdh-es+mlkem768")


# ── conversations ───────────────────────────────────────────────────────────────────


def test_cc3_rows_are_envelopes_and_open_for_the_conversation_key():
    out = C["outputs"]
    for sealed in (out["sealed"], out["sealed_with_role"], out["sealed_ec"]):
        assert conversation_keys.is_envelope(sealed)
    conv = _rsa(C["inputs"]["conversation_pkcs8_b64u"])
    conv_jwk = {k: C["inputs"]["conversation_private_jwk"][k] for k in ("kty", "n", "e")}
    body = json.loads(reg.unb64u(out["sealed"][4:]))
    env = {k: body[k] for k in reg.envelope_fields(body["alg"])}
    words = reg.open_envelope(env, info=out["message_info"], aad=out["message_info"].encode(),
                              keys=_rsa_ops(conv, conv_jwk))
    assert json.loads(words) == C["inputs"]["words"]
    assert reg.kem(body["alg"]).kek(env, out["message_info"], _rsa_ops(conv, conv_jwk)).hex() == out["sealed_kek_hex"]


def test_an_rsa_conversation_key_wrap_is_taken_for_an_rsa_person_only():
    out, i = C["outputs"], C["inputs"]
    person_jwk = {k: i["user_private_jwk"][k] for k in ("kty", "n", "e")}
    conv_jwk = {k: i["conversation_private_jwk"][k] for k in ("kty", "n", "e")}
    w, w_ec = out["wrap"], out["wrap_of_ec_key"]
    assert conversation_keys._check_key_wrap(w, recipient_jwk=person_jwk, conversation_jwk=conv_jwk) == w
    assert conversation_keys._check_key_wrap(w_ec, recipient_jwk=person_jwk,
                                             conversation_jwk=i["conversation_ec_pub_jwk"]) == w_ec
    assert conversation_keys._check_key_wrap(w) == w  # conversation key type unknown: any key length
    with pytest.raises(ecdh_es.ShapeError, match="cannot be made"):
        conversation_keys._check_key_wrap(w, recipient_jwk=V1["inputs"]["user_pub_jwk"])
    with pytest.raises(ecdh_es.ShapeError, match="length"):  # an RSA key's PKCS#8 is no P-256 scalar
        conversation_keys._check_key_wrap(w, conversation_jwk=i["conversation_ec_pub_jwk"])
    # Opened, the wrap is the conversation's key.
    person = _rsa(i["user_pkcs8_b64u"])
    raw = reg.open_envelope(w, info=out["wrap_info"], aad=out["wrap_info"].encode(),
                            keys=_rsa_ops(person, person_jwk))
    assert reg.b64u(raw) == i["conversation_pkcs8_b64u"]


def _attachment():
    i = C["inputs"]
    return mock.Mock(pk=i["attachment"], uploaded_by_id=i["user_id"]), i["conversation"]


def test_cf3_and_cfb3_pass_for_their_own_attachment_and_conversation_key():
    row, conv = _attachment()
    conv_jwk = {k: C["inputs"]["conversation_private_jwk"][k] for k in ("kty", "n", "e")}
    name, blob = C["outputs"]["sealed_name"], reg.unb64u(C["outputs"]["blob_b64u"])
    assert private_attachments.check_sealed_name(name, row, conv, key_jwk=conv_jwk) == name
    private_attachments.check_sealed_blob(blob, row, conv, max_bytes=100_000, key_jwk=conv_jwk)
    ec_key = C["inputs"]["conversation_ec_pub_jwk"]
    with pytest.raises(private_attachments.SealedRefused, match="this conversation's key"):
        private_attachments.check_sealed_name(name, row, conv, key_jwk=ec_key)
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_blob(blob, row, conv, max_bytes=100_000, key_jwk=ec_key)
    other = mock.Mock(pk="another", uploaded_by_id=row.uploaded_by_id)
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_name(name, other, conv)
    # A v3 envelope under a v1 prefix or magic is not a v1 one.
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_name("cf1:" + name[4:], row, conv)
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_blob(b"cfb1" + blob[4:], row, conv, max_bytes=100_000)
    (n,) = struct.unpack(">I", blob[4:8])
    header = json.loads(blob[8:8 + n])
    header.pop("wk")
    raw = json.dumps(header, separators=(",", ":")).encode()
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_blob(b"cfb3" + struct.pack(">I", len(raw)) + raw + blob[8 + n:], row, conv,
                                              max_bytes=100_000)


# ── v1 stays as it was ──────────────────────────────────────────────────────────────


def test_canopy_web_still_writes_only_v1():
    jwk = ecdh_es.jwk_of(_ec("5a" * 32).public_key())
    assert ecdh_es.wrap(bytes(32), jwk, "canopy-chat/v1/wrap|c|7")["alg"] == "ecdh-es"
    assert zk_seal.seal_to("x", agent_id="42", name="n", kv=1, recipients=[("member", "7", jwk)]).startswith("zks1:")
    assert conversation_keys.envelope("0b7c1d2e-3f40-4a5b-8c6d-7e8f90a1b2c3", jwk, 1,
                                      {"plaintext": "x"}).startswith("cc1:")


def test_zks1_still_opens_for_canopy_webs_own_key_and_v1_shapes_pass():
    v = V1["outputs"]["sealed_value"]
    assert zk_seal.check_sealed_value(v) == v
    device = _ec(V1["inputs"]["device_priv_scalar_hex"])
    assert zk_seal.open_for(v, agent_id="42", name=V1["inputs"]["sealed_name"], kv=1, kind="device",
                            target=V1["inputs"]["device_jkt"],
                            derive=lambda epk: device.exchange(ec.ECDH(), reg.ec_public(epk))) == \
        V1["inputs"]["sealed_plaintext"]
    with pytest.raises(ZkError):  # a zks1 value has no RSA entry
        zk_seal.open_for(v, agent_id="42", name=V1["inputs"]["sealed_name"], kv=1, kind="device",
                         target=V1["inputs"]["device_jkt"], decrypt=lambda wk: b"")
