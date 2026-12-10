# Hybrid post-quantum wraps for the vault (design)

Status: **deferred by the decision of 10 December 2026; the formats are kept dormant.** The
decision (no NIST curves, RSA-4096 wherever we can, be ready to switch, no post-quantum yet) and
the design that follows it are in [`crypto-agility.md`](crypto-agility.md). What this file specifies
stays defined and readable: zk-v2 and chat-v2, their vectors, the server and browser readers. It is
one registry entry, `ecdh-es+mlkem1024`, which `CRYPTO_POLICY` allows for no principal, so every
write gate refuses it. Adopting it later is crypto-agility's rollout with this entry: generate
keys, allow it in the policy, write, rotate. Where this file says P-256, read "the classical KEM",
now `rsa-oaep-4096` for every key that can hold RSA-4096. Tracking issue: linked from the PR that
added this file.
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

## Where the ML-KEM private keys live

The rule stays the same as zk-v1: canopy-web never holds a private key it could use to open
a vault. Each principal keeps its ML-KEM decapsulation key as a **64-byte seed** (FIPS 203
`d || z`) next to its P-256 key, protected the same way.

| Principal | P-256 key today | ML-KEM-1024 seed | Public half registered where |
|---|---|---|---|
| Person | browser-made scalar, sealed in `UserVaultKeyset.seals` under PRF / 2SKD / recovery KEKs (`apps/passkeys/models.py:51-69`) | in the **same seals**: the sealed plaintext becomes `scalar(32) \|\| seed(64)`, with seal `"v": 2`. Seals are AES-256-GCM, so they are already PQ-safe. | new `UserVaultKeyset.kem_public` (b64u `ek`) and `kem_kt` |
| Machine, Secure Enclave | `se-ecdh.key` (`device_proof.py`) | an Enclave ML-KEM key where CryptoKit supports it; otherwise a seed file encrypted under a key the Enclave's P-256 key derives (local ECIES, never sent anywhere), mode 0600 | new `DeviceKey.kem_public` / `kem_kt` beside `ecdh_public_jwk` (`apps/harness/models/credentials.py:330`) |
| Machine, TPM (Windows) | CNG key in the Platform Crypto Provider | seed sealed with DPAPI (CurrentUser), as `device_proof.py` already does for the software PEM | same |
| Machine, software | `ecdh.pem`, 0600 | `mlkem.seed`, 0600 | same |
| Cloud runner, `kms-broker` | one KMS `ECC_NIST_P256` key per runner (`runner/ec2/ecdh-kms.cfn.yaml:58`), used through `runner/ec2/kms_broker.py:200` | see "KMS keys" below | same, plus fleet rows (`apps/harness/models/fleet.py:95`) |
| Sensitive conversation | `SessionKey` pair; private scalar exists only as `SessionKeyWrap`s (`conversation_keys.py:20`) | the conversation key becomes a hybrid pair; the wrapped plaintext is `scalar \|\| seed` | new `SessionKey.kem_public` |
| canopy-web as a connection recipient | KMS `ECC_NIST_P256` key (`deploy/aws/canopy-web-connections-key.cfn.yaml:24`, `apps/connections/server_key.py`) | see below | statement v2 member `canopy_web_kem` |

A person's ML-KEM key is made the next time they unlock their vault key in a browser
(`frontend/src/vault/VaultSetupGate.tsx`): the browser generates a seed, re-seals the
keyset with both halves, and posts `kem_public`. This needs no new passkey touch beyond the
unlock. A person who never comes back keeps a classical-only keyset, and the vault page says so.

A machine registers its ML-KEM key with the existing device-key routes
(`apps/harness/api_device_keys.py:159-184`), and an approver's endorsement v2 covers it. An
already-approved machine adds its ML-KEM key with one more approval; the approval page shows it
as "adding post-quantum protection", not as a new machine.

## KMS keys: canopy-web's connections key and cloud runners

AWS KMS has ECDH key agreement on P-256 and, since 2025, ML-DSA signing keys. It has no ML-KEM
key agreement at the time of writing. Check again before building this; if KMS adds it, use
it and skip the rest of this section.

Until then, each KMS-held P-256 key gets an **app-held ML-KEM-1024 seed, encrypted by a KMS
symmetric key**:

- A new `SYMMETRIC_DEFAULT` KMS key per use (`alias/canopy-web-connections-kem`; one per
  runner in `ecdh-kms.cfn.yaml`). Its policy grants `kms:Decrypt` only to the role that
  already holds `kms:DeriveSharedSecret` on the P-256 key (`canopy-web-task-role`; the
  instance role used only by `kms_broker.py`).
- The seed is generated once, encrypted with `kms:Encrypt` plus an encryption context naming
  its purpose, and stored as ciphertext (Secrets Manager for canopy-web; the runner's
  `/etc/canopy-runner` state for a broker). Only `ek` is published.
- To open, the process calls `kms:Decrypt` once, keeps the seed in memory, and decapsulates
  locally. `server_key.derive` (`server_key.py:132`) gets a sibling `decapsulate(kct)`; the
  broker gets an op `{"op": "decap", "kct": ...}` next to `derive`.

What this costs: today the P-256 private key never leaves KMS. The ML-KEM seed will be in
process memory. That is acceptable because the KEK needs **both** secrets. Someone who
reads the seed from memory still needs KMS to run `DeriveSharedSecret` for each envelope, and
KMS logs that in CloudTrail. Someone who breaks P-256 later still needs the seed. Removing the
grant from either key's policy still cuts canopy-web off at once.

**Rotation.** KMS cannot rotate asymmetric keys in place, so the P-256 connections key cannot
be rotated in place. The owner's grant statement names its thumbprint (`canopy_web`,
`connections_v1_reference.py` §3), so changing it means every owner re-shares. The ML-KEM key
has the same property. This rollout is that re-share: statement v2 adds `canopy_web_kem`, and
each owner's next share signs both. Until an owner re-shares, their connection stays on the
classical envelope and the connections page says so. The symmetric KMS key that wraps the seed
can use KMS's automatic yearly rotation, which re-wraps nothing and changes no public key.

## Migration: rewrap is not enough

A hybrid wrap protects what is written from now on. The old classical wraps and envelopes are
already in the database, in backups and possibly in someone's copy. Each kind of data needs
the step that actually makes the old ciphertext worthless.

| Data | Step | Existing path | Why rewrap alone is not enough |
|---|---|---|---|
| Agent and workspace vault keys (VK) | **Rotate** VK (new kv), wrap the new VK hybrid to every holder, re-encrypt every `zk1` value | `vault_engine.rotate` (`apps/agents/credentials/vault_engine.py:347`), `zk.rotate` (`zk.py:310`), browser `rotateWith` (`frontend/src/vault/agentKeyOps.ts:141`), `rotateWorkspaceVaultKey` (`workspaceVault.ts:99`) | A hybrid wrap of the *same* VK leaves the old `ecdh-es` wrap of that VK breakable, and it opens every `zk1` value. Rotation gives a new VK. |
| Values under VK (`zk1`) | Re-encrypted by the rotate above | same | Old `zk1` rows in backups are under the old VK, which old wraps expose. For long-lived secrets, reissue (below). |
| `zks1` sealed values (Gmail tokens, `canopy-pat`, credential requests, slot data, delegated credentials) | Keepers and holders reseal as `zks2`, or settle into `zk1` under the new VK | settling in `vault_engine.enable/rotate` (`vault_engine.py:263,291`), `accounts.reseal`, `zk_seal.seal_to` (`zk_seal.py:59`) | Resealing hides nothing already harvested. The secret inside must be replaced. |
| OAuth refresh tokens (connections, Gmail `gog-token`, delegated Google) | **Reissue**: new sign-in or provider-side rotation, then revoke the old refresh token | connections refresh/write-back (`apps/connections/keeper.py`), `google_mint` (`apps/agents/credentials/google_mint.py`) | A refresh token in a harvested `zks1` stays valid until revoked. Google refresh tokens do not rotate on use. |
| Sealed AWS IAM keys (`AwsSealedKey`, `apps/agents/aws_sealed.py`; IAM users `canopy-sealed/<role>`) | **Reissue**: create a new access key, seal it `zks2`, delete the old key in IAM | approver browser flow in `aws_sealed.py`; IAM side in connect-labs `infra/canopy-sealed-keys.yml` | An access key in a harvested envelope works until deleted. |
| Agent PATs | **Reissue** through the existing rotation | `apps/agents/credentials/pat_rotation.py:82` | Same. |
| Sealed AWS STS sessions (`sealed_session`, `apps/agents/models/aws.py:59`) | Nothing; they expire within hours | — | Short-lived. |
| Conversation keys and `cc1` history | **New**: conversation-key rotation (below) | none today: `conversation_keys.py` has `ensure_key`, `copy_key` (:228), `add_wrap` (:379), no rotate | The private key is wrapped classically to each person; anyone who breaks one person's key reads the whole history. |
| Private attachments `cf1`/`cfb1` | Re-seal as `cf2`/`cfb2` during conversation-key rotation | `private_attachments.py` | Same. |
| Person keysets | No change to the seals' crypto; add the ML-KEM seed | `apps/passkeys/models.py:51` | Seals are symmetric. |

### Conversation-key rotation (new)

1. A member's browser asks to rotate. It makes a new hybrid conversation key pair, wraps the
   private half (scalar plus seed) hybrid to every current person who has a `kem_public`, and
   posts the new public key with the wraps. The server stores it as a new `SessionKey`
   **version**; the model gets a `version` column, and a session can have several keys.
2. New messages are sealed `cc2` to the newest key (`seal_words`).
3. The same browser walks the history in pages: open each `cc1` row with the old key, seal it
   `cc2` to the new key, post the batch. The server checks shape and binding (`c`, `i`, `r`)
   and replaces the row. Attachments are handled the same way.
4. When no `cc1` row is left, the old key's wraps are deleted.

This also fixes a gap unrelated to quantum computers: today a sensitive conversation's key can
never change, even after a person leaves it.

What it cannot fix: `cc1` rows already copied into backups. Database backups age out under
their retention. Shorten retention for this table if that matters.

## Rollout order

Readers before writers, keys before wraps, migrate before enforce. Each phase ships alone.

| Phase | What | Gate to move on |
|---|---|---|
| 0. Spec | `docs/vault/zk-v2/zk_v2_reference.py` and vectors; pick and pin the browser ML-KEM library; confirm the KMS facts; settle the `alg` name | vectors pass in Python and TypeScript |
| 1. Readers | canopy-web shape checks, browser, canopy CLI and runner accept `ecdh-es+mlkem1024`, `zks2`, `cc2`, `cf2` and endorsement v2. Nothing writes them yet. Bump the CLI minimum the way `CONNECTIONS_ZK_MIN_CLI` (`runner/ec2/cloud_runner.py`) does. | every online runner reports a CLI that reads v2 |
| 2. Keys | people add `kem_public` at unlock; machines register ML-KEM keys; KMS-wrapped seeds for the connections key and cloud runners | coverage report: share of holders with an ML-KEM key, per vault |
| 3. Writers | write hybrid when every recipient of that wrap or envelope has an endorsed ML-KEM key; else write v1 and mark the item `pq_pending` | — |
| 4. Migrate | rotate every agent, workspace and runner vault; reseal `zks1`; rotate conversation keys; connection owners re-share with statement v2 | no `ecdh-es` wrap at the current kv; no `zks1` |
| 5. Reissue | refresh tokens, IAM keys, PATs, Gmail tokens | each item's issued-at is after its vault's migration |
| 6. Enforce | refuse new classical writes to any principal that has an ML-KEM key (this is the downgrade guard; it starts in phase 3 per principal); later refuse all v1 writes | — |

Target: phases 0-3 in Q1 2027, 4-6 in Q2 2027.

## Backward compatibility

- Readers accept v1 and v2 for as long as any v1 data is stored. Writers choose v2 per
  recipient set.
- **Downgrade guard.** Once a principal has an endorsed ML-KEM key, canopy-web refuses a new
  `ecdh-es` wrap or `zks1` entry for it (`zk.py`, `zk_seal.check_sealed_value`,
  `conversation_keys.add_wrap`), and browsers and the CLI refuse to write one. Otherwise an old
  client, or a hostile server that hides the `kem_public`, could keep writing classical wraps.
  The browser takes `kem_public` only with a valid endorsement v2, never from the server alone.
- A principal without an ML-KEM key keeps working, with a visible "not post-quantum
  protected" state on the vault page, like `rotation_recommended` today.
- The keepers' record (`Vault.keeper_pins_zk`) pins the person key. It now also pins `kem_kt`,
  so a changed ML-KEM key waits for a person, like a changed vault key does today.

## Tests

- **Vectors.** `zk_v2_vectors.json` (wraps, `zks2`, endorsement v2), `chat_v2_vectors.json`
  (`cc2`, `cf2`, `cfb2`) and `connections_v2_vectors.json`. Each one fixes the ephemeral key,
  the ML-KEM encapsulation randomness and the nonce, as v1 does. Python, the browser and the
  CLI must reproduce them byte for byte.
- **Hybrid property.** A test that changes only `ss` (wrong ML-KEM key) and one that changes
  only `Z` (wrong P-256 key). Both must fail to open.
- **Binding.** Swapping `kct` between two wraps fails. Replaying a wrap to a different `ek`
  fails.
- **Downgrade.** A classical write to a principal with `kem_public` is refused, at the server
  and in the browser and CLI.
- **Migration.** Rotating a vault from all-classical to all-hybrid leaves no `ecdh-es` wrap at
  the new kv. A conversation rotation leaves no `cc1` row. Both are idempotent when
  interrupted halfway.
- **KMS.** Tests use a software stand-in, as `server_key.use_software_key_for_tests` does
  today. One live drill proves the deployed task role can decrypt the seed and derive.
- **Size.** Bulk routes accept a 50-holder rotate.

## Client touch-points outside canopy-web

The canopy CLI (repo `dimagi-internal/canopy`) is a reader and writer of every format here.
Each place that hard-codes P-256 or `ecdh-es` must take the new `alg`:

- `src/orchestrator/vault_zk.py:213` checks `alg != "ecdh-es"` on unwrap, and `:206` writes it.
- `vault_zk.py:116,201,435` hard-code `SECP256R1` for public keys and ephemeral keys.
- `vault_zk.py:413` recognises `zks1:` by prefix only.
- `src/orchestrator/device_key.py:600-622`: `EcdhKey.derive` returns a 32-byte Z. It gains
  `decapsulate(kct)`. Every store (Secure Enclave, TPM, software, KMS, broker) implements it,
  and the curve checks at `device_key.py:637-689` and `device_key_kms.py:37,150` stay for the
  P-256 half.
- `src/orchestrator/connections/wire.py:136,179,427` check `crv == P-256`, statement `v == 1`
  and plaintext `v == 1`.

The CLI vectors under `tests/fixtures/vault_zk/` are copies of canopy-web's. Copy the v2
vectors the same way.

## Out of scope

- ML-DSA for endorsements, DPoP, JWTs and passkeys (2028-31).
- TLS. Post-quantum TLS on the ALB is a config change and is tracked in the inventory.
- The listen relay (`relaycrypto.py`). It is in transit only and can adopt this construction later.
