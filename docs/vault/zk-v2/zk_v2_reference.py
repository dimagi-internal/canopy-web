"""Canopy Vault zero-knowledge v2 (hybrid post-quantum) — REFERENCE implementation +
test-vector generator.

Normative definition of every byte format that changes in the hybrid rollout
(dormant: no policy allows it; docs/architecture/vault-crypto.md § The registry). Every
implementation (browser, the canopy CLI, canopy-web's shape checks) must reproduce
`zk_v2_vectors.json` byte for byte. Everything zk-v1 defines and this file does not
mention is unchanged (docs/vault/zk-v1/zk_v1_reference.py): `zk1:` values (§2), the
keyset seals (§4, §4b, §4c), recovery wraps (§5).

Primitives: those of zk-v1 (P-256 ECDH, HKDF-SHA256 L=32, AES-256-GCM with a 12-byte
nonce and the 16-byte tag appended) plus ML-KEM-1024 (FIPS 203). Encodings: b64u =
base64url WITHOUT padding; P-256 points X9.62 uncompressed (65 bytes); strings UTF-8.

0. RECIPIENT KEYS. A recipient (device, person, conversation) has TWO public keys:
     Q   its P-256 point, named by jkt (RFC 7638 thumbprint of its JWK), as in v1;
     ek  its ML-KEM-1024 encapsulation key (1568 bytes), named by
            kem_kt = b64u(SHA-256(ek))
   The ML-KEM private key is kept as its 64-byte FIPS 203 seed `d || z`
   (ML-KEM.KeyGen_internal(d, z)); `ek` is derived from it. pyca `cryptography`
   `MLKEM1024PrivateKey.from_seed_bytes(seed)` and @noble/post-quantum
   `ml_kem1024.keygen(seed)` agree on this layout (the vectors pin it).

1. THE HYBRID KEM ("ecdh-es+mlkem1024"), used everywhere v1 used "ecdh-es":
     E          = fresh ephemeral P-256 key pair
     Z          = ECDH(E_priv, Q)                         (32-byte x-coordinate)
     (ss, kct)  = ML-KEM-1024.Encaps(ek)                  (ss 32 bytes, kct 1568 bytes)
     salt       = E_pub(65) || Q(65) || SHA-256(kct) || SHA-256(ek)
     info       = v2_info(<the v1 info string>)            (see below)
     KEK        = HKDF-SHA256(ikm = Z || ss, salt, info, L = 32)
   v2_info(s) replaces the version segment of a v1 info string: the first
   "canopy-vault/v1/" becomes "canopy-vault/v2/", the first "canopy-chat/v1/" becomes
   "canopy-chat/v2/". Anything else is refused. So a v2 KEK can never equal a v1 KEK.
   A reader recomputes the salt from the wrap's own epk and kct and its OWN Q and ek;
   it never takes Q or ek from the wrap. (Swapping kct between wraps, or replaying a
   wrap to a different ek, then fails.)

3. VAULT WRAP of VK to a device or member (zk-v1 §3, new alg):
            info = v2_info(v1 info)  i.e.
                   device: "canopy-vault/v2/wrap-device|{agent_id}|{kv}|{jkt}"
                   person: "canopy-vault/v2/wrap-member|{agent_id}|{kv}|{user_id}"
            wrap = {"alg":"ecdh-es+mlkem1024","epk":b64u(E_pub),"kct":b64u(kct),
                    "n":b64u(nonce12),"ct":b64u(AES-GCM(KEK, nonce, VK, aad=info))}
   (JSON key order as written; readers parse, never byte-compare.) `ct` is 48 bytes
   for a 32-byte VK, exactly as v1. Readers dispatch on `alg`: "ecdh-es" is the v1
   construction, "ecdh-es+mlkem1024" this one; anything else is refused — there is
   no default.

6. VALUE SEALED TO RECIPIENTS — "zks2" (zk-v1 §6, hybrid):
   For each recipient (kind "device": target = the device's ECDH jkt;
                       kind "member": target = the user_id):
            E, Z, (ss, kct) as §1, per recipient
            info = "canopy-vault/v2/seal-value|{agent_id}|{name}|{kv}|{kind}:{target}"
            K    = HKDF-SHA256(ikm = Z || ss, salt = §1 salt, info)
            r    = {"kind":kind,"target":target,"kem_kt":kem_kt(ek),
                    "epk":JWK(E_pub) {"kty","crv","x","y"},"kct":b64u(kct),
                    "ct":b64u(nonce12 || AES-GCM(K, nonce, utf8(plaintext), aad=value aad))}
            store = "zks2:" + b64u(utf8(JSON {"v":2,"alg":"ecdh-es+mlkem1024","kv":kv,"r":[r, ...]}))
   value aad = zk-v1 §2's, UNCHANGED: "canopy-vault/v1/value|{agent_id}|{name}|{kv}"
   (the value format is not versioned; the KEK's info is). Unlike zks1, zks2 names
   its algorithm and uses the §1 salt (zks1 used an empty salt). `kem_kt` lets a
   reader find which of its ML-KEM keys the entry is for, and lets a writer's peers
   see which key it sealed to. One zks2 value holds only hybrid entries: a value
   sealed to a mix of classical and hybrid recipients stays zks1 (design § Writers).

7. ENDORSEMENT v2 — binds the ML-KEM key too (still ECDSA P-256, as zk-v1 §7):
            msg  = "canopy-vault/v2/endorse|{agent_id}|{kind}|{target}|{key_jkt}|{kem_kt}"
            sig  = ECDSA-P256-SHA256(utf8(msg)) by the endorser's person key, P1363 r||s
            endorsement = {"v":2,"kind","target","key_jkt","kem_kt","by","by_jkt","sig"}
   An endorsement with "v": 2 is verified ONLY against the v2 message (and must carry
   kem_kt); one without "v" is a v1 endorsement (zk-v1 §7) and endorses no ML-KEM key.
   A writer seals hybrid only to a recipient whose kem_kt a key it trusts endorsed:
   otherwise a hostile server could substitute its own ek.

AMBIGUITIES IN THE DESIGN DOC, AND HOW THIS FILE RESOLVES THEM
  * Which info string a hybrid derivation uses: the v1 info with the version segment
    replaced (`v2_info`), for wraps, zks2 entries and (chat-v2) envelopes alike.
  * zks2's salt: the design gives the general §1 salt and says v2 drops v1's empty
    salt, but did not spell it for zks2. zks2 uses the §1 salt.
  * zks2's AES-GCM aad: the §2 value aad, unchanged ("as in v1").
  * Endorsement v2's object shape: the design gave only the message. It gains an
    explicit "v": 2 and "kem_kt", so a reader picks the message by version, not by
    guessing from which fields are present.
  * A wrap's ML-KEM half: kct is exactly 1568 bytes; the ss never leaves the KEM.

THE VECTORS: what is fixed, and why both sides can be reproduced
  pyca `cryptography` (the version canopy-web pins) has ML-KEM-1024 but no
  deterministic Encaps. So this file carries `_encaps_internal`, FIPS 203
  ML-KEM.Encaps_internal(ek, m) written out in pure Python (Algorithms 14 and 17)
  — FOR VECTORS ONLY: it is slow and not constant time, and production writers use
  the library's randomized Encaps. Every vector fixes:
    - the ephemeral P-256 scalar of each wrap / entry,
    - the ML-KEM encapsulation randomness m (32 bytes) of each wrap / entry,
    - the AES-GCM nonce,
  and the generator CHECKS that pyca's own Decaps of the resulting kct returns the
  same ss (a wrong kct decapsulates to an unrelated "implicit rejection" secret, so a
  bug here cannot go unnoticed). @noble/post-quantum `ml_kem1024.encapsulate(ek, m)`
  takes the same m and reproduces kct byte for byte, so the browser checks the WRITER
  outputs too. A reader without deterministic Encaps (the CLI on pyca) checks the
  DECAPSULATION side: from the seed and the stored kct it must derive the vector's
  `*_kem_ss_hex`, `*_ecdh_z_hex` and `*_kek_hex`, then open the wrap.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, mlkem
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ALG_V1 = "ecdh-es"
ALG_HYBRID = "ecdh-es+mlkem1024"
EK_LEN, KCT_LEN, SS_LEN, SEED_LEN = 1568, 1568, 32, 64


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hkdf(ikm: bytes, salt: bytes, info: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(ikm)


def sha256(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


def point(pub: ec.EllipticCurvePublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def jwk(pub: ec.EllipticCurvePublicKey) -> dict:
    p = point(pub)
    return {"kty": "EC", "crv": "P-256", "x": b64u(p[1:33]), "y": b64u(p[33:])}


def jkt(pub: ec.EllipticCurvePublicKey) -> str:
    j = jwk(pub)
    canon = json.dumps({"crv": j["crv"], "kty": j["kty"], "x": j["x"], "y": j["y"]},
                       separators=(",", ":"), sort_keys=True)
    return b64u(sha256(canon.encode()))


# --- 0. ML-KEM keys ---------------------------------------------------------------------
def kem_private(seed: bytes) -> mlkem.MLKEM1024PrivateKey:
    if len(seed) != SEED_LEN:
        raise ValueError("an ML-KEM-1024 seed is 64 bytes (d || z)")
    return mlkem.MLKEM1024PrivateKey.from_seed_bytes(seed)


def kem_public(seed: bytes) -> bytes:
    """ek, the 1568-byte encapsulation key of `seed`."""
    return kem_private(seed).public_key().public_bytes_raw()


def kem_kt(ek: bytes) -> str:
    if len(ek) != EK_LEN:
        raise ValueError("an ML-KEM-1024 encapsulation key is 1568 bytes")
    return b64u(sha256(ek))


# --- 1. the hybrid KEM ---------------------------------------------------------------------
_V1_TO_V2 = (("canopy-vault/v1/", "canopy-vault/v2/"), ("canopy-chat/v1/", "canopy-chat/v2/"))


def v2_info(v1_info: str) -> str:
    """The hybrid derivation's info: the v1 info with its version segment replaced."""
    for old, new in _V1_TO_V2:
        if v1_info.startswith(old):
            return new + v1_info[len(old):]
    raise ValueError(f"not a v1 info string: {v1_info!r}")


def hybrid_salt(epk: bytes, q_point: bytes, kct: bytes, ek: bytes) -> bytes:
    if len(epk) != 65 or len(q_point) != 65 or len(kct) != KCT_LEN or len(ek) != EK_LEN:
        raise ValueError("hybrid salt inputs have the wrong length")
    return epk + q_point + sha256(kct) + sha256(ek)


def hybrid_kek(z: bytes, ss: bytes, epk: bytes, q_point: bytes, kct: bytes, ek: bytes, info: str) -> bytes:
    """KEK = HKDF-SHA256(Z || ss, salt = E_pub || Q || SHA-256(kct) || SHA-256(ek), info)."""
    if len(z) != 32 or len(ss) != SS_LEN:
        raise ValueError("Z and ss are 32 bytes each")
    return hkdf(z + ss, hybrid_salt(epk, q_point, kct, ek), info)


def encapsulate(ek: bytes, m: bytes | None = None) -> tuple[bytes, bytes]:
    """(ss, kct). Production: the library's randomized Encaps. `m` is for vectors only."""
    if m is None:
        return mlkem.MLKEM1024PublicKey.from_public_bytes(ek).encapsulate()
    return _encaps_internal(ek, m)


def _hybrid_secrets(q_pub, ek, e_priv, m):
    """(epk, Z, ss, kct) of one hybrid encapsulation to (Q, ek)."""
    z = e_priv.exchange(ec.ECDH(), q_pub)
    ss, kct = encapsulate(ek, m)
    return point(e_priv.public_key()), z, ss, kct


# --- 3. vault wraps ----------------------------------------------------------------------------
def device_info(agent_id, kv, device_jkt) -> str:
    return v2_info(f"canopy-vault/v1/wrap-device|{agent_id}|{kv}|{device_jkt}")


def member_info(agent_id, kv, user_id) -> str:
    return v2_info(f"canopy-vault/v1/wrap-member|{agent_id}|{kv}|{user_id}")


def wrap_hybrid(plaintext: bytes, q_pub, ek: bytes, info: str, e_priv, m: bytes | None, nonce: bytes) -> dict:
    """`plaintext` wrapped to (Q, ek) under the (already v2) `info`."""
    epk, z, ss, kct = _hybrid_secrets(q_pub, ek, e_priv, m)
    kek = hybrid_kek(z, ss, epk, point(q_pub), kct, ek, info)
    return {"alg": ALG_HYBRID, "epk": b64u(epk), "kct": b64u(kct), "n": b64u(nonce),
            "ct": b64u(AESGCM(kek).encrypt(nonce, plaintext, info.encode()))}


def unwrap_hybrid_with(wrap: dict, z: bytes, ss: bytes, q_point: bytes, ek: bytes, info: str) -> bytes:
    """For keys that only expose ECDH(Z) and Decaps(ss) — a Secure Enclave, a KMS
    broker: the caller computes both itself from wrap["epk"] and wrap["kct"]."""
    if wrap.get("alg") != ALG_HYBRID:
        raise ValueError("not an ecdh-es+mlkem1024 wrap")
    kek = hybrid_kek(z, ss, unb64u(wrap["epk"]), q_point, unb64u(wrap["kct"]), ek, info)
    return AESGCM(kek).decrypt(unb64u(wrap["n"]), unb64u(wrap["ct"]), info.encode())


def unwrap_hybrid(wrap: dict, recipient_priv, kem_seed: bytes, info: str) -> bytes:
    kct = unb64u(wrap["kct"])
    if len(kct) != KCT_LEN:
        raise ValueError("kct must be 1568 bytes")
    epk = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(wrap["epk"]))
    z = recipient_priv.exchange(ec.ECDH(), epk)
    kem = kem_private(kem_seed)
    ss = kem.decapsulate(kct)
    return unwrap_hybrid_with(wrap, z, ss, point(recipient_priv.public_key()),
                              kem.public_key().public_bytes_raw(), info)


# --- 6. zks2 -------------------------------------------------------------------------------------
SEALED_V2_PREFIX = "zks2:"


def value_aad(agent_id, name, kv) -> bytes:
    return f"canopy-vault/v1/value|{agent_id}|{name}|{kv}".encode()


def seal_info(agent_id, name, kv, kind, target) -> str:
    return v2_info(f"canopy-vault/v1/seal-value|{agent_id}|{name}|{kv}|{kind}:{target}")


def seal_value(plaintext, agent_id, name, kv, recipients, ephemerals, ms, nonces) -> str:
    """`recipients`: [(kind, target, P-256 public key, ek)]; one ephemeral, m and nonce each."""
    out = []
    for (kind, target, q, ek), e, m, nonce in zip(recipients, ephemerals, ms, nonces):
        epk, z, ss, kct = _hybrid_secrets(q, ek, e, m)
        k = hybrid_kek(z, ss, epk, point(q), kct, ek, seal_info(agent_id, name, kv, kind, target))
        out.append({"kind": kind, "target": target, "kem_kt": kem_kt(ek), "epk": jwk(e.public_key()),
                    "kct": b64u(kct),
                    "ct": b64u(nonce + AESGCM(k).encrypt(nonce, plaintext.encode(),
                                                         value_aad(agent_id, name, kv)))})
    body = {"v": 2, "alg": ALG_HYBRID, "kv": kv, "r": out}
    return SEALED_V2_PREFIX + b64u(json.dumps(body, separators=(",", ":")).encode())


def open_sealed_value(stored, agent_id, name, kind, target, recipient_priv, kem_seed) -> str:
    if not stored.startswith(SEALED_V2_PREFIX):
        raise ValueError("not a zks2 value")
    body = json.loads(unb64u(stored[len(SEALED_V2_PREFIX):]))
    if body.get("v") != 2 or body.get("alg") != ALG_HYBRID:
        raise ValueError("unsupported zks2 value")
    r = next(x for x in body["r"] if x["kind"] == kind and x["target"] == target)
    kem = kem_private(kem_seed)
    ek = kem.public_key().public_bytes_raw()
    if r["kem_kt"] != kem_kt(ek):
        raise ValueError("this entry is sealed to another ML-KEM key")
    epk = b"\x04" + unb64u(r["epk"]["x"]) + unb64u(r["epk"]["y"])
    z = recipient_priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), epk))
    kct = unb64u(r["kct"])
    k = hybrid_kek(z, kem.decapsulate(kct), epk, point(recipient_priv.public_key()), kct, ek,
                   seal_info(agent_id, name, body["kv"], kind, target))
    blob = unb64u(r["ct"])
    return AESGCM(k).decrypt(blob[:12], blob[12:], value_aad(agent_id, name, body["kv"])).decode()


# --- 7. endorsement v2 -------------------------------------------------------------------------------
def endorse_msg(agent_id, kind, target, key_jkt, kem_kt_) -> str:
    return f"canopy-vault/v2/endorse|{agent_id}|{kind}|{target}|{key_jkt}|{kem_kt_}"


def endorse(agent_id, kind, target, recipient_pub, recipient_ek, endorser_priv, endorser_user_id) -> dict:
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    key_jkt, kt = jkt(recipient_pub), kem_kt(recipient_ek)
    der = endorser_priv.sign(endorse_msg(agent_id, kind, target, key_jkt, kt).encode(),
                             ec.ECDSA(hashes.SHA256(), deterministic_signing=True))
    r, s = decode_dss_signature(der)
    return {"v": 2, "kind": kind, "target": target, "key_jkt": key_jkt, "kem_kt": kt,
            "by": endorser_user_id, "by_jkt": jkt(endorser_priv.public_key()),
            "sig": b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}


def verify_endorsement(e, agent_id, endorser_pub) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    if e.get("v") != 2 or not e.get("kem_kt"):
        return False
    raw = unb64u(e["sig"])
    if len(raw) != 64 or e["by_jkt"] != jkt(endorser_pub):
        return False
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        endorser_pub.verify(der, endorse_msg(agent_id, e["kind"], e["target"], e["key_jkt"], e["kem_kt"]).encode(),
                            ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        return False
    return True


# --- FIPS 203 ML-KEM-1024 Encaps_internal, FOR VECTORS ONLY -------------------------------------
# Slow, not constant time. Algorithms 17 (ML-KEM.Encaps_internal) and 14 (K-PKE.Encrypt)
# with their subroutines; parameters for ML-KEM-1024: k = 4, eta1 = eta2 = 2, du = 11, dv = 5.
_Q, _N, _K, _ETA1, _ETA2, _DU, _DV = 3329, 256, 4, 2, 2, 11, 5


def _bitrev7(i: int) -> int:
    return int(f"{i:07b}"[::-1], 2)


_ZETAS = [pow(17, _bitrev7(i), _Q) for i in range(128)]
_GAMMAS = [pow(17, 2 * _bitrev7(i) + 1, _Q) for i in range(128)]


def _bits(b: bytes) -> list[int]:
    return [(byte >> j) & 1 for byte in b for j in range(8)]


def _byte_encode(f: list[int], d: int) -> bytes:
    bits = [(a >> j) & 1 for a in f for j in range(d)]
    return bytes(sum(bits[8 * i + j] << j for j in range(8)) for i in range(len(bits) // 8))


def _byte_decode(b: bytes, d: int) -> list[int]:
    bits, m = _bits(b), (_Q if d == 12 else 1 << d)
    return [sum(bits[i * d + j] << j for j in range(d)) % m for i in range(_N)]


def _compress(f: list[int], d: int) -> list[int]:
    return [(((x << d) + _Q // 2) // _Q) % (1 << d) for x in f]


def _sample_ntt(seed: bytes) -> list[int]:
    n = 840
    while True:
        s, a, i = hashlib.shake_128(seed).digest(n), [], 0
        while len(a) < _N and i + 3 <= n:
            d1, d2 = s[i] + 256 * (s[i + 1] % 16), s[i + 1] // 16 + 16 * s[i + 2]
            i += 3
            if d1 < _Q:
                a.append(d1)
            if d2 < _Q and len(a) < _N:
                a.append(d2)
        if len(a) == _N:
            return a
        n *= 2


def _cbd(b: bytes, eta: int) -> list[int]:
    bits = _bits(b)
    return [(sum(bits[2 * i * eta + j] for j in range(eta))
             - sum(bits[2 * i * eta + eta + j] for j in range(eta))) % _Q for i in range(_N)]


def _prf(s: bytes, n: int, eta: int) -> bytes:
    return hashlib.shake_256(s + bytes([n])).digest(64 * eta)


def _ntt(f: list[int]) -> list[int]:
    f, i, ln = list(f), 1, 128
    while ln >= 2:
        for start in range(0, _N, 2 * ln):
            z, i = _ZETAS[i], i + 1
            for j in range(start, start + ln):
                t = z * f[j + ln] % _Q
                f[j + ln], f[j] = (f[j] - t) % _Q, (f[j] + t) % _Q
        ln //= 2
    return f


def _intt(f: list[int]) -> list[int]:
    f, i, ln = list(f), 127, 2
    while ln <= 128:
        for start in range(0, _N, 2 * ln):
            z, i = _ZETAS[i], i - 1
            for j in range(start, start + ln):
                t = f[j]
                f[j], f[j + ln] = (t + f[j + ln]) % _Q, z * (f[j + ln] - t) % _Q
        ln *= 2
    return [x * 3303 % _Q for x in f]


def _mul(f: list[int], g: list[int]) -> list[int]:
    h = [0] * _N
    for i in range(128):
        a0, a1, b0, b1 = f[2 * i], f[2 * i + 1], g[2 * i], g[2 * i + 1]
        h[2 * i], h[2 * i + 1] = (a0 * b0 + a1 * b1 * _GAMMAS[i]) % _Q, (a0 * b1 + a1 * b0) % _Q
    return h


def _add(*ps: list[int]) -> list[int]:
    return [sum(c) % _Q for c in zip(*ps)]


def _encaps_internal(ek: bytes, m: bytes) -> tuple[bytes, bytes]:
    """FIPS 203 ML-KEM.Encaps_internal(ek, m) -> (ss, kct). VECTORS ONLY."""
    if len(ek) != EK_LEN or len(m) != 32:
        raise ValueError("ek is 1568 bytes and m 32")
    g = hashlib.sha3_512(m + hashlib.sha3_256(ek).digest()).digest()
    ss, r = g[:32], g[32:]
    t_hat = [_byte_decode(ek[384 * i:384 * (i + 1)], 12) for i in range(_K)]
    rho = ek[384 * _K:]
    a_hat = [[_sample_ntt(rho + bytes([j, i])) for j in range(_K)] for i in range(_K)]
    y_hat = [_ntt(_cbd(_prf(r, i, _ETA1), _ETA1)) for i in range(_K)]
    e1 = [_cbd(_prf(r, _K + i, _ETA2), _ETA2) for i in range(_K)]
    e2 = _cbd(_prf(r, 2 * _K, _ETA2), _ETA2)
    u = [_add(_intt(_add(*[_mul(a_hat[j][i], y_hat[j]) for j in range(_K)])), e1[i]) for i in range(_K)]
    mu = [b * ((_Q + 1) // 2) for b in _bits(m)]
    v = _add(_intt(_add(*[_mul(t_hat[i], y_hat[i]) for i in range(_K)])), e2, mu)
    kct = b"".join(_byte_encode(_compress(p, _DU), _DU) for p in u) + _byte_encode(_compress(v, _DV), _DV)
    return ss, kct


# --- vectors -------------------------------------------------------------------------------------
def _priv(scalar_hex: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int(scalar_hex, 16), ec.SECP256R1())


def _seed(label: str) -> bytes:
    return hashlib.sha512(label.encode()).digest()


def _m(label: str) -> bytes:
    return hashlib.sha256(label.encode()).digest()


def _must_fail(*fns) -> None:
    for fn in fns:
        try:
            fn()
        except Exception:
            continue
        raise AssertionError("binding not enforced")


def vectors() -> dict:
    agent_id, kv, user_id = "42", 1, "7"
    vk = bytes(range(32))
    nonce = bytes.fromhex("000102030405060708090a0b")
    nonce2 = bytes.fromhex("0c0d0e0f1011121314151617")
    # The P-256 keys and ephemerals are zk-v1's, so a reader can share fixtures.
    device, user, e1, e2 = _priv("1f" * 32), _priv("3c" * 32), _priv("2e" * 32), _priv("4d" * 32)
    e3, e4 = _priv("5e" * 32), _priv("6f" * 32)
    device_seed, user_seed = _seed("test-device-mlkem-seed"), _seed("test-user-mlkem-seed")
    device_ek, user_ek = kem_public(device_seed), kem_public(user_seed)
    m_dev, m_mem = _m("test-encaps-device-wrap"), _m("test-encaps-member-wrap")
    m_sdev, m_smem = _m("test-encaps-seal-device"), _m("test-encaps-seal-member")
    djkt = jkt(device.public_key())

    # Every deterministic Encaps must be what the library's Decaps recovers.
    for seed, ek, m in ((device_seed, device_ek, m_dev), (user_seed, user_ek, m_mem),
                        (device_seed, device_ek, m_sdev), (user_seed, user_ek, m_smem)):
        ss, kct = _encaps_internal(ek, m)
        assert kem_private(seed).decapsulate(kct) == ss, "Encaps_internal disagrees with the library"

    dinfo, minfo = device_info(agent_id, kv, djkt), member_info(agent_id, kv, user_id)
    assert dinfo == f"canopy-vault/v2/wrap-device|{agent_id}|{kv}|{djkt}"
    dwrap = wrap_hybrid(vk, device.public_key(), device_ek, dinfo, e1, m_dev, nonce)
    mwrap = wrap_hybrid(vk, user.public_key(), user_ek, minfo, e2, m_mem, nonce)
    d_ss, d_kct = _encaps_internal(device_ek, m_dev)
    d_z = e1.exchange(ec.ECDH(), device.public_key())
    d_kek = hybrid_kek(d_z, d_ss, point(e1.public_key()), point(device.public_key()), d_kct, device_ek, dinfo)
    m_ss, _ = _encaps_internal(user_ek, m_mem)

    assert unwrap_hybrid(dwrap, device, device_seed, dinfo) == vk
    assert unwrap_hybrid(mwrap, user, user_seed, minfo) == vk
    other_seed = _seed("someone-else")
    _must_fail(
        # Hybrid property: the right P-256 key with the wrong ML-KEM key (wrong ss) ...
        lambda: unwrap_hybrid(dwrap, device, other_seed, dinfo),
        # ... and the right ML-KEM key with the wrong P-256 key (wrong Z): both fail.
        lambda: unwrap_hybrid(dwrap, user, device_seed, dinfo),
        # Binding: kct swapped in from another wrap to the same recipient.
        lambda: unwrap_hybrid({**dwrap, "kct": wrap_hybrid(vk, device.public_key(), device_ek, dinfo, e1,
                                                           m_sdev, nonce)["kct"]}, device, device_seed, dinfo),
        # Binding: the wrap replayed to a different ek (Z and ss as if correct, salt names another ek).
        lambda: unwrap_hybrid_with(dwrap, d_z, d_ss, point(device.public_key()), user_ek, dinfo),
        # v1 info, other kv, other agent.
        lambda: unwrap_hybrid(dwrap, device, device_seed, f"canopy-vault/v1/wrap-device|{agent_id}|{kv}|{djkt}"),
        lambda: unwrap_hybrid(dwrap, device, device_seed, device_info(agent_id, 2, djkt)),
        lambda: unwrap_hybrid(mwrap, user, user_seed, member_info("43", kv, user_id)),
    )

    sealed = seal_value("minted-token", agent_id, "gog-token", kv,
                        [("device", djkt, device.public_key(), device_ek),
                         ("member", user_id, user.public_key(), user_ek)],
                        [e3, e4], [m_sdev, m_smem], [nonce, nonce2])
    assert open_sealed_value(sealed, agent_id, "gog-token", "device", djkt, device, device_seed) == "minted-token"
    assert open_sealed_value(sealed, agent_id, "gog-token", "member", user_id, user, user_seed) == "minted-token"
    _must_fail(lambda: open_sealed_value(sealed, "43", "gog-token", "device", djkt, device, device_seed),
               lambda: open_sealed_value(sealed, agent_id, "other", "member", user_id, user, user_seed),
               lambda: open_sealed_value(sealed, agent_id, "gog-token", "member", user_id, user, device_seed),
               lambda: open_sealed_value(sealed, agent_id, "gog-token", "member", user_id, device, user_seed))

    endorsement = endorse(agent_id, "device", djkt, device.public_key(), device_ek, user, user_id)
    assert verify_endorsement(endorsement, agent_id, user.public_key())
    for bad in ({**endorsement, "kem_kt": kem_kt(user_ek)},
                {**endorsement, "key_jkt": jkt(user.public_key())},
                {**endorsement, "target": "someone-else"},
                {k: v for k, v in endorsement.items() if k != "v"},
                {**endorsement, "v": 1}):
        assert not verify_endorsement(bad, agent_id, user.public_key()), "endorsement binding not enforced"
    assert not verify_endorsement(endorsement, "43", user.public_key())

    return {
        "format": "canopy-vault/zk/v2",
        "inputs": {
            "agent_id": agent_id, "kv": kv, "user_id": user_id,
            "vk_hex": vk.hex(), "nonce_hex": nonce.hex(), "seal_member_nonce_hex": nonce2.hex(),
            "device_priv_scalar_hex": "1f" * 32, "device_pub_jwk": jwk(device.public_key()),
            "device_jkt": djkt,
            "device_mlkem_seed_hex": device_seed.hex(), "device_kem_public_b64u": b64u(device_ek),
            "device_kem_kt": kem_kt(device_ek),
            "user_priv_scalar_hex": "3c" * 32, "user_pub_jwk": jwk(user.public_key()),
            "user_mlkem_seed_hex": user_seed.hex(), "user_kem_public_b64u": b64u(user_ek),
            "user_kem_kt": kem_kt(user_ek),
            "ephemeral_device_wrap_scalar_hex": "2e" * 32,
            "ephemeral_member_wrap_scalar_hex": "4d" * 32,
            "encaps_m_device_wrap_hex": m_dev.hex(), "encaps_m_member_wrap_hex": m_mem.hex(),
            "sealed_name": "gog-token", "sealed_plaintext": "minted-token",
            "ephemeral_seal_device_scalar_hex": "5e" * 32,
            "ephemeral_seal_member_scalar_hex": "6f" * 32,
            "encaps_m_seal_device_hex": m_sdev.hex(), "encaps_m_seal_member_hex": m_smem.hex(),
        },
        "outputs": {
            "device_wrap_info": dinfo,
            "device_wrap": dwrap,
            "device_wrap_ecdh_z_hex": d_z.hex(),
            "device_wrap_kem_ss_hex": d_ss.hex(),
            "device_wrap_kek_hex": d_kek.hex(),
            "member_wrap_info": minfo,
            "member_wrap": mwrap,
            "member_wrap_kem_ss_hex": m_ss.hex(),
            "sealed_value": sealed,
            "endorse_msg": endorse_msg(agent_id, "device", djkt, djkt, kem_kt(device_ek)),
            "endorsement": endorsement,
        },
    }


if __name__ == "__main__":
    json.dump(vectors(), sys.stdout, indent=2)
    print()
