# Canopy cloud runner on EC2 (CloudFormation)

Infrastructure as code for the EC2 machines that run agent turns. A box pairs with canopy-web as a
**`kind=cloud`** runner, claims queued `Turn`s it may take, runs each in an agent CLI (Claude Code over ACP by
default, `claude -p` as the fallback: `RunnerExecutor`), streams the output into the turn's ledger and
transcript, and finishes the turn. What happens to one turn from start to end is
[`docs/architecture/turn-lifecycle.md`](../../docs/architecture/turn-lifecycle.md).

This file is for the person operating a box. How things work is in `docs/architecture/`: the control plane in
`runners.md` and `runner-routing.md`, updates in `runner-updates.md`, plain jobs in `runner-jobs.md`, fleets in
`runner-fleets.md`, sign-in in `runner-credentials.md`; each agent's own Unix user is `docs/runbooks/turn-users.md`.

`runner.cfn.yaml` declares everything (instance, security group, IAM role, key pair). The box configures itself
with **cloud-init** and holds no secret in its template: what it needs is opened from canopy vaults with its own
key (§ Where secrets live).

## Files
- `runner.cfn.yaml` — the whole stack (instance + SG + IAM role + key pair + cloud-init).
- `cloud_runner.py` — the self-contained (stdlib-only) runner. `up.sh` publishes it to Secrets Manager as the first-boot seed (`seed.py`: a manifest + parts); after that the box updates itself from git (`docs/architecture/runner-updates.md`).
- `kms_broker.py`, `aws_broker.py`, `job_broker.py`, `turn_broker.py` (on `broker_base.py`): the root services a runner asks for what its own user may not do: derive with its KMS key, get read-only AWS keys, start a plain job, start a turn as its agent's own user. Each module docstring is its spec.
- `_lib.sh` — what the three lifecycle scripts must agree on: the runner-name → stack mapping and the seed's secret names.
- `seed.py` — builds the first-boot seed (manifest + ≤60 KB parts, sha256-checked on the box).
- `prune_caches.py` — bootstrap step 4b: drops plugin-cache versions nothing has installed, and npm/uv download caches.
- `update_runner.sh` — the auto-updater, on a 30-minute systemd timer; read from the canopy-web clone, so it ships by deploy like everything else (`docs/architecture/runner-updates.md`).
- `bootstrap_agents.sh` — idempotent bootstrap of the BOX (tooling, gog's keyring, the canopy plugin + CLI, Claude Code itself, caches); each agent is prepared by canopy's `canopy agent prepare --runner`. Runs ON the box, from the runner's own `canopy-web` clone (`RUNNER_SRC_DIR`) — not baked into the template. See "Bootstrap" below.
- `secrets.sh` — put/update this runner's secrets in Secrets Manager (values read from a file/stdin, never shell history).
- `up.sh` — preflight every one-time prerequisite, publish the seed, `cloudformation deploy` (updates via a reviewed change set); pulls the private key from SSM for SSH; invites a new box to pair (prints the approve link) and waits for it.
- `wire.sh` — operator-side: stage the fresh runner's credential bundle, wait for the box to prove one credential works, retire its predecessor, swap agent assignments onto it, optionally drill it. `--standby` instead adds it as a DISABLED row and touches nothing else; `--test` stages credentials, waits for the proof and stops. Run this after `up.sh`.
- `fleet.cfn.yaml`, `fleet_template.py`, `fleet_slots.py`, `fleet.sh` — a runner FLEET: an Auto Scaling group with a warm pool whose members join on AWS's word under one passkey approval and whose size canopy-web sets (see "Runner fleets").
- `down.sh` — delete the stack, remove the SSH key, retire the runner row (dropping every route to it); `--keep-runner` for a recycle, `--purge-secrets` to also remove the shared secrets.

`*.pem` and the rendered template are gitignored.

## Lifecycle — commands only

Every runner is identified by its **name** (`Runner.name` in canopy-web); the stack
is derived from it (`_lib.sh`): `cloud-ec2-1` → `canopy-cloud-runner` (the live box,
and what every script means with no `--name`), `cloud-ec2-<x>` → `canopy-cloud-runner-<x>`.
Pass `--stack` to override.

`up.sh`, `wire.sh`, `down.sh` and `fleet.sh` sign in with the workbench token of the person
running them, so they run in that person's own terminal. In an agent's session they stop before
they read the token or call anything (`_lib.sh`, `refuse_in_agent_session`); a new script that
reads that file must do the same (`tests/test_person_token_scripts.py`).

**Replace / rebuild the live box** (the new box takes the old one's slots):
```bash
cd runner/ec2
aws sso login --profile labs      # you, once per session
./up.sh                           # stand up the box (refuses to touch a RUNNING instance — see below)
./wire.sh --drill                 # stage creds, retire the predecessor, swap its rows/rules/orders
                                  # onto the new box, drill it (non-zero exit unless all PASS)
```

**Before terminating a box that holds sessions**, mark it leaving
(`POST /api/harness/runners/<id>/leave` with `{"to_runner": "<new box>"}`, or the
`leave_runner` MCP tool) and wait until `GET …/leave` says `done`: its sessions move
to the new box as their turns end, carrying their work. A run still going after 30
minutes (`time_limit_minutes`; 0 for no limit) is stopped and carries on there
(`docs/architecture/runner-leaving.md` § A runner leaving).

**A new box pairs by invitation and holds no PAT.** Creating a stack needs
`--workspace <slug>` (the workspace it pairs into; up.sh lists yours when it is
missing). Once the stack's instance role exists, `up.sh` uses YOUR workbench token
to create a pairing invitation for that role and name (with the `<stack>-ecdh` KMS
public key), prints `approve: <link>` (also emailed to you) and waits up to
`--approve-minutes` (default 30) for the box to pair. Open the link and approve with
one passkey touch; only you, the invitation's creator, can, and no token can. The
box proves its instance role at `POST /api/harness/runners/pair-by-role`, becomes
your runner in that workspace with its role as an approved device key, and signs in
keyless from then on. `up.sh` records `<stack>-invitation.json` (`{id, runner_id}`),
from which `wire.sh --name` takes the runner id. An invitation expires after an hour;
re-run `up.sh` for a new one. An update of a stack whose runner exists needs no
invitation: a replaced instance re-attaches by its role. Flow and rules:
`docs/architecture/runner-credentials.md` § How a runner signs in.

**A second box, proven without routing any work to it:**
```bash
./up.sh   --name cloud-ec2-test --workspace dimagi --standby # stack canopy-cloud-runner-test; claims no
                                                             # repo or chat turns (RunnerProjects='', RunnerSessions=0)
./wire.sh --name cloud-ec2-test --standby --agents ada,eva --drill
                                                             # DISABLED row for ada+eva only, wait for the first
                                                             # bootstrap, drill ada+eva; nothing else touched
./down.sh --name cloud-ec2-test                              # delete the stack + key, retire the row
                                                             # (which deletes its assignment rows), verify none remain
```
`--standby` refuses an agent that **follows its workspace's runner order**: giving it a
row of its own — even a disabled one — would replace that order with a list holding
no enabled runner. Drill such an agent by adding the box to the workspace order.
Promote a proven standby by enabling its row on the agent's Settings → Runners.

**A test box that serves nothing until a chat is put on it** (`--test`):
```bash
./up.sh   --name cloud-ec2-fork --test --workspace canopy [--projects canopy-web,connect-labs]
                                  # directed-only (its invitation pairs it directed), RunnerSessions=1, RunnerAgents='',
                                  # RunnerProjects=--projects (default canopy-web), RunnerWorkspace=canopy
./wire.sh --name cloud-ec2-fork --test
                                  # discover it, stage its credentials, wait for one to answer
                                  # (--probe-minutes), stop: no retire, no assignment, rule or
                                  # workspace-order change, no --agents. Prints the chat URL.
./down.sh --name cloud-ec2-fork
```
A directed-only box (`Runner.directed`, a setting on its runner page) claims only turns pinned to it and
chats bound to it — never routed agent work, a repo turn, an unbound chat or an
inherited workspace order, even where a list names it. It stays session-capable,
so the chat "Run on" picker offers it ("directed only"): start a chat on it and the
chat binds to it. `--test` refuses the live name and needs `--workspace`;
`--workspace <slug>` (→ `RunnerWorkspace`) also works on any other `up.sh` run.

**Tear down** (it bills hourly): `./down.sh [--name X]`. It finds the stack from the
machine canopy-web says the runner is on (a renamed runner's name no longer gives its
stack), deletes it with its key and observe-grant stacks, then retires every runner row
on that machine — only a row that has STOPPED heartbeating, so a same-name
replacement that is still alive is never touched — then checks no agent's list or
rules still name it. Secrets stay (they are shared by every runner stack), and so do the
box's KMS keys: it prints the command that schedules each. It does not back up the disk —
the runner's `scratch` health check lists git work that exists nowhere else.

**Before it deletes anything** it asks canopy-web which vault values and lent tokens only
this machine can open (`GET /api/harness/runners/{id}/sole-holdings`), lists them by agent and
name, and stops. A new box has new keys, so they are gone with this one, with `--keep-runner`
too. First let another running machine get a copy (route the agents to it as well and wait a few
minutes), or pass `--accept-loss` and have each one given again. `wire.sh`, when it retires the
box it replaces, and `fleet.sh down` / `up --remove-tree` stop the same way.

**Which Claude credentials a new box gets: none, until its owner signs it in.** A
box's tokens and API keys live only in a vault its own device key opens (see
`docs/architecture/vault.md`); canopy-web keeps their names and order, never a value.
So `wire.sh` copies nothing and holds nothing: it gives the new box its own vault
(`POST /runners/<id>/vault`), or with `--vault <id>` attaches one the box shares
inside its isolation boundary, and prints the box's Credentials tab
(`/w/<ws>/runners/<id>/credentials`). There the owner clicks **Make its key**
(one passkey touch) and then **+ Token** (a `claude setup-token` sign-in the box
runs and seals itself) or **+ API key** (sealed in the browser). `--credential-from`
is refused: credentials are never copied between boxes. A full login is signed in
on the same tab ("+ Add a login"); its refresh token rotates, so it never travels.

**A credential has to work before anything routes to it.** The box probes each
credential with one short prompt (`claude.probe.<label>` health checks, see
`docs/architecture/runners.md`). `wire.sh` waits up to `--probe-minutes` (default
15 — long enough to sign the box in; `0` skips) for a probe to be `ok`, prints every
probe, and when none is, exits 3 with the Credentials link before it retires, swaps
or adds anything.

**Finding the new box.** `wire.sh --runner-id <uuid>` skips discovery. Otherwise it
takes the cloud runner with that name that is online, heartbeated within the last 2
minutes, and has **no credential staged**
(`GET …/credential/status`: no token, no API key, no signed-in login), most recent
heartbeat first — a box waiting for its bundle already heartbeats (online, not ready),
so it is found by what it lacks. `wire.sh --agents ace,echo` narrows which
agents' lists a (non-standby) wire swaps. `wire.sh` waits up to 15 min for the box to
pair (`--discover-minutes`) and, with `--drill`, up to 40 min for its first bootstrap
before drilling — a drill fired earlier just queues behind the bootstrap.

**A box that serves no agents prepares none.** `bootstrap_agents.sh` provisions what
`GET /runners/{id}/agents` answers, an empty list included ("this box serves no agents
yet"); only no answer falls back to the registry.

Watch it come up / work:
```bash
ssh -i canopy-cloud-runner-test-key.pem ubuntu@<ip> 'journalctl -u "canopy-runner*" -f'
# cloud-init progress: ssh ... 'sudo cat /var/log/cloud-init-output.log'
```

### One-time human steps (checked up front, never discovered mid-build)
Nothing in a build needs a human EXCEPT these, each done once and then reused by
every box. `up.sh`/`wire.sh` check each before writing anything and print the fix:

| prerequisite | checked by | fix |
|---|---|---|
| AWS SSO session for `labs` | `up.sh`, `down.sh` | `aws sso login --profile labs` |
| operator token `~/.claude/canopy/workbench-token` authenticates (checked first, before AWS) | `up.sh`, `wire.sh`, `down.sh` | `/canopy:canopy-web-pat-mint` |
| a NEW box's workspace (`--workspace <slug>`, one you belong to) | `up.sh` (lists yours) | pass `--workspace`; an update keeps the stack's own `RunnerWorkspace` |
| approving the new box's pairing invitation (one passkey touch) | `up.sh` (prints the link, waits `--approve-minutes`, default 30) | open the `approve:` link; it is also emailed to you |
| a Claude credential in the new box's vault | `wire.sh` (waits for a probe) | the box's Credentials tab (`wire.sh` prints it): Make its key, then + Token / + API key |
| per agent: GitHub delegation (owner's token) | `wire.sh` | agent Settings → External accounts → GitHub (the owner) |

## Where secrets live, and which key reads them

Every secret an agent uses is in a **canopy vault**, zero-knowledge: canopy-web stores
ciphertext and the copies of each vault's key, wrapped to the people and machines the
vault lists. There is no other secret store.

| what | vault | the box opens it with |
|---|---|---|
| what every agent in a tenant shares (the `canopy` / `canopy-web` gog OAuth **clients**) | a **workspace vault** attached at the tenant's root (Dimagi's is "Shared"), layered under each agent's own | this box's device key's copy of that vault's key |
| an agent's own secrets (its `canopy-pat`, `gog-token`, its `.env` values) | the **agent's vault** | this box's copy of the agent's vault key |
| a token a person delegated to the agent (its GitHub token) | the agent's vault, entry marked `delegated`, sealed to the machines that run it | its device key, from the resolve's own `delegated` field |
| the box's own Claude login | the **runner's vault** | its device key |

Set them on the vault's page (`/w/<ws>/vaults/<id>`), the agent's **Settings →
Credentials**, and **`/supervisor` → Runners → the box**.

## Is it healthy? (no shell needed)

Open `/supervisor` → **Runners** → the box. The **Health** panel is the box's own
report of which features work, sent on every heartbeat; the list shows a red/amber
`N issues` chip when anything is off. Checks the cloud runner makes:

| check | fails / warns when |
|---|---|
| `code_clone` | the runner's own clone (`RUNNER_SRC_DIR`, default `/opt/canopy-runner/src`) could not be synced to its deployed sha (warn: no build-info sha, so it tracks origin/main) |
| `packages.transcripts` | `canopy_transcript` did not import — chat sessions write no durable rows |
| `packages.inbox` | `canopy_runner` did not import — the box reads no mail; the Gmail doorbell does nothing |
| `packages.acp` | (`RUNNER_EXECUTOR=acp` only) `canopy_acp` did not import — no stop, turns fall back to `claude -p` |
| `acp_adapter` | (`RUNNER_EXECUTOR=acp` only) the ACP adapter turns start is not the version the box's code pins (warn; the detail names both), or none is installed (fail) |
| `bootstrap` | `bootstrap_agents.sh` exited non-zero or did not run |
| `claude.credentials` | 0 credentials (fail) or 1 (warn: a usage cap stops every agent here) |
| `claude.version` | `claude --version` does not run |
| `canopy.cli` | the canopy CLI did not run (fail) or is behind the marketplace plugin (warn) — Refresh |
| `plugins` | an installed plugin still lags the clone it is installed from `PLUGIN_REFRESH_GRACE_SECONDS` after that clone moved (the reason is in `~/.claude/canopy/fleet-update.log`), or the installed canopy plugin is older than canopy's release (warn). Ok or not, the detail names each installed version and which were compared with their clone, e.g. `canopy 0.2.920 · ace 0.13.2204 · nova 1.2.0 (the rest current with their clones; nova not compared: no clone)` |
| `disk` | root volume ≥ 80% (warn) / ≥ 90% (fail) — the runner sweeps scratch and prunes caches on its own, beside running turns too; a fail that stays is not scratch: grow `VolumeSize` (§ Disk) |
| `scratch` | the disk sweep kept an old dir in `/tmp` or `WORK_DIR` because it holds work that exists nowhere else (uncommitted, or commits on no remote) — push or discard it; nothing else needs doing (§ Disk) |
| `clones` | an agent's (or project's) clone cannot fetch its origin and is older than `CLONE_STALE_SECONDS` (30 min): new chat sessions are cut from it and run STALE skills/CLAUDE.md. A private repo needs the agent's GitHub delegation (the runner fetches with it in its own git process, never in a confined turn's env) |
| `github.<slug>` | the agent's owner has lent no GitHub token, or it is expired / cannot open a PR on the agent's repo — the OWNER sets it at the agent's Settings → External accounts → GitHub; checked at boot, so Refresh (or wait for the next bootstrap) to re-check |
| `env.<slug>` | the agent's `~/.<slug>/.env` could not be resolved from its Canopy vault when a turn was claimed (the CLI's reason in the detail) — turns run on the last good values, which may be stale. Fix the vault; the next claim after `AGENT_ENV_TTL_SECONDS` (300) retries |

Which plugin versions a turn actually ran with is on the turn, not the runner: after the claim
installs the agent's pulled clone and before Claude starts, the runner reads its plugin cache
and sends `{plugin key: {version, sha}}` with the turn's finish, kept as `Turn.loaded_plugins`
(first write wins; `{}` means not recorded — an older runner or a laptop — and is never
inferred). It is on `TurnOut` and the turn's row in the session info panel.

Per-agent results (mailbox, secrets from the Canopy vault — `env_ok`, with the CLI's own
reason in `detail`) stay on `GET /api/agents/{slug}/readiness`. A readiness
**drill** (the Drills panel, or `POST /api/harness/runners/{id}/drill`) is still
the end-to-end proof that an agent can run a turn here and reach canopy-web.

**Refresh** (the button on the Health panel, or `POST /api/harness/runners/{id}/refresh`)
asks the box to re-run its bootstrap at its next idle moment: it restarts itself,
which pulls the canopy plugin + CLI and each agent's clone, re-injects secrets and
updates Claude Code (into `~/.local`, which shadows cloud-init's frozen copy in
`/usr`). The box also refreshes itself once its last bootstrap is 24h old, and
never restarts itself twice within 30 minutes. The request stays pending until
the box reports a newer bootstrap.

**The runner has its own clone** (`RUNNER_SRC_DIR`), never `/opt/canopy-web`, which agent turns can reach: a turn
that left that one on a local branch would stop the runner loading its packages. The runner's clone is RESET on
every start (never merged into) to the commit in `build-info.json`, so the packages always match the
`cloud_runner.py` running them and a rollback rolls them back too. A box with no stamp tracks origin/main (its
`code_clone` check warns). A clone that cannot sync is still loaded as it was. `/opt/canopy-web` is the
auto-updater's, which only `git show`s from it; its hooks refuse commits there (`pre-commit`) and worktrees made
from it (`post-checkout`), naming the right command.

**Where turns work on a repo.** Every checkout a turn works in is its own
worktree of one shared bare clone per repo (`$WORK_DIR/repos/.clones/<owner>.<repo>.git`),
keyed by the conversation, or by the turn when there is none:

- a project turn (a repo, no agent) starts IN its worktree of that repo;
- any other turn runs `cd "$(canopy-repo-worktree <repo>)"` (`owner/name`, or a bare name for its agent's own organisation), the helper
  bootstrap installs in `~/.local/bin`, to get its own checkout of a repo that
  is not its agent's. A turn run as its agent's own user cannot see that folder: it has the same command from
  the shared toolchain (`shared_env.py`), which makes the clone and the checkout as that user, with the turn's own
  GitHub login, under `$WORK_DIR/repos` in that agent's home. `--sweep-home` clears it under the same 7-day rule (§ Disk).

A clean worktree on a detached HEAD is brought forward to origin/main on its next
use; one with local changes, or on a branch, is left alone.

## Bootstrap (agent-fleet provisioning)

The runner runs `bootstrap_agents.sh` once per service start, after `fetch_and_stage_credential()` has opened its
Claude credentials (the order matters: `bootstrap_agent_fleet()`'s docstring). The script is idempotent and
best-effort per agent: one agent's problems log loudly but do not stop the others, nor the runner from claiming.

**The script prepares the BOX; canopy prepares each AGENT** (canopy
`docs/architecture/agent-setup-lifecycle.md`). Steps: (1) install/verify `uv`, the
`canopy` CLI (a `uv tool`), `gog` (latest Linux release), `gh`/`claude`/`git`;
(2) gog's keyring backend = `file` (headless Linux has no OS keychain) and the roster
from canopy-web (`AGENT_SLUGS` only offline); (4) the `canopy` Claude plugin, Claude Code
and the CLI brought current — BEFORE (3), because the CLI is what prepares the agents;
(3) per agent, `canopy agent prepare --runner --slug <s>` — the ONE implementation,
shared with laptops: credentials from canopy-web (`/credentials/resolve`, with this box's
token), clone/pull the repo canopy-web records into `$AGENT_ROOT/<slug>`, write
its `.env` from the agent's Canopy vault (`env_ok`), its plugin and required plugins
(node deps, key files), `bin/<slug>-setup`, the Gmail client and the NEWEST of the
vault's and canopy-web's token, a real gmail call (`mailbox_ok`, `turn_ready`), then the
readiness report (`GET /api/agents/<slug>/readiness`); (4b) prune caches; (5) summary.

Bootstrap is the FIRST writer of `~/.<slug>/.env`, not the only one: when a turn is
claimed, the runner runs `canopy cred sync` for that agent (its own key, the vault
canopy-web records; at most once per `AGENT_ENV_TTL_SECONDS`, default 300) — the same
command an agent session runs at start — so a value changed in the agent's vault
reaches its next turn without a restart. A failed refresh keeps the last good file and
reports `env.<slug>` on the runner's health. An agent this box has never seen is
prepared on its first claim, alone (`prepare_agent`).

**Agent turns run in their own worktree of the agent's clone.** A turn whose target
resolves to an agent with a clone under `$AGENT_ROOT/<slug>` runs in a
worktree of it at `WORK_DIR/agents/<slug>/<turn>` (the clone is freshly `git
pull`ed at claim), not in a throwaway scratch dir — so it sees the agent's real
config and skills, and two concurrent turns for one agent no longer share a
working tree. The clone's git-ignored files (`.env`, `node_modules`, local
settings) are symlinked in. A clean worktree is removed when the turn finishes;
one with uncommitted work or an unpushed branch is kept and logged, and swept
after a day once clean. Where each turn's CLI session ran is recorded, so a chat
reply can resume it and the stream tail can find its transcript. State an agent
keeps across turns that is neither tracked nor ignored belongs in `~/.<slug>/`.
Project/session turns, and an agent bootstrap hasn't reached yet, keep their own
`WORK_DIR` directories.

**Updating bootstrap logic** is a deploy, like the runner's own code: `bootstrap_agents.sh` is one of the paths the
deployed sha covers, and the box runs it from its clone.

## Chats, transcripts and resume

- **Chat turns are on by default** (`RunnerSessions=1`; `--standby` sets 0). It is what makes the box declare
  `capabilities.sessions`, without which `claim_next_turn` gives it no chat turn. Capabilities are re-sent at every
  start, so a change needs a restart, never a re-pair (which would orphan its `RunnerBinding`s).
- **A chat's durable record is its rows**, posted with transcript ordinals to
  `POST /runners/{id}/session-stream` (`_post_stream_rows`) while the turn runs and once more at its end. The
  turn's `TurnEvent` ledger is a live, lossy stream, never the record.
- **The raw transcript** goes to `POST /api/harness/turns/{id}/transcript` from the `claude -p` executor
  (`run_claude`) only. Batches are cut by bytes, not lines, because the server refuses a request over
  `TRANSCRIPT_APPEND_MAX_BYTES`; a background thread flushes a quiet stream (`TRANSCRIPT_FLUSH_SECONDS`); a line too
  large to send becomes a `canopy_runner_line_dropped` marker; each batch's `batch_id` is scoped to the turn and
  attempt, so a retry never collides with an earlier attempt. **A transcript failure never fails the turn.**
- **Every turn of one chat runs in the same directory** (`WORK_DIR/sessions/<chat session id>`, never keyed on the
  turn): Claude Code finds a session to resume by a directory name made from the cwd, so a session made under one cwd
  is invisible under another. `_resume_target_exists` checks the transcript is there before resuming, and starts
  fresh if it is not.
- **A resume is retried fresh once, and only if it produced nothing.** After any output a failure is the task's own:
  running it again under a new session would repeat its work.
- A binding is reused only by the runner AND host that recorded it (`RunnerBinding.reusable_by`), so a new
  instance never "resumes" a session it never ran.

## Device binding: how a box proves itself

An agent's credentials are resolved only for a request
carrying a proof from an APPROVED device key of a runner it routes to. A runner
on a box that runs several signs with a software key in its own home (§ Several runners on one machine). A box of
one runner has no Secure Enclave or TPM, so its key is its **instance role** (`kind=aws-iam`):

- **At start** `cloud_runner.py` reads the role's credentials from IMDSv2, sends ONE
  `sts:GetCallerIdentity` to learn the role ARN, and registers it:
  `POST /api/runner-device-keys/` `{runner, kind: "aws-iam", role_arn, label, proof}`.
  The log says `device key: PENDING — approve … <approve_url>` until a person approves it in
  canopy-web (passkey step-up). Idempotent on every restart. Opt out: `CANOPY_DEVICE_KEY=0`.
- **Every resolve** carries `X-Canopy-Aws-Proof`: standard base64 of
  `{method: "POST", url: "https://sts.amazonaws.com/", headers, body:
  "Action=GetCallerIdentity&Version=2011-06-15"}` — a SigV4-signed request that is never
  sent. `X-Canopy-Proof-Htu` (the resolve URL, no query) and `X-Canopy-Proof-Iat` (unix
  seconds) are among its SIGNED headers. canopy-web replays it to its own pinned STS
  endpoint; the ARN AWS answers with must be the approved role.
- The same proof goes on the canopy CLI's resolves on the box (`canopy agent prepare
  --runner`, `cred sync`): enrollment writes canopy's cache (`~/.canopy/device-key/
  aws-iam.json` + `status.json`) and canopy's `device_key_aws.py` signs identically.
- The signer is stdlib (this file must stay stdlib-only); `tests/test_aws_device_proof.py`
  checks it byte-for-byte against botocore's `SigV4Auth`. Each stack has its own
  `RunnerRole`, so approving a role approves exactly that box.
- **Zero-knowledge vault.** A role cannot do ECDH, so the box also holds a software
  ECDH key (`~/.canopy/device-key/ecdh.pem`, 0600) that a ZK agent's vault key is wrapped
  to. `cloud_runner.py` stays stdlib-only: it asks the canopy CLI to make it
  (`canopy vault device --ecdh-jwk --kind aws-iam` → the PUBLIC JWK) and sends it as
  `ecdh_public_jwk` in the same enrollment (adding it to an approved key needs
  re-approval). It never decrypts: a ZK agent's values are opened by the canopy CLI on the
  box (`agent prepare --runner`, `cred sync`). A 409 `zk_wrap_missing` is a failing
  `zk.<slug>` health check — an admin must grant this runner's device.

## Vault standard

Which key reads which vault is § Where secrets live; this is about names. An agent's values are named entries in its own Canopy vault
(e.g. `gog-token`, `canopy-pat`), and fleet-wide ones (`gog-oauth-client`,
`canopy-drive-folder`) live in the tenant's workspace vault. Which vault is whose is
whatever canopy-web has recorded for that agent or workspace — it is never derived
from the slug, so an agent with no vault is simply not provisioned.
**GitHub is not in any vault.** A box holds no GitHub credential: an agent's
GitHub identity is its OWNER's, lent to that one agent (a credential delegated in its vault, set on
the agent's Settings → External accounts → GitHub). Each turn asks canopy-web for it
(`POST /api/harness/runners/{id}/turns/{id}/github-token`) and it lives only in
that turn's environment; bootstrap uses the same token for that agent's private
clones. `bootstrap_agents.sh` reads each agent's own
`gog-token` from its Canopy vault.

## Gmail token re-staging

Each agent's gmail auth is a **refresh token** in the agent's `gog-token` slot, and
it can come from either of two places — both equally valid, because the fleet's two
Google OAuth clients are one app (`canopy` = Desktop, `canopy-web` = Web; a token
under either serves every turn, canopy `agent_email.FLEET_CLIENTS`):

- **Browser (no terminal):** the agent's Settings → External accounts
  (`/w/<ws>/agents/<slug>/settings#cred-mailbox`) → **Connect Google mailbox**, as the
  agent's owner or an admin, signing in as the agent's mailbox. Mints under
  `canopy-web`; one of the agent's online runners exchanges the code and stores the
  token encrypted in the agent's vault, so canopy-web never sees it
  (`_drain_google_mint`, `canopy vault google-mint`; `docs/architecture/vault.md`).
- **Terminal:** `gog login <mailbox> --client canopy --services gmail,drive,docs,sheets,forms,appscript`
  on a laptop, then `gog auth tokens export` and add it to that agent's Canopy vault
  as `gog-token`.

`bootstrap_agents.sh` leaves a live mailbox alone; otherwise it imports the NEWER of
the two by the token's `created_at`. So after re-minting, press **Refresh** on the
runner (or wait for its next bootstrap) and read `GET /api/agents/<slug>/readiness`.
The imported file is never left on disk (`shred -u`, falling back to `rm -f`).

## Secrets Manager (`canopy/cloud-runner/`)

It holds only the first-boot seed, which `up.sh` publishes (`seed.py`):
- `runner-seed`: a JSON manifest `{format, parts, sha256, sha, committed_at}`. `sha`/`committed_at` say where the
  bytes came from; the box stamps them into `/opt/canopy-runner/build-info.json`, so its first update check can
  answer.
- `runner-seed-part-<i>`: `cloud_runner.py` as gzip+base64 in slices, because Secrets Manager caps one value at
  65,536 bytes. Written before the manifest; the box refuses bytes whose sha256 does not match it, and systemd
  retries.

`canopy-pat`, `gog-keyring-password`, `runner-code` and `runner-code-sha` are read only by a stack built from an
older template: `runner.cfn.yaml` names none of them. `secrets.sh` writes the first two for such a stack, and
`down.sh --purge-secrets` deletes them all. **Never copy ace-web's live OAuth blob to a box**: its refresh token
rotates on every use, so a second consumer is locked out.

## Prove it end to end
Enqueue a turn the runner can claim (target must be in its caps — default
`RunnerProjects=canopy-web`):
```bash
curl -sS -X POST "https://canopy.dimagi.com/api/harness/turns/" \
  -H "Authorization: Bearer <canopy-pat>" -H 'Content-Type: application/json' \
  -d '{"project":"canopy-web","workspace":"dimagi","origin":"api","prompt":"Reply with a one-line hello.","idempotency_key":"ec2-smoke-1"}'
```
The runner claims it, runs claude, and events + result land at
`GET /api/harness/turns/<id>` and stream live over the SP1 realtime `turn.{id}` socket.
For an agent, `wire.sh --drill` is the equivalent proof — it fires a readiness drill
per assigned agent and prints pass/fail.

## Tear down (it's billed hourly)
```bash
./down.sh [--name X]                 # delete the stack + SSH key, retire the runner row
./down.sh [--name X] --keep-runner   # recycle: leave the row for wire.sh to swap from
./down.sh [--name X] --purge-secrets # also delete the shared secrets — refused while any
                                     # other canopy-cloud-runner* stack still reads them
./down.sh [--name X] --accept-loss   # go on although only this machine can open some secrets
```
Retiring the row deletes its assignment rows, source rules and workspace-order
entries server-side (`POST /api/harness/runners/{id}/retire`); `down.sh` then reads
every agent's list and rules back to confirm none still name it.

## Config (CloudFormation parameters)
Flags: `--name` (→ `RunnerName`), `--workspace` (→ `RunnerWorkspace`; required for a new
stack and for `--test`, an update passes back the stack's own value, so the template default no longer
decides where a box pairs), `--approve-minutes` (how long to wait for the invitation),
`--standby` (→ `RunnerProjects=''`, `RunnerSessions=0`),
`--test` (→ `RunnerSessions=1`, `RunnerAgents=''`, `RunnerProjects` from `--projects`, and an
invitation that pairs it directed),
`--volume-size` (→ `VolumeSize`, default **40** GiB), `--instance-type`.
Anything else: `EXTRA_PARAMS='Key=Val Key=Val' ./up.sh`:
`InstanceType` (t3.medium), `CanopyBaseUrl`, `RunnerProjects`, `RunnerAgents`,
`AgentSlugs` (which agents `bootstrap_agents.sh`
provisions; distinct from `RunnerAgents`, which is which agents this runner may
CLAIM turns for), `RunnerName`, `VolumeSize`, `Runners` (`--runners`; '' = one runner,
§ Several runners on one machine). The template reads no PAT, Claude token or gog password secret:
a box holds none. `SshCidr` is
set to your IP automatically. Parameters not passed fall back to their defaults on
EVERY update — that is why an update goes through a change set (next section).

### Updates are reviewed: up.sh will not bounce a running box by accident
On an existing stack `up.sh` creates a change set first. If it touches the
`Instance` — a UserData change is a stop/start, a `VolumeSize`/AMI change is a
**replacement** (a new instance and a new runner row) — it prints the change, deletes
the change set and exits, unless you pass `--allow-instance-change`. Any template
edit since the stack was created changes UserData, so this is the normal state of
the live stack, not an edge case.

## Disk
A box fills with plugin versions, package caches and checkouts, so it cleans up after itself:
- bootstrap step 4b (`prune_caches.py`, every service start and daily self-refresh)
  keeps each plugin's installed version(s), the newest one other and any a live session uses, and deletes
  the rest (nothing at all if `installed_plugins.json` is unreadable), cleans npm's
  cache past 500 MB, runs `uv cache prune` and `pre-commit gc`. The sweep's own run
  passes `--idle` (no turn is running), and then a uv cache past 2 GB (`--uv-max-mb`)
  is cleared outright with `uv cache clean` — prune alone never shrinks it;
- the heartbeat health carries a **`disk`** check — warn ≥ 80%, fail ≥ 90% — so the
  runner page says so before turns start failing on writes.
- the runner **sweeps its own scratch** (`cloud_runner.maybe_sweep_disk`, after a
  heartbeat, on its own thread; below warn only while no turn runs): every 6 h, and 30 min after
  the last sweep while the disk is at warn — when it then also runs `prune_caches.py`.
  At **warn** it does not wait for the turns to end, or a box that always has one running
  is never swept: it leaves every running turn's folder, anything a process stands in or
  a turn was just given, and, until **fail** (≥ 90%), anything idle under a day
  (`SWEEP_BUSY_FLOOR_HOURS`); the caches are then pruned without `--idle` (only what
  nothing references).
  **Under pressure** (≥ warn) the ages below step down — 72 h, 24 h, 12 h
  (`SWEEP_PRESSURE_RUNG_HOURS`) — one rung across every candidate at a time, oldest
  first, until the disk is back under warn; dependency dirs then go after 12 h. A busy
  box touches nearly every checkout within a week, so the fixed ages alone clear
  nothing while it fills. Every other rule holds on every rung: unsaved git work, a dir
  a process stands in, a chat whose transcript moved since the rung's cutoff stay.
  It removes entries in `/tmp` (`SCRATCH_ROOT`) owned by the runner's user and untouched
  for 72 h (newest mtime anywhere inside), and chat-session worktrees under
  `WORK_DIR/sessions` idle for 7 days (worktree and transcript both; the next turn
  re-makes the worktree at the same path, so `--resume` still finds the conversation).
  Under the same 7-day rule it also sweeps the checkouts and scratch agents leave in
  WORK_DIR itself: `WORK_DIR/<name>`, `WORK_DIR/scratch/<name>` and
  `WORK_DIR/repos/<owner>.<repo>/<key>` (never `repos/.clones`, `agents`, `attachments`,
  `retired-clones`). Any of these that stays — kept for its git work, or idle less than
  a week — loses its **dependency dirs** once idle 48 h (`DEPS_MAX_AGE_HOURS`, idle
  measured outside them): a `node_modules` beside a `package.json`, a `.venv` beside a
  `pyproject.toml` / `uv.lock` / `requirements.txt` / `setup.py`; an install remakes them.
  The parent's mtime is put back, so this does not restart the checkout's idle clock.
  It never removes hidden/system entries, the runner's own dirs, or anything holding
  work that exists nowhere else — uncommitted changes, or commits on no remote (a
  worktree judged by its HEAD) — which it keeps and names in the **`scratch`** check.
  A clone nested inside another repo's tree (`?? hub/` in a session worktree) is
  judged on its own, not counted as the outer repo's uncommitted change. `DISK_SWEEP=0` turns it off.
- an **agent with a user of its own** has a home the runner's sweep cannot reach, so the turn
  broker looks after it (`turn_upkeep.trim_caches`), at most hourly and at the first minute
  the agent runs nothing: its caches, then its work folders, by the runner's own sweep rules
  (`cloud_runner.py --sweep-home`), run as that agent in a sandbox like its turns' and with no
  network. The `turn_users` check says what it freed, and whose old folders stay because their
  git work exists nowhere else.
- a runner's sweep reaches only its own files, so the **update timer** (`update_runner.sh`,
  root on a box of several runners, every tick) handles what no runner owns:
  - it installs `/etc/tmpfiles.d/tmp.conf` (`D /tmp 1777 root root 3d`), so
    `systemd-tmpfiles-clean.timer` ages out anything in `/tmp` untouched for 3 days,
    whoever owns it;
  - on a box of several runners, it deletes the caches of the user the box ran as before
    (`LEGACY_USER`, default `ubuntu`), when that user is not a runner's and runs nothing.
    The caches are `.claude/plugins/cache`, `.cache/uv`, `.cache/ms-playwright` and
    `.npm/_cacache`; never work, keys or config;
  - it starts `cloud_runner.py --measure-disk` (unit `canopy-disk-usage`, idle priority, never
    waited for): a `du` per agent that says what each agent and session holds, into
    `/opt/canopy-runner/disk-usage-<runner>.json` (readable by that runner only). At most every
    25 min, 10 min a pass, and never more than a sixth of the time; a machine too full for one
    pass is finished by the next ones (`disk-parts.json`). The runner sends it with its next machine
    sample (`MachineSample.disk_use`, kept 30 days; the machine's page draws it), and at ≥ 80% the
    `disk` check names the largest. How it went: `journalctl -u canopy-disk-usage`.

**Growing a volume in place:** `aws ec2 modify-volume --volume-id <vol> --size <GiB>`, then on the box
`sudo growpart /dev/nvme0n1 1 && sudo resize2fs /dev/nvme0n1p1`. Changing `VolumeSize` in the stack REPLACES the
instance instead (§ Updates are reviewed).

## Sensitive-data mode (`RunnerDataMode=sensitive_data`): a box that may hold a host's sensitive data

A box in sensitive-data mode is the only kind canopy routes a sensitive conversation to. In it:

- **One credential.** Claude runs only on the bundle's **API-key slot**, which must hold
  the ZDR API key: a key from an Anthropic organisation with zero data retention. Box
  logins and subscriptions are never used, and there is no fallback (`claude.*` health
  shows only `api-key`). Without the key the box reports `ready: false` and
  `claude.sensitive_data` fails.
- **A locked profile on every turn**: `claude -p --permission-mode dontAsk` with a
  settings document that denies Bash, file writes, the web, subagents and scheduling,
  allows only read tools and canopy-web's MCP, and disables bypass and auto mode. The read
  tools reach only the turn's own working directory, its own sessions' oversized tool
  output (the settings are rewritten as each session the turn opens starts) and its own
  caller envelope; every Claude transcript on the box, the kept-conversation records,
  profiles, chat keys and tokens, the runner's state, the per-turn env root, `/proc` and
  browser profiles are denied, and every other session's directory and every other turn's
  envelope are denied by pattern (every name but the turn's own, so one made later is
  covered too). Rules govern tool calls and `@` file mentions, not Claude Code's own
  files, so it still writes and resumes its own transcript. A caller's words reach the
  prompt with every `@` that could start a file mention turned into `＠`: Claude Code
  reads an `@/path` into the prompt with no tool call, past the allow list. ACP
  is not used. Telemetry, error reporting, non-essential model calls and the canopy
  plugin's fleet auto-update are off. Only confined turns run, each with its own
  permission layer (a turn whose layer cannot be built is not run).
- **Only models Anthropic serves with zero data retention** (`SENSITIVE_DATA_MODELS`).
  Anthropic keeps requests to its Covered Models (Opus 5.6, Fable, Mythos) for 30 days
  unless it has approved the organisation, and the `opus` alias now means Opus 5.6. So
  the turn names a full model, any other request (an alias too) runs on Opus 5.5, and the settings document's
  `availableModels` holds Claude Code to the same list. To allow Opus 5.6 once Anthropic
  approves it, add it to that list.
- **The key is checked with Anthropic, not only declared**: with each credential probe the
  box also asks Opus 5.6 one fixed word. A workspace that keeps nothing is refused, and
  `claude.retention.<key>` is `ok`. An answer is a warning, not a stop: either the
  workspace has 30-day retention on, which covers **every** model, so the list above does
  not help, or Anthropic approved Opus 5.6 for this organisation. Someone with the Claude
  Console has to look.
- **canopy-web's MCP alone**: `--strict-mcp-config` with a per-turn config holding one
  server, canopy-web at this box's `CANOPY_BASE_URL`, with the turn's caller token as
  its bearer. It is named `plugin_canopy_canopy-web`, so tool names match the canopy
  plugin's (`mcp__plugin_canopy_canopy-web__*`).
- **Nothing kept but a conversation's own session**: when a turn ends, however it ends,
  the box deletes its caller envelope, profiles and MCP config and, for every session the
  turn opened (one per credential it tried), the transcript, its sidecar directory
  (`tool-results/`), todos, file history and session env, plus the turn's stderr logs and
  the box-wide `~/.claude/canopy/session-log.jsonl` and `~/.claude/history.jsonl`.
  The one exception is a turn in a **sensitive conversation** (the claim says
  `sensitive_conversation`): the box keeps that conversation's last session, its
  transcript and sidecar directory only, recorded in
  `~/.canopy/kept-conversations/<chat session>.json` (session id, profile, agent, cwd,
  last used). The conversation's next turn resumes it (`claude -p --resume`) when it runs
  on this box, in the same profile for the same agent, and the transcript is still
  there; otherwise it starts fresh and its envelope says so (`conversation.starts_fresh`).
  A kept session is deleted once the conversation has been idle
  `SENSITIVE_KEEP_IDLE_HOURS` (24), or when canopy-web says it is closed (the box asks
  `POST /runners/{id}/kept-conversations` every `SENSITIVE_KEEP_SWEEP_SECONDS`, 900, and
  at start); never while a turn runs in it, nor when a turn kept a newer session while
  canopy-web was being asked. A 401, 403 or 404 to that ask (a retired box) forgets every
  kept conversation, as does a retired runner's start and the box's own shutdown
  (`systemctl is-system-running` says `stopping`; a plain restart, an update, keeps them):
  the stop handler only sets flags, the turns in flight get `STOP_DRAIN_SECONDS` (60) to
  finish and keep nothing new, then every kept conversation goes.
  A confined chat turn's rows also ship while it runs (a live tail with a last tick at
  the end), and the turn-end ship sends, in chunks and with retries, what comes after the
  records canopy-web says it holds (the claim's `transcript_held`), so an earlier turn's
  failed ship is sent again. At start the box also sweeps whatever a
  crashed turn left (envelopes, profiles, every transcript but a kept conversation's).
- **No transcript leaves the box** except a confined turn's turn-end rows, which
  canopy-web seals: no live stream, no backfill, and the usage report carries token
  counts only. canopy-web refuses the rest too: a session it has no record of is
  not kept, and backfill and reset are refused (409).
- **The claim log** names who and where a turn came from, never its prompt.
- **Egress locked** (below): sensitive-data mode locks every runner. A runner whose lock is not
  holding reports `ready: false`.
- **It says so.** Every heartbeat carries `data_mode` and a config hash (which covers
  the egress setting); canopy counts a person's `sensitive_data` declaration only while
  the box reports `sensitive_data`, and believes the report only from a cloud box signed
  in with its device key (never a person's token, never a laptop).
- **Kept current by root.** The lock closes the npm registry to the runner, so its Claude Code comes from the box's
  shared toolchain (`shared_env.py`), which root builds from outside the lock and the runner can only read. Always on
  here, whatever canopy-web or box.env says; no browsers, and no turn users.
- **Dedicated.** canopy-web lets a sensitive-data box hold only agents with a
  `data: sensitive` profile (`runner_requirements.is_sensitive_data_box`).
- **Fails closed.** Any other non-empty `RUNNER_DATA_MODE` (a typo, the retired `zdr`)
  locks the box down the same way, fails health (`claude.sensitive_data`, naming the
  value), reports `ready: false` and claims no turn.

Standing one up: deploy with `EXTRA_PARAMS="RunnerDataMode=sensitive_data"`,
seal the ZDR API key into the box's vault from its Credentials tab (+ API key), then a person
declares `sensitive_data` on the runner page (passkey).

## Egress lock: a box that reaches only what it must

A locked runner's processes (the runner itself, Claude, every tool) get
`HTTPS_PROXY=http://127.0.0.1:<its port>` (`20000 + uid % 10000`) and reach the network
only through `canopy-egress.service`, a CONNECT-only proxy (`cloud_runner.py
--egress-proxy`, its own system user, one loopback listener per runner) that admits port
443 to:

- `api.anthropic.com`, canopy-web's host (from `CANOPY_BASE_URL`), and GitHub
  (`github.com`, `api.github.com`, `codeload.github.com`, `objects.githubusercontent.com`,
  `release-assets.githubusercontent.com`) for the runner's code, the plugin and clones;
- that runner's extra hosts (`host.example.com`, or `.example.com` for every subdomain).

Root's iptables chain `CANOPY-EGRESS` rejects everything else a locked runner's uid sends —
DNS on loopback (a lookup is itself a way out) and the other runners' proxy ports
included — so a tool that ignores the proxy fails instead of getting out. Root and the
proxy's user are outside the chain; runners cannot become either. A refused host is
logged by name (`journalctl -u canopy-egress`), never content. The proxy narrows hosts,
not paths. The chain is replaced in one load (`iptables-restore`), so a locked runner is never
without its rules, and a load that is refused leaves the ones there were.

**Who locks a runner — it only ratchets up:**

- **canopy-web** (the usual way): the runner's page, **Egress lock**, or MCP
  `set_runner_egress` / `PUT /api/harness/runners/{id}/egress`, per runner: locked, plus
  extra hosts. Root reads it every minute by the box's instance role
  (`canopy-egress-sync.timer` → `--egress-sync` → `POST /api/harness/runners/box-egress`)
  — never relayed by a runner, which could otherwise loosen its own lock. If canopy-web
  cannot be read, root keeps the last answer it had.
- **Sensitive-data mode** (`RunnerDataMode=sensitive_data`, or any non-empty value):
  every runner is locked, whatever canopy-web says, and canopy-web refuses to unlock a
  sensitive-data box.
- **The box's floor**, `RunnerEgress=locked` / `RunnerEgressAllow` in box.env: every
  runner locked, with those hosts. Only a NEW box gets it from the stack: cloud-init
  writes box.env's script on an instance's first boot only, so a parameter change does
  not reach a live box — use canopy-web for that.

A lock turning on or off rewrites the runner's env and restarts it, so it waits
until the runner carries no turn; host changes apply at once. `--setup-runners` applies it
all at boot, and the auto-updater re-runs it after an update. The runner page's `egress`
check says whether a locked runner's lock holds: its proxy answers, and a direct
connection out is refused.

## Several runners on one machine (`Runners`)

The canopy-web half is `docs/architecture/runners.md` § "Several runners on one machine".

A box built from this template runs one **runner** per entry of `Runners`
(`./up.sh --runners tree:dimagi,tree:marshellis,agent:eva`; empty = one runner
`tree:<RunnerWorkspace>`), each serving one workspace tree or one agent. Each runner has:

| | where |
|---|---|
| a Unix user and home (0700) | `cu-<id>`, `/home/cu-<id>` (`cu-dimagi`, `cu-agent-eva`) |
| a runner process and `Runner` row | `canopy-runner@<id>.service`; named `<box>` for the box's own workspace, else `<box>-<id>` |
| its env (no PAT, no Claude token, no gog password) | `/etc/canopy-runner/<id>.env` (0600, the runner user's) |
| its gog secret (each agent's keyring password is derived from it) | `/etc/canopy-runner/<id>.gog-secret` (32 bytes, 0400) |
| its per-turn secrets (tmpfs, gone when the turn ends) | `/run/canopy/<uid>/<turn>/env` |
| its signing key (software, made by the canopy CLI) | `~/.canopy/device-key/` in its home |
| its zero-knowledge ECDH key | KMS, `<stack>-ecdh` — the box's original key for the box-named runner, `alias/canopy-runner-ecdh/<role>/<id>` for the others (four slots) |

Root's parts, all written by `cloud_runner.py --install-runners`: `canopy-runners.service`
(every boot: users, env files, secrets, and the iptables rule that rejects IMDS for
every uid but root's), `canopy-kms-broker.service` (the only thing that uses a runner's
KMS key, for that runner's uid only), `canopy-pair.service` (pairs every runner in ONE
`pair-by-role` call), and the auto-updater (root: one install; each idle runner
restarts onto it at once, a busy one hands its turns off to the new daemon at once
(or, if a turn of it cannot be handed off, restarts on the first tick it is idle),
and root's setup plus the broker on a tick that finds the whole box idle — see
`restart_runners` in `update_runner.sh`).
`/etc/canopy-runner/box.env` holds the stack's parameters and no secret.

**Pairing takes one passkey touch for the whole box.** `up.sh --runners …` makes one
invitation that lists every runner (the approve page shows them all); `canopy-pair`
pairs them all once you approve. A replaced instance (same role, same runner names)
re-attaches every runner with no approval, keeping each runner id and every vault wrap;
each re-key is recorded (`runner.rekeyed`) and mailed to the runner's approvers.
Adopting a box paired before it ran several runners always takes an approved invitation.
Each runner keeps its `-ecdh` key slot across re-runs; `./up.sh … --remove-runner <id>` is the only
way to drop one, and the key is retained in KMS either way. A NEW runner's zero-knowledge agents need their vault key granted to it once (the
existing "Grant pending" flow on the agent's page).

**Wiring.** The box's own runner: `./wire.sh --name <box>`. Each other runner:
`./wire.sh --name <box> --instance <id> [--standby --agents …]`. Each runner gets its
own vault (`--vault <id>` shares one, only inside the runner's isolation boundary);
sign it in on that runner's Credentials tab. Nothing is copied between runners.

**What separate runners do not protect against:** root on the box (trusted), and whatever
runs as the runner's own user, which can read every agent's staged files on that runner. An agent's turns run as
that agent's own user where turn users are on (`docs/runbooks/turn-users.md`); where they are off, the runner is
the boundary and the read rails are defence in depth.

## Moving a machine to several runners (operator steps, never automatic)

A box of one runner (`canopy-runner.service` as `ubuntu`) keeps working as it is, and new runner code never moves it.
Moving it is a deliberate step, **only with the owner's approval**, at an idle moment (in-flight turns stop). It keeps
the runner: the runner of the box's own workspace is named as the box, so under the approved invitation `--in-place`
makes, never on a role proof alone, canopy-web re-attaches the SAME runner and replaces its key row in place. Its
id, bindings and vault wraps survive, because its KMS ECDH key is the same key served by the broker
(`tests/test_machine_pairing.py::test_the_live_single_runner_box_is_adopted_keeping_its_id_bindings_and_wraps`).

```bash
# 1. the runners' keys and ONE invitation listing every runner (the stack is not touched); approve the link
./up.sh --name <box> --runners tree:<ws>,tree:<other>,agent:<slug> --in-place
# 2. on the box (SSM, as root), the command up.sh printed:
sudo RUNNERS=tree:<ws>,tree:<other>,agent:<slug> python3 /opt/canopy-runner/cloud_runner.py --install-runners
# 3. watch the box's runner re-attach and the new ones pair
journalctl -u canopy-pair -u 'canopy-runner@*' -f
# 4. wire each NEW runner, then grant each zero-knowledge agent's vault key to the runner that now runs it
./wire.sh --name <box> --instance <id> --standby --agents <…>
```

What does not carry over: the `ubuntu` user's local Claude transcripts (canopy-web keeps every recorded turn), its
full Claude login, and its agent clones (the runner re-clones). A later
`./up.sh --name <box> --runners … --allow-instance-change` syncs the stack's `Runners`.

A new box runs several runners from its first boot: `./up.sh --name <box> --workspace <ws> --runners …`.

## Updating the runner code: it updates itself

Merge the change and deploy canopy-web; within 30 minutes each box installs the deployed commit and running turns
carry on under the new code. How, what still stops a turn, and the overrides on the box:
`docs/architecture/runner-updates.md`. `up.sh` never ships code to a running box.

**cloud-init runs only on an instance's first boot.** CloudFormation applies a UserData change to a live instance as
a stop/start, which does not re-run it, so what cloud-init alone writes (`canopy-fetch-env`, the updater's shim)
changes only on a new instance:

```bash
./down.sh --keep-runner        # keep the row (and its routes) for wire.sh to copy
./up.sh && ./wire.sh --drill   # fresh instance, fresh cloud-init; re-wire it
```

A recycle deletes the disk. Bootstrap rebuilds clones and logins from the vaults; work that exists nowhere else
does not come back, so read the box's `scratch` check first.

## Runner fleets: capacity that scales itself

A fleet is an Auto Scaling group of interchangeable runners that canopy-web grows and
shrinks with the work waiting (`docs/architecture/runner-fleets.md` § Runner fleets). Members keep nothing the
fleet needs:
- their identity is their instance, proven to AWS;
- their vault key is the fleet's KMS key;
- their Claude credentials are the fleet's account list;
- a member that goes away has its chats moved to another.

```bash
aws sso login --profile labs
./fleet.sh up --name dimagi --workspace dimagi --instance-type m7i.xlarge --min 1 --max 4 --warm 1
#   → approve: <link>   one passkey touch, once for the whole fleet
#   → its first member's Credentials tab: <link>, printed while the group waits for it:
#   Make its key (one passkey touch), then + Token for each Claude account
#   (a shared set that already has a key shows "Give the one waiting a copy" instead)
# route work to it: add any one member to the workspace runner order / agents' runners —
#   every member, and every member it adds later, is routed the same (the fleet's routing)
# or read a list your other runners already share (Credentials tab → Make an account list from this list):
#   ./fleet.sh up --name dimagi --workspace dimagi --account-list "jj credentials"
./fleet.sh up --name dimagi --max 6     # later: update the stack and the bounds; asks nothing
./fleet.sh keys --name dimagi           # add RSA keys to a fleet made before them; changes nothing else
./fleet.sh down --name dimagi           # retire, empty the group (chats move), delete both stacks
```

**One fleet for several workspace trees.** Every member runs one runner per tree listed, each
its own Unix user, runner and KMS key, exactly as `up.sh --runners` builds one machine (§ "Several
runners on one machine"):

```bash
./fleet.sh up --name shared --workspace dimagi --runners tree:dimagi,tree:marshellis --volume-size 150
#   → the fleet's own tree (dimagi) is approved as above
#   → tree marshellis: waiting for an admin of marshellis's root workspace to approve:
#       https://canopy.dimagi.com/w/marshellis/runner-fleet-trees/<id>
#     (you, if you are one; else send them the link: its runners are theirs)
./fleet.sh up --name shared --runners tree:dimagi --remove-tree marshellis   # withdraw a tree
```

- **One approval per tree.** You hold root on every member, so you must be able to run work at the root
  of each tree you list. Each other tree is approved, with a passkey, by an admin of its root workspace
  (you, only if you are one), and its runners are theirs (owner, account list, routing). Until then
  members join with the runners that are approved; `canopy-pair` asks for the rest every five minutes.
  The tree leaves the fleet as soon as its approver stops being such an admin or you lose your right
  to run work there; any admin of its root can withdraw it.
- **One key per tree.** Each other tree's runner gets a key slot of the `-ecdh` stack (four slots,
  pinned as `up.sh` pins them; dropping one needs `--remove-tree`, and a slot freed in one run is never
  given to another tree in the same run, since it would be the same KMS key), so its vault copies open
  for its runner only. canopy-web refuses any key the fleet ever used for another tree.
- **Only trees.** No agent runner, and never a sensitive-data box (`fleet.cfn.yaml`'s `Runners` pattern
  and its fixed `RunnerDataMode`).

- **Order on a new fleet.** `up` creates the stack with an EMPTY group, registers the fleet and waits for your approval, and only then sizes the group: an instance reports ready (the launch hook the stack waits on) only after it has joined, which needs the approved fleet.
- **What `up` builds.** Stack `canopy-fleet-<name>` (`fleet.cfn.yaml`). `fleet_template.py` renders it with `runner.cfn.yaml`'s own cloud-init, so a member is built exactly as a single box is. The stack holds:
  - the role, which trusts EC2 only;
  - a launch template;
  - the group, with new members protected from scale-in and a `canopy-ready` launch lifecycle hook;
  - a warm pool of spares (`Stopped`, `ReuseOnScaleIn: false`: a used member is deleted, never put back);
  - `ScalerPolicy`, which lets canopy-web's task role set this group's desired capacity and protection, nothing else.

  The KMS ECDH key is a separate stack, `canopy-fleet-<name>-ecdh` (`ecdh-kms.cfn.yaml`). `up` also publishes the first-boot seed, as `up.sh` does.
- **Warm pool or from scratch.** A warm-pool instance has already bootstrapped and stopped. It comes into service in a minute or two, and AWS then builds another. It has never done work: a member that is scaled in is deleted with its disk. `--warm 0` builds every member from scratch, which takes as long as its first bootstrap (up to ~40 min). Either way, the lifecycle hook holds the instance until `cloud_runner.py --fleet-ready` (root, every minute) sees that every PAIRED runner has bootstrapped this boot (a runner whose tree still waits for approval does not hold it). So nothing is stopped half-installed or put in service early.
- **Machines are replaced, not cleaned.** canopy-web starts a clean machine, moves the old one's sessions to it and has AWS delete the old one: when you ask, or every N hours if you set that (`PUT /api/harness/runner-fleets/{id}/rotation`, off by default). It needs room for one machine more than are in service, so keep `--max` above the number you usually run. A group whose stack still says `ReuseOnScaleIn: true` is left alone, and the fleet says so, until `fleet.sh up` has run. Nothing set by hand on one member (its workspace enrollments, flags, projects, admins) reaches the next one; its routing does.
- **Turns per member** come from the instance type's RAM (one per 1.5 GiB) and are given to canopy-web, so the scaler knows how many to start when many turns wait at once. It is a guess, and nothing else reads it: whether a machine has room is measured (`docs/architecture/runner-fleets.md` § Room). On a fleet of several trees that is per MACHINE: its runners share it.
- **Knobs** (canopy-web settings): `RUNNER_WAKE_AFTER_S` (30), `RUNNER_IDLE_STOP_S` (600), `RUNNER_FULL_MOVE_S` (20), `RUNNER_FAILOVER_AFTER_S` (180), `RUNNER_SCALER_TICK_S` (30; 0 = off).
- A member is reached through SSM (`aws ssm start-session --target <instance>`). Its security group has no ingress.

## Notes
- **A box keeps nothing the fleet needs.** Its Claude credentials are in a vault its own key opens (the runner page);
  a change there is picked up when the box next stages them (its next start, or when its cascade runs out).
- **Runner identity:** a restart reuses the runner's row. A replaced instance with the same role and names
  re-attaches (§ Lifecycle).
