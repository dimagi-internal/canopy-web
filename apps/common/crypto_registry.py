"""The algorithm registry: every public-key step canopy-web reads names its algorithm, and
every reader dispatches on that name HERE, never on a hard-coded P-256.

Design: docs/architecture/vault-crypto.md. Byte formats: docs/vault/zk-v3/zk_v3_reference.py
(the registry envelope, `rsa-oaep-4096`, `zks3`, endorsement v3) and
docs/vault/chat-v3/chat_v3_reference.py (`cc3`, `cf3`, `cfb3`); the older formats keep
their own references (zk-v1, chat-v1; zk-v2 and chat-v2 are dormant). The browser's twin
is `frontend/src/vault/registry.ts`.

Two families:

* KEMs — how a key is wrapped or a value sealed to one recipient. An ENVELOPE is
  `{"alg", <the alg's fields>, "n", "ct"}`:

    "rsa-oaep-4096"      {"alg","kid","wk","n","ct"}        RSA-OAEP-SHA256, 4096-bit key (preferred)
    "ecdh-es"            {"alg","epk","n","ct"}              P-256 ECDH-ES (hardware-bound keys only)
    "ecdh-es+mlkem1024"  {"alg","epk","kct","n","ct"}        hybrid post-quantum (dormant)

* signatures — how a person endorses a key: "rsa-pss-4096" (preferred) and "es256"
  (hardware-bound keys only).

Which algorithm may be WRITTEN for which kind of principal is policy
(`apps/common/crypto_policy.py`), not this module: the registry knows every name that
was ever written, so a reader can still read what policy no longer allows. There is no
default: an unknown name is refused, never guessed.

This module never holds a private key. `open_envelope` opens with key operations the
caller supplies (KMS's DeriveSharedSecret or Decrypt for canopy-web's own keys).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

RSA_OAEP_4096 = "rsa-oaep-4096"
ECDH_ES = "ecdh-es"
ECDH_ES_MLKEM1024 = "ecdh-es+mlkem1024"
RSA_PSS_4096 = "rsa-pss-4096"
ES256 = "es256"

NONCE_LEN, TAG_LEN, POINT_LEN, KCT_LEN = 12, 16, 65, 1568
RSA_BITS, RSA_BYTES, RSA_E = 4096, 512, 65537
SECRET_LEN, PSS_SALT_LEN, KID_LEN = 32, 32, 32


class ShapeError(ValueError):
    """A wrap, envelope, key or signature that is not the shape its algorithm makes."""


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64u(value) -> bytes:
    if not isinstance(value, str) or not all(c.isalnum() or c in "-_" for c in value) or len(value) % 4 == 1:
        raise ShapeError("not base64url")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ShapeError("not base64url") from exc


def _hkdf(ikm: bytes, salt: bytes, info: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(ikm)


# ── keys ─────────────────────────────────────────────────────────────────────────────


def _point(pub: ec.EllipticCurvePublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def ec_public(jwk) -> ec.EllipticCurvePublicKey:
    if not isinstance(jwk, dict) or jwk.get("kty") not in (None, "EC") or jwk.get("crv") not in (None, "P-256"):
        raise ShapeError("not a P-256 public key")
    x, y = unb64u(jwk.get("x", "")), unb64u(jwk.get("y", ""))
    if len(x) != 32 or len(y) != 32:
        raise ShapeError("not a P-256 public key")
    try:
        return ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b"\x04" + x + y)
    except ValueError as exc:
        raise ShapeError("not a point on P-256") from exc


def rsa_public(jwk) -> rsa.RSAPublicKey:
    """An RSA public key from its JWK: exactly 4096 bits, e = 65537 (zk-v3 §0)."""
    if not isinstance(jwk, dict) or jwk.get("kty") != "RSA":
        raise ShapeError("not an RSA public key")
    n_raw, e_raw = unb64u(jwk.get("n", "")), unb64u(jwk.get("e", ""))
    if len(n_raw) != RSA_BYTES or n_raw[0] < 0x80:
        raise ShapeError(f"an RSA key here is {RSA_BITS} bits")
    if int.from_bytes(e_raw, "big") != RSA_E or e_raw[:1] == b"\x00":
        raise ShapeError("an RSA key here has e = 65537")
    return rsa.RSAPublicNumbers(RSA_E, int.from_bytes(n_raw, "big")).public_key()


def key_type(jwk) -> str:
    """"RSA" or "EC" — after checking the key is one this registry can use."""
    if isinstance(jwk, dict) and jwk.get("kty") == "RSA":
        rsa_public(jwk)
        return "RSA"
    ec_public(jwk)
    return "EC"


def kid(jwk: dict) -> str:
    """RFC 7638 thumbprint of an EC or RSA public JWK (an EC key's is its zk-v1 jkt)."""
    if key_type(jwk) == "RSA":
        canon = {"e": jwk["e"], "kty": "RSA", "n": jwk["n"]}
    else:
        canon = {"crv": "P-256", "kty": "EC", "x": jwk["x"], "y": jwk["y"]}
    return b64u(hashlib.sha256(json.dumps(canon, separators=(",", ":"), sort_keys=True).encode()).digest())


# ── info strings ─────────────────────────────────────────────────────────────────────

_V1 = ("canopy-vault/v1/", "canopy-chat/v1/")


def _swap_version(v1_info: str, to: str) -> str:
    for old in _V1:
        if v1_info.startswith(old):
            return old.replace("/v1/", f"/{to}/") + v1_info[len(old):]
    raise ShapeError(f"not a v1 info string: {v1_info!r}")


def v3_info(v1_info: str, alg: str) -> str:
    """zk-v3 §2: the info every v3 container (zks3, cc3, cf3, cfb3) uses, for every alg."""
    return f"{_swap_version(v1_info, 'v3')}|{alg}"


def bare_info(alg: str, v1_info: str) -> str:
    """The info of a bare key wrap (VK to a device or member, a conversation key to a
    person): decided by its alg. ecdh-es keeps v1's, the dormant hybrid zk-v2's, every
    alg added since v3's."""
    return kem(alg).bare_info(v1_info)


# ── KEMs ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class KeyOps:
    """What a caller that holds a private key (or asks KMS to use one) lends `open_envelope`.
    `jwk`: the recipient's OWN public key — the salt is always made from it, never from the
    envelope. `derive(epk_jwk) -> Z` for an EC key; `decrypt(wk) -> s` for an RSA key."""

    jwk: dict
    derive: Callable[[dict], bytes] | None = None
    decrypt: Callable[[bytes], bytes] | None = None


@dataclass(frozen=True)
class Kem:
    name: str
    key_kty: str
    fields: frozenset
    #: "preferred", "restricted" (hardware-bound keys only) or "dormant" — informational;
    #: crypto_policy decides what may be written.
    status: str
    info_version: str

    def bare_info(self, v1_info: str) -> str:
        if self.info_version == "v1":
            if not v1_info.startswith(_V1):
                raise ShapeError(f"not a v1 info string: {v1_info!r}")
            return v1_info
        if self.info_version == "v2":
            return _swap_version(v1_info, "v2")
        return v3_info(v1_info, self.name)

    def check_fields(self, env: dict, what: str, *, on_curve: bool = True) -> None:
        if self.name == RSA_OAEP_4096:
            if len(unb64u(env["kid"])) != KID_LEN:
                raise ShapeError(f"{what}.kid must be a SHA-256 key thumbprint")
            if len(unb64u(env["wk"])) != RSA_BYTES:
                raise ShapeError(f"{what}.wk must be a {RSA_BYTES}-byte RSA-OAEP ciphertext")
            return
        epk = unb64u(env["epk"])
        if len(epk) != POINT_LEN or epk[0] != 4:
            raise ShapeError(f"{what}.epk must be an uncompressed P-256 point")
        if on_curve:
            try:
                ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), epk)
            except ValueError as exc:
                raise ShapeError(f"{what}.epk is not a point on P-256") from exc
        if self.name == ECDH_ES_MLKEM1024 and len(unb64u(env["kct"])) != KCT_LEN:
            raise ShapeError(f"{what}.kct must be a {KCT_LEN}-byte ML-KEM-1024 ciphertext")

    def kek(self, env: dict, info: str, keys: KeyOps) -> bytes:
        """The envelope's KEK, for the holder of `keys`. ShapeError when the key cannot open
        this alg at all."""
        if self.name == RSA_OAEP_4096:
            if keys.decrypt is None or key_type(keys.jwk) != "RSA":
                raise ShapeError("an rsa-oaep-4096 envelope opens only with an RSA key")
            own = kid(keys.jwk)
            if env["kid"] != own:
                raise ShapeError("this envelope is for another RSA key")
            wk = unb64u(env["wk"])
            secret = keys.decrypt(wk)
            if len(secret) != SECRET_LEN:
                raise ShapeError("the RSA-OAEP secret is not 32 bytes")
            return _hkdf(secret, hashlib.sha256(wk).digest() + unb64u(own), info)
        if self.name == ECDH_ES:
            if keys.derive is None or key_type(keys.jwk) != "EC":
                raise ShapeError("an ecdh-es envelope opens only with a P-256 key")
            epk = unb64u(env["epk"])
            epk_jwk = {"kty": "EC", "crv": "P-256", "x": b64u(epk[1:33]), "y": b64u(epk[33:])}
            return _hkdf(keys.derive(epk_jwk), epk + _point(ec_public(keys.jwk)), info)
        raise ShapeError(f"{self.name} is dormant: canopy-web holds no key that opens it")


KEMS: dict[str, Kem] = {k.name: k for k in (
    Kem(RSA_OAEP_4096, "RSA", frozenset({"kid", "wk"}), "preferred", "v3"),
    Kem(ECDH_ES, "EC", frozenset({"epk"}), "restricted", "v1"),
    Kem(ECDH_ES_MLKEM1024, "EC", frozenset({"epk", "kct"}), "dormant", "v2"),
)}


def kem(name) -> Kem:
    if not isinstance(name, str) or name not in KEMS:
        raise ShapeError(f"unknown key-encapsulation alg {name!r}: one of {sorted(KEMS)}")
    return KEMS[name]


def kem_for_key(jwk) -> str:
    """The KEM a recipient key receives: an RSA key rsa-oaep-4096, a P-256 key ecdh-es.
    (A key with an ML-KEM half would also take the dormant hybrid; none exists.)"""
    return RSA_OAEP_4096 if key_type(jwk) == "RSA" else ECDH_ES


def declared_kty(jwk) -> str | None:
    """The key type a stored JWK says it is ("RSA" / "EC"), without re-validating it: a
    stored key was checked when it was registered. A JWK with no kty is zk-v1's P-256."""
    if not isinstance(jwk, dict):
        return None
    kty = jwk.get("kty", "EC")
    return kty if kty in ("RSA", "EC") else None


def key_takes(alg: str, jwk) -> bool:
    """Can a wrap or envelope of `alg` be made to the (stored) key `jwk` at all?"""
    return alg in KEMS and KEMS[alg].key_kty == declared_kty(jwk)


def check_envelope(value, *, what: str = "wrap", plaintext_len: int | tuple[int, ...] | range | None = None,
                   algs=None, extra: frozenset = frozenset(), on_curve: bool = True) -> dict:
    """Shape only: a registry envelope `{"alg", <alg fields>, "n", "ct"}` plus the binding
    fields `extra` a container adds (cc3's c/i/r, zks3's kind/target). `algs` narrows the
    names a caller reads; `plaintext_len` the length (lengths, or a range) of what `ct`
    holds. A field that is None is absent (an API schema's unset member). `on_curve=False`
    checks an `epk`'s length and form only, as the vault's wrap check always has."""
    if isinstance(value, dict):
        value = {k: v for k, v in value.items() if v is not None}
    alg = value.get("alg") if isinstance(value, dict) else None
    entry = kem(alg) if isinstance(alg, str) and alg in KEMS else None
    if entry is None or (algs is not None and alg not in algs):
        allowed = sorted(algs if algs is not None else KEMS)
        raise ShapeError(f"{what}: alg must be one of {allowed}")
    want = {"alg", "n", "ct"} | entry.fields
    if set(value) - set(extra) != want:
        raise ShapeError(f"{what}: an {alg} envelope is exactly {sorted(want)}")
    entry.check_fields(value, what, on_curve=on_curve)
    if len(unb64u(value["n"])) != NONCE_LEN:
        raise ShapeError(f"{what}.n must be a 12-byte nonce")
    ct = unb64u(value["ct"])
    lens = (plaintext_len,) if isinstance(plaintext_len, int) else plaintext_len
    if len(ct) < TAG_LEN or (lens is not None and len(ct) - TAG_LEN not in lens):
        raise ShapeError(f"{what}.ct is not the length this envelope must have")
    return dict(value)


def seal_envelope(alg: str, plaintext: bytes, recipient_jwk: dict, *, info: str, aad: bytes,
                  _secret: bytes | None = None, _nonce: bytes | None = None, _ephemeral=None) -> dict:
    """`plaintext` in an `alg` envelope to the public key `recipient_jwk` (zk-v3 §1, §1b):
    canopy-web's writer for what it mints itself (`zk_seal.seal_for_agent`). The `_` keyword
    arguments exist only so a test can pin the randomness; OAEP's own seed is always random."""
    entry = kem(alg)
    if not key_takes(alg, recipient_jwk):
        raise ShapeError(f"an {alg} envelope cannot be made to this key")
    nonce = _nonce or os.urandom(NONCE_LEN)
    if alg == RSA_OAEP_4096:
        secret = _secret or os.urandom(SECRET_LEN)
        wk = rsa_public(recipient_jwk).encrypt(
            secret, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        own = kid(recipient_jwk)
        k = _hkdf(secret, hashlib.sha256(wk).digest() + unb64u(own), info)
        return {"alg": alg, "kid": own, "wk": b64u(wk), "n": b64u(nonce), "ct": b64u(AESGCM(k).encrypt(nonce, plaintext, aad))}
    if entry.name == ECDH_ES:
        e = _ephemeral or ec.generate_private_key(ec.SECP256R1())
        q = ec_public(recipient_jwk)
        epk = _point(e.public_key())
        k = _hkdf(e.exchange(ec.ECDH(), q), epk + _point(q), info)
        return {"alg": alg, "epk": b64u(epk), "n": b64u(nonce), "ct": b64u(AESGCM(k).encrypt(nonce, plaintext, aad))}
    raise ShapeError(f"{alg} is dormant: nothing writes it")


def envelope_fields(alg: str) -> frozenset:
    """Every field an `alg` envelope carries, alg / n / ct included."""
    return frozenset({"alg", "n", "ct"}) | kem(alg).fields


def open_envelope(env: dict, *, info: str, aad: bytes, keys: KeyOps) -> bytes:
    """The plaintext of a registry envelope, for the holder of `keys`. Dispatches on the
    envelope's own alg; ShapeError for an alg `keys` cannot open, cryptography's
    InvalidTag when the binding (info, aad, recipient) does not match."""
    alg = kem(env.get("alg"))
    check_envelope(env, what="envelope", extra=frozenset(set(env) - envelope_fields(alg.name)))
    k = alg.kek(env, info, keys)
    return AESGCM(k).decrypt(unb64u(env["n"]), unb64u(env["ct"]), aad)


# ── signatures ───────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Sig:
    name: str
    key_kty: str
    sig_len: int
    status: str

    def verify(self, msg: bytes, sig: bytes, signer_jwk) -> bool:
        """Never raises."""
        try:
            if len(sig) != self.sig_len:
                return False
            if self.name == RSA_PSS_4096:
                rsa_public(signer_jwk).verify(
                    sig, msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=PSS_SALT_LEN),
                    hashes.SHA256())
                return True
            der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
            ec_public(signer_jwk).verify(der, msg, ec.ECDSA(hashes.SHA256()))
            return True
        except (InvalidSignature, ShapeError, ValueError, TypeError, AttributeError):
            return False


SIGS: dict[str, Sig] = {s.name: s for s in (
    Sig(RSA_PSS_4096, "RSA", RSA_BYTES, "preferred"),
    Sig(ES256, "EC", 64, "restricted"),
)}


def sig(name) -> Sig:
    if not isinstance(name, str) or name not in SIGS:
        raise ShapeError(f"unknown signature alg {name!r}: one of {sorted(SIGS)}")
    return SIGS[name]


def sig_for_key(jwk) -> str:
    return RSA_PSS_4096 if key_type(jwk) == "RSA" else ES256


def verify(sig_alg: str, msg: bytes, signature: str, signer_jwk) -> bool:
    """Is `signature` (b64u) `signer_jwk`'s `sig_alg` signature over `msg`? Never raises:
    an unknown alg, a key of the wrong type or junk is simply not a signature."""
    try:
        entry = sig(sig_alg)
        if key_type(signer_jwk) != entry.key_kty:
            return False
        return entry.verify(msg, unb64u(signature), signer_jwk)
    except ShapeError:
        return False
