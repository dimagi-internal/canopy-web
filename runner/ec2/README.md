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
Each file's own header or docstring says what it is, and each script's `--help` lists its options. What to open first:

- `up.sh`, `wire.sh`, `down.sh`, `fleet.sh`: the lifecycle, run by a person. `_lib.sh` holds what they must agree on.
- `runner.cfn.yaml`: a box's whole stack. `fleet.cfn.yaml`: a fleet's, rendered with the same cloud-init.
- `cloud_runner.py`: the runner, one stdlib-only file. `update_runner.sh` keeps it current.
- `bootstrap_agents.sh`: prepares the box at every start (§ Bootstrap).
- `kms_broker.py`, `aws_broker.py`, `job_broker.py`, `turn_broker.py`: the root services a runner asks for what its own
  user may not do.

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
chat binds to it.

**Tear down** (it bills hourly): `./down.sh [--name X]`; `--keep-runner` leaves the row and its routes for
`wire.sh` to swap from, and `--purge-secrets` is refused while another runner stack still reads them. It finds the stack from the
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
`docs/architecture/runner-credentials.md` § The credential probe). `wire.sh` waits up to `--probe-minutes` (default
15 — long enough to sign the box in; `0` skips) for a probe to be `ok`, prints every
probe, and when none is, exits 3 with the Credentials link before it retires, swaps
or adds anything.

**Finding the new box.** `wire.sh` takes the cloud runner of that name that heartbeats and has **no credential
staged**: a box waiting for its credentials already heartbeats, so it is found by what it lacks. `--runner-id <uuid>`
skips the search.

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
Open `/supervisor` → **Runners** → the box. The **Health** panel is the box's own report of which features work, sent on
every heartbeat; the list shows a red or amber `N issues` chip when anything is off. Each check's detail says what is
wrong and what to do (`cloud_runner.health_report`). What the details do not say:

- **`plugins`** goes amber only after `PLUGIN_REFRESH_GRACE_SECONDS`: a claim pulls an agent's clone and installs it at
  once, so a plugin still behind after that means the install failed.
- **`scratch`** amber means the disk sweep kept an old folder because its work exists nowhere else: push it or discard
  it, nothing else needs doing (§ Disk).
- **`clones`** amber means new chats run STALE skills. A private repo needs the agent's GitHub delegation, which the
  runner uses in its own git process and never in a confined turn's env.
- **`github.<slug>`** is checked at boot: after the owner lends a token, press Refresh to check it again.
- **`env.<slug>`** failing means the agent's values could not be opened from its vault at a claim. Fix the vault; the
  next claim after `AGENT_ENV_TTL_SECONDS` tries again.

Which plugin versions a turn actually ran with is on the turn, not the runner (`Turn.loaded_plugins`, read just before
Claude starts; empty means not recorded, never inferred). Per-agent results (mailbox, vault) are on
`GET /api/agents/{slug}/readiness`. A readiness **drill** (the Drills panel, or
`POST /api/harness/runners/{id}/drill`) is the end-to-end proof that an agent can run a turn here and reach canopy-web.

**Refresh** (the button on the Health panel, or `POST /api/harness/runners/{id}/refresh`) makes the box re-run its
bootstrap: the canopy plugin and CLI, each agent's clone, Claude Code. Running turns carry on under the next daemon, as
in an update; the box waits for an idle moment only while it runs a turn a handoff cannot carry
(`cloud_runner.maybe_self_refresh`). It also refreshes itself once its last bootstrap is 24 hours old, and never twice
within 30 minutes. The request stays pending until the box reports a newer bootstrap.

**The runner has its own clone** (`RUNNER_SRC_DIR`), never `/opt/canopy-web`, which agent turns can reach: a turn
that left that one on a local branch would stop the runner loading its packages. The runner's clone is RESET on
every start (never merged into) to the commit in `build-info.json`, so the packages always match the
`cloud_runner.py` running them and a rollback rolls them back too. A box with no stamp tracks origin/main (its
`code_clone` check warns). `/opt/canopy-web` is the auto-updater's; its hooks refuse commits there and worktrees made
from it, naming the right command.

**Where turns work on a repo.** Every checkout a turn works in is its own worktree of one shared bare clone per repo
(`$WORK_DIR/repos/.clones/<owner>.<repo>.git`), keyed by the conversation, or by the turn when there is none. A project
turn (a repo, no agent) starts IN its worktree; any other turn runs `cd "$(canopy-repo-worktree <repo>)"` (`owner/name`,
or a bare name for its agent's own organisation). A turn run as its agent's own user has the same command from the
shared toolchain, which makes the clone and the checkout as that user, under that agent's home
(`cloud_runner.repo_worktree`). A clean worktree on a detached HEAD is brought forward to origin/main on its next use;
one with local changes, or on a branch, is left alone.

## Bootstrap (agent-fleet provisioning)
The runner runs `bootstrap_agents.sh` once per service start, after `fetch_and_stage_credential()` has opened its
Claude credentials (the order matters: `bootstrap_agent_fleet()`'s docstring). The script is idempotent and
best-effort per agent: one agent's problems log loudly but do not stop the others, nor the runner from claiming.

**The script prepares the BOX** (tools, gog's file keyring, the canopy plugin and CLI, Claude Code, caches); **canopy
prepares each AGENT**: `canopy agent prepare --runner --slug <s>`, the one implementation laptops share (canopy
`docs/architecture/agent-setup-lifecycle.md`). The CLI is brought current first, because it is what prepares the agents.
An agent this box has never seen is prepared on its first claim, alone (`prepare_agent`).

**A value changed in an agent's vault reaches its next turn without a restart:** at a claim the runner opens that
agent's values again, at most once per `AGENT_ENV_TTL_SECONDS`. Whether they are written to a file or stay off the disk
is `docs/architecture/runners.md` § Secrets off disk.

**Agent turns run in their own worktree of the agent's clone** (`WORK_DIR/agents/<slug>/<turn>`), so each sees the
agent's real config and skills and two turns of one agent share no working tree. The clone's git-ignored files
(`node_modules`, local settings) are symlinked in. A clean worktree is removed when the turn finishes; one with
uncommitted work or an unpushed branch is kept and logged, and swept after a day once clean. State an agent keeps
across turns that is neither tracked nor ignored belongs in `~/.<slug>/`.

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
  (`run_claude`) only, in batches cut by bytes, because the server refuses a request over
  `TRANSCRIPT_APPEND_MAX_BYTES`. **A transcript failure never fails the turn.**
- **Every turn of one chat runs in the same directory** (`WORK_DIR/sessions/<chat session id>`, never keyed on the
  turn): Claude Code finds a session to resume by a directory name made from the cwd, so a session made under one cwd
  is invisible under another. `_resume_target_exists` checks the transcript is there before resuming, and starts
  fresh if it is not.
- **A resume is retried fresh once, and only if it produced nothing.** After any output a failure is the task's own:
  running it again under a new session would repeat its work.
- A binding is reused only by the runner AND host that recorded it (`RunnerBinding.reusable_by`), so a new
  instance never "resumes" a session it never ran.

## Device binding: how a box proves itself
An agent's credentials are resolved only for a request carrying a proof from an APPROVED device key of a runner it
routes to (`docs/architecture/vault.md`). A runner on a box that runs several signs with a software key in its own home
(§ Several runners on one machine). A box of one runner has no Secure Enclave or TPM, so its key is its **instance
role** (`kind=aws-iam`): each stack has its own `RunnerRole`, so approving a role approves exactly that box.

- The runner enrolls the role at start, and its log says `device key: PENDING — approve … <approve_url>` until a person
  approves it with a passkey. `CANOPY_DEVICE_KEY=0` opts out.
- Every resolve carries `X-Canopy-Aws-Proof`: a SigV4-signed `GetCallerIdentity` (`Version=2011-06-15`) that the box
  never sends and canopy-web replays to its own pinned STS endpoint; the ARN AWS answers with must be the approved role.
  The signed headers bind it to the resolve's URL and time (`cloud_runner.aws_proof`; canopy's CLI signs identically).
- A role cannot do ECDH, so a zero-knowledge agent's vault key is wrapped to a second key the box has
  (`cloud_runner._ecdh_public_key`). Adding it to an approved key needs approving again. The runner never decrypts: the
  canopy CLI on the box does. A failing `zk.<slug>` check (409 `zk_wrap_missing`) means a person must grant this
  runner's device.

## Names in a vault
An agent's values are named entries in its own vault (e.g. `gog-token`, `canopy-pat`), and fleet-wide ones
(`gog-oauth-client`, `canopy-drive-folder`) live in the tenant's workspace vault. Which vault is whose is what
canopy-web has recorded for that agent or workspace, never derived from the slug.

**GitHub is not a box's.** A box holds no GitHub credential: each turn asks canopy-web for its agent owner's delegation
and it lives only in that turn's environment (`docs/architecture/runner-credentials.md` § The GitHub identity a turn
gets).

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

## Config (CloudFormation parameters)
`up.sh --help` lists the flags; the template's `Parameters` block describes the rest, passed as
`EXTRA_PARAMS='Key=Val Key=Val' ./up.sh`. What neither makes obvious:

- **A parameter not passed falls back to its default on EVERY update**, which is why an update goes through a change set
  (next section). `RunnerWorkspace` is the exception: an update passes back the stack's own value.
- `RunnerAgents` is which agents the runner may CLAIM turns for; `AgentSlugs` is which ones bootstrap prepares when
  canopy-web cannot be asked.
- The template reads no PAT, Claude token or gog password secret: a box holds none.

### Updates are reviewed: up.sh will not bounce a running box by accident
On an existing stack `up.sh` creates a change set first. If it touches the
`Instance` — a UserData change is a stop/start, a `VolumeSize`/AMI change is a
**replacement** (a new instance and a new runner row) — it prints the change, deletes
the change set and exits, unless you pass `--allow-instance-change`. Any template
edit since the stack was created changes UserData, so this is the normal state of
the live stack, not an edge case.

## Disk
A box fills with plugin versions, package caches and checkouts, so it cleans up after itself. The **`disk`** check warns
at 80% and fails at 90%, naming the largest holders; a fail that stays is not scratch, so grow the volume. The rules are
in the code, each beside its constants:

- **Caches:** `prune_caches.py`, at every bootstrap, and by the sweep while the disk is at warn. With no readable
  `installed_plugins.json` it deletes no plugin version.
- **Scratch and checkouts:** `cloud_runner.maybe_sweep_disk` and the block above `SCRATCH_ROOT`. Every 6 hours with no
  turn running, and every 30 minutes, beside running turns too, while the disk is at warn. It takes what the runner's
  user left in `/tmp` (3 days untouched), then idle chat worktrees and work folders (7 days), and the installed
  dependencies of what it keeps (2 days). On a filling disk those ages step down, oldest first, until it is back under
  warn. `DISK_SWEEP=0` turns it off.
- **What it never removes,** at any age or pressure: work that exists nowhere else (uncommitted, or commits on no
  remote), which it names in the `scratch` check; a folder a process stands in or a running turn has; hidden and system
  entries; the runner's own folders. A chat's worktree is re-made at the same path on its next turn, so `--resume` still
  finds the conversation.
- **An agent with a user of its own** has a home that sweep cannot reach: the turn broker trims it by the same rules, as
  that agent, with no network (`turn_upkeep.trim_caches`). The `turn_users` check says what it freed.
- **What no runner owns** is the update timer's (`update_runner.sh`, as root on a box of several runners): anything in
  `/tmp` untouched for 3 days, whoever owns it, and the download caches of the user the box ran as before
  (`LEGACY_USER`), never its work, keys or config. It also starts the measurement of what each agent and session holds
  (`cloud_runner.py --measure-disk`, drawn on the machine's page; `journalctl -u canopy-disk-usage`).

**Growing a volume in place:** `aws ec2 modify-volume --volume-id <vol> --size <GiB>`, then on the box
`sudo growpart /dev/nvme0n1 1 && sudo resize2fs /dev/nvme0n1p1`. Changing `VolumeSize` in the stack REPLACES the
instance instead (§ Updates are reviewed).

## Sensitive-data mode (`RunnerDataMode=sensitive_data`): a box that may hold a host's sensitive data

A box in sensitive-data mode is the only kind canopy routes a sensitive conversation to. In it:

- **API keys only.** Claude runs only on the API keys in the box's vault, which must be ZDR keys: from an Anthropic
  organisation with zero data retention. Logins and subscriptions are never used, and there is no fallback. Without a key
  the box reports `ready: false` and `claude.sensitive_data` fails.
- **A locked profile on every turn** (`cloud_runner.sensitive_data_settings`): `claude -p --permission-mode dontAsk` with
  Bash, file writes, the web, subagents and scheduling denied, only read tools and canopy-web's MCP allowed, and bypass
  and auto mode off. ACP is not used. The read tools reach only the turn's own working directory, its own sessions'
  oversized tool output and its own caller envelope; every transcript, key, token, profile and other turn's or session's
  folder is denied, by pattern, so one made later is covered too. Rules govern tool calls and `@` file mentions, not
  Claude Code's own files, so it still writes and resumes its own transcript. Every `@` of a caller's that could start a
  file mention is turned into `＠`: Claude Code reads an `@/path` into the prompt with no tool call, past the allow list.
  Telemetry, error reporting, non-essential model calls and the canopy plugin's auto-update are off. Only confined turns
  run, each with its own permission layer (a turn whose layer cannot be built is not run).
- **Only models Anthropic serves with zero data retention** (`SENSITIVE_DATA_MODELS`).
  Anthropic keeps requests to its Covered Models for 30 days unless it has approved the organisation, and the `opus`
  alias names one of them (`canopy_runner.zero_retention`). So the turn names a full model, any other request (an alias
  too) runs on `SENSITIVE_DATA_DEFAULT_MODEL`, and the settings document's `availableModels` holds Claude Code to the
  same list. To allow a Covered Model once Anthropic approves it, add it to that list.
- **The key is checked with Anthropic, not only declared**: with each credential probe the box also asks a Covered Model
  one fixed word. A workspace that keeps nothing is refused, and `claude.retention.<key>` is `ok`. An answer is a
  warning, not a stop: either the workspace has 30-day retention on, which covers **every** model, so the list above does
  not help, or Anthropic approved that model for this organisation. Someone with the Claude Console has to look.
- **canopy-web's MCP alone**: `--strict-mcp-config` with a per-turn config holding one
  server, canopy-web at this box's `CANOPY_BASE_URL`, with the turn's caller token as
  its bearer. It is named `plugin_canopy_canopy-web`, so tool names match the canopy
  plugin's (`mcp__plugin_canopy_canopy-web__*`).
- **Nothing kept but a conversation's own session**: when a turn ends, however it ends, the box deletes its caller
  envelope, profiles, MCP config and attachments, everything left by every session the turn opened (one per credential it
  tried), and Claude's box-wide logs (`cloud_runner._sensitive_data_forget_turn`). At start it also sweeps whatever a
  crashed turn left. Two kinds of conversation keep their last session, its transcript and sidecar directory only, for
  the next turn to resume (`cloud_runner._kept_conversation`): a **sensitive conversation**, and a **chat held on a host
  site's page**, which only the caller who left it resumes. It is resumed on this box only, in the same profile for the
  same agent; otherwise the turn starts fresh and its envelope says so (`conversation.starts_fresh`).
  A kept session goes once the conversation has been idle `SENSITIVE_KEEP_IDLE_HOURS` (24), when canopy-web says it is
  closed, and all of them when canopy-web refuses to say (a retired box) or the box shuts down; a plain restart, an
  update, keeps them (`sweep_kept_conversations`, `forget_all_kept_conversations`).
- **No transcript leaves the box** except a confined turn's own rows, sent while it runs and at its end, which
  canopy-web seals: no backfill, no other session, and the usage report carries token counts only. canopy-web refuses
  the rest too (`docs/architecture/runner-flags-and-schedules.md` § Runner flags and host requirements).
- **The claim log** names who and where a turn came from, never its prompt.
- **Egress locked** (below): sensitive-data mode locks every runner. A runner whose lock is not
  holding reports `ready: false`.
- **It says so.** Every heartbeat carries `data_mode` and a hash of the config it produced; who may believe it, and the
  person's declaration beside it, is in the same section of `runner-flags-and-schedules.md`.
- **Kept current by root.** The lock closes the npm registry to the runner, so its Claude Code comes from the box's
  shared toolchain (`shared_env.py`), which root builds from outside the lock and the runner can only read. Always on
  here, whatever canopy-web or box.env says; no browsers, and no turn users.
- **Dedicated.** canopy-web lets a sensitive-data box hold only agents with a `data: sensitive` profile
  (`runner_requirements.is_sensitive_data_box`).
- **Fails closed.** Any other non-empty `RUNNER_DATA_MODE` (a typo, the retired `zdr`)
  locks the box down the same way, fails health (`claude.sensitive_data`, naming the
  value), reports `ready: false` and claims no turn.

Standing one up: deploy with `EXTRA_PARAMS="RunnerDataMode=sensitive_data"`,
seal the ZDR API key into the box's vault from its Credentials tab (+ API key), then a person
declares `sensitive_data` on the runner page (passkey).

## Egress lock: a box that reaches only what it must

A locked runner's processes (the runner itself, Claude, every tool) reach the network only through
`canopy-egress.service`, a CONNECT-only proxy on loopback that admits port 443 to the hosts in
`cloud_runner.EGRESS_BASE_HOSTS` (the model, and GitHub for the runner's code, the plugin and clones), canopy-web's own
host, and that runner's extra hosts (`host.example.com`, or `.example.com` for every subdomain).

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
| its signing key (software, made by the canopy CLI) | its own home |
| its zero-knowledge ECDH key | KMS, `<stack>-ecdh` — the box's original key for the box-named runner, `alias/canopy-runner-ecdh/<role>/<id>` for the others (four slots) |

Root's parts are written by `cloud_runner.py --install-runners`: `canopy-runners.service` (every boot: users, env files,
secrets, and the rule that rejects IMDS for every uid but root's), the brokers, `canopy-pair.service` (pairs every runner
in ONE `pair-by-role` call) and the auto-updater, one install for the box (`restart_runners` in `update_runner.sh`).
`/etc/canopy-runner/box.env` holds the stack's parameters and no secret.

**Pairing takes one passkey touch for the whole box.** `up.sh --runners …` makes one
invitation that lists every runner (the approve page shows them all); `canopy-pair`
pairs them all once you approve. A replaced instance (same role, same runner names)
re-attaches every runner with no approval (`docs/architecture/runners.md` § Setting up the runners on a machine).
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

- **One approval per tree,** by an admin of its root workspace, who owns its runners; you must be able to run work at the
  root of each tree you list, because you hold root on every member. Until then members join with the runners that are
  approved, and `canopy-pair` asks for the rest every five minutes. What ends a tree's approval:
  `docs/architecture/runner-fleets.md` § A fleet for several workspace trees.
- **One key per tree.** Each other tree's runner gets a key slot of the `-ecdh` stack (four slots, pinned; dropping one
  needs `--remove-tree`), so its vault copies open for its runner only. A slot freed in one run is never given to another
  tree in the same run, since it would be the same KMS key.
- **Only trees.** No agent runner, and never a sensitive-data box (`fleet.cfn.yaml`'s `Runners` pattern
  and its fixed `RunnerDataMode`).

- **Order on a new fleet.** `up` creates the stack with an EMPTY group, registers the fleet and waits for your approval, and only then sizes the group: an instance reports ready (the launch hook the stack waits on) only after it has joined, which needs the approved fleet.
- **What `up` builds.** Stack `canopy-fleet-<name>` (`fleet.cfn.yaml`, whose comments say what each part is for), rendered
  by `fleet_template.py` with `runner.cfn.yaml`'s own cloud-init, so a member is built exactly as a single box is. The KMS
  ECDH key is a separate stack, `canopy-fleet-<name>-ecdh` (`ecdh-kms.cfn.yaml`). `up` also publishes the first-boot
  seed, as `up.sh` does.
- **Warm pool or from scratch.** A warm-pool instance has already bootstrapped and stopped. It comes into service in a minute or two, and AWS then builds another. It has never done work: a member that is scaled in is deleted with its disk. `--warm 0` builds every member from scratch, which takes as long as its first bootstrap (up to ~40 min). Either way, the lifecycle hook holds the instance until `cloud_runner.py --fleet-ready` (root, every minute) sees that every PAIRED runner has bootstrapped this boot (a runner whose tree still waits for approval does not hold it). So nothing is stopped half-installed or put in service early.
- **Machines are replaced, not cleaned:** when you ask, or every N hours if you set that (off by default). It needs room
  for one machine more than are in service, so keep `--max` above the number you usually run. Nothing set by hand on one
  member (its workspace enrollments, flags, projects, admins) reaches the next one; its routing does. A group whose stack
  says `ReuseOnScaleIn: true` is left alone, and the fleet says so, until `fleet.sh up` has run.
- **Turns per member**, from the instance type's RAM, is only the scaler's guess at how many machines to start; whether a
  machine has room is measured (`docs/architecture/runner-fleets.md` § Room).
- **Knobs** are canopy-web settings, listed in the docstring of `apps/harness/fleets.py`; `RUNNER_SCALER_TICK_S=0` turns
  the scaler off.
- A member is reached through SSM (`aws ssm start-session --target <instance>`). Its security group has no ingress.

## Notes
- **A box keeps nothing the fleet needs.** Its Claude credentials are in a vault its own key opens (the runner page);
  a change there is picked up when the box next stages them (its next start, or when its cascade runs out).
- **Runner identity:** a restart reuses the runner's row. A replaced instance with the same role and names
  re-attaches (§ Lifecycle).
