# Hybrid post-quantum wraps for the vault (design)

Status: proposed, December 2026. Tracking issue: linked from the PR that added this file.
Inventory this builds on: [`docs/security/crypto-inventory.md`](../security/crypto-inventory.md).

## Why

Everything canopy-web stores that a person or machine opens with a private key is
protected by P-256 ECDH (ECDH-ES, `apps/common/ecdh_es.py`, `frontend/src/vault/zk.ts::wrapEcdhEs`).
A large quantum computer breaks P-256. An attacker who copies the database, a backup, or
recorded traffic today can open it then ("harvest now, decrypt later", HNDL). The secrets
behind it are long-lived: OAuth refresh tokens, Gmail tokens, IAM access keys, and the
words of sensitive conversations.

The fix is a hybrid KEM: keep P-256 ECDH and add ML-KEM-1024 (FIPS 203), and derive the
key-encryption key from both. An attacker must break both. This is what TLS does with
X25519MLKEM768; we use ML-KEM-1024 because this data is at rest for years.

## What changes and what does not

The vault's symmetric layer is already post-quantum safe. Only the public-key wraps change.

| Format | Where | Today | Changes? |
|---|---|---|---|
| `zk1:` value | `zk_v1_reference.py` §2, `apps/agents/credentials/zk.py:94` | AES-256-GCM under the vault key VK | No |
| Device / member wrap of VK | §3, `zk.py:106-109`, `vault_engine.py` | `{"alg":"ecdh-es",...}` P-256 | **Yes**: new `alg` |
| Keyset seals (`prf`, `2skd`, `recovery`) | §4, `zk.py:133-155`, `apps/passkeys/models.py:51` | AES-256-GCM under PRF / PBKDF2+SK / recovery code | No (they now also seal the ML-KEM seed) |
| Recovery wrap of VK | §5 | AES-256-GCM under a 32-byte code | No |
| `zks1:` sealed value | §6, `apps/agents/credentials/zk_seal.py:59` | P-256 per recipient, no `alg` field | **Yes**: `zks2:` |
| Endorsement | §7, `zk_endorse.py:33` | ECDSA P-256 over a message naming the ECDH key | **Yes**: v2 message also names the ML-KEM key (still ECDSA) |
| Connection envelopes | `connections_v1_reference.py` §2, `apps/connections/wire.py` | `zks1` | **Yes**: `zks2` |
| Connection grant statement | `connections_v1_reference.py` §3 | names `canopy_web` ECDH thumbprint | **Yes**: v2 also names canopy-web's ML-KEM key |
| Writer MAC | `connections_v1_reference.py` §4, `wire.py:205` | static-static ECDH + HMAC | No (authentication only; not HNDL) |
| Conversation message `cc1:` | `apps/canopy_sessions/conversation_keys.py:15,47`, `frontend/src/vault/sealedChat.ts:40` | P-256 conversation key; envelope has `"alg":"ecdh-es"` | **Yes**: `cc2:` |
| Conversation key wrap | `conversation_keys.py:20`, `SessionKeyWrap` (`models.py:496`) | `ecdh-es` to the person's vault key | **Yes**: new `alg` |
| Private attachments `cf1:` / `cfb1` | `apps/canopy_sessions/private_attachments.py:118`, `frontend/src/vault/sealedFiles.ts` | `ecdh-es` to the conversation key | **Yes**: `cf2:` / `cfb2` |
| Listen relay | `packages/canopy_listen/canopy_listen/relaycrypto.py:37`, `frontend/src/listen/relayCrypto.ts` | static+ephemeral P-256, in transit | Later, same construction (out of scope here) |

Signatures (endorsements, DPoP `ES256` in `apps/harness/device_keys.py:33`, passkeys) are
not HNDL: a forged signature tomorrow does not reopen yesterday's data. They move to ML-DSA
in 2028-31. The one thing this design does now is make the ECDSA endorsement **bind the
ML-KEM key**, so a server cannot swap it.

## The construction

One hybrid KEM, used everywhere `ecdh-es` is used today. Same encodings as zk-v1 (b64u
without padding, X9.62 points). New spec file: `docs/vault/zk-v2/zk_v2_reference.py`, with
vectors, written the way `zk_v1_reference.py` is.

A recipient now has two public keys: the P-256 point `Q` it has today, and an ML-KEM-1024
encapsulation key `ek` (1568 bytes). `kem_kt = b64u(SHA-256(ek))` names `ek`, as `jkt` names `Q`.

```
E          = fresh ephemeral P-256 key pair
Z          = ECDH(E_priv, Q)                         (32 bytes, as today)
(ss, kct)  = ML-KEM-1024.Encaps(ek)                  (ss 32 bytes, kct 1568 bytes)
salt       = E_pub(65) || Q(65) || SHA-256(kct) || SHA-256(ek)
info       = <the v1 info string with "/v1/" replaced by "/v2/">
KEK        = HKDF-SHA256(ikm = Z || ss, salt, info, L = 32)
wrap       = {"alg": "ecdh-es+mlkem1024", "epk": b64u(E_pub), "kct": b64u(kct),
              "n": b64u(nonce12), "ct": b64u(AES-256-GCM(KEK, nonce, plaintext, aad = info))}
```

Why this shape:

- `Z || ss` in one HKDF is the concatenation combiner NIST SP 800-56C r2 allows and that
  TLS uses for X25519MLKEM768. If either secret stays unknown, KEK stays unknown.
- The salt binds both public keys and the KEM ciphertext, so a wrap cannot be replayed to
  a different `ek` or have its `kct` swapped. (zk-v1 §6 used an empty salt; v2 does not.)
- `/v2/` in `info` means a v2 KEK can never equal a v1 KEK for the same inputs.
- The `alg` string is the version. Readers dispatch on it; there is no silent default.

### New formats

- **Vault wrap** (device or member): the object above. `zk.py:106-109` and
  `ecdh_es.check_wrap` (`apps/common/ecdh_es.py`) accept `alg` in `{"ecdh-es",
  "ecdh-es+mlkem1024"}` and check `kct` is 1568 bytes. `ecdh_es.ALG` becomes a set.
- **`zks2:`** = `"zks2:" + b64u(JSON {"v": 2, "alg": "ecdh-es+mlkem1024", "kv", "r": [
  {"kind", "target", "kem_kt", "epk": JWK, "kct", "ct"}, ...]})`. `ct` is `nonce12 ||
  AES-GCM(K, ..., aad = value aad)` as in v1. Unlike `zks1`, it names its algorithm.
- **`cc2:`** = `"cc2:" + b64u(JSON {"c", "i", "r", "alg", "epk", "kct", "n", "ct"})`.
  `cc1` already carries `"alg": "ecdh-es"`, so a new `alg` inside `cc1` would work too; we
  bump the prefix anyway so that a v1-only reader refuses it by prefix and never
  half-parses it.
- **`cf2:` / `cfb2`**: the attachment name and blob, same change.
- **Endorsement v2**: message `canopy-vault/v2/endorse|{agent_id}|{kind}|{target}|{key_jkt}|{kem_kt}`,
  still ECDSA P-256 (`zk_endorse.py:33`). A writer seals a hybrid value only to a recipient
  whose `kem_kt` is endorsed by a key it trusts (`frontend/src/vault/trust.ts::assess`).
  Without this, a hostile server could substitute its own `ek` and quietly strip the
  post-quantum half.

Sizes: a wrap grows from about 200 bytes to about 2.3 KB. A `zks2` value sealed to 20
recipients is about 45 KB. `AgentCredential.value_zk` and `Message.sealed` are `TextField`s,
so no column changes. Check request-size limits on the routes that take wraps in bulk
(enable, rotate, keeper grants).

### Libraries

- **Python (canopy-web, CLI, runner):** pyca `cryptography` already has ML-KEM.
  `cryptography.hazmat.primitives.asymmetric.mlkem.MLKEM1024PrivateKey` exists in 50.0.1,
  the version `uv.lock` pins; `generate()` and `public_key().encapsulate()` returned
  `ss` 32 / `kct` 1568 bytes when tried for this doc. No new dependency.
- **Browser:** WebCrypto has no ML-KEM. Use `@noble/post-quantum` (`ml_kem1024`,
  pure TypeScript, deterministic key generation from a 64-byte seed). A WASM build of
  a C implementation is the alternative if bundle size or speed is a problem. Pin the
  version and run the zk-v2 vectors in `zk.test.ts`, as `zk_v1_vectors.json` is today.
- **macOS Secure Enclave:** the Enclave holds only P-256 today, which is why the device
  key is P-256 (`runner/canopy_runner/canopy_runner/device_proof.py`). Newer CryptoKit
  releases add ML-KEM, including Enclave-backed keys; check what our fleet's macOS
  versions support before relying on it. The fallback is below.
