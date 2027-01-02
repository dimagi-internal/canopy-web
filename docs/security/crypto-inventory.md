# Cryptography inventory: canopy-web and canopy

The rows name files, not lines. The canopy rows describe another repository: check there before acting on
one. The targets follow one policy: **no Ed25519 / X25519, no NIST P-256 / P-384 /
P-521, RSA-4096 wherever we can, be ready to switch algorithm or rotate keys, no post-quantum yet**.
Keys that cannot be RSA-4096 stay as they are: Secure Enclave keys (P-256 only), most Windows TPM
keys, and passkeys (the authenticator picks). The rules are
[`docs/architecture/vault-crypto.md`](../architecture/vault-crypto.md). The
hybrid post-quantum formats (zk-v2, chat-v2) stay specified, readable and disabled by policy.

Every canopy-web public-key format names its algorithm (or its prefix fixes one), and
readers dispatch through one registry (`apps/common/crypto_registry.py`,
`frontend/src/vault/registry.ts`); `manage.py crypto_coverage` counts what is stored under each
algorithm, per vault, and what the policy (`CRYPTO_POLICY`) no longer allows.

The "HNDL" column is the post-quantum exposure; it ranks what to migrate first.

Paths are relative to each repo's root.

## How to read the table

- **HNDL** is "harvest now, decrypt later": someone records or copies ciphertext today and
  opens it once a large quantum computer breaks the public-key step.
  - **high**: confidential, long-lived data that only a classical public-key step protects, and
    that is stored or crosses a network.
  - **med**: the same, but short-lived, less sensitive, or inside the VPC.
  - **low**: symmetric crypto (AES-256, HMAC, SHA-2), or a signature / authentication step,
    which a future break cannot apply to the past.
- **Phase**: **now** (config, days), **weeks**, **Q1-Q2 2027** (the vault project),
  **2028-31** (signatures and certificates, following the standards deadlines).

## Top findings by exposure

1. **canopy-web vault public-key wraps** (P-256 ECDH-ES) protect every agent and workspace vault
   key, the `zks1` envelopes (OAuth refresh tokens, Gmail tokens, sealed AWS IAM keys, PATs,
   chat secrets) and sensitive conversations (`cc1`, `cf1`). Everything is stored. Target: RSA-4096
   (`rsa-oaep-4096`) for every recipient; a Secure Enclave / TPM machine holds an RSA key sealed by
   its hardware key. Readers, keys, writers and rotation campaigns built; migration Q1-Q2 2027.
2. **KMS P-256 keys** (canopy-web's connections recipient key, cloud runner ECDH keys) cannot be
   rotated in place. KMS has `RSA_4096` keys (`RSAES_OAEP_SHA_256`), so each gets a new RSA key and,
   for the connections key, every owner re-shares. Phase Q1-Q2 2027.

## Inventory

Columns: system · file · primitive and parameters · what it protects · at rest / in transit ·
HNDL · algorithm or version field · rotation path · migration target and phase.

### canopy-web

| system | file | primitive | protects | rest / transit | HNDL | alg/version field | rotation | target, phase |
|---|---|---|---|---|---|---|---|---|
| canopy-web | `apps/agents/credentials/zk.py`; `apps/common/ecdh_es.py`; `frontend/src/vault/zk.ts`; spec `docs/vault/zk-v1/zk_v1_reference.py` §3 | ECDH-ES P-256 + HKDF-SHA256 (salt epk‖Q) + AES-256-GCM | agent, workspace and runner vault keys (VK), via device and member wraps | rest (DB), and transit to clients | **high** | yes, `"alg":"ecdh-es"` | yes, rotate VK (`vault_engine.py`, `agentKeyOps.ts`, `workspaceVault.ts`) | `rsa-oaep-4096` wraps (zk-v3 §3) to everyone, then rotate every vault (`rotation_campaigns.py`). Readers, writers and rotation built; migration Q1-Q2 2027 |
| canopy-web | `zk.py`; zk-v1 §2 | AES-256-GCM under VK, AAD binds agent, name, kv | every `zk1` vault value | rest | low (inherits the VK wrap's exposure) | yes, `zk1:` prefix, kv | yes, with VK rotation | none; follows the wrap |
| canopy-web | `apps/workspace_apps/encrypted_records.py`; `frontend/src/workspaceApps/sealedCalls.ts` | the same `zk1` format under a numbered data key, itself a `zk1` value of the app's vault; AAD binds vault, collection, record and key number | records of an app's encrypted collections | rest and transit | low (inherits the VK wrap's exposure) | yes, `zk1:` prefix, `_dk` | yes, with the app's key change (every record resealed) | none; follows the wrap |
| canopy-web | `apps/agents/credentials/zk_seal.py`; zk-v1 §6 | `zks3`, an `alg` per recipient, when every machine among the readers can read it and one entry is RSA; else `zks1`: per-recipient ephemeral P-256 ECDH + HKDF-SHA256 (empty salt) + AES-256-GCM | pre-key (kv 0) values, a secret request answered without the vault key, a value minted for one machine (`agent_mints.py`), credential-change requests while filed (`credential_changes.py`), capability slot data (`capabilities/slot_data.py`) | rest and transit | **high** | `zks3` entry `alg`; `zks1` prefix only | convert into `zk1` (`/settings/vault-grants`), reseal; the plaintext must be reissued | `zks3` everywhere, then reissue secrets. Readers and writers built; migration Q1-Q2 2027 |
| canopy-web | `apps/agents/credentials/accounts.py` (`seal`, `reseal`); `zk_seal.seal_for_readers` | `zks3` per recipient (RSA-4096 to a machine with an approved RSA key or a person with one, `ecdh-es` otherwise); `zks1` while a reader's CLI cannot read zk-v3; a keeper re-seals by the same rule | delegated credentials (a person's GitHub, Google tokens) | rest and transit | **high** | `zks3` entry `alg`; `zks1` prefix | the person re-delegates; a keeper re-seals | `zks3` everywhere, then reissue at the provider. Writers built; migration Q1-Q2 2027 |
| canopy-web | `apps/agents/aws_sealed.py`; `apps/agents/models/aws.py`; `frontend/src/pages/AwsSealedKeysPage.tsx`; IAM users in connect-labs `infra/canopy-sealed-keys.yml` | `zks3` per recipient from the browser (`writers.sealTo`) to approvers' keys or an agent's machines; `zks1` while a machine's CLI cannot read zk-v3 | long-lived AWS IAM access keys for fenced roles | rest | **high** | `zks3` entry `alg`; `zks1` prefix | yes: new IAM access key, delete the old | **reissue** keys sealed before. Q1-Q2 2027 |
| canopy-web | `apps/agents/models/aws.py` (`sealed_session`); `frontend/src/aws/sealedSession.ts` | `zks3` per machine (RSA-4096 to a machine whose RSA key is endorsed v3), else `zks1` | STS session credentials (hours) | rest | low (expire) | `zks3` entry `alg` | expire | done |
| canopy-web | `apps/canopy_sessions/secrets.py`; `frontend/src/components/chat/ShareSecret.tsx` | `zks3` per key of the chat's machine (RSA-4096 to an approved RSA key), else `zks1` | chat secrets (stored 30 minutes; the secret itself may live longer) | rest and transit | **high** | `zks3` entry `alg`; `zks1` prefix | deleted after 30 minutes; the secret is reissued at its source | done |
| canopy-web | `apps/connections/models.py`; `apps/connections/wire.py`; spec `connections_v1_reference.py` §2 | one envelope for refresh, one for access, at kv 0: `zks3` when every recipient can take connections v3 (`docs/vault/connections-v3/`, `sharing.share`), else `zks1` | OAuth refresh and access tokens (Salesforce, Google) sealed to their owner | rest and transit | **high** | `zks3` entry `alg`; `zks1` prefix; plaintext `"v":1` | owner re-share; provider token rotation | `zks3` everywhere, then reissue refresh tokens. Readers and writers built; migration Q1-Q2 2027 |
| canopy-web | `apps/connections/server_key.py`; `deploy/aws/canopy-web-connections-key.cfn.yaml` | KMS `ECC_NIST_P256` `KEY_AGREEMENT`, `DeriveSharedSecret` | canopy-web as one more recipient of a connection, when the owner allows it | rest (envelopes) | **high** | statement names its thumbprint (`canopy_web`) | **no**: KMS cannot rotate asymmetric keys; a new key needs every owner to re-share | new KMS `RSA_4096` `ENCRYPT_DECRYPT` key (`RSAES_OAEP_SHA_256`) and `RSA_4096` `SIGN_VERIFY` key in the same stack, `server_key_rsa.py`, behind `CONNECTIONS_SERVER_RSA_KMS_KEY` / `CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY` (unset = v1 only); then every owner re-shares (`docs/runbooks/connections-rsa-keys.md`). Q1-Q2 2027 |
| canopy-web | `apps/connections/wire.py`; spec `connections_v1_reference.py` §4 | static-static P-256 ECDH → HKDF → HMAC-SHA256 | which writer wrote an envelope | rest | low (authentication) | domain string `v1` | with the device key | v3 replaces it with one `rsa-pss-4096` writer signature per write (`wire_v3.py`; connections v3 §4) |
| canopy-web | `apps/agents/credentials/zk_endorse.py`; zk-v1 §7; `frontend/src/vault/endorsements.ts` | v1: ECDSA P-256 (P1363); v3 (zk-v3 §7), for a reader's RSA key: `rsa-pss-4096`, or `es256` by someone with no RSA key | which recipient keys may read a vault | rest | low (signature) | v3 names both algs (`key_alg`, `sig_alg`); v1 **no** alg, message prefix `canopy-vault/v1/endorse` | re-endorse | v3 for every reader. Built; migration Q1-Q2 2027 |
| canopy-web | `apps/canopy_sessions/conversation_keys.py` (`envelope`, `seal_words`); `frontend/src/vault/sealedChat.ts` | new conversations: an RSA-4096 conversation key (made in the starter's browser, else by canopy-web, write-only) and `cc3` RSA-OAEP-SHA256 + HKDF + AES-256-GCM (chat-v3 §3); conversations keyed before: `cc1` ECDH-ES P-256, until rotated | words of sensitive conversations | rest | **high** for `cc1` rows; low once `cc3` to RSA | yes, `"alg"` in the envelope, `kid` for RSA | yes: `key_rotation.py` (a browser makes a new RSA key, re-seals the history as `cc3`, the old key is deleted) | rotate every P-256 conversation (coverage: `conversations.key_versions`, `messages`). Writers and rotation built; migration Q1-Q2 2027 |
| canopy-web | `conversation_keys.py` (`wrap_for`, `check_person_wrap`); `apps/canopy_sessions/models.py` (`SessionKeyWrap`, one per person and key version) | the conversation key's private half (P-256 scalar or RSA PKCS#8) wrapped to each person: `rsa-oaep-4096` to their RSA key once its binding verifies (chat-v3 §2), else ECDH-ES P-256 | access to the conversation key | rest | **high** for `ecdh-es` wraps | yes, `alg` | re-wrap with a rotation; a person's own copies follow their new keyset (`my-keys`) | `rsa-oaep-4096` for everyone with an RSA key (the downgrade guard, `CRYPTO_REFUSE_DOWNGRADE`). Writers built; migration Q1-Q2 2027 |
| canopy-web | `apps/canopy_sessions/private_attachments.py`; `frontend/src/vault/sealedFiles.ts` | to an RSA conversation key `cf3:` name, `cfb3` blob (chat-v3 §4, §5); to a P-256 key `cf1:` / `cfb1` ECDH-ES; AES-256-GCM, zero padding | files in sensitive conversations (S3) | rest | **high** for `cf1` | yes, `alg`, `kid` for RSA | yes: re-sealed with the conversation's key rotation (`key_rotation.reseal_attachment`) | `cf3`/`cfb3`. Writers and rotation built; migration Q1-Q2 2027 |
| canopy-web | `apps/passkeys/models.py`; zk-v1 §4, §4b, §4c; `apps/agents/credentials/zk.py` | seals of a person's P-256 scalar and, once v3 (`frontend/src/vault/keysetV3.ts`), their RSA-4096 PKCS#8: WebAuthn PRF → HKDF → AES-256-GCM; PBKDF2-SHA256 650k ⊕ HKDF(Secret Key); recovery code → HKDF | each person's vault private key | rest | low (symmetric) | yes, `alg` `prf` / `2skd` / `recovery` | re-seal | every seal v3, made at a person's next unlock; change keys by key succession. Built; migration Q1-Q2 2027 |
| canopy-web | `runner/ec2/ecdh-kms.cfn.yaml`; `runner/ec2/kms_broker.py`; `apps/harness/models/fleet.py` | one KMS `ECC_NIST_P256` key per cloud runner or fleet | the device key every VK wrap to a cloud runner is made to | rest | **high** (recipient of high rows) | JWK `crv` only | new KMS key, re-approve, re-grant | a KMS `RSA_4096` `ENCRYPT_DECRYPT` key per runner or fleet: the template's optional keys and the broker's `decrypt` are built (`docs/runbooks/runner-rsa-keys.md`); moving each runner is Q1-Q2 2027 |
| canopy-web | `runner/canopy_runner/canopy_runner/device_proof.py`; `runner/device-key/` | device keys: Secure Enclave, TPM, software PEM (DPAPI on Windows); P-256 for ECDH and ES256 | private half of machine recipients; DPoP proofs | rest (on the machine) | **high** for the ECDH half (recipient of high rows) | no | re-enroll and approve | Secure Enclave and TPM keys stay P-256; the canopy CLI gives every machine an RSA-4096 key beside its P-256 one, sealed by the hardware key where there is one. Built; migration Q1-Q2 2027 |
| canopy-web | `apps/harness/device_keys.py`; `apps/host_grants/client_identity.py`; `sdk/python/src/canopy_sdk/jose.py`, `keys.py` | DPoP (`ES256`), `private_key_jwt`, host assertions (`PS256`; EdDSA / ES256 for keys made before) via PyJWT | request authentication between canopy-web, runners and host sites | transit | low | yes, JWS `alg` + `kid` | JWKS rotation (`apps/embedding/jwks.py`) | hardware keys stay `ES256`; canopy-web's and the hosts' keys move to `PS256` (`docs/runbooks/jws-signing-keys.md`) |
| canopy-web | `packages/canopy_listen/canopy_listen/relaycrypto.py`; `frontend/src/listen/relayCrypto.ts` | static + ephemeral P-256 ECDH, HKDF-SHA256, AES-256-GCM | audio and transcripts between a phone and a laptop, through canopy-web's relay | transit | **high** (meeting audio; relay sees ciphertext and code-pairing public keys) | info `canopy-listen relay v1` | re-pair | RSA-4096 through the registry, after the vault. 2027 |
| canopy-web | `apps/common/encryption.py`; users: `apps/connections/models.py`, `temporary.py`, `apps/github_connect/github_app.py`, `apps/slack/models.py`, `apps/slack/commands.py`, `apps/host_grants/host_grants.py`, `apps/tokens/models.py` | Fernet (AES-128-CBC + HMAC-SHA256) via MultiFernet; key = SHA-256 of `FIELD_ENCRYPTION_KEY` | server-held tokens: OAuth client secrets, temporary connections, GitHub App user tokens, Slack bot tokens, host grant tokens | rest | low | Fernet version byte only | yes: `FIELD_ENCRYPTION_PREVIOUS_KEY` + `reencrypt_secrets` | optionally AES-256-GCM. 2028-31 |
| canopy-web | `apps/tokens/models.py`; `apps/common/token_hash.py` | `secrets.token_urlsafe(32)`, stored as SHA-256 | PATs and other bearer tokens | rest | low | no | revoke / rotate | fine |
| canopy-web | `apps/passkeys/services.py` | WebAuthn (py_webauthn), ES256 / EdDSA / RS256 per authenticator | sign-in and step-up | transit | low | COSE alg | re-register | follows authenticators. 2028-31 |
| canopy-web | `apps/slack/verify.py`; `apps/contacts/hcp_webhooks.py`; `apps/harness/drills.py`; `apps/agents/credentials/google_oauth.py` | HMAC-SHA256 webhooks; Django `signing` | webhook authenticity; OAuth state; drill tokens | transit | low | no | secret rotation | fine |
| canopy-web | `config/db_tls.py`; `deploy/aws/canopy-web.cfn.yaml` (`DB_SSLMODE`, `REDIS_URL`) | Postgres `sslmode=verify-full` against the bundled RDS CA; Redis over `rediss://` with AUTH | all DB traffic; cache and Channels | transit (VPC) | med | n/a | n/a | done |
| canopy-web | `Dockerfile` (`python:3.13-slim-trixie`, pinned by digest) | OpenSSL of the base image | outbound TLS | transit | med | n/a | rebuild | done |

### canopy (CLI, plugin; repo `dimagi-internal/canopy`)

| system | file | primitive | protects | rest / transit | HNDL | alg/version field | rotation | target, phase |
|---|---|---|---|---|---|---|---|---|
| canopy | `src/orchestrator/vault_zk.py`; `cred_resolve.py`; `vault_keeper.py` | client side of vault-key wraps (`rsa-oaep-4096`, `ecdh-es`) and sealed values (`zks3`, `zks1`), through its own copy of the registry | opening VK and sealed values on machines | rest (server) and transit | **high** for `ecdh-es` and `zks1` | `alg`; `zks1` prefix only | `canopy vault zk rotate` (`vault_zk_cli.py`) | RSA everywhere. Built; migration Q1-Q2 2027 |
| canopy | `src/orchestrator/device_key.py`; `device_key_kms.py`; `device_key_tpm.py` | device P-256 ECDH keys (Secure Enclave, TPM, KMS, broker, software PEM) and an RSA-4096 key beside each (software PEM, sealed by the hardware key, or KMS) | private halves of machine recipients | rest (machine) | **high** for the ECDH half (recipient of high rows) | `rsa_store` / `ecdh_store` | re-enroll | the RSA key. Built; migration Q1-Q2 2027 |
| canopy | `src/orchestrator/connections/wire.py` (v1), `wire_v3.py` (v3) | client of connection envelopes, writer MACs (v1) or `rsa-pss-4096` writer signatures (v3), and grant statements | OAuth refresh tokens on machines | rest and transit | **high** for v1 | statement `v` 1 or 3 | owner re-share | v3 (`docs/vault/connections-v3/`). Built; migration Q1-Q2 2027 |
| canopy | `src/orchestrator/secret_cli.py`; `aws_sealed.py` | opens chat secrets and sealed AWS keys (`zks3`, `zks1`) | secrets on machines | transit | **high** for `zks1` | as the value's format | per value | done |
| canopy | `src/orchestrator/device_key.py` | DPoP, header fixed to `ES256` | machine requests to canopy-web | transit | low | JWS `alg` | re-enroll | stays `ES256`: hardware keys hold nothing else |
| canopy | `src/orchestrator/vault_zk.py` | PRF / 2SKD / recovery seals (symmetric) | a person's keyset scalar on the CLI | rest | low | yes | re-seal | follows the browser's seals |
| canopy | `src/orchestrator/canopy_web.py` | plaintext 0600 bearer token files | canopy-web PATs | rest (laptop) | low (no crypto) | n/a | PAT rotation | hygiene: OS keychain or DPoP-bound tokens |

## Already fine

These need no change for post-quantum. Grover's algorithm at most halves symmetric security,
and hash and MAC strength is unaffected in practice.

- **AES-256-GCM**: vault values `zk1`, keyset seals, recovery wraps, messaging channel
  ciphertext, listen frames.
- **SHA-2 and HMAC-SHA256**: token hashes (`apps/tokens/models.py`), webhook signatures, Django signing,
  de-identification pseudonyms, connection writer MACs.
- **Random bearer tokens** from `secrets.token_urlsafe(32)`.
- **Fernet** (AES-128-CBC + HMAC-SHA256) everywhere it is used. AES-128 is still approved;
  moving to AES-256-GCM is optional and can follow key rotation (2028-31).
- **pyca `cryptography`** (canopy-web's `uv.lock`) ships ML-KEM-768
  and ML-KEM-1024 (`cryptography.hazmat.primitives.asymmetric.mlkem`) and ML-DSA, so the
  Python side of the migration needs no new dependency.
