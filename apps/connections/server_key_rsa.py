"""canopy-web's RSA-4096 keys as a v3 sealed-connection recipient and writer.

Connections v3 (docs/vault/connections-v3/connections_v3_reference.py) seal canopy-web's entry
`rsa-oaep-4096` to a KMS `RSA_4096` `ENCRYPT_DECRYPT` key (the RECIPIENT) and sign what canopy-web
writes `rsa-pss-4096` with a KMS `RSA_4096` `SIGN_VERIFY` key (the SIGNER): a KMS RSA key does one
or the other, never both. Both live in deploy/aws/canopy-web-connections-key.cfn.yaml beside the
P-256 key of `server_key` (v1), which stays as it is: a v1 connection keeps working until its
owner re-shares it as v3, naming these keys' kids.

`CONNECTIONS_SERVER_RSA_KMS_KEY` and `CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY` (a key id, ARN or alias)
name them. canopy-web offers itself as a v3 recipient only when both are set (a v3 statement
names both or neither); unset, the default, `available()` is false and everything is v1 exactly
as before. The private halves never leave KMS: canopy-web asks `Decrypt` (RSAES_OAEP_SHA_256) for
one entry's 32-byte secret and `Sign` (RSASSA_PSS_SHA_256 over a SHA-256 digest) for one write.

Nothing here logs or raises with a secret: a KMS failure is `server_key.Unavailable` with a fixed
message, the error every caller of the v1 key already handles.
"""
from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass

from botocore.exceptions import BotoCoreError, ClientError
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings

from apps.common import crypto_registry as reg

from . import server_key
from .server_key import Unavailable

KEY_SPEC = "RSA_4096"
OAEP_ALG, PSS_ALG = "RSAES_OAEP_SHA_256", "RSASSA_PSS_SHA_256"
RETRY_AFTER_SECONDS = server_key.RETRY_AFTER_SECONDS


@dataclass(frozen=True)
class _Role:
    setting: str
    usage: str
    what: str


RECIPIENT = _Role("CONNECTIONS_SERVER_RSA_KMS_KEY", "ENCRYPT_DECRYPT", "recipient")
SIGNER = _Role("CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY", "SIGN_VERIFY", "signing")
ROLES = (RECIPIENT, SIGNER)

_lock = threading.Lock()
_cached: dict[str, tuple[str, dict]] = {}  # role.what -> (key id, public JWK)
_failed: dict[str, tuple[str, float]] = {}  # role.what -> (key id, monotonic time to try again)
_software: dict[str, rsa.RSAPrivateKey] = {}


def _reset() -> None:
    with _lock:
        _cached.clear()
        _failed.clear()


def use_software_keys_for_tests(recipient=None, signer=None) -> None:
    """Stand in local RSA-4096 keys for KMS (None, None puts KMS back). Tests only."""
    if not getattr(settings, "TESTING", False):
        raise RuntimeError("use_software_keys_for_tests is for tests only")
    _software.clear()
    if recipient is not None:
        _software[RECIPIENT.what] = recipient
    if signer is not None:
        _software[SIGNER.what] = signer
    _reset()


def _key_id(role: _Role) -> str:
    return getattr(settings, role.setting, "") or ""


def _configured(role: _Role) -> bool:
    return role.what in _software or bool(_key_id(role))


def available() -> bool:
    """Both keys are set: canopy-web may be offered as a v3 recipient and reads v3 envelopes."""
    return all(_configured(r) for r in ROLES)


def _jwk(pub) -> dict:
    jwk = {"kty": "RSA", "n": reg.b64u(pub.public_numbers().n.to_bytes(reg.RSA_BYTES, "big")),
           "e": reg.b64u(pub.public_numbers().e.to_bytes(3, "big"))}
    reg.rsa_public(jwk)  # 4096 bits, e = 65537, or ShapeError
    return jwk


def public_jwk(role: _Role = RECIPIENT) -> dict:
    """The key's public JWK (cached per process; a failure for `RETRY_AFTER_SECONDS`)."""
    if not available():
        raise Unavailable("canopy-web's RSA connection keys are not configured")
    soft = _software.get(role.what)
    if soft is not None:
        return _jwk(soft.public_key())
    key_id = _key_id(role)
    with _lock:
        hit, failed = _cached.get(role.what), _failed.get(role.what)
    if hit is not None and hit[0] == key_id:
        return dict(hit[1])
    if failed is not None and failed[0] == key_id and time.monotonic() < failed[1]:
        raise Unavailable(f"canopy-web's RSA {role.what} key could not be read")
    try:  # the network call holds no lock
        jwk = _read_public_jwk(role, key_id)
    except Unavailable:
        with _lock:
            _failed[role.what] = (key_id, time.monotonic() + RETRY_AFTER_SECONDS)
        raise
    with _lock:
        _cached[role.what] = (key_id, jwk)
        _failed.pop(role.what, None)
    return dict(jwk)


def cached_public_jwk(role: _Role = RECIPIENT) -> dict | None:
    """The public JWK if this process already holds it, else None. Never a network call."""
    if not available():
        return None
    soft = _software.get(role.what)
    if soft is not None:
        return _jwk(soft.public_key())
    with _lock:
        hit = _cached.get(role.what)
    return dict(hit[1]) if hit is not None and hit[0] == _key_id(role) else None


def _read_public_jwk(role: _Role, key_id: str) -> dict:
    try:
        out = server_key._client().get_public_key(KeyId=key_id)
        if out.get("KeySpec") != KEY_SPEC or out.get("KeyUsage") != role.usage:
            raise Unavailable(f"canopy-web's RSA {role.what} key is not an RSA_4096 {role.usage} key")
        return _jwk(serialization.load_der_public_key(bytes(out["PublicKey"])))
    except (ClientError, BotoCoreError, KeyError, ValueError, TypeError, AttributeError, reg.ShapeError):
        raise Unavailable(f"canopy-web's RSA {role.what} key could not be read") from None


def kid(role: _Role = RECIPIENT) -> str:
    """RFC 7638 thumbprint of the key: what a v3 statement's `canopy_web` (recipient) or
    `canopy_web_signer` (signer) names."""
    return reg.kid(public_jwk(role))


def decrypt(wk: bytes) -> bytes:
    """RSA-OAEP-SHA256 (empty label) decryption of one entry's `wk` by the recipient key: the
    entry's 32-byte secret. Never log it."""
    if not available():
        raise Unavailable("canopy-web's RSA connection keys are not configured")
    soft = _software.get(RECIPIENT.what)
    if soft is not None:
        try:
            return soft.decrypt(wk, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                                                 label=None))
        except ValueError:
            raise Unavailable("canopy-web's RSA recipient key could not decrypt") from None
    try:
        out = server_key._client().decrypt(KeyId=_key_id(RECIPIENT), CiphertextBlob=bytes(wk),
                                           EncryptionAlgorithm=OAEP_ALG)
        return bytes(out["Plaintext"])
    except (ClientError, BotoCoreError, KeyError, TypeError):
        raise Unavailable("canopy-web's RSA recipient key could not decrypt") from None


def key_ops() -> reg.KeyOps:
    """What `zk_seal.open_for` / `crypto_registry.open_envelope` open canopy-web's v3 entry with."""
    return reg.KeyOps(jwk=public_jwk(RECIPIENT), decrypt=decrypt)


def sign(msg: bytes) -> bytes:
    """`rsa-pss-4096` (RSASSA-PSS, SHA-256, MGF1-SHA-256, salt 32) over `msg` by the signing key.
    KMS signs the SHA-256 digest (`MessageType=DIGEST`), which is the same signature and has no
    4 KB message limit."""
    if not available():
        raise Unavailable("canopy-web's RSA connection keys are not configured")
    soft = _software.get(SIGNER.what)
    if soft is not None:
        return soft.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=reg.PSS_SALT_LEN),
                         hashes.SHA256())
    try:
        out = server_key._client().sign(KeyId=_key_id(SIGNER), Message=hashlib.sha256(msg).digest(),
                                        MessageType="DIGEST", SigningAlgorithm=PSS_ALG)
        return bytes(out["Signature"])
    except (ClientError, BotoCoreError, KeyError, TypeError):
        raise Unavailable("canopy-web's RSA signing key could not sign") from None
