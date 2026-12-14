# Crypto agility and RSA-4096 for the vault (design)

Status: phase 1 ("design, registry, readers") and phase 2 ("keys") are built, except the KMS
RSA keys (infrastructure); phase 3 ("writers") is built for the browser's vault-key wraps,
rotations and secret seals and canopy-web's own seals; migration and enforcement follow
(§ Rollout, § Writers); migration runs as rotation campaigns (§ Rotation campaigns). Tracking
issue: "Crypto agility: algorithm registry, RSA-4096, rotation".
Inventory: [`docs/security/crypto-inventory.md`](../security/crypto-inventory.md). The hybrid
post-quantum design ([`pq-hybrid-vault-wraps.md`](pq-hybrid-vault-wraps.md)) is deferred by the
decision below; its formats stay specified and readable, and are disabled by policy.

## The decision

Dimagi's CTO decided the policy on 10 December 2026:

- **No Ed25519 / X25519 and no NIST P-256 / P-384 / P-521** for our own public-key steps.
- **RSA-4096 wherever we can.**
- **Be ready to switch algorithm or rotate keys** whenever we need to.
- **Do not move to post-quantum yet.**

"Wherever we can" has three known limits on what a KEY can be:

| Key | Why it cannot be RSA-4096 | What it stays |
|---|---|---|
| A Mac's Secure Enclave key | the Enclave holds only P-256 | P-256: it signs DPoP proofs (`ES256`) and, on the machine only, protects the machine's RSA key (§ Hardware-bound machines) |
| A Windows TPM key | most TPMs cannot hold RSA-4096 (RSA-2048 at most, P-256 commonly) | the same, with DPAPI / TPM sealing |
| A passkey (WebAuthn) | the authenticator picks its own algorithm | unchanged (sign-in and step-up only; it never wraps a vault key) |

None of them limits what is STORED: every wrap and sealed entry canopy-web keeps is
RSA-4096 in the end state, for every recipient (§ Hardware-bound machines).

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
| `rsa-oaep-4096` | RSAES-OAEP, SHA-256, MGF1-SHA-256, **empty label**, 4096-bit key, e = 65537; wraps a fresh 32-byte secret `s`; `KEK = HKDF-SHA256(s, salt = SHA-256(wk) ‖ kid, info)`; AES-256-GCM | `alg, kid, wk, n, ct` | people, every machine (hardware-bound ones too), KMS machines, conversation keys, canopy-web's connections key | **preferred** |
| `ecdh-es` | P-256 ECDH-ES, `KEK = HKDF-SHA256(Z, salt = E_pub ‖ Q, info)`, AES-256-GCM (zk-v1 §3) | `alg, epk, n, ct` | every principal during migration (every key stored today is P-256); **nobody** under the target policy | restricted |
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
| `es256` | ECDSA P-256 SHA-256, IEEE P1363 `r‖s` (zk-v1 §7) | a person's P-256 key during migration (binding their RSA key, endorsing); hardware-bound keys | restricted |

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

## Hardware-bound machines

A vault is only as strong as its weakest STORED wrap. If any recipient's wrap of a vault key
in canopy-web's database is P-256, a P-256 break (classical or quantum) opens that wrap, and
so the vault key, and so every value in the vault: it does not matter that every other
recipient is RSA. "Keep P-256 for machines whose hardware can hold nothing else" would keep
every vault such a machine reads exposed to exactly the break the decision guards against.

So a Secure Enclave or TPM machine gets an **RSA-4096 key too**, and its hardware key
protects that RSA key **on the machine**: the RSA PKCS#8 is encrypted under a key derived on
the device from the Enclave / TPM key (a local ECIES whose ciphertext never leaves the
machine), or sealed with DPAPI / the TPM on Windows. canopy-web stores only the RSA public key
and wraps to it. The P-256 step happens locally, at unseal time, and never produces
ciphertext anyone can harvest. A stolen disk still needs the hardware to unseal the RSA key;
a database dump holds RSA wraps only.

What stays P-256 on such a machine is authentication, not stored ciphertext: its DPoP proofs
(`ES256`, made by the hardware key) and the local unseal. The end-state `TARGET_POLICY`
therefore allows only `rsa-oaep-4096` for every principal's stored wraps and sealed entries,
`device-hardware` included. How the machine seals its RSA key is the canopy CLI's job; the
server side is § A machine's keys.

## A person's keys

A person keeps their P-256 key (their identity today: it is what keepers pin, what
endorsements are signed with, what successions chain) and gains **one RSA-4096 key beside
it**, made in their browser at an unlock (WebCrypto `generateKey({name: "RSA-OAEP",
modulusLength: 4096, publicExponent: 65537, hash: "SHA-256"})`, exported as PKCS#8). The
same PKCS#8 is imported as `RSA-PSS` to sign: one key for OAEP and PSS (§ Signature
algorithms). No key succession is needed, because the P-256 key does not change.

- **Binding.** The P-256 key signs (`es256`) `canopy-vault/v3/rsa-key|{user_id}|{ec_jkt}|rsa-oaep-4096|{rsa_kid}`
  (zk-v3 §4). canopy-web checks it (`zk.checked_rsa`); a writer that trusts the person's P-256
  key trusts the RSA key through it. It is also why registering the RSA key
  (`POST /api/vault/keyset/rsa`) needs no passkey step-up: a stolen session cannot make the
  signature, so it can neither add nor swap a person's RSA key. A second, different RSA key
  under the same P-256 key is refused; a new P-256 key (`replace`) drops the RSA key bound to
  the old one.
- **Seals v3.** Every seal (passkey PRF, passphrase + Secret Key, recovery code) becomes `"v":
  3`: the same KEK as its v1 form, the v3 aad, and the scalar AND the RSA PKCS#8 as plaintext
  (zk-v3 §4). The seals are AES-256-GCM, so only their length changes. An existing seal is
  re-sealed with the KEK its own opening derived, so it costs no extra touch; v1 seals still
  open.
- **When it is made.** At the next unlock, in the background (`userKey.ts::settleRsaKey`): the
  unlock returns at once with the P-256 key; the RSA key is generated (1-10 s), bound,
  registered with its stash, and the seal just opened is re-sealed as v3 — but only while a
  passkey step-up is in force (a passkey unlock's own touch makes one). It never asks for a
  touch: re-sealing a passphrase seal waits for an unlock that happens inside a step-up, and
  the stash serves until then. A new keyset is made with its RSA key from the start
  (generated during the touch), so its one seal is v3.
- **The stash (transitional).** A person with several seals opens one at a time, and a v1
  seal can be re-sealed only when its own factor is used (the recovery code may never be). So
  until every seal is v3 the keyset keeps the RSA PKCS#8 under a key derived from the P-256
  scalar (`UserVaultKeyset.rsa_stash`). That is P-256-derived protection of the RSA key —
  the exposure § Hardware-bound machines rules out — so it exists only while a v1 seal does
  (`zk._settle_rsa` drops it when the last one is re-sealed, and refuses a new v1 seal once
  it is gone), and `crypto_coverage` counts it as disallowed under the target policy: before
  enforcement, a person's remaining v1 seals are re-sealed or replaced (a new recovery code).

## A machine's keys

A machine registers its RSA public key beside its ECDH key on the device-key route
(`POST /api/runner-device-keys/`, `rsa_public_jwk` + `rsa_store`; `api_device_keys.set_rsa`). The
approval semantics are the ECDH key's: a new machine's one approval approves both; an
approved machine ADDING an RSA key keeps signing in and reading with its approved ECDH key,
and its RSA key waits for one approval (`RunnerDeviceKey.rsa_waiting`), shown and mailed as
"adding an RSA key", never as a new machine. A changed RSA key drops only the wraps to the old
one (they name its kid); a changed ECDH key keeps the RSA wraps. `rsa_store` says where the
machine keeps the RSA private key ("software", "dpapi", "secure-enclave-sealed",
"tpm-sealed", "aws-kms", "kms-broker"): self-reported, display only, like `ecdh_store`.

A machine's RSA key is its `target` in a `zks3` entry and in an endorsement v3 (its kid),
and an RSA wrap to it is bound to that kid.

Cloud runners and fleets, whose ECDH key is in KMS, keep their RSA key in KMS too: the
`<stack>-ecdh` stack (`runner/ec2/ecdh-kms.cfn.yaml`) makes an `RSA_4096` `ENCRYPT_DECRYPT` key
beside each ECDH key (`RsaKeys`, on by default), with the ECDH key's policy pattern: only the
runner's instance role may `kms:Decrypt` (`RSAES_OAEP_SHA_256`) with it, and it is retained. A
single box's canopy CLI adopts it by `alias/canopy-runner-rsa/<role name>` (`kms-rsa.json`) and
registers it (`rsa_store` `aws-kms`; `cloud_runner.enroll_aws_device_key` re-sends it); a runner
behind the root-only broker reaches its own by the broker's `rsa_public_key` / `decrypt` ops
(`kms_broker.py`, the key `runners.json`'s `rsa_kms_key` names for its uid; `kms-broker`). A
fleet records its own and each tree's RSA key (`RunnerFleet.rsa_public_jwk`,
`RunnerFleetTree.rsa_public_jwk`; `apps/harness/fleet_rsa.py`) and gives it to every member's
device key: approved with the fleet or tree when it came with it, else after one approval by
whoever approves those machines. A fleet charter still signs the ECDH key only
(`fleet_charters.msg`), so a keeper wraps RSA to a chartered member only when a trusted person
endorsed its RSA key; a charter naming the RSA key waits for the canopy CLI to verify one.
Operator steps: `docs/runbooks/runner-rsa-keys.md`.

## Who a writer seals RSA to

A writer that holds no vault key seals only to keys endorsed by someone it trusts
(`trust.ts`). For RSA:

- **A machine's RSA key** must carry an **endorsement v3** (`key_alg: "rsa-oaep-4096"`,
  `key_kid` = the machine's RSA kid) by a person the writer trusts — signed `es256` with the
  endorser's P-256 key, or `rsa-pss-4096` with their RSA key (then served with the endorser's
  P-256 key and binding, so a reader that knows them by their P-256 key can follow it).
  Stored as `AgentVaultEndorsement` rows with `key_alg` / `sig_alg` (empty for v1); one per
  (agent, kind, target, endorser, key_alg).
- **A person's RSA key** is trusted through their binding, once their P-256 key is.

canopy-web serves both with the recipients (`zk_endorse.recipients`, `endorsements`); a
writer that cannot verify a recipient's RSA key does not seal RSA to it.

## Writers

Every writer picks the alg PER RECIPIENT: the first alg of the recipient's policy list that it
holds a usable key for. canopy-web resolves the list (`kem_algs`, from `CRYPTO_POLICY` for that
kind of principal) and sends it with each wrap target and recipient, so the browser never
hard-codes the policy (`writers.ts::kemFor`).

- **Vault-key wraps and rotations** (`agentVault.wrapTo`, so `grantPending`, enable, `rotateWith`,
  `rotateWorkspaceVaultKey` and the workspace grants): RSA to a person whose binding verifies and
  to a machine with an approved RSA key; the writer's own copy too (`agentVault.ownTarget`).
- **Sealed values without the vault key** (`writers.sealTo`: the secret seal card, a value saved
  at kv 0) and canopy-web's own (`zk_seal.seal_for_agent`): `zks3`, an alg per entry, when any
  entry is RSA and every machine among the readers runs a canopy CLI that reads zk-v3
  (`canopy_release.VAULT_V3_MIN_CLI`, `reads_vault_v3`, from the CLI version a box reports);
  otherwise `zks1`, as before. That is the vault's CLI minimum, applied the way
  `CONNECTIONS_ZK_MIN_CLI` is (runner/ec2/cloud_runner.py): the feature waits for the box rather
  than failing on it. The browser seals RSA to a machine only once its RSA key carries an
  endorsement v3 by someone it trusts (`trust.assess`).
- **The downgrade guard.** A writer never makes a P-256 wrap or entry to a recipient that has a
  usable RSA key; if the policy allowed no RSA for it, the browser refuses rather than falls
  back (`writers.DowngradeRefused`). canopy-web holds the same rule at the write
  (`vault_engine.refuse_downgrade`, `refuse_downgraded_seal`; `crypto_downgrade_refused`),
  with one exception: a `zks1` value is allowed while a machine among its readers cannot read
  `zks3`. The server rule is off until the canopy CLI writes RSA (`CRYPTO_REFUSE_DOWNGRADE`):
  keepers and machines granting themselves still write only P-256.
- **Conversations** (chat-v3 writers, `conversation_keys.py`, `sealedChat.ts`, `sealedFiles.ts`):
  a new conversation's key is RSA-4096 when the policy prefers it for a `conversation` — made in
  the starter's browser (`newConversationKey`, one made ahead per tab), else by canopy-web
  (`ensure_key`, which keeps no private half). Its copies go per person by `kemFor`:
  `rsa-oaep-4096` to a person whose RSA key's binding verifies, else `ecdh-es`; canopy-web
  checks an RSA copy names the person's `rsa_kid` (`check_person_wrap`) and refuses an `ecdh-es`
  one to an RSA holder while `CRYPTO_REFUSE_DOWNGRADE` is on. Words to an RSA key are `cc3`, files
  `cf3` / `cfb3`. A conversation keyed P-256 before keeps writing `cc1` / `cf1` until its key is
  rotated: the format follows the key.
- **Delegated credentials, AWS sealed keys and chat secrets**, the same rule per recipient.
  canopy-web seals a delegated credential (`accounts.seal` → `zk_seal.seal_for_readers`); the
  browser seals an AWS role key to its approvers (RSA to a person whose binding verifies) or to a
  standing agent's machines, an AWS session to the agent's machines (`trust.assess`), and a chat
  secret to the chat's machine (`ShareSecret.sealForChat`, the key canopy-web names, as for its
  P-256 key), all through `writers.sealTo`. Each write passes `check_sealed_value` and
  `refuse_downgraded_seal`, and a machine is named by either key (`zk.device_targets`). A keeper
  that re-seals a delegated credential still writes `zks1`: canopy-web offers it each machine
  sealed to by its RSA kid by its ECDH key, so that machine is kept (`accounts.keeper_work`).
- **Connections** (§ Connections v3): the owner's browser writes a v3 share when every recipient can
  be reached by it, and canopy-web writes v3 when it refreshes a v3 connection.
- **Not yet RSA**: the CLI's own writes (keepers, `canopy vault`, a delegated Google sign-in, a
  connection's write-back).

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
own messages. Readers verify through the registry (`zk_endorse.verify_v3`); they are stored in
`AgentVaultEndorsement` with `key_alg` / `sig_alg` set (§ Who a writer seals RSA to).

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
- **What is written.** `cc3` / `cf3` / `cfb3` to an RSA conversation key; `cc1` / `cf1` / `cfb1`
  to a P-256 one (not `cc3` with `ecdh-es`: the format follows the key, so a conversation never
  mixes two formats under one key, and moving it off P-256 is a rotation, below).
- **Versions and rotation** (`key_rotation.py`, `conversationRotation.ts`). A conversation holds
  one `SessionKey` per version (`version`, unique per session; every version bound to the same
  `conversation`) and one `SessionKeyWrap` per person and version. A person in it who holds a
  current copy rotates from their browser: a new RSA-4096 key, wrapped to everyone holding a copy
  of the current key who is still in it (`POST …/conversation-key/rotate`, 409 naming who is left
  out; the same key again is idempotent, another while one is unfinished is 409). New words and
  files go to the newest key at once. The browser re-seals the history a page at a time
  (`GET …/conversation-key/rotation`, `POST …/reseal`, `POST …/reseal-attachment/{id}`); canopy-web
  checks each new envelope's header against the old one's without opening it (`cc3`,
  `rsa-oaep-4096`, the new key's `kid`, the same `c`, `i`, `r` — for a file `c`, `a`, `u`) and swaps
  compare-and-swap. A row is under the new key exactly when it is `rsa-oaep-4096` naming the newest
  key's kid. When nothing is left, the older versions and every copy of them are deleted. A reader's
  `sealed_key.previous` carries their copies of the older versions while a rotation is unfinished,
  so rows open by the key their envelope names (an RSA envelope by its kid, any other by the P-256
  key); an interrupted rotation is carried on by the next browser of someone in it who holds both.
  Someone added mid-rotation gets the newest version only and reads the older rows once the re-seal
  is done. A fork copies every version and copy (`copy_key`).

## Where private keys live

| Principal | Today | Under the decision | Generation (phase 2) |
|---|---|---|---|
| Person | P-256 scalar sealed in `UserVaultKeyset.seals` (PRF / 2SKD / recovery, AES-256-GCM) | **RSA-4096 beside the P-256 key**, its PKCS#8 in every v3 seal with the scalar (§ A person's keys) | in the browser at the next unlock, in the background (1-10 s); bound by the P-256 key; no succession |
| Machine, Secure Enclave | P-256 `se-ecdh.key` | **RSA-4096**, its PKCS#8 sealed at rest under a key the Enclave key derives on the machine; the Enclave key stays for DPoP and the local unseal | `canopy` CLI; one approval ("adding an RSA key") |
| Machine, Windows TPM | P-256 in the Platform Crypto Provider | **RSA-4096**, sealed with DPAPI / the TPM; the TPM key stays for DPoP | `canopy` CLI; one approval |
| Machine, software | `ecdh.pem` (P-256), 0600 / DPAPI | **RSA-4096** PEM, same protection | `canopy` CLI; one approval |
| Cloud runner / fleet (`aws-kms`, `kms-broker`) | KMS `ECC_NIST_P256` `KEY_AGREEMENT` | **KMS `RSA_4096` `ENCRYPT_DECRYPT`**, `kms:Decrypt` with `RSAES_OAEP_SHA_256` | new key in `runner/ec2/ecdh-kms.cfn.yaml`, broker op `decrypt` beside `derive` |
| Conversation | P-256 pair, private half only in `SessionKeyWrap`s | **RSA-4096** | in the starter's browser (or canopy-web, write-only, as `ensure_key` does today) |
| canopy-web's connections key | KMS `ECC_NIST_P256` | **KMS `RSA_4096` `ENCRYPT_DECRYPT`**, plus a KMS `RSA_4096` `SIGN_VERIFY` key for what it writes (§ Connections v3) | new keys in `canopy-web-connections-key.cfn.yaml`, owners re-share (statement names both `kid`s) |

The server never holds a private key it could use to open a vault, unchanged. For canopy-web's own
KMS keys, `crypto_registry.KeyOps` takes `decrypt=` (KMS `Decrypt`) beside `derive=` (KMS
`DeriveSharedSecret`), and `zk_seal.open_for` opens a `zks3` entry with whichever the entry's alg needs.

**Device keys say where they live, and nothing attests it.** `RunnerDeviceKey.ecdh_store` is
self-reported ("secure-enclave", "tpm", "software", "aws-kms", "kms-broker"), and so is
`rsa_store`. The policy's `device-hardware` principal is read from it
(`crypto_policy.device_principal`); since the end state gives that principal no P-256 exemption,
a box that lies about its store gains nothing there. Attestation (Apple App Attest / TPM
quotes) would let a person see where a key really lives and is out of scope here.

## Policy

`CRYPTO_POLICY` (settings; `apps/common/crypto_policy.py`) = `{"kem": {principal: [alg, …]},
"sig": {principal: [alg, …]}}`; the first alg of each list is **preferred** (what writers use), the
rest are **allowed**. Principals: `person`, `device-hardware`, `device-software`, `device-kms`,
`conversation`, `service`. A principal missing from the setting takes the default's list.

| Policy | person | device-hardware | device-software / device-kms | conversation, service |
|---|---|---|---|---|
| `DEFAULT_POLICY` (migration, in force now) | rsa-oaep-4096, ecdh-es | rsa-oaep-4096, ecdh-es | rsa-oaep-4096, ecdh-es | rsa-oaep-4096, ecdh-es |
| `TARGET_POLICY` (the end state) | rsa-oaep-4096 | **rsa-oaep-4096** | rsa-oaep-4096 | rsa-oaep-4096 |

(KEM lists shown; the `sig` lists keep `es256` for hardware-bound keys, whose signatures are
authentication, not stored ciphertext.)

`ecdh-es+mlkem1024` is in neither: dormant. `ecdh-es` is allowed everywhere during migration
because every key stored today is P-256 and must keep working until it is rotated.

**Where it is enforced: at every write gate, never on a read.** Data written under an older policy
stays readable until it is rotated away.

| Write gate | Principal checked |
|---|---|
| `vault_engine.parse_wraps` → `check_wrap_for` (enable, rotate, grants, keeper wraps; agent and workspace vaults) | the device key's principal, or `person`; plus the key-type check |
| `zk_seal.check_sealed_value` (every `zks*` a client posts: secret requests, chat secrets, slot data, delegated credentials, AWS sealed keys, connection envelopes) | per entry: `person` for a member, any device principal for a device (the shape check does not resolve which device; writers, which do, will check the exact one) |
| `conversation_keys.check_person_wrap` (offer, `add_wrap`, `replace_my_copies`, a rotation's wraps) | `person`; plus the key-type check, the RSA copy's `kid`, and the downgrade guard |
| `conversation_keys.checked_conversation_jwk` (a browser-made key, a rotation's new key) | `conversation`: the key's own alg (an RSA key must be 4096 bits, e = 65537) |
| `private_attachments.check_sealed_name` / `check_sealed_blob` | `conversation`; plus the conversation key's type |

A refusal is a 422 with code `crypto_alg_not_allowed` (`zk_wrong_key_alg` for a key-type mismatch).

## Coverage report

`apps/system/crypto_coverage.py`, `manage.py crypto_coverage [--disallowed] [--fail-on-disallowed]`.
It counts, by the alg each stored object names: people's, machines' and conversations' public keys;
every wrap of a vault key at its **current** kv, per vault; every recipient entry of every sealed
value (`zks1` counts as `ecdh-es`, `zks2` as the hybrid, `zks3` per entry), per vault, plus AWS
sealed keys, chat secrets and connection envelopes; conversation-key wraps, messages
(`cc1` → `ecdh-es`, `cc3` → its alg) and files' sealed names and blobs (`cf1` → `ecdh-es`, `cf3` →
its alg); conversation keys per version and alg (`key_versions`) and unfinished rotations
(`rotations_in_progress`). Each tally carries `disallowed`: how many the policy in force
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
| A person's vault key (gaining RSA) | an RSA key beside the P-256 one (§ A person's keys): `POST /api/vault/keyset/rsa`, v3 seals | wraps to the person are made to the RSA key once a writer trusts it | the stash, until every seal is v3 |
| A machine's key | register the RSA key beside the ECDH key, one approval (§ A machine's keys) | every machine, hardware-bound ones included; cloud runners and fleets with a KMS `RSA_4096` key from their `-ecdh` stack | a person updates each `-ecdh` stack (`docs/runbooks/runner-rsa-keys.md`) |
| KMS keys (cloud runners, connections key) | KMS cannot rotate an asymmetric key: a new key is a new `RSA_4096` key, `Retain`ed beside the old | cloud runners and fleets: the `-ecdh` stack makes one per runner and per tree (`ecdh-kms.cfn.yaml`); for the connections key every owner **re-shares** (the statement names the key) | the stacks' update; owners' re-share; a fleet charter naming the RSA key (canopy CLI) |
| Conversation keys | `key_rotation.py` (`POST …/conversation-key/rotate`, `…/reseal`, `…/reseal-attachment/{id}`); browser `conversationRotation.ts` (People → "Rotate this conversation's key", resumed on open) | a browser makes a new RSA conversation key, wraps it to each person still in it, re-seals the history as `cc3` / `cf3` / `cfb3` page by page; the old version and its copies are deleted at the end (§ Conversations: chat-v3) | someone must open each P-256 conversation to rotate it: no batch run; rows in backups age out |
| Long-lived secrets (OAuth refresh tokens, Gmail tokens, IAM keys, PATs) | reissue (provider sign-in, `aws_sealed.py`, `pat_rotation.rotate`) | resealing hides nothing already copied; the secret is replaced | none |

Moving many vaults and conversations is one **rotation campaign** (below), which drives these
paths rather than adding new crypto.

## Rotation campaigns

A rotation campaign is one decision, by a superuser, to give a set of vaults (and optionally
sensitive conversations) a fresh key: to move them onto a new policy (P-256 to RSA-4096), or
for any other reason (a key that may have leaked, a person who left) under the policy in
force. canopy-web cannot do the rotation itself: a vault is zero-knowledge, so only a holder
of its current key can make the next one, and the new key can be wrapped only to holders
with a key of an allowed algorithm. So canopy-web decides, records and refuses; holders'
clients rotate. One engine (`apps/agents/credentials/rotation_campaigns.py`) serves both
modes, every kind of vault and conversations.

**A campaign** (`RotationCampaign`): a reason; a scope (every agent, workspace and runner
vault, a list of vaults, and optionally every sensitive conversation or a list); a target
policy, the algs the new copies may be wrapped with per principal (default `TARGET_POLICY`'s
KEM lists; `current` for a rotation that is not an algorithm move); a mode; an optional
deadline. A vault or conversation is in at most one active campaign (a second one over it is
refused, 409 `rotation_campaign_overlap`). Started by `POST /api/crypto/rotation-campaigns`
(so the MCP tool `start_rotation_campaign`) or `manage.py rotation_campaign start`.

**An item** (`RotationItem`), one per vault or conversation, records where it stands:

| State | Meaning |
|---|---|
| `waiting` | a current holder has no usable key of an allowed alg; `lacking` names each and why: `no_rsa_key` (a person who has not unlocked since RSA keys arrived, a machine whose CLI predates 0.2.989), `rsa_key_not_approved` (a machine's RSA key waits for its approval), `kms_without_rsa` (a KMS runner whose stack has no `RSA_4096` key yet), `downgrade` (the policy allows only an alg the holder's key cannot take without a downgrade) |
| `ready` | due: every holder can follow (`when_ready`), or the rotation is required |
| `rotating` | a client said it is rotating it (a keeper handed it in its work, a browser's report, a conversation whose new key exists and whose history is being re-sealed) |
| `done` | rotated since the campaign began, every copy of the new key allowed by the target |
| `failed` | the last client to try said why it could not; it is offered again |

Holders are those with a copy of the current key who still qualify (`vault_engine.wrap_rows`'
`current`); one who no longer does is left out by any rotation anyway.

**`when_ready`** (gradual). An item is due once nobody lacks anything. Then whoever can
rotates it: an online keeper on its next pass (`vault_keeper.work` hands the vault as
`rotate`, the same work a withdrawn fleet charter makes, with the campaign named), or the next
holder to open the vault in a browser (`ZkStateOut.rotation.due`: the vault page rotates it
then, with only the unlock it already asks for), or a person's CLI (`canopy vault zk rotate
--campaign`). At the deadline every item not done turns immediate (`escalated`, recorded on the
item and the campaign's `escalated_at`).

**`immediate`** (blocking). Every item is `required` at once. canopy-web then accepts no new
value and no new copy at the vault's current key (`rotation_campaigns.refuse_writes`, 409
`vault_rotation_required`; also the keepers' record), so nothing new is ever encrypted under a
key that is going away. Clients that can rotate are told to first: the browser on open, the
keeper on its next pass. Holders with no allowed key are **dropped** from the new key, never
given a disallowed copy: the rotation may leave out exactly them (`vault_engine.rotate`
accepts the rest as `zk_rewrap_required`). Each is recorded on the item with why and the way
back (`RESTORE`: get an RSA key, then an owner or admin gives them access again), and the
vault's owners and admins, and each dropped person, are emailed.

**Never a downgrade.** While an item is due, every copy a rotation writes must be an alg the
target allows for its holder (`VaultPlan.check`, 422 `crypto_alg_not_allowed`), and the
vault's rows offer clients only those algs (`kem_algs`; a holder no allowed alg reaches is
`blocked`, so clients skip it instead of falling back). After the rotation the vault keeps the
target as its floor (`Vault.kem_floor`): every later copy, grant or sealed entry is checked
against it (`rotation_campaigns.check_floor`), so a dropped holder comes back only on an
allowed key.

**After each vault's rotation** (`settle`, once per item, retried by the campaign's clock):

- The old key's copies are gone: a rotation replaces every wrap in one transaction.
- **Reseal.** What stays sealed rather than under the vault key (a delegated credential) and
  names an alg below the floor is listed (`reseal`), and a keeper re-seals it as `zks3`: the
  delegated work offers each machine with an RSA key that holds the value only on P-256
  (`accounts.keeper_work`).
- **Reissue.** A copy of the old key harvested before the rotation, with the old ciphertext,
  still opens every old value, so each secret the vault held is listed (`reissue`): the
  agent's own PAT is rotated at once (`pat_rotation.rotate`, trigger `campaign`); every other
  secret becomes a board task in the vault's workspace for the person who can replace it — a
  delegated credential's person, an AWS sealed key's approver, the owner of an OAuth or Google
  sign-in, else the vault's owners — naming what to do (`classify`).

**Conversations** in a campaign go through `key_rotation`, unchanged in its mechanics: the
reader's `sealed_key.campaign_rotation` tells their browser to rotate on open
(`conversationRotation.rotateKey`); `when_ready` waits until everyone in it holds an RSA key;
`immediate` refuses new words (`conversation_keys.RotationRequired`) until a new key exists,
and the rotation's `must_receive` leaves out (drops) those with no RSA key. The item is done
when the re-seal has finished and the newest key and every copy of it are allowed.

**Idempotent and resumable.** Every item is re-read from what is stored (`assess_vault`,
`assess_conversation`), by the campaign's clock (`agents.rotation_campaigns` on the
off-request clock) and by `POST …/check`. Two clients rotating the same vault both post
`kv + 1` under the vault's row lock: one wins, the other gets 409 `zk_kv_mismatch`. A
conversation's rotation already resumes page by page with compare-and-swap.

**Visibility.** `GET /api/crypto/rotation-campaigns[/{id}]` (MCP `list_rotation_campaigns`,
`get_rotation_campaign`), `manage.py rotation_campaign status`, and the coverage report's
`campaigns` section.

**The downgrade guard's condition.** `CRYPTO_REFUSE_DOWNGRADE` refuses a new P-256 copy to
anyone with an RSA key; a keeper whose CLI cannot write RSA would have its grants refused
(nothing breaks, nothing is granted). It is safe to turn on once every active runner (one that
reported in within two weeks) runs canopy 0.2.989 or later:
`manage.py rotation_campaign downgrade-readiness --fail`, `GET /api/crypto/downgrade-readiness`,
and the coverage report's `downgrade_guard`.

## Mixed recipient sets

A vault holds keys of different algorithms for as long as the migration runs: a recipient that
has no RSA key yet (a person who has not unlocked since, a machine on an older CLI, a KMS runner
before its RSA key exists) still has only P-256. In the end state every stored wrap is RSA
(§ Hardware-bound machines), but the formats stay per recipient so the next switch works the
same way. Hence:

- The alg is chosen **per recipient**, never per vault or per value: per wrap row (one row per
  recipient), per `zks3` entry, per conversation-key wrap.
- A writer seals to each recipient in `crypto_policy.preferred(kem, principal)` **that its key can
  receive and that the writer trusts** (§ Who a writer seals RSA to): RSA to a recipient with an
  endorsed RSA key, P-256 to one without (migration policy only).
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
| 2. Keys | people get an RSA key beside their P-256 one at unlock (binding, v3 seals); every machine registers an RSA key (one approval); endorsement v3 stored; KMS runners' and the connections key's RSA keys (infrastructure) | `crypto_coverage`'s `rsa` section: people and machines with an RSA key |
| 3. Writers | every writer (browser, CLI, canopy-web's `zk_seal.seal_for_agent`, `conversation_keys`) uses the policy per recipient; new seals are `zks3`, new messages `cc3` (§ Writers says which are done) | `crypto_coverage`'s `rsa.runners`: every online runner reads zk-v3; then `CRYPTO_REFUSE_DOWNGRADE` once the CLI writes RSA |
| 4. Migrate / rotate | a rotation campaign over every vault and conversation (§ Rotation campaigns): rotate every agent, workspace and keeper vault; reseal `zks1` as `zks3`; rotate conversation keys; owners re-share connections | coverage under `TARGET_POLICY`: no wrap at a current kv, no sealed entry, on a disallowed alg |
| 5. Reissue | OAuth refresh tokens, Gmail tokens, sealed IAM keys, agent PATs: each rotated vault's reissue list (PATs automatically, the rest as tasks) | each item issued after its vault's migration |
| 6. Enforce | `CRYPTO_POLICY = TARGET_POLICY`: no stored P-256 wrap or entry for anyone; then refuse a machine registration without an RSA key | `crypto_coverage --fail-on-disallowed` passes (it counts people's stashes too) |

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

## Connections v3

A connection's envelopes, statement and writer MACs were P-256 throughout (connections v1).
Connections v3 (`docs/vault/connections-v3/connections_v3_reference.py`, vectors beside it) is v1
with this registry in place of P-256:

- **Envelopes** are `zks3`, an alg per entry: the owner's RSA key, each machine's RSA key (or
  `ecdh-es` to a machine with none yet, while the migration policy allows it), and canopy-web's
  RSA recipient key. The plaintexts are v1's unchanged.
- **The statement** is `"v": 3`, signed `rsa-pss-4096` by the owner's RSA person key; `sig_alg` and
  `by_kid` are inside the signed bytes. It names machines by key kid and canopy-web by two kids:
  `canopy_web` (its recipient key) and `canopy_web_signer` (its signing key), both or neither.
- **Writer authentication is a signature, not a MAC.** v1 MACs each entry with a static-static
  ECDH secret between writer and recipient; RSA has no key agreement, so a v3 writer signs once,
  over the binding, the name, `expect` and the digest of every entry it wrote. A reader checks its
  own entry's digest is listed, which keeps the signature valid after `keep_only` drops others. A
  signature is also checkable by canopy-web, which could check no v1 MAC.
- **canopy-web holds two KMS keys**, since a KMS RSA key decrypts or signs, never both:
  `RSA_4096` `ENCRYPT_DECRYPT` (`kms:Decrypt`, `RSAES_OAEP_SHA_256`) and `RSA_4096` `SIGN_VERIFY`
  (`kms:Sign`, `RSASSA_PSS_SHA_256` over a SHA-256 digest), in `canopy-web-connections-key.cfn.yaml`
  beside the P-256 key, named by `CONNECTIONS_SERVER_RSA_KMS_KEY` and
  `CONNECTIONS_SERVER_RSA_SIGN_KMS_KEY` (`server_key_rsa.py`; both unset = v1 only).
- **Moving is the owner re-sharing**: the statement names the keys, so nothing moves a connection
  but its owner. A v1 connection keeps working on the P-256 key until then. The human steps are
  `docs/runbooks/connections-rsa-keys.md`.

**Who is named how.** In a v3 connection a machine is named by its approved RSA key's kid, or by
its ECDH thumbprint with an `ecdh-es` entry while it has none (`recipients.v3_key`); the owner's
entry is sealed to their RSA person key; canopy-web's to its RSA recipient key, and only while the
statement names both its kids. `recipients.recipients_v3` is THE rule with an alg per recipient, and
every v3 write is checked against it entry by entry (`wire_v3.check_entry_keys`). An agent's machine
is reached under a v3 statement only through an endorsement v3 of that key (`recipients._vouched_v3`);
the owner's own computers through `my_computers`, which lists v3 names.

**When the browser writes v3** (`connectionShare.ts`, `planV3`). Conservatively, so that no share
breaks a connection that works:

- the owner's RSA key is in hand and bound to the P-256 key the connection names (`ShareStateOut.owner_rsa`);
- if canopy-web is chosen, its RSA keys are published (`ShareServerOut.rsa`). Unset (the default)
  means a share that names canopy-web stays v1;
- every machine it seals to runs a canopy CLI that reads connections v3
  (`canopy_release.CONNECTIONS_V3_MIN_CLI`) and can sign what it writes back (`sharing.signs_v3`),
  per candidate `reads_connections_v3` with the reason in `v3_why`, and an agent's
  machine has an RSA key someone the owner trusts endorsed v3.

Otherwise the share is v1, exactly as before. The connections list marks a v1 connection
"Classical (P-256)" and offers "Re-share to upgrade" when the same choices would make v3
(`ConnectionOut.statement_v`, `sharing.v3_ready`).

**The format only moves forward.** `sharing.share` refuses a v1 statement on a connection already
at v3 (409 `statement_downgrade`, `sharing._check_statement`): going back would put the token under
P-256 seals again, and anyone who could make a browser believe v1 was needed (a machine offered
that reads only v1) could undo the move. So once v3, the browser always writes v3, and a machine
that cannot read it is left out, named with why, until it updates. v1 to v3 is a re-share like any
other; the version moves forward as before. A v1 access envelope the browser cannot re-seal is
dropped from a v3 connection; whoever refreshes next writes a v3 one.

**Machines** read a v3 connection's material with a `v3` member (`ConnectionV3MaterialOut`: the
owner's RSA key with its binding, each recipient with its alg, canopy-web's two keys, and the
machine's own name), absent for a v1 connection so that answer is unchanged. A machine writes back
`zks3` with a v3 writer signature by its own key, and `tokens.check_write` holds a v3 connection to
exactly that (a v1 one to `zks1` and MACs): the format follows the connection.

What is in place: the spec and vectors, the keys, the browser writing and reading a v3 share and
`sharing.share` accepting it, canopy-web reading a v3 connection (`server_tokens` opens a `zks3`
envelope through KMS `Decrypt` and checks the v3 writer signature and statement through `wire_v3`)
and refreshing it itself (`server_tokens._seal_v3`: `zks3` to `recipients_v3`, signed by KMS
`Sign`), machines' v3 material and write-back, its RSA keys published to the owner's browser
(`ShareServerOut.rsa`), the coverage report's `connections` section, and the canopy CLI reading and
writing v3 (from `CONNECTIONS_V3_MIN_CLI`). A machine signs its v3 writes with its own key, so a v3
share reaches only machines whose key can sign (`sharing.signs_v3`, said to the owner per candidate
as `v3_why`): an RSA key held in memory (software, DPAPI, sealed by a Secure Enclave / TPM) or,
with no RSA key, a software P-256 key. **Deferred**: a signing key for cloud runners, whose RSA
and P-256 keys are KMS `ENCRYPT_DECRYPT` / `KEY_AGREEMENT` keys that cannot sign; until then a
connection that reaches a cloud runner stays v1.

## Out of scope

- Post-quantum (deferred by the decision; `ecdh-es+mlkem1024` stays dormant and readable).
- DPoP (`ES256` from device keys) and passkeys: authentication, not encryption at rest; DPoP keys
  in hardware stay P-256. Software DPoP keys may be RSA (`PS256`), below.
- The listen relay (`relaycrypto.py`): in transit only, P-256; same registry later.
- Writer MACs on v1 connection envelopes (static-static ECDH + HMAC): authentication only; v3
  replaces them with a signature (§ Connections v3).
- Attestation of `ecdh_store`.

## Code map

| Piece | Server | Browser |
|---|---|---|
| Registry | `apps/common/crypto_registry.py` | `frontend/src/vault/registry.ts` |
| Policy | `apps/common/crypto_policy.py` (`CRYPTO_POLICY`) | — (the server refuses; writers will read `preferred`) |
| Vault wraps | `zk.check_key_wrap`, `vault_engine.check_wrap_for` | `registry.unwrapKey` (`agentVault.ts`, `endorsements.ts`, `conversationCopies.ts`) |
| Sealed values | `zk_seal.check_sealed_value`, `open_for` | `registry.openSealedValue` (zks1 / zks2 / zks3) |
| Endorsements | `zk_endorse.verify_v3` | `registry.verifyEndorsement` (v1 / v2 / v3; `trust.ts`, `connectionShare.ts`) |
| Conversations | `conversation_keys` (`ensure_key`, `envelope` → cc3 / cc1, `wrap_for`, `check_person_wrap`, `reader_key`); `private_attachments` | `sealedChat.ts` (`newConversationKey`, `wrapConversationKey`, `keyForEnvelope`), `sealedFiles.ts` (cf3 / cfb3 writer) → `registry` (cc1 / cc2 / cc3, cf1-3, cfb1-3) |
| Conversation-key rotation | `key_rotation.py`; `SessionKey.version`, `SessionKeyWrap.version` | `conversationRotation.ts`; `ChatPeople.tsx::RotateKey`; resumed by `ChatPage.tsx` |
| Rotation campaigns | `apps/agents/credentials/rotation_campaigns.py`; `RotationCampaign`, `RotationItem`, `Vault.kem_floor`; `api_rotation_campaigns.py`; `manage.py rotation_campaign` | `campaignRotation.ts`, `useCampaignRotation.ts` (`AgentZkSection.tsx`, `VaultPage.tsx`: rotate on open), `agentVault.ts::targetOf` (`blocked`), `ChatPage.tsx` (a conversation) |
| A person's RSA key | `zk.checked_rsa`, `zk.add_rsa_key`, `zk._settle_rsa`; `POST /api/vault/keyset/rsa` | `keysetV3.ts` (binding, v3 seals, stash); `userKey.ts::settleRsaKey` (made at unlock), `userKeySetup.ts` (made with a new keyset) |
| A machine's RSA key | `api_device_keys.checked_rsa`, `set_rsa`; `RunnerDeviceKey.rsa_*` | `DeviceKeysTable.tsx` ("adding an RSA key") |
| Cloud runners' and fleets' KMS RSA keys | `runner/ec2/ecdh-kms.cfn.yaml` (`RsaKey`, `Unit<i>RsaKey`), `kms_broker.py` (`rsa_public_key`, `decrypt`), `cloud_runner.runner_rsa_kms_key`, `_kms_rsa_public_key`; `fleet_rsa.py`, `RunnerFleet.rsa_*`, `RunnerFleetTree.rsa_*` | `FleetRsaKeys.tsx`, `RunnerFleetTreeApprovePage.tsx` |
| Endorsements v3 | `zk_endorse.add` (`v: 3`), `_row`; `AgentVaultEndorsement.key_alg` / `sig_alg` | `endorsements.ts::endorseRsa` (made with each machine endorsement); `trust.ts::assess` (`sealTo[].rsa`) |
| Coverage | `apps/system/crypto_coverage.py`, `manage.py crypto_coverage` | — |
| Connections v3 | `wire_v3.py`, `server_key_rsa.py`, `server_tokens._check_writer_v3` / `_seal_v3`, `recipients.recipients_v3` / `writer_provable_v3`, `sharing._check_statement` / `_check_envelope_v3` / `v3_ready`, `tokens.check_write`, `canopy_release.CONNECTIONS_V3_MIN_CLI` | `connectionShare.ts` (`planV3`, the v3 writer and reader), `connectionShareV3.ts`; `ConnectionsPanel.tsx` (badge, re-share) |
| Specs | `docs/vault/zk-v3/`, `docs/vault/chat-v3/`, `docs/vault/connections-v3/` | vectors run in `registry.test.ts` |
