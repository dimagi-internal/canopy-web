# Giving cloud runners and fleets their RSA-4096 keys (KMS)

Every stored wrap of a vault key ends up RSA-4096 (`docs/architecture/vault-crypto.md` § A machine's
keys). A cloud runner or fleet keeps its ECDH key in AWS KMS, so its RSA key is in KMS too: an
`RSA_4096` `ENCRYPT_DECRYPT` key beside each ECDH key in the same `<stack>-ecdh` stack
(`runner/ec2/ecdh-kms.cfn.yaml`), which only that runner's instance role may `kms:Decrypt` with
(`RSAES_OAEP_SHA_256`). The private key never leaves KMS.

How each kind of box uses it:

- **A single box** (no `Runners`): the canopy CLI (0.2.989 or later) finds the key by
  `alias/canopy-runner-rsa/<role name>` (or `$CANOPY_KMS_RSA_KEY`), pins it in
  `~/.canopy/device-key/kms-rsa.json` and registers it beside the ECDH key on its keeper pass
  (`canopy vault zk keep`, every few minutes). From then on `cloud_runner.py` sends it with the
  box's own enrollment (`enroll_aws_device_key`, `rsa_store` `aws-kms`).
- **A box of several runners, and a fleet member's runners**: each runner's key is behind the
  root-only broker (`runner/ec2/kms_broker.py`, ops `rsa_public_key` and `decrypt`), which uses
  only the key `runners.json` names for that runner's uid (`rsa_kms_key`,
  `alias/canopy-runner-rsa/<role name>[/<runner id>]`, written by `--setup-runners`). The CLI on
  the runner registers it on its keeper pass (`rsa_store` `kms-broker`).
- **A fleet**: canopy-web records the fleet's (and each tree's) RSA key on the fleet
  (`apps/harness/fleet_rsa.py`) and gives it to every member's device key.

Everything works without the keys, which is where production starts: a runner registers its ECDH
key only, the broker answers its RSA ops "no RSA key", and a fleet with no RSA key approves, signs
charters and verifies exactly as before.

## Approvals

The approval is the ECDH key's, once:

- A box that is already approved and **adds** an RSA key keeps signing in and reading with its
  approved ECDH key. Its RSA key waits for one approval, shown on Settings → Your runners →
  Device keys as "adding an RSA key" (`RunnerDeviceKey.rsa_waiting`), and mailed to its owner.
- A **new fleet** asked for with its RSA key has it approved by the fleet's one approval; a new
  tree likewise by the tree's.
- An RSA key **added to an approved fleet** (`fleet.sh up` after the stack made it) waits for the
  fleet owner's approval on the fleet's page (Settings → Topology → Fleets → the fleet → RSA keys);
  a tree's for an admin of that tree's root, on the tree's approve page. Compare the fingerprint
  `fleet.sh` printed from KMS with the page's first. Until then the members keep reading with
  their ECDH key.

- A **fleet charter** signed before the fleet had an RSA key: once the RSA key is approved (above) and the
  fleet's runners have a canopy CLI that vouches (`fleet_vouch`), a member vouches for it on its next keeper
  pass and the charter's signer gets one approval in canopy ("Your cloud machines have a new key") covering
  every organisation they approved the fleet for. There is nothing to run or compare. Until it is approved,
  keepers wrap P-256 to the fleet, unless a trusted person endorsed its RSA key for that agent.

## Steps

Prerequisites: canopy-web deployed with this change, and the runners on canopy CLI 0.2.989 or
later (`manage.py crypto_coverage` → `rsa.runners.reads_v3`).

1. **Update the boxes' broker and runner code.** `update_runner.sh` (or the box's own auto-update)
   installs the new `kms_broker.py` and `cloud_runner.py`. On a box of several runners, restart
   `canopy-runners.service` (it rewrites `runners.json` with each runner's `rsa_kms_key`) and
   `canopy-kms-broker.service`. Without the new broker the RSA ops are "unknown op", and the runners
   enroll without RSA keys, as before.
2. **Update each `<stack>-ecdh` stack.** For a box, re-run `runner/ec2/up.sh` exactly as it was last
   run (same `--name`, same `--runners`): it deploys `ecdh-kms.cfn.yaml` with the runner slots it
   already has, and the new `RsaKeys` parameter defaults to `true`. By hand, the same is
   `aws cloudformation deploy --stack-name <stack>-ecdh --template-file ecdh-kms.cfn.yaml
   --parameter-overrides RunnerRoleArn=<role arn> Runner1=… Runner4=… RsaKeys=true
   --no-fail-on-empty-changeset`, the `Runner<i>` values exactly as the stack has them (a changed
   slot swaps keys). The update only ADDS keys and aliases; the ECDH keys are not touched and the
   instance is not replaced (it is not in this stack). For a fleet, run `runner/ec2/fleet.sh keys --name <name>`:
   it updates `canopy-fleet-<name>-ecdh` the same way, keeping its tree slots, and touches
   nothing else (not the fleet's own stack, its members or its bounds). `fleet.sh up` with the
   fleet's usual arguments does it too, but also redeploys the fleet.
3. **Fleets: record the keys.** The same `fleet.sh keys` (or `up`) reads the fleet's and each tree's RSA key from
   KMS with your AWS login, prints their fingerprints, and sends them to canopy-web
   (`POST /api/harness/runner-fleets/{id}/rsa-key`, and the tree offers). It prints where each
   waits for approval.
4. **Approve.** Each box's RSA key appears on its device key as "adding an RSA key" within one
   keeper pass; its owner approves it (one passkey touch). A fleet's and each tree's, on the pages
   above.

## Checking it worked

- On a single box: `~/.canopy/device-key/kms-rsa.json` exists (`provider` `aws-kms`, the key's
  ARN), and `canopy vault device` shows the RSA kid and that it is registered.
- On a box of several runners: `/etc/canopy-runner/runners.json` has `rsa_kms_key` for every
  runner; `journalctl -u canopy-kms-broker` says how many runners have an RSA key; a runner's
  `canopy vault device` shows its RSA kid.
- In canopy-web: the device key shows an RSA key (Device keys), and
  `manage.py crypto_coverage` → `rsa.machines` counts it under `approved`, with `by_store`
  `aws-kms/aws-kms` (a single box, a fleet member) or `kms-broker/kms-broker` (a runner behind the
  broker). A fleet's page lists its RSA keys as Approved.
- In AWS: `aws kms get-public-key --key-id alias/canopy-runner-rsa/<role name>` answers
  `KeySpec` `RSA_4096`, `KeyUsage` `ENCRYPT_DECRYPT`; the stack's outputs carry `RsaKeyArn` (and
  `Runner<i>RsaKeyArn` per slot).

## Rolling back

- **Stop making new keys:** deploy the `-ecdh` stack with `RsaKeys=false`. The keys and aliases
  already made are **retained** (`DeletionPolicy: Retain`), and so are the wraps to them: a vault
  key sealed to a deleted RSA key is lost, so never schedule one for deletion while any wrap or
  sealed entry names its kid (`crypto_coverage`).
- **Stop a runner using its RSA key:** leave the RSA key unapproved (a waiting RSA key receives
  no wraps); once approved, there is no removing just the RSA key — revoke the device key and
  re-enroll the box.
- **Code:** reverting `kms_broker.py` makes the RSA ops "unknown op" again (runners then hold no
  RSA key, and wraps already made to it wait until it is back); reverting `cloud_runner.py` only
  stops it re-sending the key, which the CLI's keeper still registers.

## Not done here

- A runner invitation (`up.sh`) does not carry the RSA key yet, so a NEW box's RSA key is one
  approval after its pairing ("adding an RSA key"), not part of the pairing's.
