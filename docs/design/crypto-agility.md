# Crypto agility and RSA-4096 for the vault (design)

Status: phase 1 ("design, registry, readers") is built; writers, key generation, migration and
enforcement are the next phases (§ Rollout). Tracking issue: "Crypto agility: algorithm registry, RSA-4096, rotation".
Inventory: [`docs/security/crypto-inventory.md`](../security/crypto-inventory.md). The hybrid
post-quantum design ([`pq-hybrid-vault-wraps.md`](pq-hybrid-vault-wraps.md)) is deferred by the
decision below; its formats stay specified and readable, and are disabled by policy.

## The decision

Dimagi's CTO decided the policy on 10 December 2026:

- **No Ed25519 / X25519 and no NIST P-256 / P-384 / P-521** for our own public-key steps.
- **RSA-4096 wherever we can.**
- **Be ready to switch algorithm or rotate keys** whenever we need to.
- **Do not move to post-quantum yet.**

"Wherever we can" has three known limits, and those keys stay as they are:

| Key | Why it cannot be RSA-4096 | What it stays |
|---|---|---|
| A Mac's Secure Enclave key | the Enclave holds only P-256 | `ecdh-es` (P-256) for wraps, `es256` for its signatures |
| A Windows TPM key | most TPMs cannot hold RSA-4096 (RSA-2048 at most, P-256 commonly) | `ecdh-es` / `es256` |
| A passkey (WebAuthn) | the authenticator picks its own algorithm | unchanged (sign-in and step-up only; it never wraps a vault key) |

Everything else can do RSA-4096: browsers (WebCrypto `RSA-OAEP` / `RSA-PSS` with a 4096-bit
`modulusLength`), AWS KMS (`RSA_4096` keys: `RSAES_OAEP_SHA_256` for `ENCRYPT_DECRYPT`,
`RSASSA_PSS_SHA_256` for `SIGN_VERIFY`), and software keys (pyca `cryptography`, the canopy CLI).

What "ready to switch" means in practice is this design: **every stored public-key artefact names
its algorithm, every reader dispatches through one registry, and which algorithm may be written for
whom is a setting.** Switching is a settings change plus a rotation run, and a report shows what is
left on the old algorithm.

## The algorithm registry

One registry, two implementations that must agree byte for byte:
`apps/common/crypto_registry.py` (server) and `frontend/src/vault/registry.ts` (browser). The canopy
CLI implements the same entries from the vectors. A reader never hard-codes P-256: it reads the
stored `alg` (or, for the formats that predate one, the alg its prefix fixes) and asks the registry.
An unknown name is refused, never guessed.

### Key-encapsulation algorithms (wrapping a key, sealing a value)

| `alg` | Construction | Envelope fields | Who may receive it | Status |
|---|---|---|---|---|
| `rsa-oaep-4096` | RSAES-OAEP, SHA-256, MGF1-SHA-256, **empty label**, 4096-bit key, e = 65537; wraps a fresh 32-byte secret `s`; `KEK = HKDF-SHA256(s, salt = SHA-256(wk) ‖ kid, info)`; AES-256-GCM | `alg, kid, wk, n, ct` | people, software machines, KMS machines, conversation keys, canopy-web's connections key | **preferred** |
| `ecdh-es` | P-256 ECDH-ES, `KEK = HKDF-SHA256(Z, salt = E_pub ‖ Q, info)`, AES-256-GCM (zk-v1 §3) | `alg, epk, n, ct` | **only keys held in a Secure Enclave or a TPM** (by the target policy; every principal during migration) | restricted |
| `ecdh-es+mlkem1024` | the hybrid of zk-v2 §1 | `alg, epk, kct, n, ct` | nobody | **dormant** |

Why each choice in `rsa-oaep-4096`:

- **Wrap a fresh secret, then HKDF**, rather than OAEP-encrypting the content key itself: the KEK is
  bound to the recipient's key (`kid`) and to its own ciphertext (`SHA-256(wk)`), exactly as
  ECDH-ES's salt binds `E_pub` and `Q` and the hybrid's binds `kct` and `ek`. A reader computes the
  salt from its **own** key's `kid`, never from the envelope's (the envelope's `kid` only says which
  key to try). And `s` is never used directly as an AES key.
- **Empty OAEP label.** AWS KMS's `RSAES_OAEP_SHA_256` takes no label, and KMS-held RSA keys
  (cloud runners, canopy-web's connections key) must be able to open these. The context is bound by
  `info` instead, in HKDF and as AES-GCM's associated data.
- **SHA-256 for both OAEP's hash and MGF1** — the only OAEP that WebCrypto, KMS and pyca all do
  identically (WebCrypto's `RSA-OAEP` with `hash: "SHA-256"` uses SHA-256 for MGF1 too).

### Signature algorithms (endorsements)

| `alg` | Construction | Who may sign with it | Status |
|---|---|---|---|
| `rsa-pss-4096` | RSASSA-PSS, SHA-256, MGF1-SHA-256, salt length 32 (= KMS `RSASSA_PSS_SHA_256`, WebCrypto `{saltLength: 32}`), 512-byte signature | people, software / KMS keys | **preferred** |
| `es256` | ECDSA P-256 SHA-256, IEEE P1363 `r‖s` (zk-v1 §7) | hardware-bound keys | restricted |

A person's keyset holds **one** RSA-4096 key for both OAEP (decrypt) and PSS (sign), as it holds one
P-256 key for ECDH and ECDSA today. The two paddings keep the uses apart: Haber and Pinkas (CCS
2001) prove OAEP and PSS secure when they share a key. In WebCrypto the browser imports the same
PKCS#8 twice, once as `RSA-OAEP` and once as `RSA-PSS`. KMS cannot share: a KMS key's usage is
`ENCRYPT_DECRYPT` or `SIGN_VERIFY`, so a KMS principal that needs both gets two keys (none needs both
today: KMS keys only decrypt).

### Keys and their names

An RSA public key is the JWK `{"kty": "RSA", "n": <512 bytes>, "e": "AQAB"}`; nothing else is
accepted (exactly 4096 bits, e = 65537). Every key is named by its RFC 7638 thumbprint, `kid` —
for an EC key this is the `jkt` zk-v1 already uses, so every stored name stays valid. The registry
maps a key to what it receives: an RSA key `rsa-oaep-4096` / `rsa-pss-4096`, a P-256 key
`ecdh-es` / `es256`. A wrap whose alg the recipient's key cannot receive is refused at the write,
whatever the policy says (`crypto_registry.key_takes`).

## Formats

The normative definitions, with deterministic vectors, are
[`docs/vault/zk-v3/zk_v3_reference.py`](../vault/zk-v3/zk_v3_reference.py) and
[`docs/vault/chat-v3/chat_v3_reference.py`](../vault/chat-v3/chat_v3_reference.py). Nothing that is
stored changes meaning: zk-v1 and chat-v1 are untouched, zk-v2 and chat-v2 stay dormant.

### One envelope

Every v3 format is **one registry envelope** — `{"alg", <the alg's fields>, "n", "ct"}`, with
`ct = AES-256-GCM(KEK, n, plaintext, aad)` — plus the binding fields its container adds. `aad` is
the envelope's `info`, except in `zks3`, where it is zk-v1 §2's value aad (as `zks1`). One opener
per alg serves every container.

**Info strings.** `v3_info(v1_info, alg)` replaces `canopy-vault/v1/` by `canopy-vault/v3/` (or
`canopy-chat/v1/` by `canopy-chat/v3/`) and appends `|<alg>`. Every v3 container (`zks3`, `cc3`,
`cf3`, `cfb3`) uses it for **every** alg, so one derivation can never stand in for another. A bare
key wrap (a vault key to a device or member, a conversation key to a person) is decided by its
alg: `ecdh-es` keeps its v1 info (every stored wrap stays valid), the dormant hybrid zk-v2's v2
info, and every alg added from now on v3 info.

### Vault-key wraps (zk-v3 §3)

`AgentVaultWrap.wrap` / `VaultKeyWrap.wrap` gain one shape:
`{"alg": "rsa-oaep-4096", "kid", "wk", "n", "ct"}`, `info = canopy-vault/v3/wrap-device|{agent}|{kv}|{kid}|rsa-oaep-4096`
(or `wrap-member|…|{user_id}|…`). The table, column and API are unchanged: the wrap is a JSON object
whose `alg` decides its shape.

### Sealed values: `zks3` (zk-v3 §6)

`zks3:` + b64u(JSON `{"v": 3, "kv", "r": [{"kind", "target", **envelope}, …]}`).

**The algorithm is per recipient entry, not per value.** That is what makes a mixed recipient set
work: a value an agent reads on a person's browser (RSA), a KMS cloud runner (RSA) and a Mac's
Secure Enclave (P-256) is one `zks3` with three entries of two algs. Each entry has its own
ephemeral secret and nonce, so dropping one (`keep_only`) decrypts nothing.

Why a new prefix rather than a per-entry `alg` inside `zks2`: `zks2` is already specified as one
hybrid alg per value, has vectors, and is read by deployed code; giving it a second meaning would
make a stored `zks2` ambiguous. Why not inside `zks1`: `zks1`'s entries have no `alg` and use an
empty HKDF salt; changing either changes the meaning of stored rows. A reader that knows only
`zks1` / `zks2` refuses `zks3:` by prefix and never half-parses it. All three stay readable side by
side; `check_sealed_value` dispatches on the prefix and, for `zks3`, on each entry's `alg`.

`zks3` also fixes two things `zks1` got wrong: its `ecdh-es` entries use the `E_pub ‖ Q` salt
(`zks1` used an empty one), and the nonce is its own field `n`.

### Endorsements v3 (zk-v3 §7)

`msg = canopy-vault/v3/endorse|{agent}|{kind}|{target}|{key_alg}|{key_kid}|{sig_alg}`, signed under
`sig_alg`. The endorsement object is `{"v": 3, "kind", "target", "key_alg", "key_kid", "by",
"by_kid", "sig_alg", "sig"}`. It names both the endorsed key's KEM alg and the signature's alg, so
neither can be swapped under one signature. v1 endorsements (no `v`) and dormant v2 ones keep their
own messages. Readers verify through the registry (`zk_endorse.verify_v3`); storing v3
endorsements needs two columns (`key_alg`, `sig_alg`) and comes with the RSA keys (phase 2).

### Conversations: chat-v3

- **The conversation key** is P-256 (as today) or RSA-4096; `SessionKey.public_jwk` says which.
  Its private half, as wrapped, is the 32-byte scalar or the RSA key's PKCS#8 DER (about 2.4 KB).
- **Its wrap to a person** follows the PERSON's key: `rsa-oaep-4096` with v3 info to an RSA person,
  chat-v1's `ecdh-es` to a P-256 person. The plaintext follows the CONVERSATION's key. So an
  existing P-256 conversation key can be wrapped to a person who has moved to RSA.
- **`cc3:`** = b64u(JSON `{"c", "i", "r"?, **envelope}`), the alg being the one the conversation key
  receives. **`cf3:`** and **`cfb3`** are the attachment name and bytes, the same way. New prefixes
  (though `cc1` already names its alg) so a v1 reader refuses before it parses, and `cc1` / `cf1` /
  `cfb1` keep meaning exactly what stored rows mean.

## Where private keys live

| Principal | Today | Under the decision | Generation (phase 2) |
|---|---|---|---|
| Person | P-256 scalar sealed in `UserVaultKeyset.seals` (PRF / 2SKD / recovery, AES-256-GCM) | **RSA-4096**, its PKCS#8 sealed the same way (the seals are symmetric, so only their length changes) | in the browser at the next unlock: `generateKey({name: "RSA-OAEP", modulusLength: 4096, …})` takes 1-10 s, so it runs once, in the background, and the key changes by the existing **key succession** (`zk.succession_msg`, signed by the old key) |
| Machine, Secure Enclave | P-256 `se-ecdh.key` | **stays P-256** (`ecdh-es`) | — |
| Machine, Windows TPM | P-256 in the Platform Crypto Provider | **stays P-256** unless the TPM reports RSA-4096 support | — |
| Machine, software | `ecdh.pem` (P-256), 0600 / DPAPI | **RSA-4096** PEM, same protection | `canopy` CLI, re-enrol + approval |
| Cloud runner / fleet (`aws-kms`, `kms-broker`) | KMS `ECC_NIST_P256` `KEY_AGREEMENT` | **KMS `RSA_4096` `ENCRYPT_DECRYPT`**, `kms:Decrypt` with `RSAES_OAEP_SHA_256` | new key in `runner/ec2/ecdh-kms.cfn.yaml`, broker op `decrypt` beside `derive` |
| Conversation | P-256 pair, private half only in `SessionKeyWrap`s | **RSA-4096** | in the starter's browser (or canopy-web, write-only, as `ensure_key` does today) |
| canopy-web's connections key | KMS `ECC_NIST_P256` | **KMS `RSA_4096` `ENCRYPT_DECRYPT`** | new key, owners re-share (statement names its `kid`) |

The server never holds a private key it could use to open a vault, unchanged. For canopy-web's own
KMS keys, `crypto_registry.KeyOps` takes `decrypt=` (KMS `Decrypt`) beside `derive=` (KMS
`DeriveSharedSecret`), and `zk_seal.open_for` opens a `zks3` entry with whichever the entry's alg needs.

**Device keys say where they live, and nothing attests it.** `RunnerDeviceKey.ecdh_store` is
self-reported ("secure-enclave", "tpm", "software", "aws-kms", "kms-broker"). The policy's
`device-hardware` principal trusts it (`crypto_policy.device_principal`). A box that lies can keep a
software P-256 key under the hardware exemption; attestation (Apple App Attest / TPM quotes) would
close that and is out of scope here.

## Policy

`CRYPTO_POLICY` (settings; `apps/common/crypto_policy.py`) = `{"kem": {principal: [alg, …]},
"sig": {principal: [alg, …]}}`; the first alg of each list is **preferred** (what writers use), the
rest are **allowed**. Principals: `person`, `device-hardware`, `device-software`, `device-kms`,
`conversation`, `service`. A principal missing from the setting takes the default's list.

| Policy | person | device-hardware | device-software / device-kms | conversation, service |
|---|---|---|---|---|
| `DEFAULT_POLICY` (migration, in force now) | rsa-oaep-4096, ecdh-es | ecdh-es, rsa-oaep-4096 | rsa-oaep-4096, ecdh-es | rsa-oaep-4096, ecdh-es |
| `TARGET_POLICY` (the end state) | rsa-oaep-4096 | ecdh-es, rsa-oaep-4096 | rsa-oaep-4096 | rsa-oaep-4096 |

`ecdh-es+mlkem1024` is in neither: dormant. `ecdh-es` is allowed everywhere during migration
because every key stored today is P-256 and must keep working until it is rotated.

**Where it is enforced: at every write gate, never on a read.** Data written under an older policy
stays readable until it is rotated away.

| Write gate | Principal checked |
|---|---|
| `vault_engine.parse_wraps` → `check_wrap_for` (enable, rotate, grants, keeper wraps; agent and workspace vaults) | the device key's principal, or `person`; plus the key-type check |
| `zk_seal.check_sealed_value` (every `zks*` a client posts: secret requests, chat secrets, slot data, delegated credentials, AWS sealed keys, connection envelopes) | per entry: `person` for a member, any device principal for a device (the shape check does not resolve which device; writers, which do, will check the exact one) |
| `conversation_keys._check_key_wrap` (offer, `add_wrap`, `replace_my_copies`) | `person`; plus the key-type check |
| `private_attachments.check_sealed_name` / `check_sealed_blob` | `conversation`; plus the conversation key's type |

A refusal is a 422 with code `crypto_alg_not_allowed` (`zk_wrong_key_alg` for a key-type mismatch).

## Coverage report

`apps/system/crypto_coverage.py`, `manage.py crypto_coverage [--disallowed] [--fail-on-disallowed]`.
It counts, by the alg each stored object names: people's, machines' and conversations' public keys;
every wrap of a vault key at its **current** kv, per vault; every recipient entry of every sealed
value (`zks1` counts as `ecdh-es`, `zks2` as the hybrid, `zks3` per entry), per vault, plus AWS
sealed keys, chat secrets and connection envelopes; conversation-key wraps and messages
(`cc1` → `ecdh-es`, `cc3` → its alg). Each tally carries `disallowed`: how many the policy in force
would refuse to write today. Counts only; it names a vault by its id and reads no plaintext.

The rollout's gates read it: tighten the policy only when the report, run against the new policy,
shows nothing left (`CRYPTO_POLICY=TARGET_POLICY manage.py crypto_coverage --fail-on-disallowed`).

## Rotation, per key type

Switching algorithm means **rotating**, not re-wrapping: a new RSA wrap of the same vault key leaves
the old P-256 wrap of that key valid.

| What | Path that exists | What changes for RSA | Gap |
|---|---|---|---|
| Agent vault key | `vault_engine.rotate` via `zk.rotate`; browser `rotateWith` (`agentKeyOps.ts`) | wraps are made per recipient with `crypto_policy.preferred` for its principal | none (writers, phase 3) |
| Workspace vault key | `workspace_vaults.rotate`; browser `rotateWorkspaceVaultKey` (`workspaceVault.ts`) | same | none |
| Keeper-held vaults | `vault_keeper.rotate` (a keeper box rotates) | the keeper's CLI writes the preferred alg | CLI support (canopy repo) |
| `zks1` values | settled into `zk1` at enable / rotate, or resealed by a holder | new seals are `zks3` | none |
| A person's vault key (P-256 → RSA) | key succession (`zk.put_keyset(replace=True)` with `zk.succession_msg` signed by the old key); `confirmNewKey.ts`, `conversationCopies.storeOnNewKey` re-wrap their copies | the new key is RSA; the succession is `es256`-signed by the old key | `check_seal` and the keyset model take a 32-byte scalar only; the RSA PKCS#8 needs a longer seal |
| A machine's key | re-enrol + approve (a new `RunnerDeviceKey` ECDH key, then grants) | a software / KMS machine enrols RSA | `ecdh_public_jwk` and the approval page assume P-256 |
| KMS keys (cloud runners, connections key) | **none in place**: KMS cannot rotate asymmetric keys | a new `RSA_4096` key; for the connections key every owner **re-shares** (the statement names the key) | new key per runner in CloudFormation; owners' re-share |
| Conversation keys | **none**: `conversation_keys.py` has `ensure_key`, `copy_key`, `add_wrap`, no rotate | a browser makes a new RSA conversation key, wraps it to each person, re-seals the history as `cc3` page by page (pq-hybrid-vault-wraps.md § Conversation-key rotation, with RSA in place of the hybrid) | **new code**: a `SessionKey` version column and the re-seal endpoint |
| Long-lived secrets (OAuth refresh tokens, Gmail tokens, IAM keys, PATs) | reissue (provider sign-in, `aws_sealed.py`, `pat_rotation.rotate`) | resealing hides nothing already copied; the secret is replaced | none |

## Mixed recipient sets

A vault holds keys of different algorithms for as long as hardware-bound machines exist — that is
the permanent state, not a migration artefact. Hence:

- The alg is chosen **per recipient**, never per vault or per value: per wrap row (one row per
  recipient), per `zks3` entry, per conversation-key wrap.
- A writer seals to each recipient in `crypto_policy.preferred(kem, principal)` **that its key can
  receive**: RSA to a person, P-256 to a Secure Enclave.
- A reader picks its own entry by `(kind, target)`, then dispatches on that entry's alg.

The vectors pin exactly this case: one `zks3` sealed to a person's RSA key and a Secure Enclave's
P-256 key, opened by each.

## Sizes and cost

- An RSA wrap is ~0.8 KB of JSON (`wk` is 512 bytes), against ~0.2 KB for ECDH-ES. A `zks3` with 64
  RSA recipients is ~70 KB, under the 256 KB limit `zks2` already set.
- RSA-4096 key generation is slow in a browser (one to ten seconds) and fast enough nowhere to do
  per message. Keys are made once per person / machine / conversation; nothing generates an RSA
  key per write (the per-write randomness is the 32-byte `s`).
- RSA-4096 private-key operations cost ~5-15 ms in a browser. Opening a long sensitive conversation
  is one decrypt per message; measure before writers switch conversations to RSA, and consider
  caching opened message keys per session view.

## Rollout

Readers before writers, keys before wraps, migrate before enforce. Each phase ships alone.

| Phase | What | Gate to move on |
|---|---|---|
| 1. Readers (this) | registry (server + browser), zk-v3 / chat-v3 specs and vectors; server shape checks and openers and browser readers take `rsa-oaep-4096`, `zks3`, `cc3`, `cf3`, `cfb3`, endorsement v3; `CRYPTO_POLICY` with the migration default; coverage report. Nothing writes RSA. | vectors pass in Python, TypeScript and the canopy CLI; every online runner reports a CLI that reads v3 (bump the CLI minimum as `CONNECTIONS_ZK_MIN_CLI` does) |
| 2. Keys | people get an RSA keyset at unlock (key succession); software machines and KMS runners enrol RSA keys; canopy-web gets an RSA connections key; endorsement v3 stored | coverage: share of principals with an RSA key, per vault |
| 3. Writers | every writer (browser, CLI, canopy-web's `zk_seal.seal_to`, `conversation_keys`) uses `crypto_policy.preferred` per recipient; new seals are `zks3`, new messages `cc3` | — |
| 4. Migrate / rotate | rotate every agent, workspace and keeper vault; reseal `zks1` as `zks3`; rotate conversation keys (new code); owners re-share connections | coverage under `TARGET_POLICY`: no wrap at a current kv, no sealed entry, on a disallowed alg |
| 5. Reissue | OAuth refresh tokens, Gmail tokens, sealed IAM keys, agent PATs | each item issued after its vault's migration |
| 6. Enforce | `CRYPTO_POLICY = TARGET_POLICY`: P-256 only for hardware-bound keys; then refuse classical key registration for software / KMS machines | `crypto_coverage --fail-on-disallowed` passes |

Switching algorithm again later (post-quantum, or away from RSA) is the same table with a new
registry entry: add the entry and its readers, add it to the policy, generate keys, write, rotate,
enforce. The hybrid `ecdh-es+mlkem1024` is already phase 1 of that.

## Vector conventions (for every implementer)

- **RSA-OAEP and RSA-PSS are randomized**, and neither WebCrypto, pyca nor KMS lets a caller fix
  the OAEP seed or the PSS salt. The reference pins them by encoding RFC 8017 EME-OAEP /
  EMSA-PSS itself (vectors only) and checks the library accepts the result. Every other
  implementation checks the **decrypt / verify side**: import the fixed private key (JWK and PKCS#8
  are both in the vectors), decrypt `wk` to `*_oaep_secret_hex`, derive `*_kek_hex`, open to the
  expected plaintext; accept the PSS signature and refuse it once any signed field changes. Its own
  writer is tested by round trip.
- The RSA test keys are made deterministically by the reference (`rsa_key_from_label`, a seeded
  prime search, vectors only); implementations import them, they do not re-derive them.
- P-256 ephemerals and nonces are fixed as in zk-v1.

## Service signing keys

The keys services sign JWS with to each other follow the same policy: canopy's OAuth client and
DPoP keys, canopy-web's own host key, and every host site's signing key (visitor assertions,
ID-JAGs, site requests). The SDK (`canopy_sdk.contract`, `canopy_sdk.keys`) accepts `PS256`
(RSASSA-PSS, SHA-256, MGF1-SHA-256, 32-byte salt) over RSA of at least 4096 bits beside the
legacy `EdDSA` and `ES256`, and a signer's algorithm follows its key, so moving a party is a key
swap. A JWKS publishes an RSA key with its RFC 7638 thumbprint as `kid`, so old and new verify
side by side through the rollover window (retired public keys stay published). An RSA key under
4096 bits never verifies a `PS256` signature; `RS256` stays for visitor assertions only, for
sites that registered an RSA key before this.

What each verifier accepts is policy, not code: `CANOPY_ACCEPTED_JWS_ALGORITHMS` on canopy-web
(`assertions.allowed_algorithms`, `host_grants.id_jag_algorithms`, and canopy-web as its own host),
`CANOPY_HOST["ACCEPTED_ALGORITHMS"]` on a host (`HostConfig.accepted_algorithms`). Both only narrow
the contract's set (`contract.restrict_algorithms`). The order of a move, and the secrets, are
`docs/runbooks/jws-signing-keys.md`.

## Out of scope

- Post-quantum (deferred by the decision; `ecdh-es+mlkem1024` stays dormant and readable).
- DPoP (`ES256` from device keys) and passkeys: authentication, not encryption at rest; DPoP keys
  in hardware stay P-256. Software DPoP keys may be RSA (`PS256`), below.
- The listen relay (`relaycrypto.py`): in transit only, P-256; same registry later.
- Writer MACs on connection envelopes (static-static ECDH + HMAC): authentication only; they move
  with the connections key.
- Attestation of `ecdh_store`.

## Code map

| Piece | Server | Browser |
|---|---|---|
| Registry | `apps/common/crypto_registry.py` | `frontend/src/vault/registry.ts` |
| Policy | `apps/common/crypto_policy.py` (`CRYPTO_POLICY`) | — (the server refuses; writers will read `preferred`) |
| Vault wraps | `zk.check_key_wrap`, `vault_engine.check_wrap_for` | `registry.unwrapKey` (`agentVault.ts`, `endorsements.ts`, `conversationCopies.ts`) |
| Sealed values | `zk_seal.check_sealed_value`, `open_for` | `registry.openSealedValue` (zks1 / zks2 / zks3) |
| Endorsements | `zk_endorse.verify_v3` | `registry.verifyEndorsement` (v1 / v2 / v3; `trust.ts`, `connectionShare.ts`) |
| Conversations | `conversation_keys._check_key_wrap`, `is_envelope`; `private_attachments` | `sealedChat.ts`, `sealedFiles.ts` → `registry.openEnvelope` (cc1 / cc2 / cc3, cf1-3, cfb1-3) |
| Coverage | `apps/system/crypto_coverage.py`, `manage.py crypto_coverage` | — |
| Specs | `docs/vault/zk-v3/`, `docs/vault/chat-v3/` | vectors run in `registry.test.ts` |
