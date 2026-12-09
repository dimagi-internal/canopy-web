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
