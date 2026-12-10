"""Hybrid post-quantum vault formats: canopy-web READS them and writes none, and its write
gates refuse them by policy (dormant by the decision in
docs/design/crypto-agility.md: the registry entry "ecdh-es+mlkem1024" stays, disabled).

The NORMATIVE definition is docs/vault/zk-v2/zk_v2_reference.py (wraps, `zks2`,
endorsement v2) and docs/vault/chat-v2/chat_v2_reference.py (`cc2`, `cf2`, `cfb2`);
their vectors are checked here byte for byte, the hybrid property and the bindings
are checked through the reference, and every server shape check is shown to take
the v2 forms and still refuse what it refused before. Design:
docs/design/pq-hybrid-vault-wraps.md.
"""
from __future__ import annotations

import importlib.util
import json
import struct
from pathlib import Path
from unittest import mock

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from apps.agents.credentials import zk, zk_endorse, zk_seal
from apps.agents.credentials.zk import ZkError
from apps.canopy_sessions import conversation_keys, private_attachments
from apps.common import ecdh_es

ROOT = Path(__file__).resolve().parent.parent
ZK2_DIR = ROOT / "docs" / "vault" / "zk-v2"
CHAT2_DIR = ROOT / "docs" / "vault" / "chat-v2"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ref = _load(ZK2_DIR / "zk_v2_reference.py", "zk_v2_reference")
chat_ref = _load(CHAT2_DIR / "chat_v2_reference.py", "chat_v2_reference")
V = json.loads((ZK2_DIR / "zk_v2_vectors.json").read_text())
C = json.loads((CHAT2_DIR / "chat_v2_vectors.json").read_text())
I, O = V["inputs"], V["outputs"]


def _priv(hex32: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int(hex32, 16), ec.SECP256R1())


# ── the vectors ─────────────────────────────────────────────────────────────────


def test_the_committed_vectors_are_what_the_references_make():
    """Regenerate with `uv run python docs/vault/zk-v2/zk_v2_reference.py > …/zk_v2_vectors.json`
    (and the same for chat-v2). The generators check every deterministic Encaps against
    the library's Decaps before they return."""
    assert ref.vectors() == V
    assert chat_ref.vectors() == C


def test_the_decapsulation_side_reproduces_byte_for_byte():
    """What a reader without deterministic Encaps checks (the CLI on pyca): from the seed
    and the stored kct, the vector's ss, Z and KEK, and then VK."""
    seed = bytes.fromhex(I["device_mlkem_seed_hex"])
    assert ref.b64u(ref.kem_public(seed)) == I["device_kem_public_b64u"]
    assert ref.kem_kt(ref.kem_public(seed)) == I["device_kem_kt"]
    wrap = O["device_wrap"]
    kct = ref.unb64u(wrap["kct"])
    assert len(kct) == 1568
    ss = ref.kem_private(seed).decapsulate(kct)
    assert ss.hex() == O["device_wrap_kem_ss_hex"]
    device = _priv(I["device_priv_scalar_hex"])
    epk = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ref.unb64u(wrap["epk"]))
    z = device.exchange(ec.ECDH(), epk)
    assert z.hex() == O["device_wrap_ecdh_z_hex"]
    kek = ref.hybrid_kek(z, ss, ref.unb64u(wrap["epk"]), ref.point(device.public_key()), kct,
                         ref.kem_public(seed), O["device_wrap_info"])
    assert kek.hex() == O["device_wrap_kek_hex"]
    assert ref.unwrap_hybrid(wrap, device, seed, O["device_wrap_info"]).hex() == I["vk_hex"]


def test_info_strings_are_v1s_with_the_version_replaced():
    assert O["device_wrap_info"] == f"canopy-vault/v2/wrap-device|42|1|{I['device_jkt']}"
    assert O["member_wrap_info"] == "canopy-vault/v2/wrap-member|42|1|7"
    assert C["outputs"]["message_info"].startswith("canopy-chat/v2/message|")
    with pytest.raises(ValueError):
        ref.v2_info("canopy-vault/v2/already")


# ── the hybrid property and the bindings ─────────────────────────────────────────


def _device():
    return _priv(I["device_priv_scalar_hex"]), bytes.fromhex(I["device_mlkem_seed_hex"])


def test_a_wrong_ml_kem_key_alone_does_not_open_it():
    device, _ = _device()
    with pytest.raises(Exception):  # noqa: B017 — AES-GCM's InvalidTag
        ref.unwrap_hybrid(O["device_wrap"], device, ref._seed("another ML-KEM key"), O["device_wrap_info"])


def test_a_wrong_p256_key_alone_does_not_open_it():
    _, seed = _device()
    with pytest.raises(Exception):  # noqa: B017
        ref.unwrap_hybrid(O["device_wrap"], _priv("3c" * 32), seed, O["device_wrap_info"])


def test_a_kct_swapped_in_from_another_wrap_does_not_open_it():
    device, seed = _device()
    other = ref.wrap_hybrid(bytes(32), device.public_key(), ref.kem_public(seed), O["device_wrap_info"],
                            _priv("77" * 32), None, bytes(12))  # library Encaps: a production-shaped wrap
    assert ref.unwrap_hybrid(other, device, seed, O["device_wrap_info"]) == bytes(32)
    with pytest.raises(Exception):  # noqa: B017
        ref.unwrap_hybrid({**O["device_wrap"], "kct": other["kct"]}, device, seed, O["device_wrap_info"])


def test_a_wrap_replayed_to_another_ek_does_not_open_it():
    """Z and ss as if they were right: the salt names the recipient's own ek, so a wrap
    made for one ek never opens under another."""
    device, seed = _device()
    z = bytes.fromhex(O["device_wrap_ecdh_z_hex"])
    ss = bytes.fromhex(O["device_wrap_kem_ss_hex"])
    q = ref.point(device.public_key())
    assert ref.unwrap_hybrid_with(O["device_wrap"], z, ss, q, ref.kem_public(seed), O["device_wrap_info"]).hex() \
        == I["vk_hex"]
    with pytest.raises(Exception):  # noqa: B017
        ref.unwrap_hybrid_with(O["device_wrap"], z, ss, q, ref.unb64u(I["user_kem_public_b64u"]),
                               O["device_wrap_info"])


def test_zks2_opens_for_each_recipient_and_only_there():
    device, dseed = _device()
    user, useed = _priv(I["user_priv_scalar_hex"]), bytes.fromhex(I["user_mlkem_seed_hex"])
    s = O["sealed_value"]
    assert ref.open_sealed_value(s, "42", "gog-token", "device", I["device_jkt"], device, dseed) == "minted-token"
    assert ref.open_sealed_value(s, "42", "gog-token", "member", "7", user, useed) == "minted-token"
    with pytest.raises(Exception):  # noqa: B017
        ref.open_sealed_value(s, "42", "gog-token", "member", "7", user, dseed)


# ── canopy-web's shape checks take the v2 forms ─────────────────────────────────────


def test_ecdh_es_check_wrap_takes_both_algs_and_checks_kct():
    w = O["device_wrap"]
    assert ecdh_es.check_wrap(w, plaintext_len=32) == w
    assert ecdh_es.ALG == {"ecdh-es", "ecdh-es+mlkem1024"}
    with pytest.raises(ecdh_es.ShapeError, match="kct"):
        ecdh_es.check_wrap({**w, "kct": ecdh_es.b64u(bytes(1567))})
    with pytest.raises(ecdh_es.ShapeError):
        ecdh_es.check_wrap({k: v for k, v in w.items() if k != "kct"})  # hybrid without its KEM half
    with pytest.raises(ecdh_es.ShapeError):
        ecdh_es.check_wrap({**w, "alg": "ecdh-es"})  # v1 with a stray kct
    with pytest.raises(ecdh_es.ShapeError):
        ecdh_es.check_wrap({**w, "alg": "mlkem1024"})
    with pytest.raises(ecdh_es.ShapeError):
        ecdh_es.check_wrap({**w, "alg": ["ecdh-es"]})
    v1 = json.loads((ROOT / "docs/vault/zk-v1/zk_v1_vectors.json").read_text())["outputs"]["device_wrap"]
    assert ecdh_es.check_wrap({**v1, "kct": None}, plaintext_len=32) == v1  # an API schema's unset kct


def test_the_vault_takes_a_hybrid_wrap_of_vk():
    assert zk.check_ecdh_wrap(O["device_wrap"]) == O["device_wrap"]
    assert zk.check_ecdh_wrap(O["member_wrap"]) == O["member_wrap"]
    for bad in ({**O["device_wrap"], "kct": ecdh_es.b64u(bytes(32))},
                {k: v for k, v in O["device_wrap"].items() if k != "kct"},
                {**O["device_wrap"], "alg": "ecdh-es+mlkem768"}):
        with pytest.raises(ZkError):
            zk.check_ecdh_wrap(bad)


def test_zks2_is_a_sealed_value_everywhere_zks1_is():
    s = O["sealed_value"]
    assert zk_seal.is_sealed(s) and zk_seal.is_sealed("zks1:x") and not zk_seal.is_sealed("zk1:x")
    assert zk_seal.check_sealed_value(s, "gog-token", policy=False) == s
    with pytest.raises(ZkError, match="not allowed"):  # dormant: no write takes it
        zk_seal.check_sealed_value(s, "gog-token")
    assert zk_seal.sealed_targets(s) == {("device", I["device_jkt"]), ("member", "7")}
    assert zk_seal.sealed_kv(s) == 1
    kept, dropped = zk_seal.keep_only(s, {("member", "7")})
    assert kept.startswith("zks2:") and dropped == {("device", I["device_jkt"])}
    assert zk_seal.check_sealed_value(kept, policy=False) == kept
    user, useed = _priv(I["user_priv_scalar_hex"]), bytes.fromhex(I["user_mlkem_seed_hex"])
    assert ref.open_sealed_value(kept, "42", "gog-token", "member", "7", user, useed) == "minted-token"
    with pytest.raises(ZkError, match="does not hold"):
        zk_seal.open_for(s, agent_id="42", name="gog-token", kv=1, kind="device", target=I["device_jkt"],
                         derive=lambda epk: b"")


def _rebody(value: str, change) -> str:
    body = json.loads(ref.unb64u(value[5:]))
    change(body)
    return value[:5] + ref.b64u(json.dumps(body, separators=(",", ":")).encode())


@pytest.mark.parametrize("change", [
    lambda b: b.update(v=1),
    lambda b: b.update(alg="ecdh-es"),
    lambda b: b.pop("alg"),
    lambda b: b["r"][0].update(kct=ref.b64u(bytes(1500))),
    lambda b: b["r"][0].pop("kem_kt"),
    lambda b: b["r"][0].update(kem_kt="short"),
])
def test_a_malformed_zks2_is_refused(change):
    with pytest.raises(ZkError, match="zks2|kct|kem_kt|sealed value|r\\[0\\]"):
        zk_seal.check_sealed_value(_rebody(O["sealed_value"], change), policy=False)


def test_a_zks1_body_under_the_zks2_prefix_is_refused_and_the_reverse():
    v1 = json.loads((ROOT / "docs/vault/zk-v1/zk_v1_vectors.json").read_text())["outputs"]["sealed_value"]
    with pytest.raises(ZkError):
        zk_seal.check_sealed_value("zks2:" + v1[5:], policy=False)
    with pytest.raises(ZkError):
        zk_seal.check_sealed_value("zks1:" + O["sealed_value"][5:], policy=False)


def test_a_zks2_for_every_recipient_fits():
    """64 recipients of ~2.3 KB each fit under zks2's own limit (not zks1's 64 KB)."""
    entry = json.loads(ref.unb64u(O["sealed_value"][5:]))["r"][0]
    body = {"v": 2, "alg": "ecdh-es+mlkem1024", "kv": 1,
            "r": [{**entry, "target": f"t{i}"} for i in range(zk_seal.MAX_RECIPIENTS)]}
    value = "zks2:" + ref.b64u(json.dumps(body, separators=(",", ":")).encode())
    assert len(value) > zk.MAX_VALUE_ZK_LEN
    assert zk_seal.check_sealed_value(value, policy=False) == value


def test_endorsement_v2_verifies_only_as_v2():
    e = O["endorsement"]
    user_jwk = I["user_pub_jwk"]
    kw = {"kind": e["kind"], "target": e["target"], "key_jkt": e["key_jkt"], "sig": e["sig"], "endorser_jwk": user_jwk}
    assert zk_endorse.endorse_msg_v2("42", e["kind"], e["target"], e["key_jkt"], e["kem_kt"]) == O["endorse_msg"]
    assert zk_endorse.verify("42", kem_kt=e["kem_kt"], **kw)
    assert not zk_endorse.verify("42", kem_kt=I["user_kem_kt"], **kw)  # another ML-KEM key
    assert not zk_endorse.verify("43", kem_kt=e["kem_kt"], **kw)
    assert not zk_endorse.verify("42", **kw)  # a v2 signature is no v1 endorsement
    assert not zk_endorse.verify("42", kem_kt="", **kw)
    v1 = json.loads((ROOT / "docs/vault/zk-v1/zk_v1_vectors.json").read_text())["outputs"]["endorsement"]
    kw1 = {"kind": v1["kind"], "target": v1["target"], "key_jkt": v1["key_jkt"], "sig": v1["sig"],
           "endorser_jwk": user_jwk}
    assert zk_endorse.verify("42", **kw1)
    assert not zk_endorse.verify("42", kem_kt=I["device_kem_kt"], **kw1)  # a v1 signature endorses no ML-KEM key


# ── conversations and their files ─────────────────────────────────────────────────


def test_a_cc2_row_is_a_sealed_envelope():
    assert conversation_keys.is_envelope(C["outputs"]["sealed"])
    assert conversation_keys.is_envelope(C["outputs"]["sealed_with_role"])
    assert not conversation_keys.is_envelope("cc4:x")  # cc3 is chat-v3 (tests/test_crypto_agility.py)


def test_a_hybrid_conversation_key_wrap_is_taken_with_its_seed_or_without():
    w = C["outputs"]["wrap"]  # scalar || seed: 96 bytes
    with pytest.raises(ecdh_es.ShapeError, match="not allowed"):  # dormant: no write takes it
        conversation_keys._check_key_wrap(w)
    assert conversation_keys._check_key_wrap(w, policy=False) == w
    assert len(ecdh_es.unb64u(w["ct"])) == 96 + 16
    # A classical key wrapped hybrid (32 bytes) is still a key …
    conv = _priv(C["inputs"]["conversation_priv_scalar_hex"])
    person = _priv(C["inputs"]["user_priv_scalar_hex"])
    user_ek = ref.unb64u(C["inputs"]["user_kem_public_b64u"])
    scalar = conv.private_numbers().private_value.to_bytes(32, "big")
    w32 = ref.wrap_hybrid(scalar, person.public_key(), user_ek, C["outputs"]["wrap_info"], _priv("2e" * 32), None,
                          bytes(12))
    assert conversation_keys._check_key_wrap(w32, policy=False) == w32
    # … any other length is not, and a classical wrap still holds only a scalar.
    w64 = ref.wrap_hybrid(bytes(64), person.public_key(), user_ek, C["outputs"]["wrap_info"], _priv("2e" * 32), None,
                          bytes(12))
    with pytest.raises(ecdh_es.ShapeError):
        conversation_keys._check_key_wrap(w64, policy=False)
    v1 = json.loads((ROOT / "docs/vault/chat-v1/chat_v1_vectors.json").read_text())["outputs"]["wrap"]
    assert conversation_keys._check_key_wrap(v1) == v1


def _attachment():
    i = C["inputs"]
    return mock.Mock(pk=i["attachment"], uploaded_by_id=i["user_id"]), i["conversation"]


@pytest.fixture
def hybrid_allowed(settings):
    """The dormant hybrid, allowed for conversation keys by a policy override: the shape
    checks still read it (the default policy refuses it at a write)."""
    settings.CRYPTO_POLICY = {"kem": {"conversation": ["ecdh-es", "ecdh-es+mlkem1024"]}}


def test_cf2_and_cfb2_are_refused_by_the_default_policy():
    row, conv = _attachment()
    with pytest.raises(private_attachments.SealedRefused, match="not allowed"):
        private_attachments.check_sealed_name(C["outputs"]["sealed_name"], row, conv)
    with pytest.raises(private_attachments.SealedRefused, match="not allowed"):
        private_attachments.check_sealed_blob(ref.unb64u(C["outputs"]["blob_b64u"]), row, conv, max_bytes=100_000)


def test_cf2_and_cfb2_pass_the_shape_checks_for_their_own_attachment_only(hybrid_allowed):
    row, conv = _attachment()
    name, blob = C["outputs"]["sealed_name"], ref.unb64u(C["outputs"]["blob_b64u"])
    assert private_attachments.check_sealed_name(name, row, conv) == name
    private_attachments.check_sealed_blob(blob, row, conv, max_bytes=100_000)
    other = mock.Mock(pk="another", uploaded_by_id=row.uploaded_by_id)
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_name(name, other, conv)
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_blob(blob, other, conv, max_bytes=100_000)


def test_a_v2_envelope_under_a_v1_prefix_or_magic_is_refused(hybrid_allowed):
    row, conv = _attachment()
    name, blob = C["outputs"]["sealed_name"], ref.unb64u(C["outputs"]["blob_b64u"])
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_name("cf1:" + name[4:], row, conv)
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_blob(b"cfb1" + blob[4:], row, conv, max_bytes=100_000)
    # Without its kct, a v2 header is not a v2 envelope.
    (n,) = struct.unpack(">I", blob[4:8])
    header = json.loads(blob[8:8 + n])
    header.pop("kct")
    raw = json.dumps(header, separators=(",", ":")).encode()
    with pytest.raises(private_attachments.SealedRefused):
        private_attachments.check_sealed_blob(b"cfb2" + struct.pack(">I", len(raw)) + raw + blob[8 + n:], row, conv,
                                              max_bytes=100_000)


def test_canopy_web_still_writes_only_v1():
    """canopy-web reads v2 and writes only v1: no writer makes a v2 form yet."""
    jwk = ecdh_es.jwk_of(_priv("5a" * 32).public_key())
    assert ecdh_es.wrap(bytes(32), jwk, "canopy-chat/v1/wrap|c|7")["alg"] == "ecdh-es"
    sealed = zk_seal.seal_to("x", agent_id="42", name="n", kv=1, recipients=[("member", "7", jwk)])
    assert sealed.startswith("zks1:")
    words = conversation_keys.envelope("0b7c1d2e-3f40-4a5b-8c6d-7e8f90a1b2c3", jwk, 1, {"plaintext": "x"})
    assert words.startswith("cc1:")
