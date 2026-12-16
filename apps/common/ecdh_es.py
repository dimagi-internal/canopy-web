"""ECDH-ES on P-256: the vault's wrap (`frontend/src/vault/zk.ts::wrapEcdhEs`), for the
server's side of a WRITE-ONLY path.

canopy-web uses it to seal something to a public key whose private half it does not
hold: a sensitive conversation's words to the conversation's key, and that key's
private half to each of its people's vault keys (`canopy_sessions.conversation_keys`).
It has no unwrap on purpose: nothing here can open what it makes.

The construction, byte for byte as `wrapEcdhEs` (docs/vault/zk-v1/zk_v1_reference.py §3):

    E      = a fresh P-256 key pair
    Z      = ECDH(E, Q)                       (the 32-byte x-coordinate)
    KEK    = HKDF-SHA256(Z, salt = E_pub || Q_pub (X9.62 uncompressed), info, L = 32)
    ct     = AES-256-GCM(KEK, nonce12, plaintext, aad = info)   (tag appended)
    wrap   = {"alg": "ecdh-es", "epk": b64u(E_pub), "n": b64u(nonce), "ct": b64u(ct)}

base64url without padding throughout.

Readers also accept the hybrid post-quantum wrap, `alg` "ecdh-es+mlkem1024"
(docs/vault/zk-v2/zk_v2_reference.py §1, §3): the same object plus `kct`, the 1568-byte
ML-KEM-1024 ciphertext. `check_wrap` takes either; nothing here writes one yet. Both are
entries of the algorithm registry (`apps/common/crypto_registry.py`), which `check_wrap`
dispatches through; by policy (`crypto_policy`) the hybrid is dormant and ecdh-es is, in the
end state, for keys held in a Secure Enclave or TPM (docs/architecture/vault-crypto.md).
"""
from __future__ import annotations

import hashlib
import json
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import crypto_registry as registry
from .crypto_registry import ShapeError, b64u, unb64u  # noqa: F401 — this module's API since zk-v1

ALG_V1 = registry.ECDH_ES
#: zk-v2 §1: P-256 ECDH and ML-KEM-1024 together (KEK from Z || ss).
ALG_HYBRID = registry.ECDH_ES_MLKEM1024
#: Every `alg` a wrap may name. `wrap` still writes only ALG_V1.
ALG = frozenset({ALG_V1, ALG_HYBRID})
NONCE_LEN = 12
TAG_LEN = 16
POINT_LEN = 65
#: An ML-KEM-1024 ciphertext (and encapsulation key) is 1568 bytes.
KCT_LEN = 1568


def _point(pub: ec.EllipticCurvePublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def jwk_of(pub: ec.EllipticCurvePublicKey) -> dict:
    p = _point(pub)
    return {"kty": "EC", "crv": "P-256", "x": b64u(p[1:33]), "y": b64u(p[33:])}


def public_key(jwk: dict) -> ec.EllipticCurvePublicKey:
    """A P-256 public key from its JWK; ShapeError for anything else."""
    if not isinstance(jwk, dict):
        raise ShapeError("a public key is a P-256 JWK")
    x, y = unb64u(jwk.get("x", "")), unb64u(jwk.get("y", ""))
    if len(x) != 32 or len(y) != 32:
        raise ShapeError("not a P-256 public key")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b"\x04" + x + y)
    except ValueError as exc:
        raise ShapeError("not a point on P-256") from exc


def jkt(jwk: dict) -> str:
    """RFC 7638 thumbprint of an EC public JWK (as `zk.ts::jkt` computes it)."""
    canon = json.dumps({"crv": "P-256", "kty": "EC", "x": jwk.get("x", ""), "y": jwk.get("y", "")},
                       separators=(",", ":"), sort_keys=True)
    return b64u(hashlib.sha256(canon.encode()).digest())


def generate() -> tuple[bytes, dict]:
    """A fresh key pair: (its 32-byte private scalar, its public JWK). The caller
    wraps the scalar and lets it go; nothing here keeps it."""
    priv = ec.generate_private_key(ec.SECP256R1())
    return priv.private_numbers().private_value.to_bytes(32, "big"), jwk_of(priv.public_key())


def wrap(plaintext: bytes, recipient_jwk: dict, info: str, *,
         _ephemeral: ec.EllipticCurvePrivateKey | None = None, _nonce: bytes | None = None) -> dict:
    """`plaintext` sealed to `recipient_jwk` under `info`. `_ephemeral` / `_nonce`
    exist only so the cross-language vector can pin the randomness."""
    q = public_key(recipient_jwk)
    e = _ephemeral or ec.generate_private_key(ec.SECP256R1())
    nonce = _nonce or os.urandom(NONCE_LEN)
    epk = _point(e.public_key())
    kek = HKDF(algorithm=hashes.SHA256(), length=32, salt=epk + _point(q),
               info=info.encode()).derive(e.exchange(ec.ECDH(), q))
    return {"alg": ALG_V1, "epk": b64u(epk), "n": b64u(nonce),
            "ct": b64u(AESGCM(kek).encrypt(nonce, plaintext, info.encode()))}


def check_wrap(value, *, plaintext_len: int | tuple[int, ...] | None = None) -> dict:
    """Shape only — the server cannot open a wrap, so this is all it can check:
    `{alg: "ecdh-es", epk: a P-256 point, n: 12 bytes, ct: ≥ a tag}`, or the hybrid
    `{alg: "ecdh-es+mlkem1024", epk, kct: 1568 bytes, n, ct}`. `plaintext_len`: the
    length (or lengths) the wrapped secret may have. A field that is None is absent (an
    API schema's unset `kct`). The P-256 algs of the registry (`crypto_registry.check_envelope`,
    which also reads rsa-oaep-4096: this module's callers wrap to P-256 keys only)."""
    return registry.check_envelope(value, plaintext_len=plaintext_len, algs=ALG)
