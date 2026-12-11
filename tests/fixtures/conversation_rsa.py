"""RSA-4096 conversation keys, for the suites of chat-v3's writers and key rotation
(`tests/test_conversation_keys_rsa.py`, `tests/test_conversation_key_rotation.py`).

The RSA keys are the chat-v3 / zk-v3 vectors' (docs/vault/chat-v3/, docs/vault/zk-v3/),
imported, never generated: an RSA-4096 key takes a second or more to make, and making one
per test timed CI out. The test stands in for a person's browser wherever a browser wraps,
seals or opens (`wrap_rsa`, `open_wrap`, `open_message`, `seal_message`) — never app code."""
from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding

from apps.canopy_sessions import conversation_keys
from apps.common import crypto_registry as reg
from apps.common import ecdh_es
from apps.passkeys.models import UserVaultKeyset

ROOT = Path(__file__).resolve().parents[2]
C3 = json.loads((ROOT / "docs/vault/chat-v3/chat_v3_vectors.json").read_text())["inputs"]
Z3 = json.loads((ROOT / "docs/vault/zk-v3/zk_v3_vectors.json").read_text())["inputs"]
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def _rsa(pkcs8_b64u: str):
    return serialization.load_der_private_key(reg.unb64u(pkcs8_b64u), None)


#: Three distinct RSA-4096 keys: a person's, a conversation's, and one more (a second
#: person's, or the key a second rotation moves to).
PERSON_RSA = _rsa(C3["user_pkcs8_b64u"])
CONV_RSA = _rsa(C3["conversation_pkcs8_b64u"])
OTHER_RSA = _rsa(Z3["rsa_device_pkcs8_b64u"])


def jwk(priv) -> dict:
    return conversation_keys.rsa_jwk(priv.public_key())


def pkcs8(priv) -> bytes:
    return priv.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption())


def give_rsa(user, priv) -> dict:
    """`user`'s keyset gains an RSA key (registered and bound as `zk.add_rsa_key` would;
    canopy-web checks the binding at registration, so a stored one is taken as is)."""
    public = jwk(priv)
    UserVaultKeyset.objects.filter(user=user).update(
        rsa_public_jwk=public, rsa_kid=reg.kid(public), rsa_binding={"sig_alg": "es256", "by_kid": "x", "sig": "x"})
    return public


@pytest.fixture()
def rsa_policy(settings):
    """The default policy (a conversation key is RSA-4096 first), with canopy-web's own
    key generation handing out the vectors' conversation key instead of making one."""
    settings.CRYPTO_POLICY = None
    with mock.patch.object(conversation_keys, "_new_key_pair", lambda: (pkcs8(CONV_RSA), jwk(CONV_RSA))):
        yield


# ── the browser's half, stood in for ─────────────────────────────────────────────


def wrap_rsa(private_half: bytes, person_rsa_jwk: dict, conversation, user_id) -> dict:
    """A copy of a conversation key wrapped RSA to a person (chat-v3 §2)."""
    info = reg.bare_info(reg.RSA_OAEP_4096, conversation_keys.wrap_info(conversation, user_id))
    return reg.seal_envelope(reg.RSA_OAEP_4096, private_half, person_rsa_jwk, info=info, aad=info.encode())


def wrap_ec(private_half: bytes, person_ec_jwk: dict, conversation, user_id) -> dict:
    info = conversation_keys.wrap_info(conversation, user_id)
    return reg.seal_envelope(reg.ECDH_ES, private_half, person_ec_jwk, info=info, aad=info.encode())


def keys_for(priv) -> reg.KeyOps:
    """What opens an envelope sealed to `priv`'s public key."""
    if isinstance(priv, ec.EllipticCurvePrivateKey):
        return reg.KeyOps(jwk=ecdh_es.jwk_of(priv.public_key()), derive=lambda epk: priv.exchange(ec.ECDH(), reg.ec_public(epk)))
    return reg.KeyOps(jwk=jwk(priv), decrypt=lambda wk: priv.decrypt(wk, OAEP))


def open_wrap(wrap: dict, person_priv, conversation, user_id) -> bytes:
    info = reg.bare_info(wrap["alg"], conversation_keys.wrap_info(conversation, user_id))
    return reg.open_envelope(wrap, info=info, aad=info.encode(), keys=keys_for(person_priv))


def conversation_priv(private_half: bytes, public_jwk: dict):
    """The conversation key a wrap held: an RSA key's PKCS#8 or a P-256 scalar."""
    if public_jwk.get("kty") == "RSA":
        return serialization.load_der_private_key(private_half, None)
    return ec.derive_private_key(int.from_bytes(private_half, "big"), ec.SECP256R1())


def _body(sealed: str) -> dict:
    return json.loads(reg.unb64u(sealed[4:]))


def open_message(sealed: str, conv_priv) -> dict:
    """A `cc1:` or `cc3:` row's words, as the browser opens it (registry, by its alg)."""
    body = _body(sealed)
    v1 = conversation_keys.message_info(body["c"], body["i"], body.get("r"))
    info = reg.v3_info(v1, body["alg"]) if sealed.startswith("cc3:") else v1
    env = {k: body[k] for k in reg.envelope_fields(body["alg"])}
    return json.loads(reg.open_envelope(env, info=info, aad=info.encode(), keys=keys_for(conv_priv)))


def seal_message(words_raw: bytes, new_jwk: dict, c, i, r=None) -> str:
    """The browser's re-seal of one row (chat-v3 §3) to `new_jwk`, keeping c, i and r."""
    info = reg.v3_info(conversation_keys.message_info(c, i, r), reg.RSA_OAEP_4096)
    env = reg.seal_envelope(reg.RSA_OAEP_4096, words_raw, new_jwk, info=info, aad=info.encode())
    out = {"c": str(c), "i": int(i), **({"r": r} if r else {}), **env}
    return "cc3:" + reg.b64u(json.dumps(out, separators=(",", ":")).encode())


def reopen_raw(sealed: str, conv_priv) -> bytes:
    """A row's sealed plaintext, byte for byte (what a re-seal carries over unchanged)."""
    return json.dumps(open_message(sealed, conv_priv), sort_keys=True, separators=(",", ":")).encode()
