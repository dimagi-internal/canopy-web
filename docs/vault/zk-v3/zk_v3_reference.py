"""Canopy Vault zero-knowledge v3 (algorithm-agile, RSA-4096) — REFERENCE implementation +
test-vector generator.

Normative definition of the byte formats the crypto-agility rollout adds
(design: docs/design/crypto-agility.md). Every implementation (the browser, the canopy
CLI, canopy-web's shape checks and openers) must agree with `zk_v3_vectors.json`. What
zk-v1 defines and this file does not mention is unchanged
(docs/vault/zk-v1/zk_v1_reference.py): `zk1:` values (§2), the keyset seals (§4, §4b,
§4c), recovery wraps (§5), `zks1` (§6), endorsement v1 (§7). zk-v2
(docs/vault/zk-v2/zk_v2_reference.py) stays defined and DORMANT: its KEM is the registry
entry "ecdh-es+mlkem1024", disabled by policy (docs/design/crypto-agility.md § The decision).

Encodings as zk-v1: b64u = base64url WITHOUT padding; P-256 points X9.62 uncompressed
(65 bytes); strings UTF-8; JSON compact. Readers PARSE JSON, never byte-compare it.

THE REGISTRY. Every public-key step names its algorithm, and every reader dispatches on
that name through one registry (`apps/common/crypto_registry.py`,
`frontend/src/vault/registry.ts`). There is no default: an unknown name is refused.

  key-encapsulation ("KEM") algorithms, used to wrap a key or seal a value:
    "rsa-oaep-4096"      §1  RSA-OAEP-SHA256, 4096-bit key           (preferred)
    "ecdh-es"            §1b P-256 ECDH-ES, zk-v1 §3                 (hardware-bound keys only)
    "ecdh-es+mlkem1024"  zk-v2 §1                                     (dormant)
  signature algorithms, used to endorse:
    "rsa-pss-4096"       §7  RSASSA-PSS-SHA256, 4096-bit key         (preferred)
    "es256"              §7  ECDSA P-256 SHA-256, P1363 r||s, zk-v1 §7 (hardware-bound keys only)

0. RSA KEYS. Modulus exactly 4096 bits, public exponent 65537. A public key is the JWK
     {"kty":"RSA","n":b64u(modulus, 512 bytes big-endian),"e":"AQAB"}
   named by kid = RFC 7638 thumbprint = b64u(SHA-256(utf8('{"e":"AQAB","kty":"RSA","n":"<n>"}'))).
   (An EC key's kid is its zk-v1 jkt.) One RSA key may both decrypt (OAEP) and sign (PSS):
   a person's keyset holds ONE RSA-4096 key, as it holds one P-256 key today. Distinct
   paddings keep the two uses apart (Haber & Pinkas, CCS 2001, prove OAEP and PSS secure
   when they share a key). AWS KMS cannot: a KMS RSA key is ENCRYPT_DECRYPT or
   SIGN_VERIFY, so a KMS principal that needs both has two keys.

1. RSA-OAEP-4096 KEM ("rsa-oaep-4096"):
     s     = 32 fresh random bytes
     wk    = RSAES-OAEP-ENCRYPT(recipient key, s)  — hash SHA-256, MGF1-SHA-256,
             label EMPTY  (512 bytes)
     salt  = SHA-256(wk) || kid_raw                — kid_raw = the 32 bytes kid names
     KEK   = HKDF-SHA256(ikm = s, salt, info, L = 32)
   The label is empty because AWS KMS's RSAES_OAEP_SHA_256 takes none; the context is
   bound by `info` instead (HKDF, and AES-GCM's aad). The salt binds the KEK to the
   recipient's key and to its own wk, as ECDH-ES's salt binds E_pub and Q. A reader
   recomputes the salt from the envelope's wk and its OWN kid; it never takes the kid it
   trusts from the envelope (the envelope's "kid" only says which key to try).

1b. ECDH-ES ("ecdh-es") is zk-v1 §3's KEM: E fresh, Z = ECDH(E, Q),
     KEK = HKDF-SHA256(Z, salt = E_pub || Q, info). Every key stored before v3 is P-256, so
   it stays readable; by policy it is migrated away, and in the end state no stored wrap
   or entry is ecdh-es (a Secure Enclave / TPM machine holds an RSA key too, sealed at rest
   by its hardware key; docs/design/crypto-agility.md § Hardware-bound machines).

2. THE ENVELOPE — every format below is one registry envelope plus its own binding fields:
     "rsa-oaep-4096":      {"alg","kid","wk","n","ct"}
     "ecdh-es":            {"alg","epk","n","ct"}           (epk = b64u(E_pub), 65 bytes)
     "ecdh-es+mlkem1024":  {"alg","epk","kct","n","ct"}     (zk-v2 §1)
     n  = b64u(nonce12);  ct = b64u(AES-256-GCM(KEK, n, plaintext, aad))
   `aad` is the envelope's `info`, except in zks3 (§6), where it is zk-v1 §2's value aad.

   INFO STRINGS. v3_info(v1_info, alg): replace the first "canopy-vault/v1/" by
   "canopy-vault/v3/" (or "canopy-chat/v1/" by "canopy-chat/v3/") and append "|" + alg.
   Every v3 container (zks3, and chat-v3's cc3 / cf3 / cfb3) uses v3_info for EVERY alg,
   so one derivation can never stand in for another. A bare key wrap (§3, and chat's
   conversation-key wrap) is not a container: its info is decided by its alg —
   "ecdh-es" keeps its v1 info (every stored wrap), "ecdh-es+mlkem1024" zk-v2's v2 info,
   and every alg added from now on ("rsa-oaep-4096" first) v3_info.

3. VAULT WRAP of VK to a device or member, RSA:
     info = v3_info(zk-v1 §3 info, "rsa-oaep-4096"), i.e.
            device: "canopy-vault/v3/wrap-device|{agent_id}|{kv}|{kid}|rsa-oaep-4096"
            person: "canopy-vault/v3/wrap-member|{agent_id}|{kv}|{user_id}|rsa-oaep-4096"
     wrap = {"alg":"rsa-oaep-4096","kid":kid,"wk":b64u(wk),"n":b64u(nonce12),
             "ct":b64u(AES-GCM(KEK, nonce, VK, aad=info))}        (ct 48 bytes for VK)
   A device's target in the info is its key's kid (for an EC device, its ECDH jkt, as v1).

4. A PERSON'S KEYSET, v3 — the RSA-4096 key beside the P-256 one:
     binding = es256 by the person's P-256 key over
               "canopy-vault/v3/rsa-key|{user_id}|{ec_jkt}|rsa-oaep-4096|{rsa_kid}"
               stored as {"sig_alg":"es256","by_kid":ec_jkt,"sig":b64u(r||s)}
   A writer that trusts the person's P-256 key trusts the RSA key through it.
   SEAL v3 (zk-v1 §4 prf, §4b 2skd, §4c recovery): the v1 seal object plus "v": 3, with
     KEK   = exactly the v1 seal's KEK (same derivation, same salt s)
     aad   = the v1 seal's info with "canopy-vault/v1/" replaced by "canopy-vault/v3/"
     ct    = AES-256-GCM(KEK, n, scalar32 || PKCS#8 DER of the RSA private key, aad)
   so whoever opens a seal gets both private keys, and an existing seal is re-sealed as
   v3 with the KEK its opening already derived (a fresh nonce, no new touch).
   STASH (transitional): a seal made before the RSA key holds only the scalar, and can be
   re-sealed only when its own factor is used. Until every seal is v3 the keyset also keeps
     KEK   = HKDF-SHA256(ikm = scalar32, salt = empty, info)
     info  = "canopy-vault/v3/rsa-stash|{user_id}|{rsa_kid}"
     stash = {"alg":"scalar-hkdf","n":b64u(nonce12),"ct":b64u(AES-256-GCM(KEK, n, PKCS#8, aad=info))}
   It is P-256-derived (a P-256 break yields the scalar, so the RSA key), which is why it
   exists only while a v1 seal does and the end-state gate counts it as disallowed.

6. VALUE SEALED TO RECIPIENTS — "zks3" (supersedes zks1 for new writes; zks2 stays dormant):
   ALGORITHM PER RECIPIENT ENTRY, not per value, so one value can be sealed to a person's
   RSA key and to a Secure Enclave's P-256 key at once.
     for each recipient (kind "device": target = the device key's kid;
                         kind "member": target = the user_id):
       info  = v3_info("canopy-vault/v1/seal-value|{agent_id}|{name}|{kv}|{kind}:{target}", alg)
       entry = {"kind":kind,"target":target, **envelope(alg, recipient key, utf8(plaintext),
                info, aad = "canopy-vault/v1/value|{agent_id}|{name}|{kv}")}
     store = "zks3:" + b64u(utf8(JSON {"v":3,"kv":kv,"r":[entry, ...]}))
   Each entry has its own ephemeral secret and nonce. A reader finds its entry by
   (kind, target), refuses an alg it does not hold a key for, and opens it. Unlike zks1:
   the alg is named, ecdh-es entries use the §1b salt (zks1's was empty), and n is its own
   field (zks1 put the nonce in front of ct). Why a new prefix rather than zks2 with a
   per-entry alg: zks2 is already specified as one hybrid alg per value, has vectors, and
   is read by deployed code; changing its meaning would make a stored zks2 ambiguous. A
   reader that knows only zks1/zks2 refuses "zks3:" by prefix and never half-parses it.

7. ENDORSEMENT v3 — names the recipient key's alg and the signature's alg:
     msg  = "canopy-vault/v3/endorse|{agent_id}|{kind}|{target}|{key_alg}|{key_kid}|{sig_alg}"
            key_alg: the KEM alg the endorsed key receives ("rsa-oaep-4096" / "ecdh-es");
            key_kid: that key's kid (for a device, equal to target)
     sig  "rsa-pss-4096": RSASSA-PSS, SHA-256, MGF1-SHA-256, salt length 32 (= KMS's
                          RSASSA_PSS_SHA_256 and WebCrypto's {saltLength: 32}); 512 bytes
          "es256":        ECDSA P-256 SHA-256, IEEE P1363 r||s (64 bytes), as zk-v1 §7
     endorsement = {"v":3,"kind","target","key_alg","key_kid","by":endorser user_id,
                    "by_kid":kid(endorser key),"sig_alg","sig":b64u(sig)}
   An endorsement with "v": 3 is verified only against this message and only under its
   sig_alg; v1 (no "v") and v2 ("v": 2, dormant) keep their own messages.

THE VECTORS: what is fixed, and which side each implementation checks
  RSA-OAEP and RSA-PSS are RANDOMIZED, and neither pyca `cryptography`, WebCrypto nor KMS
  lets a caller fix the randomness. So:
    - The RSA test keys are made deterministically here (`rsa_key_from_label`, a seeded
      prime search) and the vectors carry each private key in full (JWK and PKCS#8):
      implementations import it, they do not re-derive it.
    - This file pins the OAEP seed and the PSS salt by encoding them itself (RFC 8017
      EME-OAEP / EMSA-PSS with the raw RSA operation, `_oaep_encrypt_with_seed`,
      `_pss_sign_with_salt`) — FOR VECTORS ONLY — and checks that pyca's own OAEP
      decrypt / PSS verify accept the result. So the writer side is reproducible from
      this file, byte for byte.
    - Every other implementation checks the DECRYPT / VERIFY side: from the fixed private
      key and the stored wk it must recover `*_oaep_secret_hex`, derive `*_kek_hex`, and
      open the envelope to the expected plaintext; it must accept the vector's PSS
      signature and refuse it once any signed field changes. A writer is tested by
      round trip (seal with the library's random OAEP, open with the fixed key).
  ECDH-ES entries fix the ephemeral scalar and nonce, as zk-v1 does.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import math
import sys

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ALG_RSA_OAEP = "rsa-oaep-4096"
ALG_ECDH_ES = "ecdh-es"
ALG_HYBRID = "ecdh-es+mlkem1024"
SIG_RSA_PSS = "rsa-pss-4096"
SIG_ES256 = "es256"
RSA_BITS, RSA_BYTES, RSA_E = 4096, 512, 65537
SECRET_LEN, NONCE_LEN, PSS_SALT_LEN = 32, 12, 32
SEALED_V3_PREFIX = "zks3:"


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sha256(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


def hkdf(ikm: bytes, salt: bytes, info: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info.encode()).derive(ikm)


# --- 0. keys -----------------------------------------------------------------------------------
def point(pub: ec.EllipticCurvePublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def ec_jwk(pub: ec.EllipticCurvePublicKey) -> dict:
    p = point(pub)
    return {"kty": "EC", "crv": "P-256", "x": b64u(p[1:33]), "y": b64u(p[33:])}


def rsa_jwk(pub: rsa.RSAPublicKey) -> dict:
    nums = pub.public_numbers()
    return {"kty": "RSA", "n": b64u(nums.n.to_bytes(RSA_BYTES, "big")), "e": b64u(nums.e.to_bytes(3, "big"))}


def kid(jwk: dict) -> str:
    """RFC 7638 thumbprint of an EC or RSA public JWK (the required members only)."""
    if jwk["kty"] == "RSA":
        canon = {"e": jwk["e"], "kty": "RSA", "n": jwk["n"]}
    elif jwk["kty"] == "EC":
        canon = {"crv": jwk["crv"], "kty": "EC", "x": jwk["x"], "y": jwk["y"]}
    else:
        raise ValueError("not an EC or RSA key")
    return b64u(sha256(json.dumps(canon, separators=(",", ":"), sort_keys=True).encode()))


def rsa_public(jwk: dict) -> rsa.RSAPublicKey:
    n_raw, e = unb64u(jwk["n"]), int.from_bytes(unb64u(jwk["e"]), "big")
    if jwk.get("kty") != "RSA" or len(n_raw) != RSA_BYTES or n_raw[0] < 0x80 or e != RSA_E:
        raise ValueError("an RSA key here is 4096 bits with e = 65537")
    return rsa.RSAPublicNumbers(e, int.from_bytes(n_raw, "big")).public_key()


def rsa_private_jwk(priv: rsa.RSAPrivateKey) -> dict:
    nums = priv.private_numbers()

    def enc(v: int) -> str:
        return b64u(v.to_bytes((v.bit_length() + 7) // 8, "big"))

    return {**rsa_jwk(priv.public_key()), "d": enc(nums.d), "p": enc(nums.p), "q": enc(nums.q),
            "dp": enc(nums.dmp1), "dq": enc(nums.dmq1), "qi": enc(nums.iqmp)}


# Deterministic RSA test keys (VECTORS ONLY: a seeded search is not a key generator).
def _small_primes(limit: int) -> list[int]:
    sieve = bytearray([1]) * limit
    sieve[0:2] = b"\x00\x00"
    for i in range(2, int(limit ** 0.5) + 1):
        if sieve[i]:
            sieve[i * i::i] = bytearray(len(range(i * i, limit, i)))
    return [i for i in range(3, limit) if sieve[i]]


_PRIMORIAL = 1
for _p in _small_primes(1 << 16):
    _PRIMORIAL *= _p


def _probably_prime(n: int, label: bytes) -> bool:
    """Trial division by every odd prime below 2^16, then 16 Miller-Rabin rounds with bases
    drawn from `label` (deterministic, so every run finds the same primes)."""
    if math.gcd(n, _PRIMORIAL) != 1:
        return False
    d, r = n - 1, 0
    while d % 2 == 0:
        d, r = d // 2, r + 1
    for i in range(16):
        a = 2 + int.from_bytes(hashlib.shake_256(label + b"|mr|" + i.to_bytes(2, "big")).digest(RSA_BYTES), "big") % (n - 3)
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(label: bytes) -> int:
    counter = 0
    while True:
        raw = hashlib.shake_256(label + b"|" + counter.to_bytes(4, "big")).digest(RSA_BYTES // 2)
        cand = int.from_bytes(raw, "big") | (0b11 << (RSA_BITS // 2 - 2)) | 1
        if (cand - 1) % RSA_E and _probably_prime(cand, label):
            return cand
        counter += 1


@functools.lru_cache(maxsize=None)
def rsa_key_from_label(label: str) -> rsa.RSAPrivateKey:
    """A fixed RSA-4096 key for the vectors: p and q from a SHAKE-256 search seeded by `label`."""
    p, q = _prime(f"{label}|p".encode()), _prime(f"{label}|q".encode())
    if p < q:
        p, q = q, p
    n, phi = p * q, (p - 1) * (q - 1)
    if n.bit_length() != RSA_BITS:
        raise ValueError("the search made a modulus of the wrong size")
    d = pow(RSA_E, -1, phi)
    nums = rsa.RSAPrivateNumbers(p, q, d, d % (p - 1), d % (q - 1), pow(q, -1, p), rsa.RSAPublicNumbers(RSA_E, n))
    return nums.private_key()


# --- 1. RSA-OAEP-4096 ---------------------------------------------------------------------------
def _oaep() -> padding.OAEP:
    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def _mgf1(seed: bytes, length: int) -> bytes:
    out = b"".join(sha256(seed + i.to_bytes(4, "big")) for i in range((length + 31) // 32))
    return out[:length]


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def _oaep_encrypt_with_seed(pub: rsa.RSAPublicKey, message: bytes, seed: bytes) -> bytes:
    """RFC 8017 §7.1.1 RSAES-OAEP-ENCRYPT, SHA-256/MGF1-SHA-256, empty label, with the
    OAEP seed GIVEN. VECTORS ONLY: production uses the library's random seed."""
    k, h = RSA_BYTES, 32
    if len(seed) != h or len(message) > k - 2 * h - 2:
        raise ValueError("bad OAEP input")
    db = sha256(b"") + b"\x00" * (k - len(message) - 2 * h - 2) + b"\x01" + message
    masked_db = _xor(db, _mgf1(seed, k - h - 1))
    masked_seed = _xor(seed, _mgf1(masked_db, h))
    em = int.from_bytes(b"\x00" + masked_seed + masked_db, "big")
    nums = pub.public_numbers()
    return pow(em, nums.e, nums.n).to_bytes(k, "big")


def rsa_kek(secret: bytes, wk: bytes, recipient_kid: str, info: str) -> bytes:
    """KEK = HKDF-SHA256(s, salt = SHA-256(wk) || kid_raw, info)."""
    if len(secret) != SECRET_LEN or len(wk) != RSA_BYTES:
        raise ValueError("s is 32 bytes and wk 512")
    kid_raw = unb64u(recipient_kid)
    if len(kid_raw) != 32:
        raise ValueError("a kid is a SHA-256 thumbprint")
    return hkdf(secret, sha256(wk) + kid_raw, info)


def rsa_encapsulate(recipient_jwk: dict, info: str, *, secret: bytes | None = None,
                    oaep_seed: bytes | None = None) -> tuple[dict, bytes]:
    """({"kid","wk"}, KEK). `secret` / `oaep_seed` fixed only by the vectors."""
    import os

    pub, k = rsa_public(recipient_jwk), kid(recipient_jwk)
    s = secret or os.urandom(SECRET_LEN)
    wk = _oaep_encrypt_with_seed(pub, s, oaep_seed) if oaep_seed else pub.encrypt(s, _oaep())
    return {"kid": k, "wk": b64u(wk)}, rsa_kek(s, wk, k, info)


def rsa_decapsulate(fields: dict, recipient_priv: rsa.RSAPrivateKey, info: str) -> bytes:
    """The KEK of an rsa-oaep-4096 envelope, for the holder of `recipient_priv`."""
    own = kid(rsa_jwk(recipient_priv.public_key()))
    if fields.get("kid") != own:
        raise ValueError("this envelope is for another RSA key")
    wk = unb64u(fields["wk"])
    if len(wk) != RSA_BYTES:
        raise ValueError("wk is 512 bytes")
    return rsa_kek(recipient_priv.decrypt(wk, _oaep()), wk, own, info)


# --- 2. the envelope ------------------------------------------------------------------------------
_V1_TO_V3 = (("canopy-vault/v1/", "canopy-vault/v3/"), ("canopy-chat/v1/", "canopy-chat/v3/"))


def v3_info(v1_info: str, alg: str) -> str:
    for old, new in _V1_TO_V3:
        if v1_info.startswith(old):
            return f"{new}{v1_info[len(old):]}|{alg}"
    raise ValueError(f"not a v1 info string: {v1_info!r}")


def seal_envelope(alg: str, plaintext: bytes, recipient: dict, info: str, aad: bytes, nonce: bytes, *,
                  ephemeral: ec.EllipticCurvePrivateKey | None = None, secret: bytes | None = None,
                  oaep_seed: bytes | None = None) -> dict:
    """`plaintext` in a registry envelope to `recipient` (its public JWK). The keyword
    arguments pin randomness for the vectors only."""
    if alg == ALG_RSA_OAEP:
        head, kek = rsa_encapsulate(recipient, info, secret=secret, oaep_seed=oaep_seed)
        fields = {"alg": alg, **head}
    elif alg == ALG_ECDH_ES:
        q = ec.EllipticCurvePublicKey.from_encoded_point(
            ec.SECP256R1(), b"\x04" + unb64u(recipient["x"]) + unb64u(recipient["y"]))
        e = ephemeral or ec.generate_private_key(ec.SECP256R1())
        epk = point(e.public_key())
        kek = hkdf(e.exchange(ec.ECDH(), q), epk + point(q), info)
        fields = {"alg": alg, "epk": b64u(epk)}
    else:
        raise ValueError(f"{alg!r} is not written by this file (zk-v2 defines the dormant hybrid)")
    return {**fields, "n": b64u(nonce), "ct": b64u(AESGCM(kek).encrypt(nonce, plaintext, aad))}


def open_envelope(env: dict, recipient_priv, info: str, aad: bytes) -> bytes:
    """Dispatch on `alg`; an alg the reader holds no key for is refused, never guessed."""
    alg = env.get("alg")
    if alg == ALG_RSA_OAEP:
        if not isinstance(recipient_priv, rsa.RSAPrivateKey):
            raise ValueError("an rsa-oaep-4096 envelope needs an RSA key")
        kek = rsa_decapsulate(env, recipient_priv, info)
    elif alg == ALG_ECDH_ES:
        if not isinstance(recipient_priv, ec.EllipticCurvePrivateKey):
            raise ValueError("an ecdh-es envelope needs a P-256 key")
        epk = unb64u(env["epk"])
        z = recipient_priv.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), epk))
        kek = hkdf(z, epk + point(recipient_priv.public_key()), info)
    else:
        raise ValueError(f"unknown or disabled alg {alg!r}")
    return AESGCM(kek).decrypt(unb64u(env["n"]), unb64u(env["ct"]), aad)


# --- 3. vault wraps --------------------------------------------------------------------------------
def device_info(agent_id, kv, device_kid, alg=ALG_RSA_OAEP) -> str:
    return v3_info(f"canopy-vault/v1/wrap-device|{agent_id}|{kv}|{device_kid}", alg)


def member_info(agent_id, kv, user_id, alg=ALG_RSA_OAEP) -> str:
    return v3_info(f"canopy-vault/v1/wrap-member|{agent_id}|{kv}|{user_id}", alg)


def wrap_vk(vk: bytes, recipient_jwk: dict, info: str, nonce: bytes, **pinned) -> dict:
    return seal_envelope(ALG_RSA_OAEP, vk, recipient_jwk, info, info.encode(), nonce, **pinned)


def unwrap_vk(wrap: dict, recipient_priv, info: str) -> bytes:
    if wrap.get("alg") != ALG_RSA_OAEP:
        raise ValueError("a v3 bare wrap here is rsa-oaep-4096")
    return open_envelope(wrap, recipient_priv, info, info.encode())


# --- 4. keyset v3 --------------------------------------------------------------------------------------
def rsa_binding_msg(user_id, ec_jkt: str, rsa_kid: str) -> str:
    return f"canopy-vault/v3/rsa-key|{user_id}|{ec_jkt}|{ALG_RSA_OAEP}|{rsa_kid}"


def rsa_binding(ec_priv, user_id, rsa_pub_jwk: dict) -> dict:
    ec_jkt = kid(ec_jwk(ec_priv.public_key()))
    msg = rsa_binding_msg(user_id, ec_jkt, kid(rsa_pub_jwk))
    return {"sig_alg": SIG_ES256, "by_kid": ec_jkt, "sig": b64u(sign(SIG_ES256, ec_priv, msg))}


def keyset_v3_aad(v1_info: str) -> bytes:
    if not v1_info.startswith("canopy-vault/v1/"):
        raise ValueError(f"not a v1 info string: {v1_info!r}")
    return ("canopy-vault/v3/" + v1_info[len("canopy-vault/v1/"):]).encode()


def seal_keyset_v3(v1_seal: dict, kek: bytes, v1_info: str, scalar32: bytes, pkcs8: bytes, nonce: bytes) -> dict:
    """The v3 form of a v1 seal, under the KEK the v1 seal's own derivation gives."""
    ct = AESGCM(kek).encrypt(nonce, scalar32 + pkcs8, keyset_v3_aad(v1_info))
    return {**{k: v for k, v in v1_seal.items() if k not in ("n", "ct")}, "v": 3, "n": b64u(nonce), "ct": b64u(ct)}


def open_keyset_v3(seal: dict, kek: bytes, v1_info: str) -> tuple[bytes, bytes]:
    if seal.get("v") != 3:
        raise ValueError("not a v3 seal")
    pt = AESGCM(kek).decrypt(unb64u(seal["n"]), unb64u(seal["ct"]), keyset_v3_aad(v1_info))
    return pt[:32], pt[32:]


def rsa_stash_info(user_id, rsa_kid: str) -> str:
    return f"canopy-vault/v3/rsa-stash|{user_id}|{rsa_kid}"


def rsa_stash(scalar32: bytes, pkcs8: bytes, user_id, rsa_kid: str, nonce: bytes) -> dict:
    info = rsa_stash_info(user_id, rsa_kid)
    ct = AESGCM(hkdf(scalar32, b"", info)).encrypt(nonce, pkcs8, info.encode())
    return {"alg": "scalar-hkdf", "n": b64u(nonce), "ct": b64u(ct)}


def open_rsa_stash(stash: dict, scalar32: bytes, user_id, rsa_kid: str) -> bytes:
    info = rsa_stash_info(user_id, rsa_kid)
    return AESGCM(hkdf(scalar32, b"", info)).decrypt(unb64u(stash["n"]), unb64u(stash["ct"]), info.encode())


# --- 6. zks3 ------------------------------------------------------------------------------------------
def value_aad(agent_id, name, kv) -> bytes:
    return f"canopy-vault/v1/value|{agent_id}|{name}|{kv}".encode()


def seal_info(agent_id, name, kv, kind, target, alg) -> str:
    return v3_info(f"canopy-vault/v1/seal-value|{agent_id}|{name}|{kv}|{kind}:{target}", alg)


def seal_value(plaintext: str, agent_id, name, kv, recipients: list, pins: list) -> str:
    """`recipients`: [(alg, kind, target, public JWK)]; `pins`: one dict per recipient of
    {nonce, and ephemeral or secret + oaep_seed} (vectors only)."""
    out = []
    for (alg, kind, target, jwk), pin in zip(recipients, pins, strict=True):
        env = seal_envelope(alg, plaintext.encode(), jwk, seal_info(agent_id, name, kv, kind, target, alg),
                            value_aad(agent_id, name, kv), **pin)
        out.append({"kind": kind, "target": target, **env})
    body = {"v": 3, "kv": kv, "r": out}
    return SEALED_V3_PREFIX + b64u(json.dumps(body, separators=(",", ":")).encode())


def open_sealed_value(stored: str, agent_id, name, kind, target, recipient_priv) -> str:
    if not stored.startswith(SEALED_V3_PREFIX):
        raise ValueError("not a zks3 value")
    body = json.loads(unb64u(stored[len(SEALED_V3_PREFIX):]))
    if body.get("v") != 3:
        raise ValueError("unsupported zks3 value")
    entry = next(r for r in body["r"] if r["kind"] == kind and r["target"] == target)
    info = seal_info(agent_id, name, body["kv"], kind, target, entry["alg"])
    return open_envelope(entry, recipient_priv, info, value_aad(agent_id, name, body["kv"])).decode()


# --- 7. endorsement v3 --------------------------------------------------------------------------------
def endorse_msg(agent_id, kind, target, key_alg, key_kid, sig_alg) -> str:
    return f"canopy-vault/v3/endorse|{agent_id}|{kind}|{target}|{key_alg}|{key_kid}|{sig_alg}"


def _pss() -> padding.PSS:
    return padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=PSS_SALT_LEN)


def _pss_sign_with_salt(priv: rsa.RSAPrivateKey, message: bytes, salt: bytes) -> bytes:
    """RFC 8017 §8.1.1 RSASSA-PSS-SIGN, SHA-256/MGF1-SHA-256, with the salt GIVEN.
    VECTORS ONLY: production signs with the library's random salt."""
    em_len, h = RSA_BYTES, 32
    m_hash = sha256(message)
    big_h = sha256(b"\x00" * 8 + m_hash + salt)
    db = b"\x00" * (em_len - len(salt) - h - 2) + b"\x01" + salt
    masked = bytearray(_xor(db, _mgf1(big_h, em_len - h - 1)))
    masked[0] &= 0x7F  # emBits = modBits - 1 = 4095: clear the top bit
    em = int.from_bytes(bytes(masked) + big_h + b"\xbc", "big")
    nums = priv.private_numbers()
    return pow(em, nums.d, nums.public_numbers.n).to_bytes(RSA_BYTES, "big")


def sign(sig_alg: str, priv, msg: str, *, pss_salt: bytes | None = None) -> bytes:
    if sig_alg == SIG_RSA_PSS:
        return _pss_sign_with_salt(priv, msg.encode(), pss_salt) if pss_salt else priv.sign(msg.encode(), _pss(),
                                                                                            hashes.SHA256())
    if sig_alg == SIG_ES256:
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

        r, s = decode_dss_signature(priv.sign(msg.encode(), ec.ECDSA(hashes.SHA256(), deterministic_signing=True)))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")
    raise ValueError(f"unknown signature alg {sig_alg!r}")


def verify(sig_alg: str, signer_jwk: dict, msg: str, sig: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    try:
        if sig_alg == SIG_RSA_PSS:
            if len(sig) != RSA_BYTES:
                return False
            rsa_public(signer_jwk).verify(sig, msg.encode(), _pss(), hashes.SHA256())
            return True
        if sig_alg == SIG_ES256:
            if len(sig) != 64 or signer_jwk.get("kty") != "EC":
                return False
            pub = ec.EllipticCurvePublicKey.from_encoded_point(
                ec.SECP256R1(), b"\x04" + unb64u(signer_jwk["x"]) + unb64u(signer_jwk["y"]))
            pub.verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                       msg.encode(), ec.ECDSA(hashes.SHA256()))
            return True
    except (InvalidSignature, ValueError, KeyError):
        return False
    return False


def endorse(agent_id, kind, target, key_alg, key_jwk, sig_alg, endorser_priv, endorser_jwk, endorser_user_id,
            *, pss_salt=None) -> dict:
    key_kid = kid(key_jwk)
    msg = endorse_msg(agent_id, kind, target, key_alg, key_kid, sig_alg)
    return {"v": 3, "kind": kind, "target": target, "key_alg": key_alg, "key_kid": key_kid,
            "by": endorser_user_id, "by_kid": kid(endorser_jwk), "sig_alg": sig_alg,
            "sig": b64u(sign(sig_alg, endorser_priv, msg, pss_salt=pss_salt))}


def verify_endorsement(e: dict, agent_id, endorser_jwk: dict) -> bool:
    if e.get("v") != 3 or e.get("by_kid") != kid(endorser_jwk):
        return False
    msg = endorse_msg(agent_id, e["kind"], e["target"], e["key_alg"], e["key_kid"], e["sig_alg"])
    return verify(e["sig_alg"], endorser_jwk, msg, unb64u(e["sig"]))


# --- vectors ------------------------------------------------------------------------------------------
def _ec(scalar_hex: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int(scalar_hex, 16), ec.SECP256R1())


def _h(label: str, n: int = 32) -> bytes:
    return hashlib.shake_256(label.encode()).digest(n)


def _pkcs8(priv) -> str:
    return b64u(priv.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                   serialization.NoEncryption()))


def _must_fail(*fns) -> None:
    for fn in fns:
        try:
            fn()
        except Exception:  # noqa: BLE001 — any failure is the point
            continue
        raise AssertionError("binding not enforced")


def vectors() -> dict:
    agent_id, kv, user_id = "42", 1, "7"
    vk = bytes(range(32))
    nonce, nonce2 = bytes.fromhex("000102030405060708090a0b"), bytes.fromhex("0c0d0e0f1011121314151617")
    # A software machine's RSA key and a person's RSA key; a Secure Enclave's P-256 key (zk-v1's device key).
    rsa_device, rsa_user = rsa_key_from_label("test-rsa-device"), rsa_key_from_label("test-rsa-user")
    se_device = _ec("1f" * 32)
    d_jwk, u_jwk, se_jwk = rsa_jwk(rsa_device.public_key()), rsa_jwk(rsa_user.public_key()), ec_jwk(se_device.public_key())
    d_kid, u_kid, se_kid = kid(d_jwk), kid(u_jwk), kid(se_jwk)

    s_dev, seed_dev = _h("test-oaep-secret-device-wrap"), _h("test-oaep-seed-device-wrap")
    s_mem, seed_mem = _h("test-oaep-secret-member-wrap"), _h("test-oaep-seed-member-wrap")
    s_seal, seed_seal = _h("test-oaep-secret-seal-member"), _h("test-oaep-seed-seal-member")
    pss_salt = _h("test-pss-salt-endorsement")

    dinfo, minfo = device_info(agent_id, kv, d_kid), member_info(agent_id, kv, user_id)
    dwrap = wrap_vk(vk, d_jwk, dinfo, nonce, secret=s_dev, oaep_seed=seed_dev)
    mwrap = wrap_vk(vk, u_jwk, minfo, nonce, secret=s_mem, oaep_seed=seed_mem)
    # The pinned OAEP encoding is real OAEP: the library opens it to the same secret.
    assert rsa_device.decrypt(unb64u(dwrap["wk"]), _oaep()) == s_dev
    assert rsa_user.decrypt(unb64u(mwrap["wk"]), _oaep()) == s_mem
    d_kek = rsa_kek(s_dev, unb64u(dwrap["wk"]), d_kid, dinfo)
    assert unwrap_vk(dwrap, rsa_device, dinfo) == vk and unwrap_vk(mwrap, rsa_user, minfo) == vk
    # A library (random-seed) wrap opens the same way: the writer side round-trips.
    assert unwrap_vk(wrap_vk(vk, d_jwk, dinfo, nonce), rsa_device, dinfo) == vk
    _must_fail(
        lambda: unwrap_vk(dwrap, rsa_user, dinfo),                                        # another RSA key
        lambda: unwrap_vk({**dwrap, "wk": mwrap["wk"]}, rsa_device, dinfo),               # wk swapped in
        lambda: unwrap_vk(dwrap, rsa_device, device_info(agent_id, 2, d_kid)),            # other kv
        lambda: unwrap_vk(dwrap, rsa_device, f"canopy-vault/v1/wrap-device|{agent_id}|{kv}|{d_kid}"),  # v1 info
        lambda: unwrap_vk(mwrap, rsa_user, member_info("43", kv, user_id)),               # other agent
    )
    assert rsa_kek(s_dev, unb64u(dwrap["wk"]), u_kid, dinfo) != d_kek  # the KEK names the recipient key

    # zks3 sealed to a person's RSA key AND a Secure Enclave's P-256 key: one value, two algs.
    e_seal = _ec("5e" * 32)
    sealed = seal_value("minted-token", agent_id, "gog-token", kv,
                        [(ALG_RSA_OAEP, "member", user_id, u_jwk), (ALG_ECDH_ES, "device", se_kid, se_jwk)],
                        [{"nonce": nonce, "secret": s_seal, "oaep_seed": seed_seal},
                         {"nonce": nonce2, "ephemeral": e_seal}])
    assert open_sealed_value(sealed, agent_id, "gog-token", "member", user_id, rsa_user) == "minted-token"
    assert open_sealed_value(sealed, agent_id, "gog-token", "device", se_kid, se_device) == "minted-token"
    body = json.loads(unb64u(sealed[5:]))
    s_kek = rsa_kek(s_seal, unb64u(body["r"][0]["wk"]), u_kid, seal_info(agent_id, "gog-token", kv, "member",
                                                                          user_id, ALG_RSA_OAEP))
    se_z = e_seal.exchange(ec.ECDH(), se_device.public_key())

    def _realg(i, alg):
        b = json.loads(unb64u(sealed[5:]))
        b["r"][i]["alg"] = alg
        return SEALED_V3_PREFIX + b64u(json.dumps(b, separators=(",", ":")).encode())

    _must_fail(
        lambda: open_sealed_value(sealed, "43", "gog-token", "member", user_id, rsa_user),
        lambda: open_sealed_value(sealed, agent_id, "other", "device", se_kid, se_device),
        lambda: open_sealed_value(sealed, agent_id, "gog-token", "member", user_id, rsa_device),
        lambda: open_sealed_value(sealed, agent_id, "gog-token", "device", se_kid, _ec("3c" * 32)),
        lambda: open_sealed_value(_realg(1, ALG_HYBRID), agent_id, "gog-token", "device", se_kid, se_device),
        lambda: open_sealed_value(_realg(0, "rsa-oaep-2048"), agent_id, "gog-token", "member", user_id, rsa_user),
        lambda: open_sealed_value("zks1:" + sealed[5:], agent_id, "gog-token", "member", user_id, rsa_user),
    )

    # Endorsements: a person's RSA key vouches (rsa-pss-4096) for the RSA machine and for the
    # Secure Enclave machine; the Secure Enclave case is es256-signed by zk-v1's P-256 person key.
    e_rsa = endorse(agent_id, "device", d_kid, ALG_RSA_OAEP, d_jwk, SIG_RSA_PSS, rsa_user, u_jwk, user_id,
                    pss_salt=pss_salt)
    ec_user = _ec("3c" * 32)
    e_es = endorse(agent_id, "device", se_kid, ALG_ECDH_ES, se_jwk, SIG_ES256, ec_user, ec_jwk(ec_user.public_key()),
                   user_id)
    assert verify_endorsement(e_rsa, agent_id, u_jwk)
    assert rsa_user.public_key().verify(unb64u(e_rsa["sig"]), endorse_msg(
        agent_id, "device", d_kid, ALG_RSA_OAEP, d_kid, SIG_RSA_PSS).encode(), _pss(), hashes.SHA256()) is None
    assert verify_endorsement(e_es, agent_id, ec_jwk(ec_user.public_key()))
    for bad in ({**e_rsa, "key_kid": u_kid}, {**e_rsa, "target": "x"}, {**e_rsa, "key_alg": ALG_ECDH_ES},
                {**e_rsa, "sig_alg": SIG_ES256}, {**e_rsa, "v": 2}, {k: v for k, v in e_rsa.items() if k != "v"}):
        assert not verify_endorsement(bad, agent_id, u_jwk), "endorsement binding not enforced"
    assert not verify_endorsement(e_rsa, "43", u_jwk)
    assert not verify_endorsement(e_rsa, agent_id, d_jwk)

    # §4: the person's keyset — zk-v1's P-256 person key (3c..) binds the RSA user key; a v1
    # prf seal (zk-v1 §4, under a fixed PRF output) re-sealed as v3; the transitional stash.
    ec_user_jkt = kid(ec_jwk(ec_user.public_key()))
    binding = rsa_binding(ec_user, user_id, u_jwk)
    assert verify(SIG_ES256, ec_jwk(ec_user.public_key()), rsa_binding_msg(user_id, ec_user_jkt, u_kid),
                  unb64u(binding["sig"]))
    ec_scalar = bytes.fromhex("3c" * 32)
    u_pkcs8 = unb64u(_pkcs8(rsa_user))
    cred, prf_out, k_salt = b64u(b"cred-1"), _h("test-keyset-prf"), _h("test-keyset-salt", 16)
    prf_info = f"canopy-vault/v1/user-key|{user_id}|{cred}"
    prf_kek = hkdf(prf_out, k_salt, prf_info)
    v1_seal = {"alg": "prf", "cred": cred, "s": b64u(k_salt), "n": b64u(nonce),
               "ct": b64u(AESGCM(prf_kek).encrypt(nonce, ec_scalar, prf_info.encode()))}
    v3_seal = seal_keyset_v3(v1_seal, prf_kek, prf_info, ec_scalar, u_pkcs8, nonce2)
    assert open_keyset_v3(v3_seal, prf_kek, prf_info) == (ec_scalar, u_pkcs8)
    stash = rsa_stash(ec_scalar, u_pkcs8, user_id, u_kid, nonce)
    assert open_rsa_stash(stash, ec_scalar, user_id, u_kid) == u_pkcs8
    _must_fail(
        lambda: open_keyset_v3({**v3_seal, "v": 1}, prf_kek, prf_info),                       # not v3
        lambda: AESGCM(prf_kek).decrypt(unb64u(v3_seal["n"]), unb64u(v3_seal["ct"]), prf_info.encode()),  # v1 aad
        lambda: open_rsa_stash(stash, ec_scalar, "8", u_kid),                                  # another person
        lambda: open_rsa_stash(stash, ec_scalar, user_id, d_kid),                              # another key
    )

    return {
        "format": "canopy-vault/zk/v3",
        "conventions": {
            "rsa": "modulus 4096 bits, e = 65537; public JWK {kty, n (512 bytes), e}; kid = RFC 7638 thumbprint",
            "rsa-oaep-4096": "RSAES-OAEP, hash SHA-256, MGF1-SHA-256, label empty; wk 512 bytes; "
                             "s 32 bytes; KEK = HKDF-SHA256(s, SHA-256(wk) || kid_raw, info)",
            "rsa-pss-4096": "RSASSA-PSS, hash SHA-256, MGF1-SHA-256, salt length 32; signature 512 bytes",
            "es256": "ECDSA P-256 SHA-256, IEEE P1363 r||s, 64 bytes",
            "randomized": "OAEP seeds and PSS salts are pinned by this reference only; other implementations "
                          "check the decrypt / verify side (fixed private key, ciphertext, expected plaintext)",
        },
        "inputs": {
            "agent_id": agent_id, "kv": kv, "user_id": user_id,
            "vk_hex": vk.hex(), "nonce_hex": nonce.hex(), "seal_device_nonce_hex": nonce2.hex(),
            "rsa_device_label": "test-rsa-device", "rsa_device_private_jwk": rsa_private_jwk(rsa_device),
            "rsa_device_pkcs8_b64u": _pkcs8(rsa_device), "rsa_device_kid": d_kid,
            "rsa_user_label": "test-rsa-user", "rsa_user_private_jwk": rsa_private_jwk(rsa_user),
            "rsa_user_pkcs8_b64u": _pkcs8(rsa_user), "rsa_user_kid": u_kid,
            "se_device_priv_scalar_hex": "1f" * 32, "se_device_pub_jwk": se_jwk, "se_device_kid": se_kid,
            "ec_user_priv_scalar_hex": "3c" * 32, "ec_user_pub_jwk": ec_jwk(ec_user.public_key()),
            "oaep_secret_device_wrap_hex": s_dev.hex(), "oaep_seed_device_wrap_hex": seed_dev.hex(),
            "oaep_secret_member_wrap_hex": s_mem.hex(), "oaep_seed_member_wrap_hex": seed_mem.hex(),
            "sealed_name": "gog-token", "sealed_plaintext": "minted-token",
            "oaep_secret_seal_member_hex": s_seal.hex(), "oaep_seed_seal_member_hex": seed_seal.hex(),
            "ephemeral_seal_device_scalar_hex": "5e" * 32,
            "pss_salt_endorsement_hex": pss_salt.hex(),
            "keyset_cred_b64u": cred, "keyset_prf_output_hex": prf_out.hex(), "keyset_salt_hex": k_salt.hex(),
        },
        "outputs": {
            "device_wrap_info": dinfo,
            "device_wrap": dwrap,
            "device_wrap_oaep_secret_hex": s_dev.hex(),
            "device_wrap_kek_hex": d_kek.hex(),
            "member_wrap_info": minfo,
            "member_wrap": mwrap,
            "sealed_value": sealed,
            "sealed_member_info": seal_info(agent_id, "gog-token", kv, "member", user_id, ALG_RSA_OAEP),
            "sealed_member_kek_hex": s_kek.hex(),
            "sealed_device_info": seal_info(agent_id, "gog-token", kv, "device", se_kid, ALG_ECDH_ES),
            "sealed_device_ecdh_z_hex": se_z.hex(),
            "endorse_msg_rsa": endorse_msg(agent_id, "device", d_kid, ALG_RSA_OAEP, d_kid, SIG_RSA_PSS),
            "endorsement_rsa": e_rsa,
            "endorse_msg_es256": endorse_msg(agent_id, "device", se_kid, ALG_ECDH_ES, se_kid, SIG_ES256),
            "endorsement_es256": e_es,
            "rsa_binding_msg": rsa_binding_msg(user_id, ec_user_jkt, u_kid),
            "rsa_binding": binding,
            "keyset_v1_seal": v1_seal,
            "keyset_v1_seal_kek_hex": prf_kek.hex(),
            "keyset_v3_seal": v3_seal,
            "keyset_v3_aad": keyset_v3_aad(prf_info).decode(),
            "rsa_stash": stash,
            "rsa_stash_info": rsa_stash_info(user_id, u_kid),
        },
    }


if __name__ == "__main__":
    json.dump(vectors(), sys.stdout, indent=2)
    print()
