# Cryptography inventory: canopy-web, connect-labs, ace-web, canopy

As of December 2026, from `origin/main` of each repo (canopy-web `43db9e9`, connect-labs `6c2ad0b`,
ace-web `4683448`, canopy `cc05a3c`). Built for the post-quantum (PQ) migration, then re-targeted by
the crypto-agility decision of 10 December 2026: **no Ed25519 / X25519, no NIST P-256 / P-384 /
P-521, RSA-4096 wherever we can, be ready to switch algorithm or rotate keys, no post-quantum yet**.
Keys that cannot be RSA-4096 stay as they are: Secure Enclave keys (P-256 only), most Windows TPM
keys, and passkeys (the authenticator picks). The canopy-web and canopy rows' targets below follow
that decision; the rules are [`docs/architecture/vault-crypto.md`](../architecture/vault-crypto.md). The
hybrid post-quantum formats (zk-v2, chat-v2) stay specified, readable and disabled by policy.

Every canopy-web public-key format now names its algorithm (or has one fixed by its prefix), and
readers dispatch through one registry (`apps/common/crypto_registry.py`,
`frontend/src/vault/registry.ts`); `manage.py crypto_coverage` counts what is stored under each
algorithm, per vault, and what the policy (`CRYPTO_POLICY`) no longer allows.

The "HNDL" column is the post-quantum exposure the inventory was built to rate; it still ranks what
to migrate first.

Paths are relative to each repo's root. Line numbers drift; search for the symbol if one is off.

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
   (`rsa-oaep-4096`) for every recipient that can hold it, P-256 only for Secure Enclave / TPM
   machines. Readers built; keys, writers and rotation Q1-Q2 2027.
2. **connect-labs `sealed_output`** (X25519) prints sealed prod command output into the
   GitHub Actions log of a **public** repo. Anyone can harvest it. Two demo seed scripts do the
   same with RSA-2048. Phase weeks.
3. **TLS at the shared labs ALB** is classical for labs, ace-web and canopy-web. It carries
   PHI pages, session cookies, uploaded OAuth blobs, and the PersonalID channel keys sent to
   workers' phones. Phase now (a policy change).
4. **connect-labs messaging channel keys** (AES-256) are sent to phones over that classical TLS
   and never rotate. One broken handshake opens a worker's whole channel history. Phase weeks
   (needs the mobile app, see the connect-labs issue).
5. **KMS P-256 keys** (canopy-web's connections recipient key, cloud runner ECDH keys) cannot be
   rotated in place. KMS has `RSA_4096` keys (`RSAES_OAEP_SHA_256`), so each gets a new RSA key and,
   for the connections key, every owner re-shares. Phase Q1-Q2 2027.

## Inventory

Columns: system · file:line · primitive and parameters · what it protects · at rest / in transit ·
HNDL · algorithm or version field · rotation path · migration target and phase.

### canopy-web

| system | file:line | primitive | protects | rest / transit | HNDL | alg/version field | rotation | target, phase |
|---|---|---|---|---|---|---|---|---|
| canopy-web | `apps/agents/credentials/zk.py:106-109`; `apps/common/ecdh_es.py`; `frontend/src/vault/zk.ts:332-349`; spec `docs/vault/zk-v1/zk_v1_reference.py` §3 | ECDH-ES P-256 + HKDF-SHA256 (salt epk‖Q) + AES-256-GCM | agent, workspace and runner vault keys (VK), via device and member wraps | rest (DB), and transit to clients | **high** | yes, `"alg":"ecdh-es"` | yes, rotate VK (`vault_engine.py:347`, `agentKeyOps.ts:141`, `workspaceVault.ts:99`) | `rsa-oaep-4096` wraps (zk-v3 §3); `ecdh-es` only to Secure Enclave / TPM machines; then rotate every vault. Readers built; writers and rotation Q1-Q2 2027 |
| canopy-web | `zk.py:94`; zk-v1 §2 | AES-256-GCM under VK, AAD binds agent, name, kv | every `zk1` vault value | rest | low (inherits the VK wrap's exposure) | yes, `zk1:` prefix, kv | yes, with VK rotation | none; follows the wrap |
| canopy-web | `apps/workspace_apps/encrypted_records.py`; `frontend/src/workspaceApps/sealedCalls.ts` | the same `zk1` format under a numbered data key, itself a `zk1` value of the app's vault; AAD binds vault, collection, record and key number | records of an app's encrypted collections | rest and transit | low (inherits the VK wrap's exposure) | yes, `zk1:` prefix, `_dk` | yes, with the app's key change (every record resealed) | none; follows the wrap |
| canopy-web | `apps/agents/credentials/zk_seal.py:59-110`; zk-v1 §6 | `zks1`: per-recipient ephemeral P-256 ECDH + HKDF-SHA256 (empty salt) + AES-256-GCM | pre-key (kv 0) values, a secret request answered without the vault key, a value minted for one machine (`agent_mints.py`), credential-change requests while filed (`credential_changes.py`), capability slot data (`capabilities/slot_data.py`) | rest and transit | **high** | prefix only; JSON `{"kv","r"}` has no `alg` | convert into `zk1` (`/settings/vault-grants`), reseal; the plaintext must be reissued | `zks3:` (an `alg` per recipient entry), then reissue secrets. Readers built; Q1-Q2 2027 |
| canopy-web | `apps/agents/credentials/accounts.py` (`seal`, `reseal`); `zk_seal.seal_for_readers` | `zks3` per recipient (RSA-4096 to a machine with an approved RSA key or a person with one, `ecdh-es` otherwise); `zks1` while a reader's CLI cannot read zk-v3, and as a keeper re-seals it | delegated credentials (a person's GitHub, Google tokens) | rest and transit | **high** | `zks3` entry `alg`; `zks1` prefix | the person re-delegates; a keeper re-seals | keepers write `zks3` (CLI), then reissue at the provider. Q1-Q2 2027 |
| canopy-web | `apps/agents/aws_sealed.py`; `apps/agents/models/aws.py:77`; `frontend/src/pages/AwsSealedKeysPage.tsx`; IAM users in connect-labs `infra/canopy-sealed-keys.yml` | `zks3` per recipient from the browser (`writers.sealTo`) to approvers' keys or an agent's machines; `zks1` while a machine's CLI cannot read zk-v3 | long-lived AWS IAM access keys for fenced roles | rest | **high** | `zks3` entry `alg`; `zks1` prefix | yes: new IAM access key, delete the old | **reissue** keys sealed before. Q1-Q2 2027 |
| canopy-web | `apps/agents/models/aws.py:59` (`sealed_session`); `frontend/src/aws/sealedSession.ts` | `zks3` per machine (RSA-4096 to a machine whose RSA key is endorsed v3), else `zks1` | STS session credentials (hours) | rest | low (expire) | `zks3` entry `alg` | expire | done |
| canopy-web | `apps/canopy_sessions/secrets.py`; `frontend/src/components/chat/ShareSecret.tsx` | `zks3` per key of the chat's machine (RSA-4096 to an approved RSA key), else `zks1` | chat secrets (stored 30 minutes; the secret itself may live longer) | rest and transit | **high** | `zks3` entry `alg`; `zks1` prefix | deleted after 30 minutes; the secret is reissued at its source | done |
| canopy-web | `apps/connections/models.py:154,157`; `apps/connections/wire.py`; spec `connections_v1_reference.py` §2 | `zks1` at kv 0, one envelope for refresh, one for access | OAuth refresh and access tokens (Salesforce, Google) sealed to their owner | rest and transit | **high** | `zks1` prefix; plaintext `"v":1` | owner re-share; provider token rotation | `zks3` (connections v3, `docs/vault/connections-v3/`; canopy-web reads it, the browser writer is next), then reissue refresh tokens. Q1-Q2 2027 |
| canopy-web | `apps/connections/server_key.py:27,132`; `deploy/aws/canopy-web-connections-key.cfn.yaml:24-25` | KMS `ECC_NIST_P256` `KEY_AGREEMENT`, `DeriveSharedSecret` | canopy-web as one more recipient of a connection, when the owner allows it | rest (envelopes) | **high** | statement names its thumbprint (`canopy_web`) | **no**: KMS cannot rotate asymmetric keys; a new key needs every owner to re-share | new KMS `RSA_4096` `ENCRYPT_DECRYPT` key (`RSAES_OAEP_SHA_256`) and `RSA_4096` `SIGN_VERIFY` key in the same stack, `server_key_rsa.py`, behind `CONNECTIONS_SERVER_RSA_KMS_KEY` / `CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY` (unset = v1 only); then every owner re-shares (`docs/runbooks/connections-rsa-keys.md`). Q1-Q2 2027 |
| canopy-web | `apps/connections/wire.py:205`; spec `connections_v1_reference.py` §4 | static-static P-256 ECDH → HKDF → HMAC-SHA256 | which writer wrote an envelope | rest | low (authentication) | domain string `v1` | with the device key | v3 replaces it with one `rsa-pss-4096` writer signature per write (`wire_v3.py`; connections v3 §4) |
| canopy-web | `apps/agents/credentials/zk_endorse.py:33`; zk-v1 §7; `frontend/src/vault/endorsements.ts` | ECDSA P-256 (P1363) | which recipient keys may read a vault | rest | low (signature) | **no** alg; message prefix `canopy-vault/v1/endorse` | re-endorse | endorsement v3 (zk-v3 §7): `rsa-pss-4096` by people, `es256` for hardware keys; names both algs. Readers built; stored with the keys, Q1-Q2 2027 |
| canopy-web | `apps/canopy_sessions/conversation_keys.py` (`envelope`, `seal_words`); `frontend/src/vault/sealedChat.ts` | new conversations: an RSA-4096 conversation key (made in the starter's browser, else by canopy-web, write-only) and `cc3` RSA-OAEP-SHA256 + HKDF + AES-256-GCM (chat-v3 §3); conversations keyed before: `cc1` ECDH-ES P-256, until rotated | words of sensitive conversations | rest | **high** for `cc1` rows; low once `cc3` to RSA | yes, `"alg"` in the envelope, `kid` for RSA | yes: `key_rotation.py` (a browser makes a new RSA key, re-seals the history as `cc3`, the old key is deleted) | rotate every P-256 conversation (coverage: `conversations.key_versions`, `messages`). Writers and rotation built; migration Q1-Q2 2027 |
| canopy-web | `conversation_keys.py` (`wrap_for`, `check_person_wrap`); `apps/canopy_sessions/models.py` (`SessionKeyWrap`, one per person and key version) | the conversation key's private half (P-256 scalar or RSA PKCS#8) wrapped to each person: `rsa-oaep-4096` to their RSA key once its binding verifies (chat-v3 §2), else ECDH-ES P-256 | access to the conversation key | rest | **high** for `ecdh-es` wraps | yes, `alg` | re-wrap with a rotation; a person's own copies follow their new keyset (`my-keys`) | `rsa-oaep-4096` for everyone with an RSA key (the downgrade guard, `CRYPTO_REFUSE_DOWNGRADE`). Writers built; migration Q1-Q2 2027 |
| canopy-web | `apps/canopy_sessions/private_attachments.py`; `frontend/src/vault/sealedFiles.ts` | to an RSA conversation key `cf3:` name, `cfb3` blob (chat-v3 §4, §5); to a P-256 key `cf1:` / `cfb1` ECDH-ES; AES-256-GCM, zero padding | files in sensitive conversations (S3) | rest | **high** for `cf1` | yes, `alg`, `kid` for RSA | yes: re-sealed with the conversation's key rotation (`key_rotation.reseal_attachment`) | `cf3`/`cfb3`. Writers and rotation built; migration Q1-Q2 2027 |
| canopy-web | `apps/passkeys/models.py:51-69`; zk-v1 §4, §4b, §4c; `apps/agents/credentials/zk.py:133-155` | seals of a person's P-256 scalar: WebAuthn PRF → HKDF → AES-256-GCM; PBKDF2-SHA256 650k ⊕ HKDF(Secret Key); recovery code → HKDF | each person's vault private key | rest | low (symmetric) | yes, `alg` `prf` / `2skd` / `recovery` | re-seal | seal the person's RSA-4096 PKCS#8 instead of a P-256 scalar (a longer seal); change keys by key succession. Q1-Q2 2027 |
| canopy-web | `runner/ec2/ecdh-kms.cfn.yaml:58,117,173`; `runner/ec2/kms_broker.py:200`; `apps/harness/models/fleet.py:95` | one KMS `ECC_NIST_P256` key per cloud runner or fleet | the device key every VK wrap to a cloud runner is made to | rest | **high** (recipient of high rows) | JWK `crv` only | new KMS key, re-approve, re-grant | a KMS `RSA_4096` `ENCRYPT_DECRYPT` key per runner or fleet, broker `decrypt` op. Q1-Q2 2027 |
| canopy-web | `runner/canopy_runner/canopy_runner/device_proof.py`; `runner/device-key/` | device keys: Secure Enclave, TPM, software PEM (DPAPI on Windows); P-256 for ECDH and ES256 | private half of machine recipients; DPoP proofs | rest (on the machine) | **high** for the ECDH half (recipient of high rows) | no | re-enroll and approve | Secure Enclave and TPM keys stay P-256 (`ecdh-es`); software keys move to RSA-4096. Q1-Q2 2027 |
| canopy-web | `apps/harness/device_keys.py:33`; `apps/host_grants/client_identity.py`; `sdk/python/src/canopy_sdk/jose.py`, `keys.py` | DPoP (`ES256`), `private_key_jwt`, host assertions (EdDSA / ES256) via PyJWT | request authentication between canopy-web, runners and host sites | transit | low | yes, JWS `alg` + `kid` | JWKS rotation (`apps/embedding/jwks.py`) | hardware keys stay `ES256`; software keys `PS256` when the SDK supports it. 2028-31 |
| canopy-web | `packages/canopy_listen/canopy_listen/relaycrypto.py:8,37-45`; `frontend/src/listen/relayCrypto.ts` | static + ephemeral P-256 ECDH, HKDF-SHA256, AES-256-GCM | audio and transcripts between a phone and a laptop, through canopy-web's relay | transit | **high** (meeting audio; relay sees ciphertext and code-pairing public keys) | info `canopy-listen relay v1` | re-pair | RSA-4096 through the registry, after the vault. 2027 |
| canopy-web | `apps/common/encryption.py`; users: `apps/connections/models.py:88`, `temporary.py:166`, `apps/github_connect/github_app.py:301`, `apps/slack/models.py:93`, `apps/slack/commands.py:113`, `apps/host_grants/host_grants.py:239`, `apps/tokens/models.py:877` | Fernet (AES-128-CBC + HMAC-SHA256) via MultiFernet; key = SHA-256 of `FIELD_ENCRYPTION_KEY` | server-held tokens: OAuth client secrets, temporary connections, GitHub App user tokens, Slack bot tokens, host grant tokens | rest | low | Fernet version byte only | yes: `FIELD_ENCRYPTION_PREVIOUS_KEY` + `reencrypt_secrets` | optionally AES-256-GCM. 2028-31 |
| canopy-web | `apps/tokens/models.py:46,124`; `apps/common/token_hash.py` | `secrets.token_urlsafe(32)`, stored as SHA-256 | PATs and other bearer tokens | rest | low | no | revoke / rotate | fine |
| canopy-web | `apps/passkeys/services.py` | WebAuthn (py_webauthn), ES256 / EdDSA / RS256 per authenticator | sign-in and step-up | transit | low | COSE alg | re-register | follows authenticators. 2028-31 |
| canopy-web | `apps/slack/verify.py:31`; `apps/contacts/hcp_webhooks.py:63`; `apps/harness/drills.py:107`; `apps/agents/credentials/google_oauth.py:180` | HMAC-SHA256 webhooks; Django `signing` | webhook authenticity; OAuth state; drill tokens | transit | low | no | secret rotation | fine |
| canopy-web | `config/settings/connectlabs.py:80-91`; `deploy/aws/canopy-web.cfn.yaml:566-567` | DB and Redis URLs from Secrets Manager; no `sslmode` or `rediss://` set in code | all DB traffic; cache and Channels | transit (VPC) | med | n/a | n/a | `sslmode=verify-full`, `rediss://`. now |
| canopy-web | `Dockerfile:59` (`python:3.13-slim`, floating tag) | OpenSSL of the base image | outbound TLS | transit | med | n/a | rebuild | pin a Debian release with OpenSSL ≥ 3.5 (trixie) by digest. weeks |

### connect-labs (repo is **public**)

| system | file:line | primitive | protects | rest / transit | HNDL | alg/version field | rotation | target, phase |
|---|---|---|---|---|---|---|---|---|
| connect-labs | `connect_labs/utils/sealed_output.py:9-14,28-33,51-68`; `labs/management/commands/run_sealed.py:49-66`; `.github/workflows/run-labs-command.yml:15-18,234-238` | X25519 ephemeral ECDH + HKDF-SHA256 + ChaCha20-Poly1305 over zlib | stdout/stderr of `manage.py` commands run on prod (audit rows, usernames, visit values) | transit, then kept ~90 days in a **public** Actions log | **high** (world-readable ciphertext) | yes, version byte `0x01` | new recipient key per run; published ciphertext cannot be recalled | v2 = X25519 + ML-KEM-768 in the same envelope; or stop printing envelopes to a public log. weeks |
| connect-labs | `connect_labs/mcp/agent_requests.py:9-17`; `mcp/models.py:477-519` | same envelope | 1-hour MCP tokens sealed to an agent | rest and transit | low (expire) | version byte | per request | follows v2 |
| connect-labs | `.claude/skills/labs-token-setup/request_agent_token.py:11,168-187` | X25519 private key in a 0600 state file | the recipient key above | rest (laptop) | — | — | — | keep in memory as `sealed_output.py:10-12` says (hygiene) |
| connect-labs | `scripts/walkthroughs/supply-sophie-rutf/seed.py:183-191,271-276,350-353`; `supply-sophie-unanswered-round/seed.py:77-83,133` | RSA-2048 OAEP-SHA256 | demo user's Django session key, printed into the public Actions log | transit / public log | med (hours-long session; public ciphertext) | no | new key per run | switch to `sealed_output`. weeks |
| connect-labs | `connect_labs/messaging/crypto.py:21-72`; key `Address.key` (`messaging/models.py:67`); served by `messaging/personalid_views.py:98-127` | AES-256-GCM, 12-byte nonce, no AAD; one 32-byte key per PersonalID channel | messages and attachments between labs and a worker's phone, relayed through PersonalID | transit (ciphertext via connect-id); key served to the phone over TLS | AES: low. **Key delivery over classical TLS: high** | no key id in the wire format | **no**; the phone never refetches a key it has | see the connect-labs channel-key issue. weeks (needs mobile) |
| connect-labs | `connect_labs/connect_web/messaging.py:382-399`; `connect_web/models.py:255` | same channel format, labs acting as the worker's client | channel keys fetched from other message servers | rest (Fernet) and transit | as above | no | refetch with `force` | follows the issue |
| connect-labs | `connect_labs/utils/encrypted_fields.py:20-93`; `config/settings/base.py:115-119` | Fernet via MultiFernet; `fernet1:` prefix | OAuth tokens (Connect, HQ, OCS), PersonalID secrets, channel keys, message text, customer DB passwords | rest | low | yes, `fernet1:` | yes, `rotate_encrypted_values` | optional AES-256-GCM via a new prefix. 2028-31 |
| connect-labs | ALB `labs-jj-alb` (not in repo: `infra/README.md:21-23`); `Dockerfile:10-11` (`python:3.13-slim-bookworm`) | classical TLS at the ALB; OpenSSL 3.0 (bookworm) for outbound | all browser and API traffic (PHI), channel-key delivery, outbound calls to Connect / HQ / OCS / canopy | transit | **high** | n/a | ALB policy; image rebuild | ALB `ELBSecurityPolicy-TLS13-1-2-Res-PQ-2025-09`: now. trixie base (OpenSSL 3.5): Q1-Q2 2027 |
| connect-labs | `config/settings/base.py:80-100`; `infra/labs-audit-analytics.yml:30-31` | libpq TLS without CA verification | all DB traffic | transit (VPC) | med | n/a | secret URL | `sslmode=verify-full` + RDS CA bundle. now |
| connect-labs | `deploy/task-definitions/web.json:47,127`; `worker.json:53,77`; `infra/labs-formplayer.yml:101,345` | **none**: `redis://`, no AUTH | cache, Celery broker and results, formplayer state | transit (VPC) | med (plaintext today) | n/a | n/a | `rediss://` + in-transit encryption + AUTH. now |
| connect-labs | `config/settings/base.py:898-908`; `connect_web/canopy_lease.py:150-165`; `embed/keys.py` | Ed25519 / ES256 / RS256 JWS | assertions to canopy, embed client tokens | transit | low | JWS `alg`, `kid` | JWKS | ML-DSA. 2028-31 |
| connect-labs | `messaging/personalid_views.py:54-68`; `connect_web/formplayer.py:142-160`; `labs/deid/transforms.py:62-83` | HMAC-SHA256 | webhook authenticity, formplayer request signing, de-identification pseudonyms | transit / rest | low | formplayer `v2` prefix | secret rotation | fine |
| connect-labs | `config/settings/base.py:233-238`; `mcp/models.py:19-27` | Argon2 passwords; `token_urlsafe(32)` stored as SHA-256 | passwords, PATs | rest | low | hash prefix | upgrade on login; revoke | fine |

### ace-web

| system | file:line | primitive | protects | rest / transit | HNDL | alg/version field | rotation | target, phase |
|---|---|---|---|---|---|---|---|---|
| ace-web | `apps/service_accounts/encryption.py:14-27`; `models.py:21,43,48` | Fernet; key = `b64url(SHA256(SECRET_KEY))`, no separation | `ServiceAccount.credential_encrypted`: Google service-account JSON (RSA private keys) and API keys | rest | low (symmetric) | no key id | **no**: no MultiFernet, no re-encrypt command; rotating `SECRET_KEY` breaks every row | dedicated key, key id, re-encrypt command. weeks |
| ace-web | `apps/common/models.py:3,37`; `config/settings/base.py:16-23`; `production.py:5-9` | django-cryptography Fernet. Key = PBKDF2-SHA256(**SECRET_KEY**, salt `django-cryptography`, 30k), because the library reads `CRYPTOGRAPHY_KEY` and the repo sets only `FIELD_ENCRYPTION_KEY` | `UserCredential.blob_encrypted`: each user's Claude CLI OAuth blob | rest | low | no | **no** | set `CRYPTOGRAPHY_KEY`, re-encrypt existing rows. now |
| ace-web | `config/settings/base.py:366-379`; `config/canopy_host.py:18-54`; `apps/canopy/grant.py:170-180` | Ed25519 JWS (canopy SDK); DPoP / `private_key_jwt` verification | assertions to canopy; delegated MCP access | transit | low | JWS `alg`, `kid` | `CANOPY_RETIRED_PUBLIC_KEYS` | ML-DSA via the SDK. 2028-31 |
| ace-web | `apps/auth/google_oauth.py:19-138` | Google ID tokens (RS256), PKCE S256 | sign-in | transit | low | JWT `alg` | Google | vendor. 2028-31 |
| ace-web | `config/settings/base.py:195-200`; `apps/auth/models.py:66,77` | Argon2 (PBKDF2-SHA1 still accepted); PATs stored as SHA-256 | passwords, PATs | rest | low | hash prefix | upgrade on login | drop PBKDF2SHA1. Q1-Q2 2027 |
| ace-web | `config/settings/production.py:38-60`; `base.py:112-121` | no `sslmode`; `redis://` | DB traffic; Channels and cache | transit (VPC) | med | n/a | n/a | `sslmode=verify-full`, `rediss://`. now |
| ace-web | shared labs ALB; `Dockerfile:2` (`python:3.12-slim`), `Dockerfile.frontend:4,21` | classical TLS; floating base tags | all user traffic, including uploaded OAuth blobs | transit | **high** | n/a | ALB policy | ALB PQ policy: now. Pin base images by digest: weeks |

### canopy (CLI, plugin; repo `dimagi-internal/canopy`)

| system | file:line | primitive | protects | rest / transit | HNDL | alg/version field | rotation | target, phase |
|---|---|---|---|---|---|---|---|---|
| canopy | `src/orchestrator/vault_zk.py:195-233` (alg check `:213`); `cred_resolve.py:287-311` | client side of ECDH-ES P-256 wraps and `zks1` (`:395-492`); P-256 hard-coded at `:116,201,435` | opening VK and sealed values on machines | rest (server) and transit | **high** | `ecdh-es`; `zks1` prefix only | `canopy vault zk rotate` (`vault_zk_cli.py:977`) | accept and write the hybrid formats. Q1-Q2 2027 |
| canopy | `src/orchestrator/device_key.py:33-46,600-697,712-877`; `device_key_kms.py:37,150`; `device_key_tpm.py:12-27` | device ECDH keys: Secure Enclave, TPM, KMS, broker, software PEM; curve checks hard-coded | private halves of machine recipients | rest (machine) | **high** (recipient of high rows) | no | re-enroll | `decapsulate` beside `derive`; ML-KEM seed per store. Q1-Q2 2027 (hardware-backed ML-KEM later) |
| canopy | `src/orchestrator/connections/wire.py:136,179,207-251,416-427` | client of connection envelopes, writer MACs, grant statements (ECDSA P-256) | OAuth refresh tokens on machines | rest and transit | **high** | statement `v`=1, plaintext `v`=1 | owner re-share | `zks3`, statement v3, writer signatures (`docs/vault/connections-v3/`). Q1-Q2 2027 |
| canopy | `src/orchestrator/secret_cli.py:133-160`; `aws_sealed.py:1-13` | opens `zks1` chat secrets and sealed AWS keys | secrets on machines | transit | **high** | as `zks1` | per value | `zks2`. Q1-Q2 2027 |
| canopy | `src/orchestrator/device_key.py:914-950` | DPoP, header fixed to `ES256` (`:944`) | machine requests to canopy-web | transit | low | JWS `alg` | re-enroll | ML-DSA when hardware allows. 2028-31 |
| canopy | `src/orchestrator/vault_zk.py:248-391` | PRF / 2SKD / recovery seals (symmetric) | a person's keyset scalar on the CLI | rest | low | yes | re-seal | also carry the ML-KEM seed. Q1-Q2 2027 |
| canopy | `src/orchestrator/canopy_web.py:21` | plaintext 0600 bearer token files | canopy-web PATs | rest (laptop) | low (no crypto) | n/a | PAT rotation | hygiene: OS keychain or DPoP-bound tokens |

## Already fine

These need no change for post-quantum. Grover's algorithm at most halves symmetric security,
and hash and MAC strength is unaffected in practice.

- **AES-256-GCM**: vault values `zk1`, keyset seals, recovery wraps, messaging channel
  ciphertext, listen frames.
- **SHA-2 and HMAC-SHA256**: token hashes (canopy-web `apps/tokens/models.py:46`, connect-labs
  `mcp/models.py:19-27`, ace-web `apps/auth/models.py:66`), webhook signatures, Django signing,
  de-identification pseudonyms, connection writer MACs.
- **Argon2** first in `PASSWORD_HASHERS` (connect-labs `base.py:233`, ace-web `base.py:195`).
- **Random bearer tokens** from `secrets.token_urlsafe(32)`.
- **Fernet** (AES-128-CBC + HMAC-SHA256) everywhere it is used. AES-128 is still approved;
  moving to AES-256-GCM is optional and can follow key rotation (2028-31).
- **pyca `cryptography` 50.0.1** (canopy-web and connect-labs lock files) already ships ML-KEM-768
  and ML-KEM-1024 (`cryptography.hazmat.primitives.asymmetric.mlkem`) and ML-DSA, so the
  Python side of the migration needs no new dependency.

## Non-PQ hygiene findings

Found while building this. None is quantum-related; several are more urgent than the PQ work.

| Finding | Where | Fix |
|---|---|---|
| Redis without TLS (and, in labs, without AUTH) on the shared ElastiCache | connect-labs `deploy/task-definitions/web.json:47,127`, `worker.json:53,77`; ace-web `config/settings/base.py:112`; canopy-web takes `REDIS_URL` from Secrets Manager (`deploy/aws/canopy-web.cfn.yaml:567`) and sets no TLS in code | ElastiCache in-transit encryption, `rediss://`, AUTH |
| No `sslmode=verify-full` on RDS; no RDS CA bundle in any repo | connect-labs `config/settings/base.py:80-100`; ace-web `config/settings/production.py:38-60`; canopy-web `config/settings/connectlabs.py:80`, `config/db_pool.py` | add `sslmode=verify-full` + the RDS CA bundle (or put it in each `DATABASE_URL` and check) |
| ace-web: two encrypted columns are keyed by `SECRET_KEY` | `apps/service_accounts/encryption.py:16` (SHA-256 of it); `apps/common/models.py:37` (django-cryptography falls back to PBKDF2 of it, because `CRYPTOGRAPHY_KEY` is unset and `FIELD_ENCRYPTION_KEY` is never read) | set `CRYPTOGRAPHY_KEY`; give service accounts a dedicated, versioned key; add re-encrypt commands. Until then `SECRET_KEY` cannot be rotated |
| connect-labs is public; prod output and a demo session key are printed (sealed) into its Actions logs | `.github/workflows/run-labs-command.yml`; walkthrough `seed.py` scripts | keep envelopes out of public logs, or make the repo private |
| The `sealed_output` recipient private key is written to disk | connect-labs `.claude/skills/labs-token-setup/request_agent_token.py:168-187` | keep it in memory |
| No `SECRET_KEY_FALLBACKS` in connect-labs or ace-web | settings | add, so `SECRET_KEY` can rotate |
| Floating base-image tags; connect-labs on bookworm (OpenSSL 3.0, no PQ TLS) | connect-labs `Dockerfile:10-11`; ace-web `Dockerfile:2`; canopy-web `Dockerfile:59` | pin by digest; move to trixie (OpenSSL 3.5) |
| ALB TLS policy is not in any repo | `labs-jj-alb` | bring the listener into CloudFormation with the PQ policy |

## Corrections to the earlier analysis

The first pass (December 2026, before this inventory) said, and this inventory corrects:

- **"`zks1` and vault endorsements carry no algorithm field."** Correct. But **`cc1` and the
  private-attachment formats (`cf1`, `cfb1`) do carry `"alg": "ecdh-es"`**. Private
  attachments were not listed as their own format.
- **Missed exposures:** the listen relay (P-256 end-to-end audio and transcripts through
  canopy-web, high in transit); the cloud runners' and fleets' KMS P-256 ECDH keys (same KMS
  limit as the connections key); and two connect-labs demo seed scripts that print RSA-2048
  sealed session keys into the public Actions log.
- **"connect-labs `sealed_output` puts prod command output into Actions logs."** Only when the
  workflow is given a recipient, and then only the ciphertext. Without one, plaintext stays in
  CloudWatch (731-day retention). The high rating stands because the repo is public.
- **"ace-web's service-account key is SHA256(SECRET_KEY) and can't be rotated."** True, and
  it understates the problem: the user-credential column (`UserCredential.blob_encrypted`) is
  also keyed from `SECRET_KEY` despite the `ACE_FIELD_ENCRYPTION_KEY` setting and its
  production check, which protect nothing.
- **"Django connects to RDS without `sslmode=verify-full`."** True for connect-labs (its own
  infra file says verification is skipped) and for ace-web and canopy-web in code. Whether a
  `DATABASE_URL` secret carries `sslmode` could not be checked without AWS access.
- **Channel keys "never rotate".** True, and rotation cannot be done server-side alone: the
  CommCare app keeps a channel key forever once it has one. See the connect-labs issue.
- **Python ML-KEM support**: the earlier plan assumed a new library would be needed. pyca
  `cryptography` 50.0.1, already pinned, has ML-KEM.
