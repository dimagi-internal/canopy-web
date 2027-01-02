# Vaults: algorithms, keys and rotation (crypto agility)

Every stored public-key artefact names its algorithm, every reader dispatches through one registry, and
which algorithm may be written for whom is a setting. Switching algorithm is a settings change plus a
rotation, and a report shows what is left on the old one. The policy: RSA-4096 wherever a key can be
RSA-4096; no Ed25519 / X25519 and no NIST curves for our own public-key steps beyond the keys that can hold
nothing else (a Mac's Secure Enclave and most Windows TPMs: P-256; passkeys: the authenticator's choice,
sign-in and step-up only); post-quantum defined but dormant.

Normative byte formats, with deterministic vectors: `docs/vault/zk-v3/zk_v3_reference.py`,
`docs/vault/chat-v3/chat_v3_reference.py`, `docs/vault/connections-v3/connections_v3_reference.py`. zk-v1 and
chat-v1 are unchanged; zk-v2 and chat-v2 (the hybrid post-quantum KEM) stay defined, readable and dormant.
Inventory of every primitive: [`docs/security/crypto-inventory.md`](../security/crypto-inventory.md).
Membership and who may hold a vault's key: [`vault.md`](vault.md).

## The registry

One registry, two implementations that agree byte for byte: `apps/common/crypto_registry.py` and
`frontend/src/vault/registry.ts` (the canopy CLI implements the same entries from the vectors). A reader
never hard-codes P-256: it reads the stored `alg` (or the alg a pre-registry format's prefix fixes) and asks
the registry. An unknown name is refused, never guessed.

- **KEMs:** `rsa-oaep-4096` (preferred), `ecdh-es` (P-256, restricted to migration), `ecdh-es+mlkem1024`
  (dormant: no policy allows it, so every write gate refuses it).
- **Signatures:** `rsa-pss-4096` (preferred), `es256` (a person's P-256 key during migration; hardware-bound
  keys).
- **`rsa-oaep-4096` wraps a fresh 32-byte secret `s`, then HKDF**, never the content key itself:
  `KEK = HKDF-SHA256(s, salt = SHA-256(wk) ‖ kid, info)`, AES-256-GCM. A reader computes the salt from its
  OWN key's `kid`; the envelope's `kid` only says which key to try.
- **The OAEP label stays empty and both OAEP's hash and MGF1 are SHA-256.** Don't add a label or change the
  hash: KMS's `RSAES_OAEP_SHA_256` takes no label, and KMS-held keys (cloud runners, canopy-web's connections
  key) must open these; this is the only OAEP WebCrypto, KMS and pyca do identically. Context is bound by
  `info`, in HKDF and as AES-GCM's associated data.
- **`rsa-pss-4096`** is RSASSA-PSS, SHA-256, MGF1-SHA-256, salt length 32 (= KMS `RSASSA_PSS_SHA_256`).
- **Keys.** An RSA public key is the JWK `{"kty": "RSA", "n", "e": "AQAB"}`, exactly 4096 bits, e = 65537;
  nothing else is accepted. Every key is named by its RFC 7638 thumbprint, `kid` (for an EC key that is
  zk-v1's `jkt`). A wrap whose alg the recipient's key cannot receive is refused at the write whatever the
  policy says (`crypto_registry.key_takes`, `zk_wrong_key_alg`).
- **One person key for OAEP and PSS.** A person's keyset holds one RSA-4096 key used for both (OAEP and PSS
  are proven secure when they share a key); the browser imports the same PKCS#8 twice. A KMS key is
  `ENCRYPT_DECRYPT` or `SIGN_VERIFY`, never both, so a KMS principal that needs both has two keys.
- **canopy-web never holds a private key that opens a vault.** For its own KMS keys,
  `crypto_registry.KeyOps` takes `decrypt=` (KMS `Decrypt`) beside `derive=` (KMS `DeriveSharedSecret`), and
  `zk_seal.open_for` uses whichever an entry's alg needs.
- **Nothing generates an RSA key per write** (generation takes 1-10 s in a browser): keys are made once per
  person, machine or conversation; the per-write randomness is `s`.
- **Vectors.** RSA-OAEP and RSA-PSS are randomized and no library lets a caller fix the seed or salt, so the
  reference encodes EME-OAEP / EMSA-PSS itself to pin them. Every other implementation tests the decrypt /
  verify side against the vectors' fixed keys (imported, never re-derived) and its own writer by round trip.

## Formats

Every v3 format is one registry envelope, `{"alg", <the alg's fields>, "n", "ct"}`, plus the binding fields
its container adds. `v3_info(v1_info, alg)` swaps `canopy-vault/v1/` (or `canopy-chat/v1/`) for `/v3/` and
appends `|<alg>`; every v3 container (`zks3`, `cc3`, `cf3`, `cfb3`) uses it for every alg, so one derivation
never stands in for another. A bare key wrap keeps the info of its alg's own version (`ecdh-es` v1, so every
stored wrap stays valid).

- **A stored format never changes meaning; a new meaning gets a new prefix.** `zks3` (an alg per recipient
  entry), `cc3`, `cf3`, `cfb3` are new prefixes rather than new fields in `zks1` / `zks2` / `cc1`, so a reader
  that knows only the old ones refuses by prefix and never half-parses. All versions stay readable side by
  side; `zk_seal.check_sealed_value` dispatches on the prefix and, for `zks3`, on each entry's `alg`.
- **The algorithm is per recipient, never per vault or per value**: per wrap row, per `zks3` entry, per
  conversation-key copy. Each `zks3` entry has its own secret and nonce, so dropping one decrypts nothing.
- **Vault-key wraps** (`AgentVaultWrap.wrap`, `VaultKeyWrap.wrap`) are a JSON object whose `alg` decides its
  shape; RSA ones name the recipient's `kid`.
- **Endorsements v3** name both the endorsed key's KEM alg and the signature's alg inside the signed message,
  so neither can be swapped under one signature (`zk_endorse.verify_v3`; stored as `AgentVaultEndorsement`
  with `key_alg` / `sig_alg`, one per agent, kind, target, endorser and `key_alg`).

## Policy

`CRYPTO_POLICY` (settings; `apps/common/crypto_policy.py`) maps `kem` and `sig` per principal (`person`,
`device-hardware`, `device-software`, `device-kms`, `conversation`, `service`) to a list of algs: the first is
**preferred** (what writers use), the rest **allowed**. A principal missing from the setting takes the
default's list. `DEFAULT_POLICY` is the migration form in force (RSA preferred, `ecdh-es` still allowed,
because P-256 keys stored before must keep working until rotated); `TARGET_POLICY` is the end state (RSA only
for every stored wrap and sealed entry). Set `CRYPTO_POLICY = TARGET_POLICY` only when
`manage.py crypto_coverage --fail-on-disallowed` passes under settings that already say so (it judges the
policy in force; no environment variable sets one).

**Enforced at every write gate, never on a read**: data written under an older policy stays readable until it
is rotated away. The gates: `vault_engine.check_wrap_for` (from `parse_wraps`: enable, rotate, grants, keeper
wraps), `zk_seal.check_sealed_value` (every `zks*` a client posts), `conversation_keys.check_person_wrap`,
`conversation_keys.checked_conversation_jwk`, `private_attachments.check_sealed_name` / `check_sealed_blob`.
A refusal is 422 `crypto_alg_not_allowed`.

**Hardware-bound machines get an RSA key too.** A vault is only as strong as its weakest stored wrap, so
`TARGET_POLICY` gives `device-hardware` no P-256 exemption: a Secure Enclave or TPM machine holds an RSA-4096
key sealed at rest on the machine by its hardware key (a local step that never yields ciphertext anyone
stores), and canopy-web wraps to the RSA key. Its P-256 key keeps signing DPoP proofs (authentication, outside
this policy). A device's `ecdh_store` / `rsa_store` is self-reported and nothing attests it
(`crypto_policy.device_principal` reads it); since the end state gives that principal no exemption, lying
about it gains nothing.

## A person's keys

A person keeps their P-256 key (what keepers pin, endorsements are signed with, successions chain) and gains
one RSA-4096 key beside it (`frontend/src/vault/keysetV3.ts`).

- **Binding.** The P-256 key signs the RSA key (zk-v3 §4); canopy-web checks it (`zk.checked_rsa`), and a
  writer that trusts the P-256 key trusts the RSA key through it. So registering it
  (`POST /api/vault/keyset/rsa`, `zk.add_rsa_key`) needs no passkey step-up: a stolen session cannot make the
  signature. A second, different RSA key under the same P-256 key is refused; a new P-256 key drops the RSA
  key bound to the old one.
- **Seals v3** carry the scalar and the RSA PKCS#8 under the same KEK as their v1 form; v1 seals still open.
- **Made at the next unlock, in the background** (`userKey.ts::settleRsaKey`): the unlock returns at once; the
  key is generated, bound, registered, and the seal just opened is re-sealed as v3 only while a passkey
  step-up is in force. It never asks for a touch of its own. A new keyset is made with its RSA key from the
  start.
- **The stash is transitional.** Until every seal is v3 the keyset keeps the RSA PKCS#8 under a key derived
  from the P-256 scalar (`UserVaultKeyset.rsa_stash`). That is P-256 protection of the RSA key, so it exists
  only while a v1 seal does (`zk._settle_rsa` drops it with the last one and then refuses a new v1 seal), and
  `crypto_coverage` counts it as disallowed under the target policy.

## A machine's keys

A machine registers its RSA public key beside its ECDH key on the device-key route
(`apps/harness/api_device_keys.py::checked_rsa`, `set_rsa`). A new machine's one approval approves both; an
approved machine ADDING an RSA key keeps working on its ECDH key while the RSA key waits for one approval
(`RunnerDeviceKey.rsa_waiting`), shown and mailed as "adding an RSA key", never as a new machine. A changed RSA
key drops only the wraps naming its old kid; a changed ECDH key keeps the RSA wraps.

Cloud runners and fleets keep their RSA key in KMS: `runner/ec2/ecdh-kms.cfn.yaml` makes an `RSA_4096`
`ENCRYPT_DECRYPT` key beside each ECDH key, decryptable only by the runner's instance role, retained. A runner
behind the root-only broker reaches its own through the broker's `rsa_public_key` / `decrypt` ops
(`runner/ec2/kms_broker.py`). A fleet records its own and each tree's RSA key (`apps/harness/fleet_rsa.py`)
and gives it to every member's device key. That approval is canopy-web's word; a keeper wraps
RSA to a chartered member, and an approver's browser seals RSA to one unasked, only on a person's signature: the
fleet charter's second one, which names the RSA key (`fleet_charters.sign_rsa`, bound to the charter's own
signature so the charter itself never changes), or an endorsement v3 of that key for the agent. Operator steps:
[`docs/runbooks/runner-rsa-keys.md`](../runbooks/runner-rsa-keys.md).

## Writers

- **Per recipient, from the policy canopy-web sends.** canopy-web resolves each recipient's list (`kem_algs`,
  from `CRYPTO_POLICY` for its principal) and sends it with every wrap target, so the browser never hard-codes
  the policy (`frontend/src/vault/writers.ts::kemFor`): the first listed alg it holds a usable key for.
- **Who a writer seals RSA to.** A machine's RSA key only once it carries an endorsement v3 by someone the
  writer trusts (`frontend/src/vault/trust.ts::assess`); a person's RSA key through their verified binding.
  canopy-web serves both with the recipients (`zk_endorse.recipients`). A writer that cannot verify a
  recipient's RSA key does not seal RSA to it. A sealed AWS grant's approver is shown an unendorsed RSA
  key of a machine they trust, named by its fleet, and confirms it by fingerprint; their endorsement travels in the
  approval and is stored by its touch (`zk_endorse.add_with_approval`), before any touch is asked for
  (`frontend/src/aws/sealedSession.ts::machinesToSealTo`), because the downgrade guard refuses P-256 to it.
- **`zks3` waits for the readers' CLI.** A sealed value is `zks3` when any entry is RSA and every machine
  among its readers runs a canopy CLI that reads zk-v3 (`apps/harness/canopy_release.py::reads_vault_v3`,
  `VAULT_V3_MIN_CLI`); otherwise `zks1`. Browser seals go through `writers.sealTo`, canopy-web's own through
  `zk_seal.seal_for_agent` / `seal_for_readers`.
- **The downgrade guard.** A writer never makes a P-256 wrap or entry to a recipient that has a usable RSA
  key; if the policy allows it no RSA, the browser refuses rather than falls back
  (`writers.DowngradeRefused`). canopy-web holds the same rule at the write
  (`vault_engine.refuse_downgrade`, `refuse_downgraded_seal`; `crypto_downgrade_refused`), except a `zks1`
  value while a machine among its readers cannot read `zks3`. The server rule is on while
  `CRYPTO_REFUSE_DOWNGRADE` is set, so every keeper must keep writing RSA: a runner whose CLI is
  older than `RSA_WRITER_MIN_CLI` has its copies for RSA holders refused (they wait; nothing is
  granted) until its owner runs `canopy update`. One rule per box (`canopy_release.rsa_writer`): its
  runner page warns the owner (`RunnerOut.crypto_behind`); superusers see the fleet on Supervisor →
  Runners (`GET /api/crypto/downgrade-readiness`, `manage.py rotation_campaign downgrade-readiness
  --fail`). A box with no canopy CLI (the downloadable installer's) keeps no vault keys and is not behind.
- **Conversations: the format follows the key.** A new conversation's key is RSA-4096 when the policy prefers
  it for `conversation` (made in the starter's browser, else by canopy-web, which keeps no private half:
  `conversation_keys.ensure_key`). Words to an RSA key are `cc3`, files `cf3` / `cfb3`; a P-256 key keeps
  `cc1` / `cf1` / `cfb1` until rotated, never `cc3` with `ecdh-es`. Copies to people follow each PERSON's key
  (`rsa-oaep-4096` naming their `rsa_kid`, checked by `check_person_wrap`, else `ecdh-es`), so a P-256
  conversation key can be wrapped to a person who has moved to RSA.

## Conversation-key rotation

`apps/canopy_sessions/key_rotation.py`, `frontend/src/vault/conversationRotation.ts`. A conversation holds one
`SessionKey` per version and one `SessionKeyWrap` per person and version. A person in it who holds a current
copy rotates from their browser: a new RSA-4096 key, wrapped to everyone holding a copy of the current key who
is still in it (409 naming who is left out; the same key again is idempotent, another while one is unfinished
is 409). New words and files go to the newest key at once. The browser re-seals the history a page at a time;
canopy-web checks each new envelope's header against the old one's without opening it and swaps
compare-and-swap. When nothing is left on an older version, it and every copy of it are deleted. While a
rotation is unfinished a reader's `sealed_key.previous` carries their older copies, the next browser of
someone who holds both carries it on, and someone added mid-rotation gets the newest version only. A fork
copies every version (`conversation_keys.copy_key`). Rows already in backups are not re-sealed; they age out.

## Rotation campaigns

Switching algorithm means **rotating, not re-wrapping**: a new RSA wrap of the same vault key leaves the old
P-256 wrap of it valid. A long-lived secret (OAuth refresh token, IAM key, PAT) is reissued, not resealed:
resealing hides nothing already copied.

A **rotation campaign** (`apps/agents/credentials/rotation_campaigns.py`; `RotationCampaign`, `RotationItem`;
`POST /api/crypto/rotation-campaigns`, `manage.py rotation_campaign`) is one superuser decision to give a set
of vaults, and optionally sensitive conversations, a fresh key: to move them to a new policy or for any other
reason under the policy in force. A vault is zero-knowledge, so canopy-web decides, records and refuses;
holders' clients rotate (a keeper on its pass, the next holder to open it in a browser, a person's CLI). A
vault or conversation is in at most one active campaign (409 `rotation_campaign_overlap`).

- **`when_ready`** waits until no current holder lacks a key of an allowed alg (each lack named on the item),
  then whoever can rotates it; at the deadline every item not done turns immediate.
- **`immediate`** makes every item required at once: canopy-web accepts no new value or copy at the current key
  (`rotation_campaigns.refuse_writes`, 409 `vault_rotation_required`; for a conversation
  `conversation_keys.RotationRequired`), and holders with no allowed key are dropped from the new key, never
  given a disallowed copy, each recorded with the way back and told through one `vault_rotation_dropped`
  alert (the vault's owners and admins, and each dropped person; [`alerts.md`](alerts.md)).
- **Never a downgrade.** While an item is due every copy must be an alg the target allows; afterwards the
  vault keeps the target as its floor (`Vault.kem_floor`, checked on every later copy, grant or sealed entry
  by `rotation_campaigns.check_floor`), so a dropped holder returns only on an allowed key.
- **After each rotation** (`rotation_campaigns.settle`): what stays sealed below the floor (a delegated
  credential) is resealed by a keeper (`accounts.keeper_work`), and every secret the vault held is listed for
  reissue: a new canopy login for the agent, filed at once for approval (`pat_rotation.rotate`); every other
  secret a board task for the person who can replace it (`rotation_campaigns.classify`, `reissue`).
- **Idempotent and resumable.** Items are re-read from what is stored (`assess_vault`, `assess_conversation`)
  by the campaign's clock and by `POST …/check`; two clients rotating one vault race on `kv + 1` under its row
  lock, and the loser gets 409 `zk_kv_mismatch`.

## Coverage report

`apps/system/crypto_coverage.py`, `manage.py crypto_coverage [--disallowed] [--fail-on-disallowed]`: counts, by
the alg each stored object names, people's, machines' and conversations' keys, every wrap at each vault's
current kv, every sealed entry, conversation-key copies, messages and files, key versions and unfinished
rotations, people's RSA stashes, and campaigns; each tally carries how many the policy in force would refuse
to write. Counts only: it names a vault by its id and reads no plaintext.

## Service signing keys

The keys services sign JWS with (canopy's OAuth client and DPoP keys, canopy-web's host key, every host site's
signing key) follow the same policy. The SDK (`canopy_sdk.contract`, `canopy_sdk.keys`) accepts `PS256` over
RSA of at least 4096 bits beside `EdDSA` and `ES256`, and a signer's algorithm follows its key, so moving a
party is a key swap; a JWKS publishes an RSA key with its thumbprint as `kid`, and retired public keys stay
published. `RS256` is accepted for visitor assertions only. What each verifier accepts is a setting that can
only narrow the contract's set (`contract.restrict_algorithms`): `CANOPY_ACCEPTED_JWS_ALGORITHMS` on
canopy-web, `CANOPY_HOST["ACCEPTED_ALGORITHMS"]` on a host. The order of a move:
[`docs/runbooks/jws-signing-keys.md`](../runbooks/jws-signing-keys.md).

## Connections v3

Connections v3 is connections v1 ([`vault-connections.md`](vault-connections.md)) with the registry in place of
P-256: envelopes are `zks3`; the statement is `"v": 3`, signed `rsa-pss-4096` by the owner's RSA key, naming
machines by key kid and canopy-web by two kids (`canopy_web`, its recipient key, and `canopy_web_signer`, both
or neither); a writer authenticates with one signature over the binding, the name, `expect` and every entry's
digest, not v1's per-entry MAC, so a reader's own digest stays listed after `keep_only`.

- **canopy-web's two KMS keys** (`RSA_4096` decrypt and `RSA_4096` sign; a KMS RSA key never does both) are
  named by `CONNECTIONS_SERVER_RSA_KMS_KEY` and `CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY`
  (`apps/connections/server_key_rsa.py`; both unset = v1 only). Operator steps:
  [`docs/runbooks/connections-rsa-keys.md`](../runbooks/connections-rsa-keys.md).
- **Who is named how** is `apps/connections/recipients.py::recipients_v3` (a machine by its approved RSA kid,
  or its ECDH thumbprint with an `ecdh-es` entry while it has none: `recipients.v3_key`; an agent's machine
  only through an endorsement v3, `recipients._vouched_v3`), and every v3 write is checked against it entry by
  entry (`wire_v3.check_entry_keys`).
- **The browser writes v3 only when nothing would break** (`frontend/src/vault/connectionShare.ts`): the
  owner's RSA key is bound to the P-256 key the connection names; canopy-web's RSA keys are published if it is
  chosen; and every machine sealed to reads connections v3 and can sign what it writes back
  (`sharing.signs_v3`, `canopy_release.CONNECTIONS_V3_MIN_CLI`, the reason given per candidate as `v3_why`).
  A cloud box whose keys are KMS decrypt / key-agreement keys cannot sign, so a share that reaches one stays
  v1. The list marks a v1 connection and offers a re-share when the same choices would make v3
  (`sharing.v3_ready`).
- **The format only moves forward.** `sharing._check_statement` refuses a v1 statement on a v3 connection
  (409 `statement_downgrade`): going back would put the token under P-256 again, and a machine offered that
  reads only v1 could undo the move. A machine that cannot read v3 is left out, with why, until it updates.
- **The format follows the connection.** A machine writes back `zks3` with a v3 writer signature by its own
  key to a v3 connection, `zks1` and MACs to a v1 one (`apps/connections/tokens.py::check_write`); canopy-web
  refreshes a v3 connection itself as v3 (`server_tokens._seal_v3`).

## Outside the registry

DPoP proofs and passkeys are authentication, not encryption at rest (hardware DPoP keys stay P-256). The
listen relay (`packages/canopy_listen/canopy_listen/relaycrypto.py`) is P-256 in transit only.
