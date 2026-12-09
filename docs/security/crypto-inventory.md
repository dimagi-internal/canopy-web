# Cryptography inventory: canopy-web, connect-labs, ace-web, canopy

As of 2026-12-09, from `origin/main` of each repo (canopy-web `43db9e9`, connect-labs `6c2ad0b`,
ace-web `4683448`, canopy `cc05a3c`). Built for the post-quantum (PQ) migration. The design
for the biggest item is [`docs/design/pq-hybrid-vault-wraps.md`](../design/pq-hybrid-vault-wraps.md).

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
   chat secrets) and sensitive conversations (`cc1`, `cf1`). Everything is stored. Phase Q1-Q2 2027.
2. **connect-labs `sealed_output`** (X25519) prints sealed prod command output into the
   GitHub Actions log of a **public** repo. Anyone can harvest it. Two demo seed scripts do the
   same with RSA-2048. Phase weeks.
3. **TLS at the shared labs ALB** is classical for labs, ace-web and canopy-web. It carries
   PHI pages, session cookies, uploaded OAuth blobs, and the PersonalID channel keys sent to
   workers' phones. Phase now (a policy change).
4. **connect-labs messaging channel keys** (AES-256) are sent to phones over that classical TLS
   and never rotate. One broken handshake opens a worker's whole channel history. Phase weeks
   (needs the mobile app, see the connect-labs issue).
5. **KMS P-256 keys** (canopy-web's connections recipient key, cloud runner ECDH keys) have no
   ML-KEM counterpart in KMS and cannot be rotated in place. Phase Q1-Q2 2027.

## Inventory

Columns: system · file:line · primitive and parameters · what it protects · at rest / in transit ·
HNDL · algorithm or version field · rotation path · migration target and phase.

### canopy-web

| system | file:line | primitive | protects | rest / transit | HNDL | alg/version field | rotation | target, phase |
|---|---|---|---|---|---|---|---|---|
| canopy-web | `apps/agents/credentials/zk.py:106-109`; `apps/common/ecdh_es.py`; `frontend/src/vault/zk.ts:332-349`; spec `docs/vault/zk-v1/zk_v1_reference.py` §3 | ECDH-ES P-256 + HKDF-SHA256 (salt epk‖Q) + AES-256-GCM | agent, workspace and runner vault keys (VK), via device and member wraps | rest (DB), and transit to clients | **high** | yes, `"alg":"ecdh-es"` | yes, rotate VK (`vault_engine.py:347`, `agentKeyOps.ts:141`, `workspaceVault.ts:99`) | hybrid `ecdh-es+mlkem1024` wraps, then rotate every vault. Q1-Q2 2027 |
| canopy-web | `zk.py:94`; zk-v1 §2 | AES-256-GCM under VK, AAD binds agent, name, kv | every `zk1` vault value | rest | low (inherits the VK wrap's exposure) | yes, `zk1:` prefix, kv | yes, with VK rotation | none; follows the wrap |
| canopy-web | `apps/agents/credentials/zk_seal.py:59-110`; zk-v1 §6 | `zks1`: per-recipient ephemeral P-256 ECDH + HKDF-SHA256 (empty salt) + AES-256-GCM | server-minted and pre-key values: Gmail `gog-token`, rotated `canopy-pat` (`pat_rotation.py:82`), credential-change requests (`credential_changes.py`), chat secrets (`canopy_sessions/secrets.py`), capability slot data (`capabilities/slot_data.py`), delegated credentials (`credentials/accounts.py`) | rest and transit | **high** | prefix only; JSON `{"kv","r"}` has no `alg` | settle into `zk1`, reseal; the plaintext must be reissued | `zks2:` with `alg`, then reissue secrets. Q1-Q2 2027 |
| canopy-web | `apps/agents/aws_sealed.py`; `apps/agents/models/aws.py:77`; IAM users in connect-labs `infra/canopy-sealed-keys.yml` | `zks1` to approvers' vault keys or an agent's machines | long-lived AWS IAM access keys for fenced roles | rest | **high** | as `zks1` | yes: new IAM access key, delete the old | `zks2`, then **reissue** keys. Q1-Q2 2027 |
| canopy-web | `apps/agents/models/aws.py:59` (`sealed_session`) | `zks1` | STS session credentials (hours) | rest | low (expire) | as `zks1` | expire | follows `zks2` |
| canopy-web | `apps/connections/models.py:154,157`; `apps/connections/wire.py`; spec `connections_v1_reference.py` §2 | `zks1` at kv 0, one envelope for refresh, one for access | OAuth refresh and access tokens (Salesforce, Google) sealed to their owner | rest and transit | **high** | `zks1` prefix; plaintext `"v":1` | owner re-share; provider token rotation | `zks2`, then reissue refresh tokens. Q1-Q2 2027 |
| canopy-web | `apps/connections/server_key.py:27,132`; `deploy/aws/canopy-web-connections-key.cfn.yaml:24-25` | KMS `ECC_NIST_P256` `KEY_AGREEMENT`, `DeriveSharedSecret` | canopy-web as one more recipient of a connection, when the owner allows it | rest (envelopes) | **high** | statement names its thumbprint (`canopy_web`) | **no**: KMS cannot rotate asymmetric keys; a new key needs every owner to re-share | add a KMS-wrapped ML-KEM-1024 seed (KMS has no ML-KEM). Q1-Q2 2027 |
| canopy-web | `apps/connections/wire.py:205`; spec `connections_v1_reference.py` §4 | static-static P-256 ECDH → HKDF → HMAC-SHA256 | which writer wrote an envelope | rest | low (authentication) | domain string `v1` | with the device key | keep; ML-DSA later. 2028-31 |
| canopy-web | `apps/agents/credentials/zk_endorse.py:33`; zk-v1 §7; `frontend/src/vault/endorsements.ts` | ECDSA P-256 (P1363) | which recipient keys may read a vault | rest | low (signature) | **no** alg; message prefix `canopy-vault/v1/endorse` | re-endorse | v2 message binding the ML-KEM key (Q1-Q2 2027); ML-DSA 2028-31 |
| canopy-web | `apps/canopy_sessions/conversation_keys.py:15,47`; `frontend/src/vault/sealedChat.ts:40` | `cc1`: ECDH-ES P-256 to a per-conversation key | words of sensitive conversations | rest | **high** | yes, `"alg":"ecdh-es"` in the envelope | **no** conversation-key rotation | `cc2` hybrid plus a new rotation path. Q1-Q2 2027 |
| canopy-web | `conversation_keys.py:20`; `apps/canopy_sessions/models.py:496` (`SessionKeyWrap`) | ECDH-ES P-256 wrap of the conversation's private scalar to each person's vault key | access to the conversation key | rest | **high** | yes, `alg` | none | hybrid wrap. Q1-Q2 2027 |
| canopy-web | `apps/canopy_sessions/private_attachments.py:118`; `frontend/src/vault/sealedFiles.ts` | `cf1:` name, `cfb1` blob: ECDH-ES P-256 to the conversation key, AES-256-GCM, zero padding | files in sensitive conversations (S3) | rest | **high** | yes, `alg` | none | `cf2`/`cfb2`. Q1-Q2 2027 |
| canopy-web | `apps/passkeys/models.py:51-69`; zk-v1 §4, §4b, §4c; `apps/agents/credentials/zk.py:133-155` | seals of a person's P-256 scalar: WebAuthn PRF → HKDF → AES-256-GCM; PBKDF2-SHA256 650k ⊕ HKDF(Secret Key); recovery code → HKDF | each person's vault private key | rest | low (symmetric) | yes, `alg` `prf` / `2skd` / `recovery` | re-seal | also seal the ML-KEM seed. Q1-Q2 2027 |
| canopy-web | `runner/ec2/ecdh-kms.cfn.yaml:58,117,173`; `runner/ec2/kms_broker.py:200`; `apps/harness/models/fleet.py:95` | one KMS `ECC_NIST_P256` key per cloud runner or fleet | the device key every VK wrap to a cloud runner is made to | rest | **high** (recipient of high rows) | JWK `crv` only | new KMS key, re-approve, re-grant | KMS-wrapped ML-KEM seed, broker `decap` op. Q1-Q2 2027 |
| canopy-web | `runner/canopy_runner/canopy_runner/device_proof.py`; `runner/device-key/` | device keys: Secure Enclave, TPM, software PEM (DPAPI on Windows); P-256 for ECDH and ES256 | private half of machine recipients; DPoP proofs | rest (on the machine) | **high** for the ECDH half (recipient of high rows) | no | re-enroll and approve | add an ML-KEM key per machine. Q1-Q2 2027 |
| canopy-web | `apps/harness/device_keys.py:33`; `apps/host_grants/client_identity.py`; `sdk/python/src/canopy_sdk/jose.py`, `keys.py` | DPoP (`ES256`), `private_key_jwt`, host assertions (EdDSA / ES256) via PyJWT | request authentication between canopy-web, runners and host sites | transit | low | yes, JWS `alg` + `kid` | JWKS rotation (`apps/embedding/jwks.py`) | ML-DSA once the JOSE registry and SDK support it. 2028-31 |
| canopy-web | `packages/canopy_listen/canopy_listen/relaycrypto.py:8,37-45`; `frontend/src/listen/relayCrypto.ts` | static + ephemeral P-256 ECDH, HKDF-SHA256, AES-256-GCM | audio and transcripts between a phone and a laptop, through canopy-web's relay | transit | **high** (meeting audio; relay sees ciphertext and code-pairing public keys) | info `canopy-listen relay v1` | re-pair | add ML-KEM to the session handshake. Q1-Q2 2027 (after the vault) |
| canopy-web | `apps/common/encryption.py`; users: `apps/connections/models.py:88`, `temporary.py:166`, `apps/github_connect/github_app.py:301`, `apps/slack/models.py:93`, `apps/slack/commands.py:113`, `apps/host_grants/host_grants.py:239`, `apps/tokens/models.py:877` | Fernet (AES-128-CBC + HMAC-SHA256) via MultiFernet; key = SHA-256 of `FIELD_ENCRYPTION_KEY` | server-held tokens: OAuth client secrets, temporary connections, GitHub App user tokens, Slack bot tokens, host grant tokens | rest | low | Fernet version byte only | yes: `FIELD_ENCRYPTION_PREVIOUS_KEY` + `reencrypt_secrets` | optionally AES-256-GCM. 2028-31 |
| canopy-web | `apps/tokens/models.py:46,124`; `apps/common/token_hash.py` | `secrets.token_urlsafe(32)`, stored as SHA-256 | PATs and other bearer tokens | rest | low | no | revoke / rotate | fine |
| canopy-web | `apps/passkeys/services.py` | WebAuthn (py_webauthn), ES256 / EdDSA / RS256 per authenticator | sign-in and step-up | transit | low | COSE alg | re-register | follows authenticators. 2028-31 |
| canopy-web | `apps/slack/verify.py:31`; `apps/contacts/hcp_webhooks.py:63`; `apps/harness/drills.py:107`; `apps/agents/credentials/google_oauth.py:180` | HMAC-SHA256 webhooks; Django `signing` | webhook authenticity; OAuth state; drill tokens | transit | low | no | secret rotation | fine |
| canopy-web | `config/settings/connectlabs.py:80-91`; `deploy/aws/canopy-web.cfn.yaml:566-567` | DB and Redis URLs from Secrets Manager; no `sslmode` or `rediss://` set in code | all DB traffic; cache and Channels | transit (VPC) | med | n/a | n/a | `sslmode=verify-full`, `rediss://`. now |
| canopy-web | `Dockerfile:59` (`python:3.13-slim`, floating tag) | OpenSSL of the base image | outbound TLS | transit | med | n/a | rebuild | pin a Debian release with OpenSSL ≥ 3.5 (trixie) by digest. weeks |
